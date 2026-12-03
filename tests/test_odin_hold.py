import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from threading import Thread

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "skills" / "odin" / "scripts"
TEMPLATE_PATH = REPO_ROOT / "skills" / "odin" / "references" / "state-template.html"


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _make_state_file(
    states_dir: Path,
    slug: str,
    branch: str = "feat/sample-task",
    worktree: str = "/tmp/sample-repo",
    app_port: str = "8081",
    backend_port: str = "3002",
) -> Path:
    html = (
        TEMPLATE_PATH.read_text(encoding="utf-8")
        .replace("feat/<task-slug>", branch)
        .replace("<Task Name>", f"Task {slug}")
        .replace("<task-slug>", slug)
        .replace("<absolute-worktree-path>", worktree)
        .replace("<app-port>", app_port)
        .replace("<backend-port>", backend_port)
        .replace("<session-id>", "test-session-1234")
    )
    out = states_dir / f"{slug}.html"
    out.write_text(html, encoding="utf-8")
    return out


class TestOdinTicketHoldState(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if str(SCRIPTS_DIR) not in sys.path:
            sys.path.insert(0, str(SCRIPTS_DIR))
        cls.state_mod = _load_module("odin_state_hold_test", SCRIPTS_DIR / "odin-state.py")
        cls.server_mod = _load_module("odin_server_hold_test", SCRIPTS_DIR / "odin-server.py")

    def _run_cli(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(SCRIPTS_DIR / "odin-state.py"), *args],
            capture_output=True,
            text=True,
            check=False,
        )

    def test_hold_and_resume_cli_stops_watcher_and_preserves_phase(self):
        with tempfile.TemporaryDirectory() as tmp:
            states_dir = Path(tmp) / "odin-states"
            states_dir.mkdir(parents=True)
            html_file = _make_state_file(states_dir, "sample-hold-ticket")

            # Advance ticket to Phase 3 (heimdall-validation: awaiting_human)
            r1 = self._run_cli("update-phase", "--file", str(html_file), "--phase", "huginn", "--status", "done")
            self.assertEqual(r1.returncode, 0, r1.stderr)
            r2 = self._run_cli("update-phase", "--file", str(html_file), "--phase", "thor", "--status", "done")
            self.assertEqual(r2.returncode, 0, r2.stderr)
            r3 = self._run_cli("update-phase", "--file", str(html_file), "--phase", "heimdall", "--status", "awaiting_human")
            self.assertEqual(r3.returncode, 0, r3.stderr)

            # Arm a live wait-for-human watcher subprocess
            watcher_proc = subprocess.Popen(
                [
                    sys.executable,
                    str(SCRIPTS_DIR / "odin-state.py"),
                    "wait-for-human",
                    "--file",
                    str(html_file),
                    "--phase",
                    "heimdall-validation",
                    "--poll-interval",
                    "0.1",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            watcher_json = states_dir / ".odin-watcher-sample-hold-ticket.json"
            try:
                deadline = time.time() + 5.0
                while time.time() < deadline and not watcher_json.exists():
                    time.sleep(0.05)
                self.assertTrue(watcher_json.exists(), "watcher heartbeat file was not created")

                # Put ticket On Hold via CLI
                hold_res = self._run_cli(
                    "hold",
                    "--file",
                    str(html_file),
                    "--reason",
                    "Waiting on team design discussion",
                )
                self.assertEqual(hold_res.returncode, 0, hold_res.stderr)
                hold_payload = json.loads(hold_res.stdout)
                self.assertTrue(hold_payload["ok"])
                self.assertTrue(hold_payload["onHold"])
                self.assertEqual(hold_payload["heldPhase"], "heimdall-validation")
                self.assertTrue(hold_payload["watcherResult"]["stopped"])

                watcher_proc.wait(timeout=5)
                self.assertFalse(watcher_json.exists())
            finally:
                if watcher_proc.poll() is None:
                    watcher_proc.terminate()
                    watcher_proc.wait(timeout=3)
                if watcher_proc.stdout:
                    watcher_proc.stdout.close()
                if watcher_proc.stderr:
                    watcher_proc.stderr.close()

            # Verify HTML & ledger preserve phase statuses while marking ticket On Hold
            content = html_file.read_text(encoding="utf-8")
            self.assertIn('data-on-hold="true"', content)
            self.assertIn("⏸️ [ON HOLD]", content)
            self.assertIn('id="odin-on-hold-banner"', content)
            self.assertIn("Waiting on team design discussion", content)
            self.assertIn('<section id="heimdall-validation" data-status="awaiting_human">', content)
            self.assertIn("Pause All Watchers", content)

            # Resume via CLI with team decision notes
            resume_res = self._run_cli(
                "resume",
                "--file",
                str(html_file),
                "--notes",
                "Team agreed to proceed with option B",
            )
            self.assertEqual(resume_res.returncode, 0, resume_res.stderr)
            resume_payload = json.loads(resume_res.stdout)
            self.assertTrue(resume_payload["ok"])
            self.assertFalse(resume_payload["onHold"])
            self.assertEqual(resume_payload["heldPhase"], "heimdall-validation")

            prompt = resume_payload["resumePrompt"]
            self.assertIn("/odin", prompt)
            self.assertIn("sample-hold-ticket.html", prompt)
            self.assertIn("heimdall-validation", prompt)
            self.assertIn("feat/sample-task", prompt)
            self.assertIn("Waiting on team design discussion", prompt)
            self.assertIn("Team agreed to proceed with option B", prompt)

            content_after = html_file.read_text(encoding="utf-8")
            self.assertNotIn('data-on-hold="true"', content_after)
            self.assertNotIn('id="odin-on-hold-banner"', content_after)
            self.assertIn("❓ [OPEN QUESTIONS]", content_after)
            self.assertIn("Resumed from On Hold: Team agreed to proceed with option B", content_after)

    def test_server_discovery_sort_priority_and_collision_exclusion(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            states_dir = root / "odin-states"
            states_dir.mkdir(parents=True)

            active_file = _make_state_file(states_dir, "active-ticket", branch="feat/a", worktree="/tmp/shared-wt", app_port="8081")
            held_file = _make_state_file(states_dir, "held-ticket", branch="feat/b", worktree="/tmp/shared-wt", app_port="8081")
            done_file = _make_state_file(states_dir, "done-ticket", branch="feat/c", worktree="/tmp/done-wt", app_port="8082")

            self.state_mod.hold_ticket(held_file, reason="Pending architecture review")
            for pk in ("huginn", "thor", "heimdall", "hlidskjalf", "human"):
                self._run_cli("update-phase", "--file", str(done_file), "--phase", pk, "--status", "done")

            orig_root = self.server_mod.ROOT_DIR
            orig_listeners = self.server_mod.get_listening_ports
            try:
                self.server_mod.ROOT_DIR = str(root)
                # 1. Ports NOT live: held ticket must NOT cause port or worktree collision warnings
                self.server_mod.get_listening_ports = lambda: {}
                projects = self.server_mod.discover_projects(force=True)
                by_slug = {p["slug"]: p for p in projects}

                self.assertEqual(by_slug["held-ticket"]["overallStatus"], "on_hold")
                self.assertTrue(by_slug["held-ticket"]["onHold"])
                self.assertFalse(by_slug["held-ticket"]["awaitingHuman"])
                self.assertEqual(by_slug["held-ticket"]["holdReason"], "Pending architecture review")
                self.assertEqual(by_slug["active-ticket"]["collisionWarning"], "")
                self.assertEqual(by_slug["held-ticket"]["collisionWarning"], "")

                # Sort priority: active (1) < on_hold (3) < done (4)
                self.assertLess(by_slug["active-ticket"]["sortPriority"], by_slug["held-ticket"]["sortPriority"])
                self.assertLess(by_slug["held-ticket"]["sortPriority"], by_slug["done-ticket"]["sortPriority"])

                # 2. Port 8081 IS live: held ticket with live port MUST surface port collision warning
                self.server_mod.get_listening_ports = lambda: {8081: {"pid": 99999, "command": "node"}}
                projects_live = self.server_mod.discover_projects(force=True)
                by_slug_live = {p["slug"]: p for p in projects_live}
                self.assertIn("Port :8081", by_slug_live["active-ticket"]["collisionWarning"])
                self.assertIn("Port :8081", by_slug_live["held-ticket"]["collisionWarning"])
            finally:
                self.server_mod.ROOT_DIR = orig_root
                self.server_mod.get_listening_ports = orig_listeners

    def test_mimir_audit_surfaces_checkpoint_deltas_from_on_hold_ticket(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            states_dir = root / "odin-states"
            states_dir.mkdir(parents=True)
            html_file = _make_state_file(states_dir, "checkpoint-hold-ticket")

            # Ticket is at Phase 3, Hlidskjalf stays pending, checkpoint delta is proposed, then ticket is held
            self._run_cli("update-phase", "--file", str(html_file), "--phase", "huginn", "--status", "done")
            self._run_cli("update-phase", "--file", str(html_file), "--phase", "thor", "--status", "done")
            self._run_cli("update-phase", "--file", str(html_file), "--phase", "heimdall", "--status", "awaiting_human")
            dp = self._run_cli(
                "propose-delta",
                "--file",
                str(html_file),
                "--id",
                "delta-hold-checkpoint-01",
                "--category",
                "workflow",
                "--target-path",
                "skills/odin/SKILL.md",
                "--failure-pattern",
                "Pause checkpoint uncovered missing doc note",
                "--proposed-diff",
                "+ Document checkpoint guidance",
            )
            self.assertEqual(dp.returncode, 0, dp.stderr)
            self.state_mod.hold_ticket(html_file, reason="Paused after checkpoint retro", retro_requested=True)

            audit = self.state_mod.run_mimir_audit(str(root))
            delta_ids = [d["id"] for d in audit["mimir_synthesis"]["proposals"]]
            self.assertIn("delta-hold-checkpoint-01", delta_ids)

    def test_server_api_hold_immediate_retro_wakeup_and_resume(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            states_dir = root / "odin-states"
            states_dir.mkdir(parents=True)
            html_file = _make_state_file(states_dir, "api-hold-ticket")
            self._run_cli("update-phase", "--file", str(html_file), "--phase", "heimdall", "--status", "awaiting_human")

            orig_root = self.server_mod.ROOT_DIR
            orig_mod = self.server_mod._ODIN_STATE_MOD
            self.server_mod.ROOT_DIR = str(root)
            self.server_mod._ODIN_STATE_MOD = self.state_mod

            httpd = ThreadingHTTPServer(("127.0.0.1", 0), self.server_mod.OdinHTTPRequestHandler)
            port = httpd.server_address[1]
            t = Thread(target=httpd.serve_forever, daemon=True)
            t.start()

            def post_action(payload: dict) -> dict:
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/projects/action",
                    data=json.dumps(payload).encode("utf-8"),
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as resp:
                    return json.loads(resp.read().decode("utf-8"))

            try:
                rel_id = "odin-states/api-hold-ticket.html"

                # 1. With armed watcher + runRetro=True -> emits pause_with_retro wakeup event
                watcher_file = states_dir / ".odin-watcher-api-hold-ticket.json"
                watcher_file.write_text(json.dumps({"pid": os.getpid(), "status": "armed"}), encoding="utf-8")
                res_retro = post_action({
                    "action": "hold_ticket",
                    "id": rel_id,
                    "reason": "Need team sync",
                    "runRetro": True,
                    "stopPorts": True,
                })
                self.assertTrue(res_retro["ok"])
                self.assertEqual(res_retro["mode"], "pause_with_retro")
                self.assertEqual(res_retro["decision"], "pause_with_retro")
                wakeup_data = json.loads(Path(res_retro["wakeupFile"]).read_text(encoding="utf-8"))
                self.assertEqual(wakeup_data["decision"], "pause_with_retro")
                self.assertEqual(wakeup_data["holdReason"], "Need team sync")
                self.assertTrue(wakeup_data["stopPorts"])
                watcher_file.unlink(missing_ok=True)

                # 2. Immediate hold via API
                res_hold = post_action({
                    "action": "hold_ticket",
                    "id": rel_id,
                    "reason": "Parked pending sign-off",
                    "runRetro": False,
                })
                self.assertTrue(res_hold["ok"])
                self.assertEqual(res_hold["mode"], "immediate")
                self.assertTrue(res_hold["onHold"])

                # 3. Resume via API
                res_resume = post_action({
                    "action": "resume_ticket",
                    "id": rel_id,
                    "notes": "Approved by team",
                })
                self.assertTrue(res_resume["ok"])
                self.assertFalse(res_resume["onHold"])
                self.assertIn("/odin", res_resume["resumePrompt"])
                self.assertIn("Approved by team", res_resume["resumePrompt"])
            finally:
                httpd.shutdown()
                httpd.server_close()
                self.server_mod.ROOT_DIR = orig_root
                self.server_mod._ODIN_STATE_MOD = orig_mod


if __name__ == "__main__":
    unittest.main()
