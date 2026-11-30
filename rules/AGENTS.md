# Quota Handoff Guard Protocol

When `[QUOTA GUARD TRIGGERED]` or `[QUOTA GUARD STILL PAUSED]` appears in a system message (triggered when 5-hour remaining quota is `<= 10%` or weekly remaining quota is `< 5%`):

1. **Pause work immediately.** Do not start new feature edits, refactors, or long-running builds/tests. Mutating tools are intentionally gated by the `PreToolUse` hook while paused.
2. **Enrich the auto-generated handoff report.** Read the generated `HANDOFF_QUOTA_*.md` file referenced in the alert and fill in Section 2 with concrete, accurate details:
   - What has already been completed and verified
   - Exact files modified and key design decisions
   - Exact interruption point and remaining ordered steps
   - Verification / test commands already run vs still pending
   - Any known blockers or environment assumptions
3. **Deliver a concise handoff message and stop.** Provide the clickable path to the handoff report, the recommended next agent with higher remaining quota (if available), and a copy-ready continuation prompt for the next agent.
4. **Never bypass the guard on your own.** Only resume work if the user explicitly refreshes quota above threshold or explicitly asks to temporarily override via `quota_handoff.py resume --minutes 30`.
