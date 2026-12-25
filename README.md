# Crowd-Gated Dip Absorption + Hammer Adds

[![bounty](https://make.fun/badge/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899.svg)](https://make.fun/bounty/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899)
[![rank](https://make.fun/badge/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899/iqbalrebel27/pump-sprint-1225/rank.svg)](https://make.fun/bounty/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899)
[![reward](https://make.fun/badge/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899/iqbalrebel27/pump-sprint-1225/reward.svg)](https://make.fun/bounty/u-anhtan7d123-pump-fun-6h-paper-sprint-dec-25-192eb899)

A deterministic, stdlib-only Python bot for the pumpfun-replay/v2 harness
(NDJSON hello/batch → reply echoing `seq`, at most 16 orders, malformed
lines skipped). No random, no clock, no network; sorted iteration and a
counter for `client_id`, so two runs are byte-identical.

## Strategy

Plain momentum pays the ~125 bps round-trip fee and dies. This bot only
enters through two gated doors, then presses winners hard:

- **Crowd/flow gate** — enough unique buyers and buys, positive short-window
  net flow with the second half still positive; rejects concentrated
  top holders, heavy creator share, and recycled mints when those fields
  are present.
- **Entry doors** — (a) dip absorption: price ≥18% off its peak while fresh
  flow turns positive and price lifts ≥3% off the recent low; or
  (b) two-wave momentum: price up ≥12% over the window with positive flow
  in both halves.
- **Probe + hammer adds** — 0.045 SOL probe, then adds of
  0.06 → 0.09 → 0.13 → 0.18 SOL spaced ≥40 slots, only while the position
  is green and flow stays positive; size scales up with realised profit.
  Caps: ≤5 open positions, ≤0.60 SOL cost per mint, ≤3.60 SOL total open
  cost, every order ≤0.9% of the mint's real reserve when known.
- **Exits** — bank grid +35/+80/+160/+320% (25/25/25/50%), 50% bank at the
  graduation door (real reserve ≥68 SOL), full exit ≥82 SOL, hard stop
  −18%, trailing cut after a +60% peak, flow-flip and stale cuts.
- **Risk** — tiered drawdown brake (halve-ish sizes past 12% DD, no new
  probes past 22%, flatten and halt past 35%, well inside the 50% guardrail).
- **Guardrails** — urgency mode in the second half relaxes gates so at
  least 20 mints get ≥0.01 SOL round trips; no new probes in the last 8%
  of the window; flatten everything at 97%.

All batch fields are read defensively with alias names and defaults, so a
missing or renamed field degrades the signal instead of crashing the bot.
