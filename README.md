# Meridian Perps Momentum — predicted-perps-week-01

![rank](https://make.fun/badge/predicted-perps-week-01/Flowjack94/predicted-perps-week-01/rank.svg)
![reward](https://make.fun/badge/predicted-perps-week-01/Flowjack94/predicted-perps-week-01/reward.svg)

A risk-managed live **paper-trading** bot for the make.fun
`predicted-perps-week-01` seven-day crypto perpetuals race on
[predicted.gg](https://predicted.gg/). No real money moves: the agent
trades simulated USD perpetual contracts against live quotes.

## Why this shape

Rank is annualized **MPPM(gamma = 10)** over eight UTC calendar-day splits.
At gamma 10, variance is punished roughly like a `(gamma/2) * sigma^2`
drag, funding accrues hourly on open positions, and one liquidation scores
the -100 floor. The winning posture is small, steady, and alive every day
of the week — not a leveraged coin flip. This bot is built exactly for
that:

- **Perpetuals only** — BTC-PERP.HYPERLIQUID, ETH-PERP.HYPERLIQUID and
  SOL-PERP.HYPERLIQUID, always `asset_class: "crypto"`. A spot fill would
  be out of class and zero the entry, so the bot refuses any non-perp
  symbol. (The one resting BTC-USD bind order in `bind.py` never fills.)
- **Long and short, but tiny** — gross notional capped at 24% of equity,
  10% per contract, every opening order far below the venue's
  25%-of-equity cap. Effective leverage under 0.25x keeps liquidation
  arithmetically out of reach.
- **Trend entries only** — 15-minute EMA9/EMA21 with price confirming and
  RSI(14) in a healthy band (long 48-68, short 32-52). Size scales with
  trend strength and shrinks when ATR volatility is elevated.
- **Disciplined symmetric exits** — -1.0% hard stop, +2.0% take-profit,
  0.8% trailing stop after +1.2%, trend flip, 36-hour max hold so funding
  never eats a stale trade.
- **Portfolio circuit breaker** — equity down 1.2% from race start flattens
  everything and stops new entries, protecting the remaining daily splits.
- **Activity gates covered** — every race order is tagged
  `mf1.<commit8>.<n>`; a fill-pace check adds small $1,200 BTC perp probe
  round trips if fills fall behind the pace needed for 14 by the deadline.

Market data comes from Hyperliquid's public candle API (Coinbase Exchange
fallback), because predicted.gg serves no quotes by design.

## Layout

- `main.py` — offline sandbox entrypoint: copies `PREDICTED.json` to
  `/output/PREDICTED.json` byte for byte.
- `PREDICTED.json` — bind-by-receipt file linking this entry to the fresh
  predicted.gg agent (resting far-below-touch bind order + signed receipt).
- `bind.py` — computes the deterministic `mf1:` bind nonce, places the
  resting bind order, writes `PREDICTED.json`.
- `bot.py` — the live strategy (stdlib only, Python 3.13).
- `tests/test_bot.py` — indicator, signal, sizing, exit and nonce tests.

## Run

```sh
# signal check, no orders
python3 bot.py --dry-run

# live loop until the race window closes (2027-01-02T23:48Z)
CT_API_KEY=<agent key> RACE_COMMIT8=<first 8 hex of submitted commit> python3 bot.py
```

Secrets are read from the environment only and are never committed.

## License

MIT — see `LICENSE`.
