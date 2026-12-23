from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import tempfile
import unittest


REPO_ROOT = Path(__file__).resolve().parent.parent
RECONCILE_PATH = REPO_ROOT / "host-infra" / "tailscale" / "reconcile-serve.py"
REGISTRY_DEFAULT = REPO_ROOT / "host-infra" / "tailscale" / "service-registry.json"

spec = importlib.util.spec_from_file_location("reconcile_serve", RECONCILE_PATH)
assert spec and spec.loader
reconcile_serve = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reconcile_serve)


def _write_mock_tailscale(tmp_dir: Path, initial_serve: dict) -> tuple[Path, Path, Path]:
    state_file = tmp_dir / "serve_state.json"
    calls_file = tmp_dir / "calls.log"
    state_file.write_text(json.dumps(initial_serve), encoding="utf-8")
    calls_file.write_text("", encoding="utf-8")

    mock_bin = tmp_dir / "mock_tailscale.py"
    mock_bin.write_text(
        f"""#!/usr/bin/env python3
import json, sys
from pathlib import Path

state_file = Path({str(state_file)!r})
calls_file = Path({str(calls_file)!r})
args = sys.argv[1:]
with calls_file.open("a", encoding="utf-8") as fh:
    fh.write(" ".join(args) + "\\n")

fqdn = "alpha-host.tail99999.ts.net"
if args == ["status", "--json"]:
    print(json.dumps({{"Self": {{"DNSName": fqdn + ".", "Online": True}}}}))
    sys.exit(0)

if args == ["serve", "status", "--json"]:
    print(state_file.read_text(encoding="utf-8"))
    sys.exit(0)

if len(args) == 4 and args[0] == "serve" and args[1] == "--bg" and args[2].startswith("--https="):
    port = args[2].split("=", 1)[1]
    backend = args[3]
    st = json.loads(state_file.read_text(encoding="utf-8"))
    web = st.setdefault("Web", {{}})
    web[f"{{fqdn}}:{{port}}"] = {{"Handlers": {{"/": {{"Proxy": backend}}}}}}
    state_file.write_text(json.dumps(st), encoding="utf-8")
    sys.exit(0)

print(f"unexpected args: {{args}}", file=sys.stderr)
sys.exit(2)
""",
        encoding="utf-8",
    )
    mock_bin.chmod(0o755)
    return mock_bin, state_file, calls_file


class ReconcileServeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_applies_enabled_preserves_unrelated_and_is_idempotent(self) -> None:
        unrelated = {
            "Web": {
                "alpha-host.tail99999.ts.net:8490": {
                    "Handlers": {"/": {"Proxy": "http://127.0.0.1:9999"}}
                }
            }
        }
        mock_bin, state_file, calls_file = _write_mock_tailscale(self.root, unrelated)

        # First run: applies Jellyfin (8443), Seerr (8444), and Pulse (8446); skips disabled Immich (8445)
        res1 = reconcile_serve.reconcile(REGISTRY_DEFAULT, tailscale_bin=str(mock_bin))
        self.assertEqual(res1["fqdn"], "alpha-host.tail99999.ts.net")
        self.assertEqual([a["name"] for a in res1["applied"]], ["jellyfin", "seerr", "pulse"])
        self.assertEqual(res1["skipped_disabled"], ["immich"])

        state_after = json.loads(state_file.read_text(encoding="utf-8"))
        # Unrelated port 8490 must remain untouched
        self.assertIn("alpha-host.tail99999.ts.net:8490", state_after["Web"])
        self.assertIn("alpha-host.tail99999.ts.net:8443", state_after["Web"])
        self.assertIn("alpha-host.tail99999.ts.net:8444", state_after["Web"])
        self.assertIn("alpha-host.tail99999.ts.net:8446", state_after["Web"])
        self.assertNotIn("alpha-host.tail99999.ts.net:8445", state_after["Web"])

        # Never invoked 'serve reset'
        calls = calls_file.read_text(encoding="utf-8")
        self.assertNotIn("reset", calls)

        # Second run: fully idempotent (0 applied, 3 unchanged)
        res2 = reconcile_serve.reconcile(REGISTRY_DEFAULT, tailscale_bin=str(mock_bin))
        self.assertEqual(res2["applied"], [])
        self.assertEqual([u["name"] for u in res2["unchanged"]], ["jellyfin", "seerr", "pulse"])

    def test_dry_run_makes_no_mutations(self) -> None:
        mock_bin, state_file, calls_file = _write_mock_tailscale(self.root, {})
        res = reconcile_serve.reconcile(REGISTRY_DEFAULT, tailscale_bin=str(mock_bin), dry_run=True)
        self.assertEqual(len(res["applied"]), 3)
        self.assertTrue(all(a["dry_run"] for a in res["applied"]))
        self.assertEqual(json.loads(state_file.read_text(encoding="utf-8")), {})
        self.assertNotIn("serve --bg", calls_file.read_text(encoding="utf-8"))

    def test_rejects_port_443_and_non_loopback_backend(self) -> None:
        mock_bin, _, _ = _write_mock_tailscale(self.root, {})
        bad_port_reg = self.root / "bad_port.json"
        bad_port_reg.write_text(
            json.dumps(
                {
                    "services": [
                        {
                            "name": "conflict",
                            "https_port": 443,
                            "backend": "http://127.0.0.1:8096",
                            "enabled": True,
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaises(ValueError):
            reconcile_serve.reconcile(bad_port_reg, tailscale_bin=str(mock_bin))

        bad_host_reg = self.root / "bad_host.json"
        bad_host_reg.write_text(
            json.dumps(
                {
                    "services": [
                        {
                            "name": "remote",
                            "https_port": 8446,
                            "backend": "http://10.0.0.5:8096",
                            "enabled": True,
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        with self.assertRaises(ValueError):
            reconcile_serve.reconcile(bad_host_reg, tailscale_bin=str(mock_bin))


if __name__ == "__main__":
    unittest.main()
