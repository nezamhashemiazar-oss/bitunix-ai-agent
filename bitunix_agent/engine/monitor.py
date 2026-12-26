"""Background loops: price/funding/PnL alerts, trailing stops, scheduled agent tasks, live account event pushes."""
from __future__ import annotations

import asyncio
import logging
import os
import time
from decimal import Decimal
from typing import Awaitable, Callable

from ..exchange.symbols import D, normalize_symbol
from ..storage.db import DB
from . import scanner as scanner_mod
from .trading import TradingEngine

log = logging.getLogger("bitunix.monitor")

TASK_RULES = ("\n\n(You run unattended on a timer: nobody answers you mid-run. Decide with the task's rules and the "
              "user's latest instructions and ACT. Do not end with a menu of options or 'which one?'. Ask only when "
              "something truly needs the user (funds, a permission), and then still do the safe part now. "
              "When an entry is skipped, give the one concrete reason and the exact price/condition that would trigger it.)")
Notify = Callable[[str, str], Awaitable[None]]   # (chat_id, text)


class Monitor:
    def __init__(self, engine: TradingEngine, db: DB, notify: Notify, run_agent: Callable[[str, str], Awaitable[str]] | None = None,
                 poll_sec: float = 5.0):
        self.engine, self.db, self.notify, self.run_agent = engine, db, notify, run_agent
        self.poll = poll_sec
        self._tasks: list[asyncio.Task] = []
        self._last_task_reply: dict[str, str] = {}
        self._last_task_run: dict[str, float] = {}
        self.margin_rate_alert = Decimal("0.8")  # notify when marginRate crosses this (closer to 1 = closer to liquidation)
        self._warned: set[str] = set()
        self._guard_done: dict[str, set[str]] = {}   # positionId -> {"be", "trail"}
        self.scanner = scanner_mod.Scanner(engine, lambda text: self._broadcast(text))

    def start(self):
        self._tasks = [asyncio.create_task(self._alerts_loop()), asyncio.create_task(self._trailing_loop()),
                       asyncio.create_task(self._tasks_loop()), asyncio.create_task(self._guard_loop()),
                       asyncio.create_task(self._scanner_loop())]
        if self.engine.ws and self.engine.ws._private:
            self._tasks.append(asyncio.create_task(self._events_loop()))

    async def stop(self):
        for t in self._tasks:
            t.cancel()

    async def _broadcast(self, text: str, chat_id: str | None = None):
        targets = [chat_id] if chat_id else [c["chat_id"] for c in self.db.chats()]
        for cid in targets:
            try:
                await self.notify(cid, text)
            except Exception:
                log.exception("notify failed")

    async def _price(self, symbol: str) -> Decimal:
        return await self.engine.last_price(symbol)

    # ---------------------------------------------------------------- alerts
    async def _alerts_loop(self):
        while True:
            try:
                for a in self.db.alerts():
                    v = D(a["value"])
                    if a["kind"] == "price":
                        cur = await self._price(a["symbol"])
                    elif a["kind"] == "mark":
                        cur = await self.engine.mark_price(a["symbol"])
                    elif a["kind"] == "funding":
                        cur = D((await self.engine.rest.get_funding_rate(symbol=a["symbol"]))["fundingRate"])
                    elif a["kind"] == "pnl":
                        ps = await self.engine.positions(a["symbol"])
                        cur = sum((D(p.get("unrealizedPNL", 0)) for p in ps), Decimal(0))
                    else:
                        continue
                    hit = (a["op"] == ">=" and cur >= v) or (a["op"] == "<=" and cur <= v)
                    if hit:
                        self.db.fire_alert(a["id"], bool(a["repeat"]))
                        await self._broadcast(f"🔔 Alert {a['id']}: {a['symbol']} {a['kind']} {cur} {a['op']} {v}. {a['note'] or ''}".strip(), a["chat_id"])
                await self._drawing_alerts()
            except Exception:
                log.exception("alerts loop")
            await asyncio.sleep(self.poll)

    async def _drawing_alerts(self):
        """Alerts on lines drawn in the web app (horizontal, trend, ray, extended): fire once when price crosses."""
        from .drawings import crossed
        prev = self.__dict__.setdefault("_draw_prev", {})
        for sym, items in self.db.all_drawings().items():
            armed = [d for d in items if d.get("alert") and not d.get("fired")]
            if not armed:
                prev.pop(sym, None)
                continue
            cur = float(await self._price(sym))
            last, prev[sym] = prev.get(sym), cur
            if last is None:
                continue
            now = time.time() * 1000
            changed = False
            for d in armed:
                lvl = crossed(d, last, cur, now)
                if lvl is None:
                    continue
                d["fired"] = time.time()
                changed = True
                name = {"hline": "level", "trend": "trend line", "ray": "ray", "ext": "line"}.get(d["type"], d["type"])
                await self._broadcast(f"🔔 {sym} crossed your {name}{' ' + d['label'] if d.get('label') else ''} at {lvl:.6g} "
                                      f"({'up' if cur > last else 'down'}, price {cur:.6g}).", None)
            if changed:
                self.db.set_drawings(sym, items)

    # ---------------------------------------------------------------- trailing stops
    async def _trailing_loop(self):
        while True:
            try:
                for t in self.db.trailing():
                    pos = await self.engine.find_position(t["symbol"], position_id=t["position_id"])
                    if not pos:
                        self.db.stop_trailing(t["position_id"])
                        continue
                    price = await self._trail_price(t["symbol"])
                    long = str(t["side"]).upper() in ("LONG", "BUY")
                    if t["activation_price"] and ((long and price < D(t["activation_price"])) or (not long and price > D(t["activation_price"]))):
                        continue
                    best = D(t["best_price"]) if t["best_price"] else price
                    improved = (long and price > best) or (not long and price < best) or t["best_price"] is None
                    if improved:
                        best = price
                        self.db.update_trailing_best(t["position_id"], float(best))
                        cb = D(t["callback_pct"]) / 100
                        sl = best * (1 - cb) if long else best * (1 + cb)
                        # A trailing stop only ever TIGHTENS. Never move an existing stop (e.g. breakeven) backwards.
                        try:
                            cur = await self.engine.current_stop(t["symbol"], t["position_id"], long)
                        except Exception:
                            log.warning("trailing: could not read current SL for %s, skipping this tick", t["position_id"])
                            continue
                        if cur is not None and ((long and sl <= cur) or (not long and sl >= cur)):
                            continue
                        res = await self.engine.set_tpsl(symbol=t["symbol"], position_id=t["position_id"], stop_loss=sl,
                                                           sl_stop_type=_sl_stop_type())
                        if res.get("ok"):
                            log.info("trailing SL %s -> %s", t["position_id"], sl)
            except Exception:
                log.exception("trailing loop")
            await asyncio.sleep(max(0.2, _env_float("TRAIL_POLL_SEC", 1.0)))

    async def _trail_price(self, symbol: str) -> Decimal:
        """Price the trailing stop follows: TRAIL_PRICE_TYPE=LAST (default, real-time WS ticker) or MARK.
        Subscribes the symbol's WS ticker so the price is live, not a REST snapshot."""
        if os.environ.get("TRAIL_PRICE_TYPE", "LAST").strip().upper().startswith("MARK"):
            return await self.engine.mark_price(symbol)
        ws = getattr(self.engine, "ws", None)
        if ws is not None:
            try:
                await ws.subscribe(normalize_symbol(symbol), "ticker")
            except Exception:
                log.debug("ticker subscribe failed for %s", symbol)
        return await self.engine.last_price(symbol)

    # ---------------------------------------------------------------- auto guard (no LLM)
    async def _guard_loop(self):
        """Code-side GUARD for every open position, without the LLM (so it keeps working when the LLM is rate-limited):
        ROI >= AUTO_GUARD_BE_ROI -> stop to breakeven (never loosens an existing stop);
        ROI >= AUTO_GUARD_TRAIL_ROI -> trailing stop with AUTO_GUARD_TRAIL_CALLBACK %.
        ROI = unrealizedPNL / margin x 100 (what the Bitunix app shows). Settings are read live, so `set AUTO_GUARD=false` turns it off."""
        while True:
            try:
                if _env_bool("AUTO_GUARD", True):
                    await self._guard_tick()
            except Exception:
                log.exception("guard loop")
            await asyncio.sleep(max(3.0, _env_float("AUTO_GUARD_POLL_SEC", 5.0)))

    async def _guard_tick(self):
        be_roi = _env_float("AUTO_GUARD_BE_ROI", 15.0)
        be_off_roi = _env_float("AUTO_GUARD_BE_OFFSET_ROI", 5.0)  # stop placed this ROI % above entry (covers fees), / leverage = price %
        trail_roi = _env_float("AUTO_GUARD_TRAIL_ROI", 20.0)
        cb_roi = _env_float("AUTO_GUARD_TRAIL_CALLBACK_ROI", 10.0)  # callback in ROI %, converted to price % per position leverage
        positions = await self.engine.positions()
        open_ids = {str(p.get("positionId")) for p in positions}
        for pid in list(self._guard_done):
            if pid not in open_ids:
                self._guard_done.pop(pid, None)
        trailing_ids = {str(t["position_id"]) for t in self.db.trailing()}
        for p in positions:
            pid, sym = str(p.get("positionId")), p.get("symbol")
            roi = position_roi(p)
            if roi is None or not sym:
                continue
            done = self._guard_done.setdefault(pid, set())
            if roi >= be_roi and "be" not in done:
                res = await self.engine.move_stop_to_breakeven(sym, position_id=pid, offset_pct=be_off_roi / position_leverage(p),
                                                             sl_stop_type=_sl_stop_type())
                if res.get("ok"):
                    done.add("be")
                    if not res.get("unchanged"):
                        await self._broadcast(f"🛡 {sym}: ROI {roi:.1f}% → stop moved to breakeven.")
            if roi >= trail_roi and "trail" not in done:
                if pid not in trailing_ids:
                    from .trading import pos_direction
                    chat = next((c["chat_id"] for c in self.db.chats()), "")
                    lev = position_leverage(p)
                    cb = cb_roi / lev
                    self.db.set_trailing(pid, chat, sym, pos_direction(p), cb, None)
                    await self._broadcast(f"📈 {sym}: ROI {roi:.1f}% → trailing stop on ({cb_roi:g}% ROI callback = {cb:.3f}% price at {lev:g}x).")
                done.add("trail")

    # ---------------------------------------------------------------- signal scanner (no LLM)
    async def _scanner_loop(self):
        """Code-side signal scanner + auto-entry (engine/scanner.py). Settings are read live: `SCANNER=on/off`."""
        while True:
            try:
                if scanner_mod.enabled():
                    await self.scanner.tick()
            except Exception:
                log.exception("scanner loop")
            await asyncio.sleep(max(5.0, scanner_mod.cfg_f("SCANNER_SCAN_SEC")))

    # ---------------------------------------------------------------- scheduled agent prompts
    async def _run_task(self, t: dict):
        """One scheduled run. The agent works in its OWN context (task:<id>): its history and its chat lock
        are separate from the user's chat, so a long task turn never blocks the user's messages. The reply is
        still sent to the chat that created the task."""
        self.db.bump_task(t["id"], t["every_sec"])
        if not self.run_agent:
            return
        prompt = t["prompt"]
        always = prompt.startswith("!ALWAYS ")
        prompt = prompt.removeprefix("!ALWAYS ")
        if not always:
            prompt += ("\n\n(Quiet task: message the user ONLY if something happened since the last run: "
                       "an entry/exit signal, an order placed or filled, TP/SL hit, a NEW error, or a big move. "
                       "Otherwise reply with exactly: SILENT)")
        prompt += TASK_RULES
        now = time.time()
        since = self._last_task_run.get(t["id"], now - max(float(t["every_sec"]) * 3, 900.0))
        self._last_task_run[t["id"]] = now
        try:
            said = self.db.user_messages_since(t["chat_id"], since)
        except Exception:
            said = []
        if said:
            # The task runs in its own context: without this it never sees the user's answers ("B", "start",
            # "enter now") and keeps asking the same question while the move runs away.
            prompt += ("\n\nTHE USER WROTE SINCE YOUR LAST RUN (newest last). These are instructions for THIS task and "
                       "override its rules where they differ. A bare letter or number picks that option from your last "
                       "report; start/go/yes/enter/بزن/وارد شو/آره means do it now. Act on it in this run:\n"
                       + "\n".join(f"- {m}" for m in said))
        reply = await self.run_agent(f"task:{t['id']}", f"[Scheduled task {t['id']}] {prompt}")
        if not always and not said and _is_quiet(reply, self._last_task_reply.get(t["id"])):
            return
        self._last_task_reply[t["id"]] = reply
        await self._record_report(t, reply)
        await self._broadcast(reply, t["chat_id"])

    async def _record_report(self, t: dict, reply: str):
        """Keep the report in the user's chat history so a reply like "B" is understood by the chat agent too.
        Written under that chat's lock so it never lands between a tool call and its result."""
        locks = getattr(self, "chat_locks", None)
        lock = locks.setdefault(t["chat_id"], asyncio.Lock()) if isinstance(locks, dict) else None
        try:
            msg = {"role": "assistant", "content": f"[Report from scheduled task {t['id']}]\n{reply}"}
            if lock is None:
                self.db.add_message(t["chat_id"], msg)
            else:
                async with lock:
                    self.db.add_message(t["chat_id"], msg)
        except Exception:
            log.exception("could not record task report")

    async def _tasks_loop(self):
        while True:
            try:
                for t in self.db.due_tasks():
                    await self._run_task(t)
            except Exception:
                log.exception("tasks loop")
            await asyncio.sleep(5)

    # ---------------------------------------------------------------- live account events
    async def _events_loop(self):
        q = self.engine.ws.events
        while True:
            evt = await q.get()
            try:
                text = self._format_event(evt)
                if text:
                    await self._broadcast(text)
            except Exception:
                log.exception("event format")

    def _format_event(self, evt: dict) -> str | None:
        k, d = evt.get("kind"), evt.get("data") or {}
        if k == "order":
            st = d.get("orderStatus")
            if st in ("FILLED", "PART_FILLED", "CANCELED", "PART_FILLED_CANCELED"):
                return (f"📦 Order {st}: {d.get('symbol')} {d.get('side')} {d.get('type')} qty {d.get('qty')} "
                        f"@ {d.get('averagePrice') or d.get('price')} (dealt {d.get('dealAmount')}) id {d.get('orderId')}")
        if k == "position":
            ev = d.get("event")
            if ev in ("OPEN", "CLOSE"):
                return (f"📈 Position {ev}: {d.get('symbol')} {d.get('side')} qty {d.get('qty')} lev {d.get('leverage')}x "
                        f"rPnL {d.get('realizedPNL')} uPnL {d.get('unrealizedPNL')}")
        if k == "tpsl":
            if d.get("event") == "CLOSE":
                return f"🎯 TP/SL {d.get('status')}: {d.get('symbol')} position {d.get('positionId')} – {d.get('meaning')}"
        return None


def _is_quiet(reply: str | None, last: str | None) -> bool:
    """Suppress 'nothing new' runs: SILENT, empty, or the same message as last time (ignoring numbers)."""
    import re
    r = (reply or "").strip()
    if not r or r.upper().startswith("SILENT") or r.upper().endswith("SILENT"):
        return True
    if last:
        norm = lambda x: re.sub(r"[\d.,:%+\-~]+", "#", x)
        return norm(r) == norm(last)
    return False


def _sl_stop_type() -> str:
    """Trigger for guard stops (breakeven + trailing): GUARD_SL_STOP_TYPE=LAST_PRICE (default) or MARK_PRICE."""
    v = os.environ.get("GUARD_SL_STOP_TYPE", "LAST_PRICE").strip().upper()
    return "MARK_PRICE" if v.startswith("MARK") else "LAST_PRICE"


def _env_float(name: str, default: float) -> float:
    try:
        return float(str(os.getenv(name, default)).replace("%", "").strip())
    except ValueError:
        return default


def _env_bool(name: str, default: bool) -> bool:
    v = os.getenv(name)
    return default if v is None or v.strip() == "" else v.strip().lower() in ("1", "true", "yes", "on")


def position_leverage(p: dict) -> float:
    """Leverage of a position: its leverage field, else notional / margin, else 1."""
    for v in (p.get("leverage"),):
        try:
            if v and float(v) > 0:
                return float(v)
        except (TypeError, ValueError):
            pass
    try:
        m = float(p.get("margin") or 0)
        n = abs(float(p.get("entryValue") or 0))
        if m > 0 and n > 0:
            return n / m
    except (TypeError, ValueError):
        pass
    return 1.0


def position_roi(p: dict) -> float | None:
    """ROI % as the Bitunix app shows it: unrealizedPNL / margin x 100."""
    try:
        m = float(p.get("margin") or 0)
        if m > 0:
            return float(p.get("unrealizedPNL") or 0) / m * 100
    except (TypeError, ValueError):
        pass
    return None
