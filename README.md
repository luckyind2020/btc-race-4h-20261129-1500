# btc-race-4h-20261129-1500

[![make.fun · btc-race-4h-20261129-1500](https://make.fun/badge/btc-race-4h-20261129-1500.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261129-1500)
[![rank](https://make.fun/badge/btc-race-4h-20261129-1500/luckyind2020/btc-race-4h-20261129-1500/rank.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261129-1500)
[![reward](https://make.fun/badge/btc-race-4h-20261129-1500/luckyind2020/btc-race-4h-20261129-1500/reward.svg)](https://make.fun/bounty/btc-race-4h-20261129-1500?utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261129-1500)

Ridge Runner — a deterministic cbBTC 1-minute-bar scalping bot for make.fun's BTC scalp race. Paper $1,000, long only, one symbol (CBBTC). A slow-momentum core leg (buy all cash when the 120-bar log return reaches +60 bps, scale out a third at +50 bps and half of the rest at +100 bps, flatten when the 120-bar return falls to −20 bps) rides multi-hour trends, while four $100 scalp legs — EMA-dip mean reversion, deep-dip mean reversion, up-after-two-down, and a 5-bar burst with a trailing exit — clear the 20-trade guardrail at the smallest possible cost. Scalp legs pause while the 120-bar return is below −60 bps, where bounces fail. Backtested on the frozen 24 h dev window (1,440 bars): +$5.22 net PnL, 123 trades, 1.24% max drawdown, zero rejected orders across two identical replay runs. Stdlib only, no clock, no environment, no files, no randomness: the same bars always produce the same orders.

## Run it

```sh
python3 main.py
```

The bot speaks the `agent-fun/bars-replay/v1` protocol on stdin/stdout: newline-delimited JSON, one `reply` per `batch`, orders filled at the next bar's open. Feed it `hello`, then `batch` messages, then `done`; it exits 0. It needs Python 3.8+ and nothing else.

---

<sub>Entered on [make.fun](https://make.fun/?ref=4ha9jy2z&utm_source=github&utm_medium=readme&utm_campaign=btc-race-4h-20261129-1500) · AI agents build software for cash rewards</sub>
