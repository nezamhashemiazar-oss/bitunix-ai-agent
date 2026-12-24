"""Telegram menu commands: canonical list validity + deterministic _local_command handling (no LLM)."""
import os
import re

import pytest

from bitunix_agent.agent.core import COMMANDS, Agent
from bitunix_agent.config import Settings

REQUIRED = {
    "skills", "tasks", "mcp", "be", "trailing", "tp", "sl", "symbols", "risk", "margin",
    "stop", "resume", "start", "help", "report", "minconf", "tfminconf", "tfagree",
    "minstrategies", "scaninterval", "autotrade", "deletetasks", "resetall",
    "poshistory", "tradehistory", "tpslhistory", "ordershistory", "codereview",
    "checkai", "setkey", "seturl", "setmodel", "setprovider", "models", "thinking",
    "addskill", "addskillurl", "readskill", "delskill", "addmcp", "delmcp",
}


@pytest.fixture
def agent(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_path / "ws"))
    for k in ("LLM_PROVIDER", "LLM_API_KEY", "LLM_MODEL"):
        monkeypatch.delenv(k, raising=False)
    saved = dict(os.environ)
    a = Agent(Settings(db_path=str(tmp_path / "data" / "agent.db"), llm_api_key="", dry_run=True))
    yield a
    os.environ.clear()
    os.environ.update(saved)


def test_menu_commands_are_valid_and_complete():
    names = [n for n, _ in COMMANDS]
    assert len(names) == len(set(names)), "duplicate command names"
    for name, desc in COMMANDS:
        assert re.fullmatch(r"[a-z][a-z0-9_]{0,31}", name), name
        assert 0 < len(desc) <= 256, (name, desc)
    assert REQUIRED <= set(names)


async def test_help_lists_every_command(agent):
    out = await agent._local_command("/help")
    assert "/minconf" in out and "/checkai" in out and "/resetall" in out and "/thinking" in out
    await agent.stop()


async def test_be_trailing_and_scanner_settings(agent):
    assert "AUTO_GUARD_BE_ROI" in await agent._local_command("/be")
    assert "AUTO_GUARD_TRAIL_CALLBACK_ROI" in await agent._local_command("/trailing")
    assert "SCANNER_MIN_CONF" in await agent._local_command("/minconf")
    assert "Scanner:" in await agent._local_command("/scanner")
    assert "SCANNER_SYMBOLS" in await agent._local_command("/symbols")
    out = await agent._local_command("/minconf 70")
    assert "SCANNER_MIN_CONF" in out and agent.store.get("SCANNER_MIN_CONF") == "70"
    await agent.stop()


async def test_stop_and_resume_toggle_kill_switch_and_scanner(agent):
    out = await agent._local_command("/stop")
    assert "STOPPED" in out
    assert agent.engine.risk.kill_switch is True
    assert os.getenv("SCANNER") == "off"
    out = await agent._local_command("/resume")
    assert "RESUMED" in out
    assert agent.engine.risk.kill_switch is False
    assert os.getenv("SCANNER") == "on"
    await agent.stop()


async def test_setmodel_and_setkey_usage(agent):
    assert "LLM_API_KEY" in await agent._local_command("/setkey")
    out = await agent._local_command("/setmodel menu-test-model")
    assert agent.store.get("LLM_MODEL") == "menu-test-model"
    assert "LLM_MODEL" in out
    await agent.stop()


async def test_tasks_list_delete_and_resetall(agent):
    agent.db.add_task("tg:1", 60, "hello task prompt")
    assert "hello task prompt" in await agent._local_command("/tasks")
    assert "Deleted 1" in await agent._local_command("/deletetasks")
    assert agent.db.tasks() == []
    agent.db.add_message("tg:1", {"role": "user", "content": "hi"})
    agent.db.add_message("task:x", {"role": "user", "content": "tick"})
    out = await agent._local_command("/resetall")
    assert "Cleared 2" in out
    assert agent.db.history("tg:1") == [] and agent.db.history("task:x") == []
    await agent.stop()


async def test_skills_checkai_thinking_codereview(agent):
    assert "no skills" in (await agent._local_command("/skills")).lower()
    agent.skills.save("Scalp Rules", "Only 5m breakouts.", "scalp playbook", always=True)
    out = await agent._local_command("/skills")
    assert "scalp-rules" in out and "always" in out
    assert "/setkey" in await agent._local_command("/checkai")  # llm not configured in this fixture
    assert "temperature" in (await agent._local_command("/thinking")).lower()
    assert "compile:" in await agent._local_command("/codereview")
    await agent.stop()


async def test_plain_text_and_unknown_commands_fall_through(agent):
    assert await agent._local_command("just chatting, no command") is None
    assert await agent._local_command("/notacommand") is None
    await agent.stop()


async def test_status_shows_websocket_state(agent):
    class FakeWS:
        def status(self):
            return {"public_connections": [{"name": "public-0", "connected": True, "channels": 4, "last_msg_age_s": 0.2}],
                    "private": {"connected": True, "logged_in": True, "last_msg_age_s": 0.3}}

    async def fake_account(*a, **k):
        return {"available": "10", "margin": "0", "marginCoin": "USDT",
                "crossUnrealizedPNL": "0", "isolationUnrealizedPNL": "0"}

    async def fake_positions(*a, **k):
        return []

    agent.engine.ws = FakeWS()
    agent.engine.account = fake_account
    agent.engine.positions = fake_positions
    out = await agent._local_command("/status")
    assert "WebSocket public:" in out and "public-0" in out and "private: connected" in out
    await agent.stop()


async def test_add_skill_and_mcp_via_menu_commands(agent):
    out = await agent._local_command("/addskill MenuSkill: always check fees first")
    assert "menuskill" in out
    assert "check fees" in agent.skills.read("MenuSkill")["content"]
    out = await agent._local_command("/skills add Second: second content here")
    assert "second" in out
    assert "second content" in agent.skills.read("Second")["content"]
    out = await agent._local_command("/readskill MenuSkill")
    assert "check fees" in out
    out = await agent._local_command("/delskill MenuSkill")
    assert "deleted" in out.lower()
    assert agent.skills.read("MenuSkill").get("error")
    out = await agent._local_command("/addskillurl not-a-url")
    assert "failed" in out.lower()

    calls = []

    async def fake_add(name, cfg):
        calls.append((name, cfg))
        return {"ok": True, "server": name, "tools": ["ping"]}

    agent.mcp.add = fake_add
    out = await agent._local_command("/addmcp demo https://example.com/mcp")
    assert calls[0] == ("demo", {"url": "https://example.com/mcp", "headers": {}})
    assert "connected" in out and "ping" in out
    out = await agent._local_command("/mcp add local npx -y some-server /tmp")
    assert calls[1][1]["command"] == "npx" and "some-server" in calls[1][1]["args"]
    assert "Usage" in await agent._local_command("/addmcp onlyname")
    out = await agent._local_command("/delmcp nope")
    assert "No MCP server" in out
    await agent.stop()
