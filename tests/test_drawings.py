"""Chart drawings: validation, line level now (trend projected), describe for the agent, crossing alerts, API route."""
import asyncio

from starlette.testclient import TestClient

from bitunix_agent.agent.core import Agent
from bitunix_agent.config import Settings
from bitunix_agent.engine import drawings as dr
from bitunix_agent.engine.monitor import Monitor
from bitunix_agent.interfaces.http_api import build_app
from bitunix_agent.storage.db import DB

H = 3_600_000
TREND = {"id": "t", "type": "trend", "a": {"t": 0 + H, "p": 100}, "b": {"t": 11 * H, "p": 110}}


def test_clean_drops_bad_and_keeps_good():
    items = dr.clean([TREND, {"type": "nope", "a": {"t": 1, "p": 1}}, {"type": "trend", "a": {"t": 1, "p": 1}},
                      {"type": "hline", "a": {"t": 5, "p": "abc"}}, {"type": "hline", "a": {"t": 5, "p": 50}, "alert": 1, "text": "x" * 500}])
    assert [d["type"] for d in items] == ["trend", "hline"]
    assert items[1]["alert"] is True and len(items[1]["text"]) == 120


def test_trend_projects_forward_not_backward():
    assert dr.price_at(TREND, 6 * H) == 105
    assert dr.price_at(TREND, 21 * H) == 120          # projected past its last point
    assert dr.price_at(TREND, 0) is None              # never before its first point
    ext = dict(TREND, type="ext")
    assert dr.price_at(ext, 0) == 99


def test_describe_zone_fib_plan():
    items = dr.clean([TREND,
                      {"type": "rect", "a": {"t": H, "p": 90}, "b": {"t": 2 * H, "p": 95}},
                      {"type": "fib", "a": {"t": H, "p": 200}, "b": {"t": 2 * H, "p": 100}},
                      {"type": "long", "a": {"t": H, "p": 100}, "b": {"t": 2 * H, "p": 100}, "sl": {"t": H, "p": 98}, "tp": {"t": H, "p": 106}}])
    out = dr.describe(items, 93, now_ms=21 * H)
    t, z, f, plan = out
    assert t["level_now"] == 120 and t["price_vs_line"] == "below" and t["projected"]
    assert z["price_in_zone"] is True
    assert f["levels"]["0.5"] == 150
    assert plan["risk_reward"] == 3.0


def test_crossed():
    h = {"type": "hline", "a": {"t": 1, "p": 100}}
    assert dr.crossed(h, 99, 101, 5) == 100 and dr.crossed(h, 101, 99, 5) == 100 and dr.crossed(h, 98, 99, 5) is None


def test_monitor_fires_line_alert_once():
    db = DB(":memory:")
    db.set_drawings("BTCUSDT", [{"id": "h", "type": "hline", "a": {"t": 1, "p": 100}, "alert": True}])
    sent, prices = [], iter([99, 101, 99, 101])

    class Eng:
        async def last_price(self, s):
            return next(prices)
    m = Monitor.__new__(Monitor)
    m.engine, m.db = Eng(), db

    async def notify(cid, text):
        sent.append(text)
    m.notify = notify
    db.register_chat("c1", "telegram", "1")

    async def run():
        for _ in range(4):
            await m._drawing_alerts()
    asyncio.run(run())
    assert len(sent) == 1 and "crossed" in sent[0]
    assert db.drawings("BTCUSDT")[0]["fired"]


def test_drawings_route_roundtrip_and_tool():
    a = Agent(Settings(db_path=":memory:", llm_api_key="", api_token="T", dry_run=True))
    c = TestClient(build_app(a))
    h = {"Authorization": "Bearer T"}
    assert c.get("/v1/webapp/drawings/btc", headers=h).json()["items"] == []
    r = c.put("/v1/webapp/drawings/btc", headers=h, json={"items": [TREND, {"type": "bad"}]}).json()
    assert r["count"] == 1 and r["symbol"] == "BTCUSDT"
    assert c.get("/v1/webapp/drawings/BTCUSDT", headers=h).json()["items"][0]["id"] == "t"
    assert c.get("/v1/webapp/drawings/BTCUSDT").status_code == 401
    assert c.get("/app/opentick-engine.js").status_code == 200


def test_chart_drawings_tool_registered():
    from bitunix_agent.agent.tools import build_tools
    t = build_tools()["chart_drawings"]
    assert not t.mutating and "symbol" in t.parameters["properties"]
