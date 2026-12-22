#!/usr/bin/env python3
"""
Alpha Orbit: Quality Profile & Download-Handling Configuration Helper

Configures Radarr and Sonarr quality profiles by name (never hard-coded IDs):
  - Medium: bounded 720p (upgradeAllowed=false)
  - High: bounded 1080p (upgradeAllowed=false)
  - Ultra 4K HDR: bounded 2160p (upgradeAllowed=false)

Also inspects/sets Completed Download Handling so orbit-worker gates imports.
Defaults to --dry-run; pass --apply to make API updates.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple


PROFILE_SPECS: List[Tuple[str, Tuple[str, ...]]] = [
    ("Medium", ("WEBDL-720p", "WEBRip-720p", "Bluray-720p", "HDTV-720p")),
    ("High", ("WEBDL-1080p", "WEBRip-1080p", "Bluray-1080p", "HDTV-1080p")),
    ("Ultra 4K HDR", ("WEBDL-2160p", "WEBRip-2160p", "Bluray-2160p", "Remux-2160p")),
]


def load_env(env_file: Optional[str]) -> Dict[str, str]:
    values = dict(os.environ)
    if env_file and os.path.isfile(env_file):
        with open(env_file, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                values.setdefault(k.strip(), v.strip().strip('"').strip("'"))
    return values


def api_request(
    method: str, base_url: str, path: str, api_key: str, payload: Any = None
) -> Any:
    headers = {"Accept": "application/json", "X-Api-Key": api_key}
    data = None
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}{path}", data=data, headers=headers, method=method
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        raw = resp.read().decode("utf-8").strip()
        return json.loads(raw) if raw else None


def build_profile_payload(
    template_profile: Dict[str, Any], name: str, allowed_quality_names: Tuple[str, ...]
) -> Dict[str, Any]:
    allowed_set = {q.lower() for q in allowed_quality_names}
    items = []
    cutoff_id: Optional[int] = None

    for item in template_profile.get("items", []):
        copied = json.loads(json.dumps(item))
        sub_items = copied.get("items") or []
        if sub_items:
            matched_group = False
            for sub in sub_items:
                q_name = str((sub.get("quality") or {}).get("name") or "").lower()
                if q_name in allowed_set:
                    matched_group = True
            copied["allowed"] = matched_group
            if matched_group and cutoff_id is None and copied.get("id") is not None:
                cutoff_id = int(copied["id"])
        else:
            q_obj = copied.get("quality") or {}
            q_name = str(q_obj.get("name") or "").lower()
            matched = q_name in allowed_set
            copied["allowed"] = matched
            if matched and cutoff_id is None and q_obj.get("id") is not None:
                cutoff_id = int(q_obj["id"])
        items.append(copied)

    if cutoff_id is None:
        cutoff_id = int(template_profile.get("cutoff") or 1)

    payload = {
        "name": name,
        "upgradeAllowed": False,
        "cutoff": cutoff_id,
        "items": items,
        "minFormatScore": 0,
        "cutoffFormatScore": 0,
        "minUpgradeFormatScore": max(1, int(template_profile.get("minUpgradeFormatScore") or 1)),
        "formatItems": json.loads(json.dumps(template_profile.get("formatItems") or [])),
    }
    if "language" in template_profile:
        payload["language"] = template_profile["language"]
    return payload


def sync_arr_profiles(app_name: str, base_url: str, api_key: str, apply_changes: bool) -> None:
    if not api_key:
        print(f"[{app_name}] Skipping: API key not configured.")
        return

    profiles = api_request("GET", base_url, "/api/v3/qualityprofile", api_key)
    if not isinstance(profiles, list) or not profiles:
        print(f"[{app_name}] No existing quality profiles found to clone schema.")
        return

    by_name = {str(p.get("name") or "").lower(): p for p in profiles}
    template = profiles[0]

    for profile_name, quality_names in PROFILE_SPECS:
        desired = build_profile_payload(template, profile_name, quality_names)
        existing = by_name.get(profile_name.lower())
        if existing is None:
            if apply_changes:
                created = api_request(
                    "POST", base_url, "/api/v3/qualityprofile", api_key, payload=desired
                )
                print(f"[{app_name}] Created profile '{profile_name}' (id={created.get('id')}, upgradeAllowed=False)")
            else:
                print(f"[{app_name}] [dry-run] Would create profile '{profile_name}' (upgradeAllowed=False)")
        else:
            desired["id"] = existing["id"]
            if apply_changes:
                api_request(
                    "PUT",
                    base_url,
                    f"/api/v3/qualityprofile/{existing['id']}",
                    api_key,
                    payload=desired,
                )
                print(f"[{app_name}] Updated profile '{profile_name}' (id={existing['id']}, upgradeAllowed=False)")
            else:
                print(
                    f"[{app_name}] [dry-run] Profile '{profile_name}' exists (id={existing['id']}, "
                    f"upgradeAllowed={existing.get('upgradeAllowed')})"
                )

    # Check Completed Download Handling configuration
    dl_cfg = api_request("GET", base_url, "/api/v3/config/downloadclient", api_key)
    if isinstance(dl_cfg, dict):
        enabled = bool(dl_cfg.get("enableCompletedDownloadHandling", True))
        if enabled:
            if apply_changes:
                dl_cfg["enableCompletedDownloadHandling"] = False
                api_request(
                    "PUT",
                    base_url,
                    f"/api/v3/config/downloadclient/{dl_cfg['id']}",
                    api_key,
                    payload=dl_cfg,
                )
                print(f"[{app_name}] Disabled Completed Download Handling (worker-gated imports active).")
            else:
                print(
                    f"[{app_name}] [dry-run] Would disable Completed Download Handling "
                    "(currently enabled=True)."
                )
        else:
            print(f"[{app_name}] Completed Download Handling already disabled.")


def main() -> int:
    parser = argparse.ArgumentParser(description="Configure Alpha Orbit Radarr/Sonarr quality profiles")
    parser.add_argument("--env-file", default=".env", help="Path to .env file")
    parser.add_argument("--apply", action="store_true", help="Apply profile changes (default is dry-run)")
    parser.add_argument("--radarr-url", default=None)
    parser.add_argument("--sonarr-url", default=None)
    args = parser.parse_args()

    env = load_env(args.env_file)
    radarr_url = args.radarr_url or env.get("RADARR_HOST_URL", "http://127.0.0.1:7878")
    sonarr_url = args.sonarr_url or env.get("SONARR_HOST_URL", "http://127.0.0.1:8989")

    try:
        sync_arr_profiles("Radarr", radarr_url, env.get("RADARR_API_KEY", ""), args.apply)
        sync_arr_profiles("Sonarr", sonarr_url, env.get("SONARR_API_KEY", ""), args.apply)
    except urllib.error.URLError as exc:
        print(f"ERROR: Could not reach Arr API: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
