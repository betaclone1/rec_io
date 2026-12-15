# Monitor health: differentiate cycle-end books from real degradation

**Goal:** Stop false **degraded** monitor tiles when Kalshi orderbooks do ordinary end-of-cycle things (asks/bids disappear), without blinding the system to genuine feed/pipeline failures in the last minutes of a cycle.
**Status:** pinned / TODO (2026-11-20)
**Related incident:** Prod crypto monitors lit degraded near `:00/:15/:30/:45` with `orderbook_incomplete:no_ask_dollars` / `strike_refresh_failed` on the dying ticker. Owner: degraded UI = something is very wrong — not normal microstructure.
**Attempted fix (reverted):** PR #5 / `cursor/monitor-rollover-degrade-c55c` used a settlement time window (90s before / 120s after). **Rejected** — a lazy time gate can hide legitimate degradation in the final couple minutes. Do not revive that approach.

## Requirement (non-negotiable)

1. **Ordinary scenarios** (empty/incomplete touch on a settling or just-settled contract, one-sided book as path goes to extreme, brief rollover gap before the new cycle’s book exists) must **not** flip monitor tiles to degraded.
2. **Legitimate degradation** in the same wall-clock window (spot dead, WS transport dead, market meta missing for the *live* cycle, writer dead, prolonged inability to build a ladder for the *current* open cycle) must still show degraded.
3. Differentiation must be based on **what failed and which cycle/ticker it applies to**, not “we are near a quarter-hour so ignore health.”

## Differentiation sketch (for implementer)

Prefer signals like:

| Likely ordinary | Likely real outage |
|-----------------|--------------------|
| Incomplete/empty OB touch on a ticker whose settlement_end is now / just passed, while spot + WS transport still healthy | Spot flatline / price stream dead |
| Market cache still briefly on dying event while next event not yet in live_state | `orderbook_miss` / transport stale for the **current** open event |
| Regen fails only on expired ticker; new cycle ladder updates shortly | Health writer / STG not updating for the live market beyond normal confirm |
| One-sided book consistent with path-to-extreme (document carefully) | Anchor/floor missing for the **new** cycle after rollover settle time |

Avoid: blanket `if ttc < N: healthy = True`.

## Implementation notes

- Keep `last_refresh_detail` (or equivalent) so reasons are classifiable.
- Gate UI “degraded” on classified outage reasons; log ordinary cycle-end gaps at debug/info without flipping `pipeline_healthy=false`.
- Trade gates: decide explicitly whether ordinary cycle-end should fail-closed for new entries (probably yes for expired ticker; no false red tile).
- Cover with unit tests for both: ordinary dying-ticker empty book → green; spot/WS dead near settlement → red.

## Completion criteria

- [ ] Spec of ordinary vs outage reasons written and agreed
- [ ] Implementation without time-only suppress
- [ ] Tests for both classes near settlement
- [ ] Prod no longer false-alarms on routine cycle-end empty books; real last-minute outages still degrade

## Blockers / decisions

- Exact classifier for “one-sided extreme” vs “broken OB” mid-cycle (if needed beyond dying-ticker case).
- Whether commodity lean health has an analogous false-alarm path.
