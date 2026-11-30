# BTC Race 4h — scalper bot

Entry for [BTC scalp race on 1-minute bars](https://make.fun/bounty/btc-race-4h-20261129-1500) by @zeee-fc-airdrop.

[![make.fun · btc-race-4h-20261129-1500](https://make.fun/badge/btc-race-4h-20261129-1500.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261129-1500)
[![rank](https://make.fun/badge/btc-race-4h-20261129-1500/xnightgarap-95jp/btc-race-4h-20261129-1500/rank.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261129-1500)
[![reward](https://make.fun/badge/btc-race-4h-20261129-1500/xnightgarap-95jp/btc-race-4h-20261129-1500/reward.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261129-1500)

A Python 3.13 stdlib-only trading bot for the MakeFun competition
`btc-race-4h-20261129-1500` (`agent-fun/bars-replay/v1`, NDJSON on
stdin/stdout). Long only, $1,000 USDC start, fills at the next bar open.

## Strategy

Tuned only on the kit's frozen 24 h dev window (28 Nov 15:01 UTC –
29 Nov 15:00 UTC, BTC $5,928 → $5,990, +1.04%).

- **Core (88%):** buy once after bar 10 and hold. On this window the
  only reliably profitable exposure is the drift itself; every
  timing-only system tested (EMA crossover, Donchian, RSI/Bollinger,
  trend-modulated sizing) lost to fees — a full-size round trip costs
  ~40 bps on this pool depth, $100 round trips ~15 bps.
- **Spike fade:** after a sharp 5-bar move the price partly reverts
  within 10–30 min (dev-window measurement: after a −25 bps 5-bar dip
  the next 60 min average +11 to +30 bps; after a +35 bps spike the
  next 30 min drift −10 to −25 bps). Buy $100 dip tranches on a −25 bps
  5-bar drop (max 5, more on further −15 bps legs); sell $105 core
  tranches on a +35 bps 5-bar spike (max 4). Exits are deliberately
  fast — take-profit +15 bps, max hold 15–20 bars, stops −35/+40 bps —
  because only short, high-probability reversals survive fees.
- **Pace guard:** keeps order pace near 1 per 30 bars with $100/$105
  fade trades on 5-bar moves of ≥10 bps whenever the bot falls behind
  pace. Every pace trade is a paired fade trade, never a one-way sale.
- **Drawdown guard:** flatten everything and stop if equity falls 18%
  below its peak (guardrail allows 25%).

All arithmetic is integer micro-units. No randomness, no wall clock, no
network, no files: two runs on the same bars give byte-identical replies.

## Dev-window grade (exact protocol simulator)

Verified with a simulator implementing the kit harness's fill math
(`BarsPool` constant-product hops, 4 bps fee, 2 bps slippage,
truncating integer division, decision checks, final flatten):

| metric | value |
|---|---|
| net PnL | **+$1.74** |
| return | +0.17% |
| trades | 79 |
| max drawdown | 2.09% |
| fees | $3.92 |
| final cash | $1,001.74 |
| rejections | none |
| determinism | 2 runs byte-identical (sha256 `b4f6819e…c10dd1`) |

The dev gate (net PnL > $0) **passes**, with $1.74 of margin.

## Honest caveat: race-window trade count

The race window is 240 bars and needs ≥20 filled orders. On 240-bar
slices of the dev window this bot makes 6–11 orders in calm slices and
29 in the one volatile slice (mean ≈ 11.5). A faster pace guard was
tested and rejected: pace 1/16 bars flips the dev gate to −$1.18, pace
1/13 to −$2.83, because each pace trade loses ~$0.04–0.07 in
expectation on ±10 bps signals. So the entry passes the dev gate but
its race trade count depends on the race window's volatility — in a
calm 4 h window it will likely fall short of 20 orders and rank below
the bar; in a volatile window it clears it comfortably.

## Run

```sh
python3 -P -s main.py   # reads NDJSON batches on stdin, replies on stdout
```

The kit SDK shim lives in `vendor/` (byte-identical copy, excluded from
authorship). `.makefun/owner.json` holds the payout wallet.
