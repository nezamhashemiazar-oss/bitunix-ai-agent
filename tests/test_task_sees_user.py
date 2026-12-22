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


def test_update_task_changes_rules_and_task_cannot_loosen_itself(tmp_path):
    from bitunix_agent.agent.tools import TASK_FORBIDDEN_TOOLS
    import bitunix_agent.agent.tools as tools_mod
    assert {"set_setting", "update_task", "update_risk_settings"} <= TASK_FORBIDDEN_TOOLS
    src = open(tools_mod.__file__).read()
    assert '"add_rule"' in src and "USER UPDATE" in src


def test_go_ahead_and_menu_detection():
    from bitunix_agent.agent.core import is_go_ahead, asks_menu
    assert is_go_ahead("A") and is_go_ahead("Could u just run the task please ?") and is_go_ahead("بزن")
    assert not is_go_ahead("why did the price drop so much yesterday on SKYAI and what does the chart say")
    menu = "How do you want me to handle it?\n\n**A)** Keep it\n**B)** Deposit\n**C)** Skip"
    assert asks_menu(menu)
    assert not asks_menu("Opened LONG SKYAIUSDT 76 @ 0.1263, TP 0.131, SL 0.124.")
