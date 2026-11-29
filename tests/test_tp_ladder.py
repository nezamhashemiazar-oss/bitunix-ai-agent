import pytest

from tests.test_engine_and_agent import make, posts


@pytest.mark.asyncio
async def test_ladder_places_one_partial_tp_per_rung():
    fx, rest, eng = make("HEDGE")
    fx.positions = [{"positionId": "p1", "symbol": "BTCUSDT", "qty": "0.1", "side": "BUY", "positionMode": "HEDGE"}]
    r = await eng.set_tp_ladder(symbol="BTCUSDT", prices=[63000, 61000, 62000, 64000])
    assert r["ok"], r
    sent = posts(fx, "/tpsl/place_order")
    assert [o["tpPrice"] for o in sent] == ["61000", "62000", "63000", "64000"]   # nearest first
    assert [o["tpQty"] for o in sent] == ["0.025", "0.025", "0.025", "0.025"]
    assert not posts(fx, "/tpsl/position/place_order")


@pytest.mark.asyncio
async def test_ladder_last_rung_takes_remainder_and_list_via_set_tpsl():
    fx, rest, eng = make("HEDGE")
    fx.positions = [{"positionId": "p1", "symbol": "BTCUSDT", "qty": "0.1001", "side": "BUY", "positionMode": "HEDGE"}]
    r = await eng.set_tpsl(symbol="BTCUSDT", take_profit=[61000, 62000, 63000])
    assert r["ok"], r
    q = [o["tpQty"] for o in posts(fx, "/tpsl/place_order")]
    assert sum(float(x) for x in q) == pytest.approx(0.1001)


@pytest.mark.asyncio
async def test_ladder_rejects_tp_on_wrong_side():
    fx, rest, eng = make("HEDGE")
    fx.positions = [{"positionId": "p1", "symbol": "BTCUSDT", "qty": "0.1", "side": "BUY", "positionMode": "HEDGE"}]
    r = await eng.set_tp_ladder(symbol="BTCUSDT", prices=[50000, 62000])
    assert not r["ok"] and r["stage"] == "preflight"
    assert not posts(fx, "/tpsl/place_order")


@pytest.mark.asyncio
async def test_open_position_with_take_profits_places_ladder(monkeypatch):
    import asyncio
    from types import SimpleNamespace
    from bitunix_agent.agent.tools import ToolContext, build_tools
    fx, rest, eng = make("HEDGE")

    async def fast_sleep(_):
        fx.positions = [{"positionId": "p9", "symbol": "BTCUSDT", "qty": "0.04", "side": "BUY", "positionMode": "HEDGE"}]
    monkeypatch.setattr(asyncio, "sleep", fast_sleep)
    tool = build_tools()["open_position"]
    ctx = ToolContext(chat_id="t", services=SimpleNamespace(engine=eng, rest=rest))
    r = await tool.fn(ctx, symbol="BTCUSDT", side="LONG", qty=0.04, stop_loss=59000, take_profits=[61000, 62000])
    assert r["ok"] and r["tp_ladder"]["ok"], r
    assert [o["tpQty"] for o in posts(fx, "/tpsl/place_order")] == ["0.02", "0.02"]
    assert "tpPrice" not in posts(fx, "/place_order")[0]
