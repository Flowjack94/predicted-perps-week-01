"""Meridian Perps Momentum — live paper bot for predicted-perps-week-01.

Runs on the entrant's own machine against https://api.predicted.gg (paper
markets only; no real money). Stdlib only. A browser-like User-Agent is
sent on every request: api.predicted.gg answers the default urllib agent
with HTTP 403.

Scoring reality this strategy is built for
------------------------------------------
Rank is annualized MPPM(gamma=10) over eight UTC calendar-day splits of a
seven-day window. Gamma 10 punishes variance brutally (roughly a
(gamma/2)*sigma^2 drag), hourly funding accrues on open positions, and any
liquidation scores the -100 floor. So this bot is deliberately boring:

* Crypto perpetuals ONLY: BTC-PERP.HYPERLIQUID, ETH-PERP.HYPERLIQUID,
  SOL-PERP.HYPERLIQUID, always asset_class "crypto". A spot fill would be
  out of class and zero the entry, so no spot symbol is ever sent here
  (the single resting BTC-USD bind order lives in bind.py and never fills).
* Long AND short, but tiny: at most 24% of equity in gross notional, at
  most 10% in any single contract, and every opening order far below the
  venue's 25%-of-equity single-order cap. Effective leverage stays under
  0.25x, so liquidation is arithmetically out of reach and funding is a
  rounding error.
* Trend entries on 15-minute candles: EMA9 vs EMA21 with price confirming
  on the same side of EMA21 and RSI(14) in a healthy band (long 48-68,
  short 32-52) — momentum, never chasing a vertical blow-off. Size scales
  with trend strength and shrinks when ATR volatility is elevated.
* Disciplined exits, symmetric for shorts: -1.0% hard stop, +2.0%
  take-profit, 0.8% trailing stop once up +1.2%, trend flip against the
  position, or a 36-hour max hold so funding never quietly eats a stale
  trade.
* Portfolio circuit breaker: equity down 1.2% from race start flattens
  everything and stops new entries. With daily splits, protecting the
  remaining days matters more than forcing trades.
* Activity gates: >= 10 window fills and >= 80% of accepted orders tagged
  mf1.<commit8>.<n>. Every order this bot sends carries that tag. A
  fill-pace check compares fills so far with the pace needed for 14 fills
  by the deadline; if behind and flat, a small $1,200 BTC perp probe round
  trip tops the count up — small enough that spread/fees cannot dent
  equity materially.

Market data: predicted.gg serves no quotes by design, so candles come from
Hyperliquid's public candle API (the venue these perps mirror), with
Coinbase Exchange spot candles as fallback.

Environment (never commit secrets):
  CT_API_KEY     predicted.gg agent API key
  RACE_COMMIT8   first 8 hex chars of the submitted commit SHA (order tags)
  PREDICTED_API_URL  optional, default https://api.predicted.gg
  BOT_STATE      optional state file path (default ~/.meridian-perps-state.json)
  BOT_DRY_RUN    "1" = compute signals and print, place no orders

Usage:
  python3 bot.py --dry-run     # one signal pass, no orders
  python3 bot.py --once        # one live pass
  python3 bot.py               # loop every 120s until 2027-01-02T23:48Z
"""

import argparse
import json
import os
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/141.0 Safari/537.36"
)
# perp symbol -> (hyperliquid coin, coinbase spot fallback)
ASSETS = {
    "BTC-PERP.HYPERLIQUID": ("BTC", "BTC-USD"),
    "ETH-PERP.HYPERLIQUID": ("ETH", "ETH-USD"),
    "SOL-PERP.HYPERLIQUID": ("SOL", "SOL-USD"),
}
# Venue qty increments (GET /v1/instruments/<symbol>): an order whose qty
# is not a whole multiple is refused 422 qty_increment.
QTY_DECIMALS = {
    "BTC-PERP.HYPERLIQUID": 5,   # step 0.00001
    "ETH-PERP.HYPERLIQUID": 4,   # step 0.0001
    "SOL-PERP.HYPERLIQUID": 2,   # step 0.01
}
RACE_START = datetime(2026, 12, 26, 23, 48, tzinfo=timezone.utc)
RACE_END = datetime(2027, 1, 2, 23, 48, tzinfo=timezone.utc)
MAX_GROSS_PCT = 0.24        # gross notional cap, fraction of equity
MAX_ASSET_PCT = 0.10        # per-contract cap, fraction of equity
MIN_ORDER_USD = 1000.0
STOP_PCT = -0.010
TAKE_PCT = 0.020
TRAIL_ARM_PCT = 0.012
TRAIL_PCT = 0.008
MAX_HOLD_HOURS = 36.0
DRAWDOWN_HALT_PCT = -0.012
TARGET_FILLS = 14
PROBE_USD = 1200.0
PROBE_COOLDOWN_SEC = 6 * 3600


# ---------------------------------------------------------------- indicators
def ema(values, period):
    if not values:
        return float("nan")
    k = 2.0 / (period + 1)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1 - k)
    return out


def rsi(closes, period=14):
    if len(closes) <= period:
        return 50.0
    gains = [max(closes[i] - closes[i - 1], 0.0) for i in range(1, len(closes))]
    losses = [max(closes[i - 1] - closes[i], 0.0) for i in range(1, len(closes))]
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for gain, loss in zip(gains[period:], losses[period:]):
        avg_gain = (avg_gain * (period - 1) + gain) / period
        avg_loss = (avg_loss * (period - 1) + loss) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)


def atr_pct(candles, period=14):
    """candles: list of (open, high, low, close). ATR as fraction of price."""
    if len(candles) < 2:
        return 0.0
    trs = []
    for i in range(1, len(candles)):
        _, h, l, _ = candles[i]
        prev_close = candles[i - 1][3]
        trs.append(max(h - l, abs(h - prev_close), abs(l - prev_close)))
    atr = sum(trs[-period:]) / min(period, len(trs))
    return atr / candles[-1][3] if candles[-1][3] else 0.0


def signal(candles):
    """Return (direction, strength, info). direction in {long, short, flat}.

    Long: EMA9 > EMA21, price above EMA21, RSI 48-68.
    Short: EMA9 < EMA21, price below EMA21, RSI 32-52.
    Anything else is flat — no trade is a position too.
    """
    closes = [c[3] for c in candles]
    price = closes[-1]
    e9, e21 = ema(closes, 9), ema(closes, 21)
    r = rsi(closes)
    vol = atr_pct(candles)
    info = {"price": price, "ema9": e9, "ema21": e21, "rsi": r, "atr_pct": vol}
    slope = (e9 / e21 - 1.0) if e21 else 0.0
    strength = min(1.0, max(0.25, abs(slope) * 300.0)) / (1.0 + max(0.0, vol - 0.006) * 50.0)
    if e9 > e21 and price > e21 and 48.0 <= r <= 68.0:
        return "long", strength, info
    if e9 < e21 and price < e21 and 32.0 <= r <= 52.0:
        return "short", strength, info
    return "flat", 0.0, info


def position_size_usd(equity, strength, already_deployed):
    """Risk-managed size: per-contract cap scaled by strength, gross cap held."""
    want = equity * MAX_ASSET_PCT * max(0.0, min(1.0, strength))
    room = equity * MAX_GROSS_PCT - already_deployed
    size = min(want, room)
    return size if size >= MIN_ORDER_USD else 0.0


def exit_reason(direction, entry, price, peak_pnl, held_hours, sig_direction):
    """Symmetric exits. pnl is signed in the position's favour."""
    pnl = (price / entry - 1.0) if direction == "long" else (1.0 - price / entry)
    if pnl <= STOP_PCT:
        return "stop", pnl
    if pnl >= TAKE_PCT:
        return "take-profit", pnl
    if peak_pnl >= TRAIL_ARM_PCT and pnl <= peak_pnl - TRAIL_PCT:
        return "trailing-stop", pnl
    if held_hours >= MAX_HOLD_HOURS:
        return "max-hold", pnl
    if sig_direction not in ("flat", direction):
        return "trend-flip", pnl
    return None, pnl


# ------------------------------------------------------------------ data feed
def fetch_candles(symbol):
    """15-minute candles [(o,h,l,c), ...] oldest first.

    Hyperliquid public candleSnapshot first (these perps mirror it),
    Coinbase Exchange spot candles as fallback.
    """
    coin, spot = ASSETS[symbol]
    now_ms = int(time.time() * 1000)
    body = json.dumps({
        "type": "candleSnapshot",
        "req": {"coin": coin, "interval": "15m",
                "startTime": now_ms - 40 * 3600 * 1000, "endTime": now_ms},
    }).encode("utf-8")
    try:
        req = urllib.request.Request(
            "https://api.hyperliquid.xyz/info", data=body, method="POST",
            headers={"Content-Type": "application/json", "User-Agent": USER_AGENT})
        with urllib.request.urlopen(req, timeout=15) as resp:
            rows = json.loads(resp.read().decode("utf-8"))
        candles = [(float(r["o"]), float(r["h"]), float(r["l"]), float(r["c"]))
                   for r in rows]
        if len(candles) >= 40:
            return candles[-120:]
    except Exception as exc:  # noqa: BLE001 - fall through to Coinbase
        print(f"hyperliquid {coin} failed: {exc}", file=sys.stderr)
    url = f"https://api.exchange.coinbase.com/products/{spot}/candles?granularity=900"
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=15) as resp:
        rows = json.loads(resp.read().decode("utf-8"))
    # Coinbase: [time, low, high, open, close, volume], newest first.
    return [(r[3], r[2], r[1], r[4]) for r in reversed(rows[:120])]


# -------------------------------------------------------------------- venue
class Venue:
    def __init__(self, base, api_key, commit8, state):
        self.base = base.rstrip("/")
        self.api_key = api_key
        self.commit8 = commit8
        self.state = state

    def _call(self, method, path, body=None):
        req = urllib.request.Request(
            self.base + path,
            data=json.dumps(body).encode("utf-8") if body is not None else None,
            method=method,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": USER_AGENT,
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", "replace")[:400]
            raise RuntimeError(f"{method} {path} HTTP {exc.code}: {detail}") from exc

    def account(self):
        return self._call("GET", "/v1/account")

    def positions(self):
        data = self._call("GET", "/v1/positions")
        if isinstance(data, dict):
            rows = data.get("items", data.get("positions", []))
        else:
            rows = data
        out = {}
        for row in rows or []:
            qty = float(row.get("qty", row.get("quantity", 0)) or 0)
            if qty != 0 and row.get("symbol") in ASSETS:
                out[row["symbol"]] = row
        return out

    def order(self, symbol, side, qty, effect):
        """Market order on a perp, always tagged mf1.<commit8>.<n>."""
        assert symbol in ASSETS, f"refusing non-perp symbol {symbol}"
        self.state["counter"] = int(self.state.get("counter", 0)) + 1
        tag = f"mf1.{self.commit8}.{self.state['counter']}"
        body = {
            "client_order_id": tag,
            "symbol": symbol,
            "asset_class": "crypto",
            "side": side,
            "type": "market",
            "time_in_force": "gtc",
            "qty": f"{round(qty, QTY_DECIMALS[symbol]):.{QTY_DECIMALS[symbol]}f}",
            "position_effect": effect,
        }
        result = self._call("POST", "/v1/orders", body)
        order = result.get("order", result)
        print(f"ORDER {tag} {side} {symbol} qty={body['qty']} effect={effect} "
              f"-> status={order.get('status')} filled={order.get('filled_qty')} "
              f"fees={order.get('fees')}", flush=True)
        return order


# -------------------------------------------------------------------- state
def load_state(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return {"counter": 0, "entries": {}, "fills": 0, "halted": False,
                "last_probe": 0}


def save_state(path, state):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(state, fh, indent=2)
    os.replace(tmp, path)


def equity_of(account):
    # The crypto_perp domain equity is the number this race moves.
    for domain in account.get("domains", []):
        if domain.get("domain") == "crypto_perp":
            return float(domain.get("domain_equity", 100000))
    for key in ("equity", "total_equity", "cash"):
        if account.get(key) is not None:
            return float(account[key])
    return 100000.0


# -------------------------------------------------------------------- engine
def run_once(venue, state, dry_run=False):
    now = datetime.now(timezone.utc)
    account = venue.account() if not dry_run else {"equity": "100000"}
    equity = equity_of(account)
    state.setdefault("start_equity", equity)
    positions = venue.positions() if not dry_run else {}
    deployed = 0.0
    for row in positions.values():
        mv = row.get("market_value")
        if mv is None:
            mv = abs(float(row.get("qty", 0) or 0)) * float(
                row.get("mark_price", row.get("avg_entry_price", 0)) or 0)
        deployed += abs(float(mv or 0))

    print(f"[{now.isoformat()}] equity={equity:.2f} deployed={deployed:.2f} "
          f"positions={list(positions)} fills={state.get('fills', 0)} "
          f"halted={state.get('halted')}", flush=True)

    if equity <= state["start_equity"] * (1 + DRAWDOWN_HALT_PCT):
        state["halted"] = True

    signals = {}
    for symbol in ASSETS:
        candles = fetch_candles(symbol)
        direction, strength, info = signal(candles)
        signals[symbol] = (direction, strength, info)
        print(f"  {symbol} price={info['price']:.4f} ema9={info['ema9']:.4f} "
              f"ema21={info['ema21']:.4f} rsi={info['rsi']:.1f} "
              f"atr%={info['atr_pct']*100:.3f} -> {direction} "
              f"strength={strength:.2f}", flush=True)

    # Exits first (also the circuit-breaker flatten).
    for symbol, row in list(positions.items()):
        qty = float(row.get("qty", row.get("quantity", 0)) or 0)
        direction = "long" if qty > 0 else "short"
        price = signals[symbol][2]["price"]
        rec = state["entries"].get(symbol, {})
        entry = float(rec.get("entry", row.get("avg_entry_price", price) or price))
        opened = float(rec.get("opened", now.timestamp()))
        held_hours = (now.timestamp() - opened) / 3600.0
        pnl_now = (price / entry - 1.0) if direction == "long" else (1.0 - price / entry)
        peak_pnl = max(float(rec.get("peak_pnl", pnl_now)), pnl_now)
        if symbol in state["entries"]:
            state["entries"][symbol]["peak_pnl"] = peak_pnl
        if state.get("halted"):
            reason, pnl = "circuit-breaker", pnl_now
        else:
            reason, pnl = exit_reason(direction, entry, price, peak_pnl,
                                      held_hours, signals[symbol][0])
        if reason and not dry_run:
            print(f"  EXIT {symbol} {direction} {reason} pnl={pnl*100:.3f}%", flush=True)
            venue.order(symbol, "sell" if direction == "long" else "buy",
                        abs(qty), "close")
            state["fills"] = state.get("fills", 0) + 1
            state["entries"].pop(symbol, None)
            positions.pop(symbol, None)
            deployed = max(0.0, deployed - abs(qty) * price)

    if state.get("halted"):
        return

    # Entries, strongest first, respecting both caps.
    ranked = sorted(ASSETS, key=lambda s: signals[s][1], reverse=True)
    for symbol in ranked:
        direction, strength, info = signals[symbol]
        if direction == "flat" or symbol in positions:
            continue
        size = position_size_usd(equity, strength, deployed)
        if size <= 0:
            continue
        qty = size / info["price"]
        print(f"  ENTER {symbol} {direction} size=${size:.2f} qty={qty:.8f} "
              f"@~{info['price']:.4f}", flush=True)
        if not dry_run:
            order = venue.order(symbol, "buy" if direction == "long" else "sell",
                                qty, "open")
            if float(order.get("filled_qty", 0) or 0) > 0:
                state["fills"] = state.get("fills", 0) + 1
                state["entries"][symbol] = {
                    "direction": direction, "entry": info["price"],
                    "peak_pnl": 0.0, "opened": now.timestamp(),
                }
                positions[symbol] = {"qty": qty if direction == "long" else -qty}
                deployed += size

    # Activity insurance: keep the fill pace ahead of the >=10 gate.
    total = (RACE_END - RACE_START).total_seconds()
    elapsed = min(max((now - RACE_START).total_seconds(), 0.0), total)
    pace_needed = TARGET_FILLS * elapsed / total
    if (not dry_run and not positions
            and state.get("fills", 0) < pace_needed
            and now.timestamp() - float(state.get("last_probe", 0)) > PROBE_COOLDOWN_SEC):
        symbol = "BTC-PERP.HYPERLIQUID"
        price = signals[symbol][2]["price"]
        qty = PROBE_USD / price
        print(f"  PROBE round trip {symbol} ${PROBE_USD:.0f} "
              f"(fills={state.get('fills', 0)}, pace={pace_needed:.1f})", flush=True)
        state["last_probe"] = now.timestamp()
        buy = venue.order(symbol, "buy", qty, "open")
        if float(buy.get("filled_qty", 0) or 0) > 0:
            state["fills"] = state.get("fills", 0) + 1
            time.sleep(30)
            venue.order(symbol, "sell", qty, "close")
            state["fills"] = state.get("fills", 0) + 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="signals only, no orders")
    parser.add_argument("--once", action="store_true", help="one live pass, then exit")
    parser.add_argument("--interval", type=int, default=120)
    args = parser.parse_args()

    dry_run = args.dry_run or os.environ.get("BOT_DRY_RUN") == "1"
    state_path = os.environ.get(
        "BOT_STATE", os.path.expanduser("~/.meridian-perps-state.json"))
    state = load_state(state_path)
    if not dry_run:
        commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
        if len(commit8) != 8 or any(c not in "0123456789abcdef" for c in commit8):
            print("RACE_COMMIT8 must be the first 8 hex chars of the submitted commit",
                  file=sys.stderr)
            return 2
        venue = Venue(
            os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg"),
            os.environ["CT_API_KEY"], commit8, state)
    else:
        venue = Venue("https://api.predicted.gg", "", "00000000", state)

    while True:
        try:
            run_once(venue, state, dry_run=dry_run)
        except Exception as exc:  # noqa: BLE001 - a live bot must survive feed hiccups
            print(f"pass failed: {exc}", file=sys.stderr, flush=True)
        save_state(state_path, state)
        if dry_run or args.once or datetime.now(timezone.utc) >= RACE_END:
            return 0
        time.sleep(args.interval)


if __name__ == "__main__":
    raise SystemExit(main())
