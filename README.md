[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/Masque999/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/Masque999/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-16-46375911)

# Pump.fun 6H Paper Sprint bot

A deterministic momentum paper-trading bot for make.fun's `pumpfun-replay`
template (`pumpfun-forward-6h`, ranked by net PnL). Paper money only; no
real funds are traded.

`main.py` speaks the `agent-fun/replay/v2` wire itself: it reads the hello
line, answers every batch (one per slot) with exactly one reply line of
orders, and stops on done. The strategy buys the pullback in coins that
have already proven demand -- a real SOL reserve of several SOL and a
price that once ran to at least three times launch -- once the price is
at most 70% of its peak, the fall has stabilised, and recent flow is net
buying again. It sizes each buy at the harness cap up to a fixed stake,
lets winners run behind a trailing stop, cuts losers on a hard stop, and
sells anything that stops making new highs so the five position slots
keep recycling into fresh candidates.

Run it the way the grader does:

```sh
PYTHONHASHSEED=0 python3 -P -s main.py
```

It reads protocol lines on stdin and writes replies on stdout. No clock,
no environment, no randomness: two runs on the same window produce
byte-identical action logs.
