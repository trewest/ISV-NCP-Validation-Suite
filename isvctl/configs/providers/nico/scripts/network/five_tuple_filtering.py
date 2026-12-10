#!/usr/bin/env python3
# SPDX-FileCopyrightText: Copyright (c) 2026 NVIDIA CORPORATION & AFFILIATES. All rights reserved.
# SPDX-License-Identifier: Apache-2.0

"""Probe five-tuple filtering on two explicitly selected NICo instances.

Changes instance NSGs only when explicitly armed. It requires unattached
instances, resolved DPU configuration and an exclusive recovery journal.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import selectors
import shlex
import signal
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any

PORT = 18443
ALT_PORT = 18444
SOURCE_PORT = 43101
ALT_SOURCE_PORT = 43102
POLL_SECONDS = 3
TIMEOUT_SECONDS = 300
NSG_READY_TIMEOUT_SECONDS = 600
NSG_PROPAGATION_TIMEOUT_SECONDS = 600

RESPONDER = r"""
import select, socket, sys, time
from contextlib import ExitStack
ip = sys.argv[1]
allowed = set(sys.argv[2:])
with ExitStack() as stack:
    sockets = []
    for kind, port in ((socket.SOCK_STREAM, 18443), (socket.SOCK_STREAM, 18444), (socket.SOCK_DGRAM, 18443)):
        s = stack.enter_context(socket.socket(type=kind))
        s.bind((ip, port))
        if kind == socket.SOCK_STREAM:
            s.listen(8)
        sockets.append(s)
    print('READY', flush=True)
    end = time.monotonic() + 3600
    while time.monotonic() < end:
        ready, _, _ = select.select(sockets + [sys.stdin], [], [], max(0, end - time.monotonic()))
        if sys.stdin in ready:
            break
        for s in ready:
            if s.type == socket.SOCK_STREAM:
                conn, peer = s.accept()
                with conn:
                    conn.settimeout(2)
                    if peer[0] in allowed:
                        conn.sendall(('%s:%s' % peer).encode())
            else:
                _, peer = s.recvfrom(128)
                if peer[0] in allowed:
                    s.sendto(('%s:%s' % peer).encode(), peer)
"""

CLIENT = r"""
import json, socket, sys
protocol, source, dest, sport, dport = sys.argv[1:]
kind = socket.SOCK_STREAM if protocol == 'tcp' else socket.SOCK_DGRAM
result = {'result': 'error'}
tcp_established = False
with socket.socket(type=kind) as s:
    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    s.settimeout(5)
    try:
        s.bind((source, int(sport)))
        s.connect((dest, int(dport)))
        tcp_established = kind == socket.SOCK_STREAM
        if kind == socket.SOCK_DGRAM:
            s.send(b'probe')
        data = s.recv(128)
        if not data:
            raise ValueError('empty response')
        if kind == socket.SOCK_STREAM:
            while s.recv(128):
                pass
        result = {'result': 'connected', 'peer': data.decode('ascii')}
    except socket.timeout:
        # A timeout after a TCP handshake is not evidence of a dropped SYN.
        result = {'result': 'error' if tcp_established else 'timeout'}
    except ConnectionRefusedError:
        result = {'result': 'refused'}
    except OSError:
        result = {'result': 'error'}
print(json.dumps(result))
"""


def required(name: str) -> str:
    """Return a required nonempty environment setting."""
    value = os.environ.get(name, "").strip()
    if not value:
        raise ValueError(f"missing {name}")
    return value


def ipv4(name: str) -> str:
    """Return a validated IPv4 environment setting."""
    return str(ipaddress.IPv4Address(required(name)))


def ssh_base(target: str, *, host: bool = False) -> list[str]:
    """Build a non-interactive SSH command without changing host trust."""
    if not re.fullmatch(r"[A-Za-z0-9_.-]+@[A-Za-z0-9_.-]+", target):
        raise ValueError("SSH target must be user@host")
    command = [
        "ssh",
        "-o",
        "BatchMode=yes",
        "-o",
        "StrictHostKeyChecking=yes",
        "-o",
        "ConnectTimeout=10",
        "-o",
        "ControlMaster=no",
        "-o",
        "ControlPath=none",
    ]
    if host and (key_file := os.environ.get("NICO_FIVE_TUPLE_SSH_KEY_FILE", "").strip()):
        key_path = Path(key_file).expanduser()
        if not key_path.is_file():
            raise ValueError("NICO_FIVE_TUPLE_SSH_KEY_FILE does not name a file")
        command.extend(["-o", "IdentitiesOnly=yes", "-i", str(key_path)])
    return [*command, target]


def nico(*args: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    """Call the configured nicocli without printing provider responses."""
    command = ["nicocli", *args[:2]]
    if body is not None:
        command.extend(["--data", json.dumps(body)])
    command.extend(args[2:])
    completed = subprocess.run(command, capture_output=True, text=True, timeout=60, check=False)
    if completed.returncode:
        raise RuntimeError(f"NICo {' '.join(args[:2])} failed")
    if not completed.stdout.strip():
        return {}
    value = json.loads(completed.stdout)
    if not isinstance(value, dict):
        raise RuntimeError("NICo returned an unexpected response")
    return value


def wait_for_nsg_deletion(group_id: str) -> None:
    """Confirm absence; an accepted DELETE or unrelated CLI failure is insufficient."""
    deadline = time.monotonic() + TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        completed = subprocess.run(
            ["nicocli", "network-security-group", "get", group_id],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        if completed.returncode:
            # Verified against the installed site's CLI. Fail closed on any
            # other error, including authorization and transport failures.
            messages = [stream.strip() for stream in (completed.stdout, completed.stderr) if stream.strip()]
            if len(messages) == 1 and re.fullmatch(
                r"(?:Error: )?API error 404: Network Security Group in request not found", messages[0]
            ):
                return
            raise RuntimeError("could not verify NSG deletion")
        group = json.loads(completed.stdout)
        if not isinstance(group, dict) or group.get("id") != group_id:
            raise RuntimeError("unexpected NSG response while verifying deletion")
        time.sleep(POLL_SECONDS)
    raise TimeoutError("NSG deletion was not confirmed")


def wait_for_marker(process: subprocess.Popen[bytes], stream: Any, marker: bytes, seconds: int) -> None:
    """Wait for a process readiness marker without blocking indefinitely."""
    deadline = time.monotonic() + seconds
    seen = b""
    with selectors.DefaultSelector() as selector:
        selector.register(stream, selectors.EVENT_READ)
        while time.monotonic() < deadline:
            for key, _ in selector.select(max(0, deadline - time.monotonic())):
                chunk = os.read(key.fd, 4096)
                if not chunk:
                    raise RuntimeError("remote process exited before becoming ready")
                seen += chunk
                if marker in seen:
                    return
            if process.poll() is not None:
                raise RuntimeError("remote process exited before becoming ready")
    raise TimeoutError("remote process did not become ready")


def stop(process: subprocess.Popen[bytes]) -> None:
    """Stop a locally owned SSH process; the remote listener also has a TTL."""
    if process.stdin:
        process.stdin.close()
        process.stdin = None
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


def start_responder(target: str, host: str, allowed: list[str]) -> subprocess.Popen[bytes]:
    """Start a bounded in-memory listener on one selected instance."""
    remote = shlex.join(["python3", "-u", "-c", RESPONDER, host, *allowed])
    process = subprocess.Popen(
        [*ssh_base(target, host=True), remote], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    )
    try:
        wait_for_marker(process, process.stdout, b"READY\n", 20)
    except Exception:
        stop(process)
        raise
    return process


def probe(
    flow: dict[str, Any], *, local_source: str, gateway: str, interface: str, alternate_target: str
) -> tuple[str, str | None]:
    """Run one flow and verify its observed tuple before accepting a timeout."""
    alternate = flow["alternate"]
    capture_target = alternate_target if alternate else gateway
    capture_interface = "any" if alternate else interface
    capture = ["timeout", "20s", "tcpdump", "-i", capture_interface, "-p", "-nn", "-l", "-c", "1", "-s", "96"]
    if alternate:
        capture.insert(0, "sudo")
        capture.insert(1, "-n")
    expression = (
        f"{flow['protocol']} and src host {flow['source_ip']} and dst host {flow['destination_ip']} "
        f"and dst port {flow['destination_port']}"
    )
    if flow["protocol"] == "tcp":
        expression += " and tcp[tcpflags] & tcp-syn != 0"
    capture.append(expression)
    process = subprocess.Popen(
        [*ssh_base(capture_target, host=alternate), shlex.join(capture)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    try:
        wait_for_marker(process, process.stderr, b"listening on", 15)
        source = flow["source_ip"] if alternate else local_source
        command = [
            "python3",
            "-c",
            CLIENT,
            flow["protocol"],
            source,
            flow["destination_ip"],
            str(flow["source_port"]),
            str(flow["destination_port"]),
        ]
        if alternate:
            command = [*ssh_base(alternate_target, host=True), shlex.join(command)]
        completed = subprocess.run(command, capture_output=True, text=True, timeout=20, check=False)
        if completed.returncode:
            raise RuntimeError("traffic probe failed")
        result = json.loads(completed.stdout)
        stdout, _ = process.communicate(timeout=20)
        if process.returncode:
            raise RuntimeError("traffic capture failed")
        match = re.search(rb"\bIP (\d+\.\d+\.\d+\.\d+)\.(\d+) > (\d+\.\d+\.\d+\.\d+)\.(\d+):", stdout)
        expected = (flow["source_ip"], str(flow["source_port"]), flow["destination_ip"], str(flow["destination_port"]))
        if not match or tuple(item.decode() for item in match.groups()) != expected:
            raise RuntimeError("captured tuple did not match the intended flow")
        if result.get("result") not in ("connected", "refused", "timeout"):
            raise RuntimeError("traffic probe did not complete")
        return result["result"], result.get("peer")
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=5)


def policy_rule(flow: dict[str, Any], action: str, priority: int, name: str) -> dict[str, Any]:
    """Build a rule matching one complete flow."""
    return {
        "name": name,
        "direction": "INGRESS",
        "protocol": flow["protocol"].upper(),
        "action": action,
        "sourcePrefix": f"{flow['source_ip']}/32",
        "destinationPrefix": f"{flow['destination_ip']}/32",
        "sourcePortRange": str(flow["source_port"]),
        "destinationPortRange": str(flow["destination_port"]),
        "priority": priority,
    }


def verify_policy(group: dict[str, Any], group_id: str, name: str, site: str, expected: list[dict[str, Any]]) -> None:
    """Fail closed unless the ready NSG contains exactly the intended policy."""
    fields = {
        "name",
        "direction",
        "protocol",
        "action",
        "priority",
        "sourcePrefix",
        "destinationPrefix",
        "sourcePortRange",
        "destinationPortRange",
    }

    def normalize(rule: Any) -> tuple[Any, ...]:
        if not isinstance(rule, dict) or any(value is not None for key, value in rule.items() if key not in fields):
            raise ValueError("unexpected rule")
        if type(rule.get("priority")) is not int or not isinstance(rule.get("name"), (str, type(None))):
            raise ValueError("invalid rule identity")
        values: list[Any] = [rule.get("name"), rule["priority"]]
        for key in ("direction", "protocol", "action"):
            if not isinstance(rule.get(key), str):
                raise ValueError("invalid rule enum")
            values.append(rule[key].upper())
        for key in ("sourcePrefix", "destinationPrefix"):
            if not isinstance(rule.get(key), str):
                raise ValueError("invalid rule prefix")
            values.append(str(ipaddress.ip_network(rule[key], strict=True)))
        for key in ("sourcePortRange", "destinationPortRange"):
            port = rule.get(key)
            if port is None:
                values.append(None)
            elif isinstance(port, str) and re.fullmatch(r"\d{1,5}(?:-\d{1,5})?", port):
                start, _, end = port.partition("-")
                bounds = (int(start), int(end or start))
                if not 0 <= bounds[0] <= bounds[1] <= 65535:
                    raise ValueError("invalid rule port range")
                values.append(bounds)
            else:
                raise ValueError("invalid rule port range")
        return tuple(values)

    if (
        group.get("id") != group_id
        or group.get("name") != name
        or group.get("siteId") != site
        or group.get("status") != "Ready"
        or group.get("statefulEgress") is not False
        or not isinstance(group.get("rules"), list)
    ):
        raise RuntimeError("ready NSG identity or policy is unavailable")
    try:
        actual = [normalize(rule) for rule in group["rules"]]
        intended = [normalize(rule) for rule in expected]
        # Compare multisets without relying on the API's ordering of rules.
        if len(actual) != len(intended) or any(actual.count(rule) != intended.count(rule) for rule in intended):
            raise ValueError("rules differ")
    except (KeyError, TypeError, ValueError) as exc:
        raise RuntimeError("ready NSG policy does not match the intended rules") from exc


def dpu_state(site: str, dpu: str, instance: str, host: str) -> str | None:
    """Return the NSG in the resolved configuration for the selected interface."""
    value = nico("dpu-machine", "get", "--site-id", site, "--include-network-config=true", dpu)
    config = value.get("dpuNetworkConfig")
    if not isinstance(config, dict) or config.get("instanceId") != instance:
        raise RuntimeError("DPU network configuration is unavailable or belongs to another instance")
    interfaces = [item for item in config.get("tenantInterfaces") or [] if item.get("ip") == host]
    if len(interfaces) != 1 or "networkSecurityGroup" not in interfaces[0]:
        raise RuntimeError("DPU does not report the selected tenant interface NSG state")
    group = interfaces[0]["networkSecurityGroup"]
    if group is None:
        return None
    if not isinstance(group, dict) or not isinstance(group.get("id"), str):
        raise RuntimeError("DPU NSG state is malformed")
    return group["id"]


def wait_for_state(site: str, targets: list[dict[str, str]], group_id: str | None) -> None:
    """Wait for REST attachment and resolved DPU interface configuration."""
    timeout = NSG_PROPAGATION_TIMEOUT_SECONDS if group_id else TIMEOUT_SECONDS
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        ready = True
        for target in targets:
            instance = nico("instance", "get", target["instance"])
            if "networkSecurityGroupId" not in instance or "networkSecurityGroupInherited" not in instance:
                raise RuntimeError("instance NSG state is unavailable")
            if instance["networkSecurityGroupId"] != group_id or instance["networkSecurityGroupInherited"] is not False:
                ready = False
                continue
            if group_id:
                propagation = instance.get("networkSecurityGroupPropagationDetails") or {}
                if propagation.get("status") != "Synchronized" or propagation.get("detailedStatus") != "Full":
                    ready = False
                    continue
            else:
                vpc = nico("vpc", "get", target["vpc"])
                if "networkSecurityGroupId" not in vpc or vpc["networkSecurityGroupId"] is not None:
                    raise RuntimeError("VPC NSG changed during cleanup")
            if dpu_state(site, target["dpu"], target["instance"], target["host"]) != group_id:
                ready = False
        if ready:
            return
        time.sleep(POLL_SECONDS)
    raise TimeoutError("NICo attachment or resolved interface configuration did not converge")


def interrupted(_signum: int, _frame: Any) -> None:
    """Route a termination signal through the cleanup path."""
    raise InterruptedError("interrupted")


def main() -> int:
    """Execute the guarded check and emit the existing validation contract."""
    output: dict[str, Any] = {"success": False, "platform": "nico", "test_name": "five_tuple_filtering"}
    targets: list[dict[str, str]] = []
    responders: list[subprocess.Popen[bytes]] = []
    journal: Any = None
    group_id = ""
    group_name = ""
    group_created = False
    mutation_attempted = False
    mutation_uncertain = False
    controls_ready = False
    site = ""
    try:
        if os.environ.get("NICO_ALLOW_FIVE_TUPLE_NSG") != "1":
            raise ValueError("set NICO_ALLOW_FIVE_TUPLE_NSG=1 only after approving the NSG change")
        site = str(uuid.UUID(required("NICO_FIVE_TUPLE_SITE_ID")))
        instance_ids = [str(uuid.UUID(required(f"NICO_FIVE_TUPLE_INSTANCE_{name}"))) for name in ("A", "B")]
        hosts = [ipv4(f"NICO_FIVE_TUPLE_HOST_{name}") for name in ("A", "B")]
        local_source = ipv4("NICO_FIVE_TUPLE_LOCAL_SOURCE")
        nat_source = ipv4("NICO_FIVE_TUPLE_NAT_SOURCE")
        user = required("NICO_FIVE_TUPLE_SSH_USER")
        gateway = required("NICO_FIVE_TUPLE_GATEWAY")
        interface = required("NICO_FIVE_TUPLE_GATEWAY_INTERFACE")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+", user) or not re.fullmatch(r"[A-Za-z0-9_.-]+", interface):
            raise ValueError("invalid SSH user or gateway interface")
        ssh_base(gateway)
        if len(set(hosts)) != 2 or len(set(instance_ids)) != 2 or nat_source in hosts or local_source in hosts:
            raise ValueError("sources and targets must be distinct")
        for instance_id, host in zip(instance_ids, hosts, strict=True):
            instance = nico("instance", "get", instance_id)
            if instance.get("siteId") != site or instance.get("status") != "Ready":
                raise RuntimeError("selected instance is not Ready at the selected site")
            if "networkSecurityGroupId" not in instance or "networkSecurityGroupInherited" not in instance:
                raise RuntimeError("instance NSG state is unavailable")
            if instance["networkSecurityGroupId"] is not None or instance["networkSecurityGroupInherited"] is not False:
                raise RuntimeError("selected instance already has an NSG")
            addresses = [ip for item in instance.get("interfaces") or [] for ip in item.get("ipAddresses") or []]
            if host not in addresses or not instance.get("machineId") or not instance.get("vpcId"):
                raise RuntimeError("instance does not report the selected host address, machine, and VPC")
            vpc = nico("vpc", "get", instance["vpcId"])
            if "networkSecurityGroupId" not in vpc or vpc["networkSecurityGroupId"] is not None:
                raise RuntimeError("selected VPC already has an NSG")
            machine = nico("machine", "get", instance["machineId"])
            dpus = machine.get("associatedDpuMachineIds") or []
            if len(dpus) != 1:
                raise RuntimeError("exactly one associated DPU per instance is required")
            target = {"instance": instance_id, "host": host, "dpu": dpus[0], "vpc": instance["vpcId"]}
            if dpu_state(site, target["dpu"], instance_id, host) is not None:
                raise RuntimeError("DPU already reports an NSG")
            targets.append(target)
        if len({target["vpc"] for target in targets}) != 1 or len({target["dpu"] for target in targets}) != 2:
            raise RuntimeError("targets must share a VPC and have distinct DPUs")

        baseline = {
            "protocol": "tcp",
            "source_ip": nat_source,
            "destination_ip": hosts[0],
            "source_port": SOURCE_PORT,
            "destination_port": PORT,
            "alternate": False,
        }
        variants = [
            ("protocol", "udp", {**baseline, "protocol": "udp"}),
            ("source_ip", hosts[1], {**baseline, "source_ip": hosts[1], "alternate": True}),
            ("destination_ip", hosts[1], {**baseline, "destination_ip": hosts[1]}),
            ("source_port", ALT_SOURCE_PORT, {**baseline, "source_port": ALT_SOURCE_PORT}),
            ("destination_port", ALT_PORT, {**baseline, "destination_port": ALT_PORT}),
        ]
        flows = [baseline, *(item[2] for item in variants)]
        alternate_target = f"{user}@{hosts[1]}"
        for host in hosts:
            responders.append(start_responder(f"{user}@{host}", host, [nat_source, hosts[1]]))

        def positive_controls() -> None:
            """Verify each flow reaches its intended responder with its exact tuple."""
            for flow in flows:
                result, peer = probe(
                    flow,
                    local_source=local_source,
                    gateway=gateway,
                    interface=interface,
                    alternate_target=alternate_target,
                )
                if result != "connected" or peer != f"{flow['source_ip']}:{flow['source_port']}":
                    raise RuntimeError("positive control failed or the target observed a different tuple")

        positive_controls()
        controls_ready = True
        group_id = str(uuid.uuid4())
        group_name = f"isv-five-tuple-{group_id}"
        path = Path(required("NICO_FIVE_TUPLE_JOURNAL")).expanduser()
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        journal = os.fdopen(fd, "w", encoding="utf-8")

        def record(event: str, **details: Any) -> None:
            """Persist recovery information before each potentially ambiguous mutation."""
            journal.write(
                json.dumps(
                    {
                        "event": event,
                        "nsg_id": group_id,
                        "nsg_name": group_name,
                        "site_id": site,
                        "instances": instance_ids,
                        **details,
                    }
                )
                + "\n"
            )
            journal.flush()
            os.fsync(journal.fileno())

        rules = [policy_rule(baseline, "PERMIT", 100, "baseline")]
        rules.extend(
            policy_rule(flow, "DENY", 110 + index, dimension) for index, (dimension, _, flow) in enumerate(variants)
        )
        for direction in ("INGRESS", "EGRESS"):
            for prefix, version in (("0.0.0.0/0", "ipv4"), ("::/0", "ipv6")):
                rules.append(
                    {
                        "name": f"allow-{direction.lower()}-{version}",
                        "direction": direction,
                        "protocol": "ANY",
                        "action": "PERMIT",
                        "sourcePrefix": prefix,
                        "destinationPrefix": prefix,
                        "priority": 59000 + len(rules),
                    }
                )
        record("creating")
        mutation_attempted = True
        mutation_uncertain = True
        group = nico(
            "network-security-group",
            "create",
            body={
                "id": group_id,
                "name": group_name,
                "siteId": site,
                "statefulEgress": False,
                "rules": rules,
            },
        )
        record("create_response", returned_nsg_id=group.get("id"), returned_name=group.get("name"))
        if group.get("id") != group_id or group.get("name") != group_name:
            raise RuntimeError("created NSG did not match the requested identity")
        group_created = True
        mutation_uncertain = False
        record("created")
        deadline = time.monotonic() + NSG_READY_TIMEOUT_SECONDS
        last_status = "unknown"
        while time.monotonic() < deadline:
            group = nico("network-security-group", "get", group_id)
            status = group.get("status")
            last_status = status if status in ("Pending", "Provisioning", "Ready", "Error", "Deleting") else "unknown"
            if status == "Ready":
                break
            if status in ("Error", "Deleting"):
                raise RuntimeError("test NSG did not become Ready")
            time.sleep(POLL_SECONDS)
        else:
            raise TimeoutError(f"test NSG did not become Ready (last status: {last_status})")
        for target in targets:
            group = nico("network-security-group", "get", group_id)
            verify_policy(group, group_id, group_name, site, rules)
            current = nico("instance", "get", target["instance"])
            vpc = nico("vpc", "get", target["vpc"])
            if (
                "networkSecurityGroupId" not in current
                or "networkSecurityGroupInherited" not in current
                or "networkSecurityGroupId" not in vpc
                or current["networkSecurityGroupId"] is not None
                or current["networkSecurityGroupInherited"] is not False
                or vpc["networkSecurityGroupId"] is not None
            ):
                raise RuntimeError("instance or VPC NSG changed during preflight")
            record(f"attaching:{target['instance']}")
            mutation_uncertain = True
            nico("instance", "update", target["instance"], body={"networkSecurityGroupId": group_id})
            mutation_uncertain = False
        wait_for_state(site, targets, group_id)
        record("attached")
        baseline_result, baseline_peer = probe(
            baseline,
            local_source=local_source,
            gateway=gateway,
            interface=interface,
            alternate_target=alternate_target,
        )
        if baseline_result == "connected" and baseline_peer != f"{nat_source}:{SOURCE_PORT}":
            raise RuntimeError("baseline responder observed an unexpected source tuple")
        output["baseline"] = {key: value for key, value in baseline.items() if key != "alternate"}
        output["baseline"]["result"] = baseline_result
        output["variants"] = []
        for dimension, value, flow in variants:
            result, _ = probe(
                flow,
                local_source=local_source,
                gateway=gateway,
                interface=interface,
                alternate_target=alternate_target,
            )
            output["variants"].append({"dimension": dimension, "value": value, "result": result})
        output["success"] = True
    except (Exception, KeyboardInterrupt) as exc:
        output["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
        cleanup_errors: list[str] = []
        if mutation_attempted:
            if not group_created:
                cleanup_errors.append(f"NSG creation outcome is uncertain; inspect recovery journal for {group_id}")
            else:
                for target in targets:
                    try:
                        instance = nico("instance", "get", target["instance"])
                        if "networkSecurityGroupId" not in instance:
                            raise RuntimeError("instance NSG state is unavailable")
                        current = instance["networkSecurityGroupId"]
                        if current == group_id:
                            record(f"detaching:{target['instance']}")
                            nico("instance", "update", target["instance"], body={"networkSecurityGroupId": ""})
                        elif current is not None:
                            raise RuntimeError("instance NSG changed concurrently; refusing to overwrite it")
                    except Exception as exc:
                        cleanup_errors.append(f"{target['instance']}: {type(exc).__name__}: {exc}")
                if mutation_uncertain:
                    cleanup_errors.append("an attach outcome is uncertain; inspect the recovery journal")
            if group_created and not cleanup_errors:
                try:
                    wait_for_state(site, targets, None)
                    if controls_ready:
                        deadline = time.monotonic() + TIMEOUT_SECONDS
                        while True:
                            try:
                                positive_controls()
                                break
                            except (RuntimeError, TimeoutError, subprocess.TimeoutExpired):
                                if time.monotonic() >= deadline:
                                    raise RuntimeError("post-detach traffic controls did not recover") from None
                                time.sleep(POLL_SECONDS)
                    existing = nico("network-security-group", "get", group_id)
                    if existing.get("id") != group_id or existing.get("name") != group_name:
                        raise RuntimeError("test NSG identity changed; refusing to delete it")
                    record("deleting")
                    nico("network-security-group", "delete", group_id)
                    record("delete_requested")
                    wait_for_nsg_deletion(group_id)
                    record("cleaned")
                except Exception as exc:
                    cleanup_errors.append(f"{type(exc).__name__}: {exc}; inspect recovery journal for NSG {group_id}")
        for process in responders:
            try:
                stop(process)
            except Exception as exc:
                cleanup_errors.append(f"could not stop listener: {type(exc).__name__}")
        if journal is not None:
            journal.close()
        if cleanup_errors:
            output["success"] = False
            output["cleanup_errors"] = cleanup_errors
            output.setdefault("error", "cleanup was not verified")
    print(json.dumps(output))
    return 0 if output["success"] else 1


if __name__ == "__main__":
    signal.signal(signal.SIGINT, interrupted)
    signal.signal(signal.SIGTERM, interrupted)
    sys.exit(main())
