#!/usr/bin/env python3
"""Cross-platform local installer for quota-handoff-guard.

Targets:
  --antigravity      Install Antigravity plugin to ~/.gemini/config/plugins/quota-handoff-guard/
  --common-skill     Install universal skill + scripts to D:/agent-skill/Common-skill/quota-handoff-guard/
                     (or custom --common-skill-dir) and run sync-codex-skills.py if present.
  --claude-snippet   Print ready-to-paste Claude Code ~/.claude/settings.json hook configuration.
  --all              Install both --antigravity and --common-skill.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path


REPO_ROOT = Path(__file__).resolve().parent.parent


def _copy_file(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src, dst)


def install_antigravity(target_dir: Path) -> Path:
    plugin_files = [
        "plugin.json",
        "hooks.json",
        "README.md",
        "LICENSE",
        "assets/logo.svg",
        "rules/AGENTS.md",
        "skills/quota-handoff-guard/SKILL.md",
        "scripts/quota_core.py",
        "scripts/quota_handoff.py",
        "scripts/agy_hook.py",
        "scripts/codex_watch.py",
        "scripts/claude_hook.py",
    ]
    for rel in plugin_files:
        src = REPO_ROOT / rel
        if not src.is_file():
            raise FileNotFoundError(f"Missing plugin file: {src}")
        _copy_file(src, target_dir / rel)
    print(f"[OK] Installed Antigravity plugin -> {target_dir.as_posix()}")
    return target_dir


def install_common_skill(skill_dir: Path, sync_script: Path | None) -> Path:
    _copy_file(REPO_ROOT / "skills/quota-handoff-guard/SKILL.md", skill_dir / "SKILL.md")
    for rel in (
        "scripts/quota_core.py",
        "scripts/quota_handoff.py",
        "scripts/codex_watch.py",
        "scripts/claude_hook.py",
    ):
        _copy_file(REPO_ROOT / rel, skill_dir / rel)
    print(f"[OK] Installed shared personal skill -> {skill_dir.as_posix()}")

    if sync_script and sync_script.is_file():
        print(f"[SYNC] Running {sync_script.as_posix()} ...")
        proc = subprocess.run([sys.executable, str(sync_script)], check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"sync script exited with status {proc.returncode}")
        print("[OK] Codex skill discovery synced.")
    return skill_dir


def print_claude_snippet(script_path: Path) -> None:
    sp = script_path.as_posix()
    snippet = {
        "statusLine": {
            "type": "command",
            "command": f'python "{sp}" --mode statusline --auto-handoff',
        },
        "hooks": {
            "PreToolUse": [
                {
                    "matcher": "Edit|Write|MultiEdit|Bash",
                    "hooks": [
                        {
                            "type": "command",
                            "command": f'python "{sp}" --mode pretool',
                        }
                    ],
                }
            ]
        },
    }
    print(json.dumps(snippet, ensure_ascii=False, indent=2))


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Install quota-handoff-guard locally.")
    parser.add_argument("--antigravity", action="store_true", help="Install as Antigravity plugin")
    parser.add_argument("--common-skill", action="store_true", help="Install into shared personal skill library")
    parser.add_argument("--all", action="store_true", help="Install both Antigravity plugin and shared skill")
    parser.add_argument("--claude-snippet", action="store_true", help="Print Claude Code settings.json snippet")
    parser.add_argument(
        "--antigravity-dir",
        default=str(Path.home() / ".gemini" / "config" / "plugins" / "quota-handoff-guard"),
    )
    parser.add_argument(
        "--common-skill-dir",
        default="D:/agent-skill/Common-skill/quota-handoff-guard",
    )
    parser.add_argument(
        "--sync-script",
        default="D:/agent-skill/sync-codex-skills.py",
    )
    args = parser.parse_args(argv)

    if not (args.antigravity or args.common_skill or args.all or args.claude_snippet):
        args.all = True

    if args.all or args.antigravity:
        install_antigravity(Path(args.antigravity_dir).expanduser())
    if args.all or args.common_skill:
        sync_p = Path(args.sync_script) if args.sync_script else None
        install_common_skill(Path(args.common_skill_dir).expanduser(), sync_p)
    if args.claude_snippet:
        print_claude_snippet(Path(args.antigravity_dir).expanduser() / "scripts" / "claude_hook.py")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
