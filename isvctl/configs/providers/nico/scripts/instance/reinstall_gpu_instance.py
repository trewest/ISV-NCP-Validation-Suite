#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Licensed under the Apache License, Version 2.0 (the "License"); you may not
# use this file except in compliance with the License. You may obtain a copy of
# the License at
#
# http://www.apache.org/licenses/LICENSE-2.0

"""Release and recreate a NICo instance on the same machine for GPU validation.

NICo has no tenant-facing reinstall operation. This step models reinstall as a
normal instance release (including sanitization and network cleanup), waits for
the original machine to return to Ready, then creates a new instance explicitly
on that same machine and waits for its phone-home-backed Ready state.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.error import HTTPError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from common.nico_client import NicoAuthError, forge_delete, forge_get, forge_post, resolve_auth
from create_disposable_instance import build_instance_request

CREATE_GUARD = "NICO_ALLOW_DISPOSABLE_INSTANCE_CREATE"
READY_STATUS = "Ready"
POLL_INTERVAL_SECONDS = 5
DEFAULT_TIMEOUT_SECONDS = 5400
SSH_TIMEOUT_SECONDS = 300
SSH_POLL_INTERVAL_SECONDS = 10


def _env(name: str) -> str:
    """Return a trimmed environment value."""
    return os.environ.get(name, "").strip()


def _timeout_seconds() -> int:
    """Read the bounded reinstall lifecycle timeout."""
    raw = _env("NICO_REINSTALL_TIMEOUT_SECONDS")
    if not raw:
        return DEFAULT_TIMEOUT_SECONDS
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_TIMEOUT_SECONDS
    return value if value > 0 else DEFAULT_TIMEOUT_SECONDS


def _instance_ip(instance: dict[str, Any]) -> str:
    """Return the first assigned tenant IP from an instance response."""
    for key in ("publicIp", "public_ip", "ipAddress", "ip_address"):
        value = instance.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()

    interfaces = instance.get("interfaces", [])
    if not isinstance(interfaces, list):
        return ""
    for interface in interfaces:
        if not isinstance(interface, dict):
            continue
        addresses = interface.get("ipAddresses") or interface.get("ip_addresses") or []
        if isinstance(addresses, str):
            addresses = [addresses]
        if isinstance(addresses, list):
            for address in addresses:
                if isinstance(address, str) and address.strip():
                    return address.strip()
    return ""


def _public_key() -> str:
    """Resolve the public key to inject into the guest user-data."""
    public_key_file = _env("NICO_TEST_SSH_PUBLIC_KEY_FILE")
    if public_key_file:
        return Path(public_key_file).read_text().strip()

    public_key = _env("NICO_TEST_SSH_PUBLIC_KEY")
    if public_key:
        return public_key

    key_file = _env("NICO_TEST_SSH_KEY_FILE")
    if not key_file:
        raise ValueError("NICO_TEST_SSH_KEY_FILE is required to derive the guest public key")
    completed = subprocess.run(
        ["ssh-keygen", "-y", "-f", key_file],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if completed.returncode != 0 or not completed.stdout.strip():
        raise ValueError("could not derive a public key from NICO_TEST_SSH_KEY_FILE")
    return completed.stdout.strip()


def _guest_user_data() -> str:
    """Build cloud-init user-data for the post-recreate SSH probe."""
    user = _env("NICO_TEST_SSH_USER")
    if not user:
        raise ValueError("NICO_TEST_SSH_USER is required for the guest GPU probe")
    public_key = _public_key()
    return "\n".join(
        [
            "#cloud-config",
            "users:",
            "  - default",
            f"  - name: {user}",
            "    ssh_authorized_keys:",
            f"      - {public_key}",
            "",
        ]
    )


def _wait_for_ssh(host: str, user: str, key_file: str, *, deadline: float) -> None:
    """Wait until the recreated guest accepts the configured SSH key."""
    if not host:
        raise RuntimeError("Recreated NICo instance has no assigned tenant IP for SSH")
    while True:
        try:
            completed = subprocess.run(
                [
                    "ssh",
                    "-i",
                    key_file,
                    "-o",
                    "BatchMode=yes",
                    "-o",
                    "StrictHostKeyChecking=no",
                    "-o",
                    "ConnectTimeout=10",
                    f"{user}@{host}",
                    "true",
                ],
                capture_output=True,
                text=True,
                timeout=20,
            )
            if completed.returncode == 0:
                return
        except (OSError, subprocess.SubprocessError):
            pass
        if time.monotonic() >= deadline:
            raise TimeoutError(f"SSH to recreated guest {user}@{host} was not available before the reinstall timeout")
        time.sleep(SSH_POLL_INTERVAL_SECONDS)


def _with_auth(
    token_holder: dict[str, str],
    operation: Callable[[str], dict[str, Any]],
) -> dict[str, Any]:
    """Retry one API operation with a fresh OIDC token after HTTP 401."""
    try:
        return operation(token_holder["token"])
    except HTTPError as exc:
        if exc.code != 401:
            raise
        token_holder["token"] = resolve_auth().token
        return operation(token_holder["token"])


def _create_instance(
    org: str,
    token_holder: dict[str, str],
    *,
    base_url: str,
    suffix: str,
) -> dict[str, Any]:
    """Create one instance on the explicitly configured machine."""
    request = build_instance_request()
    machine_id = _env("NICO_TEST_MACHINE_ID")
    operating_system_id = _env("NICO_TEST_OPERATING_SYSTEM_ID")
    if not machine_id:
        raise ValueError("NICO_TEST_MACHINE_ID is required for same-machine reinstall")
    if not operating_system_id:
        raise ValueError("NICO_TEST_OPERATING_SYSTEM_ID is required for same-machine reinstall")

    request["machineId"] = machine_id
    request["operatingSystemId"] = operating_system_id
    # The selected OS definition owns the complete cloud-init payload.
    request["name"] = f"{request['name']}-{suffix}-{uuid.uuid4().hex[:6]}"
    return _with_auth(
        token_holder,
        lambda token: forge_post(org, "instance", token, base_url=base_url, body=request),
    )


def _wait_instance_ready(
    org: str,
    instance_id: str,
    token_holder: dict[str, str],
    *,
    base_url: str,
    deadline: float,
) -> dict[str, Any]:
    """Wait for an instance to reach Ready and return its latest object."""
    while True:
        instance = _with_auth(
            token_holder,
            lambda token: forge_get(org, f"instance/{instance_id}", token, base_url=base_url),
        )
        status = str(instance.get("status") or "")
        if status == READY_STATUS:
            return instance
        if status in {"Error", "Failed"}:
            raise RuntimeError(f"NICo instance {instance_id} entered terminal status {status}")
        if time.monotonic() >= deadline:
            raise TimeoutError(f"NICo instance {instance_id} did not reach Ready before the reinstall timeout")
        time.sleep(POLL_INTERVAL_SECONDS)


def _wait_instance_deleted(
    org: str,
    instance_id: str,
    token_holder: dict[str, str],
    *,
    base_url: str,
    deadline: float,
) -> None:
    """Wait for a released instance to disappear."""
    while True:
        try:
            _with_auth(
                token_holder,
                lambda token: forge_get(org, f"instance/{instance_id}", token, base_url=base_url),
            )
        except HTTPError as exc:
            if exc.code in (404, 410):
                return
            raise
        if time.monotonic() >= deadline:
            raise TimeoutError(f"NICo instance {instance_id} was not deleted before the reinstall timeout")
        time.sleep(POLL_INTERVAL_SECONDS)


def _wait_machine_ready(
    org: str,
    machine_id: str,
    token_holder: dict[str, str],
    *,
    base_url: str,
    deadline: float,
) -> None:
    """Wait for the original machine to return to the allocation pool."""
    last_status = "Unknown"
    while True:
        machine = _with_auth(
            token_holder,
            lambda token: forge_get(org, f"machine/{machine_id}", token, base_url=base_url),
        )
        last_status = str(machine.get("status") or "Unknown")
        if last_status == READY_STATUS:
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"NICo machine {machine_id} did not return to Ready before the reinstall timeout "
                f"(last status: {last_status})"
            )
        time.sleep(POLL_INTERVAL_SECONDS)


def _result(
    instance: dict[str, Any],
    *,
    machine_id: str,
    original_machine_id: str,
) -> dict[str, Any]:
    """Build the step output consumed by the GPU validation."""
    instance_id = str(instance.get("id") or "")
    status = str(instance.get("status") or "")
    same_machine = machine_id == original_machine_id
    ready = status == READY_STATUS
    host = _instance_ip(instance)
    key_file = _env("NICO_TEST_SSH_KEY_FILE")
    ssh_user = _env("NICO_TEST_SSH_USER")
    result: dict[str, Any] = {
        "success": bool(instance_id and ready and same_machine and host and key_file),
        "platform": "nico",
        "test_name": "reinstall_instance",
        "instance_id": instance_id,
        "new_instance_id": instance_id,
        "machine_id": machine_id,
        "original_machine_id": original_machine_id,
        "same_machine": same_machine,
        "state": "running" if ready else status.lower(),
        "instance_state": "running" if ready else status.lower(),
        "host": host,
        "public_ip": host,
        "ssh_user": ssh_user,
        "key_file": key_file,
        "operating_system_id": instance.get("operatingSystemId", ""),
    }
    if not instance_id:
        result["error"] = "NICo recreate returned no instance id"
    elif not ready:
        result["error"] = f"NICo recreated instance status is {status!r}, expected {READY_STATUS!r}"
    elif not same_machine:
        result["error"] = f"NICo allocated machine {machine_id!r}, expected {original_machine_id!r}"
    elif not host or not key_file or not ssh_user:
        result["error"] = "The recreated instance did not provide an IP or the tenant SSH settings are missing"
    return result


def main() -> int:
    """Run the guarded same-machine release/recreate lifecycle."""
    parser = argparse.ArgumentParser(description="Release and recreate a NICo instance for GPU validation")
    parser.add_argument("--org", required=True)
    parser.add_argument("--site-id", required=True)
    parser.add_argument("--api-base", required=True)
    args = parser.parse_args()

    result: dict[str, Any] = {
        "success": True,
        "platform": "nico",
        "test_name": "reinstall_instance",
        "site_id": args.site_id,
        "instance_id": "",
    }
    if _env(CREATE_GUARD) != "1":
        result["skipped"] = True
        result["skip_reason"] = f"set {CREATE_GUARD}=1 to run the destructive reinstall lifecycle"
        print(json.dumps(result, indent=2))
        return 0

    original_instance_id = ""
    recreated_instance_id = ""
    machine_id = _env("NICO_TEST_MACHINE_ID")
    deadline = time.monotonic() + _timeout_seconds()

    try:
        if not _env("NICO_TEST_SSH_KEY_FILE") or not _env("NICO_TEST_SSH_USER"):
            raise ValueError("NICO_TEST_SSH_KEY_FILE and NICO_TEST_SSH_USER are required for the GPU probe")
        auth = resolve_auth()
        token_holder = {"token": auth.token}

        original = _create_instance(args.org, token_holder, base_url=args.api_base, suffix="before")
        original_instance_id = str(original.get("id") or "")
        result["instance_id"] = original_instance_id
        if not original_instance_id:
            raise RuntimeError("NICo initial create returned no instance id")
        original_ready = _wait_instance_ready(
            args.org,
            original_instance_id,
            token_holder,
            base_url=args.api_base,
            deadline=deadline,
        )
        original_machine_id = str(original_ready.get("machineId") or machine_id)
        if original_machine_id != machine_id:
            raise RuntimeError(
                f"NICo initial instance allocated machine {original_machine_id!r}, expected {machine_id!r}"
            )

        _with_auth(
            token_holder,
            lambda token: forge_delete(
                args.org,
                f"instance/{original_instance_id}",
                token,
                base_url=args.api_base,
            ),
        )
        _wait_instance_deleted(
            args.org,
            original_instance_id,
            token_holder,
            base_url=args.api_base,
            deadline=deadline,
        )
        _wait_machine_ready(
            args.org,
            machine_id,
            token_holder,
            base_url=args.api_base,
            deadline=deadline,
        )

        recreated = _create_instance(args.org, token_holder, base_url=args.api_base, suffix="after")
        recreated_instance_id = str(recreated.get("id") or "")
        result["instance_id"] = recreated_instance_id
        if not recreated_instance_id:
            raise RuntimeError("NICo recreate returned no instance id")
        final_instance = _wait_instance_ready(
            args.org,
            recreated_instance_id,
            token_holder,
            base_url=args.api_base,
            deadline=deadline,
        )
        final_host = _instance_ip(final_instance)
        _wait_for_ssh(
            final_host,
            _env("NICO_TEST_SSH_USER"),
            _env("NICO_TEST_SSH_KEY_FILE"),
            deadline=deadline,
        )
        result = _result(
            final_instance,
            machine_id=str(final_instance.get("machineId") or machine_id),
            original_machine_id=original_machine_id,
        )
    except NicoAuthError as exc:
        result["success"] = False
        result["error_type"] = "auth"
        result["error"] = str(exc)
    except Exception as exc:
        result["success"] = False
        result["error"] = f"{type(exc).__name__}: {exc}"
        result["instance_id"] = recreated_instance_id
        result["original_instance_id"] = original_instance_id

    print(json.dumps(result, indent=2))
    return 0 if result["success"] else 1


if __name__ == "__main__":
    sys.exit(main())
