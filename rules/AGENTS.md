# Quota Handoff Guard Protocol

When `[QUOTA GUARD TRIGGERED]` appears in a system message (triggered **once** per breach window when 5-hour remaining quota is `<= 10%` or weekly remaining quota is `< 5%`):

1. **Pause the current turn immediately.** Do not start new feature edits, refactors, or long-running builds/tests. Mutating tools are gated during this pause turn so you can wrap up cleanly.
2. **Enrich the auto-generated handoff report.** Read the generated `HANDOFF_QUOTA_*.md` file referenced in the alert and fill in Section 2 with concrete, accurate details:
   - What has already been completed and verified
   - Exact files modified and key design decisions
   - Exact interruption point and remaining ordered steps
   - Verification / test commands already run vs still pending
   - Any known blockers or environment assumptions
3. **Deliver a concise handoff message once and stop.** Provide the clickable path to the handoff report, the recommended next agent with higher remaining quota (if available), and a copy-ready continuation prompt for the next agent.
4. **Do not keep nagging on later turns.** By default (`pause_mode="once"`), the guard fires strictly once per breach window and will not repeatedly occupy the chat window if the user later chooses to send a new instruction. Only in optional `pause_mode="strict"` does it stay locked until quota recovers or `quota_handoff.py resume --minutes 30` is run.
