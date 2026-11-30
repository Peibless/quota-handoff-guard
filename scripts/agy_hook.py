#!/usr/bin/env python3
"""Antigravity lifecycle hook handler for quota-handoff-guard.

Trigger-once design (default pause_mode="once"):
  - PreInvocation: when watched agent quota crosses 5h <= 10% or weekly < 5% for a
    given breach window (fingerprint), generates HANDOFF_QUOTA_*.md ONCE and injects
    a single pause + handoff banner. On inner loop steps and subsequent user turns in
    the same breach window, returns {} silently (never spams or occupies the chat).
  - PreToolUse: during the triggered turn (before the user starts a new turn), blocks
    mutating/execution tools except editing HANDOFF*.md / artifactDirectoryPath or
    running quota_handoff.py, ensuring the in-flight task cleanly pauses and finishes
    its handoff brief. Once the user initiates a later turn, pause_mode="once" does
    not keep blocking or outputting notices (use pause_mode="strict" for hard lock
    until resume/reset). Always emits an explicit "decision" ("allow" or "deny").

Uses binary UTF-8 stdin/stdout so Windows locale codepages (e.g. cp936/GBK) never
break JSON parsing when toolCall args contain arbitrary UTF-8 content.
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


EDIT_WRITE_TOOLS = {
    "write_file",
    "edit_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
}

SHELL_META_RE = re.compile(r"[;&|`><]|\$\(|\r|\n")


def _read_stdin_utf8() -> str:
    try:
        return sys.stdin.buffer.read().decode("utf-8", errors="replace")
    except Exception:
        return sys.stdin.read()


def _emit(obj: Dict[str, Any]) -> int:
    data = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
    try:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
    except Exception:
        sys.stdout.write(json.dumps(obj, ensure_ascii=True) + "\n")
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


def _read_single_agent_fast(agent_key: str, cfg: Dict[str, Any]) -> core.AgentQuota:
    """Fast hot-path quota lookup (avoids scanning Codex JSONL unless Codex is watched)."""
    if agent_key == "codex":
        codex_jsonl = core.read_codex_quota(cfg.get("codex_sessions_dir"))
        codex_snap = core.read_snapshot_quota("codex", cfg=cfg)
        if codex_snap.available and (
            not codex_jsonl.available
            or (codex_snap.updated_at or 0) > (codex_jsonl.updated_at or 0)
        ):
            return codex_snap
        return codex_jsonl
    return core.read_snapshot_quota(agent_key, cfg=cfg)


def _evaluate_watched_fast(cfg: Dict[str, Any]) -> Optional[core.ThresholdEvaluation]:
    watch_agents = cfg.get("antigravity_watch_agents") or ["antigravity"]
    for name in watch_agents:
        key = str(name).strip().lower()
        q = _read_single_agent_fast(key, cfg)
        ev = core.evaluate_quota(q, cfg)
        if ev.triggered:
            return ev
    return None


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
    return "quota_handoff.py" in command_line.lower()


def _ensure_report_for_session(
    conversation_id: str,
    ev: core.ThresholdEvaluation,
    payload: Dict[str, Any],
    cfg: Dict[str, Any],
) -> Tuple[Path, bool, Dict[str, Any], Optional[Dict[str, core.AgentQuota]]]:
    """Generate report at most once per (conversation_id, ev.fingerprint)."""
    st = core.load_session_state(conversation_id)
    prev_path_str = str(st.get("last_handoff_path") or "")
    if st.get("last_fingerprint") == ev.fingerprint and prev_path_str and Path(prev_path_str).is_file():
        return Path(prev_path_str), False, st, None

    all_quotas = core.collect_all_quotas(cfg)
    ws = _pick_workspace(payload)
    artifact_dir = str(payload.get("artifactDirectoryPath") or "")
    last_user_input = str(payload.get("lastUserInput") or "")
    report_path = core.generate_handoff_report(
        evaluation=ev,
        all_quotas=all_quotas,
        workspace_dir=ws,
        artifact_dir=artifact_dir or None,
        conversation_id=conversation_id,
        model_name=str(payload.get("modelName") or ""),
        last_user_input=last_user_input,
        transcript_path=str(payload.get("transcriptPath") or "") or None,
        cfg=cfg,
    )
    st.update(
        {
            "paused": True,
            "paused_at": time.time(),
            "pause_turn_input": last_user_input,
            "last_fingerprint": ev.fingerprint,
            "last_handoff_path": report_path.as_posix(),
            "last_reasons": ev.reasons,
            "last_agent": ev.agent,
        }
    )
    core.save_session_state(conversation_id, st)
    return report_path, True, st, all_quotas


def handle_pre_invocation(payload: Dict[str, Any]) -> Dict[str, Any]:
    cfg = core.load_config()
    conv_id = str(payload.get("conversationId") or "default")
    last_user_input = str(payload.get("lastUserInput") or "")
    pause_mode = str(cfg.get("pause_mode") or "once").lower()

    if core.is_resume_active(conv_id):
        st = core.load_session_state(conv_id)
        if st.get("paused"):
            st["paused"] = False
            core.save_session_state(conv_id, st)
        return {}

    ev = _evaluate_watched_fast(cfg)
    if ev is None:
        st = core.load_session_state(conv_id)
        if st.get("paused") or st.get("last_fingerprint"):
            st["paused"] = False
            st["last_fingerprint"] = ""
            st["pause_turn_input"] = ""
            core.save_session_state(conv_id, st)
        return {}

    report_path, newly_generated, st, all_quotas = _ensure_report_for_session(
        conv_id, ev, payload, cfg
    )

    if not newly_generated:
        # Default "once" mode: never inject repeated banners or occupy the chat window.
        # When the user starts a new turn (lastUserInput changes), release the one-time turn
        # pause while preserving last_fingerprint so this breach window never fires again.
        if pause_mode != "strict":
            if st.get("paused") and last_user_input != str(st.get("pause_turn_input") or ""):
                st["paused"] = False
                core.save_session_state(conv_id, st)
            return {}

        # Optional strict mode: stay silent within the same turn; brief reminder only on new turn.
        if str(st.get("last_notified_user_input") or "") == last_user_input:
            return {}
        st["last_notified_user_input"] = last_user_input
        core.save_session_state(conv_id, st)
        reasons_text = "; ".join(ev.reasons)
        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": (
                            f"[QUOTA GUARD STILL PAUSED] Agent `{ev.agent}` remains below threshold ({reasons_text}). "
                            f"Handoff report: `{report_path.as_posix()}`. "
                            "Ask user to switch agents or run `quota_handoff.py resume --minutes 30`."
                        ),
                        "metadata": {
                            "user_markdown": (
                                f"> **Quota Handoff Guard (strict)** (`{ev.agent}`: {reasons_text})\n"
                                f"> Handoff report: `{report_path.as_posix()}` (override: `quota_handoff.py resume --minutes 30`)."
                            )
                        },
                    }
                }
            ],
            "terminationBehavior": "",
        }

    st["last_notified_user_input"] = last_user_input
    core.save_session_state(conv_id, st)

    reasons_text = "; ".join(ev.reasons)
    quotas_map = all_quotas if all_quotas is not None else core.collect_all_quotas(cfg)
    next_rec = core.recommend_next_agent(quotas_map, ev.agent, cfg)
    rec_text = (
        f"Recommended next agent: `{next_rec[0]}` "
        f"(5h={next_rec[1].five_hour.remaining_pct}%, weekly={next_rec[1].weekly.remaining_pct}%)"
        if next_rec
        else "Switch to another available agent with remaining quota."
    )

    sys_msg = (
        f"[QUOTA GUARD TRIGGERED] Agent `{ev.agent}` hit low-quota threshold ({reasons_text}). "
        f"One-time pause triggered for this breach window; structured handoff report generated at "
        f"`{report_path.as_posix()}`. "
        "You MUST: (1) STOP new code edits and build/test runs in this turn (mutating tools are gated except editing HANDOFF*.md); "
        f"(2) read and enrich Section 2 of `{report_path.as_posix()}` with completed work, exact interruption point, verification status, and blockers; "
        "(3) deliver a concise handoff summary with the report link and copy-ready continuation prompt, then stop cleanly."
    )
    user_md = (
        f"> **Quota Handoff Guard** (`{ev.agent}`: {reasons_text})\n"
        f"> Handoff report generated: `{report_path.as_posix()}`\n"
        f"> {rec_text}\n"
        "> *One-time notice for this quota window (will not repeat or flood chat).*"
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
    pause_mode = str(cfg.get("pause_mode") or "once").lower()
    last_user_input = str(payload.get("lastUserInput") or "")

    if not cfg.get("strict_pretool_block", True) or core.is_resume_active(conv_id):
        return {"decision": "allow"}

    ev = _evaluate_watched_fast(cfg)
    if ev is None:
        st = core.load_session_state(conv_id)
        if st.get("paused") or st.get("last_fingerprint"):
            st["paused"] = False
            st["last_fingerprint"] = ""
            st["pause_turn_input"] = ""
            core.save_session_state(conv_id, st)
        return {"decision": "allow"}

    report_path, newly_generated, st, _ = _ensure_report_for_session(
        conv_id, ev, payload, cfg
    )

    # In default "once" mode, only enforce tool pause during the triggered turn.
    # If the user later sends a new turn (or pause was already released), allow silently.
    if pause_mode != "strict" and not newly_generated:
        if not st.get("paused") or last_user_input != str(st.get("pause_turn_input") or ""):
            if st.get("paused"):
                st["paused"] = False
                core.save_session_state(conv_id, st)
            return {"decision": "allow"}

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
            f"Tool '{tool_name}' paused for handoff. "
            f"Enrich and deliver '{report_path.as_posix()}' and stop this turn."
        ),
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("--event", default="")
    known, _ = parser.parse_known_args(argv)
    event = str(known.event or "")
    try:
        raw = _read_stdin_utf8()
        payload = json.loads(raw) if raw.strip() else {}
        if not isinstance(payload, dict):
            payload = {}
        event = str(payload.get("hookEventName") or event)
        if event == "PreToolUse":
            return _emit(handle_pre_tool_use(payload))
        if event == "PreInvocation":
            return _emit(handle_pre_invocation(payload))
        return _emit({})
    except Exception:
        if event == "PreToolUse":
            return _emit({"decision": "allow"})
        return _emit({})


if __name__ == "__main__":
    raise SystemExit(main())
