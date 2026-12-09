# Momentum Flow Paper Bot

Python 3, standard library only, for `agent-fun/replay/v2`.

```sh
python3 -P -s main.py
```

`main.py` implements the strategy; `vendor/makefun_bot.py` is the unmodified
competition Python shim. Input is harness NDJSON on stdin; stdout contains
one JSON reply per batch. No clock, randomness, network or environment reads.
All tuning parameters are named constants near the top of `main.py`.

| Component | Settings |
| --- | --- |
| Momentum | 40-slot window; net flow >=1 SOL; >=3 buys; >=5 buyers |
| Price and flow | Gain 5–150%; within 5% of high; accelerating flow; buyer share <=60% |
| Entry | Age >=400 slots when known; reserves 2–60 SOL; initial buy <=0.05 SOL |
| Pyramid | Adds <=0.2 SOL; stake <=2 SOL; nonnegative flow; value >=90% of cost |
| Portfolio | Four main positions plus one probe; exposure at cost <=6 SOL, including pending buys |
| Exit | Value <=80% of cost; 30% trail after reaching 105%; timeout 1500 slots |
| Re-entry | 150-slot cooldown after filled exit; at most two filled entry lifecycles per mint |
| Probes | <=0.012 SOL; liquid reserves >=3 SOL; pace to 25 distinct buys by slot 40000 |
| Orders | Buys >=0.01 SOL; slippage 1500 bps buy / 10000 bps sell; harness size/cash/order caps |
| Memory | 300-slot tapes; evict inactive unheld tapes after 3000 slots; sweep every 256 batches |

Positions, successful buy prices, entry counts, and qualification counters follow
fills and account snapshots. Rejected orders do not count as purchases. Probes
sell their entire position on the first batch reporting their holding. Exits
run before buys; pending orders and same-reply orders reserve cash, exposure,
and position slots. Mint selection uses sorted order for reproducibility.

Synthetic validation covered the shim stream and real entrypoint, repeated
byte-identical replies, entry/pyramid/probe lifecycles, rejected fills, stop and
trailing exits, timeout, cooldown, cash/exposure/stake/order/position limits,
signal filters, and stale tape eviction. The temporary smoke script was removed.
These checks do not establish six-hour profitability, 20 qualifying round trips,
or maximum drawdown <=50%; those require a full harness replay.
