"""Scheduled tasks see the user's answers, and their reports land in the user's chat history."""
import asyncio
import time

from bitunix_agent.engine.monitor import Monitor
from bitunix_agent.storage.db import DB


def test_task_sees_user_reply_and_report_is_recorded(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    seen = {}

    async def run_agent(chat_id, text):
        seen["chat"], seen["text"] = chat_id, text
        return "Entered LONG on the pullback."

    sent = []

    async def notify(chat_id, text):
        sent.append((chat_id, text))

    m = Monitor(engine=None, db=db, notify=notify, run_agent=run_agent)
    tid = db.add_task("owner", 60, "watch SKYAIUSDT", first_run=time.time() - 1)
    db.add_message("owner", {"role": "assistant", "content": "A) enter now B) limit on pullback. Which one?"})
    db.add_message("owner", {"role": "user", "content": "B"})
    task = next(t for t in db.due_tasks() if t["id"] == tid)
    asyncio.run(m._run_task(task))

    assert seen["chat"] == f"task:{tid}"
    assert "THE USER WROTE SINCE YOUR LAST RUN" in seen["text"] and "- B" in seen["text"]
    assert "Do not end with a menu" in seen["text"]
    hist = db.history("owner", 10)
    assert hist[-1]["role"] == "assistant" and "Report from scheduled task" in hist[-1]["content"]
    assert sent and sent[-1][0] == "owner"


def test_user_messages_since_only_user_text(tmp_path):
    db = DB(str(tmp_path / "t.db"))
    t0 = time.time() - 1
    db.add_message("c", {"role": "assistant", "content": "menu"})
    db.add_message("c", {"role": "user", "content": "start"})
    assert db.user_messages_since("c", t0) == ["start"]
    assert db.user_messages_since("c", time.time() + 5) == []
