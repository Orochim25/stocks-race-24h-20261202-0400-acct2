# Slow-Trend Rotation Bot — Tokenized Stock Race

[![make.fun · stocks-race-24h-20261202-0400](https://make.fun/badge/stocks-race-24h-20261202-0400.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![rank](https://make.fun/badge/stocks-race-24h-20261202-0400/Orochim25/stocks-race-24h-20261202-0400-acct2/rank.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)
[![reward](https://make.fun/badge/stocks-race-24h-20261202-0400/Orochim25/stocks-race-24h-20261202-0400-acct2/reward.svg)](https://make.fun/bounty/stocks-race-24h-20261202-0400?utm_source=github&utm_medium=readme&utm_campaign=stocks-race-24h-20261202-0400)

An entry for the [make.fun bounty "Race a tokenized stock trading bot live for 24 hours"](https://make.fun/bounty/stocks-race-24h-20261202-0400).

A deterministic, risk-managed trading bot for the make.fun 24-hour
tokenized stock race (`stocks-race-24h-20261202-0400`). It trades NVDAX,
QQQX, SPYX and TSLAX against USDC, starting from $1,000, on 1-minute bars.

## Strategy

The dev window is extremely quiet: 1-minute volatility (1.4–9.4 bps) sits
far below the ~32–42 bps round-trip cost, and every fast-signal baseline in
the kit loses $31–65. The only edge is catching multi-hour trends, so this
bot trades rarely and lets the trend work:

- **Rotation (every 60 bars from bar 240):** rank all four assets by
  240-bar log return; hold the top 2 with ret240 >= +30 bps.
- **Scale-in:** a 40%-of-equity core per asset, entered in 4 tranches
  (50/20/15/15) at 0/20/30/40 bars; later tranches only fire while
  EMA8 > EMA21 and ret240 >= +30 bps.
- **Exit:** a rotation-out sells 50% now and the rest 5 bars later;
  per-lot stop-loss −0.9% and time exit 600 bars; re-entry cooldown 60 bars.
- **Risk:** no new entries above 4% drawdown, flatten everything above 8%;
  total exposure capped at 80%.

No pullback adds, no trailing stop, no partial take-profit — all were tested
and made the result worse on the dev window.

## Results (dev window, grade-local)

- Net PnL **+$11.61**, **24 trades**, max drawdown **1.21%**
- Both halves profitable in research validation (+$8.00 / +$0.95)
- Net PnL at 2x fees still **+$8.37**

## Files

- `main.py` — the bot (Python 3.13 standard library only, speaks
  `agent-fun/bars-replay/v1`)
- `backtest_local.py` — local-only deterministic replay harness (exact
  grader fill model; drives `main.py` as a subprocess, checks two runs are
  byte-identical)
- `vendor/makefun_bars.py` — byte-identical copy of the kit's Python SDK shim

## Run locally

```sh
python3 backtest_local.py            # full dev window
python3 backtest_local.py --lo 0 --hi 720   # first half
```
