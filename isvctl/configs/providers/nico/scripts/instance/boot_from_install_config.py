#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Licensed under the Apache License, Version 2.0 (the "License"); you may not
# use this file except in compliance with the License. You may obtain a copy of
# the License at
#
# http://www.apache.org/licenses/LICENSE-2.0

"""Boot a guarded disposable NICo instance from an existing iPXE OS definition.

The Operating System resource is provider-managed and remains in place. The
step creates only the disposable Instance, waits for NICo's phone-home-backed
``Ready`` status, and emits the provider-neutral BOOT01-04 contract.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from common.nico_client import NicoAuthError, forge_get, forge_post, resolve_auth
from create_disposable_instance import build_instance_request

CREATE_GUARD = "NICO_ALLOW_DISPOSABLE_INSTANCE_CREATE"
READY_STATUS = "Ready"
POLL_INTERVAL_SECONDS = 5
DEFAULT_TIMEOUT_SECONDS = 1800


def _env(name: str) -> str:
    """Return a trimmed environment value."""
    return os.environ.get(name, "").strip()


def _timeout_seconds() -> int:
    """Read a positive bounded polling timeout from the environment."""
    raw = _env("NICO_INSTALL_CONFIG_TIMEOUT_SECONDS")
    if not raw:
        return DEFAULT_TIMEOUT_SECONDS
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_TIMEOUT_SECONDS
    return value if value > 0 else DEFAULT_TIMEOUT_SECONDS


def result_for_instance(instance: dict[str, Any], config_id: str) -> dict[str, Any]:
    """Build the generic running-instance result from a NICo response."""
    instance_id = str(instance.get("id") or "")
    status = str(instance.get("status") or "")
    operating_system_id = str(instance.get("operatingSystemId") or "")
    ready = status == READY_STATUS
    config_matches = operating_system_id == config_id

    result: dict[str, Any] = {
        "success": bool(instance_id and ready and config_matches),
        "platform": "nico",
        "test_name": "boot_from_install_config",
        "instance_id": instance_id,
        "config_id": config_id,
        "operating_system_id": operating_system_id,
        "status": status,
        "state": "running" if ready else status.lower(),
        "instance_state": "running" if ready else status.lower(),
    }
    if not instance_id:
        result["error"] = "NICo returned no instance id"
    elif not ready:
        result["error"] = f"NICo instance status is {status!r}, expected {READY_STATUS!r}"
    elif not config_matches:
        result["error"] = f"NICo instance references Operating System {operating_system_id!r}, expected {config_id!r}"
    return result


def _wait_for_ready(
    org: str,
    instance_id: str,
    token: str,
    *,
    base_url: str,
    timeout_seconds: int,
) -> dict[str, Any]:
    """Wait for the instance's phone-home-backed Ready state."""
    deadline = time.monotonic() + timeout_seconds
    while True:
        instance = forge_get(org, f"instance/{instance_id}", token, base_url=base_url)
        status = str(instance.get("status") or "")
        if status == READY_STATUS:
            return instance
        if status in {"Error", "Failed"}:
            raise RuntimeError(f"NICo instance entered terminal status {status}")
        if time.monotonic() >= deadline:
            raise TimeoutError(f"NICo instance {instance_id} did not reach {READY_STATUS} within {timeout_seconds}s")
        time.sleep(POLL_INTERVAL_SECONDS)


def main() -> int:
    """Create and observe the guarded disposable instance."""
    parser = argparse.ArgumentParser(description="Boot a NICo instance from an existing iPXE OS definition")
    parser.add_argument("--org", required=True)
    parser.add_argument("--site-id", required=True)
    parser.add_argument("--api-base", required=True)
    parser.add_argument("--install-config-id", required=True)
    args = parser.parse_args()

    result: dict[str, Any] = {
        "success": True,
        "platform": "nico",
        "test_name": "boot_from_install_config",
        "site_id": args.site_id,
        "instance_id": "",
        "config_id": args.install_config_id,
    }

    if _env(CREATE_GUARD) != "1":
        result["skipped"] = True
        result["skip_reason"] = f"set {CREATE_GUARD}=1 to create a disposable instance"
        print(json.dumps(result, indent=2))
        return 0

    try:
        auth = resolve_auth()
        request = build_instance_request()
        request["operatingSystemId"] = args.install_config_id
        instance = forge_post(args.org, "instance", auth.token, base_url=args.api_base, body=request)
        instance_id = str(instance.get("id") or "")
        result["instance_id"] = instance_id
        if not instance_id:
            raise RuntimeError("NICo instance create returned no instance id")

        ready_instance = _wait_for_ready(
            args.org,
            instance_id,
            auth.token,
            base_url=args.api_base,
            timeout_seconds=_timeout_seconds(),
        )
        result = {**result, **result_for_instance(ready_instance, args.install_config_id)}
    except NicoAuthError as exc:
        result["success"] = False
        result["error_type"] = "auth"
        result["error"] = str(exc)
    except Exception as exc:
        result["success"] = False
        result["error"] = f"{type(exc).__name__}: {exc}"

    print(json.dumps(result, indent=2))
    return 0 if result["success"] else 1


if __name__ == "__main__":
    sys.exit(main())
