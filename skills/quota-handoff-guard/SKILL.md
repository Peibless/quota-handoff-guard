---
name: quota-handoff-guard
description: Monitor 5-hour and weekly agent quota limits across Antigravity, OpenAI Codex, and Claude Code; automatically pause current work and generate a structured HANDOFF_QUOTA_*.md handoff report whenever 5h remaining <= 10% or weekly remaining < 5%. Use when checking quota limits, syncing /usage numbers, configuring thresholds, pausing for agent handoff, or temporarily resuming after a quota pause.
---

# Quota Handoff Guard

Guardrail toolkit for multi-agent workflows (Antigravity, OpenAI Codex, Claude Code). It enforces automatic pause + handoff generation when:

- **5-hour remaining quota `<= 10%`** (inclusive), **OR**
- **Weekly remaining quota `< 5%`** (strict)

## Locate the CLI Script

Resolve `quota_handoff.py` from the installed skill or plugin folder:

1. Shared personal skill: `D:/agent-skill/Common-skill/quota-handoff-guard/scripts/quota_handoff.py`
2. Antigravity plugin: `~/.gemini/config/plugins/quota-handoff-guard/scripts/quota_handoff.py`
3. Source repository (if cloned locally): `<repo>/scripts/quota_handoff.py`

## Common Operations

### 1. Check Multi-Agent Quota Dashboard

```bash
python <script_dir>/quota_handoff.py status
```

- Automatically reads live OpenAI Codex 5h/weekly rate limits from `~/.codex/sessions/**/*.jsonl` (skipping null placeholder entries and expiring past `resets_at` windows).
- Reads recorded Antigravity & Claude Code snapshots from `~/.quota-handoff-guard/quota-status.json`.

### 2. Sync Antigravity Quota Snapshot (from `/usage` or `/quota`)

Because Antigravity does not expose 5h/weekly remaining percentages in official hook stdin payloads, feed the percentage shown by `/usage` into the shared snapshot store:

```bash
python <script_dir>/quota_handoff.py set --agent antigravity --5h 9 --weekly 42
```

You can also pass `--5h-used` / `--weekly-used` instead of remaining percentages. Exit code `2` indicates a threshold breach; on the next Antigravity turn, `PreInvocation` and `PreToolUse` hooks will automatically pause work and create `HANDOFF_QUOTA_<timestamp>.md`.

### 3. Check Threshold & Auto-Generate Handoff Report (Codex / CLI)

Before starting a heavy step in Codex or any CLI agent, run:

```bash
python <script_dir>/quota_handoff.py check --agent codex --workspace . --auto-handoff
```

- Exit code `0`: healthy, safe to proceed.
- Exit code `2`: threshold breached! Immediately stop new edits, open the generated `HANDOFF_QUOTA_*.md`, fill in Section 2 (completed work, exact interruption point, verification status, next steps), and hand off to the user/next agent.

### 4. Generate a Handoff Report Manually

```bash
python <script_dir>/quota_handoff.py handoff --agent antigravity --workspace . --note "Current task summary"
```

### 5. Temporarily Bypass Pause Guard

Only run when the user explicitly requests to continue despite low quota:

```bash
python <script_dir>/quota_handoff.py resume --minutes 30
```

### 6. View or Customize Thresholds & Trigger Mode

Default `pause_mode` is `once`: **triggers strictly once per breach window** (pauses the active turn, generates `HANDOFF_QUOTA_*.md` once, outputs one concise notice, and never floods or occupies the window afterward). Switch to `strict` only if you want persistent blocking until reset or `resume`:

```bash
python <script_dir>/quota_handoff.py config --show
python <script_dir>/quota_handoff.py config --5h-threshold 10 --weekly-threshold 5
python <script_dir>/quota_handoff.py config --pause-mode once   # or strict
```

## Handoff Completion Checklist

Whenever a breach triggers (automatically via hook or via `check` returning exit code `2`):

1. Do **not** start new code changes or long test suites.
2. Enrich `HANDOFF_QUOTA_<timestamp>.md` (and `HANDOFF_QUOTA_LATEST.md`) with:
   - Concrete completed deliverables and modified file paths
   - Exact interruption point and ordered remaining steps
   - Commands already verified vs still needing execution
   - Ready-to-paste continuation prompt for the next agent
3. Present the file link and recommended next agent to the user, then stop.
