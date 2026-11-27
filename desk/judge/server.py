"""The judge: the only process that holds the Anthropic key and talks to Claude for decisions.

Bots call it with the desk secret. It validates the battery, enforces the daily budget and the deadline,
and returns answers raw. It makes no trading decision of any kind; the caller owns every threshold.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import os
import time

from fastapi import FastAPI, Header, Request
from fastapi.responses import JSONResponse

from .. import ledger, logs, secrets
from ..config import get_path, load_config, overrides_path
from ..questions.base import Q, battery_id, normalize, validate
from ..state.snapshot import est_tokens
from .backend_claude import BackendError, ClaudeBackend
from .backend_mock import MockBackend
from .backend_rules import RulesBackend


def _err(status: int, kind: str, msg: str = "", **extra) -> JSONResponse:
    return JSONResponse({"ok": False, "error": kind, "message": msg[:300], **extra}, status_code=status)


class Judge:
    def __init__(self, cfg: dict, backend=None):
        self.cfg = cfg
        self.backend = backend
        self.injected = backend is not None
        self.env_kind = os.environ.get("DESK_JUDGE_BACKEND")
        self.tz = get_path(cfg, "desk.timezone", "America/Los_Angeles")
        self._ov_mtime = None
        self.rules = RulesBackend()

    def _refresh_cfg(self):
        """Pick up an approved judge switch from overrides.yaml without a restart."""
        p = overrides_path()
        m = p.stat().st_mtime if p.exists() else 0
        if m != self._ov_mtime:
            self._ov_mtime = m
            self.cfg = load_config()

    @property
    def backend_kind(self) -> str:
        return self.env_kind or self.cfg["judge"].get("backend", "claude")

    def ensure_backend(self):
        if self.injected:
            return self.backend
        self._refresh_cfg()
        if self.backend_kind == "mock":
            self.backend = self.backend if isinstance(self.backend, MockBackend) else MockBackend()
            return self.backend
        if self.backend_kind == "rules":
            return self.rules
        secrets.collect_inbox("anthropic_api_key")
        key = os.environ.get("ANTHROPIC_API_KEY_JUDGE") or secrets.read("anthropic_api_key")
        if not key:
            self.backend = None
            return None
        if not isinstance(self.backend, ClaudeBackend) or getattr(self.backend, "_key", None) != key:
            j = self.cfg["judge"]
            b = ClaudeBackend(key, j["model"], int(j.get("max_tokens", 600)), j.get("pricing_per_mtok", {}),
                              j.get("mode", "batched"))
            b._key = key
            self.backend = b
        return self.backend

    def research_backend(self):
        """Research always uses Claude (web search), whatever judge.backend is; tests may inject one."""
        if self.injected:
            return self.backend if hasattr(self.backend, "research") else None
        self._refresh_cfg()
        if self.backend_kind == "mock":
            return None
        secrets.collect_inbox("anthropic_api_key")
        key = os.environ.get("ANTHROPIC_API_KEY_JUDGE") or secrets.read("anthropic_api_key")
        if not key:
            return None
        rb = getattr(self, "_research", None)
        if not isinstance(rb, ClaudeBackend) or getattr(rb, "_key", None) != key:
            j = self.cfg["judge"]
            rb = ClaudeBackend(key, j.get("research_model") or j["model"], 1500, j.get("pricing_per_mtok", {}))
            rb._key = key
            self._research = rb
        return rb

    def est_cost(self, qs: list[Q], state: dict) -> float:
        p = self.cfg["judge"].get("pricing_per_mtok", {})
        tin = 650 + est_tokens(state) + 60 * len(qs)
        tout = 40 * len(qs) + 30
        mult = len(qs) if self.cfg["judge"].get("mode") == "isolated" else 1
        return mult * (tin * p.get("input", 0.1) + tout * p.get("output", 0.5)) / 1e6

    def budget_left(self) -> float:
        cap = float(self.cfg["judge"].get("daily_budget_usd", 0.10))
        return round(cap - ledger.spent(tz=self.tz), 6)


FALLBACK_KINDS = {"no_key", "budget_exhausted", "no_credit", "rate_limited", "overloaded", "down", "deadline",
                  "upstream_auth", "bad_output"}


def create_app(cfg: dict | None = None, backend=None) -> FastAPI:
    cfg = cfg or load_config()
    judge = Judge(cfg, backend)
    app = FastAPI(title="desk-judge", docs_url=None, redoc_url=None, openapi_url=None)
    app.state.judge = judge

    def authed(x_desk_secret: str | None) -> bool:
        return bool(x_desk_secret) and hmac.compare_digest(x_desk_secret, secrets.desk_secret())

    @app.get("/health")
    async def health():
        b = judge.ensure_backend()
        return {"ok": True, "backend": getattr(b, "name", None), "has_key": b is not None,
                "model": judge.cfg["judge"]["model"] if getattr(b, "name", "") == "claude" else getattr(b, "version", None), "spent_today": ledger.spent(tz=judge.tz),
                "cap": cfg["judge"].get("daily_budget_usd")}

    async def rules_answer(qs, state, bot, decision_id, why: str):
        """Claude couldn't answer: the free rules judge answers the same battery instead."""
        res = await judge.rules.ask(qs, state)
        answers = {q.id: normalize(q, res.raw.get(q.id)) for q in qs}
        logs.write("judge", {"kind": "ok", "bot": bot, "decision_id": decision_id, "model": res.model_version,
                             "latency_ms": res.latency_ms, "cost_usd": 0.0, "fallback_from": why})
        return {"ok": True, "decision_id": decision_id, "battery_id": battery_id(qs), "answers": answers,
                "model_version": res.model_version, "backend": "rules", "fallback_from": why,
                "latency_ms": res.latency_ms, "wall_ms": res.latency_ms, "usage": res.usage, "cost_usd": 0.0}

    @app.post("/v1/research")
    async def research(request: Request, x_desk_secret: str | None = Header(default=None)):
        """Research one match on the web and name a side (or none). The caller owns every threshold."""
        if not authed(x_desk_secret):
            return _err(401, "unauthorized")
        try:
            body = await request.json()
            prompt = str(body["prompt"])[:4000]
            bot, did = str(body.get("bot", "?")), str(body.get("decision_id", ""))
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as e:
            return _err(422, "malformed_question", f"bad request body: {e}")
        b = judge.research_backend()
        if b is None:
            return _err(503, "no_key", "research needs the Anthropic API key")
        j = judge.cfg["judge"]
        est = float(j.get("research_est_usd", 0.05))
        if judge.budget_left() < est:
            return _err(402, "budget_exhausted", "daily AI budget reached", spent=ledger.spent(tz=judge.tz))
        try:
            res = await asyncio.wait_for(
                b.research(prompt, model=j.get("research_model"), max_searches=int(j.get("research_max_searches", 3)),
                           search_usd=float(j.get("web_search_usd", 0.01))),
                timeout=float(j.get("research_deadline_ms", 90000)) / 1000)
        except asyncio.TimeoutError:
            logs.write("judge", {"kind": "deadline", "bot": bot, "decision_id": did, "what": "research"})
            return _err(504, "deadline", "research took too long")
        except BackendError as e:
            logs.write("judge", {"kind": e.kind, "bot": bot, "decision_id": did, "what": "research",
                                 "message": str(e)[:300]})
            status = {"rate_limited": 429, "overloaded": 503, "no_credit": 402, "auth": 401}.get(e.kind, 502)
            return _err(status, e.kind, str(e))
        if res.cost_usd:
            ledger.record("judge", res.cost_usd, {"bot": bot, "model": res.model_version, "what": "research"}, tz=judge.tz)
        logs.write("judge", {"kind": "ok", "bot": bot, "decision_id": did, "what": "research", "model": res.model_version,
                             "latency_ms": res.latency_ms, "cost_usd": res.cost_usd, "pick": res.raw.get("pick"),
                             "p_pick": res.raw.get("p_pick"), "searches": res.raw.get("searches")})
        return {"ok": True, "decision_id": did, **res.raw, "model_version": res.model_version,
                "latency_ms": res.latency_ms, "cost_usd": res.cost_usd}

    @app.post("/v1/battery")
    async def battery(request: Request, x_desk_secret: str | None = Header(default=None)):
        if not authed(x_desk_secret):
            return _err(401, "unauthorized")
        r = await _battery(request)
        if isinstance(r, tuple):             # (error response, kind, qs, state, bot, decision_id)
            resp, kind, qs, state, bot, did = r
            if kind in FALLBACK_KINDS and judge.cfg["judge"].get("fallback_to_rules", True) and qs is not None:
                return await rules_answer(qs, state, bot, did, kind)
            return resp
        return r

    async def _battery(request: Request):
        try:
            body = await request.json()
            qs = [Q.from_dict(q) for q in body["questions"]]
            state = body["state"]
            bot = str(body.get("bot", "?"))
            deadline_ms = int(body.get("deadline_ms", cfg["judge"].get("deadline_ms", 9000)))
            decision_id = str(body.get("decision_id", ""))
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as e:
            return _err(422, "malformed_question", f"bad request body: {e}")
        errs = validate(qs)
        if errs:
            logs.write("judge", {"kind": "malformed", "bot": bot, "errors": errs})
            return _err(422, "malformed_question", "; ".join(errs))
        b = judge.ensure_backend()
        ctx = (qs, state, bot, decision_id)
        if b is None:
            return (_err(503, "no_key", "Anthropic API key not set"), "no_key", *ctx)
        est = judge.est_cost(qs, state) if getattr(b, "name", "") != "rules" else 0.0
        if est and judge.budget_left() < est:
            return (_err(402, "budget_exhausted", "daily AI budget reached", spent=ledger.spent(tz=judge.tz)),
                    "budget_exhausted", *ctx)
        t0 = time.time()
        try:
            res = await asyncio.wait_for(b.ask(qs, state), timeout=max(0.5, deadline_ms / 1000))
        except asyncio.TimeoutError:
            logs.write("judge", {"kind": "deadline", "bot": bot, "decision_id": decision_id, "deadline_ms": deadline_ms})
            return (_err(504, "deadline", f"no answer within {deadline_ms} ms"), "deadline", *ctx)
        except BackendError as e:
            logs.write("judge", {"kind": e.kind, "bot": bot, "decision_id": decision_id, "message": str(e)[:300]})
            status = {"malformed": 422, "rate_limited": 429, "overloaded": 503, "down": 502,
                      "auth": 401, "bad_output": 502, "no_credit": 402}.get(e.kind, 502)
            kind = "malformed_question" if e.kind == "malformed" else e.kind
            if e.kind == "auth":
                kind = "upstream_auth"
            return (_err(status, kind, str(e)), kind, *ctx)
        if res.cost_usd:
            ledger.record("judge", res.cost_usd, {"bot": bot, "model": res.model_version}, tz=judge.tz)
        answers = {q.id: normalize(q, res.raw.get(q.id)) for q in qs}
        out = {"ok": True, "decision_id": decision_id, "battery_id": battery_id(qs), "answers": answers,
               "model_version": res.model_version, "backend": getattr(b, "name", "?"),
               "latency_ms": res.latency_ms, "wall_ms": int((time.time() - t0) * 1000),
               "usage": res.usage, "cost_usd": res.cost_usd}
        logs.write("judge", {"kind": "ok", "bot": bot, "decision_id": decision_id, "model": res.model_version,
                             "latency_ms": res.latency_ms, "cost_usd": res.cost_usd})
        return out

    return app


def main():
    import uvicorn
    cfg = load_config()
    url = cfg["judge"]["url"]
    port = int(url.rsplit(":", 1)[-1].split("/")[0])
    uvicorn.run(create_app(cfg), host="127.0.0.1", port=port, log_level="warning")


if __name__ == "__main__":
    main()
