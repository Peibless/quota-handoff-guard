#!/usr/bin/env python3
"""Core engine for quota-handoff-guard (zero external dependencies, Python 3.9+).

Monitors 5-hour and weekly agent quota windows across documented local sources:
  - OpenAI Codex local rollout JSONL logs (~/.codex/sessions/**/*.jsonl)
  - Claude Code statusLine / hook JSON snapshot (~/.quota-handoff-guard/claude-quota.json)
  - Universal / Antigravity local snapshot (~/.quota-handoff-guard/quota-status.json or $PLUGIN_DATA)

When 5h remaining <= 10% OR weekly remaining < 5% (configurable), enters pause state
and generates a structured Markdown handoff report for the next coding agent.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import glob
import json
import os
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_CONFIG: Dict[str, Any] = {
    "five_hour_threshold_pct": 10.0,   # Trigger when 5h remaining <= 10.0%
    "five_hour_inclusive": True,
    "weekly_threshold_pct": 5.0,       # Trigger when weekly remaining < 5.0%
    "weekly_inclusive": False,
    "snapshot_max_age_minutes": 360,   # Ignore manual snapshots older than 6h if no resets_at
    "codex_sessions_dir": "~/.codex/sessions",
    "handoff_filename_prefix": "HANDOFF_QUOTA",
    "write_latest_pointer": True,
    "antigravity_watch_agents": ["antigravity"],
    "codex_watch_agents": ["codex"],
    "claude_watch_agents": ["claude"],
    "pause_mode": "once",              # "once" (trigger once per breach window, no repeated output) | "strict"
    "strict_pretool_block": True,
}


@dataclasses.dataclass
class WindowQuota:
    remaining_pct: Optional[float] = None
    used_pct: Optional[float] = None
    window_minutes: Optional[int] = None
    resets_at: Optional[float] = None  # Unix epoch seconds
    reset_expired: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return dataclasses.asdict(self)


@dataclasses.dataclass
class AgentQuota:
    agent: str
    source: str                        # e.g. "codex_session_jsonl", "snapshot", "claude_status"
    five_hour: WindowQuota = dataclasses.field(default_factory=WindowQuota)
    weekly: WindowQuota = dataclasses.field(default_factory=WindowQuota)
    updated_at: Optional[float] = None
    plan_type: Optional[str] = None
    available: bool = False
    stale: bool = False
    note: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "agent": self.agent,
            "source": self.source,
            "five_hour": self.five_hour.to_dict(),
            "weekly": self.weekly.to_dict(),
            "updated_at": self.updated_at,
            "plan_type": self.plan_type,
            "available": self.available,
            "stale": self.stale,
            "note": self.note,
        }


@dataclasses.dataclass
class ThresholdEvaluation:
    triggered: bool
    agent: str
    reasons: List[str] = dataclasses.field(default_factory=list)
    five_hour_remaining_pct: Optional[float] = None
    weekly_remaining_pct: Optional[float] = None
    five_hour_resets_at: Optional[float] = None
    weekly_resets_at: Optional[float] = None
    fingerprint: str = ""
    quota: Optional[AgentQuota] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "triggered": self.triggered,
            "agent": self.agent,
            "reasons": self.reasons,
            "five_hour_remaining_pct": self.five_hour_remaining_pct,
            "weekly_remaining_pct": self.weekly_remaining_pct,
            "five_hour_resets_at": self.five_hour_resets_at,
            "weekly_resets_at": self.weekly_resets_at,
            "fingerprint": self.fingerprint,
            "quota": self.quota.to_dict() if self.quota else None,
        }


def get_data_dir() -> Path:
    """Resolve persistent state directory.

    Uses QUOTA_HANDOFF_DATA when explicitly configured (tests / custom installs),
    otherwise defaults to ~/.quota-handoff-guard so Antigravity hooks, CLI commands,
    Codex watchers, and Claude Code hooks always share one consistent state store.
    """
    val = os.environ.get("QUOTA_HANDOFF_DATA", "").strip()
    if val:
        path = Path(val).expanduser()
        path.mkdir(parents=True, exist_ok=True)
        return path
    path = Path.home() / ".quota-handoff-guard"
    path.mkdir(parents=True, exist_ok=True)
    return path


def load_config(data_dir: Optional[Path] = None) -> Dict[str, Any]:
    d = data_dir or get_data_dir()
    cfg = dict(DEFAULT_CONFIG)
    cfg_path = d / "config.json"
    if cfg_path.is_file():
        try:
            user_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(user_cfg, dict):
                cfg.update(user_cfg)
        except Exception:
            pass
    return cfg


def save_config(cfg: Dict[str, Any], data_dir: Optional[Path] = None) -> Path:
    d = data_dir or get_data_dir()
    d.mkdir(parents=True, exist_ok=True)
    cfg_path = d / "config.json"
    cfg_path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return cfg_path


def _clamp_pct(value: float) -> float:
    return round(max(0.0, min(100.0, float(value))), 2)


def _apply_reset_expiry(win: WindowQuota, now_ts: float) -> WindowQuota:
    if win.resets_at is not None and now_ts >= win.resets_at:
        return WindowQuota(
            remaining_pct=100.0,
            used_pct=0.0,
            window_minutes=win.window_minutes,
            resets_at=win.resets_at,
            reset_expired=True,
        )
    return win


def format_epoch(ts: Optional[float]) -> str:
    if ts is None:
        return "unknown"
    try:
        local_dt = dt.datetime.fromtimestamp(float(ts)).astimezone()
        return local_dt.strftime("%Y-%m-%d %H:%M %Z").strip()
    except Exception:
        return str(ts)


def format_countdown(ts: Optional[float], now_ts: Optional[float] = None) -> str:
    if ts is None:
        return "-"
    now = now_ts if now_ts is not None else time.time()
    delta = int(ts - now)
    if delta <= 0:
        return "reset"
    days, rem = divmod(delta, 86400)
    hours, rem = divmod(rem, 3600)
    mins, _ = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours}h"
    if hours > 0:
        return f"{hours}h {mins}m"
    return f"{mins}m"


# ---------------------------------------------------------------------------
# Provider 1: OpenAI Codex local JSONL rollout logs (~/.codex/sessions)
# ---------------------------------------------------------------------------

def _read_tail_lines(path: Path, max_bytes: int = 262144) -> List[str]:
    size = path.stat().st_size
    with path.open("rb") as fh:
        if size > max_bytes:
            fh.seek(size - max_bytes)
        raw = fh.read()
    return raw.decode("utf-8", errors="ignore").splitlines()


def _extract_codex_window(entry: Dict[str, Any], expected_minutes: Optional[int] = None) -> Optional[WindowQuota]:
    if not isinstance(entry, dict):
        return None
    used = entry.get("used_percent")
    rem = entry.get("remaining_percent")
    if used is None and rem is None:
        return None
    wmin = entry.get("window_minutes")
    if expected_minutes is not None and wmin is not None and abs(int(wmin) - expected_minutes) > 120:
        return None
    if rem is not None:
        rem_f = _clamp_pct(float(rem))
        used_f = _clamp_pct(100.0 - rem_f)
    else:
        used_f = _clamp_pct(float(used))
        rem_f = _clamp_pct(100.0 - used_f)
    resets = entry.get("resets_at")
    resets_f = float(resets) if isinstance(resets, (int, float)) else None
    return WindowQuota(
        remaining_pct=rem_f,
        used_pct=used_f,
        window_minutes=int(wmin) if isinstance(wmin, (int, float)) else expected_minutes,
        resets_at=resets_f,
    )


def read_codex_quota(
    sessions_dir: Optional[str] = None,
    now_ts: Optional[float] = None,
    max_files: int = 20,
) -> AgentQuota:
    now = now_ts if now_ts is not None else time.time()
    base = Path(os.path.expanduser(sessions_dir or "~/.codex/sessions"))
    q = AgentQuota(agent="codex", source="codex_session_jsonl")
    if not base.is_dir():
        q.note = f"Codex sessions directory not found: {base}"
        return q

    files = sorted(
        (Path(p) for p in glob.glob(str(base / "**" / "*.jsonl"), recursive=True)),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not files:
        q.note = "No Codex session JSONL files found"
        return q

    for path in files[:max_files]:
        try:
            lines = _read_tail_lines(path)
        except OSError:
            continue
        for line in reversed(lines):
            if "rate_limits" not in line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else {}
            rl = payload.get("rate_limits") or obj.get("rate_limits")
            if not isinstance(rl, dict):
                continue

            # Skip empty placeholder records (e.g., limit_id="premium" with primary=null, secondary=null).
            primary = rl.get("primary")
            secondary = rl.get("secondary")
            if not primary and not secondary:
                continue

            w5 = _extract_codex_window(primary, 300) if isinstance(primary, dict) else None
            w7 = _extract_codex_window(secondary, 10080) if isinstance(secondary, dict) else None
            # Handle rare swapped ordering by checking window_minutes if needed.
            if w5 is None and isinstance(secondary, dict):
                w5 = _extract_codex_window(secondary, 300)
            if w7 is None and isinstance(primary, dict):
                w7 = _extract_codex_window(primary, 10080)
            # Fallback when window_minutes omitted: primary=5h, secondary=weekly.
            if w5 is None and isinstance(primary, dict) and primary.get("window_minutes") is None:
                w5 = _extract_codex_window(primary, None)
            if w7 is None and isinstance(secondary, dict) and secondary.get("window_minutes") is None:
                w7 = _extract_codex_window(secondary, None)

            if w5 is None and w7 is None:
                continue

            q.five_hour = _apply_reset_expiry(w5, now) if w5 else WindowQuota()
            q.weekly = _apply_reset_expiry(w7, now) if w7 else WindowQuota()
            q.plan_type = rl.get("plan_type")
            q.updated_at = path.stat().st_mtime
            q.available = True
            q.note = f"Read from {path.name} (limit_id={rl.get('limit_id')})"
            return q

    q.note = f"Scanned {min(len(files), max_files)} Codex session files; no non-null rate_limits found"
    return q


# ---------------------------------------------------------------------------
# Provider 2 & 3: Universal Snapshot Store (Antigravity / Claude / Custom)
# ---------------------------------------------------------------------------

def snapshot_store_path(data_dir: Optional[Path] = None) -> Path:
    return (data_dir or get_data_dir()) / "quota-status.json"


def load_snapshot_store(data_dir: Optional[Path] = None) -> Dict[str, Any]:
    path = snapshot_store_path(data_dir)
    if not path.is_file():
        return {"agents": {}}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            if "agents" not in raw or not isinstance(raw["agents"], dict):
                # Support flat single-agent format too.
                if "five_hour_remaining_pct" in raw or "weekly_remaining_pct" in raw:
                    agent = str(raw.get("agent", "antigravity")).lower()
                    return {"agents": {agent: raw}}
                return {"agents": {}}
            return raw
    except Exception:
        pass
    return {"agents": {}}


def write_agent_snapshot(
    agent: str,
    five_hour_remaining_pct: Optional[float] = None,
    weekly_remaining_pct: Optional[float] = None,
    five_hour_resets_at: Optional[float] = None,
    weekly_resets_at: Optional[float] = None,
    source: str = "manual_cli",
    note: str = "",
    data_dir: Optional[Path] = None,
    now_ts: Optional[float] = None,
) -> Path:
    now = now_ts if now_ts is not None else time.time()
    store = load_snapshot_store(data_dir)
    key = agent.strip().lower()
    prev = store["agents"].get(key, {})
    entry: Dict[str, Any] = {
        "agent": key,
        "source": source,
        "five_hour_remaining_pct": (
            _clamp_pct(five_hour_remaining_pct)
            if five_hour_remaining_pct is not None
            else prev.get("five_hour_remaining_pct")
        ),
        "weekly_remaining_pct": (
            _clamp_pct(weekly_remaining_pct)
            if weekly_remaining_pct is not None
            else prev.get("weekly_remaining_pct")
        ),
        "five_hour_resets_at": (
            float(five_hour_resets_at)
            if five_hour_resets_at is not None
            else prev.get("five_hour_resets_at")
        ),
        "weekly_resets_at": (
            float(weekly_resets_at)
            if weekly_resets_at is not None
            else prev.get("weekly_resets_at")
        ),
        "updated_at": now,
        "note": note,
    }
    store["agents"][key] = entry
    path = snapshot_store_path(data_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(store, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def read_snapshot_quota(
    agent: str,
    cfg: Optional[Dict[str, Any]] = None,
    data_dir: Optional[Path] = None,
    now_ts: Optional[float] = None,
) -> AgentQuota:
    now = now_ts if now_ts is not None else time.time()
    conf = cfg or load_config(data_dir)
    key = agent.strip().lower()
    store = load_snapshot_store(data_dir)
    raw = store.get("agents", {}).get(key)
    q = AgentQuota(agent=key, source="snapshot")
    if not isinstance(raw, dict):
        q.note = f"No snapshot recorded for '{key}' yet (update via: quota_handoff.py set --agent {key} --5h <pct> --weekly <pct>)"
        return q

    q.source = str(raw.get("source") or "snapshot")
    q.updated_at = float(raw["updated_at"]) if isinstance(raw.get("updated_at"), (int, float)) else None
    q.note = str(raw.get("note") or "")

    fh_rem = raw.get("five_hour_remaining_pct")
    if fh_rem is None and isinstance(raw.get("five_hour_used_pct"), (int, float)):
        fh_rem = 100.0 - float(raw["five_hour_used_pct"])
    wk_rem = raw.get("weekly_remaining_pct")
    if wk_rem is None and isinstance(raw.get("weekly_used_pct"), (int, float)):
        wk_rem = 100.0 - float(raw["weekly_used_pct"])

    if isinstance(fh_rem, (int, float)):
        rem_f = _clamp_pct(fh_rem)
        q.five_hour = _apply_reset_expiry(
            WindowQuota(
                remaining_pct=rem_f,
                used_pct=_clamp_pct(100.0 - rem_f),
                window_minutes=300,
                resets_at=raw.get("five_hour_resets_at"),
            ),
            now,
        )
    if isinstance(wk_rem, (int, float)):
        rem_f = _clamp_pct(wk_rem)
        q.weekly = _apply_reset_expiry(
            WindowQuota(
                remaining_pct=rem_f,
                used_pct=_clamp_pct(100.0 - rem_f),
                window_minutes=10080,
                resets_at=raw.get("weekly_resets_at"),
            ),
            now,
        )

    max_age_sec = float(conf.get("snapshot_max_age_minutes", 360)) * 60.0
    if q.updated_at is not None and max_age_sec > 0 and (now - q.updated_at) > max_age_sec:
        if q.five_hour.resets_at is None and q.weekly.resets_at is None:
            q.stale = True

    q.available = (q.five_hour.remaining_pct is not None) or (q.weekly.remaining_pct is not None)
    return q


def collect_all_quotas(
    cfg: Optional[Dict[str, Any]] = None,
    data_dir: Optional[Path] = None,
    now_ts: Optional[float] = None,
) -> Dict[str, AgentQuota]:
    conf = cfg or load_config(data_dir)
    now = now_ts if now_ts is not None else time.time()
    result: Dict[str, AgentQuota] = {}

    # 1) Codex: prefer fresher between local JSONL and explicit snapshot override.
    codex_jsonl = read_codex_quota(conf.get("codex_sessions_dir"), now_ts=now)
    codex_snap = read_snapshot_quota("codex", cfg=conf, data_dir=data_dir, now_ts=now)
    if codex_snap.available and (
        not codex_jsonl.available
        or (codex_snap.updated_at or 0) > (codex_jsonl.updated_at or 0)
    ):
        result["codex"] = codex_snap
    else:
        result["codex"] = codex_jsonl

    # 2) Antigravity & Claude from snapshot store (plus any custom agents recorded there).
    result["antigravity"] = read_snapshot_quota("antigravity", cfg=conf, data_dir=data_dir, now_ts=now)
    result["claude"] = read_snapshot_quota("claude", cfg=conf, data_dir=data_dir, now_ts=now)

    store = load_snapshot_store(data_dir)
    for agent_key in store.get("agents", {}):
        if agent_key not in result:
            result[agent_key] = read_snapshot_quota(agent_key, cfg=conf, data_dir=data_dir, now_ts=now)
    return result


# ---------------------------------------------------------------------------
# Threshold Evaluation (5h <= 10% OR weekly < 5%)
# ---------------------------------------------------------------------------

def evaluate_quota(
    quota: AgentQuota,
    cfg: Optional[Dict[str, Any]] = None,
) -> ThresholdEvaluation:
    conf = cfg or DEFAULT_CONFIG
    fh_thresh = float(conf.get("five_hour_threshold_pct", 10.0))
    fh_inc = bool(conf.get("five_hour_inclusive", True))
    wk_thresh = float(conf.get("weekly_threshold_pct", 5.0))
    wk_inc = bool(conf.get("weekly_inclusive", False))

    ev = ThresholdEvaluation(
        triggered=False,
        agent=quota.agent,
        five_hour_remaining_pct=quota.five_hour.remaining_pct,
        weekly_remaining_pct=quota.weekly.remaining_pct,
        five_hour_resets_at=quota.five_hour.resets_at,
        weekly_resets_at=quota.weekly.resets_at,
        quota=quota,
    )

    if not quota.available or quota.stale:
        return ev

    fh_breached = False
    fh = quota.five_hour.remaining_pct
    if fh is not None:
        fh_breached = (fh <= fh_thresh) if fh_inc else (fh < fh_thresh)
        if fh_breached:
            op = "<=" if fh_inc else "<"
            ev.reasons.append(f"5h remaining {fh:.1f}% {op} {fh_thresh:.1f}%")

    wk_breached = False
    wk = quota.weekly.remaining_pct
    if wk is not None:
        wk_breached = (wk <= wk_thresh) if wk_inc else (wk < wk_thresh)
        if wk_breached:
            op = "<=" if wk_inc else "<"
            ev.reasons.append(f"weekly remaining {wk:.1f}% {op} {wk_thresh:.1f}%")

    ev.triggered = len(ev.reasons) > 0
    fh_reset_key = int(quota.five_hour.resets_at) if quota.five_hour.resets_at is not None else "none"
    wk_reset_key = int(quota.weekly.resets_at) if quota.weekly.resets_at is not None else "none"
    ev.fingerprint = (
        f"{quota.agent}|5hb:{int(fh_breached)}|5hr:{fh_reset_key}|"
        f"wkb:{int(wk_breached)}|wkr:{wk_reset_key}"
    )
    return ev


def recommend_next_agent(
    all_quotas: Dict[str, AgentQuota],
    exclude_agent: str,
    cfg: Optional[Dict[str, Any]] = None,
) -> Optional[Tuple[str, AgentQuota]]:
    candidates: List[Tuple[float, str, AgentQuota]] = []
    for name, q in all_quotas.items():
        if name == exclude_agent or not q.available or q.stale:
            continue
        if evaluate_quota(q, cfg).triggered:
            continue
        fh = q.five_hour.remaining_pct if q.five_hour.remaining_pct is not None else 50.0
        wk = q.weekly.remaining_pct if q.weekly.remaining_pct is not None else 50.0
        score = min(fh, wk) * 0.7 + (fh + wk) * 0.15
        candidates.append((score, name, q))
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    _, best_name, best_q = candidates[0]
    return best_name, best_q


# ---------------------------------------------------------------------------
# Session Pause / Resume State
# ---------------------------------------------------------------------------

def _safe_session_id(session_id: str) -> str:
    cleaned = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in (session_id or "default"))
    return cleaned[:96] or "default"


def session_state_path(session_id: str, data_dir: Optional[Path] = None) -> Path:
    d = (data_dir or get_data_dir()) / "sessions"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"{_safe_session_id(session_id)}.json"


def load_session_state(session_id: str, data_dir: Optional[Path] = None) -> Dict[str, Any]:
    path = session_state_path(session_id, data_dir)
    if not path.is_file():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def save_session_state(session_id: str, state: Dict[str, Any], data_dir: Optional[Path] = None) -> Path:
    path = session_state_path(session_id, data_dir)
    path.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return path


def set_resume_override(
    session_id: Optional[str] = None,
    minutes: int = 30,
    data_dir: Optional[Path] = None,
    now_ts: Optional[float] = None,
) -> Path:
    now = now_ts if now_ts is not None else time.time()
    sid = session_id or "__global__"
    state = load_session_state(sid, data_dir)
    state["paused"] = False
    state["resume_until"] = now + max(1, int(minutes)) * 60
    state["resumed_at"] = now
    return save_session_state(sid, state, data_dir)


def is_resume_active(session_id: str, data_dir: Optional[Path] = None, now_ts: Optional[float] = None) -> bool:
    now = now_ts if now_ts is not None else time.time()
    for sid in (session_id, "__global__"):
        st = load_session_state(sid, data_dir)
        until = st.get("resume_until")
        if isinstance(until, (int, float)) and now < until:
            return True
    return False


# ---------------------------------------------------------------------------
# Workspace & Transcript Collector + Structured Handoff Report Generator
# ---------------------------------------------------------------------------

def _run_git(cwd: Path, args: List[str], timeout: float = 3.0) -> Tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
        return proc.returncode, (proc.stdout or "").strip()
    except Exception:
        return 1, ""


def _recent_workspace_files(cwd: Path, limit: int = 12) -> List[Tuple[str, str]]:
    skip_dirs = {".git", ".build", "node_modules", "__pycache__", ".venv", "venv", "dist", "build"}
    found: List[Tuple[float, str]] = []
    try:
        for root, dirs, files in os.walk(cwd):
            dirs[:] = [d for d in dirs if d not in skip_dirs and not d.startswith(".system_generated")]
            rel_root = Path(root).relative_to(cwd)
            if len(rel_root.parts) > 4:
                dirs[:] = []
                continue
            for fname in files:
                p = Path(root) / fname
                try:
                    mtime = p.stat().st_mtime
                except OSError:
                    continue
                found.append((mtime, p.relative_to(cwd).as_posix()))
                if len(found) > 400:
                    break
            if len(found) > 400:
                break
    except OSError:
        return []
    found.sort(key=lambda item: item[0], reverse=True)
    out: List[Tuple[str, str]] = []
    for mtime, rel in found[:limit]:
        ts = dt.datetime.fromtimestamp(mtime).strftime("%Y-%m-%d %H:%M")
        out.append((rel, ts))
    return out


def _summarize_transcript(transcript_path: Optional[str], max_items: int = 6) -> List[str]:
    if not transcript_path:
        return []
    path = Path(transcript_path)
    if not path.is_file():
        return []
    snippets: List[str] = []
    try:
        lines = _read_tail_lines(path, max_bytes=131072)
    except OSError:
        return []
    for line in reversed(lines):
        if len(snippets) >= max_items:
            break
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        role = obj.get("role") or obj.get("type") or ""
        text = obj.get("text") or obj.get("content") or obj.get("message") or ""
        if isinstance(text, list):
            text = " ".join(str(x.get("text", "")) for x in text if isinstance(x, dict))
        text_s = " ".join(str(text).split())
        if text_s and role:
            snippets.append(f"- `{role}`: {text_s[:180]}")
    snippets.reverse()
    return snippets


def generate_handoff_report(
    evaluation: ThresholdEvaluation,
    all_quotas: Dict[str, AgentQuota],
    workspace_dir: Optional[str] = None,
    artifact_dir: Optional[str] = None,
    output_dir: Optional[str] = None,
    conversation_id: str = "",
    model_name: str = "",
    last_user_input: str = "",
    transcript_path: Optional[str] = None,
    cfg: Optional[Dict[str, Any]] = None,
    data_dir: Optional[Path] = None,
    now_ts: Optional[float] = None,
) -> Path:
    now = now_ts if now_ts is not None else time.time()
    conf = cfg or load_config(data_dir)
    stamp = dt.datetime.fromtimestamp(now).strftime("%Y%m%d_%H%M%S")
    human_ts = dt.datetime.fromtimestamp(now).astimezone().strftime("%Y-%m-%d %H:%M:%S %Z").strip()

    ws = Path(workspace_dir).expanduser().resolve() if workspace_dir else Path.cwd()
    if not ws.is_dir():
        ws = Path.cwd()

    prefix = str(conf.get("handoff_filename_prefix") or "HANDOFF_QUOTA")
    if output_dir:
        target_dir = Path(output_dir).expanduser()
        target_dir.mkdir(parents=True, exist_ok=True)
    else:
        target_dir = ws
    report_path = target_dir / f"{prefix}_{stamp}.md"

    # Collect Git / workspace state (read-only).
    rc_git, branch = _run_git(ws, ["rev-parse", "--abbrev-ref", "HEAD"])
    is_git = (rc_git == 0 and bool(branch))
    git_status = _run_git(ws, ["status", "--short"])[1] if is_git else ""
    git_diff_stat = _run_git(ws, ["diff", "--stat"])[1] if is_git else ""
    git_log = _run_git(ws, ["log", "-n", "5", "--oneline"])[1] if is_git else ""
    recent_files = _recent_workspace_files(ws, limit=12)
    transcript_digest = _summarize_transcript(transcript_path)

    next_rec = recommend_next_agent(all_quotas, evaluation.agent, conf)
    if next_rec:
        rec_name, rec_q = next_rec
        rec_fh = f"{rec_q.five_hour.remaining_pct:.1f}%" if rec_q.five_hour.remaining_pct is not None else "N/A"
        rec_wk = f"{rec_q.weekly.remaining_pct:.1f}%" if rec_q.weekly.remaining_pct is not None else "N/A"
        rec_line = f"`{rec_name}` (5h 剩余: {rec_fh}, 每周剩余: {rec_wk})"
    else:
        rec_line = "暂无其它可用高余量 Agent 快照（请切换到其它已登录且有余量的 Agent，如 Codex / Antigravity / Claude Code）"

    fh_str = f"{evaluation.five_hour_remaining_pct:.1f}%" if evaluation.five_hour_remaining_pct is not None else "N/A"
    wk_str = f"{evaluation.weekly_remaining_pct:.1f}%" if evaluation.weekly_remaining_pct is not None else "N/A"
    reasons_str = "；".join(evaluation.reasons) if evaluation.reasons else "手动触发交接"

    lines: List[str] = [
        f"# Agent 限额预警自动交接汇报表 ({stamp})",
        "",
        "> **状态**：已自动触发限额保护暂停，当前 Agent 已停止新增代码改动与长耗时命令，请由下一位 Agent 基于本报告无缝接力。",
        "",
        "## 1. 触发原因与额度快照",
        "",
        f"- **生成时间**：`{human_ts}`",
        f"- **当前 Agent**：`{evaluation.agent}`" + (f"（模型：`{model_name}`）" if model_name else ""),
        f"- **触发条件**：{reasons_str}",
        f"- **5 小时限额剩余**：`{fh_str}`（重置时间：`{format_epoch(evaluation.five_hour_resets_at)}`，倒计时 `{format_countdown(evaluation.five_hour_resets_at, now)}`）",
        f"- **每周限额剩余**：`{wk_str}`（重置时间：`{format_epoch(evaluation.weekly_resets_at)}`，倒计时 `{format_countdown(evaluation.weekly_resets_at, now)}`）",
        f"- **推荐接力 Agent**：{rec_line}",
        f"- **工作区路径**：`{ws.as_posix()}`",
    ]
    if conversation_id:
        lines.append(f"- **会话 ID**：`{conversation_id}`")

    lines += [
        "",
        "### 各 Agent 额度总览",
        "",
        "| Agent | 数据来源 | 5h 剩余 | 5h 重置 | 每周剩余 | 每周重置 | 状态 |",
        "| :--- | :--- | :---: | :--- | :---: | :--- | :--- |",
    ]
    for name in sorted(all_quotas.keys()):
        q = all_quotas[name]
        q_fh = f"{q.five_hour.remaining_pct:.1f}%" if q.five_hour.remaining_pct is not None else "-"
        q_wk = f"{q.weekly.remaining_pct:.1f}%" if q.weekly.remaining_pct is not None else "-"
        q_ev = evaluate_quota(q, conf)
        st_label = "LOW (PAUSE)" if q_ev.triggered else ("STALE" if q.stale else ("OK" if q.available else "NO_DATA"))
        lines.append(
            f"| `{name}` | `{q.source}` | {q_fh} | {format_countdown(q.five_hour.resets_at, now)} | "
            f"{q_wk} | {format_countdown(q.weekly.resets_at, now)} | {st_label} |"
        )

    lines += [
        "",
        "## 2. 当前任务目标与上下文",
        "",
        f"- **最近一条用户指令**：{last_user_input.strip() if last_user_input else '（请当前 Agent 在暂停前补充具体任务目标）'}",
        "- **已完成内容（待当前 Agent 补充/确认）**：",
        "  - [ ] 列出已完成的功能点与关键决策",
        "- **进行中 / 未完成内容（待当前 Agent 补充/确认）**：",
        "  - [ ] 列出当前中断位置、待修复问题与剩余步骤",
        "- **已跑过的验证 / 编译状态（待当前 Agent 补充/确认）**：",
        "  - [ ] 列出已通过与未执行的测试/构建命令",
        "",
        "## 3. 工作区文件现状（自动采集）",
        "",
    ]

    if is_git:
        lines.append(f"- **Git 分支**：`{branch}`")
        lines.append("")
        lines.append("### `git status --short`")
        lines.append("```text")
        lines.append(git_status or "(clean working tree)")
        lines.append("```")
        if git_diff_stat:
            lines.append("")
            lines.append("### `git diff --stat`")
            lines.append("```text")
            lines.append(git_diff_stat)
            lines.append("```")
        if git_log:
            lines.append("")
            lines.append("### 最近 5 条提交")
            lines.append("```text")
            lines.append(git_log)
            lines.append("```")
    else:
        lines.append("- 当前目录未初始化 Git，以下为最近修改的文件（最多 12 个）：")
        lines.append("")
        if recent_files:
            for rel, mstr in recent_files:
                lines.append(f"  - `{rel}` ({mstr})")
        else:
            lines.append("  - （未扫描到文件）")

    if transcript_digest:
        lines += [
            "",
            "## 4. 最近对话轨迹摘录",
            "",
            *transcript_digest,
        ]

    lines += [
        "",
        "## 5. 给下一个 Agent 的直接接力提示词（可直接复制）",
        "",
        "```markdown",
        f"请先阅读工作区交接报告 `{report_path.as_posix()}`，确认已完成改动、当前验证状态与未完成清单。",
        f"工作区位于 `{ws.as_posix()}`。请从第 2 节未完成项继续推进，不要重复已完成的工作，并在继续修改前先核对当前文件状态。",
        "```",
        "",
    ]

    report_text = "\n".join(lines)
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(report_text, encoding="utf-8")

    # Also write a stable pointer copy in target_dir and mirror to artifact_dir if distinct.
    if conf.get("write_latest_pointer", True):
        latest_ws = target_dir / f"{prefix}_LATEST.md"
        try:
            latest_ws.write_text(report_text, encoding="utf-8")
        except OSError:
            pass
    if artifact_dir:
        try:
            art = Path(artifact_dir).expanduser()
            if art.is_dir() and art.resolve() != target_dir.resolve():
                (art / report_path.name).write_text(report_text, encoding="utf-8")
        except OSError:
            pass
    try:
        meta = {
            "report_path": report_path.as_posix(),
            "generated_at": now,
            "agent": evaluation.agent,
            "reasons": evaluation.reasons,
            "workspace": ws.as_posix(),
            "conversation_id": conversation_id,
        }
        (data_dir or get_data_dir()).joinpath("last_handoff.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    except OSError:
        pass

    return report_path
