"""Setup checklist and the Claude configuration assistant.

The assistant only drafts. What it returns is a JSON merge patch; this
module checks the patch against the city-pack schema, shows the diff, and
nothing is written until an operator applies it by name. Three things an
assistant may never decide, and the code enforces them, not the prompt:

  * the people list (who may author or approve) is typed by the operator;
  * a safety limit it suggests is saved as *unconfirmed*, and confirming it
    is a separate action by a named person citing a source;
  * traffic counts stay marked as placeholders until a person says they
    came from counts.
"""
from __future__ import annotations

import copy
import json
import re
import urllib.error
import urllib.request
from typing import Any, Callable, Optional

from pydantic import ValidationError

from .city import SAFETY_KEYS, CityPack, load_city, save_city

ANTHROPIC_URL = "https://api.anthropic.com/v1/messages"
DEFAULT_MODEL = "claude-sonnet-5-5"

# Top-level fields an assistant patch may touch.
ALLOWED = {"name", "country", "authority", "timezone", "drive_side", "bounds",
           "center", "traffic", "safety", "controllers", "demo_paths", "notes"}
NEVER = {"people": "the list of who may author and approve is typed by the "
                   "operator, not suggested by an assistant"}
TRAFFIC_LOCKED = {"placeholder"}


# ---------------------------------------------------------------- status
def checklist(c: CityPack) -> list[dict]:
    """One row per input an operator has to supply."""
    rows: list[dict] = []

    def row(id_, title, state, why, how):
        rows.append({"id": id_, "title": title, "state": state,
                     "why": why, "how": how})

    row("basics", "City basics", "ok",
        "Sets the map view, drive side and clock for this deployment.",
        "Edit name, bounds, timezone and drive side.")
    roads, sigs = c.path(c.data.roads), c.path(c.data.signals)
    row("roads", "Road map",
        "ok" if roads.is_file() else "missing",
        "Corridors are routed over it. Without it nothing can be drawn.",
        "Run tools/new_city.py with an OSM graph export (see the operator guide).")
    if not sigs.is_file():
        row("signals", "Signal inventory", "missing",
            "The list of signalised junctions a corridor can include.",
            "Run tools/new_city.py with a signals file.")
    elif c.data.signals_source == "osm":
        row("signals", "Signal inventory", "placeholder",
            "OpenStreetMap misses some signals and has a few that no longer "
            "exist. A corridor built on it can skip a real junction.",
            "Replace it with the traffic authority's inventory and set "
            "signals_source to authority.")
    else:
        row("signals", "Signal inventory", "ok",
            "Taken from the authority's inventory.", "")
    uncon = sorted(k for k, v in c.safety.items() if not v.confirmed)
    if uncon:
        row("safety", "Safety limits", "placeholder",
            "These bound every plan and every hold. Shipped defaults are not "
            f"your authority's rules. Unconfirmed: {', '.join(uncon)}.",
            "Enter the values from your authority's rules, cite the source, "
            "then have a named person confirm each one.")
    else:
        row("safety", "Safety limits", "ok",
            "All limits confirmed by a named person.", "")
    if c.traffic.placeholder:
        row("traffic", "Traffic counts", "placeholder",
            "Time saved and time lost in the preview scale with these. "
            "The shipped numbers are invented.",
            "Enter counts by time of day for main road and side streets, "
            "then confirm the source.")
    else:
        row("traffic", "Traffic counts", "ok", f"Source: {c.traffic.source}.", "")
    ad = c.controllers.adapter
    row("controllers", "Controller connection",
        "placeholder" if ad == "mock" else "ok",
        "Publishing a corridor only reaches real signals through an adapter. "
        "The mock adapter reaches nothing.",
        "Write or configure an adapter for your controller make (see the guide).")
    n_a, n_p = len(c.people.authors), len(c.people.approvers)
    row("people", "People who may draft and approve",
        "ok" if n_a and n_p else "missing",
        "Approver must differ from author. The console does not check "
        "accounts yet, so this list is only a record until you add sign-in.",
        "Type the names. Not filled in by an assistant.")
    row("demo", "Demo or starting routes",
        "ok" if c.demo_paths else "placeholder",
        "Optional. Pre-built corridors so operators have something to open.",
        "Add start and end points inside the city bounds.")
    return rows


def summary_counts(rows: list[dict]) -> dict:
    out = {"ok": 0, "placeholder": 0, "missing": 0}
    for r in rows:
        out[r["state"]] += 1
    return out


# ---------------------------------------------------------------- prompt
SYSTEM = """You help an operator configure a traffic-signal control plane for one city.
You work from the current city.json the operator shows you.

Rules you must follow:
- Explain in plain language what each change means for traffic and why it matters.
- Reply with a short explanation, then ONE json code block holding a JSON merge
  patch (RFC 7386) against city.json. Change only what the operator asked.
- You may change: name, country, authority, timezone, drive_side, bounds, center,
  traffic, safety, controllers, demo_paths, notes.
- Never write the people list. Never set safety.*.confirmed or traffic.placeholder.
- For a safety limit, give a value and say where the rule comes from. If you do
  not know the authority's rule, say so and leave the value alone. A guess is
  worse than a gap, because these limits bound what the system may do to real
  junctions.
- Do not invent traffic counts. If the operator has none, say they are needed.
- Coordinates must be decimal degrees (lat, lon) inside bounds."""


def build_user_prompt(c: CityPack, question: str) -> str:
    cfg = c.model_dump(mode="json")
    cfg.pop("root", None)
    return (f"Current city.json:\n```json\n{json.dumps(cfg, indent=2)}\n```\n\n"
            f"Operator's request:\n{question.strip()}\n")


def paste_prompt(c: CityPack, question: str) -> str:
    """The same prompt as one block, for pasting into any Claude chat."""
    return SYSTEM + "\n\n" + build_user_prompt(c, question)


_BLOCK = re.compile(r"```(?:json)?\s*(\{.*?\})\s*```", re.S)


def extract_patch(text: str) -> Optional[dict]:
    """First JSON object in the text, from a fenced block or bare."""
    text = text.strip()
    m = _BLOCK.search(text)
    cand = m.group(1) if m else text
    try:
        obj = json.loads(cand)
    except ValueError:
        if m:
            return None
        a, b = text.find("{"), text.rfind("}")
        if a < 0 or b <= a:
            return None
        try:
            obj = json.loads(text[a:b + 1])
        except ValueError:
            return None
    return obj if isinstance(obj, dict) else None


# ---------------------------------------------------------------- merge
def _merge(base: Any, patch: Any) -> Any:
    if not isinstance(patch, dict):
        return copy.deepcopy(patch)
    out = dict(base) if isinstance(base, dict) else {}
    for k, v in patch.items():
        if v is None:
            out.pop(k, None)
        else:
            out[k] = _merge(out.get(k), v)
    return out


def _diff(a: Any, b: Any, path: str = "") -> list[dict]:
    if isinstance(a, dict) and isinstance(b, dict):
        out = []
        for k in sorted(set(a) | set(b)):
            out += _diff(a.get(k), b.get(k), f"{path}.{k}" if path else k)
        return out
    return [] if a == b else [{"path": path, "old": a, "new": b}]


def dry_run(c: CityPack, patch: dict, from_assistant: bool = True) -> dict:
    """Validate a patch without writing. Returns {ok, errors, notes, diff, result}."""
    errors: list[str] = []
    notes: list[str] = []
    patch = copy.deepcopy(patch)
    if from_assistant:
        for k in list(patch):
            if k in NEVER:
                errors.append(f"'{k}' refused: {NEVER[k]}.")
                patch.pop(k)
            elif k not in ALLOWED:
                errors.append(f"'{k}' refused: not a field an assistant may change.")
                patch.pop(k)
        tr = patch.get("traffic")
        if isinstance(tr, dict):
            for k in TRAFFIC_LOCKED & set(tr):
                notes.append(f"traffic.{k} ignored: only a person confirms "
                             "that counts are real.")
                tr.pop(k)
            if tr and c.traffic.placeholder:
                tr["source"] = (tr.get("source") or "suggested by assistant, "
                                "not from counts")
        sf = patch.get("safety")
        if isinstance(sf, dict):
            for k in list(sf):
                if k not in SAFETY_KEYS:
                    errors.append(f"safety.{k} refused: unknown limit.")
                    sf.pop(k)
                    continue
                v = sf[k]
                if isinstance(v, (int, float)):
                    v = {"value": v}
                if not isinstance(v, dict):
                    errors.append(f"safety.{k} refused: expected a number.")
                    sf.pop(k)
                    continue
                v.pop("confirmed", None)
                v.pop("confirmed_by", None)
                v["confirmed"] = False
                v["confirmed_by"] = ""
                v.setdefault("source", "suggested by assistant, not yet checked")
                sf[k] = v
                notes.append(f"safety.{k} saved as unconfirmed. A named person "
                             "must confirm it against the authority's rule.")
    base = c.model_dump(mode="json")
    base.pop("root", None)
    merged = _merge(base, patch)
    result = None
    try:
        new = CityPack.model_validate(merged)
        result = new
    except ValidationError as e:
        for err in e.errors():
            loc = ".".join(str(x) for x in err["loc"])
            errors.append(f"{loc}: {err['msg']}")
    except ValueError as e:
        errors.append(str(e))
    diff = _diff(base, merged)
    return {"ok": not errors and result is not None and bool(diff),
            "errors": errors, "notes": notes, "diff": diff,
            "empty": not diff, "_result": result}


def public(d: dict) -> dict:
    return {k: v for k, v in d.items() if not k.startswith("_")}


# ---------------------------------------------------------------- apply
def apply_patch(c: CityPack, patch: dict, actor: str, audit,
                from_assistant: bool = True) -> dict:
    actor = (actor or "").strip()
    if not actor:
        raise ValueError("Type your name before applying a change.")
    d = dry_run(c, patch, from_assistant)
    if d["errors"] or d["_result"] is None:
        raise ValueError("; ".join(d["errors"]) or "Patch is not valid.")
    if d["empty"]:
        raise ValueError("That patch changes nothing.")
    new = d["_result"]
    new.root = c.root
    save_city(new)
    audit.write("city.config.changed", actor=actor, city=c.id,
                source="assistant" if from_assistant else "operator",
                changes=[{"path": x["path"], "old": x["old"], "new": x["new"]}
                         for x in d["diff"]][:60])
    return {"applied": len(d["diff"]), "restart_needed": True,
            "notes": d["notes"]}


def confirm(c: CityPack, key: str, actor: str, source: str, audit) -> dict:
    """A named person stands behind a value. Never called from assistant text."""
    actor, source = (actor or "").strip(), (source or "").strip()
    if not actor:
        raise ValueError("Type your name to confirm.")
    if len(source) < 6:
        raise ValueError("Say where the value comes from (a rule, circular or "
                         "count survey), so the record shows what it rests on.")
    raw = c.model_dump(mode="json")
    raw.pop("root", None)
    if key == "traffic":
        raw["traffic"]["placeholder"] = False
        raw["traffic"]["source"] = source
    elif key in SAFETY_KEYS:
        raw["safety"][key].update(confirmed=True, confirmed_by=actor,
                                  source=source)
    else:
        raise ValueError(f"Nothing to confirm for '{key}'.")
    new = CityPack.model_validate(raw)
    new.root = c.root
    save_city(new)
    audit.write("city.config.confirmed", actor=actor, city=c.id, key=key,
                source=source)
    return {"confirmed": key, "restart_needed": True}


def set_people(c: CityPack, authors: list[str], approvers: list[str],
               actor: str, audit) -> dict:
    actor = (actor or "").strip()
    if not actor:
        raise ValueError("Type your name before changing the people list.")
    clean = lambda xs: sorted({x.strip() for x in xs if x and x.strip()},
                              key=str.casefold)
    raw = c.model_dump(mode="json")
    raw.pop("root", None)
    raw["people"] = {"authors": clean(authors), "approvers": clean(approvers)}
    new = CityPack.model_validate(raw)
    new.root = c.root
    save_city(new)
    audit.write("city.people.changed", actor=actor, city=c.id,
                authors=new.people.authors, approvers=new.people.approvers)
    return {"saved": True, "restart_needed": True}


# ---------------------------------------------------------------- claude
def call_claude(api_key: str, model: str, system: str, user: str,
                post: Optional[Callable[[dict, dict], dict]] = None,
                timeout: float = 90.0) -> str:
    """One request to the Anthropic Messages API with the operator's own key.

    The key is used for this request only: never stored, logged or echoed.
    `post(headers, body) -> response json` can be injected for tests.
    """
    key = (api_key or "").strip()
    if not key:
        raise ValueError("No API key given.")
    headers = {"x-api-key": key, "anthropic-version": "2023-06-01",
               "content-type": "application/json"}
    body = {"model": model or DEFAULT_MODEL, "max_tokens": 2000,
            "system": system,
            "messages": [{"role": "user", "content": user}]}
    if post is None:
        def post(h, b):
            req = urllib.request.Request(ANTHROPIC_URL,
                                         data=json.dumps(b).encode(), headers=h)
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    return json.loads(r.read().decode())
            except urllib.error.HTTPError as e:
                msg = ""
                try:
                    msg = json.loads(e.read().decode()).get("error", {}).get("message", "")
                except Exception:
                    pass
                if e.code in (401, 403):
                    raise ValueError("The API key was refused. Check it and try again.")
                raise ValueError(f"Claude returned an error ({e.code}). {msg}".strip())
            except (urllib.error.URLError, TimeoutError) as e:
                raise ValueError("Could not reach the Claude API from this "
                                 f"server ({getattr(e, 'reason', e)}). Use the "
                                 "copy-and-paste route instead.")
    resp = post(headers, body)
    parts = [b.get("text", "") for b in resp.get("content", [])
             if b.get("type") == "text"]
    text = "".join(parts).strip()
    if not text:
        raise ValueError("Claude sent back an empty reply.")
    return text


def ask(c: CityPack, question: str, api_key: str, model: str = DEFAULT_MODEL,
        post: Optional[Callable] = None) -> dict:
    text = call_claude(api_key, model, SYSTEM, build_user_prompt(c, question), post)
    return reply_to_proposal(c, text)


def reply_to_proposal(c: CityPack, text: str) -> dict:
    patch = extract_patch(text)
    out = {"reply": text, "patch": patch}
    if patch is None:
        out["check"] = {"ok": False, "errors": ["No JSON patch found in the "
                        "reply. Ask it for the change as a json block."],
                        "notes": [], "diff": []}
    else:
        out["check"] = public(dry_run(c, patch))
    return out
