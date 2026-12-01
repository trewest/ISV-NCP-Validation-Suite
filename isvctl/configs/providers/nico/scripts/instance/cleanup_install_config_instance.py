#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Licensed under the Apache License, Version 2.0 (the "License"); you may not
# use this file except in compliance with the License. You may obtain a copy of
# the License at
#
# http://www.apache.org/licenses/LICENSE-2.0

"""Normally delete a disposable NICo install-config test instance.

Unlike the return-for-repair cleanup step, this does not attach a machine-health
issue and therefore should return a healthy machine to the normal pool.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from common.nico_client import NicoAuthError, forge_delete, forge_get, resolve_auth

CREATE_GUARD = "NICO_ALLOW_DISPOSABLE_INSTANCE_CREATE"
CLEANUP_GUARD = "NICO_ALLOW_INSTALL_CONFIG_CLEANUP"
POLL_INTERVAL_SECONDS = 5
DEFAULT_TIMEOUT_SECONDS = 5400


def _env(name: str) -> str:
    """Return a trimmed environment value."""
    return os.environ.get(name, "").strip()


def _timeout_seconds() -> int:
    """Read a positive cleanup timeout from the environment."""
    raw = _env("NICO_INSTALL_CONFIG_CLEANUP_TIMEOUT_SECONDS")
    if not raw:
        return DEFAULT_TIMEOUT_SECONDS
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_TIMEOUT_SECONDS
    return value if value > 0 else DEFAULT_TIMEOUT_SECONDS


def _exists(org: str, instance_id: str, token: str, *, base_url: str) -> bool:
    """Return whether the instance still exists."""
    try:
        forge_get(org, f"instance/{instance_id}", token, base_url=base_url)
        return True
    except HTTPError as exc:
        if exc.code == 404:
            return False
        raise


def _wait_deleted(
    org: str,
    instance_id: str,
    token: str,
    *,
    base_url: str,
    timeout_seconds: int,
) -> bool:
    """Wait until NICo no longer returns the instance."""
    deadline = time.monotonic() + timeout_seconds
    while True:
        if not _exists(org, instance_id, token, base_url=base_url):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(POLL_INTERVAL_SECONDS)


def main() -> int:
    """Delete the runtime-created instance without a repair quarantine."""
    parser = argparse.ArgumentParser(description="Clean up a NICo install-config test instance")
    parser.add_argument("--org", required=True)
    parser.add_argument("--site-id", required=True)
    parser.add_argument("--api-base", required=True)
    parser.add_argument("--instance-id", default="")
    args = parser.parse_args()

    result: dict[str, Any] = {
        "success": True,
        "platform": "nico",
        "test_name": "cleanup_install_config_instance",
        "site_id": args.site_id,
        "instance_id": args.instance_id,
        "deleted": False,
    }

    if not args.instance_id:
        result["skipped"] = True
        result["skip_reason"] = "no disposable instance id was produced"
        print(json.dumps(result, indent=2))
        return 0
    if _env(CREATE_GUARD) != "1" or _env(CLEANUP_GUARD) != "1":
        result["skipped"] = True
        result["skip_reason"] = f"cleanup requires {CREATE_GUARD}=1 and {CLEANUP_GUARD}=1"
        print(json.dumps(result, indent=2))
        return 0

    try:
        auth = resolve_auth()
        if not _exists(args.org, args.instance_id, auth.token, base_url=args.api_base):
            result["skipped"] = True
            result["skip_reason"] = "disposable instance is already deleted"
        else:
            forge_delete(args.org, f"instance/{args.instance_id}", auth.token, base_url=args.api_base)
            result["deleted"] = _wait_deleted(
                args.org,
                args.instance_id,
                auth.token,
                base_url=args.api_base,
                timeout_seconds=_timeout_seconds(),
            )
            if not result["deleted"]:
                result["success"] = False
                result["error"] = "instance still exists after normal delete"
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
