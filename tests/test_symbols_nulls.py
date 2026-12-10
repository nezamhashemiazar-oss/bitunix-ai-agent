"""Regression: the live API sends explicit nulls for offset fields, which must not kill the whole symbol cache."""
from decimal import Decimal

import httpx
import pytest

from bitunix_agent.config import Settings
from bitunix_agent.engine.trading import TradingEngine
from bitunix_agent.exchange.rest import BitunixREST
from bitunix_agent.exchange.symbols import SymbolCache
from tests.fake_exchange import NULL_PAIR, PAIR, FakeExchange


def make():
    fx = FakeExchange()
    rest = BitunixREST("K", "S", transport=httpx.MockTransport(fx))
    return rest, TradingEngine(rest, None, Settings(db_path=":memory:"))


@pytest.mark.asyncio
async def test_null_offsets_do_not_break_the_symbol_cache():
    rest, _ = make()
    cache = SymbolCache(rest)
    await cache.refresh()
    rules = await cache.all()
    assert set(rules) == {PAIR["symbol"], NULL_PAIR["symbol"]}

    # A pair with real values keeps them: the null fix must not blanket-zero every offset.
    btc = await cache.get("btc")
    assert btc.min_buy_price_offset == Decimal("-0.8")
    assert btc.max_sell_price_offset == Decimal("2")

    # A pair that sends null gets a usable zero rather than poisoning the cache.
    bad = await cache.get(NULL_PAIR["symbol"])
    assert bad.min_buy_price_offset == Decimal("0")
    assert bad.max_sell_price_offset == Decimal("0")


@pytest.mark.asyncio
async def test_market_snapshot_survives_a_null_offset_pair():
    _, eng = make()
    snap = await eng.market_snapshot("btc")
    assert snap["rules"]["basePrecision"] >= 0
    assert snap["last"]
