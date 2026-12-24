"""Entry-attached stops must trigger before liquidation (isolated margin)."""
import pytest

from tests.test_engine_and_agent import make, posts


@pytest.mark.asyncio
async def test_isolated_long_stop_beyond_liquidation_is_blocked_at_entry():
    # fake tiers: mmr 0.003; 25x isolated long at 60000 -> liq ~= 60000*(1-0.04+0.003) = 57780
    fx, rest, eng = make()
    r = await eng.open_position(symbol="BTCUSDT", side="LONG", qty=0.01, leverage=25,
                                margin_mode="ISOLATION", take_profit=62000, stop_loss=57000)
    assert r["ok"] is False and r["stage"] == "preflight", r
    assert any("liquidation" in p for p in r["problems"]), r
    assert not posts(fx, "/trade/place_order")


@pytest.mark.asyncio
async def test_isolated_long_stop_inside_liquidation_still_opens():
    fx, rest, eng = make()
    r = await eng.open_position(symbol="BTCUSDT", side="LONG", qty=0.01, leverage=25,
                                margin_mode="ISOLATION", take_profit=62000, stop_loss=58500)
    assert r["ok"], r
    assert posts(fx, "/trade/place_order")


@pytest.mark.asyncio
async def test_isolated_short_stop_beyond_liquidation_is_blocked_at_entry():
    fx, rest, eng = make()
    r = await eng.open_position(symbol="BTCUSDT", side="SHORT", qty=0.01, leverage=25,
                                margin_mode="ISOLATION", take_profit=58000, stop_loss=63000)
    assert r["ok"] is False and r["stage"] == "preflight", r
    assert any("liquidation" in p for p in r["problems"]), r
    assert not posts(fx, "/trade/place_order")


@pytest.mark.asyncio
async def test_cross_long_is_not_blocked_by_the_isolated_estimate():
    # cross liquidation is account-based; the isolated estimate must not reject cross entries
    fx, rest, eng = make()
    r = await eng.open_position(symbol="BTCUSDT", side="LONG", qty=0.01, leverage=25,
                                margin_mode="CROSS", take_profit=62000, stop_loss=57000)
    assert r["ok"], r
    assert posts(fx, "/trade/place_order")
