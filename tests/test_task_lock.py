"""A scheduled task runs in its own agent context, so it never holds the user's chat lock."""
import pytest

from bitunix_agent.engine.monitor import Monitor
from bitunix_agent.storage.db import DB


@pytest.mark.asyncio
async def test_scheduled_task_runs_in_own_context_and_replies_to_chat():
    db = DB(":memory:")
    tid = db.add_task("chat1", 15, "!ALWAYS check OUSDT")
    calls, sent = [], []

    async def run_agent(chat_id, text):
        calls.append((chat_id, text))
        return "report"

    async def notify(chat_id, text):
        sent.append((chat_id, text))

    m = Monitor(None, db, notify, run_agent)
    await m._run_task(db.tasks("chat1")[0])

    assert calls[0][0] == f"task:{tid}"                      # own context, not the user's chat id
    assert calls[0][1].startswith(f"[Scheduled task {tid}]")
    assert sent == [("chat1", "report")]                     # the report still reaches the user's chat
