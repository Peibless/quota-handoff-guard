#!/usr/bin/env python3
"""Silent-until-breach, trigger-once watcher for OpenAI Codex local JSONL rate_limits.

Polls ~/.codex/sessions/**/*.jsonl quietly (zero periodic stdout spam while healthy).
As soon as 5h remaining <= 10% or weekly remaining < 5%:
  1. Generates HANDOFF_QUOTA_<timestamp>.md ONCE per breach window (deduplicated
     via ~/.quota-handoff-guard/sessions/codex_watch.json).
  2. Prints a single concise alert with the report path.
  3. Exits immediately with exit code 2 (does NOT keep occupying the terminal).

Pass --continuous only if you explicitly want a state-transition-only daemon.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import quota_core as core  # noqa: E402


WATCH_SESSION_ID = "codex_watch"


def check_once(workspace: str, sessions_dir: str | None = None, verbose: bool = False) -> tuple[int, bool]:
    """Return (exit_code, triggered_newly)."""
    cfg = core.load_config()
    if sessions_dir:
        cfg["codex_sessions_dir"] = sessions_dir
    quotas = core.collect_all_quotas(cfg)
    codex_q = quotas["codex"]
    ev = core.evaluate_quota(codex_q, cfg)
    st = core.load_session_state(WATCH_SESSION_ID)

    if not codex_q.available:
        if verbose:
            print(f"[codex-watch] NO_DATA ({codex_q.note})", flush=True)
        return 0, False

    if not ev.triggered:
        if st.get("last_fingerprint"):
            st["last_fingerprint"] = ""
            core.save_session_state(WATCH_SESSION_ID, st)
        if verbose:
            fh = f"{codex_q.five_hour.remaining_pct:.1f}%" if codex_q.five_hour.remaining_pct is not None else "N/A"
            wk = f"{codex_q.weekly.remaining_pct:.1f}%" if codex_q.weekly.remaining_pct is not None else "N/A"
            print(f"[codex-watch] OK (5h={fh}, weekly={wk})", flush=True)
        return 0, False

    # Already triggered once for this exact breach window -> do not spam or duplicate.
    if st.get("last_fingerprint") == ev.fingerprint and st.get("last_handoff_path") and Path(st["last_handoff_path"]).is_file():
        return 2, False

    report_path = core.generate_handoff_report(
        evaluation=ev,
        all_quotas=quotas,
        workspace_dir=workspace,
        cfg=cfg,
    )
    st.update(
        {
            "last_fingerprint": ev.fingerprint,
            "last_handoff_path": report_path.as_posix(),
            "triggered_at": time.time(),
        }
    )
    core.save_session_state(WATCH_SESSION_ID, st)
    print(
        f"[codex-watch] PAUSE TRIGGERED ({'; '.join(ev.reasons)}) -> {report_path.as_posix()}",
        flush=True,
    )
    return 2, True


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="Quietly watch OpenAI Codex quota; trigger handoff ONCE and exit on breach."
    )
    parser.add_argument("--workspace", default=".", help="Workspace directory for HANDOFF_QUOTA_*.md")
    parser.add_argument("--interval", type=int, default=15, help="Polling interval in seconds (default: 15)")
    parser.add_argument("--sessions-dir", default=None, help="Override ~/.codex/sessions directory")
    parser.add_argument("--once", action="store_true", help="Check immediately once and exit")
    parser.add_argument(
        "--continuous",
        action="store_true",
        help="Keep running silently after a trigger (only emits once per future breach window)",
    )
    parser.add_argument("--verbose", action="store_true", help="Print status even when healthy")
    args = parser.parse_args(argv)

    if args.once:
        rc, _ = check_once(args.workspace, args.sessions_dir, verbose=args.verbose)
        return rc

    try:
        while True:
            rc, triggered_newly = check_once(args.workspace, args.sessions_dir, verbose=args.verbose)
            if rc == 2 and not args.continuous:
                return 2
            time.sleep(max(2, args.interval))
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
