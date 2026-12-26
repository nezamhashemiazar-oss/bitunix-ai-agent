"""Chart drawings from the web app (OpenTick-style tools): validation, where each line is now, and line alerts.

A drawing is stored in time/price (t = ms epoch, p = price), the same way OpenTick keeps them, so it stays on
the price it marks on every timeframe. The agent reads them through the chart_drawings tool, so a trend line,
zone or fib the user drew is part of its signal reasoning."""
from __future__ import annotations

import time
import uuid

TYPES = {"trend", "ray", "ext", "hline", "vline", "rect", "fib", "long", "short", "text"}
LINE_TYPES = {"trend", "ray", "ext", "hline"}  # can carry a price alert
FIBS = (0, 0.236, 0.382, 0.5, 0.618, 0.786, 1)
MAX_DRAWINGS = 200


def _pt(v) -> dict | None:
    if not isinstance(v, dict):
        return None
    try:
        t, p = float(v.get("t")), float(v.get("p"))
    except (TypeError, ValueError):
        return None
    if not (p == p and t == t) or p <= 0 or t <= 0:  # NaN / nonsense
        return None
    return {"t": t, "p": p}


def clean(items) -> list[dict]:
    """Keep only well-formed drawings (the page is trusted, but the API is reachable with a token)."""
    out = []
    for d in (items or [])[:MAX_DRAWINGS]:
        if not isinstance(d, dict) or d.get("type") not in TYPES:
            continue
        a = _pt(d.get("a"))
        if not a:
            continue
        x = {"id": str(d.get("id") or uuid.uuid4().hex[:10])[:40], "type": d["type"], "a": a,
             "color": str(d.get("color") or "#f59e0b")[:16]}
        if d["type"] not in ("hline", "vline", "text"):
            b = _pt(d.get("b"))
            if not b:
                continue
            x["b"] = b
        for k in ("sl", "tp"):
            if d["type"] in ("long", "short") and _pt(d.get(k)):
                x[k] = _pt(d.get(k))
        if d.get("text"):
            x["text"] = str(d["text"])[:120]
        if d.get("label"):
            x["label"] = str(d["label"])[:60]
        if d["type"] in LINE_TYPES and d.get("alert"):
            x["alert"] = True
            if d.get("fired"):
                x["fired"] = float(d["fired"])
        out.append(x)
    return out


def price_at(d: dict, t: float) -> float | None:
    """Price of a line drawing at time t (ms). A trend line and a ray are projected forward past their last point
    (that is how a trader reads a trend line), never backward before their first point; ext runs both ways."""
    k = d.get("type")
    if k == "hline":
        return d["a"]["p"]
    if k not in ("trend", "ray", "ext"):
        return None
    a, b = d["a"], d["b"]
    if b["t"] == a["t"]:
        return None
    lo = min(a["t"], b["t"])
    if k == "trend" and t < lo:
        return None
    if k == "ray" and ((b["t"] > a["t"] and t < a["t"]) or (b["t"] < a["t"] and t > a["t"])):
        return None
    return a["p"] + (b["p"] - a["p"]) * (t - a["t"]) / (b["t"] - a["t"])


def _pct(x: float, ref: float) -> float:
    return round((x / ref - 1) * 100, 3) if ref else 0.0


def describe(items: list[dict], price: float | None, now_ms: float | None = None) -> list[dict]:
    """Each drawing with what it means at the current price: line level now and distance, zone in/out,
    fib level prices, and a long/short plan's risk:reward."""
    now = now_ms or time.time() * 1000
    out = []
    for d in items:
        k = d["type"]
        r: dict = {"id": d["id"], "type": k}
        if d.get("text"):
            r["text"] = d["text"]
        if d.get("label"):
            r["label"] = d["label"]
        if k in LINE_TYPES:
            lvl = price_at(d, now)
            r["level_now"] = None if lvl is None else round(lvl, 10)
            if k != "hline":
                a, b = d["a"], d["b"]
                per_h = (b["p"] - a["p"]) / ((b["t"] - a["t"]) / 3.6e6) if b["t"] != a["t"] else 0
                r["slope_pct_per_hour"] = round(per_h / a["p"] * 100, 4) if a["p"] else 0
                r["points"] = [a, b]
            if lvl is not None and price:
                r["price_vs_line"] = "above" if price > lvl else "below" if price < lvl else "on"
                r["distance_pct"] = _pct(price, lvl)
            if k == "trend" and lvl is not None and now > max(d["a"]["t"], d["b"]["t"]):
                r["projected"] = True  # level now = the trend line extended to the current time
            if d.get("alert"):
                r["alert"] = "fired" if d.get("fired") else "armed"
        elif k == "rect":
            top, bot = max(d["a"]["p"], d["b"]["p"]), min(d["a"]["p"], d["b"]["p"])
            r.update(zone_top=top, zone_bottom=bot)
            if price:
                r["price_in_zone"] = bot <= price <= top
                r["distance_pct"] = 0.0 if r["price_in_zone"] else _pct(price, top if price > top else bot)
        elif k == "fib":
            hi_p, lo_p = d["a"]["p"], d["b"]["p"]
            r["levels"] = {str(f): round(lo_p + (hi_p - lo_p) * f, 10) for f in FIBS}
            r["from"], r["to"] = d["a"]["p"], d["b"]["p"]
        elif k in ("long", "short"):
            e = d["a"]["p"]
            sl = (d.get("sl") or {}).get("p")
            tp = (d.get("tp") or {}).get("p")
            r.update(entry=e, stop_loss=sl, take_profit=tp)
            if sl and tp and e != sl:
                r["risk_reward"] = round(abs(tp - e) / abs(e - sl), 2)
            if price:
                r["distance_to_entry_pct"] = _pct(price, e)
        elif k == "vline":
            r["time_ms"] = d["a"]["t"]
        out.append(r)
    return out


def crossed(d: dict, prev: float, cur: float, now_ms: float) -> float | None:
    """Line level if price crossed this alert line between two polls, else None."""
    lvl = price_at(d, now_ms)
    if lvl is None or prev is None:
        return None
    if (prev < lvl <= cur) or (prev > lvl >= cur):
        return lvl
    return None
