import asyncio
import math
from decimal import Decimal

from bitunix_agent.engine import scanner as sc


def _candles(n=200, slope=0.002, start=1.0):
    out, p = [], start
    for i in range(n):
        o = p
        p = p * (1 + slope + 0.004 * math.sin(i / 3))
        out.append({"open": o, "high": max(o, p) * 1.001, "low": min(o, p) * 0.999, "close": p, "baseVol": 100})
    return out


def test_vote_uptrend_is_long_and_downtrend_is_short():
    up = sc.vote(_candles(slope=0.002))
    dn = sc.vote(_candles(slope=-0.002))
    assert up["direction"] == "LONG" and up["agree"] >= 2
    assert dn["direction"] == "SHORT" and dn["agree"] >= 2


def test_gate_rules():
    tf = lambda d, a, c: {"direction": d, "agree": a, "confidence": c}
    ok = sc.gate({"1m": tf("LONG", 4, 90), "5m": tf("LONG", 4, 80), "15m": tf("LONG", 5, 90)},
                 min_conf=80, tf_min_conf=60, min_strategies=2, tf_agree=3)
    assert ok["ok"] and ok["direction"] == "LONG"
    bad = sc.gate({"1m": tf("LONG", 4, 90), "5m": tf("SHORT", 4, 80), "15m": tf("LONG", 5, 90)},
                  min_conf=80, tf_min_conf=60, min_strategies=2, tf_agree=3)
    assert not bad["ok"] and "2 of 3" in bad["reasons"][0]
    low = sc.gate({"1m": tf("LONG", 3, 60), "5m": tf("LONG", 3, 70), "15m": tf("LONG", 3, 70)},
                  min_conf=70, tf_min_conf=60, min_strategies=2, tf_agree=3)
    assert not low["ok"] and any("average" in r for r in low["reasons"])


def test_levels_inside_liquidation_and_rr_grows():
    tf = {"atr": 0.002, "swing_lows": [0.095], "swing_highs": [0.11]}
    weak = sc.levels("LONG", 0.1, tf, 80, 80, 40)
    strong = sc.levels("LONG", 0.1, tf, 100, 80, 40)
    assert weak["stop_loss"] < 0.1 < weak["take_profit"]
    assert 0.1 - weak["stop_loss"] <= 0.8 * 0.1 / 40 + 1e-12
    assert strong["rr"] > weak["rr"]
    s = sc.levels("SHORT", 0.1, tf, 90, 80, 40)
    assert s["take_profit"] < 0.1 < s["stop_loss"]


class _Rules:
    min_trade_volume = Decimal("1")


class _Syms:
    async def get(self, s):
        return _Rules()


class _Rest:
    async def get_kline(self, **kw):
        return _candles(slope=0.002)


class _Eng:
    def __init__(self, avail):
        self.rest, self.symbols, self.avail, self.orders = _Rest(), _Syms(), avail, []

    async def last_price(self, s):
        return Decimal(str(_candles(slope=0.002)[-1]["close"]))

    async def positions(self, s=None):
        return []

    async def account(self):
        return {"available": self.avail}

    async def open_position(self, **kw):
        self.orders.append(kw)
        return {"ok": True, "qty": "1", "take_profit": kw["take_profit"], "stop_loss": kw["stop_loss"]}

    async def find_position(self, *a, **k):
        return {"liqPrice": "0.5"}


def test_tick_enters_when_gate_passes_and_alerts(monkeypatch):
    monkeypatch.setenv("SCANNER_MIN_CONF", "40")
    monkeypatch.setenv("SCANNER_TF_MIN_CONF", "40")
    monkeypatch.setenv("SCANNER_SYMBOLS", "TESTUSDT")
    msgs = []

    async def bc(t):
        msgs.append(t)

    eng = _Eng(avail=200)
    s = sc.Scanner(eng, bc)
    out = asyncio.run(s.tick())
    assert out[0]["gate"]["ok"], out[0]["gate"]
    assert eng.orders and eng.orders[0]["margin_usdt"] == 90 and eng.orders[0]["leverage"] == 40
    assert eng.orders[0]["sl_stop_type"] == "LAST_PRICE"
    assert any("ENTRY" in m for m in msgs) and any("Scanner report" in m for m in msgs)


def test_tick_small_balance_alerts_instead_of_ordering(monkeypatch):
    monkeypatch.setenv("SCANNER_MIN_CONF", "40")
    monkeypatch.setenv("SCANNER_TF_MIN_CONF", "40")
    monkeypatch.setenv("SCANNER_SYMBOLS", "TESTUSDT")
    msgs = []

    async def bc(t):
        msgs.append(t)

    eng = _Eng(avail=0.00001)
    asyncio.run(sc.Scanner(eng, bc).tick())
    assert not eng.orders and any("balance is too small" in m for m in msgs)


def test_levels_clamp_uses_maintenance_margin_not_just_leverage():
    # the live failure: 25x isolated, price 0.009093, mmr 1.53% -> real liq distance 2.47% (0.008868),
    # but price/leverage alone suggested 4%, so the old 0.8x clamp put the stop at -3.2%, beyond liquidation
    tf = {"atr": 0.001, "swing_lows": [0.005], "swing_highs": [0.013]}
    lv = sc.levels("LONG", 0.009093, tf, 80, 80, 25, mmr=0.0153)
    assert lv["stop_loss"] > 0.008868
    assert lv["sl_pct"] <= 0.8 * (100 / 25 - 1.53) + 1e-9


def test_tick_margin_pct_of_available_balance(monkeypatch):
    monkeypatch.setenv("SCANNER_MIN_CONF", "40")
    monkeypatch.setenv("SCANNER_TF_MIN_CONF", "40")
    monkeypatch.setenv("SCANNER_SYMBOLS", "TESTUSDT")
    monkeypatch.setenv("SCANNER_MARGIN_PCT", "25")
    eng = _Eng(avail=200)
    asyncio.run(sc.Scanner(eng, lambda t: asyncio.sleep(0)).tick())
    assert eng.orders and eng.orders[0]["margin_usdt"] == 50  # 25% of the 200 available


class _EngGuard(_Eng):
    def __init__(self, avail):
        super().__init__(avail)
        self.tpsl = []

    async def find_position(self, *a, **k):
        px = float(await self.last_price("TESTUSDT"))
        return {"positionId": "p1", "liqPrice": str(px * 0.995), "avgOpenPrice": str(px)}

    async def set_tpsl(self, **kw):
        self.tpsl.append(kw)
        return {"ok": True}


def test_post_entry_guard_pulls_stop_inside_real_liquidation(monkeypatch):
    monkeypatch.setenv("SCANNER_MIN_CONF", "40")
    monkeypatch.setenv("SCANNER_TF_MIN_CONF", "40")
    monkeypatch.setenv("SCANNER_SYMBOLS", "TESTUSDT")
    msgs = []

    async def bc(t):
        msgs.append(t)

    eng = _EngGuard(avail=200)
    px = float(asyncio.run(eng.last_price("TESTUSDT")))
    asyncio.run(sc.Scanner(eng, bc).tick())
    assert eng.tpsl, msgs
    moved = eng.tpsl[0]["stop_loss"]
    assert px * 0.995 < moved < px  # between liquidation and entry
    assert abs(moved - px * 0.996) < 1e-6
    assert any("moved inside" in m for m in msgs)
