"""High-level trading engine on top of the raw endpoints.

Knows the rules the docs spread across pages, so the agent does not have to:
- HEDGE mode order parameters (tradeSide / positionId), per the official docs
- leverage + margin mode set before opening, only when different
- qty from USDT notional, margin, or risk-to-stop; rounded to basePrecision; min/max volume
- price rounded to quotePrecision; priceProtectScope band; TP/SL direction checks vs mark/entry/liq
- orders above maxLimit/maxMarket volume split into batch_order chunks of <= 5
- full close via flash_close_position, partial close via place_order, HEDGE mode
- position TP/SL vs partial TP/SL chosen automatically; existing ones modified instead of duplicated
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from decimal import Decimal
from typing import Any

from ..config import Settings
from ..exchange.constants import INTERVAL_MS
from ..exchange.errors import BitunixAPIError
from ..exchange.rest import BitunixREST
from ..exchange.symbols import D, SymbolCache, normalize_symbol
from ..exchange.validation import fmt_decimal
from ..exchange.ws import BitunixWS
from . import indicators
from .risk import RiskManager

log = logging.getLogger("bitunix.engine")

LONG_ALIASES = {"LONG", "BUY", "BULL", "UP", "L"}
SHORT_ALIASES = {"SHORT", "SELL", "BEAR", "DOWN", "S"}
DEFAULT_INTERVALS = "1m,3m,5m,15m"   # overridable: `set ANALYSIS_INTERVALS=...` or the intervals argument


def parse_intervals(intervals: Any = None) -> tuple[str, ...]:
    """'1m,5m' or ['1m','5m'] -> validated unique tuple. None/'' reads ANALYSIS_INTERVALS."""
    if intervals is None or intervals == "":
        intervals = os.getenv("ANALYSIS_INTERVALS", DEFAULT_INTERVALS)
    if isinstance(intervals, str):
        items = [x.strip() for x in intervals.replace(";", ",").split(",") if x.strip()]
    else:
        items = [str(x).strip() for x in intervals if str(x).strip()]
    bad = [i for i in items if i not in INTERVAL_MS]
    if bad:
        raise ValueError(f"unknown interval(s) {bad}; use one of {list(INTERVAL_MS)}")
    return tuple(dict.fromkeys(items)) or tuple(DEFAULT_INTERVALS.split(","))


def direction(x: str) -> str:
    u = x.strip().upper()
    if u in LONG_ALIASES:
        return "LONG"
    if u in SHORT_ALIASES:
        return "SHORT"
    raise ValueError(f"direction must be LONG or SHORT, got {x!r}")


def pos_is_long(pos: dict) -> bool:
    """A live HEDGE position reports side BUY for a long (docs say LONG); accept both, like agentic-ai-trader's roi_pct."""
    return str(pos.get("side") or "").upper() in ("LONG", "BUY")


def pos_direction(pos: dict) -> str:
    return "LONG" if pos_is_long(pos) else "SHORT"


class TradingEngine:
    def __init__(self, rest: BitunixREST, ws: BitunixWS | None, settings: Settings, risk: RiskManager | None = None):
        self.rest = rest
        self.ws = ws
        self.s = settings
        self.symbols = SymbolCache(rest)
        self.risk = risk or RiskManager(settings)
        self._kline_lock = asyncio.Lock()   # WS keeps one kline interval per symbol: serialize live-candle reads

    # ------------------------------------------------------------------ reads
    async def account(self) -> dict:
        acct = await self.rest.get_single_account(marginCoin=self.s.margin_coin)
        # Learn the account's real position mode so validation and the smart order shapes follow it
        # (docs: HEDGE uses tradeSide OPEN/CLOSE; ONE_WAY does not).
        pm = str((acct or {}).get("positionMode") or "").upper()
        if pm in ("ONE_WAY", "HEDGE"):
            self.rest.position_mode = pm
        return acct

    async def position_mode(self) -> str:
        """The account's position mode (ONE_WAY|HEDGE), refreshed from the account each call."""
        try:
            await self.account()
        except Exception:
            pass
        return getattr(self.rest, "position_mode", "HEDGE") or "HEDGE"

    async def positions(self, symbol: str | None = None, sub_account_id=None, include_sub_accounts=None) -> list[dict]:
        """Official get_pending_positions. Docs: with subAccountId returns that sub-account's positions only;
        without it returns the main account plus all sub-accounts the API key can access.
        includeSubAccounts toggles the sub-account query."""
        kw: dict[str, Any] = {"symbol": normalize_symbol(symbol)} if symbol else {}
        if sub_account_id is not None:
            kw["subAccountId"] = sub_account_id
        if include_sub_accounts is not None:
            kw["includeSubAccounts"] = include_sub_accounts
        return await self.rest.get_pending_positions(**kw) or []

    async def find_position(self, symbol: str, side: str | None = None, position_id: str | None = None) -> dict | None:
        ps = await self.positions(symbol)
        if position_id:
            return next((p for p in ps if str(p["positionId"]) == str(position_id)), None)
        if side:
            ps = [p for p in ps if pos_direction(p) == direction(side)]
        return ps[0] if len(ps) == 1 else (max(ps, key=lambda p: abs(D(p.get("qty", 0)))) if ps else None)

    async def mark_price(self, symbol: str) -> Decimal:
        symbol = normalize_symbol(symbol)
        if self.ws and symbol in self.ws.prices and self.ws.prices[symbol].get("mp"):
            return D(self.ws.prices[symbol]["mp"])
        fr = await self.rest.get_funding_rate(symbol=symbol)
        return D(fr["markPrice"])

    async def last_price(self, symbol: str) -> Decimal:
        symbol = normalize_symbol(symbol)
        if self.ws and self.ws.tickers.get(symbol, {}).get("la"):
            return D(self.ws.tickers[symbol]["la"])
        t = await self.rest.get_tickers(symbols=symbol)
        return D(t[0]["lastPrice"])

    async def overview(self, symbol: str | None = None, sub_account_id=None, include_sub_accounts=None) -> dict:
        # sub-account params apply to the positions list only (official get_pending_positions semantics);
        # account/orders below stay the main account's.
        acct, pos, orders, tpsl = await asyncio.gather(
            self.account(), self.positions(symbol=symbol, sub_account_id=sub_account_id,
                                            include_sub_accounts=include_sub_accounts), self.rest.get_pending_orders(limit=100),
            self.rest.get_pending_tpsl_orders(limit=100), return_exceptions=True)
        def ok(x):
            return {"error": str(x)} if isinstance(x, Exception) else x
        return {"account": ok(acct), "positions": ok(pos), "open_orders": ok(orders), "tpsl_orders": ok(tpsl),
                "risk": self.risk.status(), "dry_run": self.rest.dry_run}

    async def market_snapshot(self, symbol: str) -> dict:
        symbol = normalize_symbol(symbol)
        rules = await self.symbols.get(symbol)
        tick, fr, depth = await asyncio.gather(self.rest.get_tickers(symbols=symbol), self.rest.get_funding_rate(symbol=symbol),
                                               self.rest.get_depth(symbol=symbol, limit="50"))
        t = tick[0] if tick else {}
        bids = sum(D(q) for _, q in depth["bids"][:20]); asks = sum(D(q) for _, q in depth["asks"][:20])
        best_bid, best_ask = D(depth["bids"][0][0]), D(depth["asks"][0][0])
        last, opn = D(t.get("lastPrice") or t.get("last")), D(t.get("open") or 0)
        return {
            "symbol": symbol, "last": str(last), "mark": fr.get("markPrice"), "index": fr.get("indexPrice"),
            "change_24h_pct": round(float((last / opn - 1) * 100), 3) if opn else None,
            "high_24h": t.get("high"), "low_24h": t.get("low"), "base_vol_24h": t.get("baseVol"), "quote_vol_24h": t.get("quoteVol"),
            "funding_rate_raw": fr.get("fundingRate"),
            "funding_note": "get_funding_rate returns the rate in percent units on the live API (e.g. 0.0083 = 0.0083%); funding history returns a plain fraction.",
            "funding_interval_h": fr.get("fundingInterval"), "next_funding_time": fr.get("nextFundingTime"),
            "best_bid": str(best_bid), "best_ask": str(best_ask), "spread_bps": round(float((best_ask - best_bid) / best_ask * 10000), 3),
            "book_imbalance_top20": round(float((bids - asks) / (bids + asks)), 4) if bids + asks else None,
            "rules": {"minTradeVolume": str(rules.min_trade_volume), "basePrecision": rules.base_precision,
                      "quotePrecision": rules.quote_precision, "maxLeverage": rules.max_leverage, "minLeverage": rules.min_leverage,
                      "maxLimitOrderVolume": str(rules.max_limit_order_volume), "maxMarketOrderVolume": str(rules.max_market_order_volume),
                      "priceProtectScope": str(rules.price_protect_scope), "symbolStatus": rules.symbol_status, "isApiSupported": rules.is_api_supported},
        }

    async def live_candle(self, symbol: str, interval: str, kline_type: str = "LAST_PRICE",
                          last_closed: dict | None = None) -> dict | None:
        """The candle still forming: WebSocket kline (last price by default), else built from the live price."""
        symbol = normalize_symbol(symbol)
        mark = str(kline_type).upper().startswith("MARK")
        price_type = "mark" if mark else "market"
        if self.ws is not None:
            try:
                async with self._kline_lock:
                    k = await self.ws.wait_live_kline(symbol, interval, price_type)
                if k:
                    return k
            except Exception as e:
                log.debug("live kline %s %s: %s", symbol, interval, e)
        try:
            price = float(await (self.mark_price(symbol) if mark else self.last_price(symbol)))
        except Exception:
            return None
        prev = float(last_closed["close"]) if last_closed else price
        ms = INTERVAL_MS.get(interval, 60_000)
        now_ms = int(time.time() * 1000)
        return {"time": now_ms - now_ms % ms, "open": prev, "high": max(prev, price), "low": min(prev, price),
                "close": price, "baseVol": 0, "source": "synthetic"}

    async def technical_analysis(self, symbol: str, interval: str = "5m", limit: int = 200, kline_type: str = "LAST_PRICE") -> dict:
        symbol = normalize_symbol(symbol)
        candles = await self.rest.get_kline(symbol=symbol, interval=interval, limit=min(limit, 200), type=kline_type)
        out = indicators.summarize(candles)
        live = await self.live_candle(symbol, interval, kline_type, last_closed=candles[-1] if candles else None)
        out.update({"symbol": symbol, "interval": interval, "kline_type": kline_type,
                    "live_candle": live, "live_price": live.get("close") if live else None,
                    "live_summary": indicators.summarize(candles + [live]) if live and candles else None,
                    "first_open_time": candles[0]["time"] if candles else None,
                    "last_open_time": candles[-1]["time"] if candles else None})
        return out

    async def multi_timeframe(self, symbol: str, intervals=None) -> dict:
        """Analysis for the timeframes you name ('1m,3m,5m,15m' or a list); default ANALYSIS_INTERVALS."""
        res = {}
        for iv in parse_intervals(intervals):   # sequential: WS keeps one kline interval per symbol
            try:
                res[iv] = await self.technical_analysis(symbol, iv)
            except Exception as e:
                res[iv] = {"error": str(e)}
        return res

    async def scan_market(self, top: int = 15, sort_by: str = "change", min_quote_vol: float = 1_000_000) -> list[dict]:
        tickers = await self.rest.get_tickers()
        rows = []
        for t in tickers or []:
            try:
                last, opn, qv = D(t.get("lastPrice") or t["last"]), D(t["open"]), D(t.get("quoteVol") or 0)
                if qv < D(min_quote_vol) or opn == 0:
                    continue
                rows.append({"symbol": t["symbol"], "last": str(last), "change_pct": float((last / opn - 1) * 100),
                             "quote_vol": float(qv), "range_pct": float((D(t["high"]) - D(t["low"])) / opn * 100)})
            except Exception:
                continue
        key = {"change": lambda r: r["change_pct"], "loss": lambda r: -r["change_pct"], "volume": lambda r: r["quote_vol"],
               "volatility": lambda r: r["range_pct"]}.get(sort_by, lambda r: abs(r["change_pct"]))
        return sorted(rows, key=key, reverse=True)[:top]

    async def funding_scan(self, top: int = 15) -> dict:
        data = await self.rest.get_funding_rate_batch()
        rows = [{"symbol": d["symbol"], "fundingRate": d["fundingRate"], "interval_h": d.get("fundingInterval"),
                 "next": d.get("nextFundingTime")} for d in data or []]
        rows.sort(key=lambda r: float(r["fundingRate"]))
        return {"most_negative": rows[:top], "most_positive": rows[::-1][:top]}

    # ------------------------------------------------------------------ sizing
    async def compute_qty(self, symbol: str, *, price: Decimal, qty=None, notional_usdt=None, margin_usdt=None,
                          leverage: int | None = None, risk_usdt=None, risk_pct=None, stop_loss=None) -> tuple[Decimal, str]:
        rules = await self.symbols.get(symbol)
        how = ""
        if qty is not None:
            q, how = D(qty), "qty"
        elif notional_usdt is not None:
            q, how = D(notional_usdt) / price, f"notional {notional_usdt} USDT"
        elif margin_usdt is not None:
            if not leverage:
                raise ValueError("margin_usdt needs leverage")
            q, how = D(margin_usdt) * leverage / price, f"margin {margin_usdt} USDT x {leverage}"
        elif (risk_usdt is not None or risk_pct is not None) and stop_loss is not None:
            r = D(risk_usdt) if risk_usdt is not None else D((await self.account()).get("available", 0)) * D(risk_pct) / 100
            dist = abs(price - D(stop_loss))
            if dist == 0:
                raise ValueError("stop_loss equals entry price")
            q, how = r / dist, f"risk {r:.4f} USDT to stop {stop_loss}"
        else:
            raise ValueError("give one of qty, notional_usdt, margin_usdt, or risk_usdt/risk_pct + stop_loss")
        q = rules.round_qty(q, "down")
        if q < rules.min_trade_volume:
            q = rules.min_trade_volume
            how += f" (raised to minTradeVolume {rules.min_trade_volume})"
        return q, how

    async def ensure_leverage_and_mode(self, symbol: str, leverage: int | None, margin_mode: str | None) -> dict:
        symbol = normalize_symbol(symbol)
        done = {}
        cur = await self.rest.get_leverage_margin_mode(symbol=symbol, marginCoin=self.s.margin_coin)
        if margin_mode:
            mm = {"ISOLATED": "ISOLATION"}.get(margin_mode.upper(), margin_mode.upper())
            if cur.get("marginMode") != mm:
                done["margin_mode"] = await self.rest.change_margin_mode(marginMode=mm, symbol=symbol, marginCoin=self.s.margin_coin)
        if leverage:
            rules = await self.symbols.get(symbol)
            lev = max(rules.min_leverage, min(int(leverage), rules.max_leverage))
            if lev != int(leverage):
                done["leverage_clamped"] = f"{leverage}x outside {rules.min_leverage}..{rules.max_leverage}x; using {lev}x"
            if int(cur.get("leverage") or 0) != lev:
                done["leverage"] = await self.rest.change_leverage(marginCoin=self.s.margin_coin, symbol=symbol, leverage=lev)
        done["current"] = cur
        return done

    # ------------------------------------------------------------------ TP/SL checks
    @staticmethod
    def check_tpsl(side: str, ref_price: Decimal, tp=None, sl=None, liq=None) -> list[str]:
        p = []
        if tp is not None:
            tp = D(tp)
            if side == "LONG" and tp <= ref_price:
                p.append(f"LONG take-profit {tp} must be above {ref_price} (30008/30020/30026/30027)")
            if side == "SHORT" and tp >= ref_price:
                p.append(f"SHORT take-profit {tp} must be below {ref_price} (30007/30021/30032/30033)")
        if sl is not None:
            sl = D(sl)
            if side == "LONG" and sl >= ref_price:
                p.append(f"LONG stop-loss {sl} must be below {ref_price} (30010/30023/30028/30029)")
            if side == "SHORT" and sl <= ref_price:
                p.append(f"SHORT stop-loss {sl} must be above {ref_price} (30009/30022/30030/30031)")
            if liq and D(liq) > 0:
                if side == "LONG" and sl <= D(liq):
                    p.append(f"LONG stop-loss {sl} must be above liquidation price {liq} (30025)")
                if side == "SHORT" and sl >= D(liq):
                    p.append(f"SHORT stop-loss {sl} must be below liquidation price {liq} (30024)")
        return p

    # ------------------------------------------------------------------ open
    async def open_position(self, *, symbol: str, side: str, order_type: str = "MARKET", price=None, qty=None,
                            notional_usdt=None, margin_usdt=None, risk_usdt=None, risk_pct=None, leverage: int | None = None,
                            margin_mode: str | None = None, take_profit=None, stop_loss=None, tp_stop_type: str = "MARK_PRICE",
                            sl_stop_type: str = "MARK_PRICE", tp_order_type: str = "MARKET", sl_order_type: str = "MARKET",
                            tp_order_price=None, sl_order_price=None, effect: str = "GTC", client_id: str | None = None,
                            skip_risk: bool = False) -> dict:
        symbol = normalize_symbol(symbol)
        side = direction(side)
        order_type = order_type.upper()
        rules = await self.symbols.get(symbol)
        mark = await self.mark_price(symbol)
        ref = D(price) if (order_type == "LIMIT" and price is not None) else mark
        if order_type == "LIMIT" and price is None:
            raise ValueError("LIMIT order needs price")
        if order_type == "LIMIT":
            price = rules.round_price(price)
            ref = price
        q, how = await self.compute_qty(symbol, price=ref, qty=qty, notional_usdt=notional_usdt, margin_usdt=margin_usdt,
                                        leverage=leverage, risk_usdt=risk_usdt, risk_pct=risk_pct, stop_loss=stop_loss)
        tp = rules.round_price(take_profit) if take_profit is not None else None
        sl = rules.round_price(stop_loss) if stop_loss is not None else None
        # An entry-attached stop must trigger before liquidation. That check existed for stops set
        # later (set_tpsl passes the position's liqPrice) but was never wired into entries, so an
        # isolated position could be opened with a stop the exchange would never reach.
        liq = None
        if sl is not None:
            mode = {"ISOLATED": "ISOLATION"}.get(str(margin_mode or "").upper(), str(margin_mode or "").upper()) or None
            lev_liq = leverage
            if mode is None or (mode == "ISOLATION" and not lev_liq):
                try:
                    cur = await self.rest.get_leverage_margin_mode(symbol=symbol, marginCoin=self.s.margin_coin) or {}
                    mode = mode or str(cur.get("marginMode") or "").upper()
                    lev_liq = lev_liq or cur.get("leverage")
                except Exception as e:  # noqa: BLE001 - unknown mode: skip the liq check, do not block the trade on it
                    log.warning("open_position: could not read margin mode for %s (%s)", symbol, e)
            if mode == "ISOLATION" and lev_liq:
                try:
                    lev_clamped = max(rules.min_leverage, min(int(lev_liq), rules.max_leverage))
                    est = await self.estimate_liquidation(symbol=symbol, side=side, entry=ref, leverage=lev_clamped, qty=q)
                    liq = est.get("estimated_liq_price")
                except Exception as e:  # noqa: BLE001
                    log.warning("open_position: liquidation estimate failed for %s (%s)", symbol, e)
        problems = self.check_tpsl(side, ref, tp, sl, liq)
        # marketable-limit band check uses mark
        problems += [x for x in rules.check_order(q, price, order_type, "BUY" if side == "LONG" else "SELL", mark)
                     if "max " not in x or "split" not in x]
        if problems:
            return {"ok": False, "stage": "preflight", "problems": problems, "mark_price": str(mark), "qty": fmt_decimal(q), "sizing": how,
                    "hint": "Adjust the listed values (or ask me to) and resend."}
        lev = leverage or int((await self.rest.get_leverage_margin_mode(symbol=symbol, marginCoin=self.s.margin_coin)).get("leverage") or rules.default_leverage)
        equity = None
        try:
            acct = await self.account()
            equity = D(acct.get("available", 0)) + D(acct.get("margin", 0)) + D(acct.get("crossUnrealizedPNL", 0))
        except Exception:
            pass
        verdict = self.risk.check_open(symbol=symbol, qty=q, price=ref, leverage=lev, stop_loss=sl, equity=equity, side=side)
        if not verdict.ok and not skip_risk:
            return {"ok": False, "stage": "risk", **verdict.to_dict(), "qty": fmt_decimal(q), "price": str(ref),
                    "hint": "Offer the adjusted_plan to the user, or resend with skip_risk=true if the user explicitly overrides."}
        setup = await self.ensure_leverage_and_mode(symbol, leverage, margin_mode)
        pmode = await self.position_mode()
        base: dict[str, Any] = {"side": "BUY" if side == "LONG" else "SELL", "orderType": order_type}
        if pmode == "HEDGE":  # official table: HEDGE open carries tradeSide=OPEN; ONE_WAY must not send it
            base["tradeSide"] = "OPEN"
        if order_type == "LIMIT":
            base["price"] = price
            base["effect"] = effect
        if tp is not None:
            base.update({"tpPrice": tp, "tpStopType": tp_stop_type, "tpOrderType": tp_order_type})
            if tp_order_type.upper() == "LIMIT":
                base["tpOrderPrice"] = rules.round_price(tp_order_price or tp)
        if sl is not None:
            base.update({"slPrice": sl, "slStopType": sl_stop_type, "slOrderType": sl_order_type})
            if sl_order_type.upper() == "LIMIT":
                base["slOrderPrice"] = rules.round_price(sl_order_price or sl)
        max_vol = rules.max_limit_order_volume if order_type == "LIMIT" else rules.max_market_order_volume
        chunks = _split(q, max_vol, rules) if max_vol and q > max_vol else [q]
        if len(chunks) == 1:
            res = await self.rest.place_order(symbol=symbol, qty=chunks[0], clientId=client_id, **base)
            results = [res]
        else:
            results = []
            for i in range(0, len(chunks), 5):
                results.append(await self.rest.batch_order(symbol=symbol, orderList=[{"qty": c, **base} for c in chunks[i:i + 5]]))
        return {"ok": True, "symbol": symbol, "direction": side, "position_mode": pmode, "qty": fmt_decimal(q), "sizing": how, "order_type": order_type,
                "price": str(price) if price is not None else f"market (~{mark})", "leverage": lev, "take_profit": str(tp) if tp else None,
                "stop_loss": str(sl) if sl else None, "chunks": [fmt_decimal(c) for c in chunks], "setup": setup, "result": results,
                "warnings": verdict.warnings,
                "note": "Order accepted by the API; fills are confirmed on the order/position WebSocket channels."}

    # ------------------------------------------------------------------ close
    async def close_position(self, *, symbol: str, side: str | None = None, position_id: str | None = None,
                             percent: float | None = None, qty=None, order_type: str = "MARKET", price=None) -> dict:
        symbol = normalize_symbol(symbol)
        pos = await self.find_position(symbol, side, position_id)
        if not pos:
            return {"ok": False, "problems": [f"No open position on {symbol}" + (f" side {side}" if side else "")],
                    "hint": "Check get_pending_positions."}
        rules = await self.symbols.get(symbol)
        pqty = D(pos["qty"])
        if qty is None and (percent is None or float(percent) >= 100) and order_type.upper() == "MARKET":
            res = await self.rest.flash_close_position(positionId=pos["positionId"])
            return {"ok": True, "method": "flash_close_position", "position": pos, "result": res}
        q = D(qty) if qty is not None else pqty * D(percent) / 100
        q = min(rules.round_qty(q, "down"), pqty)
        if q <= 0:
            return {"ok": False, "problems": [f"close qty rounds to 0 (basePrecision {rules.base_precision})"]}
        is_long = pos_is_long(pos)
        common: dict[str, Any] = {"symbol": symbol, "qty": q, "orderType": order_type.upper()}
        if order_type.upper() == "LIMIT":
            common["price"] = rules.round_price(price)
            common["effect"] = "GTC"
        pmode = await self.position_mode()
        if pmode == "ONE_WAY":
            # docs ONE_WAY: close by sending the opposite side with reduceOnly=true (no tradeSide/positionId)
            used = {**common, "side": "SELL" if is_long else "BUY", "reduceOnly": True}
        else:
            # official HEDGE table: close long = side BUY + tradeSide CLOSE; close short = side SELL + tradeSide CLOSE (+ positionId)
            used = {**common, "side": "BUY" if is_long else "SELL", "tradeSide": "CLOSE", "positionId": pos["positionId"]}
        res = await self.rest.place_order(**used)
        return {"ok": True, "method": "place_order", "mode": pmode, "closed_qty": fmt_decimal(q), "of": str(pqty), "request": used, "result": res}

    async def close_all(self, symbol: str | None = None) -> dict:
        kw = {"symbol": normalize_symbol(symbol)} if symbol else {}
        return {"ok": True, "result": await self.rest.close_all_position(**kw)}

    async def reverse_position(self, symbol: str, side: str | None = None) -> dict:
        pos = await self.find_position(symbol, side)
        if not pos:
            return {"ok": False, "problems": ["no position to reverse"]}
        closed = await self.close_position(symbol=symbol, position_id=pos["positionId"])
        new_side = "SHORT" if pos_is_long(pos) else "LONG"
        opened = await self.open_position(symbol=symbol, side=new_side, qty=pos["qty"], leverage=int(pos.get("leverage") or 0) or None)
        return {"ok": True, "closed": closed, "opened": opened}

    # ------------------------------------------------------------------ order / account endpoints (docs coverage)
    async def order_detail(self, *, order_id=None, client_id=None):
        """GET /trade/get_order_detail — one_of orderId/clientId per the official table."""
        return await self.rest.get_order_detail(orderId=order_id, clientId=client_id)

    async def funding_history(self, symbol, start_time=None, end_time=None, limit=None):
        """GET /market/get_funding_rate_history (limit max 200 per the official table)."""
        return await self.rest.get_funding_rate_history(symbol=normalize_symbol(symbol),
                                                        startTime=start_time, endTime=end_time, limit=limit)

    async def cancel_tpsl(self, *, symbol, order_id) -> dict:
        """POST /tpsl/cancel_order. Docs note: confirm the cancellation on the tpsl WebSocket channel."""
        res = await self.rest.cancel_tpsl_order(symbol=normalize_symbol(symbol), orderId=order_id)
        return {"ok": True, "method": "cancel_tpsl_order", "result": res,
                "note": "Confirm on the tpsl WebSocket channel."}

    async def modify_tpsl(self, *, order_id, tp_price=None, sl_price=None, tp_stop_type=None, sl_stop_type=None,
                          tp_order_type=None, sl_order_type=None, tp_order_price=None, sl_order_price=None,
                          tp_qty=None, sl_qty=None) -> dict:
        """POST /tpsl/modify_order on an existing TP/SL order (rules: tpPrice|slPrice and tpQty|slQty required)."""
        args = {k: v for k, v in {"tpPrice": tp_price, "slPrice": sl_price, "tpStopType": tp_stop_type,
                                  "slStopType": sl_stop_type, "tpOrderType": tp_order_type,
                                  "slOrderType": sl_order_type, "tpOrderPrice": tp_order_price,
                                  "slOrderPrice": sl_order_price, "tpQty": tp_qty, "slQty": sl_qty}.items()
                if v is not None}
        res = await self.rest.modify_tpsl_order(orderId=order_id, **args)
        return {"ok": True, "method": "modify_tpsl_order", "request": args, "result": res}

    async def modify_order(self, *, order_id=None, client_id=None, qty, price, symbol=None, tp_price=None,
                           tp_stop_type=None, tp_order_type=None, tp_order_price=None, sl_price=None,
                           sl_stop_type=None, sl_order_type=None, sl_order_price=None) -> dict:
        """POST /trade/modify_order. Docs note: a successful response does not guarantee the modification —
        confirm on the order WebSocket channel, so when the private WS has the order we check its state."""
        if symbol:
            symbol = normalize_symbol(symbol)
            rules = await self.symbols.get(symbol)
            qty = rules.round_qty(D(qty))
            price = rules.round_price(price)
            if tp_price is not None:
                tp_price = rules.round_price(tp_price)
            if sl_price is not None:
                sl_price = rules.round_price(sl_price)
            if tp_order_type and tp_order_type.upper() == "LIMIT" and tp_order_price is not None:
                tp_order_price = rules.round_price(tp_order_price)
            if sl_order_type and sl_order_type.upper() == "LIMIT" and sl_order_price is not None:
                sl_order_price = rules.round_price(sl_order_price)
        args = {k: v for k, v in {"tpPrice": tp_price, "tpStopType": tp_stop_type, "tpOrderType": tp_order_type,
                                  "tpOrderPrice": tp_order_price, "slPrice": sl_price, "slStopType": sl_stop_type,
                                  "slOrderType": sl_order_type, "slOrderPrice": sl_order_price,
                                  "symbol": symbol}.items() if v is not None}
        res = await self.rest.modify_order(orderId=order_id, clientId=client_id, qty=qty, price=price, **args)
        verified = None
        oid = (res or {}).get("orderId") if isinstance(res, dict) else None
        oid = oid or order_id
        if self.ws is not None and oid:
            seen = False
            for _ in range(8):
                cur = self.ws.orders.get(str(oid)) or {}
                if cur:
                    seen = True
                    try:
                        ok = D(cur.get("qty")) == D(qty) and (cur.get("price") in (None, "") or D(cur.get("price")) == D(price))
                    except Exception:
                        ok = False
                    if ok:
                        verified = True
                        break
                    verified = False
                await asyncio.sleep(0.25)
            if verified is None and not seen:
                verified = None
        return {"ok": True, "method": "modify_order", "result": res, "ws_verified": verified,
                "note": "Per the docs a successful response does not guarantee the modification; "
                        "it is confirmed on the order WebSocket channel (ws_verified=null means no WS state seen)."}

    async def adjust_margin(self, *, symbol, amount, side=None, position_id=None) -> dict:
        """POST /account/adjust_position_margin. Docs: isolated margin mode only; amount>0 adds, <0 removes."""
        symbol = normalize_symbol(symbol)
        cur = await self.rest.get_leverage_margin_mode(symbol=symbol, marginCoin=self.s.margin_coin) or {}
        mm = str(cur.get("marginMode") or "").upper()
        if mm and mm != "ISOLATION":
            return {"ok": False, "stage": "preflight",
                    "problems": [f"adjust_position_margin is isolated-mode only (docs); current marginMode={mm}"],
                    "hint": "Switch this symbol to ISOLATION margin mode first (change_margin_mode), then adjust."}
        res = await self.rest.adjust_position_margin(symbol=symbol, marginCoin=self.s.margin_coin, amount=amount,
                                                     side=direction(side) if side else None, positionId=position_id)
        return {"ok": True, "method": "adjust_position_margin", "result": res}

    async def set_position_mode(self, mode) -> dict:
        """POST /account/change_position_mode. Docs: fails while any position or order exists (error 20009)."""
        pm = str(mode).upper()
        if pm not in ("ONE_WAY", "HEDGE"):
            return {"ok": False, "problems": [f"positionMode must be ONE_WAY or HEDGE, got {mode!r}"]}
        positions = await self.positions()
        pending = await self.rest.get_pending_orders(limit=100)
        olist = pending.get("orderList") if isinstance(pending, dict) else pending
        n_orders = len(olist or [])
        if positions or n_orders:
            return {"ok": False, "stage": "preflight",
                    "problems": [f"cannot switch position mode with {len(positions or [])} open position(s) "
                                 f"and {n_orders} pending order(s) (docs errors 20009 / live 200014)"],
                    "hint": "Close all positions and cancel all orders first, then switch the position mode."}
        res = await self.rest.change_position_mode(positionMode=pm)
        self.rest.position_mode = pm  # validation + smart order shapes follow the new mode from now on
        return {"ok": True, "method": "change_position_mode", "position_mode": pm, "result": res}

    # ------------------------------------------------------------------ TP/SL
    async def set_tpsl(self, *, symbol: str, side: str | None = None, position_id: str | None = None, take_profit=None,
                       stop_loss=None, qty=None, percent: float | None = None, tp_stop_type: str = "MARK_PRICE",
                       sl_stop_type: str = "MARK_PRICE", tp_order_type: str = "MARKET", sl_order_type: str = "MARKET",
                       tp_order_price=None, sl_order_price=None) -> dict:
        symbol = normalize_symbol(symbol)
        if isinstance(take_profit, (list, tuple)):
            return await self.set_tp_ladder(symbol=symbol, prices=list(take_profit), side=side, position_id=position_id,
                                            tp_stop_type=tp_stop_type, stop_loss=stop_loss, sl_stop_type=sl_stop_type)
        if take_profit is None and stop_loss is None:
            return {"ok": False, "problems": ["give take_profit and/or stop_loss (30006)"]}
        pos = await self.find_position(symbol, side, position_id)
        if not pos:
            return {"ok": False, "problems": [f"no open position on {symbol}"], "hint": "TP/SL needs a positionId; open the position first or attach tp/sl to the order."}
        rules = await self.symbols.get(symbol)
        mark = await self.mark_price(symbol)
        tp = rules.round_price(take_profit) if take_profit is not None else None
        sl = rules.round_price(stop_loss) if stop_loss is not None else None
        problems = self.check_tpsl(pos_direction(pos), mark, tp, sl, pos.get("liqPrice"))
        if problems:
            return {"ok": False, "stage": "preflight", "problems": problems, "mark_price": str(mark), "position": pos}
        pid = pos["positionId"]
        partial = qty is not None or (percent is not None and float(percent) < 100) or \
            tp_order_type.upper() == "LIMIT" or sl_order_type.upper() == "LIMIT"
        if not partial:
            pos_qty = pos.get("qty")
            existing = [o for o in (await self.rest.get_pending_tpsl_orders(symbol=symbol, positionId=pid) or [])
                        if self._is_whole_tpsl(o, pos_qty)]
            args = {"symbol": symbol, "positionId": pid}
            if tp is not None:
                args.update(tpPrice=tp, tpStopType=tp_stop_type)
            if sl is not None:
                args.update(slPrice=sl, slStopType=sl_stop_type)
            try:
                if existing:
                    # Bitunix drops the side we leave out of a modify: moving only the SL (breakeven, trailing)
                    # used to delete the TP. Always resend the side that is not changing.
                    res = await self.rest.modify_position_tpsl_order(**self._keep_other_side(args, existing, pos_qty))
                    return {"ok": True, "method": "modify_position_tpsl_order", "result": res}
                res = await self.rest.place_position_tpsl_order(**args)
                return {"ok": True, "method": "place_position_tpsl_order", "result": res}
            except BitunixAPIError as e:
                if not existing and e.code in (10002, 30011, 40004):
                    try:  # one position TP/SL per position: modify it, keeping its other side
                        existing = await self.rest.get_pending_tpsl_orders(symbol=symbol, positionId=pid) or []
                    except Exception:
                        existing = []
                    res = await self.rest.modify_position_tpsl_order(**self._keep_other_side(args, existing, pos_qty))
                    return {"ok": True, "method": "modify_position_tpsl_order", "result": res}
                raise
        q = D(qty) if qty is not None else D(pos["qty"]) * D(percent if percent is not None else 100) / 100
        q = min(rules.round_qty(q), D(pos["qty"]))
        args = {"symbol": symbol, "positionId": pid}
        if tp is not None:
            args.update(tpPrice=tp, tpStopType=tp_stop_type, tpOrderType=tp_order_type, tpQty=q)
            if tp_order_type.upper() == "LIMIT":
                args["tpOrderPrice"] = rules.round_price(tp_order_price or tp)
        if sl is not None:
            args.update(slPrice=sl, slStopType=sl_stop_type, slOrderType=sl_order_type, slQty=q)
            if sl_order_type.upper() == "LIMIT":
                args["slOrderPrice"] = rules.round_price(sl_order_price or sl)
        res = await self.rest.place_tpsl_order(**args)
        return {"ok": True, "method": "place_tpsl_order", "qty": fmt_decimal(q), "result": res}

    @staticmethod
    def _qty_zero(v) -> bool:
        try:
            return v in (None, "") or D(str(v)) == 0
        except Exception:
            return False

    @classmethod
    def _is_whole_tpsl(cls, o: dict, pos_qty=None) -> bool:
        """A position-level TP/SL order. Bitunix often returns tpQty/slQty as "0" or as the full position size
        (not empty), which used to be read as a partial order, so the TP was not carried over and got wiped."""
        for k in ("tpQty", "slQty"):
            v = o.get(k)
            if cls._qty_zero(v):
                continue
            try:
                if pos_qty is not None and D(str(v)) >= D(str(pos_qty)):
                    continue
            except Exception:
                pass
            return False
        return True

    @classmethod
    def _keep_other_side(cls, args: dict, existing: list, pos_qty=None) -> dict:
        """Copy the TP (or SL) of the position-level TP/SL order into a modify that only changes the other side.
        Only whole-position orders are read, so a partial TP ladder is never merged in."""
        out = dict(args)
        whole = [o for o in existing or [] if cls._is_whole_tpsl(o, pos_qty)]
        def val(o, k):
            v = o.get(k)
            return None if cls._qty_zero(v) else v
        for o in whole:
            if "tpPrice" not in out and val(o, "tpPrice") is not None:
                out["tpPrice"] = val(o, "tpPrice")
                out["tpStopType"] = o.get("tpStopType") or "MARK_PRICE"
            if "slPrice" not in out and val(o, "slPrice") is not None:
                out["slPrice"] = val(o, "slPrice")
                out["slStopType"] = o.get("slStopType") or "MARK_PRICE"
        return out

    async def set_tp_ladder(self, *, symbol: str, prices, percents=None, side: str | None = None,
                            position_id: str | None = None, tp_stop_type: str = "MARK_PRICE", stop_loss=None,
                            sl_stop_type: str = "MARK_PRICE") -> dict:
        """Take-profit ladder: one PARTIAL TP order per price (place_tpsl_order with tpQty), so the rungs never
        replace each other. percents = share of the position per rung (default equal split); the last rung takes
        what is left after rounding, and a rung smaller than minTradeVolume is merged into the next one.
        stop_loss (optional) goes on the whole-position TP/SL order."""
        symbol = normalize_symbol(symbol)
        if isinstance(prices, (int, float, str, Decimal)):
            prices = [prices]
        prices = [p for p in (prices or []) if p not in (None, "")]
        if not prices:
            return {"ok": False, "problems": ["give prices: the take-profit price of each rung"]}
        pos = await self.find_position(symbol, side, position_id)
        if not pos:
            return {"ok": False, "problems": [f"no open position on {symbol}"],
                    "hint": "open the position first, then set the ladder"}
        rules = await self.symbols.get(symbol)
        mark = await self.mark_price(symbol)
        long = pos_is_long(pos)
        tps = sorted({rules.round_price(p) for p in prices}, reverse=not long)  # nearest rung first
        problems = []
        for tp in tps:
            problems += self.check_tpsl(pos_direction(pos), mark, tp, None, pos.get("liqPrice"))
        if problems:
            return {"ok": False, "stage": "preflight", "problems": problems, "mark_price": str(mark)}
        n = len(tps)
        if percents and len(percents) == n:
            shares = [D(x) for x in percents]
        else:
            shares = [D(100) / n] * n
        total = D(pos["qty"])
        minq = D(rules.min_trade_volume or 0)
        qtys, used = [], D(0)
        for i, sh in enumerate(shares):
            q = total - used if i == n - 1 else rules.round_qty(total * sh / D(sum(shares)))
            q = min(q, total - used)
            qtys.append(q)
            used += q
        # merge rungs below the exchange minimum into the next rung (the last one into the previous)
        merged_tp, merged_q, carry = [], [], D(0)
        for tp, q in zip(tps, qtys):
            q += carry
            if q < minq or q <= 0:
                carry = q
                continue
            carry = D(0)
            merged_tp.append(tp)
            merged_q.append(q)
        if carry > 0:
            if merged_q:
                merged_q[-1] += carry
            else:
                merged_tp, merged_q = [tps[-1]], [carry]
        pid = pos["positionId"]
        placed, errors = [], []
        for tp, q in zip(merged_tp, merged_q):
            try:
                res = await self.rest.place_tpsl_order(symbol=symbol, positionId=pid, tpPrice=tp, tpStopType=tp_stop_type,
                                                       tpOrderType="MARKET", tpQty=fmt_decimal(q))
                placed.append({"tp": str(tp), "qty": fmt_decimal(q), "result": res})
            except BitunixAPIError as e:
                errors.append({"tp": str(tp), "qty": fmt_decimal(q), "error": str(e)})
        sl_res = None
        if stop_loss is not None:
            sl_res = await self.set_tpsl(symbol=symbol, position_id=pid, stop_loss=stop_loss, sl_stop_type=sl_stop_type)
        out = {"ok": not errors and bool(placed), "symbol": symbol, "position_id": pid, "rungs": placed,
               "position_qty": fmt_decimal(total)}
        if len(merged_tp) < n:
            out["note"] = f"{n - len(merged_tp)} rung(s) merged: position too small for {n} rungs at minTradeVolume {minq}"
        if errors:
            out["errors"] = errors
        if sl_res is not None:
            out["stop_loss"] = sl_res
        return out

    async def current_stop(self, symbol: str, position_id: str, long: bool | None = None) -> Decimal | None:
        """The tightest stop-loss on this position, or None. Counts every pending TP/SL order with an SL price,
        including ones with a quantity (partial TP/SL set in the app), so a stop the user set is never missed.
        With long given: the highest stop for a long, the lowest for a short."""
        orders = await self.rest.get_pending_tpsl_orders(symbol=normalize_symbol(symbol), positionId=position_id) or []
        stops = [D(o["slPrice"]) for o in orders if o.get("slPrice") not in (None, "", "0", 0)]
        if not stops:
            return None
        if long is None:
            return stops[0]
        return max(stops) if long else min(stops)

    async def move_stop_to_breakeven(self, symbol: str, side: str | None = None, offset_pct: float = 0.05,
                                     position_id: str | None = None, sl_stop_type: str = "MARK_PRICE") -> dict:
        pos = await self.find_position(symbol, side, position_id)
        if not pos:
            return {"ok": False, "problems": ["no position"]}
        entry = D(pos.get("avgOpenPrice") or D(pos["entryValue"]) / D(pos["qty"]))
        off = entry * D(offset_pct) / 100
        long = pos_is_long(pos)
        sl = entry + off if long else entry - off
        # Never loosen: if the current stop is already at/above breakeven (long) or at/below it (short), keep it.
        try:
            cur = await self.current_stop(symbol, pos["positionId"], long)
        except Exception:
            cur = None
        if cur is not None and ((long and cur >= sl) or (not long and cur <= sl)):
            return {"ok": True, "unchanged": True, "reason": f"current stop {cur} is already tighter than breakeven {sl}"}
        return await self.set_tpsl(symbol=symbol, position_id=pos["positionId"], stop_loss=sl, sl_stop_type=sl_stop_type)

    # ------------------------------------------------------------------ ladders
    async def ladder_orders(self, *, symbol: str, side: str, total_qty=None, total_notional_usdt=None, price_from, price_to,
                            count: int = 5, leverage: int | None = None, take_profit=None, stop_loss=None) -> dict:
        """Scale in with up to N limit orders evenly spaced between two prices (batch_order, 5 per request)."""
        symbol = normalize_symbol(symbol)
        side = direction(side)
        rules = await self.symbols.get(symbol)
        p0, p1 = D(price_from), D(price_to)
        prices = [rules.round_price(p0 + (p1 - p0) * i / max(count - 1, 1)) for i in range(count)]
        avg = sum(prices) / len(prices)
        tq = D(total_qty) if total_qty is not None else D(total_notional_usdt) / avg
        each = rules.round_qty(tq / count)
        if each < rules.min_trade_volume:
            return {"ok": False, "problems": [f"each order {each} < minTradeVolume {rules.min_trade_volume}; use fewer orders or more size"]}
        await self.ensure_leverage_and_mode(symbol, leverage, None)
        pmode = await self.position_mode()
        orders = []
        for p in prices:
            o: dict[str, Any] = {"qty": each, "price": p, "side": "BUY" if side == "LONG" else "SELL",
                                 "orderType": "LIMIT", "effect": "GTC"}
            if pmode == "HEDGE":
                o["tradeSide"] = "OPEN"
            if take_profit is not None:
                o.update(tpPrice=rules.round_price(take_profit), tpStopType="MARK_PRICE", tpOrderType="MARKET")
            if stop_loss is not None:
                o.update(slPrice=rules.round_price(stop_loss), slStopType="MARK_PRICE", slOrderType="MARKET")
            orders.append(o)
        results = [await self.rest.batch_order(symbol=symbol, orderList=orders[i:i + 5]) for i in range(0, len(orders), 5)]
        return {"ok": True, "prices": [str(p) for p in prices], "qty_each": str(each), "results": results}

    # ------------------------------------------------------------------ risk math
    async def estimate_liquidation(self, symbol: str, side: str, entry, leverage: int, qty) -> dict:
        """Isolated-margin estimate using the official position tiers (maintenanceMarginRate)."""
        symbol = normalize_symbol(symbol)
        tiers = await self.rest.get_position_tiers(symbol=symbol)
        entry, qty = D(entry), D(qty)
        notional = entry * qty
        mmr = D("0.005")
        for t in tiers or []:
            if D(t["startValue"]) <= notional <= D(t["endValue"]):
                mmr = D(t["maintenanceMarginRate"]); break
        im = D(1) / leverage
        liq = entry * (1 - im + mmr) if direction(side) == "LONG" else entry * (1 + im - mmr)
        step = (await self.symbols.get(symbol)).price_step
        return {"symbol": symbol, "estimated_liq_price": str(liq.quantize(step)), "maintenance_margin_rate": str(mmr),
                "notional": str(notional), "note": "Estimate for isolated margin, excluding fees and funding."}


def _split(q: Decimal, max_vol: Decimal, rules) -> list[Decimal]:
    chunks = []
    rest = q
    while rest > 0:
        c = min(rest, max_vol)
        c = rules.round_qty(c)
        if c <= 0:
            break
        chunks.append(c)
        rest -= c
    return chunks
