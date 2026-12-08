#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Report Kubernetes minors from active OSAC ClusterVersion release images.

This reads the shared catalog through an authenticated OSAC CLI and inspects
each release image with oc. Catalog membership, including release candidates,
does not itself establish that a version is supported or provisionable.
"""

from __future__ import annotations

import json
import re
import subprocess


def offered_versions() -> list[str]:
    """Read enabled, active versions and resolve their Kubernetes minors."""
    catalog = subprocess.run(
        ["osac", "--tenant", "shared", "get", "clusterversions", "-o", "json"],
        check=True,
        capture_output=True,
        text=True,
        timeout=60,
    )
    entries = json.loads(catalog.stdout)
    if not isinstance(entries, list):
        raise ValueError("OSAC did not return a ClusterVersion list")

    versions: set[tuple[int, int]] = set()
    for entry in entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("spec"), dict):
            raise ValueError("OSAC returned an invalid ClusterVersion")
        spec = entry["spec"]
        if spec.get("enabled") is not True or spec.get("state") != "CLUSTER_VERSION_STATE_ACTIVE":
            continue
        if entry.get("metadata", {}).get("deletion_timestamp"):
            continue
        image = spec.get("image")
        if not isinstance(image, str) or not image:
            raise ValueError("An active ClusterVersion has no release image; private API access is required")
        release = subprocess.run(
            ["oc", "adm", "release", "info", image, "-o", "json"],
            check=True,
            capture_output=True,
            text=True,
            timeout=120,
        )
        info = json.loads(release.stdout)
        version = info.get("displayVersions", {}).get("kubernetes", {}).get("Version")
        match = re.fullmatch(r"v?(\d+)\.(\d+)(?:\.\d+)?(?:[-+][0-9A-Za-z.-]+)?", version or "")
        if not match:
            raise ValueError("An active release image has no unambiguous Kubernetes version")
        versions.add((int(match[1]), int(match[2])))

    return [f"{major}.{minor}" for major, minor in sorted(versions, reverse=True)]


def main() -> int:
    """Print the OSAC catalog in the Kubernetes version step contract."""
    try:
        versions = offered_versions()
        if not versions:
            raise ValueError("OSAC reported no active, enabled Kubernetes versions")
    except (OSError, subprocess.SubprocessError, ValueError, AttributeError, TypeError) as exc:
        print(
            json.dumps(
                {
                    "success": False,
                    "platform": "kubernetes",
                    "offered_versions": [],
                    "error": f"Could not read versions: {exc}",
                }
            )
        )
        return 1

    print(json.dumps({"success": True, "platform": "kubernetes", "offered_versions": versions}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
