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
                # Trailing null placeholder must be ignored!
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

            # Advance time past 5h reset -> 5h becomes 100% remaining, no longer triggered.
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
        # Point codex_sessions_dir to empty isolated dir by default so host machine data never interferes.
        core.save_config(
            {**core.DEFAULT_CONFIG, "codex_sessions_dir": str(self.codex_dir)},
            data_dir=self.data_dir,
        )

    def tearDown(self):
        self._tmp.cleanup()

    def _run_py(self, script: Path, args=None, stdin_obj=None):
        stdin_text = json.dumps(stdin_obj) if stdin_obj is not None else None
        return subprocess.run(
            [sys.executable, str(script), *(args or [])],
            input=stdin_text,
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=self.env,
            cwd=str(REPO_ROOT),
            timeout=15,
        )

    def test_antigravity_hook_full_lifecycle(self):
        hook = SCRIPTS_DIR / "agy_hook.py"
        cli = SCRIPTS_DIR / "quota_handoff.py"

        # 1. Healthy Antigravity + low Codex -> cross-agent isolation keeps Antigravity unpaused.
        res = self._run_py(cli, ["set", "--agent", "antigravity", "--5h", "65", "--weekly", "70"])
        self.assertEqual(res.returncode, 0)
        res_codex = self._run_py(cli, ["set", "--agent", "codex", "--5h", "5", "--weekly", "50"])
        self.assertEqual(res_codex.returncode, 2)

        base_payload = {
            "conversationId": "conv-e2e-1",
            "workspacePaths": [str(self.ws_dir)],
            "artifactDirectoryPath": str(self.art_dir),
            "modelName": "gemini-pro",
            "lastUserInput": "Implement feature X",
            "cwd": str(self.ws_dir),
        }

        r_pre_ok = self._run_py(hook, stdin_obj={**base_payload, "hookEventName": "PreInvocation"})
        self.assertEqual(r_pre_ok.returncode, 0)
        self.assertEqual(json.loads(r_pre_ok.stdout), {})

        r_tool_ok = self._run_py(
            hook,
            stdin_obj={
                **base_payload,
                "hookEventName": "PreToolUse",
                "toolCall": {"id": "t1", "name": "edit_file", "args": {"Path": str(self.ws_dir / "main.py")}},
            },
        )
        self.assertEqual(json.loads(r_tool_ok.stdout), {"decision": "allow"})

        # 2. Drop Antigravity 5h to 10.0% (boundary breach) -> PreInvocation pauses & generates report.
        res_low = self._run_py(cli, ["set", "--agent", "antigravity", "--5h", "10", "--weekly", "45"])
        self.assertEqual(res_low.returncode, 2)

        r_pre_low = self._run_py(hook, stdin_obj={**base_payload, "hookEventName": "PreInvocation"})
        self.assertEqual(r_pre_low.returncode, 0)
        out_low = json.loads(r_pre_low.stdout)
        self.assertIn("injectSteps", out_low)
        sys_step = out_low["injectSteps"][0]["systemMessage"]
        self.assertIn("[QUOTA GUARD TRIGGERED]", sys_step["systemMessage"])
        self.assertIn("user_markdown", sys_step["metadata"])

        reports = [p for p in self.ws_dir.glob("HANDOFF_QUOTA_*.md") if p.name != "HANDOFF_QUOTA_LATEST.md"]
        self.assertEqual(len(reports), 1)
        self.assertTrue((self.ws_dir / "HANDOFF_QUOTA_LATEST.md").is_file())
        self.assertTrue((self.art_dir / reports[0].name).is_file())

        # 3. Same-turn second PreInvocation -> silent {} and NO duplicate report.
        r_pre_inner = self._run_py(hook, stdin_obj={**base_payload, "hookEventName": "PreInvocation"})
        self.assertEqual(json.loads(r_pre_inner.stdout), {})
        reports_after = [p for p in self.ws_dir.glob("HANDOFF_QUOTA_*.md") if p.name != "HANDOFF_QUOTA_LATEST.md"]
        self.assertEqual(len(reports_after), 1)

        # 4. New user prompt while still paused -> concise reminder, still NO duplicate report.
        r_pre_new_msg = self._run_py(
            hook,
            stdin_obj={**base_payload, "hookEventName": "PreInvocation", "lastUserInput": "Continue coding"},
        )
        out_new = json.loads(r_pre_new_msg.stdout)
        self.assertIn("[QUOTA GUARD STILL PAUSED]", out_new["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertEqual(
            len([p for p in self.ws_dir.glob("HANDOFF_QUOTA_*.md") if p.name != "HANDOFF_QUOTA_LATEST.md"]),
            1,
        )

        # 5. PreToolUse enforcement while paused.
        def call_tool(name, args):
            r = self._run_py(
                hook,
                stdin_obj={
                    **base_payload,
                    "hookEventName": "PreToolUse",
                    "toolCall": {"id": "tc", "name": name, "args": args},
                },
            )
            self.assertEqual(r.returncode, 0)
            return json.loads(r.stdout)

        # Blocked: normal edits & commands & chained command injection.
        self.assertEqual(call_tool("edit_file", {"Path": str(self.ws_dir / "main.py")})["decision"], "deny")
        self.assertEqual(call_tool("write_file", {"Path": str(self.ws_dir / "other.py")})["decision"], "deny")
        self.assertEqual(call_tool("run_command", {"CommandLine": "pytest -q"})["decision"], "deny")
        self.assertEqual(
            call_tool("run_command", {"CommandLine": "python scripts/quota_handoff.py status && whoami"})["decision"],
            "deny",
        )

        # Allowed: enriching HANDOFF report, artifact files, and clean quota_handoff.py control commands.
        self.assertEqual(call_tool("write_file", {"Path": str(reports[0])})["decision"], "allow")
        self.assertEqual(call_tool("edit_file", {"Path": str(self.art_dir / "notes.md")})["decision"], "allow")
        self.assertEqual(
            call_tool("run_command", {"CommandLine": "python scripts/quota_handoff.py resume --minutes 30"})["decision"],
            "allow",
        )

        # 6. Temporary resume bypass unblocks edit_file.
        res_resume = self._run_py(cli, ["resume", "--session", "conv-e2e-1", "--minutes", "15"])
        self.assertEqual(res_resume.returncode, 0)
        self.assertEqual(call_tool("edit_file", {"Path": str(self.ws_dir / "main.py")})["decision"], "allow")
        r_pre_resumed = self._run_py(hook, stdin_obj={**base_payload, "hookEventName": "PreInvocation"})
        self.assertEqual(json.loads(r_pre_resumed.stdout), {})

        # 7. Quota recovery on a fresh session clears paused state cleanly without resume.
        conv2 = {**base_payload, "conversationId": "conv-e2e-2"}
        r2_low = self._run_py(hook, stdin_obj={**conv2, "hookEventName": "PreInvocation"})
        self.assertIn("injectSteps", json.loads(r2_low.stdout))
        self.assertEqual(self._run_py(cli, ["set", "--agent", "antigravity", "--5h", "85", "--weekly", "75"]).returncode, 0)
        r2_rec = self._run_py(hook, stdin_obj={**conv2, "hookEventName": "PreInvocation"})
        self.assertEqual(json.loads(r2_rec.stdout), {})
        r2_tool = self._run_py(
            hook,
            stdin_obj={
                **conv2,
                "hookEventName": "PreToolUse",
                "toolCall": {"id": "t9", "name": "edit_file", "args": {"Path": str(self.ws_dir / "main.py")}},
            },
        )
        self.assertEqual(json.loads(r2_tool.stdout), {"decision": "allow"})

    def test_agy_hook_malformed_stdin_fails_open(self):
        proc = subprocess.run(
            ["cmd", "/c", "python scripts/agy_hook.py"],
            input="{not-valid-json",
            capture_output=True,
            text=True,
            encoding="utf-8",
            env=self.env,
            cwd=str(REPO_ROOT),
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(json.loads(proc.stdout), {})

    def test_claude_hook_statusline_and_pretool(self):
        chook = SCRIPTS_DIR / "claude_hook.py"
        # Feed 92% used on 5h (= 8% remaining) -> breaches <= 10%.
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

        # PreToolUse denies Edit on normal code, allows Edit on HANDOFF file.
        r_deny = self._run_py(
            chook,
            ["--mode", "pretool"],
            stdin_obj={
                "session_id": "claude-sess-1",
                "cwd": str(self.ws_dir),
                "tool_name": "Edit",
                "tool_input": {"file_path": str(self.ws_dir / "main.py")},
            },
        )
        out_deny = json.loads(r_deny.stdout)
        self.assertEqual(out_deny["hookSpecificOutput"]["permissionDecision"], "deny")

        r_allow = self._run_py(
            chook,
            ["--mode", "pretool"],
            stdin_obj={
                "session_id": "claude-sess-1",
                "cwd": str(self.ws_dir),
                "tool_name": "Edit",
                "tool_input": {"file_path": str(self.ws_dir / "HANDOFF_QUOTA_LATEST.md")},
            },
        )
        self.assertEqual(json.loads(r_allow.stdout), {})

    def test_cli_check_and_codex_watch_once(self):
        cli = SCRIPTS_DIR / "quota_handoff.py"
        watch = SCRIPTS_DIR / "codex_watch.py"

        # Seed a breached Codex JSONL (weekly 96% used -> 4% remaining < 5%).
        now = time.time()
        f = self.codex_dir / "rollout-low.jsonl"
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

        r_ck = self._run_py(cli, ["check", "--agent", "codex", "--workspace", str(self.ws_dir), "--json"])
        self.assertEqual(r_ck.returncode, 2)
        ck_data = json.loads(r_ck.stdout)
        self.assertTrue(ck_data["triggered"])

        r_w = self._run_py(
            watch,
            ["--once", "--workspace", str(self.ws_dir), "--sessions-dir", str(self.codex_dir)],
        )
        self.assertEqual(r_w.returncode, 2)
        self.assertIn("PAUSE TRIGGERED", r_w.stdout)
        self.assertTrue((self.ws_dir / "HANDOFF_QUOTA_LATEST.md").is_file())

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
        self.assertIn("command", guard["PreInvocation"][0])
        self.assertIsInstance(guard["PreToolUse"], list)
        self.assertIn("matcher", guard["PreToolUse"][0])
        self.assertIsInstance(guard["PreToolUse"][0]["hooks"], list)


if __name__ == "__main__":
    unittest.main()
