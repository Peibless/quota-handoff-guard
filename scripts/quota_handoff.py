#!/usr/bin/env python3
"""CLI for quota-handoff-guard.

Commands:
  status [--json]
  check  [--agent auto|antigravity|codex|claude] [--workspace PATH] [--auto-handoff] [--json]
  set    --agent NAME [--5h PCT | --5h-used PCT] [--weekly PCT | --weekly-used PCT] [--5h-reset EPOCH] [--weekly-reset EPOCH]
  handoff [--agent NAME] [--workspace PATH] [--note TEXT]
  resume [--session ID] [--minutes 30]
  config [--5h-threshold 10] [--weekly-threshold 5] [--show]
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import quota_core as core  # noqa: E402


def _print_status_table(quotas, cfg):
    now = time.time()
    print("Agent        | Source               | 5h Rem  | 5h Reset | Weekly  | Wk Reset | Status")
    print("-------------+----------------------+---------+----------+---------+----------+------------")
    for name in sorted(quotas.keys()):
        q = quotas[name]
        ev = core.evaluate_quota(q, cfg)
        fh = f"{q.five_hour.remaining_pct:5.1f}%" if q.five_hour.remaining_pct is not None else "    - "
        wk = f"{q.weekly.remaining_pct:5.1f}%" if q.weekly.remaining_pct is not None else "    - "
        fhr = core.format_countdown(q.five_hour.resets_at, now)
        wkr = core.format_countdown(q.weekly.resets_at, now)
        status = "PAUSE!" if ev.triggered else ("STALE" if q.stale else ("OK" if q.available else "NO_DATA"))
        print(f"{name:<12} | {q.source:<20} | {fh:>7} | {fhr:<8} | {wk:>7} | {wkr:<8} | {status}")


def cmd_status(args: argparse.Namespace) -> int:
    cfg = core.load_config()
    quotas = core.collect_all_quotas(cfg)
    if args.json:
        payload = {
            "thresholds": {
                "five_hour_remaining_le_pct": cfg["five_hour_threshold_pct"],
                "weekly_remaining_lt_pct": cfg["weekly_threshold_pct"],
            },
            "agents": {k: v.to_dict() for k, v in quotas.items()},
            "evaluations": {k: core.evaluate_quota(v, cfg).to_dict() for k, v in quotas.items()},
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    _print_status_table(quotas, cfg)
    return 0


def cmd_check(args: argparse.Namespace) -> int:
    cfg = core.load_config()
    quotas = core.collect_all_quotas(cfg)
    targets = list(quotas.keys()) if args.agent == "auto" else [args.agent.lower()]

    triggered_evals = []
    eval_map = {}
    for name in targets:
        q = quotas.get(name) or core.AgentQuota(agent=name, source="none")
        ev = core.evaluate_quota(q, cfg)
        eval_map[name] = ev
        if ev.triggered:
            triggered_evals.append(ev)

    report_path = None
    if triggered_evals and args.auto_handoff:
        report_path = core.generate_handoff_report(
            evaluation=triggered_evals[0],
            all_quotas=quotas,
            workspace_dir=args.workspace,
            last_user_input=args.note or "",
            cfg=cfg,
        )

    if args.json:
        print(
            json.dumps(
                {
                    "triggered": bool(triggered_evals),
                    "evaluations": {k: v.to_dict() for k, v in eval_map.items()},
                    "handoff_report": report_path.as_posix() if report_path else None,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        for name, ev in eval_map.items():
            if ev.triggered:
                print(f"[PAUSE REQUIRED] {name}: {'; '.join(ev.reasons)}")
            elif ev.quota and ev.quota.available:
                fh = f"{ev.five_hour_remaining_pct:.1f}%" if ev.five_hour_remaining_pct is not None else "-"
                wk = f"{ev.weekly_remaining_pct:.1f}%" if ev.weekly_remaining_pct is not None else "-"
                print(f"[OK] {name}: 5h={fh}, weekly={wk}")
            else:
                print(f"[NO_DATA] {name}: {ev.quota.note if ev.quota else ''}")
        if report_path:
            print(f"[HANDOFF] Generated report: {report_path.as_posix()}")

    # Exit code 2 signals quota threshold breach to shell wrappers & agent hooks.
    return 2 if triggered_evals else 0


def cmd_set(args: argparse.Namespace) -> int:
    fh_rem = args.five_hour
    if fh_rem is None and args.five_hour_used is not None:
        fh_rem = 100.0 - args.five_hour_used
    wk_rem = args.weekly
    if wk_rem is None and args.weekly_used is not None:
        wk_rem = 100.0 - args.weekly_used
    if fh_rem is None and wk_rem is None:
        print("Error: specify at least one of --5h / --5h-used / --weekly / --weekly-used", file=sys.stderr)
        return 1

    path = core.write_agent_snapshot(
        agent=args.agent,
        five_hour_remaining_pct=fh_rem,
        weekly_remaining_pct=wk_rem,
        five_hour_resets_at=args.five_hour_reset,
        weekly_resets_at=args.weekly_reset,
        source=args.source,
        note=args.note or "",
    )
    cfg = core.load_config()
    q = core.read_snapshot_quota(args.agent, cfg)
    ev = core.evaluate_quota(q, cfg)
    print(f"Updated {args.agent} quota in {path.as_posix()}: 5h={q.five_hour.remaining_pct}%, weekly={q.weekly.remaining_pct}%")
    if ev.triggered:
        print(f"WARNING: Threshold breached ({'; '.join(ev.reasons)}). Next agent turn will auto-pause & generate handoff.")
        return 2
    return 0


def cmd_handoff(args: argparse.Namespace) -> int:
    cfg = core.load_config()
    quotas = core.collect_all_quotas(cfg)
    agent = args.agent.lower()
    q = quotas.get(agent) or core.AgentQuota(agent=agent, source="manual")
    ev = core.evaluate_quota(q, cfg)
    if not ev.reasons:
        ev.reasons.append(args.reason or "Manual handoff requested")
    path = core.generate_handoff_report(
        evaluation=ev,
        all_quotas=quotas,
        workspace_dir=args.workspace,
        output_dir=args.output_dir,
        last_user_input=args.note or "",
        cfg=cfg,
    )
    print(path.as_posix())
    return 0


def cmd_resume(args: argparse.Namespace) -> int:
    path = core.set_resume_override(session_id=args.session, minutes=args.minutes)
    print(f"Quota pause temporarily bypassed for {args.minutes} minutes ({path.as_posix()}).")
    return 0


def cmd_config(args: argparse.Namespace) -> int:
    cfg = core.load_config()
    changed = False
    if args.five_hour_threshold is not None:
        cfg["five_hour_threshold_pct"] = float(args.five_hour_threshold)
        changed = True
    if args.weekly_threshold is not None:
        cfg["weekly_threshold_pct"] = float(args.weekly_threshold)
        changed = True
    if args.watch_agents is not None:
        agents = [a.strip().lower() for a in args.watch_agents.split(",") if a.strip()]
        cfg["antigravity_watch_agents"] = agents
        changed = True
    if args.pause_mode is not None:
        cfg["pause_mode"] = args.pause_mode
        changed = True
    if changed:
        core.save_config(cfg)
    print(json.dumps(cfg, ensure_ascii=False, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="quota_handoff.py",
        description="Monitor 5h/weekly agent quotas and auto-pause + generate handoff reports.",
    )
    sub = p.add_subparsers(dest="command", required=True)

    p_st = sub.add_parser("status", help="Show quota dashboard for all agents")
    p_st.add_argument("--json", action="store_true")
    p_st.set_defaults(func=cmd_status)

    p_ck = sub.add_parser("check", help="Check thresholds (exit 2 if breached, 0 if OK)")
    p_ck.add_argument("--agent", default="auto", help="antigravity | codex | claude | auto")
    p_ck.add_argument("--workspace", default=".")
    p_ck.add_argument("--auto-handoff", action="store_true", help="Generate handoff report if breached")
    p_ck.add_argument("--note", default="")
    p_ck.add_argument("--json", action="store_true")
    p_ck.set_defaults(func=cmd_check)

    p_set = sub.add_parser("set", help="Record/update remaining or used quota percentages")
    p_set.add_argument("--agent", default="antigravity", help="Target agent name (default: antigravity)")
    p_set.add_argument("--5h", dest="five_hour", type=float, default=None, help="5h remaining percent (0-100)")
    p_set.add_argument("--5h-used", dest="five_hour_used", type=float, default=None, help="5h used percent (0-100)")
    p_set.add_argument("--weekly", type=float, default=None, help="Weekly remaining percent (0-100)")
    p_set.add_argument("--weekly-used", dest="weekly_used", type=float, default=None, help="Weekly used percent (0-100)")
    p_set.add_argument("--5h-reset", dest="five_hour_reset", type=float, default=None, help="5h reset epoch seconds")
    p_set.add_argument("--weekly-reset", dest="weekly_reset", type=float, default=None, help="Weekly reset epoch seconds")
    p_set.add_argument("--source", default="manual_cli")
    p_set.add_argument("--note", default="")
    p_set.set_defaults(func=cmd_set)

    p_ho = sub.add_parser("handoff", help="Generate a structured handoff report immediately")
    p_ho.add_argument("--agent", default="antigravity")
    p_ho.add_argument("--workspace", default=".")
    p_ho.add_argument("--output-dir", default=None)
    p_ho.add_argument("--reason", default="")
    p_ho.add_argument("--note", default="")
    p_ho.set_defaults(func=cmd_handoff)

    p_res = sub.add_parser("resume", help="Temporarily bypass pause guard for N minutes")
    p_res.add_argument("--session", default=None, help="Specific conversationId (default: global)")
    p_res.add_argument("--minutes", type=int, default=30)
    p_res.set_defaults(func=cmd_resume)

    p_cfg = sub.add_parser("config", help="View or update guard thresholds")
    p_cfg.add_argument("--5h-threshold", dest="five_hour_threshold", type=float, default=None)
    p_cfg.add_argument("--weekly-threshold", dest="weekly_threshold", type=float, default=None)
    p_cfg.add_argument("--watch-agents", default=None, help="Comma-separated agents checked by Antigravity hook")
    p_cfg.add_argument("--pause-mode", choices=("once", "strict"), default=None, help="once (default) or strict")
    p_cfg.add_argument("--show", action="store_true")
    p_cfg.set_defaults(func=cmd_config)

    return p


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
