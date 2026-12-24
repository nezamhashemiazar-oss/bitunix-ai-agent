"""Signal scanner + auto-entry, in code (no LLM decides anything here).

Every SCANNER_SCAN_SEC seconds, for each symbol in SCANNER_SYMBOLS and each timeframe in SCANNER_TIMEFRAMES, five
strategies vote LONG / SHORT / none:
  1. EMA trend      close > EMA20 > EMA50 (LONG) / close < EMA20 < EMA50 (SHORT)
  2. MACD           histogram > 0 and MACD > signal / the opposite
  3. RSI momentum   RSI14 in 55..78 (LONG) / 22..45 (SHORT)  (no entry into an exhausted extreme)
  4. Mean / VWAP    close above BB mid and VWAP / below both
  5. StochRSI       K > D and K < 85 / K < D and K > 15
A timeframe's direction is the side with more votes. Its confidence = votes/5*100, +10 when ADX >= 25 (trending),
-10 when ADX < 18 (choppy), clamped 0..100.

ENTRY GATE (all must hold, every number is a setting):
  - at least SCANNER_TF_AGREE timeframes point the same way,
  - each of them has >= SCANNER_MIN_STRATEGIES votes and confidence >= SCANNER_TF_MIN_CONF,
  - the average confidence of the timeframes is >= SCANNER_MIN_CONF,
  - fewer than SCANNER_MAX_POSITIONS positions are open.
Then it opens a MARKET order right away (no waiting for the user) with SCANNER_MARGIN_USDT margin (capped by the
available balance, raised to the exchange minimum when that fits), SCANNER_LEVERAGE, SCANNER_MARGIN_MODE, and TP/SL
from the signal: SL behind the nearest swing (min 1.2 ATR, max 3 ATR, always inside the liquidation distance),
TP = SL distance x R:R, where R:R grows from 1.5 to 3 with the signal's strength. TP/SL trigger SCANNER_TPSL_TRIGGER.
The risk guard is never bypassed: when it blocks, the alert says why.
Breakeven / trailing are done by the monitor's guard (AUTO_GUARD_BE_ROI / AUTO_GUARD_TRAIL_ROI).
"""
from __future__ import annotations

import logging
import os
import time

from . import indicators as ind

log = logging.getLogger("bitunix.scanner")

DEFAULTS = {
    "SCANNER": "off", "SCANNER_SYMBOLS": "SKYAIUSDT", "SCANNER_TIMEFRAMES": "1m,5m,15m",
    "SCANNER_MIN_CONF": "80", "SCANNER_TF_MIN_CONF": "60", "SCANNER_MIN_STRATEGIES": "2", "SCANNER_TF_AGREE": "3",
    "SCANNER_LEVERAGE": "40", "SCANNER_MARGIN_MODE": "CROSS", "SCANNER_MARGIN_USDT": "90", "SCANNER_MARGIN_PCT": "0",
    "SCANNER_SCAN_SEC": "15", "SCANNER_REPORT_SEC": "60", "SCANNER_MAX_POSITIONS": "1",
    "SCANNER_TPSL_TRIGGER": "LAST_PRICE",
}


def cfg(name: str) -> str:
    v = os.getenv(name)
    return DEFAULTS.get(name, "") if v is None or v.strip() == "" else v.strip()


def cfg_f(name: str) -> float:
    try:
        return float(cfg(name).replace("%", "").replace("x", "").replace("X", ""))
    except ValueError:
        return float(DEFAULTS[name])


def enabled() -> bool:
    return cfg("SCANNER").lower() in ("1", "on", "true", "yes")


def config() -> dict:
    return {k: cfg(k) for k in DEFAULTS}


# ---------------------------------------------------------------- strategies (pure functions)
def vote(candles: list[dict]) -> dict:
    """The five strategy votes and the timeframe verdict for one candle list (oldest first)."""
    h = [float(c["high"]) for c in candles]
    lo = [float(c["low"]) for c in candles]
    c = [float(x["close"]) for x in candles]
    v = [float(x.get("baseVol") or 0) for x in candles]
    if len(c) < 60:
        return {"error": f"need 60 candles, got {len(c)}", "direction": None, "confidence": 0, "votes": {}}
    last = c[-1]
    e20, e50 = ind.ema(c, 20)[-1], ind.ema(c, 50)[-1]
    m, s, hist = ind.macd(c)
    r = ind.rsi(c)[-1]
    up, mid, low = ind.bollinger(c)
    vw = ind.vwap(h, lo, c, v)[-1] if any(v) else None
    k, d = ind.stoch_rsi(c)
    adx = ind.adx(h, lo, c)
    a = ind.atr(h, lo, c)[-1]

    def side(long_ok, short_ok):
        return "LONG" if long_ok else "SHORT" if short_ok else None

    votes = {
        "ema_trend": side(e20 is not None and e50 is not None and last > e20 > e50,
                          e20 is not None and e50 is not None and last < e20 < e50),
        "macd": side(hist[-1] is not None and hist[-1] > 0 and m[-1] > s[-1],
                     hist[-1] is not None and hist[-1] < 0 and m[-1] < s[-1]),
        "rsi": side(r is not None and 55 <= r <= 78, r is not None and 22 <= r <= 45),
        "mean_vwap": side(mid[-1] is not None and last > mid[-1] and (vw is None or last > vw),
                          mid[-1] is not None and last < mid[-1] and (vw is None or last < vw)),
        "stoch_rsi": side(k is not None and d is not None and k > d and k < 85,
                          k is not None and d is not None and k < d and k > 15),
    }
    nl = sum(1 for x in votes.values() if x == "LONG")
    ns = sum(1 for x in votes.values() if x == "SHORT")
    direction = "LONG" if nl > ns else "SHORT" if ns > nl else None
    agree = max(nl, ns) if direction else 0
    conf = agree / 5 * 100
    if direction and adx is not None:
        conf += 10 if adx >= 25 else -10 if adx < 18 else 0
    conf = max(0.0, min(100.0, conf))
    highs, lows = ind.swing_levels(h, lo)
    return {"direction": direction, "agree": agree, "confidence": round(conf, 1), "votes": votes,
            "adx": None if adx is None else round(adx, 1), "rsi": None if r is None else round(r, 1),
            "atr": a, "price": last, "swing_highs": highs, "swing_lows": lows}


def gate(tfs: dict[str, dict], *, min_conf: float, tf_min_conf: float, min_strategies: int, tf_agree: int) -> dict:
    """Decide the trade from the per-timeframe verdicts. Returns ok, direction, confidence and the exact reason."""
    dirs = [t.get("direction") for t in tfs.values()]
    nl, ns = dirs.count("LONG"), dirs.count("SHORT")
    direction = "LONG" if nl > ns else "SHORT" if ns > nl else None
    confs = [float(t.get("confidence") or 0) for t in tfs.values()]
    avg = round(sum(confs) / len(confs), 1) if confs else 0.0
    out = {"ok": False, "direction": direction, "confidence": avg, "reasons": []}
    if not direction:
        out["reasons"].append("timeframes have no common direction")
        return out
    same = [iv for iv, t in tfs.items() if t.get("direction") == direction]
    if len(same) < tf_agree:
        out["reasons"].append(f"only {len(same)} of {len(tfs)} timeframes {direction} (need {tf_agree})")
    for iv in same:
        t = tfs[iv]
        if t.get("agree", 0) < min_strategies:
            out["reasons"].append(f"{iv}: {t.get('agree', 0)}/5 strategies (need {min_strategies})")
        if float(t.get("confidence") or 0) < tf_min_conf:
            out["reasons"].append(f"{iv}: confidence {t.get('confidence')} < {tf_min_conf:g}")
    if avg < min_conf:
        out["reasons"].append(f"average confidence {avg} < {min_conf:g}")
    out["ok"] = not out["reasons"]
    return out


def levels(direction: str, price: float, tf: dict, confidence: float, min_conf: float, leverage: float,
           mmr: float = 0.005) -> dict:
    """Signal-based SL/TP: SL behind the nearest swing (1.2..3 ATR, inside the liquidation distance),
    TP = SL distance x R:R, R:R 1.5 (signal just passed the gate) .. 3 (confidence 100)."""
    a = float(tf.get("atr") or 0) or price * 0.004
    long = direction == "LONG"
    swings = [x for x in (tf.get("swing_lows") if long else tf.get("swing_highs")) or [] if (x < price if long else x > price)]
    struct = (abs(price - (max(swings) if long else min(swings))) + 0.2 * a) if swings else 1.5 * a
    sl_dist = min(max(struct, 1.2 * a), 3 * a)
    # Isolated liquidation distance is price*(1/leverage - maintenance margin), NOT price/leverage:
    # ignoring mmr puts the stop beyond liquidation on high-mmr pairs (e.g. -3.2% stop vs -2.47% liq at 25x).
    liq_dist = price * max(1.0 / max(leverage, 1.0) - float(mmr or 0), 0.0)
    sl_dist = min(sl_dist, 0.8 * liq_dist)  # cross liquidation is further away, so this stays the safe side
    strength = 0.0 if confidence <= min_conf else min(1.0, (confidence - min_conf) / max(100 - min_conf, 1e-9))
    rr = 1.5 + 1.5 * strength
    tp_dist = sl_dist * rr
    sl = price - sl_dist if long else price + sl_dist
    tp = price + tp_dist if long else price - tp_dist
    return {"take_profit": tp, "stop_loss": sl, "rr": round(rr, 2), "sl_pct": round(sl_dist / price * 100, 3),
            "tp_pct": round(tp_dist / price * 100, 3)}


# ---------------------------------------------------------------- the loop body
class Scanner:
    def __init__(self, engine, broadcast):
        self.engine, self.broadcast = engine, broadcast
        self.last: dict[str, dict] = {}
        self._last_report = 0.0
        self._last_entry: dict[str, float] = {}

    async def candles(self, symbol: str, interval: str) -> list[dict]:
        cs = list(await self.engine.rest.get_kline(symbol=symbol, interval=interval, limit=200, type="LAST_PRICE") or [])
        try:  # forming candle from the live price, so the signal is not one candle late
            p = float(await self.engine.last_price(symbol))
            if cs:
                prev = float(cs[-1]["close"])
                cs.append({"open": prev, "high": max(prev, p), "low": min(prev, p), "close": p, "baseVol": 0})
        except Exception:
            pass
        return cs

    async def analyse(self, symbol: str) -> dict:
        tfs = {}
        for iv in [x.strip() for x in cfg("SCANNER_TIMEFRAMES").replace(" ", "").split(",") if x.strip()]:
            try:
                tfs[iv] = vote(await self.candles(symbol, iv))
            except Exception as e:
                tfs[iv] = {"error": str(e), "direction": None, "confidence": 0, "agree": 0}
        g = gate(tfs, min_conf=cfg_f("SCANNER_MIN_CONF"), tf_min_conf=cfg_f("SCANNER_TF_MIN_CONF"),
                 min_strategies=int(cfg_f("SCANNER_MIN_STRATEGIES")), tf_agree=int(cfg_f("SCANNER_TF_AGREE")))
        res = {"symbol": symbol, "time": time.time(), "timeframes": tfs, "gate": g}
        self.last[symbol] = res
        return res

    async def tick(self) -> list[dict]:
        out = []
        for sym in [s.strip().upper() for s in cfg("SCANNER_SYMBOLS").split(",") if s.strip()]:
            try:
                res = await self.analyse(sym)
                if res["gate"]["ok"]:
                    res["entry"] = await self.enter(sym, res)
                out.append(res)
            except Exception as e:
                log.exception("scanner %s", sym)
                out.append({"symbol": sym, "error": str(e)})
        if time.time() - self._last_report >= cfg_f("SCANNER_REPORT_SEC"):
            self._last_report = time.time()
            await self.broadcast(self.report(out))
        return out

    async def enter(self, symbol: str, res: dict) -> dict:
        g = res["gate"]
        positions = await self.engine.positions()
        if len(positions) >= int(cfg_f("SCANNER_MAX_POSITIONS")):
            return {"ok": False, "skipped": f"{len(positions)} position(s) open (max {int(cfg_f('SCANNER_MAX_POSITIONS'))})"}
        if time.time() - self._last_entry.get(symbol, 0) < 30:   # never fire twice on the same tick burst
            return {"ok": False, "skipped": "entry sent less than 30 s ago"}
        lev = int(cfg_f("SCANNER_LEVERAGE"))
        price = float(await self.engine.last_price(symbol))
        tfs = res["timeframes"]
        mid_tf = tfs[sorted(tfs, key=lambda k: _iv_sec(k))[len(tfs) // 2]] if tfs else {}
        acct = await self.engine.account()
        avail = float(acct.get("available") or 0)
        pct = cfg_f("SCANNER_MARGIN_PCT")
        if pct > 0:
            margin = avail * min(pct, 95.0) / 100.0
        else:
            margin = min(cfg_f("SCANNER_MARGIN_USDT"), avail * 0.95)
        rules = await self.engine.symbols.get(symbol)
        min_margin = float(rules.min_trade_volume) * price / lev
        if margin < min_margin:
            if min_margin <= avail * 0.95:
                margin = min_margin * 1.01
            else:
                msg = (f"⚠️ {symbol} {g['direction']} signal ({g['confidence']}%) but balance is too small: available "
                       f"{avail:.4f} USDT, exchange minimum needs {min_margin:.4f} USDT margin at {lev}x.")
                await self.broadcast(msg)
                return {"ok": False, "skipped": msg}
        mmr = 0.005
        try:
            est = await self.engine.estimate_liquidation(symbol=symbol, side=g["direction"], entry=price,
                                                         leverage=lev, qty=margin * lev / price)
            mmr = float(est.get("maintenance_margin_rate") or mmr)
        except Exception:
            pass
        lv = levels(g["direction"], price, mid_tf, g["confidence"], cfg_f("SCANNER_MIN_CONF"), lev, mmr=mmr)
        trig = "MARK_PRICE" if cfg("SCANNER_TPSL_TRIGGER").upper().startswith("MARK") else "LAST_PRICE"
        self._last_entry[symbol] = time.time()
        r = await self.engine.open_position(symbol=symbol, side=g["direction"], order_type="MARKET", margin_usdt=margin,
                                            leverage=lev, margin_mode=cfg("SCANNER_MARGIN_MODE"),
                                            take_profit=lv["take_profit"], stop_loss=lv["stop_loss"],
                                            tp_stop_type=trig, sl_stop_type=trig)
        if not r.get("ok"):
            why = "; ".join(r.get("violations") or r.get("problems") or [str(r.get("error") or r)])
            await self.broadcast(f"⛔ {symbol} {g['direction']} signal ({g['confidence']}%) passed, order NOT placed: {why}")
            return r
        liq = None
        p = None
        try:
            p = await self.engine.find_position(symbol, side=g["direction"])
            liq = p and (p.get("liqPrice") or p.get("liquidationPrice"))
        except Exception:
            pass
        # HARD GUARD: the real liquidation price wins over the estimate (fees/funding move it closer).
        # If the placed SL sits at/behind it, pull the SL inside (80% of the entry->liq distance).
        if liq and p:
            try:
                liq_f, entry_f = float(liq), float(p.get("avgOpenPrice") or price)
                long = g["direction"] == "LONG"
                bad = (lv["stop_loss"] <= liq_f) if long else (lv["stop_loss"] >= liq_f)
                if bad:
                    safe = entry_f - 0.8 * abs(entry_f - liq_f) if long else entry_f + 0.8 * abs(entry_f - liq_f)
                    await self.engine.set_tpsl(symbol=symbol, side=g["direction"], position_id=p.get("positionId"),
                                               stop_loss=round(safe, 8), sl_stop_type=trig)
                    lv["stop_loss"] = round(safe, 8)
                    lv["sl_pct"] = round(abs(entry_f - safe) / entry_f * 100, 3)
                    await self.broadcast(f"🛡 {symbol} SL was outside liquidation ({liq_f:g}) → moved inside to {safe:g}")
            except Exception:
                log.exception("liq guard %s", symbol)
        await self.broadcast(
            f"🚀 ENTRY {symbol} {g['direction']} {lev}x {cfg('SCANNER_MARGIN_MODE').upper()}\n"
            f"Price ~{price:g} | qty {r.get('qty')} | margin ~{margin:.4f} USDT\n"
            f"TP {r.get('take_profit')} (+{lv['tp_pct']}%) | SL {r.get('stop_loss')} (-{lv['sl_pct']}%) | R:R {lv['rr']}\n"
            f"Liquidation {liq or 'n/a'} | confidence {g['confidence']}%")
        return r

    def report(self, results: list[dict]) -> str:
        lines = ["📊 Scanner report"]
        for res in results:
            if res.get("error"):
                lines.append(f"{res['symbol']}: error {res['error']}")
                continue
            g = res["gate"]
            tf = " | ".join(f"{iv} {t.get('direction') or '-'} {t.get('agree', 0)}/5 {t.get('confidence', 0):g}%"
                            for iv, t in res["timeframes"].items())
            lines.append(f"{res['symbol']} ~{_price(res)}: {tf} | avg {g['confidence']}%")
            if res.get("entry"):
                e = res["entry"]
                lines.append("→ ENTERED" if e.get("ok") else f"→ signal, no entry: {e.get('skipped') or 'see alert'}")
            else:
                lines.append("→ waiting: " + ("; ".join(g["reasons"]) or "-"))
        return "\n".join(lines)


def _price(res: dict):
    for t in res["timeframes"].values():
        if t.get("price"):
            return f"{t['price']:g}"
    return "?"


def _iv_sec(iv: str) -> int:
    n = int("".join(ch for ch in iv if ch.isdigit()) or 1)
    u = iv[-1].lower()
    return n * {"m": 60, "h": 3600, "d": 86400, "w": 604800}.get(u, 60) if iv[-1] != "M" else n * 2592000
