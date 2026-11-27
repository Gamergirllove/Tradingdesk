import asyncio
import datetime as dt
import time

from desk.bots.picks import start_from_ticker
from desk.judge.backend_claude import parse_research
from desk.venues.kalshi import Book


def run(c):
    return asyncio.run(c)


def test_start_time_from_esports_ticker():
    ts = start_from_ticker("KXCS2GAME-26NOV271400GRELN")
    d = dt.datetime.fromtimestamp(ts, dt.timezone.utc)
    assert (d.year, d.month, d.day, d.hour, d.minute) == (2026, 11, 27, 19, 0)      # 14:00 ET
    assert start_from_ticker("KXITFMATCH-26NOV27DELBIL") is None                     # tennis: no time in it


def test_parse_research():
    txt = 'Looked at HLTV.\n{"pick": "b", "p_pick": 0.64, "started": false, "start_time_utc": "2026-11-27T19:00Z",' \
          ' "reason": "B won 8 of last 10", "sources": ["https://hltv.org/x"]}'
    r = parse_research(txt)
    assert r["pick"] == "B" and r["p_pick"] == 0.64 and r["started"] is False and r["sources"]
    assert parse_research('{"pick": "none", "p_pick": 0.7}')["p_pick"] == 0.5


class FakeJudge:
    def __init__(self, pick="A", p=0.62, started=False, start=None):
        self.ans = {"ok": True, "pick": pick, "p_pick": p, "started": started, "start_time_utc": start,
                    "reason": "A ranked 40 places higher", "sources": ["https://example.org"]}
        self.calls = 0

    async def research(self, bot, prompt, did, timeout_s=100):
        self.calls += 1
        return dict(self.ans)

    async def ask(self, *a, **k):
        raise AssertionError("picks never calls the battery judge")

    async def health(self):
        return {}


def picks_desk(monkeypatch, judge=None, mid=0.50, start_in_min=120, series="KXCS2GAME"):
    from desk.engine.main import Desk
    d = Desk(judge=judge or FakeJudge())
    d.cfg["bots"]["picks"]["mode"] = "paper"
    p = d.bots["picks"]
    start = dt.datetime.now(dt.timezone(dt.timedelta(hours=-5))) + dt.timedelta(minutes=start_in_min)
    ev = f"{series}-{start:%y}{start.strftime('%b').upper()}{start:%d%H%M}LIQNAVI" if series != "KXITFMATCH" \
        else f"{series}-{start:%y}{start.strftime('%b').upper()}{start:%d}DELBIL"
    state = {"ask": round(mid + 0.01, 2)}

    def mk():
        a = state["ask"]
        return [{"ticker": f"{ev}-LIQ", "event_ticker": ev, "yes_sub_title": "Liquid", "status": "active",
                 "yes_bid_dollars": f"{a - 0.01:.4f}", "yes_ask_dollars": f"{a:.4f}", "volume_24h_fp": "900",
                 "_series": series},
                {"ticker": f"{ev}-NAVI", "event_ticker": ev, "yes_sub_title": "Natus Vincere", "status": "active",
                 "yes_bid_dollars": f"{1 - a:.4f}", "yes_ask_dollars": f"{1 - a + 0.01:.4f}", "volume_24h_fp": "900",
                 "_series": series}]

    async def universe(ss, max_age=0):
        out = mk() if series in ss else []
        for m in out:
            d.md.st(m["ticker"]).meta = m
        return out

    async def fee(s):
        return "quadratic", 1.0

    async def refresh_book(t, min_interval=0):
        m = next(x for x in mk() if x["ticker"] == t)
        b = Book(t, time.time(), [(float(m["yes_bid_dollars"]), 500)], [(float(m["yes_ask_dollars"]), 500)])
        st = d.md.st(t)
        st.book, st.book_ts, st.backfilled = b, b.ts, True
        return b

    monkeypatch.setattr(d.md, "universe", universe)
    monkeypatch.setattr(d.md, "series_fee", fee)
    monkeypatch.setattr(d.md, "refresh_book", refresh_book)
    return d, p, state, ev


async def scan_twice(p):
    await p.scan("paper")                      # finds the coin flip, starts research
    for t in list(p.inflight.values()):
        await t
    await p.scan("paper")                      # research is in: bets


def test_researched_side_bet_and_take_profit(monkeypatch):
    from desk import logs
    from desk.util import local_day
    d, p, state, ev = picks_desk(monkeypatch)
    run(scan_twice(p))
    k = f"picks:{ev}-LIQ"
    lk = d.book.held(k)
    assert lk and lk["entry"] == 0.51 and lk["tp"] == 0.57 and lk["stop"] == 0.30
    assert lk["qty"] * 0.51 <= 50 * 0.10 + 0.6                                # about 10% of the $50 paper bankroll
    assert d.judge.calls == 1
    run(p.step())                                                            # rests the +10% take-profit
    assert d.book.held(k).get("tp_order")
    state["ask"] = 0.58                                                      # bid 0.57 >= target
    run(p.step())
    assert not d.book.held(k)
    tr = [x for x in logs.read("trades", local_day(d.tz)) if x["bot"] == "picks"][-1]
    assert tr["rule"] == "take_profit" and tr["pnl_after_fees"] > 0


def test_stop_at_forty_percent(monkeypatch):
    d, p, state, ev = picks_desk(monkeypatch)
    run(scan_twice(p))
    k = f"picks:{ev}-LIQ"
    state["ask"] = 0.32                                                      # bid 0.31: still above 0.30
    run(p.step())
    assert d.book.held(k)
    state["ask"] = 0.31                                                      # bid 0.30: out
    run(p.step())
    assert not d.book.held(k)


def test_no_bet_without_a_clear_researched_side(monkeypatch):
    for judge in (FakeJudge(pick="none", p=0.5), FakeJudge(pick="A", p=0.52)):
        d, p, state, ev = picks_desk(monkeypatch, judge=judge)
        run(scan_twice(p))
        assert not p.locks()
        row = p.board["rows"][0]
        assert row["why"] == "Researched side"


def test_only_coin_flips_and_only_before_the_start(monkeypatch):
    d, p, state, ev = picks_desk(monkeypatch, mid=0.60)                       # not a coin flip
    run(scan_twice(p))
    assert not p.locks() and d.judge.calls == 0 and not p.board["rows"]
    d, p, state, ev = picks_desk(monkeypatch, start_in_min=-10)               # already started
    run(scan_twice(p))
    assert not p.locks() and d.judge.calls == 0
    assert p.board["rows"][0]["why"] == "Before the match"


def test_tennis_needs_research_to_confirm_not_started(monkeypatch):
    d, p, state, ev = picks_desk(monkeypatch, series="KXITFMATCH", judge=FakeJudge(started=True))
    run(scan_twice(p))
    assert not p.locks() and p.board["rows"][0]["why"] == "Before the match"
    d, p, state, ev = picks_desk(monkeypatch, series="KXITFMATCH", judge=FakeJudge(started=False))
    run(scan_twice(p))
    assert p.locks()


def test_force_and_stop_now(monkeypatch):
    d, p, state, ev = picks_desk(monkeypatch, judge=FakeJudge(pick="none", p=0.5))
    run(scan_twice(p))
    ok, msg = run(p.force(f"{ev}-NAVI", seen_price=0.50))
    assert ok, msg
    assert p.control(f"{ev}-NAVI", "stop")[0]
    run(p.step())
    assert not p.locks()


def test_research_endpoint():
    from fastapi.testclient import TestClient
    from desk.config import load_config
    from desk.judge.backend_claude import BackendResult
    from desk.judge.server import create_app

    class RB:
        name = "claude"

        async def research(self, prompt, **kw):
            assert "Liquid" in prompt
            return BackendResult(raw={"pick": "A", "p_pick": 0.6, "started": False, "start_time_utc": None,
                                      "reason": "x", "sources": [], "searches": 3},
                                 model_version="claude-haiku-5-5", usage={}, cost_usd=0.034, latency_ms=900)

    c = TestClient(create_app(load_config(), backend=RB()))
    r = c.post("/v1/research", json={"bot": "picks", "prompt": "Side A: Liquid"}, headers={"X-Desk-Secret": "test-secret"})
    j = r.json()
    assert r.status_code == 200 and j["ok"] and j["pick"] == "A" and j["cost_usd"] == 0.034
    assert c.post("/v1/research", json={"prompt": "x"}).status_code == 401


def test_web_search_off_is_named():
    from desk.judge.backend_claude import BackendError, ClaudeBackend
    b = ClaudeBackend("k", "claude-haiku-5-5", 100, {})

    async def boom(**kw):
        raise BackendError("malformed", "Web search is not enabled for your organization")
    b._create = boom
    try:
        run(b.research("x"))
        assert False
    except BackendError as e:
        assert e.kind == "web_search_off"


def test_live_feed_and_now(monkeypatch, tmp_path):
    from desk.engine.feed import LiveFeed, now_view
    d, p, state, ev = picks_desk(monkeypatch)
    feed = LiveFeed(d.tz)
    assert feed.poll() == [] or True
    run(scan_twice(p))                                         # research + a bet
    items = feed.poll(lambda t: d.md.st(t).meta.get("yes_sub_title") or t)
    titles = [e["title"] for e in items]
    assert "Research picked Liquid" in titles and any(t.startswith("Bought") for t in titles)
    bought = next(e for e in items if e["title"].startswith("Bought"))
    assert bought["name"] == "Liquid" and bought["ask"] == 0.51 and bought["tone"] == "ok"
    run(p.step())
    state["ask"] = 0.58
    run(p.step())
    titles = [e["title"] for e in feed.poll()]
    assert any(t.startswith("Take-profit set") for t in titles) and any(t.startswith("Closed +$") for t in titles)
    lanes = {x["bot"]: x for x in now_view(d)}
    assert lanes["picks"]["label"] == "Tennis & esports" and lanes["gambler"]["state"] == "disabled"


def test_live_endpoint(tmp_data):
    from tests.test_api import make
    d, c = make()
    c.get("/setup")
    c.post("/setup", json={"code": (tmp_data / "setup_code").read_text().strip(), "password": "longpassword"})
    j = c.get("/api/live").json()
    assert {x["bot"] for x in j["now"]} >= {"gambler", "sports", "picks"} and isinstance(j["feed"], list)


def test_research_asks_again_for_json():
    from types import SimpleNamespace as NS
    from desk.judge.backend_claude import ClaudeBackend
    b = ClaudeBackend("k", "claude-haiku-5-5", 100, {"input": 0.1, "output": 0.5})
    calls = []

    def resp(text, searches):
        return NS(model="claude-haiku-5-5", stop_reason="end_turn",
                  content=[NS(type="text", text=text)],
                  usage=NS(input_tokens=1000, output_tokens=200, cache_creation_input_tokens=0, cache_read_input_tokens=0,
                           server_tool_use=NS(web_search_requests=searches)))

    async def create(**kw):
        calls.append(kw)
        if len(calls) == 1:
            return resp("Form: Gremio won the Serie A. My estimate is 0.6 for Gremio.", 2)
        return resp('{"pick": "A", "p_pick": 0.6, "started": false, "start_time_utc": null, "reason": "won the league", "sources": []}', 0)
    b._create = create
    r = run(b.research("Side A: Gremio"))
    assert r.raw["pick"] == "A" and r.raw["searches"] == 2 and len(calls) == 2
    assert calls[1]["tool_choice"] == {"type": "none"} and abs(r.cost_usd - (0.02 + 2 * (1000 * 0.1 + 200 * 0.5) / 1e6)) < 1e-9
