# Pump.fun 6H Paper Sprint — Selective Momentum Bot

[![make.fun · u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![rank](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/cendelobening/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/rank.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)
[![reward](https://make.fun/badge/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/cendelobening/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123/reward.svg)](https://make.fun/bounty/u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123?utm_source=github&utm_medium=readme&utm_campaign=u-bryanphan-pump-fun-6h-paper-sprint-dec-17-87d6f123)

A deterministic, pure-stdlib Python bot for the pump.fun bonding-curve
replay. It speaks the hello/batch/orders wire protocol directly in
`main.py` (no vendored SDK): the harness sends a `hello` line, then a
`batch` per slot window, and the bot answers each batch with one reply
line of orders.

Strategy: most curves die and round-trip fees are ~2.5%, so the bot
only buys coins that have already proven sustained net buy pressure,
multiple distinct buyers, and real-reserve growth over several
hundred slots — without already being vertical or dumping from their
peak. Ticket size follows conviction tiers but never exceeds 92% of
the 1%-of-reserve order cap, total exposure stays well under the
10 SOL paper capital, and at most five positions are open at once.
Exits combine a hard stop-loss, a trailing stop once a winner has
run, a momentum-break/reserve-collapse exit, and a time stop that
frees position slots. The bot never re-buys a mint, which builds the
distinct-coin round trips the guardrail requires; if that count falls
behind pace late in the window, entry thresholds loosen with small
size. No clock, no randomness, sorted iteration everywhere: two runs
on the same replay produce byte-identical replies.

Run it with:

```sh
python3 main.py
```

It reads newline-delimited JSON (hello, batch, done) on stdin and
writes one reply line per batch on stdout.
