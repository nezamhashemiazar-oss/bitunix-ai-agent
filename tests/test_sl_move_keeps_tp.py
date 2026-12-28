"""Moving the stop (breakeven / trailing / manual SL) must never delete the take-profit on Bitunix."""
import httpx
import pytest

from bitunix_agent.config import Settings
from bitunix_agent.engine.trading import TradingEngine
from bitunix_agent.exchange.rest import BitunixREST
from tests.fake_exchange import FakeExchange

POS = {"positionId": "p1", "symbol": "BTCUSDT", "qty": "0.1", "side": "LONG", "positionMode": "HEDGE",
       "avgOpenPrice": "59000", "liqPrice": "40000"}


def make():
    fx = FakeExchange()
    fx.positions = [dict(POS)]
    rest = BitunixREST("K", "S", transport=httpx.MockTransport(fx))
    return fx, TradingEngine(rest, None, Settings(dry_run=False, db_path=":memory:"))


def modifies(fx):
    return [b for p, b in fx.posted if p.endswith("/tpsl/position/modify_order")]


@pytest.mark.asyncio
async def test_breakeven_resends_existing_tp():
    fx, eng = make()
    fx.tpsl = [{"id": "t1", "positionId": "p1", "symbol": "BTCUSDT", "tpPrice": "65000", "tpStopType": "LAST_PRICE",
                "slPrice": "57000", "slStopType": "MARK_PRICE"}]
    r = await eng.move_stop_to_breakeven("BTCUSDT")
    assert r["ok"] and r["method"] == "modify_position_tpsl_order", r
    b = modifies(fx)[-1]
    assert b["tpPrice"] == "65000" and b["tpStopType"] == "LAST_PRICE"
    assert float(b["slPrice"]) > 59000


@pytest.mark.asyncio
async def test_tp_change_keeps_sl_and_partial_ladder_is_not_merged():
    fx, eng = make()
    fx.tpsl = [{"id": "t2", "positionId": "p1", "symbol": "BTCUSDT", "tpPrice": "61000", "tpQty": "0.05"},
               {"id": "t1", "positionId": "p1", "symbol": "BTCUSDT", "slPrice": "57000", "slStopType": "MARK_PRICE"}]
    r = await eng.set_tpsl(symbol="BTCUSDT", take_profit=66000)
    assert r["ok"], r
    b = modifies(fx)[-1]
    assert b["tpPrice"] == "66000" and b["slPrice"] == "57000"


@pytest.mark.asyncio
async def test_sl_only_without_existing_tp_sends_no_tp():
    fx, eng = make()
    fx.tpsl = [{"id": "t1", "positionId": "p1", "symbol": "BTCUSDT", "slPrice": "57000"}]
    await eng.set_tpsl(symbol="BTCUSDT", stop_loss=58000)
    assert "tpPrice" not in modifies(fx)[-1]


@pytest.mark.asyncio
@pytest.mark.parametrize("tp_qty", ["0", "0.1", 0])
async def test_tp_kept_when_bitunix_reports_tp_qty_zero_or_full(tp_qty):
    fx, eng = make()
    fx.tpsl = [{"id": "t1", "positionId": "p1", "symbol": "BTCUSDT", "tpPrice": "65000", "tpQty": tp_qty,
                "slPrice": "57000", "slQty": tp_qty}]
    r = await eng.move_stop_to_breakeven("BTCUSDT")
    assert r["ok"], r
    b = modifies(fx)[-1]
    assert b["tpPrice"] == "65000"
