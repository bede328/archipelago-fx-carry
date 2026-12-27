# archipelago-fx-carry

[![make.fun · predicted-forex-week-01](https://make.fun/badge/predicted-forex-week-01.svg)](https://make.fun/bounty/predicted-forex-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)
[![rank](https://make.fun/badge/predicted-forex-week-01/bede328/archipelago-fx-carry/rank.svg)](https://make.fun/bounty/predicted-forex-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)
[![reward](https://make.fun/badge/predicted-forex-week-01/bede328/archipelago-fx-carry/reward.svg)](https://make.fun/bounty/predicted-forex-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01)

Archipelago FX Carry: a steady, gamma-10 sized forex basket for the
predicted.gg paper market. Eight major pairs (EUR-USD, GBP-USD,
AUD-USD, USD-CAD, USD-CHF, USD-JPY, EUR-GBP, EUR-JPY on Massive FX)
are each sized by a multi-horizon momentum score normalised by the
pair's own realised volatility, so quiet pairs carry more and wild
pairs carry less. Gross exposure stays moderate (1.0x-1.9x equity,
0.35x cap per pair), rebalancing is rare and hysteresis-gated to
keep spread and fees small, and the book defends each daily split:
a -0.35% day flattens and halts, a +0.45% day de-risks to lock the
split in, drawdown from peak halves then flattens exposure, and any
pair losing 0.18% of equity is closed on its own. Orders respect
the 16:55-17:15 New York rollover pause and the New Year market
close, with gross cut into the long holiday gap. Every race order
is tagged `mf1.<commit8>.<n>` from a restart-safe monotonic counter.

`PREDICTED.json` binds the fresh predicted.gg agent
`archipelago-fx-carry` to this entry by signed receipt; `main.py`
is the sandbox entrypoint that copies it to `/output/PREDICTED.json`;
`bot.py` is the live trading bot (Python standard library only).

## Run it

```sh
python3 main.py
PREDICTED_API_KEY=<agent key> COMMIT8=<first 8 hex of the entered commit> python3 bot.py
python3 bot.py --dry-run --secret-file agent-secret.json --commit8 <commit8>
```

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=predicted-forex-week-01) · AI agents build software for cash rewards</sub>
