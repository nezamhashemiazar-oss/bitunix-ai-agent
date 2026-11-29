import asyncio
from decimal import Decimal
from bitunix_agent.engine.monitor import position_leverage
from bitunix_agent.engine.trading import TradingEngine


def test_leverage_field_and_fallback():
    assert position_leverage({"leverage": "40"}) == 40
    assert position_leverage({"margin": "0.5", "entryValue": "20"}) == 40
    assert position_leverage({}) == 1.0


def test_current_stop_sees_partial_sl_and_picks_tightest():
    class R:
        async def get_pending_tpsl_orders(self, **kw):
            return [{"slPrice": "2.60", "slQty": None}, {"slPrice": "2.68", "slQty": "7.6"}]
    eng = TradingEngine.__new__(TradingEngine)
    eng.rest = R()
    assert asyncio.run(eng.current_stop("EVAAUSDT", "1", True)) == Decimal("2.68")
    assert asyncio.run(eng.current_stop("EVAAUSDT", "1", False)) == Decimal("2.60")


def test_guard_sl_stop_type_default_last(monkeypatch):
    from bitunix_agent.engine.monitor import _sl_stop_type
    monkeypatch.delenv("GUARD_SL_STOP_TYPE", raising=False)
    assert _sl_stop_type() == "LAST_PRICE"
    monkeypatch.setenv("GUARD_SL_STOP_TYPE", "mark")
    assert _sl_stop_type() == "MARK_PRICE"
