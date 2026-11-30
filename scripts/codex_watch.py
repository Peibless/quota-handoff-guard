#!/usr/bin/env python3
"""Background/foreground watcher for OpenAI Codex local JSONL rate_limits.

Polls ~/.codex/sessions/**/*.jsonl without probing any undocumented service.
When 5h remaining <= 10% or weekly remaining < 5%, prints an urgent pause notice
and generates HANDOFF_QUOTA_<timestamp>.md once per breach window.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import quota_core as core  # noqa: E402


def poll_once(workspace: str, sessions_dir: str | None = None, last_fp: str = "") -> tuple[int, str]:
    cfg = core.load_config()
    if sessions_dir:
        cfg["codex_sessions_dir"] = sessions_dir
    quotas = core.collect_all_quotas(cfg)
    codex_q = quotas["codex"]
    ev = core.evaluate_quota(codex_q, cfg)

    fh = f"{codex_q.five_hour.remaining_pct:.1f}%" if codex_q.five_hour.remaining_pct is not None else "N/A"
    wk = f"{codex_q.weekly.remaining_pct:.1f}%" if codex_q.weekly.remaining_pct is not None else "N/A"

    if not codex_q.available:
        print(f"[codex-watch] NO_DATA ({codex_q.note})", flush=True)
        return 0, last_fp

    if ev.triggered:
        if ev.fingerprint != last_fp:
            report_path = core.generate_handoff_report(
                evaluation=ev,
                all_quotas=quotas,
                workspace_dir=workspace,
                cfg=cfg,
            )
            print(
                f"[codex-watch] PAUSE TRIGGERED ({'; '.join(ev.reasons)}) -> "
                f"Handoff generated: {report_path.as_posix()}",
                flush=True,
            )
            return 2, ev.fingerprint
        print(f"[codex-watch] STILL LOW (5h={fh}, weekly={wk}) - handoff already generated.", flush=True)
        return 2, last_fp

    print(f"[codex-watch] OK (5h={fh}, weekly={wk})", flush=True)
    return 0, ""


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Watch OpenAI Codex quota and auto-generate handoff reports.")
    parser.add_argument("--workspace", default=".", help="Workspace directory where HANDOFF_QUOTA_*.md is written")
    parser.add_argument("--interval", type=int, default=15, help="Polling interval in seconds (default: 15)")
    parser.add_argument("--sessions-dir", default=None, help="Override ~/.codex/sessions directory")
    parser.add_argument("--once", action="store_true", help="Run one check and exit (exit code 2 if breached)")
    args = parser.parse_args(argv)

    if args.once:
        rc, _ = poll_once(args.workspace, args.sessions_dir)
        return rc

    print(
        f"[codex-watch] Watching Codex sessions every {args.interval}s (workspace={Path(args.workspace).resolve().as_posix()})",
        flush=True,
    )
    last_fp = ""
    try:
        while True:
            _, last_fp = poll_once(args.workspace, args.sessions_dir, last_fp)
            time.sleep(max(2, args.interval))
    except KeyboardInterrupt:
        print("\n[codex-watch] Stopped.", flush=True)
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
