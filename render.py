#!/usr/bin/env python3
"""Render cluster.env parameters into concrete config files under build/.

Pure data validation and substitution only (zero shell/CLI execution, zero network calls):
  - Reads KEY=VALUE entries from cluster.env (or a path passed as argv[1]).
  - Validates CIDR, IPv4 addresses, subnet membership, duplicate IPs, ports, and booleans.
  - Derives CLUSTER_SUBNET_ADDR, WORKER_REPLICAS, and NGINX_WORKER_ALLOW_LINES.
  - Replaces {{KEY}} placeholders across talos/, cilium/, netboot/, substrate/
    into build/ (skipping .DS_Store and raw certificate/key files).
  - Fails loudly if any {{KEY}} is undefined, empty, or unresolved.
"""

import ipaddress
from pathlib import Path
import re
import shutil
import sys

ROOT = Path(__file__).resolve().parent
SOURCE_DIRS = ("talos", "cilium", "netboot", "substrate")
SKIP_NAMES = {".DS_Store"}
SKIP_SUFFIXES = {".crt", ".key", ".pem", ".env"}
PORT_KEYS = ("NETBOOT_HTTP_PORT", "POSTGRES_PORT", "RUSTFS_PORT", "RUSTFS_CONSOLE_PORT")
LINE_RE = re.compile(r"^([A-Z][A-Z0-9_]*)=(.*)$")
TOKEN_RE = re.compile(r"\{\{([A-Z][A-Z0-9_]*)\}\}")


def validate_values(values: dict[str, str]) -> None:
    try:
        network = ipaddress.IPv4Network(values["CLUSTER_SUBNET"], strict=True)
    except (KeyError, ValueError) as exc:
        sys.exit(f"error: CLUSTER_SUBNET must be a valid IPv4 CIDR (e.g. 10.0.2.0/24): {exc}")

    seen_ips: dict[str, str] = {}
    cluster_ip_entries = [
        ("GATEWAY_IP", values.get("GATEWAY_IP", "")),
        ("CONTROLPLANE_IP", values.get("CONTROLPLANE_IP", "")),
    ]
    for idx, ip in enumerate(values.get("WORKER_IPS", "").split(), 1):
        cluster_ip_entries.append((f"WORKER_IPS[{idx}]", ip))

    for label, raw_ip in cluster_ip_entries:
        try:
            addr = ipaddress.IPv4Address(raw_ip)
        except ValueError:
            sys.exit(f"error: {label} is not a valid IPv4 address: {raw_ip!r}")
        if addr not in network:
            sys.exit(f"error: {label} ({addr}) is outside CLUSTER_SUBNET ({network})")
        if raw_ip in seen_ips:
            sys.exit(f"error: duplicate IP {raw_ip} used by both {seen_ips[raw_ip]} and {label}")
        seen_ips[raw_ip] = label

    # SPARK_IP may live in CLUSTER_SUBNET or on any other routed subnet/VLAN,
    # so validate IPv4 syntax and non-collision without requiring subnet membership.
    raw_spark_ip = values.get("SPARK_IP", "")
    try:
        ipaddress.IPv4Address(raw_spark_ip)
    except ValueError:
        sys.exit(f"error: SPARK_IP is not a valid IPv4 address: {raw_spark_ip!r}")
    if raw_spark_ip in seen_ips:
        sys.exit(f"error: duplicate IP {raw_spark_ip} used by both {seen_ips[raw_spark_ip]} and SPARK_IP")

    for key in PORT_KEYS:
        raw_port = values.get(key, "")
        if not raw_port.isdigit() or not (1 <= int(raw_port) <= 65535):
            sys.exit(f"error: {key} must be a TCP/UDP port in 1..65535, got {raw_port!r}")

    for wipe_key in ("TALOS_CONTROLPLANE_WIPE", "TALOS_WORKER_WIPE"):
        wipe = values.get(wipe_key, "")
        if wipe not in ("true", "false"):
            sys.exit(f"error: {wipe_key} must be 'true' or 'false', got {wipe!r}")


def load_env(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    for lineno, raw in enumerate(path.read_text().splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = LINE_RE.match(line)
        if not m:
            sys.exit(f"error: {path}:{lineno}: invalid syntax: {raw}")
        key, val = m.group(1), m.group(2).strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        if val.startswith("${"):
            continue
        values[key] = val

    validate_values(values)

    values["CLUSTER_SUBNET_ADDR"] = values["CLUSTER_SUBNET"].split("/", 1)[0]
    worker_ips = values["WORKER_IPS"].split()
    worker_names = values["WORKER_NAMES"].split()
    if not worker_ips:
        sys.exit("error: WORKER_IPS must contain at least one IP")
    if len(worker_ips) != len(worker_names):
        sys.exit(
            f"error: WORKER_NAMES ({len(worker_names)}) and WORKER_IPS ({len(worker_ips)}) "
            "must have the same number of entries"
        )
    values["WORKER_REPLICAS"] = str(len(worker_ips))
    values["WORKER_IPS_CSV"] = ",".join(worker_ips)
    values["NGINX_WORKER_ALLOW_LINES"] = "\n".join(f"allow {ip};" for ip in worker_ips)
    return values


def render_text(text: str, values: dict[str, str], src: Path) -> str:
    out_lines: list[str] = []
    for lineno, line in enumerate(text.splitlines(keepends=True), 1):
        indent = line[: len(line) - len(line.lstrip(" "))]

        def replace(match: re.Match[str]) -> str:
            key = match.group(1)
            if key not in values or values[key] == "":
                sys.exit(f"error: {src}:{lineno}: undefined or empty parameter {{{{{key}}}}}")
            val = values[key]
            if "\n" in val:
                return val.replace("\n", "\n" + indent)
            return val

        rendered = TOKEN_RE.sub(replace, line)
        if "{{" in rendered or "}}" in rendered:
            sys.exit(f"error: {src}:{lineno}: unresolved template braces in {rendered.strip()!r}")
        out_lines.append(rendered)
    return "".join(out_lines)


def main() -> None:
    env_path = Path(sys.argv[1]).resolve() if len(sys.argv) > 1 else ROOT / "cluster.env"
    out_dir = Path(sys.argv[2]).resolve() if len(sys.argv) > 2 else ROOT / "build"

    values = load_env(env_path)
    if out_dir.exists():
        shutil.rmtree(out_dir)

    rendered_count = 0
    for dirname in SOURCE_DIRS:
        src_root = ROOT / dirname
        for src in sorted(src_root.rglob("*")):
            if src.is_dir() or src.name in SKIP_NAMES or src.suffix in SKIP_SUFFIXES:
                continue
            rel = src.relative_to(ROOT)
            dst = out_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            dst.write_text(render_text(src.read_text(), values, rel))
            print(f"rendered {dst.relative_to(ROOT) if dst.is_relative_to(ROOT) else dst}")
            rendered_count += 1

    print(f"done: rendered {rendered_count} files from {env_path.name} into {out_dir}")


if __name__ == "__main__":
    main()
