"""Picks: tennis and esports matches the market prices as a coin flip (47-53c), with a side researched by Claude.

Code finds two-sided match markets near 50/50 with a tight spread before the match starts. Claude researches the
match on the web (form, rankings, head-to-head, roster or injury news, start time) and names a side with a
probability, or none. The bot buys that side when the research beats the price after fees, at 10% of the
account. Exits are arithmetic: a +10% take-profit resting as a maker order, and a stop at -40% of the stake
(in at 50c, out at 30c). The risk engine's hard limits apply to every order.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import math
import re
import time
from collections import defaultdict

from .. import logs
from ..config import effective_mode
from ..risk.engine import Intent
from ..sports.match import ET, MONTHS
from ..util import fnum, kalshi_fee, parse_ts, r

NAME = "picks"
TENNIS = {"KXATPMATCH", "KXWTAMATCH", "KXATPCHALLENGERMATCH", "KXWTACHALLENGERMATCH", "KXCHALLENGERMATCH",
          "KXITFMATCH", "KXITFWMATCH", "KXDAVISCUPMATCH", "KXATPGAME", "KXWTAGAME", "KXTENNISEXHIBITION"}


def lock_key(ticker: str) -> str:
    return f"{NAME}:{ticker}"


def sport_of(series: str) -> str:
    return "tennis" if series in TENNIS else "esports"


def league_label(series: str) -> str:
    s = series.replace("KX", "")
    for k, v in (("ATPCHALLENGER", "ATP Challenger"), ("WTACHALLENGER", "WTA Challenger"), ("CHALLENGER", "Challenger"),
                 ("ITFW", "ITF Women"), ("ITF", "ITF Men"), ("ATP", "ATP"), ("WTA", "WTA"), ("DAVISCUP", "Davis Cup"),
                 ("TENNIS", "Tennis"), ("CS2", "CS2"), ("CSGO", "CS2"), ("LOL", "League of Legends"),
                 ("VALORANT", "Valorant"), ("DOTA2", "Dota 2"), ("ROCKETLEAGUE", "Rocket League"), ("RL", "Rocket League"),
                 ("OW", "Overwatch"), ("COD", "Call of Duty")):
        if s.startswith(k):
            return v
    return s


def start_from_ticker(event_ticker: str) -> float | None:
    """Esports event tickers carry the start in US Eastern time: KXCS2GAME-26NOV271400GRELN -> Nov 27 14:00 ET."""
    m = re.search(r"-(\d{2})([A-Z]{3})(\d{2})(\d{2})(\d{2})[A-Z]", event_ticker or "")
    if not m or m.group(2) not in MONTHS:
        return None
    try:
        d = dt.datetime(2000 + int(m.group(1)), MONTHS[m.group(2)], int(m.group(3)), int(m.group(4)), int(m.group(5)),
                        tzinfo=ET)
    except ValueError:
        return None
    return d.timestamp()


class Picks:
    def __init__(self, desk):
        self.d = desk
        self.status: dict = {"state": "idle"}
        self.board: dict = {"rows": [], "ts": 0, "stats": {}}
        self.last_scan = 0.0
        self.research: dict[str, dict] = {}          # event -> research answer (+ "ts")
        self.inflight: dict[str, asyncio.Task] = {}
        self.research_day: tuple[str, int] = ("", 0)
        self.names: dict[str, str] = {}              # event -> "A vs B", for the live view
        self.exit_tries: dict[str, int] = {}

    @property
    def cfg(self):
        return self.d.cfg["bots"][NAME]

    def locks(self) -> dict[str, dict]:
        return {k: v for k, v in self.d.book.locks.items() if k.startswith(NAME + ":")}

    # ---------- loop ----------
    async def step(self):
        if not self.cfg.get("enabled", True):
            self.status = {"state": "disabled"}
            return
        mode = effective_mode(self.d.cfg, NAME)
        for k, lk in list(self.locks().items()):
            await self.manage(k, lk, mode)
        if time.time() - self.last_scan < float(self.cfg.get("scan_every_s", 30)):
            return
        self.last_scan = time.time()
        await self.scan(mode)

    # ---------- scan ----------
    def series(self) -> list[str]:
        return list(self.cfg.get("series_tennis") or []) + list(self.cfg.get("series_esports") or [])

    async def scan(self, mode: str):
        c, md, now = self.cfg, self.d.md, time.time()
        mkts = await md.universe(self.series(), max_age=max(10.0, float(c.get("scan_every_s", 30)) - 2))
        by_ev: dict[str, list[dict]] = defaultdict(list)
        for m in mkts:
            by_ev[m["event_ticker"]].append(m)
        fees: dict[str, tuple] = {}
        rows, stats = [], {"events": 0, "coin_flips": 0, "researched": 0, "researching": len(self.inflight)}
        for et, ms in by_ev.items():
            if len(ms) != 2:
                continue
            stats["events"] += 1
            s = ms[0]["_series"]
            if s not in fees:
                fees[s] = await md.series_fee(s)
            x = self._row(et, ms, s, fees[s], now)
            if x["coin_flip"]:
                stats["coin_flips"] += 1
                rows.append(x)
        self._launch_research(rows, now)
        for x in rows:
            self._gates(x, now)
            if x.get("research"):
                stats["researched"] += 1
        rows.sort(key=lambda x: (not x["ready"], -sum(g["ok"] for g in x["gates"]), x["start_ts"] or 9e12))
        self.board = {"rows": [{k: v for k, v in x.items() if not k.startswith("_")} for x in rows[:15]],
                      "ts": now, "stats": stats}
        ready = [x for x in rows if x["ready"]]
        if not ready:
            self.status = {"state": "no_trade", "mode": mode, "ts": now, "stats": stats, "open": len(self.locks())}
            return
        for x in ready:
            if len(self.locks()) >= int(c["max_open_bets"]):
                break
            await self.try_entry(x, mode)

    def _row(self, et: str, ms: list[dict], s: str, fee: tuple, now: float) -> dict:
        c = self.cfg
        a, b = sorted(ms, key=lambda m: m["ticker"])
        sides = []
        for m in (a, b):
            bid, ask = fnum(m.get("yes_bid_dollars")), fnum(m.get("yes_ask_dollars"))
            sides.append({"ticker": m["ticker"], "name": m.get("yes_sub_title") or m["ticker"].split("-")[-1],
                          "bid": bid, "ask": ask, "spread_c": r((ask - bid) * 100, 1) if (bid and ask) else None,
                          "mid": round((bid + ask) / 2, 4) if (bid and ask) else None})
        mid = sides[0]["mid"]
        lo, hi = float(c["price_lo"]), float(c["price_hi"])
        start = start_from_ticker(et)
        res = self.research.get(et)
        if res and res.get("start_ts") and not start:
            start = res["start_ts"]
        held = {lk["ticker"] for lk in self.locks().values()}
        return {"event_ticker": et, "series": s, "sport": sport_of(s), "league": league_label(s),
                "game": f"{sides[0]['name']} vs {sides[1]['name']}", "a": sides[0], "b": sides[1],
                "start_ts": start, "minutes_to_start": r((start - now) / 60, 1) if start else None,
                "vol_24h": sum(fnum(m.get("volume_24h_fp")) or 0 for m in ms),
                "coin_flip": mid is not None and lo <= mid <= hi, "fee_type": fee[0], "fee_mult": fee[1],
                "research": res, "researching": et in self.inflight,
                "held": any(sd["ticker"] in held for sd in sides)}

    def _before_start(self, x: dict, now: float) -> tuple[bool | None, str]:
        """True/False when known; None while waiting on research for a tennis start time."""
        buf = float(self.cfg.get("pre_start_buffer_min", 2)) * 60
        if x["start_ts"]:
            return now < x["start_ts"] - buf, "before the start"
        res = x.get("research")
        if not res:
            return None, "waiting on research for the start time"
        if res.get("started") is False and now - res["ts"] <= float(self.cfg.get("fresh_research_min", 20)) * 60:
            return True, "research says not started"
        if res.get("started") is True:
            return False, "research says it started"
        return False, "start time unknown"

    def _launch_research(self, rows: list[dict], now: float):
        c = self.cfg
        day = dt.datetime.now(ET).strftime("%Y-%m-%d")
        if self.research_day[0] != day:
            self.research_day = (day, 0)
        ttl = float(c.get("research_ttl_min", 90)) * 60
        for x in sorted(rows, key=lambda x: x["start_ts"] or 9e12):
            if len(self.inflight) >= int(c.get("max_research_inflight", 2)):
                break
            if self.research_day[1] >= int(c.get("max_research_per_day", 40)):
                break
            et = x["event_ticker"]
            res = self.research.get(et)
            if et in self.inflight or x["held"] or (res and now - res["ts"] < ttl):
                continue
            if not self._price_ok(x):
                continue
            if x["start_ts"] and now >= x["start_ts"] - float(c.get("pre_start_buffer_min", 2)) * 60:
                continue
            self.research_day = (day, self.research_day[1] + 1)
            self.names[et] = x["game"]
            self.inflight[et] = asyncio.create_task(self._research(x))

    def board_name(self, et: str) -> str:
        return self.names.get(et, et)

    def _price_ok(self, x: dict) -> bool:
        c = self.cfg
        return all(sd["spread_c"] is not None and sd["spread_c"] <= c["max_spread_c"] for sd in (x["a"], x["b"]))

    def prompt(self, x: dict) -> str:
        when = (dt.datetime.fromtimestamp(x["start_ts"], dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
                if x["start_ts"] else "not given (find it)")
        return (f"Sport: {x['sport']} ({x['league']})\nMatch: {x['game']}\nScheduled start: {when}\n"
                f"Today (UTC): {dt.datetime.now(dt.timezone.utc):%Y-%m-%d %H:%M}\n"
                f"Side A: {x['a']['name']} (market price {x['a']['mid']})\n"
                f"Side B: {x['b']['name']} (market price {x['b']['mid']})\n"
                "Which side is more likely to win this match?")

    async def _research(self, x: dict):
        et = x["event_ticker"]
        try:
            ans = await self.d.judge.research(NAME, self.prompt(x), f"rs_{int(time.time() * 1000)}")
            ans = dict(ans, ts=time.time())
            st = parse_ts(ans.get("start_time_utc")) if ans.get("start_time_utc") else None
            if st:
                ans["start_ts"] = st
            self.research[et] = ans
            logs.write("decisions", {"bot": NAME, "kind": "research", "event": et, "game": x["game"],
                                     "answer": {k: v for k, v in ans.items() if k != "ts"}})
        except Exception as e:                                  # research never breaks the loop
            self.research[et] = {"ok": False, "error": "exception", "message": repr(e)[:200], "ts": time.time()}
        finally:
            self.inflight.pop(et, None)

    def picked(self, x: dict) -> dict | None:
        res = x.get("research") or {}
        if not res.get("ok") or res.get("pick") not in ("A", "B"):
            return None
        return x["a"] if res["pick"] == "A" else x["b"]

    def _gates(self, x: dict, now: float):
        c = self.cfg
        lo, hi = float(c["price_lo"]), float(c["price_hi"])
        res = x.get("research") or {}
        side = self.picked(x)
        before, why_t = self._before_start(x, now)
        if x["researching"]:
            r_ok, r_note, r_v = False, "researching now", None
        elif not res:
            r_ok, r_note, r_v = False, "not researched yet", None
        elif not res.get("ok"):
            r_ok, r_note, r_v = False, f"research failed: {res.get('error')}", None
        elif side is None:
            r_ok, r_note, r_v = False, res.get("reason") or "no clear side", res.get("p_pick")
        else:
            r_ok = float(res["p_pick"]) >= float(c["min_research_prob"])
            r_note, r_v = f"{side['name']}: {res.get('reason', '')}", res["p_pick"]
        ask = side["ask"] if side else None
        fee_c = kalshi_fee(ask, 100, x["fee_type"], x["fee_mult"]) if ask else None
        edge = (float(res["p_pick"]) - ask) * 100 - fee_c if (side and ask) else None
        x["pick"], x["edge_c"] = (side["name"] if side else None), (r(edge, 2) if edge is not None else None)
        x["pick_ticker"], x["pick_ask"] = (side["ticker"] if side else None), ask
        open_n = len(self.locks())
        g = [
            {"k": "flip", "label": f"Coin flip ({round(lo * 100)}–{round(hi * 100)}¢)", "v": x["a"]["mid"], "unit": "p",
             "ok": x["coin_flip"], "need": f"{round(lo * 100)}–{round(hi * 100)}¢"},
            {"k": "spread", "label": "Tight spread", "v": max((sd["spread_c"] or 99) for sd in (x["a"], x["b"])),
             "unit": "c", "ok": self._price_ok(x), "need": f"≤{c['max_spread_c']}c"},
            {"k": "when", "label": "Before the match", "v": x["minutes_to_start"], "unit": "min", "ok": bool(before),
             "need": why_t},
            {"k": "research", "label": "Researched side", "v": r_v, "unit": "pct", "ok": r_ok,
             "need": f"{round(float(c['min_research_prob']) * 100)}%+", "note": None if (r_ok or side) else r_note},
            {"k": "price", "label": "Pick price", "v": ask, "unit": "p", "ok": ask is not None and lo <= ask <= hi,
             "need": f"{round(lo * 100)}–{round(hi * 100)}¢"},
            {"k": "edge", "label": "Beats price after fees", "v": x["edge_c"], "unit": "c",
             "ok": edge is not None and edge >= float(c.get("min_edge_c", 1)), "need": f"{c.get('min_edge_c', 1)}c+"},
            {"k": "slot", "label": "Bet slot free", "v": open_n, "unit": "n",
             "ok": not x["held"] and open_n < int(c["max_open_bets"]), "need": f"<{c['max_open_bets']} open"},
        ]
        x["gates"] = g
        x["ready"] = all(i["ok"] for i in g)
        x["why"] = next((i["label"] for i in g if not i["ok"]), "ready")

    # ---------- entry ----------
    async def try_entry(self, x: dict, mode: str):
        t, md, c = x["pick_ticker"], self.d.md, self.cfg
        book = await md.refresh_book(t, min_interval=1)
        if book is None or book.best_ask is None or book.best_bid is None:
            self.status = {"state": "hold", "mode": mode, "ticker": t, "reasons": ["no two-sided book"]}
            return
        ask, bid = book.best_ask, book.best_bid
        res = x["research"]
        fee_c = kalshi_fee(ask, 100, x["fee_type"], x["fee_mult"])
        edge = (float(res["p_pick"]) - ask) * 100 - fee_c
        if not (float(c["price_lo"]) <= ask <= float(c["price_hi"])) or (ask - bid) * 100 > c["max_spread_c"] \
                or edge < float(c.get("min_edge_c", 1)):
            self.status = {"state": "hold", "mode": mode, "ticker": t,
                           "reasons": [f"book moved: ask {ask:.2f}, spread {(ask - bid) * 100:.0f}c, edge {edge:.1f}c"]}
            return
        did = f"pk_{int(time.time() * 1000)}"
        rec = {"bot": NAME, "decision_id": did, "lead_id": did, "ticker": t, "mode": mode, "verdict": "research",
               "backend": "claude", "research": {k: v for k, v in res.items() if k != "ts"},
               "book": {"bid": bid, "ask": ask}, "policy": {"action": "buy_yes", "reasons": ["every check passed"]}}
        await self.open_bet(dict(x, bid=bid, ask=ask, edge_gross_c=r((float(res["p_pick"]) - ask) * 100, 2)),
                            mode, rec, did, forced=False)

    async def size(self, mode: str, px: float, fee_mult: float) -> int:
        broker = self.d.broker_for(NAME, mode)
        if broker is not None:
            eq, avail = await broker.equity(), await broker.available()
        else:
            eq = avail = float(self.d.cfg["desk"].get("paper_bankroll", 50))
        stake = eq * float(self.cfg.get("size_pct_equity", 10)) / 100
        if avail is not None:
            stake = min(stake, max(0.0, avail - float(self.d.cfg["risk"]["balance_reserve_usd"])))
        unit = px + 0.07 * px * (1 - px) * fee_mult
        return max(0, int(stake // unit)) if unit > 0 else 0

    def exits_for(self, entry: float) -> tuple[float | None, float | None]:
        """+take_profit_pct on the contract (maker order) and a stop at -stop_loss_pct of the stake."""
        tp_pct = float(self.cfg.get("take_profit_pct") or 0) / 100
        sl_pct = float(self.cfg.get("stop_loss_pct") or 0) / 100
        tp = round(min(0.99, max(entry + 0.01, math.ceil(round(entry * (1 + tp_pct) * 100, 6)) / 100)), 2) if tp_pct else None
        sl = round(max(0.01, min(entry - 0.01, math.floor(round(entry * (1 - sl_pct) * 100, 6)) / 100)), 2) if sl_pct else None
        return tp, sl

    async def open_bet(self, x: dict, mode: str, rec: dict, did: str, forced: bool, side: dict | None = None):
        md = self.d.md
        side = side or self.picked(x)
        t = side["ticker"]
        count = await self.size(mode, x["ask"], x["fee_mult"])
        rec["sizing"] = {"pct_equity": self.cfg.get("size_pct_equity"), "count": count}
        if count < 1:
            rec["policy"] = {"action": "hold", "reasons": ["stake too small for one contract"]}
            logs.write("decisions", rec)
            self.status = {"state": "hold", "mode": mode, "ticker": t, "reasons": rec["policy"]["reasons"]}
            return rec
        it = Intent(bot=NAME, ticker=t, side="bid", count=float(count), price=round(x["ask"], 2),
                    tif="immediate_or_cancel", expected_edge_c=x.get("edge_gross_c"), fee_type=x["fee_type"],
                    fee_mult=x["fee_mult"], model_version=None, state_ts=md.st(t).book_ts,
                    best_bid=x["bid"], best_ask=x["ask"], decision_id=did, tag="entry", forced=forced)
        rec["intent"] = it.to_dict()
        broker = self.d.broker_for(NAME, mode)
        pos = await broker.position(t) if broker else None
        ok, why = self.d.risk.check(it, pos.qty if pos else 0.0, await self.d.total_exposure(),
                                    await broker.available() if broker else None)
        rec["risk"] = {"ok": ok, "why": why}
        if not ok:
            logs.write("decisions", rec)
            self.status = {"state": "vetoed", "mode": mode, "ticker": t, "why": why}
            return rec
        if broker is None:
            rec["execution"] = "shadow: would place"
            logs.write("decisions", rec)
            self.status = {"state": "shadow_signal", "mode": mode, "ticker": t}
            return rec
        ack = await broker.place(it, md.st(t).book)
        rec["ack"] = ack.__dict__
        logs.write("decisions", rec)
        logs.write("orders", {"kind": "placed" if ack.ok else "rejected", "mode": mode, "intent": it.to_dict(),
                              "ack": ack.__dict__})
        if ack.ok and ack.filled > 0:
            entry = ack.avg_price or it.price
            tp, sl = self.exits_for(round(entry, 2))
            res = x.get("research") or {}
            self.d.book.acquire(lock_key(t), t, did, {
                "bot": NAME, "side": "bid", "qty": ack.filled, "entry": entry, "tp": tp, "stop": sl,
                "opened": time.time(), "mode": mode, "fee_type": it.fee_type, "fee_mult": it.fee_mult,
                "entry_fee": ack.fee, "event_ticker": x["event_ticker"], "game": x["game"], "team": side["name"],
                "league": x["league"], "sport": x["sport"], "start_ts": x.get("start_ts"),
                "p_pick": res.get("p_pick"), "reason": res.get("reason"), "manual": forced})
            self.status = {"state": "in_position", "mode": mode, "ticker": t}
            await self.d.alert("Bet placed", f"{mode}: {side['name']} ({x['game']}) x{ack.filled:.0f} @ {entry:.2f}"
                                             + (f", research {res.get('p_pick')}" if res.get("p_pick") else ""))
        return rec

    async def force(self, ticker: str, seen_price: float | None = None, tolerance: float = 0.02) -> tuple[bool, str]:
        """Human override: skip the gates and research; the risk engine's hard limits still apply."""
        mode = effective_mode(self.d.cfg, NAME)
        if self.d.broker_for(NAME, mode) is None:
            return False, f"Picks is in {mode}. Move it to paper or higher to bet"
        if lock_key(ticker) in self.d.book.locks:
            return False, "Already holding that side"
        row = next((x for x in self.board.get("rows", []) if ticker in (x["a"]["ticker"], x["b"]["ticker"])), None)
        if row is None:
            return False, "That match isn't on the board right now"
        side = row["a"] if row["a"]["ticker"] == ticker else row["b"]
        book = await self.d.md.refresh_book(ticker, min_interval=1)
        if book is None or book.best_ask is None:
            return False, "No price on that market right now"
        if seen_price is not None and book.best_ask > seen_price + tolerance + 1e-9:
            return False, f"Price moved to {round(book.best_ask * 100)}¢ (you saw {round(seen_price * 100)}¢). Nothing bought"
        did = f"force_{int(time.time())}"
        rec = {"bot": NAME, "decision_id": did, "lead_id": did, "ticker": ticker, "mode": mode, "verdict": "forced",
               "backend": "human", "policy": {"action": "buy_yes", "reasons": ["forced from dashboard"]}}
        rec = await self.open_bet(dict(row, bid=book.best_bid, ask=book.best_ask, edge_gross_c=None), mode, rec, did,
                                  forced=True, side=side)
        lk = self.d.book.held(lock_key(ticker))
        if lk:
            return True, f"Bought {side['name']} x{lk['qty']:.0f} at {lk['entry']:.2f}"
        return False, (rec.get("risk") or {}).get("why") or (rec.get("ack") or {}).get("message") or \
            ((rec.get("policy") or {}).get("reasons") or ["not filled"])[0]

    def control(self, ticker: str, action: str) -> tuple[bool, str]:
        k = lock_key(ticker)
        if k not in self.d.book.locks:
            return False, "No open bet on that side"
        if action == "stop":
            self.d.book.update(k, manual_stop=True)
            return True, "Closing the bet now"
        if action in ("ride", "unride"):
            self.d.book.update(k, ride=action == "ride")
            return True, "Riding: take-profit off, stop-loss stays" if action == "ride" else "Take-profit back on"
        return False, "unknown action"

    # ---------- open bets ----------
    async def manage(self, key: str, lk: dict, mode_now: str):
        t, md = lk["ticker"], self.d.md
        mode = lk.get("mode", mode_now)
        broker = self.d.broker_for(NAME, mode)
        if broker is None:
            self.d.book.release(key, "no_broker", lk["lead_id"])
            return
        book = await md.refresh_book(t, min_interval=3)
        pos = await broker.position(t)
        opens = await broker.open_orders(t)
        meta = md.st(t).meta
        if pos.qty == 0:
            for o in opens:
                await broker.cancel(o["order_id"], t)
            res = meta.get("result")
            if res in ("yes", "no"):
                rule, px, maker = "settled", 1.0 if res == "yes" else 0.0, False
            elif lk.get("tp_order"):
                rule, px, maker = "take_profit", lk["tp"], True
            else:
                rule, px, maker = "flat", None, False
            self._log_trade(lk, rule, px, maker_exit=maker, settled=rule == "settled", real=await self._real(lk, broker))
            self.d.book.release(key, rule, lk["lead_id"])
            if px is not None:
                await self.d.alert("Bet closed", f"{mode}: {lk.get('team')} {rule} @ {px:.2f}")
            return
        if meta.get("status") not in (None, "active", "open"):
            if time.time() - lk.get("meta_ts", 0) > 60:
                await md.refresh_meta(t)
                self.d.book.update(key, meta_ts=time.time())
            return                                       # trading has stopped; it settles on its own
        await self._ensure_tp(key, lk, pos, broker, book, opens, mode)
        rule = None
        if lk.get("manual_stop"):
            rule = "manual_stop"
        elif book is not None and book.best_bid is not None:
            if not lk.get("ride") and lk.get("tp") is not None and book.best_bid >= lk["tp"]:
                rule = "take_profit"
            elif lk.get("stop") is not None and book.best_bid <= lk["stop"]:
                rule = "stop"
        if rule:
            await self._exit(key, lk, pos, book, rule, broker, mode)

    async def _ensure_tp(self, key, lk, pos, broker, book, opens, mode):
        mine = [o for o in opens if o.get("order_id") == lk.get("tp_order")]
        if lk.get("ride") or lk.get("tp") is None:
            for o in mine:
                await broker.cancel(o["order_id"], lk["ticker"])
            if lk.get("tp_order"):
                self.d.book.update(key, tp_order=None)
            return
        if mine and abs(mine[0].get("remaining", 0) - abs(pos.qty)) < 1e-9:
            return
        for o in mine:
            await broker.cancel(o["order_id"], lk["ticker"])
        if book is None or book.best_bid is None or book.best_bid >= lk["tp"]:
            return
        it = Intent(bot=NAME, ticker=lk["ticker"], side="ask", count=abs(pos.qty), price=lk["tp"], post_only=True,
                    fee_type=lk.get("fee_type", "quadratic"), fee_mult=lk.get("fee_mult", 1.0),
                    best_bid=book.best_bid, best_ask=book.best_ask, decision_id=lk["lead_id"], tag="take_profit")
        ok, _ = self.d.risk.check(it, pos.qty, await self.d.total_exposure(), None)
        if not ok:
            return
        ack = await broker.place(it, book)
        logs.write("orders", {"kind": "take_profit_rest", "mode": mode, "intent": it.to_dict(), "ack": ack.__dict__})
        if ack.ok and ack.order_id:
            self.d.book.update(key, tp_order=ack.order_id)

    async def _exit(self, key, lk, pos, book, rule, broker, mode):
        t = lk["ticker"]
        for o in await broker.open_orders(t):
            await broker.cancel(o["order_id"], t)
        self.d.book.update(key, tp_order=None)
        pos = await broker.position(t)
        if pos.qty == 0:
            return
        tries = self.exit_tries.get(t, 0)
        base = book.best_bid if book and book.best_bid else (lk.get("stop") or lk["entry"] - 0.05)
        px = round(min(0.99, max(0.01, base - min(tries, 5) / 100)), 2)
        it = Intent(bot=NAME, ticker=t, side="ask", count=abs(pos.qty), price=px, tif="immediate_or_cancel",
                    reduce_only=True, fee_type=lk.get("fee_type", "quadratic"), fee_mult=lk.get("fee_mult", 1.0),
                    decision_id=lk["lead_id"], tag="exit")
        ok, _ = self.d.risk.check(it, pos.qty, await self.d.total_exposure(), None)
        if not ok:
            return
        ack = await broker.place(it, book)
        logs.write("orders", {"kind": "exit", "rule": rule, "mode": mode, "intent": it.to_dict(), "ack": ack.__dict__})
        after = await broker.position(t)
        if after.qty == 0 or (ack.ok and ack.filled >= abs(pos.qty) - 1e-9):
            self.exit_tries.pop(t, None)
            self._log_trade(lk, rule, ack.avg_price or px, ack_fee=ack.fee, real=await self._real(lk, broker))
            self.d.book.release(key, f"exit:{rule}", lk["lead_id"])
            await self.d.alert("Bet closed", f"{mode}: {lk.get('team')} {rule} @ {px:.2f}")
        else:
            self.exit_tries[t] = tries + 1

    async def _real(self, lk, broker) -> dict | None:
        if lk.get("mode") not in ("live", "demo") or not hasattr(broker, "realized"):
            return None
        return await broker.realized(lk["ticker"], lk.get("opened", time.time() - 86400), "yes")

    def _log_trade(self, lk, rule, exit_px, maker_exit=False, settled=False, ack_fee=None, real=None):
        entry, qty = lk.get("entry"), lk.get("qty", 0)
        pnl = None
        if real and real.get("buy_qty"):
            entry = real["avg_buy"]
            payout, fees = real["proceeds"], real["fees"]
            missing = max(0.0, real["buy_qty"] - real["sell_qty"])
            if missing and exit_px is not None:
                payout += missing * exit_px
                if not settled:
                    fees += kalshi_fee(exit_px, missing, lk.get("fee_type", "quadratic"), lk.get("fee_mult", 1.0),
                                       maker=maker_exit)
            if not settled and real["avg_sell"] is not None and not missing:
                exit_px = real["avg_sell"]
            pnl = payout - real["cost"] - fees
        elif exit_px is not None and entry is not None:
            ft, fm = lk.get("fee_type", "quadratic"), lk.get("fee_mult", 1.0)
            exit_fee = 0.0 if settled else (ack_fee if ack_fee is not None and lk.get("mode") == "paper"
                                            else kalshi_fee(exit_px, qty, ft, fm, maker=maker_exit))
            entry_fee = lk.get("entry_fee") if lk.get("mode") == "paper" else kalshi_fee(entry, qty, ft, fm)
            pnl = (exit_px - entry) * qty - (entry_fee or 0) - exit_fee
        logs.write("trades", {"bot": NAME, "lead_id": lk["lead_id"], "manual": bool(lk.get("manual")),
                              "from_fills": bool(real), "ticker": lk["ticker"], "side": "bid", "team": lk.get("team"),
                              "game": lk.get("game"), "qty": qty, "entry": entry, "exit": exit_px, "rule": rule,
                              "pnl_after_fees": r(pnl, 4), "mode": lk.get("mode"), "p_pick": lk.get("p_pick"),
                              "held_s": round(time.time() - lk.get("opened", time.time()))})

    # ---------- dashboard ----------
    def view(self) -> dict:
        bets = []
        for k, lk in self.locks().items():
            b = dict(lk)
            bk = self.d.md.st(lk["ticker"]).book
            if bk and bk.best_bid is not None:
                b["mark"] = bk.best_bid
                b["upnl"] = round((bk.best_bid - lk["entry"]) * lk.get("qty", 0) - (lk.get("entry_fee") or 0), 4)
            bets.append(b)
        return {"bets": bets, "board": self.board,
                "cfg": {k: self.cfg.get(k) for k in ("size_pct_equity", "take_profit_pct", "stop_loss_pct",
                                                      "max_open_bets", "price_lo", "price_hi", "scan_every_s")}}
