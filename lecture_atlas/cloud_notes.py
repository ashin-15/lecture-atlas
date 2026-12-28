"""Study notes in two cloud requests: consent preview, cost cap, checks on both replies, and saving.

The first request turns the transcript into a list of topics, times and claims. The app checks that list, then the
second request writes the notes from it. Both go to the one selected account and model. Nothing here hears audio,
generates locally or switches providers.
"""

from __future__ import annotations

import json
import re
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path

from .latex import clean_latex, plain_text, same_formula_key, states_relation, text_runs
from .mapper import (
    _QUESTION_START_RE,
    _validate_reconstructions,
    _validate_span,
    destination_notes,
    send_approved_text,
    validate_concept_map,
)
from .providers import (
    ChatGPTAuthConfig,
    check_cap,
    claude_rates,
    estimate_cost,
)
from .reconstruction import RECONSTRUCTION_LABEL
from .redaction import (
    NOTES_MODE,
    TOPICS_HEADING,
    RedactedPreview,
    RedactionOptions,
    SelectedPhoto,
    build_preview,
    redact_text,
    verify_consent_digest,
)

NOTES_LABEL = "Cloud notes · transcript only"
NOTES_PROVIDERS = ("claude_code", "chatgpt_plan", "codex", "claude_api")
PHOTO_PROVIDERS = ("claude_code", "codex")
DOCUMENT_VERSION = 3
MAX_OUTGOING_CHARS = 600_000
# The second request's length is unknown until the first reply, so this ceiling is what the cost shown before consent assumes.
MAX_TOPIC_LIST_BYTES = 120_000

MAX_RUN_CHARS = 4000
MAX_LIST_ITEMS = 60
MAX_TOPICS = 60
# A related topic is added by the model, not taught in the lecture, so a few essential ones must not crowd out the lecture.
MAX_RELATED = 3
MAX_CLAIMS = 120
MAX_BLOCKS = 40
MAX_TABLE_COLS = 8
MAX_TABLE_ROWS = 40
MAX_MAP_NODES = 60
ORIGINS = ("lecture", "standard", "uncertain", "photo")
CLAIM_KINDS = {
    "definition", "formula", "step", "example", "statement", "condition", "caveat", "exam_hint", "opinion", "announcement", "gap",
}
REMARK_KINDS = ("exam_hint", "opinion", "announcement")
_NARRATION = re.compile(
    r"\b(?:the|this|our|your)\s+(?:lecturer|professor|instructor|teacher|speaker|transcript|recording)\b"
    r"|\b(?:he|she|they)\s+(?:says?|said|mentions?|mentioned|explains?|explained)\b",
    re.IGNORECASE,
)
_SENTENCE_END = re.compile(r"(?<!\be\.g)(?<!\bi\.e)(?<!\bvs)(?<!\bcf)[.!?]\s+(?=[A-Z])")


@dataclass(frozen=True)
class FirstReply:
    """A checked topic list whose notes are not saved yet. It stays in memory only."""

    approval: str
    # A custom term the transcript lacks leaves the digest alone, yet the list still has to be checked against it.
    options: RedactionOptions
    topic_list: dict
    usage: list[dict]


def held_reply(kept: dict[int, FirstReply], preview: RedactedPreview, options: RedactionOptions) -> FirstReply | None:
    """The first reply a retry of exactly this approval can reuse, so only the second request is sent."""
    reply = kept.get(preview.lecture_id)
    return reply if reply and reply.approval == preview.sha256 and reply.options == options else None


def follow_up_bytes(preview: RedactedPreview) -> int:
    """The most the second request can send."""
    return len(preview.follow_up_instructions.encode("utf-8")) + len(TOPICS_HEADING) + 4 + MAX_TOPIC_LIST_BYTES


def notes_estimate(preview: RedactedPreview, provider: str, model: str) -> dict:
    return estimate_cost(provider, model, preview.outgoing_text, follow_up_bytes=follow_up_bytes(preview))


def prepare_cloud_notes_preview(
    library,
    lecture_id: int,
    redaction_options: dict | None = None,
    *,
    account_id: str = "",
    provider: str = "",
    model: str = "",
    include_reconstruction: bool = False,
    max_cost_usd: object = None,
    photo_ids: list[str] | tuple[str, ...] | None = None,
) -> RedactedPreview:
    """Build both requests as far as they are known, bound to destination, with the estimate for the two shown before consent."""
    lecture = library.get_lecture(lecture_id)
    if not lecture:
        raise ValueError("Lecture not found.")
    selected = library.selected_photos(lecture_id, photo_ids) if photo_ids else []
    if selected and provider and provider not in PHOTO_PROVIDERS:
        raise ValueError("This account sends transcript text only and cannot include note photos.")
    passages = library.passages(lecture_id)
    options = RedactionOptions.from_dict(redaction_options)
    draft = build_preview(
        lecture,
        passages,
        options,
        account_id=account_id,
        provider=provider,
        model=model,
        mode=NOTES_MODE,
        include_reconstruction=include_reconstruction,
        photos=selected,
    )
    cost_line, retention_note = destination_notes(
        provider,
        model,
        draft.outgoing_text,
        max_cost_usd,
        follow_up_bytes=follow_up_bytes(draft),
        photo_count=len(selected),
    )
    return build_preview(
        lecture,
        passages,
        options,
        account_id=account_id,
        provider=provider,
        model=model,
        mode=NOTES_MODE,
        include_reconstruction=include_reconstruction,
        estimated_cost=cost_line,
        retention_note=retention_note,
        photos=selected,
    )


# ---------------------------------------------------------------------------------------------------------------
# Shared checks
# ---------------------------------------------------------------------------------------------------------------


class _Ctx:
    def __init__(self, passages: list[dict], seconds: float | None, sent_photos: tuple[SelectedPhoto, ...] = ()):
        self.passages = passages
        self.seconds = seconds
        self.by_id = {int(p["id"]): p for p in passages}
        self.order = {int(p["id"]): i for i, p in enumerate(passages)}
        self.sent_photos = sent_photos
        self.photo_by_number = {p.number: p for p in sent_photos}
        self.claims: dict[str, dict] = {}
        # Every formula the notes may state again, with where it came from.
        self.formulas: dict[str, dict] = {}
        self.withheld: list[dict] = []
        # Study-note rules a reply broke in ways the app cannot repair. Shown only beside the sources.
        self.shortfalls: list[str] = []
        self.verified_blocks = 0
        self.flagged_blocks = 0

    def withhold(self, what: str, text: str, reason: str) -> None:
        self.withheld.append({"what": what, "text": str(text)[:240], "reason": reason})

    def fell_short(self, message: str) -> None:
        if message not in self.shortfalls:
            self.shortfalls.append(message)


def _text(value: object, limit: int = MAX_RUN_CHARS) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def _items(value: object, limit: int = MAX_LIST_ITEMS) -> list:
    return value[:limit] if isinstance(value, list) else []


def _words(text: str) -> str:
    """Whole word and number tokens plus each symbol, so 'x + y' differs from 'x - y' and '1' is not inside '10'."""
    return " ".join(re.findall(r"[0-9a-z]+|[^\sa-z0-9]", text.lower()))


def _evidence(texts) -> str:
    """Tokenised quotes joined with a separator no spoken wording contains, so a match never spans two quotes."""
    return " ¦ ".join(_words(t) for t in texts)


def _slug(value: object) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]+", "-", str(value).strip()).strip("-") if isinstance(value, (str, int)) else ""


def _title_key(title: str) -> str:
    """Titles compare by their words, so case, spacing and maths dollars do not make a repeat look new."""
    return _words(plain_text(text_runs(title, 200)))


def _time_range(start_id: object, end_id: object, ctx: _Ctx) -> dict | None:
    """Times come from the named passages, never from model-written clocks."""
    ids = []
    for v in (start_id, end_id):
        if not isinstance(v, int) or isinstance(v, bool) or v not in ctx.by_id:
            return None
        ids.append(v)
    if ctx.order[ids[0]] > ctx.order[ids[1]]:
        ids.reverse()
    first, last = ctx.by_id[ids[0]], ctx.by_id[ids[1]]
    start = first.get("start")
    end = last.get("end") if last.get("end") is not None else last.get("start")
    return {
        "start_passage_id": ids[0],
        "end_passage_id": ids[1],
        "start": start,
        "end": end if start is not None else None,
    }


# ---------------------------------------------------------------------------------------------------------------
# First reply: topics, times and claims
# ---------------------------------------------------------------------------------------------------------------


def check_topic_list(
    raw: object,
    passages: list[dict],
    lecture: dict,
    options: RedactionOptions,
    *,
    sent_photos: tuple[SelectedPhoto, ...] = (),
) -> dict:
    """The first reply reduced to what the lecture supports. Ids and times are the app's own.

    A claim whose quotes all fail stays, without sources, so the second pass can still use or correct it, but
    nothing that rests on it can be shown as said in the lecture.
    """
    if not isinstance(raw, dict):
        raise ValueError("The topic list must be a JSON object. The second request was not sent. Existing notes were kept.")
    ctx = _Ctx(passages, lecture.get("seconds"), sent_photos=sent_photos)
    # Question lines are removed whole, line by line; a claim about one is not itself such a line.
    clean_options = replace(options, redact_qa=False)

    def clean(value: object, limit: int = 1200) -> str:
        return redact_text(_text(value, limit), clean_options)[0]

    topics = []
    for entry in _items(raw.get("topics"), MAX_TOPICS):
        title = clean(entry.get("title"), 200) if isinstance(entry, dict) else ""
        rng = _time_range(entry.get("start_passage_id"), entry.get("end_passage_id"), ctx) if title else None
        if rng is None:
            continue
        claims = []
        for claim in _items(entry.get("claims"), MAX_CLAIMS):
            text = clean(claim.get("text")) if isinstance(claim, dict) else ""
            latex = redact_text(clean_latex(claim.get("latex")), clean_options)[0] if isinstance(claim, dict) else ""
            if not text and not latex:
                continue
            sources = []
            for src in _items(claim.get("sources"), 3):
                span, _ = _validate_span(src, ctx.by_id, ctx.order, ctx.seconds, label="Claim source")
                # The model saw only redacted text, so a quote redaction would change is not one it could have read.
                if span["verified"] and redact_text(span["quote"], clean_options)[0] == span["quote"]:
                    sources.append({"passage_id": span["passage_id"], "quote": span["quote"]})
            photo_numbers: list[int] = []
            for num in _items(claim.get("photos"), 20):
                if isinstance(num, int) and not isinstance(num, bool) and num in ctx.photo_by_number and num not in photo_numbers:
                    photo_numbers.append(num)
            kind = str(claim.get("kind", "")).strip().lower()
            entry_claim: dict = {
                "id": "",
                "kind": kind if kind in CLAIM_KINDS else "statement",
                "text": text,
                "latex": latex or None,
                "garbled": bool(claim.get("garbled")),
                "sources": sources,
            }
            if photo_numbers:
                entry_claim["photos"] = photo_numbers
            claims.append(entry_claim)
        if not claims:
            continue
        emphasis = str(entry.get("emphasis", "")).strip().lower()
        topics.append(
            {
                "id": "",
                "title": title,
                "range": rng,
                "summary": clean(entry.get("summary"), 600),
                "emphasis": emphasis if emphasis in ("high", "normal", "brief") else "normal",
                "claims": claims,
            }
        )
    if not topics:
        raise ValueError(
            "The first reply listed no usable topics, so the second request was not sent. Existing notes were kept."
        )
    topics.sort(key=lambda t: ctx.order[t["range"]["start_passage_id"]])
    number = 0
    for i, topic in enumerate(topics, 1):
        topic["id"] = f"t{i}"
        for claim in topic["claims"]:
            number += 1
            claim["id"] = f"c{number}"
    return {"title": clean(raw.get("title"), 200), "main_topic": clean(raw.get("main_topic"), 400), "topics": topics}


def notes_request_text(preview: RedactedPreview, topic_list: dict) -> str:
    """The whole second request: the instructions shown before consent, then the checked list."""
    text = json.dumps(topic_list, ensure_ascii=False, separators=(",", ":"))
    if len(text.encode("utf-8")) > MAX_TOPIC_LIST_BYTES:
        raise ValueError(
            "The topic list from the first reply is too long for the second request, so that was not sent. Existing notes were kept."
        )
    return f"{preview.follow_up_instructions}\n\n{TOPICS_HEADING}\n{text}"


# ---------------------------------------------------------------------------------------------------------------
# Second reply: the notes
# ---------------------------------------------------------------------------------------------------------------


def _origin(raw: dict, ctx: _Ctx) -> tuple[str, list[dict], list[dict]]:
    """(origin, verified lecture sources, verified photo sources). A photo origin never gets transcript times."""
    sources, seen = [], set()
    photo_sources, seen_photos = [], set()
    for cid in _items(raw.get("claims"), MAX_CLAIMS):
        claim = ctx.claims.get(str(cid).strip(), {})
        for src in claim.get("sources", []):
            key = (src["passage_id"], src["quote"])
            if key in seen:
                continue
            seen.add(key)
            passage = ctx.by_id[src["passage_id"]]
            sources.append({**src, "start": passage.get("start"), "end": passage.get("end"), "verified": True})
        for num in claim.get("photos", []):
            if isinstance(num, int) and not isinstance(num, bool) and num in ctx.photo_by_number and num not in seen_photos:
                seen_photos.add(num)
                photo = ctx.photo_by_number[num]
                photo_sources.append({"number": num, "id": photo.photo_id})
    origin = str(raw.get("origin", "")).strip().lower()
    if origin not in ORIGINS:
        ctx.fell_short("A block came without an origin and is shown as added.")
        origin = "standard"
    if origin == "photo":
        if not photo_sources:
            ctx.fell_short("A block marked as from a photo cited no sent photo and is shown as added.")
            origin = "standard"
        else:
            # Material labelled as from a photo never carries lecture timestamps or counts as lecture evidence.
            sources = []
    return origin, sources, photo_sources


def _is_spoken(latex: str, spoken: object, sources: list[dict], ctx: _Ctx) -> bool:
    """The transcript spells equations in words: those words must sit inside a cited quote, or the formula repeat a matched one."""
    known = ctx.formulas.get(same_formula_key(latex))
    if known and known["origin"] == "lecture" and known["matched"]:
        return True
    words = _words(_text(spoken))
    return bool(words and f" {words} " in f" {_evidence(s['quote'] for s in sources)} ")


def _remember(latex: str, origin: str, matched: bool, ctx: _Ctx) -> None:
    ctx.formulas.setdefault(same_formula_key(latex), {"origin": origin, "matched": matched})


def _learn_heard(topic: dict, ctx: _Ctx) -> None:
    """Record every formula the lecture's words support before any topic is checked, so an earlier topic may repeat a later one."""
    for block in (topic.get("main_formula"), *_items(topic.get("meaning"), MAX_BLOCKS), *_items(topic.get("working"), MAX_BLOCKS)):
        if not isinstance(block, dict):
            continue
        origin, sources, _ = _origin(block, ctx)
        for part in (block, *_items(block.get("steps"))):
            latex = clean_latex(part.get("latex")) if isinstance(part, dict) else ""
            if latex and str(part.get("origin") or origin).strip().lower() == "lecture" and _is_spoken(latex, part.get("spoken"), sources, ctx):
                _remember(latex, "lecture", True, ctx)


def _runs(raw: object, ctx: _Ctx, origin: str = "standard", *, limit: int = MAX_RUN_CHARS, may_narrate: bool = False) -> list:
    """Text runs. In lecture text, an inline equation nobody was heard saying is marked rather than passed off as spoken."""
    runs = text_runs(raw, limit)
    if not may_narrate and any(isinstance(r, str) and _NARRATION.search(r) for r in runs):
        ctx.fell_short("Some sentences describe the lecturer instead of the subject.")
    if origin == "lecture":
        for run in runs:
            if isinstance(run, dict) and states_relation(run["math"]["latex"]) and not _is_spoken(run["math"]["latex"], "", [], ctx):
                run["math"]["matched"] = False
    return runs


def _formula(raw: object, ctx: _Ctx, *, default_name: str = "") -> dict | None:
    if not isinstance(raw, dict):
        return None
    latex = clean_latex(raw.get("latex"))
    if not latex:
        if raw.get("latex"):
            ctx.withhold("formula", str(raw.get("latex")), "too long to draw")
        return None
    origin, sources, photo_sources = _origin(raw, ctx)
    matched = False if origin == "photo" else (origin != "lecture" or _is_spoken(latex, raw.get("spoken"), sources, ctx))
    if origin != "photo":
        _remember(latex, origin, matched, ctx)
    out = {
        "type": "formula",
        "name": _runs(raw.get("name"), ctx, limit=200) or ([default_name] if default_name else []),
        "latex": latex,
        "conditions": _runs(raw.get("conditions"), ctx, limit=400),
        "key_result": bool(raw.get("key_result")) and matched and origin not in ("uncertain", "photo"),
        "origin": origin,
        "matched": matched,
        "sources": sources,
    }
    if photo_sources:
        out["photo_sources"] = photo_sources
    return out


def _working(raw: dict, kind: str, ctx: _Ctx) -> dict | None:
    origin, sources, photo_sources = _origin(raw, ctx)
    title = _runs(raw.get("title"), ctx, limit=200)
    if kind == "example" and origin == "lecture" and not sources:
        ctx.withhold("example", plain_text(title), "marked as the lecture's own, but no lecture quote backs it")
        return None
    steps = []
    for raw_step in _items(raw.get("steps")):
        if not isinstance(raw_step, dict):
            continue
        step_origin = str(raw_step.get("origin") or origin).strip().lower()
        step_origin = step_origin if step_origin in ORIGINS else origin
        if step_origin == "photo" and not photo_sources:
            step_origin = "standard"
        latex = clean_latex(raw_step.get("latex"))
        why = _runs(raw_step.get("why"), ctx, step_origin, limit=600)
        if not latex and not why:
            continue
        matched = (
            False
            if step_origin == "photo"
            else (step_origin != "lecture" or not latex or _is_spoken(latex, raw_step.get("spoken"), sources, ctx))
        )
        if latex and step_origin != "photo":
            _remember(latex, step_origin, matched, ctx)
        if latex and not why:
            ctx.fell_short("A derivation step has no line explaining it.")
        steps.append({"why": why, "latex": latex, "origin": step_origin, "matched": matched})
    if not steps:
        return None
    if not any(s["latex"] for s in steps):
        ctx.fell_short("A derivation or example shows no equation.")
    last = steps[-1]
    out = {
        "type": kind,
        "title": title,
        "setup": _runs(raw.get("setup"), ctx, origin, limit=1200),
        "steps": steps,
        "key_result": bool(raw.get("key_result")) and bool(last["latex"]) and last["matched"] and last["origin"] not in ("uncertain", "photo"),
        "origin": origin,
        "matched": False if origin == "photo" else (origin != "lecture" or bool(sources)),
        "sources": sources,
    }
    if photo_sources:
        out["photo_sources"] = photo_sources
    return out


def _block(raw: object, ctx: _Ctx) -> dict | None:
    if not isinstance(raw, dict):
        return None
    btype = str(raw.get("type", "")).strip().lower()
    if btype == "formula":
        return _formula(raw, ctx)
    if btype in ("derivation", "example"):
        return _working(raw, btype, ctx)
    origin, sources, photo_sources = _origin(raw, ctx)
    block: dict = {
        "type": btype,
        "origin": origin,
        "matched": False if origin == "photo" else (origin != "lecture" or bool(sources)),
        "sources": sources,
    }
    if photo_sources:
        block["photo_sources"] = photo_sources
    if btype == "remark":
        text = _runs(raw.get("text"), ctx, may_narrate=True)
        if not text:
            return None
        if origin != "lecture" or not sources:
            ctx.withhold("remark", plain_text(text), "no lecture quote backs it")
            return None
        kind = str(raw.get("kind", "")).strip().lower()
        return {**block, "kind": kind if kind in REMARK_KINDS else "announcement", "text": text}
    if btype == "paragraph":
        text = _runs(raw.get("text"), ctx, origin)
        return {**block, "text": text} if text else None
    if btype in ("bullets", "numbered"):
        items = [r for r in (_runs(i, ctx, origin) for i in _items(raw.get("items"))) if r]
        return {**block, "title": _runs(raw.get("title"), ctx, limit=200), "items": items} if items else None
    if btype == "table":
        headers = [_runs(h, ctx, origin) for h in _items(raw.get("headers"), MAX_TABLE_COLS)]
        rows = []
        for row in _items(raw.get("rows"), MAX_TABLE_ROWS):
            cells = [_runs(c, ctx, origin) for c in _items(row, len(headers))]
            if cells:
                rows.append(cells + [[] for _ in range(len(headers) - len(cells))])
        return {**block, "headers": headers, "rows": rows} if rows and any(headers) else None
    return None


def _first_sentence(text: str) -> tuple[str, str]:
    """(first sentence, the rest). A sentence end inside a formula does not count."""
    masked = re.sub(r"\$[^$]*\$", lambda m: "x" * len(m[0]), text)
    match = _SENTENCE_END.search(masked)
    return (text[:match.start() + 1], text[match.end():]) if match else (text, "")


def _count(block: dict, ctx: _Ctx) -> None:
    if block["origin"] == "photo":
        return
    if block["matched"] and block["origin"] != "uncertain":
        ctx.verified_blocks += 1
    else:
        ctx.flagged_blocks += 1


def _topic(raw: dict, listed: dict, ctx: _Ctx, *, related: bool = False) -> dict | None:
    """One topic in the fixed order: idea, main formula, meaning, working, principle, remarks.

    A related topic is not asked for a derivation or a principle, so neither is reported as missing.
    """
    title = plain_text(text_runs(listed["title"], 200))
    idea_raw = raw.get("idea") if isinstance(raw.get("idea"), dict) else {}
    first, rest = _first_sentence(_text(idea_raw.get("text")))
    main = _formula(raw.get("main_formula"), ctx, default_name=title)
    working = [b for b in (_block(b, ctx) for b in _items(raw.get("working"), MAX_BLOCKS)) if b]
    meaning = [b for b in (_block(b, ctx) for b in _items(raw.get("meaning"), MAX_BLOCKS)) if b]
    remarks = [b for b in (_block(b, ctx) for b in _items(raw.get("remarks"), MAX_BLOCKS)) if b]

    idea = None
    if first:
        origin, sources, photo_sources = _origin(idea_raw, ctx)
        idea = {
            "text": _runs(first, ctx, origin),
            "origin": origin,
            "matched": False if origin == "photo" else (origin != "lecture" or bool(sources)),
            "sources": sources,
        }
        if photo_sources:
            idea["photo_sources"] = photo_sources
        if rest:
            meaning.insert(0, {"type": "paragraph", **idea, "text": _runs(rest, ctx, origin)})
    else:
        ctx.fell_short(f"\"{title}\" has no one-sentence idea.")
    if not related and not any(b["type"] in ("derivation", "example") for b in working):
        ctx.fell_short(f"\"{title}\" has neither a derivation nor an example.")

    principle = None
    principle_raw = raw.get("principle") if isinstance(raw.get("principle"), dict) else {}
    name, why = _runs(principle_raw.get("name"), ctx, limit=200), _runs(principle_raw.get("why"), ctx, limit=1200)
    if name and why:
        origin, sources, photo_sources = _origin(principle_raw, ctx)
        principle = {
            "name": name,
            "why": why,
            "origin": origin,
            "matched": False if origin == "photo" else (origin != "lecture" or bool(sources)),
            "sources": sources,
        }
        if photo_sources:
            principle["photo_sources"] = photo_sources
    elif not related:
        ctx.fell_short(f"\"{title}\" does not name a principle and say why it matters.")

    blocks = [b for b in (main, *meaning, *working, *remarks) if b]
    if not blocks and idea is None:
        return None
    boxed: set[str] = set()
    for block in blocks:
        if block.get("key_result"):
            key = same_formula_key(block["latex"] if block["type"] == "formula" else block["steps"][-1]["latex"])
            # The same result closing its own derivation is boxed once.
            block["key_result"] = key not in boxed
            boxed.add(key)
    for block in (*blocks, *(x for x in (idea, principle) if x)):
        _count(block, ctx)
    return {
        "id": listed["id"],
        "title": title,
        "title_runs": text_runs(listed["title"], 200),
        "range": listed["range"],
        "emphasis": listed["emphasis"],
        "idea": idea,
        "main_formula": main,
        "meaning": meaning,
        "working": working,
        "principle": principle,
        "remarks": remarks,
    }


def _as_added(value: object) -> object:
    """A related topic was not taught in the lecture, whatever the reply says: no origin of lecture, claim or spoken words."""
    if isinstance(value, list):
        return [_as_added(v) for v in value]
    if not isinstance(value, dict):
        return value
    out = {key: _as_added(v) for key, v in value.items() if key not in ("claims", "spoken")}
    # A step with no origin of its own keeps its block's, so only a stated one is replaced.
    if out.get("origin"):
        out["origin"] = "uncertain" if str(out["origin"]).strip().lower() == "uncertain" else "standard"
    return out


def _related_topics(raw: object, listed: list[dict], topics: list[dict], ctx: _Ctx) -> tuple[list[dict], dict[str, str]]:
    """(related topics kept, the reply's related ids mapped to the app's). A dropped one maps to no topic."""
    listed_ids = {t["id"] for t in listed}
    titles = {_title_key(t["title"]) for t in listed}
    kept: list[dict] = []
    renamed: dict[str, str] = {}
    for entry in _items(raw):
        if not isinstance(entry, dict):
            continue
        given, title = _slug(entry.get("id")), _text(entry.get("title"), 200)
        if given in listed_ids:
            given = ""
        elif given:
            renamed.setdefault(given, "")
        wanted = {_slug(i) for i in _items(entry.get("needed_for"))}
        needed_for = [t["id"] for t in topics if t["id"] in wanted]
        topic = None
        if not title:
            reason = "it has no title"
        elif _title_key(title) in titles:
            reason = "it repeats a topic already in the notes"
        elif not needed_for:
            reason = "it names no topic in these notes that needs it"
        elif len(kept) == MAX_RELATED:
            reason = f"only {MAX_RELATED} related topics are kept"
        else:
            own = {"id": f"r{len(kept) + 1}", "title": title, "range": None, "emphasis": "normal"}
            topic = _topic(_as_added(entry), own, ctx, related=True)
            reason = "it explains nothing"
        if topic is None:
            ctx.withhold("related topic", title, reason)
            continue
        titles.add(_title_key(title))
        if given:
            renamed[given] = topic["id"]
        kept.append({**topic, "needed_for": needed_for})
    return kept, renamed


def _before_first_use(topics: list[dict], related: list[dict]) -> list[dict]:
    """Each related topic sits just before the first topic that needs it."""
    out: list[dict] = []
    for topic in topics:
        out.extend(r for r in related if r["needed_for"][0] == topic["id"])
        out.append(topic)
    return out


def _formula_sheet(topics: list[dict]) -> list[dict]:
    """Main formulas and key results, collected by the app so the sheet can never disagree with the notes."""
    out, seen = [], set()
    for topic in topics:
        for block in (topic["main_formula"], *topic["meaning"], *topic["working"]):
            if block is None or not (block is topic["main_formula"] or block.get("key_result")):
                continue
            last = block if block["type"] == "formula" else {**block["steps"][-1], "sources": block["sources"]}
            key = same_formula_key(last["latex"]) if last.get("latex") else ""
            if not key or key in seen or not last["matched"] or last["origin"] == "uncertain":
                continue
            seen.add(key)
            out.append(
                {
                    "id": f"formula-{len(out) + 1}",
                    "name": block.get("name") or block.get("title") or topic["title_runs"],
                    "conditions": block.get("conditions") or [],
                    "topic_id": topic["id"],
                    "latex": last["latex"],
                    "origin": last["origin"],
                    "sources": last["sources"],
                }
            )
    return out


def _checklist(raw: object, ctx: _Ctx, topic_ids: list[str], renamed: dict[str, str]) -> list[dict]:
    out: list[dict] = []
    for entry in _items(raw):
        text = _text(entry.get("text"), 400) if isinstance(entry, dict) else ""
        if not text or text.endswith("?") or _QUESTION_START_RE.match(text) or RECONSTRUCTION_LABEL.lower() in text.lower():
            continue
        cid = _slug(entry.get("id"))
        if not cid or any(c["id"] == cid for c in out):
            cid = f"check-{len(out) + 1}"
        topic = _slug(entry.get("topic_id"))
        topic = renamed.get(topic, topic)
        out.append({"id": cid, "text": _runs(text, ctx), "topic_id": topic if topic in topic_ids else ""})
    return out


def _concept_map(raw: object, central_raw: object, ctx: _Ctx, topics: list[dict], renamed: dict[str, str]) -> dict:
    """Ideas and what each depends on. Rows come from the links, so lecture order cannot leak in through the reply's order.

    Every related topic gets a node linked to each topic that needs it, whether or not the reply drew them.
    """
    raw = raw if isinstance(raw, dict) else {}
    topic_ids = {t["id"] for t in topics}
    nodes: list[dict] = []
    ids: dict[str, dict] = {}

    def add(node_id: str, title: str, latex: str, topic_id: str) -> dict:
        while not node_id or node_id in ids:
            node_id = f"{node_id or 'idea'}x"
        known = ctx.formulas.get(same_formula_key(latex)) if latex else None
        node = {
            "id": node_id,
            "title": plain_text(text_runs(title, 160)),
            "title_runs": text_runs(title, 160),
            "latex": latex,
            "topic_id": topic_id if topic_id in topic_ids else "",
            "origin": "lecture" if known and known["origin"] == "lecture" and known["matched"] else "standard",
            "central": False,
            "level": 0,
        }
        ids[node_id] = node
        nodes.append(node)
        return node

    for entry in _items(raw.get("nodes"), MAX_MAP_NODES):
        title = _text(entry.get("title"), 160) if isinstance(entry, dict) else ""
        if title:
            topic_id = _slug(entry.get("topic_id"))
            add(_slug(entry.get("id")), title, clean_latex(entry.get("latex")), renamed.get(topic_id, topic_id))
    if not nodes:
        return {"nodes": [], "links": []}

    def topic_node(topic: dict) -> dict:
        main = topic["main_formula"]
        return add(topic["id"], topic["title"], main["latex"] if main else "", topic["id"])

    by_id = {t["id"]: t for t in topics}
    reply_links = [e for e in _items(raw.get("links"), MAX_MAP_NODES * 3) if isinstance(e, dict)]
    drawn = {(_slug(e.get("from")), _slug(e.get("to"))) for e in reply_links}
    needed_links: list[dict] = []
    for topic in (t for t in topics if "needed_for" in t):
        mine = [n for n in nodes if n["topic_id"] == topic["id"]]
        if not mine:
            same = next((n for n in nodes if not n["topic_id"] and _title_key(n["title"]) == _title_key(topic["title"])), None)
            mine = [same or topic_node(topic)]
            mine[0]["topic_id"] = topic["id"]
        for node in mine:
            node["origin"] = "standard"
        for needed in topic["needed_for"]:
            theirs = [n for n in nodes if n["topic_id"] == needed] or [topic_node(by_id[needed])]
            if not any((a["id"], b["id"]) in drawn for a in mine for b in theirs):
                needed_links.append({"from": mine[0]["id"], "to": theirs[0]["id"]})

    needs: dict[str, set[str]] = {n["id"]: set() for n in nodes}
    links: list[dict] = []

    def rests_on(node_id: str, other: str) -> bool:
        stack, seen = [node_id], set()
        while stack:
            at = stack.pop()
            if at == other:
                return True
            if at not in seen:
                seen.add(at)
                stack.extend(needs[at])
        return False

    # The app's links go first, so a reply link pointing the other way is the one left out as a circle.
    for entry in (*needed_links, *reply_links):
        start, end = _slug(entry.get("from")), _slug(entry.get("to"))
        if start not in ids or end not in ids or start in needs[end]:
            continue
        if rests_on(start, end):
            ctx.fell_short("The concept map had ideas that depend on each other in a circle; the link closing it was left out.")
            continue
        needs[end].add(start)
        links.append({"from": start, "to": end, "why": _runs(entry.get("why"), ctx, limit=400)})
    if len(links) <= len(needed_links) and len(nodes) > 1:
        ctx.fell_short("The concept map shows no dependencies between its ideas.")

    central = central_raw if isinstance(central_raw, dict) else {}
    latex = clean_latex(central.get("latex"))
    if latex:
        key = same_formula_key(latex)
        # A related topic may restate the central formula, so the lecture's own node is looked for first.
        added = {t["id"] for t in topics if "needed_for" in t}
        ranked = sorted(nodes, key=lambda n: n["topic_id"] in added)
        node = next((n for n in ranked if n["latex"] and same_formula_key(n["latex"]) == key), None)
        if node is None:
            # A node may state the same formula with its condition added or left out; its name still says which it is.
            name = plain_text(text_runs(central.get("name"), 160)).lower()
            node = next((n for n in ranked if n["latex"] and n["title"].lower() == name), None)
        if node is None:
            topic_id = _slug(central.get("topic_id"))
            topic_id = renamed.get(topic_id, topic_id)
            node = add("central-formula", _text(central.get("name"), 160) or "Central formula", latex, topic_id)
            needs[node["id"]] = set()
        node["central"] = True
    else:
        ctx.fell_short("The reply named no central formula for the concept map.")

    levels: dict[str, int] = {}

    def level(node_id: str) -> int:
        if node_id not in levels:
            levels[node_id] = max((level(n) + 1 for n in needs[node_id]), default=0)
        return levels[node_id]

    for node in nodes:
        node["level"] = level(node["id"])
    # An idea sits just above the first one that needs it, which keeps the links short.
    for node in sorted(nodes, key=lambda n: -n["level"]):
        dependents = [ids[link["to"]]["level"] for link in links if link["from"] == node["id"]]
        if dependents:
            node["level"] = min(dependents) - 1
    return {"nodes": nodes, "links": links}


def _uncovered(ranges: list[dict], ctx: _Ctx) -> list[dict]:
    covered = [False] * len(ctx.passages)
    for rng in ranges:
        for i in range(ctx.order[rng["start_passage_id"]], ctx.order[rng["end_passage_id"]] + 1):
            covered[i] = True
    gaps: list[dict] = []
    for i, passage in enumerate(ctx.passages):
        if covered[i]:
            continue
        end = passage.get("end") if passage.get("end") is not None else passage.get("start")
        if i and not covered[i - 1]:
            gaps[-1].update(end_passage_id=int(passage["id"]), end=end)
        else:
            gaps.append(
                {"start_passage_id": int(passage["id"]), "end_passage_id": int(passage["id"]), "start": passage.get("start"), "end": end}
            )
    return gaps


def build_source_note(provider_label: str, model: str, *, photo_count: int = 0) -> str:
    """Stated by the app from how the requests were really sent, never by the model."""
    who = f"{provider_label} ({model})" if model else provider_label
    if photo_count:
        photos_phrase = f"{photo_count} ticked {'photo' if photo_count == 1 else 'photos'}"
        return (
            f"Written by {who} in two steps: topics and claims from the transcript and {photos_phrase} you reviewed, "
            "then notes from that list without sending the photos again. No audio was sent. "
            "Text marked Added is standard knowledge, not something said in the lecture. "
            "Text marked as from your photo never counts as lecture evidence or gets a time."
        )
    return (
        f"Written by {who} in two steps: topics and claims from the transcript you reviewed, then notes from that list. "
        "No audio was sent. Text marked Added is standard knowledge, not something said in the lecture."
    )


def validate_cloud_notes(
    raw: dict,
    topic_list: dict,
    passages: list[dict],
    lecture: dict,
    *,
    provider_label: str = "",
    model: str = "",
    include_reconstruction: bool = False,
    sent_photos: tuple[SelectedPhoto, ...] = (),
) -> tuple[dict, dict]:
    """Check the second reply against the topic list and return (document, concept map data)."""
    if not isinstance(raw, dict):
        raise ValueError("Study notes payload must be a JSON object.")
    seconds = lecture.get("seconds")
    ctx = _Ctx(passages, seconds, sent_photos=sent_photos)
    ctx.claims = {c["id"]: c for t in topic_list["topics"] for c in t["claims"]}

    replies: dict[str, dict] = {}
    for entry in _items(raw.get("topics"), MAX_TOPICS):
        if isinstance(entry, dict):
            replies.setdefault(_slug(entry.get("id")), entry)
    for entry in replies.values():
        _learn_heard(entry, ctx)
    topics = []
    for listed in topic_list["topics"]:
        topic = _topic(replies[listed["id"]], listed, ctx) if listed["id"] in replies else None
        if topic:
            topics.append(topic)
        else:
            ctx.fell_short(f"The notes leave out \"{listed['title']}\", which the first pass found.")
    topic_ids = [t["id"] for t in topics]

    title = plain_text(text_runs(raw.get("title"), 200)) or topic_list["title"]
    if not title:
        raise ValueError("Study notes had no title. Existing notes were kept.")
    overview = _runs(raw.get("overview"), ctx, limit=2000)
    related, renamed = _related_topics(raw.get("related"), topic_list["topics"], topics, ctx)
    in_notes = _before_first_use(topics, related)
    concept_map = _concept_map(raw.get("map"), raw.get("central_formula"), ctx, in_notes, renamed)
    missing = [
        name for name, present in (("topics", topics), ("overview", overview), ("concept map", concept_map["nodes"])) if not present
    ]
    if missing:
        raise ValueError(f"The reply was missing a usable {', '.join(missing)}, so it was not saved. Existing notes were kept.")
    if not any(b.get("key_result") for t in topics for b in (t["main_formula"], *t["meaning"], *t["working"]) if b):
        ctx.fell_short("No formula is marked as a key result.")

    effective_reconstruction = bool(include_reconstruction)
    reconstructions = _validate_reconstructions(
        raw.get("reconstructions", []),
        ctx.by_id,
        ctx.order,
        seconds,
        conflict_pids=set(),
        valid_section_ids=set(topic_ids),
        default_section_id=topic_ids[0],
        include_reconstruction=effective_reconstruction,
    )
    for topic in topics:
        mine = [rec for rec in reconstructions if rec["section_id"] == topic["id"]]
        if mine:
            topic["reconstructions"] = mine

    # The first pass describes what was said, so its summary stands in only for a topic whose notes gave no idea.
    listed_topics = [t for t in topic_list["topics"] if t["id"] in topic_ids]
    ideas = [t["idea"] or {} for t in topics]
    summaries = [idea.get("text") or text_runs(t["summary"], 600) or [t["title"]] for idea, t in zip(ideas, listed_topics, strict=True)]
    concepts = [
        {
            "title": plain_text(text_runs(t["title"], 200)),
            "summary": plain_text(runs),
            "kind": "claim",
            "spans": [] if idea.get("origin") == "photo" else [src for c in t["claims"] for src in c["sources"]][:3],
        }
        for t, runs, idea in zip(listed_topics, summaries, ideas, strict=True)
    ]
    map_data = validate_concept_map({"concepts": concepts}, passages, seconds, reject_empty=False)
    for node, listed, runs, idea in zip(map_data["nodes"], listed_topics, summaries, ideas, strict=True):
        node["title_runs"] = text_runs(listed["title"], 200)
        node["summary_runs"] = runs
        node["origin"] = idea.get("origin", "lecture")
        if idea.get("photo_sources"):
            node["photo_sources"] = idea["photo_sources"]

    label = (
        f"Cloud notes · transcript + {len(sent_photos)} {'photo' if len(sent_photos) == 1 else 'photos'}"
        if sent_photos
        else NOTES_LABEL
    )
    document = {
        "version": DOCUMENT_VERSION,
        "mode": NOTES_MODE,
        "label": label,
        "title": title,
        "course": lecture.get("course", ""),
        "day": lecture.get("day", ""),
        "main_topic": text_runs(topic_list["main_topic"], 400),
        "overview": overview,
        "source_note": build_source_note(provider_label, model, photo_count=len(sent_photos)),
        "timeline_gaps": _uncovered([t["range"] for t in topic_list["topics"]], ctx),
        "map": concept_map,
        "topics": in_notes,
        # The sheet keeps a formula's first copy, so the lecture's topics come before the added ones.
        "formula_sheet": _formula_sheet([*topics, *related]),
        "learning_checklist": _checklist(raw.get("learning_checklist"), ctx, [t["id"] for t in in_notes], renamed),
        "reconstructions": reconstructions,
        "reconstructions_enabled": effective_reconstruction,
        "withheld": ctx.withheld,
        "shortfalls": ctx.shortfalls,
        "verified_items": ctx.verified_blocks,
        "flagged_items": ctx.flagged_blocks,
    }
    if sent_photos:
        document["photos"] = [{"number": p.number, "id": p.photo_id} for p in sent_photos]
    return document, map_data


# ---------------------------------------------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------------------------------------------


def _dispatch(
    vault,
    account,
    preview: RedactedPreview,
    passages: list[dict],
    lecture: dict,
    options: RedactionOptions,
    *,
    max_cost_usd: object,
    chatgpt_config: ChatGPTAuthConfig | None,
    claude_base_url: str | None,
    cancel_event,
    progress_callback,
    kept: dict[int, FirstReply] | None = None,
) -> tuple[dict, dict, str]:
    """Cap check for both requests, then the sends still needed, each checked. Returns (document, map data, model that replied).

    Shared by real notes and the sample test; saves nothing.
    """
    if len(preview.outgoing_text) > MAX_OUTGOING_CHARS:
        raise ValueError(
            f"This lecture is too long to send in one request ({len(preview.outgoing_text):,} characters; "
            f"the limit is {MAX_OUTGOING_CHARS:,})."
        )
    check_cap(account.provider, account.model, preview.outgoing_text, max_cost_usd, follow_up_bytes=follow_up_bytes(preview))
    _check_cancel(cancel_event, "Cancelled before sending. Existing notes were kept.")

    def progress(status: str, message: str) -> None:
        if progress_callback:
            progress_callback({"status": status, "message": message})

    held = held_reply(kept, preview, options) if kept is not None else None
    # The saved spend covers the reused first request too.
    billed: list[dict] = list(held.usage) if held else []

    def send(request: RedactedPreview) -> tuple[dict, str]:
        raw, usage, replied = send_approved_text(
            vault,
            account,
            request,
            require_concepts=False,
            chatgpt_config=chatgpt_config,
            claude_base_url=claude_base_url,
            cancel_event=cancel_event,
        )
        if usage:
            billed.append(usage)
        return raw, replied

    if held:
        topic_list = held.topic_list
        second = replace(preview, outgoing_text=notes_request_text(preview, topic_list), photos=())
    else:
        progress("sending", f"Request 1 of 2: {account.label} is listing the topics, times and claims…")
        raw_topics, _ = send(preview)
        _check_cancel(cancel_event, "Cancelled after the first request. The second was not sent. Existing notes were kept.")
        progress("checking", "Checking every quote and time against the transcript…")
        topic_list = check_topic_list(raw_topics, passages, lecture, options, sent_photos=preview.photos)
        second = replace(preview, outgoing_text=notes_request_text(preview, topic_list), photos=())
        # Only a list that fits the second request is kept, or every retry would fail on it again.
        if kept is not None:
            kept[preview.lecture_id] = FirstReply(preview.sha256, options, topic_list, list(billed))
    progress("sending", f"Request 2 of 2: {account.label} is writing the notes from that list…")
    raw_notes, replied = send(second)
    _check_cancel(cancel_event, "Cancelled after both requests were sent. Existing notes were kept.")
    progress("checking", "Checking origins, formulas and the concept map…")
    document, map_data = validate_cloud_notes(
        raw_notes,
        topic_list,
        passages,
        lecture,
        provider_label=account.label,
        model=replied,
        include_reconstruction=preview.include_reconstruction,
        sent_photos=preview.photos,
    )
    if billed:
        spend = 0.0
        for usage in billed:
            rate_in, rate_out = claude_rates(account.model, usage["input_tokens"])
            spend += usage["input_tokens"] * rate_in / 1e6 + usage["output_tokens"] * rate_out / 1e6
        document["usage"] = {
            "input_tokens": sum(u["input_tokens"] for u in billed),
            "output_tokens": sum(u["output_tokens"] for u in billed),
            "requests": len(billed),
            "spend_usd": round(spend, 4),
        }
    return document, map_data, replied


def _check_cancel(cancel_event, message: str) -> None:
    if cancel_event is not None and cancel_event.is_set():
        raise ValueError(message)


def run_cloud_notes(
    library,
    vault,
    lecture_id: int,
    *,
    account_id: str | None,
    redaction_options: dict | None,
    approved_sha256: str,
    expected_provider: str,
    expected_model: str,
    sharing_confirmed: bool = False,
    include_reconstruction: bool = False,
    max_cost_usd: object = None,
    photo_ids: list[str] | tuple[str, ...] | None = None,
    chatgpt_config: ChatGPTAuthConfig | None = None,
    claude_base_url: str | None = None,
    cancel_event=None,
    progress_callback=None,
    kept: dict[int, FirstReply] | None = None,
) -> dict:
    """Two approved sends to the one selected provider. Any failure keeps the previous notes and sends nothing else.

    With ``kept``, the checked first reply stays there until notes are saved, and the same approval sends only request 2.
    """
    lecture = library.get_lecture(lecture_id)
    if not lecture:
        raise ValueError("Lecture not found.")
    passages = library.passages(lecture_id)
    preview = prepare_cloud_notes_preview(
        library,
        lecture_id,
        redaction_options,
        account_id=account_id or "",
        provider=expected_provider,
        model=expected_model,
        include_reconstruction=include_reconstruction,
        max_cost_usd=max_cost_usd,
        photo_ids=photo_ids,
    )
    verify_consent_digest(
        lecture_id,
        preview.approved_text,
        approved_sha256,
        account_id=account_id or "",
        provider=expected_provider,
        model=expected_model,
        mode=NOTES_MODE,
        include_reconstruction=preview.include_reconstruction,
        photo_sha256s=tuple(p.sha256 for p in preview.photos),
    )
    if not account_id:
        raise ValueError("Connect and select an account in AI Accounts first.")
    account = vault.get_account(account_id)
    if not account:
        raise ValueError("Selected account is no longer connected. Choose another option.")
    if account.provider not in NOTES_PROVIDERS:
        raise ValueError("This account type can no longer write notes. Choose another in AI Accounts.")
    if vault.selected_id() != account_id:
        raise ValueError("The selected AI account changed after your preview. Review and approve again.")
    if account.provider != expected_provider:
        raise ValueError("Selected provider changed after preview. Review and approve again.")
    if not expected_model or account.model != expected_model:
        raise ValueError("Selected model changed after preview. Review and approve again.")
    if not sharing_confirmed:
        raise ValueError(
            "Confirm you have permission to share this text and that it excludes prohibited children's data."
        )
    document, map_data, replied = _dispatch(
        vault,
        account,
        preview,
        passages,
        lecture,
        RedactionOptions.from_dict(redaction_options),
        max_cost_usd=max_cost_usd,
        chatgpt_config=chatgpt_config,
        claude_base_url=claude_base_url,
        cancel_event=cancel_event,
        progress_callback=progress_callback,
        kept=kept,
    )
    _check_cancel(cancel_event, "Cancelled before saving. Existing notes were kept.")
    vault.clear_error(account.id)
    seconds = lecture.get("seconds")
    coverage = {
        "total_seconds": float(seconds) if seconds else 0.0,
        "excluded_ranges": [],
        "missing_ranges": [],
        "complete": True,
        "transcript_only": not bool(preview.photos),
    }
    saved = library.save_study_notes(
        lecture_id,
        mode=NOTES_MODE,
        provider=account.provider,
        model=replied,
        consent_sha256=preview.sha256,
        document=document,
        coverage=coverage,
        map_data=map_data,
    )
    if kept is not None:
        kept.pop(lecture_id, None)
    return saved


@contextmanager
def _sample_library():
    """A throwaway library holding only the bundled sample chapters, so a test never reads or writes the person's lectures."""
    from .library import Library

    with tempfile.TemporaryDirectory(prefix="lecture-atlas-sample-") as scratch:
        library = Library(Path(scratch))
        sample = next((lec for lec in library.catalog() if lec.get("sample")), None)
        if sample is None:
            raise ValueError("No bundled sample lecture is available to test with.")
        yield library, sample["id"]


def prepare_sample_test(account) -> RedactedPreview:
    """Preview of the bundled sample chapter that a connection test would send, with its cost shown."""
    with _sample_library() as (library, lecture_id):
        return prepare_cloud_notes_preview(
            library, lecture_id, None, account_id=account.id, provider=account.provider, model=account.model
        )


def run_sample_test(
    vault,
    account_id: str,
    *,
    approved_sha256: str,
    max_cost_usd: object = None,
    chatgpt_config: ChatGPTAuthConfig | None = None,
    claude_base_url: str | None = None,
    cancel_event=None,
) -> dict:
    """Prove a connected provider can write the document from the bundled sample; lecture notes are never touched."""
    account = vault.get_account(account_id or "")
    if not account or account.provider not in NOTES_PROVIDERS:
        raise ValueError("Connect and select an account in AI Accounts first.")
    if vault.selected_id() != account.id:
        raise ValueError("Select this account first, then test it.")
    with _sample_library() as (library, lecture_id):
        preview = prepare_cloud_notes_preview(
            library, lecture_id, None, account_id=account.id, provider=account.provider, model=account.model
        )
        verify_consent_digest(
            lecture_id,
            preview.approved_text,
            approved_sha256,
            account_id=account.id,
            provider=account.provider,
            model=account.model,
            mode=NOTES_MODE,
            include_reconstruction=False,
        )
        document, _, _ = _dispatch(
            vault,
            account,
            preview,
            library.passages(lecture_id),
            library.get_lecture(lecture_id),
            RedactionOptions(),
            max_cost_usd=max_cost_usd,
            chatgpt_config=chatgpt_config,
            claude_base_url=claude_base_url,
            cancel_event=cancel_event,
            progress_callback=None,
        )
    return {
        "ok": True,
        "topics": len(document["topics"]),
        "formulas": len(document["formula_sheet"]),
        "verified_items": document["verified_items"],
        "flagged_items": document["flagged_items"],
    }
