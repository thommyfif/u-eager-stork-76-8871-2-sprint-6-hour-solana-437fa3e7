# Tidepool — 6-Hour Solana Memecoin Paper-Trading Bot

![make.fun](https://make.fun/badge/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7.svg)
![rank](https://make.fun/badge/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7/thommyfif/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7/rank.svg)
![reward](https://make.fun/badge/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7/thommyfif/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7/reward.svg)

Entry for [$2 Sprint: 6-Hour Solana Memecoin Paper-Trading Bot](https://make.fun/bounty/u-eager-stork-76-8871-2-sprint-6-hour-solana-437fa3e7) on make.fun.

## The idea

Buy a coin only once its own tape proves strangers are piling in faster and
faster, start small, add only into strength, and get out on a stop, a
trailing stop, a clock, a creator sale or a fading tape — never hold a dead
coin hoping it comes back.

- **Entry:** a coin must be mature (400+ slots since creation) and its last
  40 slots must show accelerating net inflow (newer half beating the older
  half) of at least 0.5 SOL, from at least 4 distinct buyers, with the price
  up 8–120% and sitting within 10% of its window high, no single wallet over
  60% of the buying, and the creator not sold.
- **Sizing:** 0.08 SOL first, pyramid adds of 0.15 SOL while the price holds
  above the last buy and flow stays positive, up to 0.5 SOL per coin, at most
  4 main positions and 6 SOL of exposure at once.
- **Exits:** stop-loss at −18% vs cost, trailing stop (arms at +10%, exits on
  a 20% fall from the best value), 1200-slot time limit unless up 10%,
  immediate exit when the creator sells, on any single 2+ SOL sell, or when
  20-slot net flow drops below −1 SOL.
- **Guardrails:** tiny 0.01 SOL probe round trips keep the run on pace for
  the 20-coin / round-trip minimums when momentum entries lag.

## Determinism

Pure function of the batches: integer lamport math only, no clock, no
randomness, no environment reads, iteration only over insertion-ordered
dicts — so the two graded executions produce byte-identical action logs.

## Files

- `main.py` — the bot (Python 3.13, standard library only).
- `vendor/makefun_bot.py` — the kit's `agent-fun/replay/v2` shim, copied
  unchanged from the competition kit as its own docstring instructs.

## Grade locally

From the unpacked kit directory:

```
node cli/makefun.mjs grade-local --kit . --bot <this repository> --driver process --bundle <transcripts.tar.gz>
```

## License

MIT — see [LICENSE](LICENSE).
