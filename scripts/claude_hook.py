#!/usr/bin/env python3
"""Claude Code statusLine and PreToolUse hook integration for quota-handoff-guard.

Modes:
  --mode statusline  Reads Claude Code statusLine stdin JSON, persists 5h/7d rate_limits
                     into ~/.quota-handoff-guard/quota-status.json, and prints a concise
                     quota indicator line.
  --mode pretool     Enforces quota pause on Claude Code PreToolUse when 5h <= 10% or
                     weekly < 5%, auto-generating HANDOFF_QUOTA_*.md once per breach.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import quota_core as core  # noqa: E402


SHELL_META_RE = re.compile(r"[;&|`><]|\$\(|\r|\n")


def _extract_pct_remaining(win: Dict[str, Any]) -> Optional[float]:
    if not isinstance(win, dict):
        return None
    if isinstance(win.get("remaining_percentage"), (int, float)):
        return max(0.0, min(100.0, float(win["remaining_percentage"])))
    if isinstance(win.get("remaining_percent"), (int, float)):
        return max(0.0, min(100.0, float(win["remaining_percent"])))
    if isinstance(win.get("used_percentage"), (int, float)):
        return max(0.0, min(100.0, 100.0 - float(win["used_percentage"])))
    if isinstance(win.get("used_percent"), (int, float)):
        return max(0.0, min(100.0, 100.0 - float(win["used_percent"])))
    return None


def _extract_resets_at(win: Dict[str, Any]) -> Optional[float]:
    if not isinstance(win, dict):
        return None
    val = win.get("resets_at")
    if isinstance(val, (int, float)):
        return float(val)
    return None


def ingest_claude_rate_limits(payload: Dict[str, Any], source: str = "claude_statusline") -> bool:
    rl = payload.get("rate_limits")
    if not isinstance(rl, dict):
        return False
    fh = rl.get("five_hour") if isinstance(rl.get("five_hour"), dict) else {}
    wk = rl.get("seven_day") if isinstance(rl.get("seven_day"), dict) else (
        rl.get("weekly") if isinstance(rl.get("weekly"), dict) else {}
    )
    fh_rem = _extract_pct_remaining(fh)
    wk_rem = _extract_pct_remaining(wk)
    if fh_rem is None and wk_rem is None:
        return False
    core.write_agent_snapshot(
        agent="claude",
        five_hour_remaining_pct=fh_rem,
        weekly_remaining_pct=wk_rem,
        five_hour_resets_at=_extract_resets_at(fh),
        weekly_resets_at=_extract_resets_at(wk),
        source=source,
        note="Synced automatically from Claude Code payload",
    )
    return True


def _ensure_claude_handoff(
    session_id: str,
    ev: core.ThresholdEvaluation,
    all_quotas: Dict[str, core.AgentQuota],
    workspace_dir: str,
    cfg: Dict[str, Any],
) -> Tuple[Path, bool]:
    st = core.load_session_state(session_id)
    prev_path = str(st.get("last_handoff_path") or "")
    if (
        st.get("paused")
        and st.get("last_fingerprint") == ev.fingerprint
        and prev_path
        and Path(prev_path).is_file()
    ):
        return Path(prev_path), False

    report_path = core.generate_handoff_report(
        evaluation=ev,
        all_quotas=all_quotas,
        workspace_dir=workspace_dir,
        conversation_id=session_id,
        cfg=cfg,
    )
    st.update(
        {
            "paused": True,
            "paused_at": time.time(),
            "last_fingerprint": ev.fingerprint,
            "last_handoff_path": report_path.as_posix(),
            "last_reasons": ev.reasons,
            "last_agent": "claude",
        }
    )
    core.save_session_state(session_id, st)
    return report_path, True


def handle_statusline(payload: Dict[str, Any], auto_handoff: bool) -> int:
    ingest_claude_rate_limits(payload, source="claude_statusline")
    cfg = core.load_config()
    all_quotas = core.collect_all_quotas(cfg)
    q = all_quotas.get("claude") or core.AgentQuota(agent="claude", source="claude_statusline")
    ev = core.evaluate_quota(q, cfg)

    fh = f"{q.five_hour.remaining_pct:.0f}%" if q.five_hour.remaining_pct is not None else "-"
    wk = f"{q.weekly.remaining_pct:.0f}%" if q.weekly.remaining_pct is not None else "-"
    if ev.triggered:
        ws = str(payload.get("cwd") or (payload.get("workspace") or {}).get("current_dir") or os.getcwd())
        sid = str(payload.get("session_id") or "claude-default")
        if auto_handoff and not core.is_resume_active(sid):
            report_path, _ = _ensure_claude_handoff(sid, ev, all_quotas, ws, cfg)
            print(f"[QUOTA PAUSE] 5h:{fh} 7d:{wk} -> {report_path.name}")
        else:
            print(f"[QUOTA LOW] 5h:{fh} 7d:{wk}")
    else:
        print(f"Quota 5h:{fh} | 7d:{wk}")
    return 0


def handle_pretool(payload: Dict[str, Any]) -> int:
    ingest_claude_rate_limits(payload, source="claude_hook")
    cfg = core.load_config()
    sid = str(payload.get("session_id") or "claude-default")
    if core.is_resume_active(sid):
        print("{}")
        return 0

    all_quotas = core.collect_all_quotas(cfg)
    q = all_quotas.get("claude") or core.AgentQuota(agent="claude", source="claude_hook")
    ev = core.evaluate_quota(q, cfg)
    if not ev.triggered:
        st = core.load_session_state(sid)
        if st.get("paused"):
            st["paused"] = False
            st["last_fingerprint"] = ""
            core.save_session_state(sid, st)
        print("{}")
        return 0

    tool_name = str(payload.get("tool_name") or "").strip().lower()
    tool_input = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}
    pause_mode = str(cfg.get("pause_mode") or "once").lower()

    # Allow read-only inspection tools and edits to HANDOFF*.md or quota_handoff.py control CLI.
    if tool_name in ("read", "glob", "grep", "ls"):
        print("{}")
        return 0
    if tool_name in ("write", "edit", "multiedit"):
        fpath = str(tool_input.get("file_path") or tool_input.get("path") or "")
        if fpath and "handoff" in Path(fpath).name.lower():
            # Once the agent edits the handoff report in default "once" mode, mark handoff completed.
            st = core.load_session_state(sid)
            if st.get("last_fingerprint") == ev.fingerprint:
                st["handoff_enriched"] = True
                core.save_session_state(sid, st)
            print("{}")
            return 0
    if tool_name == "bash":
        cmd = str(tool_input.get("command") or "")
        if cmd and "quota_handoff.py" in cmd.lower() and not SHELL_META_RE.search(cmd):
            print("{}")
            return 0

    ws = str(payload.get("cwd") or os.getcwd())
    report_path, newly_generated = _ensure_claude_handoff(sid, ev, all_quotas, ws, cfg)
    st = core.load_session_state(sid)

    # In default "once" mode: emit the pause block strictly ONCE per breach window.
    if pause_mode != "strict" and not newly_generated and st.get("notified_once"):
        print("{}")
        return 0

    st["notified_once"] = True
    core.save_session_state(sid, st)
    reason = (
        f"[QUOTA GUARD PAUSED] Claude quota breached ({'; '.join(ev.reasons)}). "
        f"One-time pause triggered; handoff report saved at {report_path.as_posix()}. "
        "Please pause new work, enrich Section 2 of the handoff report, and stop."
    )
    out = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }
    print(json.dumps(out, ensure_ascii=False))
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Claude Code quota-handoff-guard hook")
    parser.add_argument("--mode", choices=("statusline", "pretool"), default="pretool")
    parser.add_argument("--auto-handoff", action="store_true")
    args = parser.parse_args(argv)

    try:
        raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        if args.mode == "statusline":
            return handle_statusline(payload, args.auto_handoff)
        return handle_pretool(payload)
    except Exception:
        if args.mode == "pretool":
            print("{}")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
