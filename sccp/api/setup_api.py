"""Setup page: what this city still needs, and the Claude configuration panel."""
from __future__ import annotations

from pathlib import Path
from typing import Callable, Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from .. import setup_assist as sa
from ..audit.log import AuditLog
from ..city import get_city, load_city, set_city

PAGE = Path(__file__).with_name("setup.html")


class AskReq(BaseModel):
    question: str
    api_key: str = ""          # used for this request only, never stored
    model: str = sa.DEFAULT_MODEL


class PromptReq(BaseModel):
    question: str


class ReplyReq(BaseModel):
    reply: str


class ApplyReq(BaseModel):
    patch: dict
    actor: str


class ConfirmReq(BaseModel):
    key: str
    actor: str
    source: str


class PeopleReq(BaseModel):
    authors: list[str] = []
    approvers: list[str] = []
    actor: str


def make_router(audit: AuditLog, post: Optional[Callable] = None) -> APIRouter:
    r = APIRouter()
    state = {"changed": False}

    def run(fn, *a, **k):
        try:
            out = fn(*a, **k)
        except ValueError as e:
            raise HTTPException(422, str(e))
        c = get_city()
        set_city(load_city(c.root))          # later patches build on this one
        if isinstance(out, dict) and out.get("restart_needed"):
            state["changed"] = True
        return out

    @r.get("/setup", response_class=HTMLResponse)
    def page():
        return HTMLResponse(PAGE.read_text(encoding="utf-8"))

    @r.get("/setup/api/status")
    def status():
        c = get_city()
        rows = sa.checklist(c)
        return {"city": c.name, "id": c.id, "rows": rows,
                "counts": sa.summary_counts(rows),
                "restart_needed": state["changed"],
                "safety": {k: {"label": sa.SAFETY_KEYS[k], **v.model_dump()}
                           for k, v in c.safety.items()},
                "traffic": c.traffic.model_dump(),
                "people": c.people.model_dump(),
                "model": sa.DEFAULT_MODEL}

    @r.post("/setup/api/prompt")
    def prompt(req: PromptReq):
        if not req.question.strip():
            raise HTTPException(422, "Say what you want to configure.")
        return {"prompt": sa.paste_prompt(get_city(), req.question)}

    @r.post("/setup/api/ask")
    def ask(req: AskReq):
        if not req.question.strip():
            raise HTTPException(422, "Say what you want to configure.")
        try:
            return sa.ask(get_city(), req.question, req.api_key, req.model, post)
        except ValueError as e:
            raise HTTPException(422, str(e))

    @r.post("/setup/api/reply")
    def reply(req: ReplyReq):
        """Operator pasted Claude's answer from a chat."""
        if not req.reply.strip():
            raise HTTPException(422, "Paste Claude's answer first.")
        return sa.reply_to_proposal(get_city(), req.reply)

    @r.post("/setup/api/apply")
    def apply(req: ApplyReq):
        return run(lambda: sa.apply_patch(get_city(), req.patch, req.actor, audit))

    @r.post("/setup/api/confirm")
    def confirm(req: ConfirmReq):
        return run(lambda: sa.confirm(get_city(), req.key, req.actor,
                                      req.source, audit))

    @r.post("/setup/api/people")
    def people(req: PeopleReq):
        return run(lambda: sa.set_people(get_city(), req.authors, req.approvers,
                                         req.actor, audit))
    return r
