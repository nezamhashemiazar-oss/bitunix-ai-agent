"""Timeframes come from the caller; analysis includes the live forming candle (WebSocket or live price)."""
import time

import httpx
import pytest

from bitunix_agent.config import Settings
from bitunix_agent.engine.trading import TradingEngine, parse_intervals
from bitunix_agent.exchange.rest import BitunixREST
from bitunix_agent.exchange.ws import BitunixWS
from tests.fake_exchange import FakeExchange


def klines(n=60, start=60000.0):
    return [{"time": 1_700_000_000_000 + i * 60_000, "open": str(start + i * 10), "high": str(start + i * 10 + 15),
             "low": str(start + i * 10 - 5), "close": str(start + i * 10 + 5), "baseVol": "1"} for i in range(n)]


def make():
    fx = FakeExchange()
    fx.klines = klines()
    rest = BitunixREST("K", "S", transport=httpx.MockTransport(fx))
    return fx, rest, TradingEngine(rest, None, Settings(dry_run=False, db_path=":memory:"))


def test_parse_intervals_default_and_validation(monkeypatch):
    monkeypatch.delenv("ANALYSIS_INTERVALS", raising=False)
    assert parse_intervals(None) == ("1m", "3m", "5m", "15m")
    assert parse_intervals("1m, 5m;15m") == ("1m", "5m", "15m")
    assert parse_intervals(["3m", "3m", "1m"]) == ("3m", "1m")
    with pytest.raises(ValueError):
        parse_intervals("2m")


@pytest.mark.asyncio
async def test_multi_timeframe_uses_given_intervals():
    fx, rest, eng = make()
    out = await eng.multi_timeframe("BTCUSDT", ["1m", "3m"])
    assert list(out) == ["1m", "3m"]
    assert out["1m"]["interval"] == "1m" and out["1m"]["rsi14"] is not None
    await rest.close()


@pytest.mark.asyncio
async def test_technical_analysis_includes_live_candle():
    fx, rest, eng = make()
    ta = await eng.technical_analysis("BTCUSDT", "5m")
    assert ta["live_candle"]["source"] == "synthetic"      # no WebSocket in this test
    assert ta["live_candle"]["close"] == 60000.0            # last price from the fake ticker
    assert ta["live_summary"]["candles"] == len(fx.klines) + 1
    assert ta["last_open_time"] == fx.klines[-1]["time"]
    await rest.close()


def test_ws_live_kline_from_push():
    ws = BitunixWS()
    now = int(time.time() * 1000)
    ws.klines[("BTCUSDT", "market_kline_5min")] = {"o": "100", "h": "105", "l": "99", "c": "104",
                                                  "b": "2", "q": "208", "ts": now}
    k = ws.live_kline("BTCUSDT", "5m")
    assert k["close"] == "104" and k["open"] == "100" and k["baseVol"] == "2"
    assert k["time"] == now - now % 300_000 and k["source"] == "ws"
