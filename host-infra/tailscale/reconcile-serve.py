#!/usr/bin/env python3
"""
Shared Host Tailscale Serve Reconciler

Idempotently reconciles private HTTPS Tailscale Serve mappings defined in a
shared host service registry without touching unrelated Serve mappings, Caddy
on port 443, or Tailscale enrollment state.

Usage:
  reconcile-serve.py --registry /etc/tailscale-serve/service-registry.json [--dry-run]
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


LOOPBACK_BACKEND_RE = re.compile(r"^http://127\.0\.0\.1:([1-9][0-9]{0,4})/?$")
MIN_PRIVATE_SERVE_PORT = 8443
MAX_PRIVATE_SERVE_PORT = 8499


def run_tailscale(tailscale_bin: str, args: List[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [tailscale_bin, *args],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def get_host_fqdn(tailscale_bin: str) -> str:
    proc = run_tailscale(tailscale_bin, ["status", "--json"])
    if proc.returncode != 0:
        raise RuntimeError(
            f"tailscale status --json failed (rc={proc.returncode}): {proc.stderr.strip()}"
        )
    data = json.loads(proc.stdout)
    self_info = data.get("Self") or {}
    dns_name = str(self_info.get("DNSName") or "").strip().rstrip(".")
    if not dns_name:
        raise RuntimeError("tailscale status --json did not return Self.DNSName (enable MagicDNS).")
    return dns_name


def get_serve_status(tailscale_bin: str) -> Dict[str, Any]:
    proc = run_tailscale(tailscale_bin, ["serve", "status", "--json"])
    if proc.returncode != 0:
        raise RuntimeError(
            f"tailscale serve status --json failed (rc={proc.returncode}): {proc.stderr.strip()}"
        )
    raw = proc.stdout.strip()
    if not raw:
        return {}
    parsed = json.loads(raw)
    return parsed if isinstance(parsed, dict) else {}


def validate_registry_entry(entry: Dict[str, Any]) -> Tuple[str, int, str, bool]:
    name = str(entry.get("name") or "").strip()
    if not name:
        raise ValueError("Registry entry missing 'name'")

    port = int(entry["https_port"])
    if port == 443 or port < MIN_PRIVATE_SERVE_PORT or port > MAX_PRIVATE_SERVE_PORT:
        raise ValueError(
            f"Service '{name}' port {port} is outside allowed private Serve range "
            f"{MIN_PRIVATE_SERVE_PORT}-{MAX_PRIVATE_SERVE_PORT} (port 443 is reserved for Caddy)"
        )

    backend = str(entry.get("backend") or "").strip().rstrip("/")
    m = LOOPBACK_BACKEND_RE.match(backend)
    if not m or int(m.group(1)) > 65535:
        raise ValueError(
            f"Service '{name}' backend '{backend}' must be an http://127.0.0.1:<port> loopback URL"
        )

    enabled = bool(entry.get("enabled", False))
    return name, port, backend, enabled


def current_proxy_target(serve_status: Dict[str, Any], fqdn: str, port: int) -> Optional[str]:
    web = serve_status.get("Web") or {}
    host_port_key = f"{fqdn}:{port}"
    entry = web.get(host_port_key)
    if not isinstance(entry, dict):
        return None
    handlers = entry.get("Handlers") or {}
    root = handlers.get("/")
    if not isinstance(root, dict):
        return None
    proxy = root.get("Proxy")
    return str(proxy).rstrip("/") if proxy else None


def reconcile(
    registry_path: Path,
    *,
    tailscale_bin: str = "tailscale",
    dry_run: bool = False,
) -> Dict[str, Any]:
    raw_registry = json.loads(registry_path.read_text(encoding="utf-8"))
    services = raw_registry.get("services")
    if not isinstance(services, list):
        raise ValueError(f"Registry {registry_path} must contain a 'services' list")

    seen_ports = set()
    validated: List[Tuple[str, int, str, bool]] = []
    for entry in services:
        name, port, backend, enabled = validate_registry_entry(entry)
        if port in seen_ports:
            raise ValueError(f"Duplicate https_port {port} in registry {registry_path}")
        seen_ports.add(port)
        validated.append((name, port, backend, enabled))

    fqdn = get_host_fqdn(tailscale_bin)
    serve_status = get_serve_status(tailscale_bin)

    applied: List[Dict[str, Any]] = []
    unchanged: List[Dict[str, Any]] = []
    skipped_disabled: List[str] = []

    for name, port, backend, enabled in validated:
        if not enabled:
            skipped_disabled.append(name)
            continue

        existing = current_proxy_target(serve_status, fqdn, port)
        url = f"https://{fqdn}:{port}"
        if existing == backend:
            unchanged.append({"name": name, "url": url, "backend": backend})
            continue

        cmd_args = ["serve", "--bg", f"--https={port}", backend]
        if not dry_run:
            proc = run_tailscale(tailscale_bin, cmd_args)
            if proc.returncode != 0:
                raise RuntimeError(
                    f"Failed to configure Serve for {name} ({url} -> {backend}): "
                    f"{proc.stderr.strip() or proc.stdout.strip()}"
                )
        applied.append(
            {
                "name": name,
                "url": url,
                "backend": backend,
                "previous_backend": existing,
                "dry_run": dry_run,
            }
        )

    return {
        "fqdn": fqdn,
        "dry_run": dry_run,
        "applied": applied,
        "unchanged": unchanged,
        "skipped_disabled": skipped_disabled,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Idempotently reconcile shared host Tailscale Serve mappings."
    )
    parser.add_argument(
        "--registry",
        type=Path,
        default=Path("/etc/tailscale-serve/service-registry.json"),
        help="Path to shared service-registry.json",
    )
    parser.add_argument(
        "--tailscale-bin",
        default="tailscale",
        help="Path to tailscale CLI binary",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Check status and report actions without modifying Tailscale Serve",
    )
    args = parser.parse_args(argv)

    try:
        summary = reconcile(
            args.registry,
            tailscale_bin=args.tailscale_bin,
            dry_run=args.dry_run,
        )
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
