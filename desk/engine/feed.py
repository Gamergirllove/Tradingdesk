"""Live decision feed for the dashboard: what each bot is doing now, and the latest decisions as they happen.

Reads only what the bots already log (decisions, orders, trades), tailing today's files from where it left off,
so it adds no work to the trading loop.
"""
from __future__ import annotations

import json
import time
from collections import deque

from .. import logs
from ..util import local_day

BOT_LABEL = {"gambler": "Bitcoin 15-min", "sports": "Sports", "picks": "Tennis & esports", "house": "House"}
STATE_TEXT = {"no_trade": "Watching", "hold": "Held off", "vetoed": "Blocked by a safety limit",
              "in_position": "Bet placed", "shadow_signal": "Would bet (shadow mode)", "scanning": "Scanning",
              "idle": "Idle", "blocked": "Paused", "disabled": "Off"}
FILES = ("decisions", "orders", "trades")


def _cents(x) -> str:
    return "–" if x is None else f"{round(float(x) * 100)}¢"


class LiveFeed:
    def __init__(self, tz: str, maxlen: int = 40, first_read_bytes: int = 96_000):
        self.tz = tz
        self.items: deque = deque(maxlen=maxlen)
        self.pos: dict[str, int] = {}
        self.day: str | None = None
        self.first = first_read_bytes
        self.n = 0

    def poll(self, name_for=lambda t: t) -> list[dict]:
        day = local_day(self.tz)
        if day != self.day:
            self.day, self.pos = day, {}
        d = logs.log_dir(day)
        new = []
        for f in FILES:
            p = d / f"{f}.jsonl"
            if not p.exists():
                continue
            size = p.stat().st_size
            start = self.pos.get(f)
            if start is None:
                start = max(0, size - self.first)
            if start > size:
                start = 0
            if start == size:
                self.pos[f] = size
                continue
            with open(p, "rb") as fh:
                fh.seek(start)
                chunk = fh.read(size - start)
            cut = chunk.rfind(b"\n")
            if cut < 0:
                continue
            lines = chunk[:cut].split(b"\n")
            if start and self.pos.get(f) is None:
                lines = lines[1:]                        # first read started mid-line
            self.pos[f] = start + cut + 1
            for ln in lines:
                try:
                    rec = json.loads(ln)
                except (ValueError, UnicodeDecodeError):
                    continue
                ev = summarize(f, rec, name_for)
                if ev:
                    new.append(ev)
        for ev in sorted(new, key=lambda e: e["ts"]):
            self._add(ev)
        return list(self.items)

    def _add(self, ev: dict):
        for old in list(self.items)[-4:]:
            if (old["bot"], old.get("ticker"), old["title"], old.get("detail")) == \
                    (ev["bot"], ev.get("ticker"), ev["title"], ev.get("detail")):
                old["ts"], old["count"] = ev["ts"], old.get("count", 1) + 1
                old["bid"], old["ask"] = ev.get("bid", old.get("bid")), ev.get("ask", old.get("ask"))
                return
        self.n += 1
        ev["id"] = f"{int(ev['ts'] * 1000)}-{self.n}"
        self.items.append(ev)


def summarize(stream: str, rec: dict, name_for) -> dict | None:
    """One log record -> one feed event, or None when it's not a decision worth showing."""
    bot = rec.get("bot") or (rec.get("intent") or {}).get("bot")
    t = rec.get("ticker") or (rec.get("intent") or {}).get("ticker")
    base = {"ts": float(rec.get("ts") or time.time()), "bot": bot, "ticker": t, "name": name_for(t) if t else None}
    if stream == "decisions":
        if rec.get("kind") == "research":
            a = rec.get("answer") or {}
            if not a.get("ok"):
                return dict(base, tone="bad", title="Research failed", detail=str(a.get("error") or "")[:80],
                            name=rec.get("game"))
            pick = a.get("pick")
            side = rec.get("game", "").split(" vs ")[0 if pick == "A" else 1] if pick in ("A", "B") else None
            return dict(base, tone="ok" if side else "wait", name=rec.get("game"),
                        title=f"Research picked {side}" if side else "Research: no clear side",
                        detail=(f"{round(float(a.get('p_pick') or 0.5) * 100)}% to win. " if side else "")
                        + str(a.get("reason") or "")[:120])
        book = rec.get("book") or {}
        base.update(bid=book.get("bid"), ask=book.get("ask"))
        pol = rec.get("policy") or {}
        risk = rec.get("risk") or {}
        if risk and not risk.get("ok"):
            return dict(base, tone="bad", title="Blocked by a safety limit", detail=str(risk.get("why") or "")[:120])
        if pol.get("action") == "hold":
            reasons = pol.get("reasons") or []
            return dict(base, tone="wait", title="Held off", detail=str(reasons[0] if reasons else "")[:120])
        return None
    it, ack = rec.get("intent") or {}, rec.get("ack") or {}
    if stream == "orders":
        base.update(bid=it.get("best_bid"), ask=it.get("best_ask"))
        k = rec.get("kind")
        if k == "placed" and it.get("tag") == "entry":
            if ack.get("filled"):
                return dict(base, tone="ok", title=f"Bought {ack['filled']:.0f} at {_cents(ack.get('avg_price') or it.get('price'))}",
                            detail=f"paid the ask, {rec.get('mode')}")
            return dict(base, tone="wait", title="Buy order not filled", detail=str(ack.get("message") or "")[:80])
        if k == "rejected":
            return dict(base, tone="bad", title="Order rejected", detail=str(ack.get("message") or "")[:100])
        if k == "take_profit_rest" and ack.get("ok"):
            return dict(base, tone="ok", title=f"Take-profit set at {_cents(it.get('price'))}",
                        detail="waiting for a buyer at that price")
        if k == "exit":
            rule = rec.get("rule") or "exit"
            tone = {"take_profit": "ok", "stop": "bad"}.get(rule, "wait")
            words = {"take_profit": "Sold at the target", "stop": "Stop hit, sold", "manual_stop": "Sold (Stop now)",
                     "time": "Sold before the close"}.get(rule, f"Sold ({rule})")
            return dict(base, tone=tone, title=f"{words} at {_cents(ack.get('avg_price') or it.get('price'))}",
                        detail=f"{ack.get('filled') or 0:.0f} contracts")
        if k == "would_place":
            return dict(base, tone="wait", title=f"Would buy at {_cents(it.get('price'))}", detail="shadow mode")
        return None
    if stream == "trades":
        pnl = rec.get("pnl_after_fees")
        rule = rec.get("rule") or ""
        name = rec.get("team") or base["name"]
        if pnl is None:
            return dict(base, name=name, tone="wait", title=f"Closed ({rule})", detail="")
        return dict(base, name=name, tone="ok" if pnl > 0 else "bad",
                    title=f"Closed {'+' if pnl >= 0 else '-'}${abs(pnl):.2f}",
                    detail=f"{rule.replace('_', ' ')}, in {_cents(rec.get('entry'))} out {_cents(rec.get('exit'))}")
    return None


def now_view(desk) -> list[dict]:
    """What each bot is doing at this moment, with the market it's looking at most closely."""
    from ..config import effective_mode
    out = []
    for name, bot in desk.bots.items():
        cfg = desk.cfg["bots"].get(name, {})
        st = bot.status or {}
        off = not cfg.get("enabled", True)
        if off and name == "house":
            continue
        state = "disabled" if off else st.get("state", "idle")
        locks = [k for k in desk.book.locks if k == name or k.startswith(name + ":")]
        lane = {"bot": name, "label": BOT_LABEL.get(name, name), "mode": effective_mode(desk.cfg, name),
                "state": state, "headline": STATE_TEXT.get(state, state.replace("_", " ").capitalize()),
                "open": len(locks), "researching": [], "focus": None,
                "work": state in ("no_trade", "scanning") and not off}
        if desk.risk.blocked(name) and not off:
            lane.update(state="blocked", headline="Paused", detail=str(desk.risk.blocked(name))[:100])
        reasons = st.get("reasons") or ([st["why"]] if st.get("why") else [])
        if reasons and state in ("hold", "vetoed"):
            lane["detail"] = str(reasons[0])[:120]
        rows = []
        if name == "picks":
            lane["researching"] = [desk.bots[name].board_name(et) for et in list(bot.inflight)]
            rows = (bot.board or {}).get("rows") or []
            stx = (bot.board or {}).get("stats") or {}
            if state == "no_trade" and not lane.get("detail"):
                cf, n = stx.get("coin_flips", 0), stx.get("events", 0)
                lane["detail"] = f"{cf} coin flip{'' if cf == 1 else 's'} of {n} match{'' if n == 1 else 'es'}"
            if lane["researching"]:
                lane.update(work=True, headline=f"Researching {len(lane['researching'])} match"
                                                + ("es" if len(lane["researching"]) > 1 else ""))
        elif name == "sports":
            rows = (bot.board or {}).get("rows") or []
            stx = (bot.board or {}).get("stats") or {}
            if state == "no_trade" and not lane.get("detail"):
                lane["detail"] = f"{stx.get('matched', 0)} games, {stx.get('live', 0)} live"
        elif name == "gambler":
            rows = ((getattr(desk.bots[name], "fx", None) and desk.bots[name].fx.board.get(name)) or {}).get("rows") or []
        if rows and not off:
            x = rows[0]
            if name == "picks":
                side = x["a"] if x.get("pick_ticker") != x["b"]["ticker"] else x["b"]
                nm, bid, ask = (x.get("pick") or x.get("game")), side.get("bid"), side.get("ask")
                if not x.get("pick"):
                    nm = x.get("game")
            elif name == "sports":
                nm, bid, ask = f"{x.get('team')} ({x.get('game')})", x.get("bid"), x.get("ask")
            else:
                nm, bid, ask = x.get("ticker"), x.get("bid"), x.get("ask")
            gates = x.get("gates") or []
            lane["focus"] = {"name": nm, "bid": bid, "ask": ask, "ready": bool(x.get("ready")),
                             "why": x.get("why"), "gates": [{"label": g.get("label"), "ok": bool(g.get("ok"))} for g in gates]}
        out.append(lane)
    return out
