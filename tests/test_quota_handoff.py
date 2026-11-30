#!/usr/bin/env python3
"""Unit and end-to-end subprocess tests for quota-handoff-guard."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

import quota_core as core  # noqa: E402


class QuotaCoreUnitTests(unittest.TestCase):
    def test_exact_threshold_boundaries(self):
        cfg = dict(core.DEFAULT_CONFIG)

        # 5h = 10.0% triggers (<= 10.0%), 10.1% does not.
        q_10 = core.AgentQuota(
            agent="antigravity",
            source="snapshot",
            five_hour=core.WindowQuota(remaining_pct=10.0, used_pct=90.0),
            weekly=core.WindowQuota(remaining_pct=50.0, used_pct=50.0),
            available=True,
        )
        ev_10 = core.evaluate_quota(q_10, cfg)
        self.assertTrue(ev_10.triggered)
        self.assertEqual(len(ev_10.reasons), 1)
        self.assertIn("5h remaining 10.0% <= 10.0%", ev_10.reasons[0])

        q_10_1 = core.AgentQuota(
            agent="antigravity",
            source="snapshot",
            five_hour=core.WindowQuota(remaining_pct=10.1, used_pct=89.9),
            weekly=core.WindowQuota(remaining_pct=50.0, used_pct=50.0),
            available=True,
        )
        self.assertFalse(core.evaluate_quota(q_10_1, cfg).triggered)

        # weekly = 4.9% triggers (< 5.0%), 5.0% does NOT trigger.
        q_wk_5 = core.AgentQuota(
            agent="antigravity",
            source="snapshot",
            five_hour=core.WindowQuota(remaining_pct=80.0, used_pct=20.0),
            weekly=core.WindowQuota(remaining_pct=5.0, used_pct=95.0),
            available=True,
        )
        self.assertFalse(core.evaluate_quota(q_wk_5, cfg).triggered)

        q_wk_49 = core.AgentQuota(
            agent="antigravity",
            source="snapshot",
            five_hour=core.WindowQuota(remaining_pct=80.0, used_pct=20.0),
            weekly=core.WindowQuota(remaining_pct=4.9, used_pct=95.1),
            available=True,
        )
        ev_wk = core.evaluate_quota(q_wk_49, cfg)
        self.assertTrue(ev_wk.triggered)
        self.assertIn("weekly remaining 4.9% < 5.0%", ev_wk.reasons[0])

    def test_codex_jsonl_skips_null_premium_and_handles_expiry(self):
        now = 1_800_000_000.0
        with tempfile.TemporaryDirectory() as tmp:
            sess_dir = Path(tmp) / "2026" / "11" / "30"
            sess_dir.mkdir(parents=True)
            jsonl = sess_dir / "rollout-test.jsonl"
            records = [
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "rate_limits": {
                            "limit_id": "codex",
                            "plan_type": "plus",
                            "primary": {
                                "used_percent": 91.0,
                                "window_minutes": 300,
                                "resets_at": now + 3600,
                            },
                            "secondary": {
                                "used_percent": 40.0,
                                "window_minutes": 10080,
                                "resets_at": now + 86400,
                            },
                        },
                    },
                },
                {
                    "type": "event_msg",
                    "payload": {
                        "type": "token_count",
                        "rate_limits": {
                            "limit_id": "premium",
                            "plan_type": "plus",
                            "primary": None,
                            "secondary": None,
                        },
                    },
                },
            ]
            jsonl.write_text("\n".join(json.dumps(r) for r in records) + "\n", encoding="utf-8")

            q = core.read_codex_quota(str(tmp), now_ts=now)
            self.assertTrue(q.available)
            self.assertEqual(q.five_hour.remaining_pct, 9.0)
            self.assertEqual(q.weekly.remaining_pct, 60.0)
            self.assertTrue(core.evaluate_quota(q).triggered)

            q_after = core.read_codex_quota(str(tmp), now_ts=now + 4000)
            self.assertEqual(q_after.five_hour.remaining_pct, 100.0)
            self.assertTrue(q_after.five_hour.reset_expired)
            self.assertFalse(core.evaluate_quota(q_after).triggered)

    def test_recommend_next_agent(self):
        quotas = {
            "antigravity": core.AgentQuota(
                agent="antigravity",
                source="snapshot",
                five_hour=core.WindowQuota(remaining_pct=6.0),
                weekly=core.WindowQuota(remaining_pct=40.0),
                available=True,
            ),
            "codex": core.AgentQuota(
                agent="codex",
                source="codex_session_jsonl",
                five_hour=core.WindowQuota(remaining_pct=86.0),
                weekly=core.WindowQuota(remaining_pct=82.0),
                available=True,
            ),
            "claude": core.AgentQuota(
                agent="claude",
                source="claude_statusline",
                five_hour=core.WindowQuota(remaining_pct=35.0),
                weekly=core.WindowQuota(remaining_pct=20.0),
                available=True,
            ),
        }
        rec = core.recommend_next_agent(quotas, exclude_agent="antigravity")
        self.assertIsNotNone(rec)
        self.assertEqual(rec[0], "codex")


class EndToEndHookAndCLITests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.data_dir = self.root / "data"
        self.ws_dir = self.root / "workspace"
        self.art_dir = self.root / "artifacts"
        self.codex_dir = self.root / "codex_sessions"
        for d in (self.data_dir, self.ws_dir, self.art_dir, self.codex_dir):
            d.mkdir(parents=True, exist_ok=True)
        (self.ws_dir / "main.py").write_text("print('hello')\n", encoding="utf-8")

        self.env = os.environ.copy()
        self.env["QUOTA_HANDOFF_DATA"] = str(self.data_dir)
        core.save_config(
            {**core.DEFAULT_CONFIG, "codex_sessions_dir": str(self.codex_dir)},
            data_dir=self.data_dir,
        )

    def tearDown(self):
        self._tmp.cleanup()

    def _run_py(self, script: Path, args=None, stdin_obj=None):
        stdin_bytes = json.dumps(stdin_obj, ensure_ascii=False).encode("utf-8") if stdin_obj is not None else None
        proc = subprocess.run(
            [sys.executable, str(script), *(args or [])],
            input=stdin_bytes,
            capture_output=True,
            env=self.env,
            cwd=str(REPO_ROOT),
            timeout=15,
        )
        return subprocess.CompletedProcess(
            proc.args,
            proc.returncode,
            stdout=proc.stdout.decode("utf-8", errors="replace"),
            stderr=proc.stderr.decode("utf-8", errors="replace"),
        )

    def test_antigravity_trigger_once_default_lifecycle(self):
        hook = SCRIPTS_DIR / "agy_hook.py"
        cli = SCRIPTS_DIR / "quota_handoff.py"

        # 1. Healthy Antigravity + low Codex -> cross-agent isolation keeps Antigravity unpaused.
        self.assertEqual(self._run_py(cli, ["set", "--agent", "antigravity", "--5h", "65", "--weekly", "70"]).returncode, 0)
        self.assertEqual(self._run_py(cli, ["set", "--agent", "codex", "--5h", "5", "--weekly", "50"]).returncode, 2)

        turn1 = {
            "conversationId": "conv-once-1",
            "workspacePaths": [str(self.ws_dir)],
            "artifactDirectoryPath": str(self.art_dir),
            "modelName": "gemini-pro",
            "lastUserInput": "Implement feature X",
            "cwd": str(self.ws_dir),
        }

        self.assertEqual(json.loads(self._run_py(hook, ["--event", "PreInvocation"], stdin_obj={**turn1, "hookEventName": "PreInvocation"}).stdout), {})
        self.assertEqual(
            json.loads(
                self._run_py(
                    hook,
                    ["--event", "PreToolUse"],
                    stdin_obj={
                        **turn1,
                        "hookEventName": "PreToolUse",
                        "toolCall": {
                            "id": "t-utf8",
                            "name": "write_file",
                            "args": {"Path": str(self.ws_dir / "cn.md"), "Content": "中文测试—不刷屏—仅触发一次✅"},
                        },
                    },
                ).stdout
            ),
            {"decision": "allow"},
        )

        # 2. Drop Antigravity 5h to 10.0% -> Turn 1 PreInvocation triggers ONCE and creates report.
        self.assertEqual(self._run_py(cli, ["set", "--agent", "antigravity", "--5h", "10", "--weekly", "45"]).returncode, 2)
        r_pre_1 = self._run_py(hook, ["--event", "PreInvocation"], stdin_obj={**turn1, "hookEventName": "PreInvocation"})
        out_1 = json.loads(r_pre_1.stdout)
        self.assertIn("injectSteps", out_1)
        self.assertIn("[QUOTA GUARD TRIGGERED]", out_1["injectSteps"][0]["systemMessage"]["systemMessage"])

        reports = [p for p in self.ws_dir.glob("HANDOFF_QUOTA_*.md") if p.name != "HANDOFF_QUOTA_LATEST.md"]
        self.assertEqual(len(reports), 1)
        self.assertTrue((self.ws_dir / "HANDOFF_QUOTA_LATEST.md").is_file())
        self.assertTrue((self.art_dir / reports[0].name).is_file())

        # 3. During Turn 1: mutating business code is paused; editing HANDOFF or quota_handoff.py is allowed.
        def call_tool(payload_base, name, args):
            r = self._run_py(
                hook,
                ["--event", "PreToolUse"],
                stdin_obj={
                    **payload_base,
                    "hookEventName": "PreToolUse",
                    "toolCall": {"id": "tc", "name": name, "args": args},
                },
            )
            self.assertEqual(r.returncode, 0)
            return json.loads(r.stdout)

        self.assertEqual(call_tool(turn1, "edit_file", {"Path": str(self.ws_dir / "main.py")})["decision"], "deny")
        self.assertEqual(call_tool(turn1, "run_command", {"CommandLine": "pytest -q"})["decision"], "deny")
        self.assertEqual(
            call_tool(turn1, "run_command", {"CommandLine": "python scripts/quota_handoff.py status && whoami"})["decision"],
            "deny",
        )
        self.assertEqual(call_tool(turn1, "write_file", {"Path": str(reports[0])})["decision"], "allow")
        self.assertEqual(call_tool(turn1, "edit_file", {"Path": str(self.art_dir / "notes.md")})["decision"], "allow")
        self.assertEqual(
            call_tool(turn1, "run_command", {"CommandLine": "python scripts/quota_handoff.py status"})["decision"],
            "allow",
        )

        # 4. Inner loop of Turn 1 stays silent (no repeated banners or duplicate reports).
        self.assertEqual(json.loads(self._run_py(hook, ["--event", "PreInvocation"], stdin_obj={**turn1, "hookEventName": "PreInvocation"}).stdout), {})

        # 5. Turn 2 (new user prompt in same breach window): default "once" mode stays COMPLETELY silent
        #    and does NOT keep occupying the window or blocking edits!
        turn2 = {**turn1, "lastUserInput": "Just tweak one line"}
        self.assertEqual(json.loads(self._run_py(hook, ["--event", "PreInvocation"], stdin_obj={**turn2, "hookEventName": "PreInvocation"}).stdout), {})
        self.assertEqual(call_tool(turn2, "edit_file", {"Path": str(self.ws_dir / "main.py")})["decision"], "allow")
        self.assertEqual(
            len([p for p in self.ws_dir.glob("HANDOFF_QUOTA_*.md") if p.name != "HANDOFF_QUOTA_LATEST.md"]),
            1,
        )

        # 6. After quota resets above threshold, a subsequent breach in a future cycle triggers once again.
        self.assertEqual(self._run_py(cli, ["set", "--agent", "antigravity", "--5h", "85", "--weekly", "75"]).returncode, 0)
        self.assertEqual(json.loads(self._run_py(hook, ["--event", "PreInvocation"], stdin_obj={**turn2, "hookEventName": "PreInvocation"}).stdout), {})
        self.assertEqual(self._run_py(cli, ["set", "--agent", "antigravity", "--5h", "8", "--weekly", "70"]).returncode, 2)
        turn3 = {**turn1, "lastUserInput": "Start next task"}
        out_3 = json.loads(self._run_py(hook, ["--event", "PreInvocation"], stdin_obj={**turn3, "hookEventName": "PreInvocation"}).stdout)
        self.assertIn("injectSteps", out_3)

    def test_antigravity_strict_mode_and_resume(self):
        hook = SCRIPTS_DIR / "agy_hook.py"
        cli = SCRIPTS_DIR / "quota_handoff.py"

        self.assertEqual(self._run_py(cli, ["config", "--pause-mode", "strict"]).returncode, 0)
        self.assertEqual(self._run_py(cli, ["set", "--agent", "antigravity", "--5h", "9", "--weekly", "50"]).returncode, 2)

        turn1 = {
            "conversationId": "conv-strict-1",
            "workspacePaths": [str(self.ws_dir)],
            "artifactDirectoryPath": str(self.art_dir),
            "lastUserInput": "Turn 1",
            "cwd": str(self.ws_dir),
        }
        out1 = json.loads(self._run_py(hook, ["--event", "PreInvocation"], stdin_obj={**turn1, "hookEventName": "PreInvocation"}).stdout)
        self.assertIn("injectSteps", out1)

        # In strict mode, Turn 2 stays blocked until resume.
        turn2 = {**turn1, "lastUserInput": "Turn 2"}
        r_tool = self._run_py(
            hook,
            ["--event", "PreToolUse"],
            stdin_obj={
                **turn2,
                "hookEventName": "PreToolUse",
                "toolCall": {"id": "t2", "name": "edit_file", "args": {"Path": str(self.ws_dir / "main.py")}},
            },
        )
        self.assertEqual(json.loads(r_tool.stdout)["decision"], "deny")

        self.assertEqual(self._run_py(cli, ["resume", "--session", "conv-strict-1", "--minutes", "15"]).returncode, 0)
        r_tool_after = self._run_py(
            hook,
            ["--event", "PreToolUse"],
            stdin_obj={
                **turn2,
                "hookEventName": "PreToolUse",
                "toolCall": {"id": "t3", "name": "edit_file", "args": {"Path": str(self.ws_dir / "main.py")}},
            },
        )
        self.assertEqual(json.loads(r_tool_after.stdout)["decision"], "allow")

    def test_agy_hook_malformed_stdin_fails_open_with_event_flag(self):
        proc = subprocess.run(
            ["cmd", "/c", "python scripts/agy_hook.py --event PreToolUse"],
            input=b"\xff\xfe{not-valid-json",
            capture_output=True,
            env=self.env,
            cwd=str(REPO_ROOT),
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(json.loads(proc.stdout.decode("utf-8")), {"decision": "allow"})

    def test_claude_hook_trigger_once(self):
        chook = SCRIPTS_DIR / "claude_hook.py"
        sl_payload = {
            "session_id": "claude-sess-1",
            "cwd": str(self.ws_dir),
            "rate_limits": {
                "five_hour": {"used_percentage": 92.0, "resets_at": time.time() + 3600},
                "seven_day": {"used_percentage": 30.0, "resets_at": time.time() + 86400},
            },
        }
        r_sl = self._run_py(chook, ["--mode", "statusline", "--auto-handoff"], stdin_obj=sl_payload)
        self.assertEqual(r_sl.returncode, 0)
        self.assertIn("[QUOTA PAUSE]", r_sl.stdout)

        # First non-handoff Edit triggers deny ONCE.
        edit_payload = {
            "session_id": "claude-sess-1",
            "cwd": str(self.ws_dir),
            "tool_name": "Edit",
            "tool_input": {"file_path": str(self.ws_dir / "main.py")},
        }
        out_deny = json.loads(self._run_py(chook, ["--mode", "pretool"], stdin_obj=edit_payload).stdout)
        self.assertEqual(out_deny["hookSpecificOutput"]["permissionDecision"], "deny")

        # Subsequent call in default "once" mode stays silent ({}) instead of spamming denials.
        out_second = json.loads(self._run_py(chook, ["--mode", "pretool"], stdin_obj=edit_payload).stdout)
        self.assertEqual(out_second, {})

    def test_codex_watch_silent_when_healthy_and_trigger_once(self):
        watch = SCRIPTS_DIR / "codex_watch.py"
        now = time.time()
        f = self.codex_dir / "rollout-watch.jsonl"

        # Healthy -> silent (zero stdout spam) and exit 0.
        f.write_text(
            json.dumps(
                {
                    "type": "event_msg",
                    "payload": {
                        "rate_limits": {
                            "limit_id": "codex",
                            "primary": {"used_percent": 20.0, "window_minutes": 300, "resets_at": now + 3600},
                            "secondary": {"used_percent": 30.0, "window_minutes": 10080, "resets_at": now + 86400},
                        }
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        r_ok = self._run_py(watch, ["--once", "--workspace", str(self.ws_dir), "--sessions-dir", str(self.codex_dir)])
        self.assertEqual(r_ok.returncode, 0)
        self.assertEqual(r_ok.stdout.strip(), "")

        # Breached (weekly 4% remaining) -> triggers ONCE, prints 1 line, exits immediately with code 2.
        f.write_text(
            json.dumps(
                {
                    "type": "event_msg",
                    "payload": {
                        "rate_limits": {
                            "limit_id": "codex",
                            "primary": {"used_percent": 20.0, "window_minutes": 300, "resets_at": now + 3600},
                            "secondary": {"used_percent": 96.0, "window_minutes": 10080, "resets_at": now + 86400},
                        }
                    },
                }
            )
            + "\n",
            encoding="utf-8",
        )
        r_first = self._run_py(watch, ["--workspace", str(self.ws_dir), "--sessions-dir", str(self.codex_dir)])
        self.assertEqual(r_first.returncode, 2)
        self.assertEqual(len(r_first.stdout.strip().splitlines()), 1)
        self.assertIn("PAUSE TRIGGERED", r_first.stdout)

        # Second invocation in same breach window -> silent (zero duplicate output / zero duplicate file).
        r_second = self._run_py(watch, ["--once", "--workspace", str(self.ws_dir), "--sessions-dir", str(self.codex_dir)])
        self.assertEqual(r_second.returncode, 2)
        self.assertEqual(r_second.stdout.strip(), "")
        self.assertEqual(
            len([p for p in self.ws_dir.glob("HANDOFF_QUOTA_*.md") if p.name != "HANDOFF_QUOTA_LATEST.md"]),
            1,
        )

    def test_plugin_json_and_hooks_json_validity(self):
        pjson = json.loads((REPO_ROOT / "plugin.json").read_text(encoding="utf-8"))
        allowed_keys = {
            "name",
            "displayName",
            "version",
            "description",
            "author",
            "homepage",
            "repository",
            "logo",
            "suggestedPrompts",
            "disabled",
        }
        self.assertTrue(set(pjson.keys()).issubset(allowed_keys))
        self.assertEqual(pjson["name"], "quota-handoff-guard")
        self.assertLessEqual(len(pjson.get("suggestedPrompts", [])), 3)
        self.assertTrue((REPO_ROOT / pjson["logo"]).is_file())

        hjson = json.loads((REPO_ROOT / "hooks.json").read_text(encoding="utf-8"))
        guard = hjson["quota-handoff-guard"]
        self.assertIsInstance(guard["PreInvocation"], list)
        self.assertIn("--event PreInvocation", guard["PreInvocation"][0]["command"])
        self.assertIsInstance(guard["PreToolUse"], list)
        self.assertIn("--event PreToolUse", guard["PreToolUse"][0]["hooks"][0]["command"])


if __name__ == "__main__":
    unittest.main()
