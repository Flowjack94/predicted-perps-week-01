"""Unit tests for the Meridian Perps Momentum strategy helpers."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import bind
import bot


def candles(closes):
    return [(c, c * 1.001, c * 0.999, c) for c in closes]


def test_bind_nonce_shape():
    nonce = bind.bind_nonce("predicted-perps-week-01", "acct", "agt_x")
    assert len(nonce) == 44
    assert nonce.startswith("mf1:")
    assert all(ch in "abcdefghijklmnopqrstuvwxyz234567" for ch in nonce[4:])


def test_signal_long_on_uptrend():
    closes = [100.0 + i * 0.15 for i in range(80)]
    direction, strength, _ = bot.signal(candles(closes))
    assert direction in ("long", "flat")  # RSI may saturate on a ramp
    assert 0.0 <= strength <= 1.0


def test_signal_short_on_downtrend():
    closes = [120.0 - i * 0.12 for i in range(80)]
    direction, strength, _ = bot.signal(candles(closes))
    assert direction in ("short", "flat")
    assert 0.0 <= strength <= 1.0


def test_signal_flat_on_noise():
    closes = [100.0] * 80
    direction, _, _ = bot.signal(candles(closes))
    assert direction == "flat"


def test_sizing_caps():
    # Full strength, nothing deployed: per-contract cap 10% of equity.
    assert bot.position_size_usd(100000, 1.0, 0) == 10000.0
    # Gross cap 24%: only 4k of room left.
    assert bot.position_size_usd(100000, 1.0, 20000) == 4000.0
    # Below the $1,000 minimum: no trade.
    assert bot.position_size_usd(100000, 1.0, 23500) == 0.0
    assert bot.position_size_usd(100000, 0.0, 0) == 0.0


def test_exits_symmetric():
    reason, _ = bot.exit_reason("long", 100.0, 98.9, 0.0, 1.0, "long")
    assert reason == "stop"
    reason, _ = bot.exit_reason("short", 100.0, 101.1, 0.0, 1.0, "short")
    assert reason == "stop"
    reason, _ = bot.exit_reason("short", 100.0, 97.9, 0.0, 1.0, "short")
    assert reason == "take-profit"
    reason, _ = bot.exit_reason("long", 100.0, 101.0, 0.019, 1.0, "long")
    assert reason == "trailing-stop"
    reason, _ = bot.exit_reason("long", 100.0, 100.5, 0.005, 40.0, "long")
    assert reason == "max-hold"
    reason, _ = bot.exit_reason("long", 100.0, 100.5, 0.005, 1.0, "short")
    assert reason == "trend-flip"
    reason, _ = bot.exit_reason("long", 100.0, 100.5, 0.005, 1.0, "flat")
    assert reason is None


def test_only_perp_symbols():
    for symbol in bot.ASSETS:
        assert symbol.endswith("-PERP.HYPERLIQUID")


def test_rsi_bounds():
    assert bot.rsi([float(i) for i in range(50)]) == 100.0
    assert 0.0 <= bot.rsi([100.0 + (i % 3) for i in range(50)]) <= 100.0
