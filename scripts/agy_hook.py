#!/usr/bin/env python3
"""Antigravity lifecycle hook handler for quota-handoff-guard.

Handles:
  - PreInvocation: checks watched agent quotas (5h <= 10% or weekly < 5%).
    When breached, generates a structured HANDOFF_QUOTA_*.md report once per
    breach window, sets per-session pause state, and injects a systemMessage +
    user_markdown banner instructing the agent to pause and finalize handoff.
  - PreToolUse: enforces pause on mutating / execution tools while allowing
    edits to HANDOFF*.md reports (or artifactDirectoryPath) and quota_handoff.py
    control commands (status / check / set / resume). Always emits an explicit
    "decision" ("allow" or "deny") as required by the Antigravity hook contract.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
import quota_core as core  # noqa: E402


EDIT_WRITE_TOOLS = {
    "write_file",
    "edit_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
}

SHELL_META_RE = re.compile(r"[;&|`><]|\$\(|\r|\n")


def _emit(obj: Dict[str, Any]) -> int:
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


def _pick_workspace(payload: Dict[str, Any]) -> str:
    ws_list = payload.get("workspacePaths")
    if isinstance(ws_list, list):
        for item in ws_list:
            if isinstance(item, str) and item.strip():
                return item.strip()
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        return cwd.strip()
    return os.getcwd()


def _evaluate_watched(cfg: Dict[str, Any]) -> Tuple[Optional[core.ThresholdEvaluation], Dict[str, core.AgentQuota]]:
    all_quotas = core.collect_all_quotas(cfg)
    watch_agents = cfg.get("antigravity_watch_agents") or ["antigravity"]
    for name in watch_agents:
        key = str(name).strip().lower()
        q = all_quotas.get(key)
        if q is None:
            continue
        ev = core.evaluate_quota(q, cfg)
        if ev.triggered:
            return ev, all_quotas
    return None, all_quotas


def _is_handoff_path(target_path: str, artifact_dir: str) -> bool:
    if not target_path:
        return False
    try:
        p = Path(target_path).expanduser()
    except Exception:
        return False
    if "handoff" in p.name.lower() and p.suffix.lower() in (".md", ".txt", ".json"):
        return True
    if artifact_dir:
        try:
            art = Path(artifact_dir).expanduser().resolve()
            resolved = p.resolve()
            if resolved == art or art in resolved.parents:
                return True
        except Exception:
            pass
    return False


def _is_guard_command(command_line: str) -> bool:
    if not command_line:
        return False
    if SHELL_META_RE.search(command_line):
        return False
    lowered = command_line.lower()
    return "quota_handoff.py" in lowered


def _ensure_report_for_session(
    conversation_id: str,
    ev: core.ThresholdEvaluation,
    all_quotas: Dict[str, core.AgentQuota],
    payload: Dict[str, Any],
    cfg: Dict[str, Any],
) -> Tuple[Path, bool, Dict[str, Any]]:
    """Return (report_path, newly_generated, updated_session_state)."""
    st = core.load_session_state(conversation_id)
    prev_path_str = str(st.get("last_handoff_path") or "")
    if (
        st.get("paused")
        and st.get("last_fingerprint") == ev.fingerprint
        and prev_path_str
        and Path(prev_path_str).is_file()
    ):
        return Path(prev_path_str), False, st

    ws = _pick_workspace(payload)
    artifact_dir = str(payload.get("artifactDirectoryPath") or "")
    report_path = core.generate_handoff_report(
        evaluation=ev,
        all_quotas=all_quotas,
        workspace_dir=ws,
        artifact_dir=artifact_dir or None,
        conversation_id=conversation_id,
        model_name=str(payload.get("modelName") or ""),
        last_user_input=str(payload.get("lastUserInput") or ""),
        transcript_path=str(payload.get("transcriptPath") or "") or None,
        cfg=cfg,
    )
    st.update(
        {
            "paused": True,
            "paused_at": time.time(),
            "last_fingerprint": ev.fingerprint,
            "last_handoff_path": report_path.as_posix(),
            "last_reasons": ev.reasons,
            "last_agent": ev.agent,
        }
    )
    core.save_session_state(conversation_id, st)
    return report_path, True, st


def handle_pre_invocation(payload: Dict[str, Any]) -> Dict[str, Any]:
    cfg = core.load_config()
    conv_id = str(payload.get("conversationId") or "default")
    last_user_input = str(payload.get("lastUserInput") or "")

    if core.is_resume_active(conv_id):
        st = core.load_session_state(conv_id)
        if st.get("paused"):
            st["paused"] = False
            core.save_session_state(conv_id, st)
        return {}

    ev, all_quotas = _evaluate_watched(cfg)
    if ev is None:
        st = core.load_session_state(conv_id)
        if st.get("paused"):
            st["paused"] = False
            st["last_fingerprint"] = ""
            core.save_session_state(conv_id, st)
        return {}

    report_path, newly_generated, st = _ensure_report_for_session(
        conv_id, ev, all_quotas, payload, cfg
    )

    prev_notified_input = str(st.get("last_notified_user_input") or "")
    if not newly_generated and prev_notified_input == last_user_input:
        # Already injected during this user turn (inner model loop after handoff edit).
        return {}

    st["last_notified_user_input"] = last_user_input
    core.save_session_state(conv_id, st)

    reasons_text = "; ".join(ev.reasons)
    next_rec = core.recommend_next_agent(all_quotas, ev.agent, cfg)
    rec_text = (
        f"Recommended next agent: `{next_rec[0]}` "
        f"(5h={next_rec[1].five_hour.remaining_pct}%, weekly={next_rec[1].weekly.remaining_pct}%)."
        if next_rec
        else "Switch to another available agent with remaining quota."
    )

    if newly_generated:
        sys_msg = (
            f"[QUOTA GUARD TRIGGERED] Agent `{ev.agent}` hit low-quota threshold ({reasons_text}). "
            f"Current work is PAUSED. A structured handoff report has been auto-generated at "
            f"`{report_path.as_posix()}`. "
            "You MUST: (1) STOP all new code edits and build/test runs immediately (mutating tools are blocked except editing HANDOFF*.md); "
            f"(2) read and enrich Section 2 of `{report_path.as_posix()}` with concrete completed items, exact interruption point, verification status, and blockers; "
            "(3) reply concisely to the user with a link to the handoff report and the copy-ready continuation prompt for the next agent, then stop."
        )
        user_md = (
            f"> **Quota Handoff Guard 已自动暂停当前任务**（`{ev.agent}`：{reasons_text}）\n"
            f"> 已自动生成交接汇报表：`{report_path.as_posix()}`\n"
            f"> {rec_text}\n"
            "> 如确需临时继续，可执行 `quota_handoff.py resume --minutes 30`。"
        )
    else:
        sys_msg = (
            f"[QUOTA GUARD STILL PAUSED] Agent `{ev.agent}` remains below quota threshold ({reasons_text}). "
            f"Existing handoff report: `{report_path.as_posix()}`. "
            "Do NOT resume normal coding tasks. Remind the user that quota guard is active, link the handoff report, "
            "and note they can switch agents or run `quota_handoff.py resume --minutes 30` to temporarily override."
        )
        user_md = (
            f"> **Quota Handoff Guard 仍处于暂停保护状态**（`{ev.agent}`：{reasons_text}）\n"
            f"> 交接报告：`{report_path.as_posix()}`（如需临时放行请运行 `quota_handoff.py resume --minutes 30`）。"
        )

    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": sys_msg,
                    "metadata": {
                        "user_markdown": user_md,
                    },
                }
            }
        ],
        "terminationBehavior": "",
    }


def handle_pre_tool_use(payload: Dict[str, Any]) -> Dict[str, Any]:
    cfg = core.load_config()
    conv_id = str(payload.get("conversationId") or "default")

    if not cfg.get("strict_pretool_block", True) or core.is_resume_active(conv_id):
        return {"decision": "allow"}

    ev, all_quotas = _evaluate_watched(cfg)
    if ev is None:
        st = core.load_session_state(conv_id)
        if st.get("paused"):
            st["paused"] = False
            st["last_fingerprint"] = ""
            core.save_session_state(conv_id, st)
        return {"decision": "allow"}

    report_path, _, _ = _ensure_report_for_session(conv_id, ev, all_quotas, payload, cfg)

    tc = payload.get("toolCall") if isinstance(payload.get("toolCall"), dict) else {}
    tool_name = str(tc.get("name") or "").strip().lower()
    args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
    artifact_dir = str(payload.get("artifactDirectoryPath") or "")

    if tool_name in EDIT_WRITE_TOOLS:
        target = str(
            args.get("Path")
            or args.get("path")
            or args.get("TargetFile")
            or args.get("target_file")
            or ""
        )
        if _is_handoff_path(target, artifact_dir):
            return {"decision": "allow"}

    if tool_name == "run_command":
        cmd = str(args.get("CommandLine") or args.get("command") or "")
        if _is_guard_command(cmd):
            return {"decision": "allow"}

    reasons_text = "; ".join(ev.reasons)
    return {
        "decision": "deny",
        "reason": (
            f"[QUOTA GUARD PAUSED] {ev.agent} quota breached ({reasons_text}). "
            f"Tool '{tool_name}' is blocked to preserve remaining quota. "
            f"Finalize and deliver the handoff report at '{report_path.as_posix()}', "
            "or ask the user to switch agents / run 'quota_handoff.py resume --minutes 30'."
        ),
    }


def main() -> int:
    event = ""
    try:
        raw = sys.stdin.read()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        event = str(payload.get("hookEventName") or "")
        if event == "PreToolUse":
            return _emit(handle_pre_tool_use(payload))
        if event == "PreInvocation":
            return _emit(handle_pre_invocation(payload))
        return _emit({})
    except Exception:
        # Always fail open so hook script errors never lock the user out of the IDE.
        if event == "PreToolUse":
            return _emit({"decision": "allow"})
        return _emit({})


if __name__ == "__main__":
    raise SystemExit(main())
