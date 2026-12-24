"""One transcript-only cloud request per lecture: consent preview, cost cap, document validation and saving.

The selected provider (ChatGPT plan or Claude API key) writes the whole study document and concept map in a single
pass. Nothing here hears audio, generates locally, runs a second stage or switches providers.
"""

from __future__ import annotations

import json
import math
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .mapper import (
    _QUESTION_START_RE,
    _ensure_chatgpt_token,
    _passage_supports_gap,
    _validate_reconstructions,
    _validate_span,
    validate_concept_map,
    validate_math_ast,
)
from .providers import (
    CLAUDE_MAX_OUTPUT_TOKENS,
    ChatGPTAuthConfig,
    ChatGPTPlanClient,
    ClaudeAPIClient,
    ProviderError,
)
from .reconstruction import RECONSTRUCTION_LABEL
from .redaction import (
    NOTES_MODE,
    RedactedPreview,
    RedactionOptions,
    build_preview,
    verify_consent_digest,
)

NOTES_LABEL = "Cloud notes · transcript only"
NOTES_PROVIDERS = ("chatgpt_plan", "claude_api")
DEFAULT_CAP_USD = 3.0
MAX_OUTGOING_CHARS = 600_000
TYPICAL_OUTPUT_TOKENS = 12_000
# USD per million tokens, input then output. Only models listed here can be sent to: a model with no verified
# price cannot be held to the spending cap, so it is refused instead of guessed.
CLAUDE_RATES = {"claude-opus-5-6": (4.0, 20.0)}

MAX_RUN_CHARS = 4000
MAX_LIST_ITEMS = 60
MAX_TOPICS = 60
MAX_BLOCKS = 80
MAX_TABLE_COLS = 8
MAX_TABLE_ROWS = 40
MAX_LEVELS = 24
MAX_LEVEL_CARDS = 4
_TONES = {"primary", "accent", "outline", "plain"}
_RELATION_OPS = {"=", "≠", "≈", "≡", "<", ">", "≤", "≥", "→", "⇒", "⇔"}
_CLOCK_RE = re.compile(r"\b\d{1,2}:\d{2}(?:\s*[–-]\s*\d{1,2}:\d{2})?\b")


def parse_cap(raw: object) -> float:
    if raw in (None, ""):
        return DEFAULT_CAP_USD
    try:
        cap = float(raw)
    except (TypeError, ValueError):
        raise ValueError("Enter a per-lecture spending cap in dollars greater than zero.") from None
    if not math.isfinite(cap) or cap <= 0:
        raise ValueError("Enter a per-lecture spending cap in dollars greater than zero.")
    return cap


def estimate_cost(provider: str, model: str, outgoing_text: str) -> dict:
    """Worst-case and typical spend for one request; ChatGPT plan sends carry no separate bill."""
    # A token is at least one byte, so the UTF-8 byte count bounds the input tokens whatever the text is.
    input_tokens = len(outgoing_text.encode("utf-8"))
    if provider != "claude_api":
        return {
            "billable": False,
            "input_tokens": input_tokens,
            "typical_usd": 0.0,
            "worst_case_usd": 0.0,
            "summary": "No separate bill: uses your ChatGPT plan allowance.",
        }
    if model not in CLAUDE_RATES:
        raise ValueError(f"No verified price for {model or 'this model'}, so the spending cap cannot be enforced. Choose a priced Claude model.")
    rate_in, rate_out = CLAUDE_RATES[model]
    base = input_tokens * rate_in / 1e6
    typical = base + TYPICAL_OUTPUT_TOKENS * rate_out / 1e6
    worst = base + CLAUDE_MAX_OUTPUT_TOKENS * rate_out / 1e6
    return {
        "billable": True,
        "input_tokens": input_tokens,
        "typical_usd": typical,
        "worst_case_usd": worst,
        "summary": (
            f"About ${typical:.2f} typical, at most ${worst:.2f} if the reply reaches the "
            f"{CLAUDE_MAX_OUTPUT_TOKENS:,}-token limit (estimated from published rates, billed by Anthropic)."
        ),
    }


def _retention_note(provider: str) -> str:
    if provider == "claude_api":
        return "Transcript text only, no audio. Sent to Anthropic's Messages API; retention follows your Anthropic account settings."
    return "Transcript text only, no audio. Sent to OpenAI with store=false; OpenAI may keep abuse-monitoring logs."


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
) -> RedactedPreview:
    """Build the exact outgoing text, bound to destination, with its estimate shown before consent."""
    lecture = library.get_lecture(lecture_id)
    if not lecture:
        raise ValueError("Lecture not found.")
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
    )
    estimate = estimate_cost(provider, model, draft.outgoing_text)
    cost_line = estimate["summary"]
    if estimate["billable"]:
        cost_line += f" Your cap for this lecture: ${parse_cap(max_cost_usd):.2f}."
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
        retention_note=_retention_note(provider),
    )


# ---------------------------------------------------------------------------------------------------------------
# Validation
# ---------------------------------------------------------------------------------------------------------------


class _Ctx:
    def __init__(self, passages: list[dict], seconds: float | None):
        self.passages = passages
        self.seconds = seconds
        self.by_id = {int(p["id"]): p for p in passages}
        self.order = {int(p["id"]): i for i, p in enumerate(passages)}
        self.supported_math: set[str] = set()
        self.transcript = _evidence(str(p.get("text", "")) for p in passages)
        self.withheld: list[dict] = []
        self.verified_blocks = 0
        self.flagged_blocks = 0
        self.ids: set[str] = set()

    def withhold(self, what: str, text: str, reason: str) -> None:
        self.withheld.append({"what": what, "text": str(text)[:240], "reason": reason})


def _text(value: object, limit: int = MAX_RUN_CHARS) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def _math_relations(node: object) -> bool:
    if isinstance(node, dict):
        if node.get("type") == "mo" and str(node.get("value", "")).strip() in _RELATION_OPS:
            return True
        return any(_math_relations(v) for v in node.values())
    if isinstance(node, list):
        return any(_math_relations(v) for v in node)
    return False


def _words(text: str) -> str:
    """Whole word and number tokens plus each symbol, so 'x + y' differs from 'x - y' and '1' is not inside '10'."""
    return " ".join(re.findall(r"[0-9a-z]+|[^\sa-z0-9]", text.lower()))


def _evidence(texts) -> str:
    """Tokenised quotes joined with a separator no spoken wording contains, so a match never spans two quotes."""
    return " ¦ ".join(_words(t) for t in texts)


def _norm_math(math_obj: dict) -> str:
    # The checked expression is the identity, not its fallback text: the reader draws the expression.
    return json.dumps(math_obj["expr"], sort_keys=True, ensure_ascii=False)


def _clean_math(raw: object, ctx: _Ctx, what: str = "equation") -> dict | None:
    """A valid math object, or None with the rejected expression listed as withheld."""
    math_obj, issues = validate_math_ast(raw)
    if math_obj is None or issues:
        shown = raw.get("text") if isinstance(raw, dict) else raw
        ctx.withhold(what, shown if isinstance(shown, str) else "(unreadable expression)", "malformed equation")
        return None
    return math_obj


def _math_ok(math_obj: dict, quotes: str, ctx: _Ctx) -> bool:
    """The transcript spells equations in words: the spoken wording must sit inside the cited quotes, or repeat a supported equation."""
    spoken = _words(math_obj["spoken"])
    return _norm_math(math_obj) in ctx.supported_math or bool(spoken and f" {spoken} " in f" {quotes} ")


def _runs(raw: object, ctx: _Ctx, *, quotes: str) -> list:
    """Normalise text or mixed text/math runs. An inline relation (an equation) the quotes do not support is dropped and listed as withheld."""
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return []
    runs: list = []
    for part in raw[:MAX_LIST_ITEMS]:
        if isinstance(part, str):
            if part:
                runs.append(part[:MAX_RUN_CHARS])
        elif isinstance(part, dict) and isinstance(part.get("math"), dict):
            math_obj = _clean_math(part["math"], ctx, "inline equation")
            if math_obj is None:
                continue
            if _math_relations(math_obj["expr"]) and not _math_ok(math_obj, quotes, ctx):
                ctx.withhold("inline equation", math_obj["text"], "no spoken support in the transcript")
            else:
                runs.append({"math": math_obj})
    return runs


def _plain(runs: list) -> str:
    return "".join(r if isinstance(r, str) else r["math"]["text"] for r in runs).strip()


def _sources(raw: object, ctx: _Ctx, label: str) -> list[dict]:
    out = []
    for src in (raw if isinstance(raw, list) else [])[:12]:
        cleaned, _ = _validate_span(src, ctx.by_id, ctx.order, ctx.seconds, label=label)
        cleaned.pop("order", None)
        out.append(cleaned)
    return out


def _time_range(start_id: object, end_id: object, ctx: _Ctx) -> tuple[dict | None, list[str]]:
    """Times come from the cited passages, never from model-written clocks."""
    ids = []
    for v in (start_id, end_id):
        if not isinstance(v, int) or isinstance(v, bool) or v not in ctx.by_id:
            return None, [f"Range cites unknown passage {v!r}."]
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
    }, []


def _note_text(raw: object) -> str:
    cleaned = _CLOCK_RE.sub("", _text(raw, 200))
    return re.sub(r"\s{2,}", " ", cleaned).strip(" ;,.-–")


def _clean_block(raw: object, ctx: _Ctx) -> dict | None:
    if not isinstance(raw, dict):
        return None
    btype = str(raw.get("type", "")).strip().lower()
    sources = _sources(raw.get("sources"), ctx, f"{btype or 'block'} source")
    verified_sources = [s for s in sources if s["verified"]]
    sourced = bool(verified_sources)
    quoted = _evidence(s["quote"] for s in verified_sources)
    block: dict = {"type": btype, "sources": sources, "verified": sourced}

    def finish() -> dict:
        if sourced:
            ctx.verified_blocks += 1
        else:
            ctx.flagged_blocks += 1
        return block

    if btype in ("paragraph", "main_idea", "note"):
        runs = _runs(raw.get("text"), ctx, quotes=quoted)
        if not runs:
            return None
        block["text"] = runs
        if btype == "note":
            kind = str(raw.get("kind", "caveat")).strip().lower()
            if kind not in ("caveat", "gap", "unclear"):
                kind = "caveat"
            if kind == "gap" and not any(_passage_supports_gap(ctx.by_id[s["passage_id"]]) for s in verified_sources):
                kind = "caveat"
                block["issues"] = ["Marked as a gap, but no cited passage shows missing material."]
            block["kind"] = kind
            block["verified"] = sourced or kind in ("gap", "unclear")
            return finish() if sourced else (block if block["verified"] else finish())
        return finish()
    if btype == "formula":
        lines_raw = raw.get("lines") if isinstance(raw.get("lines"), list) else [raw.get("math")]
        lines = [m for m in (_clean_math(x, ctx, "formula") for x in lines_raw[:8]) if m]
        if not lines:
            return None
        spoken_ok = [m for m in lines if _math_ok(m, quoted, ctx)]
        if len(spoken_ok) != len(lines):
            ctx.withhold("formula", " ; ".join(m["text"] for m in lines if m not in spoken_ok), "no spoken support in the transcript")
            lines = spoken_ok
        if not lines:
            return None
        block["lines"] = lines
        block["boxed"] = any(m["boxed"] for m in lines)
        caption = _runs(raw.get("caption"), ctx, quotes=quoted)
        if caption:
            block["caption"] = caption
        for m in lines:
            ctx.supported_math.add(_norm_math(m))
        return finish()
    if btype in ("bullets", "numbered"):
        items = [_runs(i, ctx, quotes=quoted) for i in (raw.get("items") if isinstance(raw.get("items"), list) else [])[:MAX_LIST_ITEMS]]
        items = [i for i in items if i]
        if not items:
            return None
        block["items"] = items
        block["style"] = "letters" if btype == "numbered" and str(raw.get("style", "")).lower() == "letters" else "decimal"
        title = _runs(raw.get("title"), ctx, quotes=quoted)
        if title:
            block["title"] = title
        return finish()
    if btype == "subheading":
        runs = _runs(raw.get("text"), ctx, quotes=quoted)
        if not runs:
            return None
        block["text"] = runs
        block["label"] = _text(raw.get("label"), 12)
        block["verified"] = True
        return block
    if btype == "table":
        headers = [_runs(h, ctx, quotes=quoted) for h in (raw.get("headers") if isinstance(raw.get("headers"), list) else [])[:MAX_TABLE_COLS]]
        cols = len(headers)
        rows = []
        for row in (raw.get("rows") if isinstance(raw.get("rows"), list) else [])[:MAX_TABLE_ROWS]:
            if not isinstance(row, list) or cols == 0:
                continue
            cells = [_runs(c, ctx, quotes=quoted) for c in row[:cols]]
            cells += [[] for _ in range(cols - len(cells))]
            rows.append(cells)
        if not rows or not any(headers):
            return None
        block["headers"] = headers
        block["rows"] = rows
        return finish()
    if btype == "cards":
        cards = []
        for card in (raw.get("cards") if isinstance(raw.get("cards"), list) else [])[:12]:
            if not isinstance(card, dict) or not _text(card.get("title"), 160):
                continue
            math_obj = _clean_math(card.get("math"), ctx, "card formula") if card.get("math") is not None else None
            if math_obj is not None and not _math_ok(math_obj, quoted, ctx):
                ctx.withhold("card formula", math_obj["text"], "no spoken support in the transcript")
                math_obj = None
            elif math_obj is not None:
                ctx.supported_math.add(_norm_math(math_obj))
            entry = {"title": _text(card.get("title"), 160)}
            if math_obj is not None:
                entry["math"] = math_obj
            text = _runs(card.get("text"), ctx, quotes=quoted)
            if text:
                entry["text"] = text
            cards.append(entry)
        if not cards:
            return None
        block["cards"] = cards
        return finish()
    return None


def _clean_section(raw: object, ctx: _Ctx, index: int, *, prefix: str, require_range: bool) -> dict | None:
    if not isinstance(raw, dict):
        return None
    title = _text(raw.get("title"), 200)
    if not title:
        return None
    sec_id = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(raw.get("id", "")).strip()).strip("-")
    if not sec_id or sec_id in ctx.ids:
        sec_id = f"{prefix}-{index + 1}"
    while sec_id in ctx.ids:
        sec_id += "x"
    ctx.ids.add(sec_id)
    rng, issues = _time_range(raw.get("start_passage_id"), raw.get("end_passage_id"), ctx)
    if rng is None and require_range:
        return None
    blocks = [b for b in (_clean_block(b, ctx) for b in (raw.get("blocks") if isinstance(raw.get("blocks"), list) else [])[:MAX_BLOCKS]) if b]
    if not blocks:
        return None
    section = {
        "id": sec_id,
        "title": title,
        "emphasis": _text(raw.get("emphasis"), 120),
        "time_note": _note_text(raw.get("time_note")),
        "range": rng,
        "blocks": blocks,
        "issues": [] if rng is not None or (not require_range and raw.get("start_passage_id") is None and raw.get("end_passage_id") is None) else issues,
    }
    revise = [_runs(r, ctx, quotes=ctx.transcript) for r in (raw.get("revise") if isinstance(raw.get("revise"), list) else [])[:MAX_LIST_ITEMS]]
    section["revise"] = [r for r in revise if r]
    return section


def _section_spans(section: dict) -> list[dict]:
    spans, seen = [], set()
    for block in section["blocks"]:
        for src in block.get("sources", []):
            if src["verified"] and src["passage_id"] not in seen and len(spans) < 3:
                seen.add(src["passage_id"])
                spans.append({"passage_id": src["passage_id"], "start": src["start"], "end": src["end"], "quote": src["quote"]})
    return spans


def _first_text(section: dict) -> str:
    for block in section["blocks"]:
        if block["type"] in ("paragraph", "main_idea") and block.get("text") and block.get("verified"):
            return _plain(block["text"])[:600]
    return section["title"]


def _timeline(raw: object, ctx: _Ctx) -> tuple[list[dict], list[dict]]:
    rows: list[dict] = []
    last_order = -1
    for entry in (raw if isinstance(raw, list) else [])[:MAX_TOPICS]:
        if not isinstance(entry, dict) or not _text(entry.get("title"), 200):
            continue
        rng, _ = _time_range(entry.get("start_passage_id"), entry.get("end_passage_id"), ctx)
        if rng is None or ctx.order[rng["start_passage_id"]] <= last_order:
            continue
        last_order = ctx.order[rng["end_passage_id"]]
        points = [_runs(p, ctx, quotes="") for p in (entry.get("points") if isinstance(entry.get("points"), list) else [])[:MAX_LIST_ITEMS]]
        rows.append({"title": _text(entry.get("title"), 200), "range": rng, "points": [p for p in points if p]})
    covered = [False] * len(ctx.passages)
    for row in rows:
        for i in range(ctx.order[row["range"]["start_passage_id"]], ctx.order[row["range"]["end_passage_id"]] + 1):
            covered[i] = True
    gaps: list[dict] = []
    i = 0
    while i < len(covered):
        if covered[i]:
            i += 1
            continue
        j = i
        while j + 1 < len(covered) and not covered[j + 1]:
            j += 1
        first, last = ctx.passages[i], ctx.passages[j]
        gaps.append(
            {
                "start_passage_id": int(first["id"]),
                "end_passage_id": int(last["id"]),
                "start": first.get("start"),
                "end": last.get("end") if last.get("end") is not None else last.get("start"),
            }
        )
        i = j + 1
    return rows, gaps


def _map_levels(raw: object, ctx: _Ctx, topic_ids: set[str]) -> dict:
    if not isinstance(raw, dict):
        return {"intro": "", "levels": []}
    levels = []
    for level in (raw.get("levels") if isinstance(raw.get("levels"), list) else [])[:MAX_LEVELS]:
        cards_raw = level.get("cards") if isinstance(level, dict) else None
        cards = []
        for card in (cards_raw if isinstance(cards_raw, list) else [])[:MAX_LEVEL_CARDS]:
            if not isinstance(card, dict) or not _text(card.get("title"), 160):
                continue
            sources = _sources(card.get("sources"), ctx, "Map card source")
            quoted = _evidence(s["quote"] for s in sources if s["verified"])
            math_obj = _clean_math(card.get("math"), ctx, "map card formula") if card.get("math") is not None else None
            if math_obj is not None and not _math_ok(math_obj, quoted, ctx):
                ctx.withhold("map card formula", math_obj["text"], "no spoken support in the transcript")
                math_obj = None
            tone = str(card.get("tone", "plain")).strip().lower()
            entry = {
                "title": _text(card.get("title"), 160),
                "subtitle": _text(card.get("subtitle"), 240),
                "tone": tone if tone in _TONES else "plain",
                "size": "small" if str(card.get("size", "")).lower() == "small" else "wide",
                "topic_id": str(card.get("topic_id", "")).strip() if str(card.get("topic_id", "")).strip() in topic_ids else "",
            }
            if math_obj is not None:
                entry["math"] = math_obj
            cards.append(entry)
        if cards:
            if len(cards) > 1:
                for c in cards:
                    c["size"] = "small"
            levels.append({"cards": cards})
    return {"intro": _text(raw.get("intro"), 400), "levels": levels}


def _formula_sheet(raw: object, ctx: _Ctx, section_ids: list[str]) -> list[dict]:
    out, seen = [], set()
    for idx, f in enumerate((raw if isinstance(raw, list) else [])[:MAX_LIST_ITEMS]):
        if not isinstance(f, dict) or f.get("is_reconstruction") or RECONSTRUCTION_LABEL.lower() in str(f.get("label", "")).lower():
            continue
        math_obj = _clean_math(f.get("math"), ctx, "formula sheet entry")
        if math_obj is None:
            continue
        key = _norm_math(math_obj)
        if key in seen:
            continue
        sources = [s for s in _sources(f.get("sources"), ctx, f"Formula {idx + 1} source") if s["verified"]]
        if not sources or not _math_ok(math_obj, _evidence(s["quote"] for s in sources), ctx):
            ctx.withhold("formula sheet entry", math_obj["text"], "no spoken support in the transcript")
            continue
        seen.add(key)
        ctx.supported_math.add(key)
        sec = str(f.get("section_id", "")).strip()
        out.append(
            {
                "id": f"formula-{len(out) + 1}",
                "label": _text(f.get("label"), 200) or math_obj["text"],
                "conditions": _text(f.get("conditions"), 400),
                "section_id": sec if sec in section_ids else (section_ids[0] if section_ids else ""),
                "math": math_obj,
                "sources": sources,
                "verified": True,
            }
        )
    return out


def _checklist(raw: object, ctx: _Ctx, section_ids: list[str]) -> list[dict]:
    out = []
    for idx, ch in enumerate((raw if isinstance(raw, list) else [])[:MAX_LIST_ITEMS]):
        if not isinstance(ch, dict):
            continue
        text = _text(ch.get("text"), 400)
        if not text or text.endswith("?") or _QUESTION_START_RE.match(text) or RECONSTRUCTION_LABEL.lower() in text.lower():
            continue
        sources = [s for s in _sources(ch.get("sources"), ctx, f"Checklist {idx + 1} source") if s["verified"]]
        if not sources:
            continue
        cid = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(ch.get("id", "")).strip()).strip("-") or f"check-{len(out) + 1}"
        if any(c["id"] == cid for c in out):
            cid = f"check-{len(out) + 1}"
        sec = str(ch.get("section_id", "")).strip()
        out.append(
            {
                "id": cid,
                "text": text,
                "section_id": sec if sec in section_ids else (section_ids[0] if section_ids else ""),
                "sources": sources,
                "verified": True,
            }
        )
    return out


def build_source_note(provider_label: str, model: str) -> str:
    """Stated by the app from how the request was really sent, never by the model."""
    who = f"{provider_label} ({model})" if model else provider_label
    return (
        f"Written by {who} from this lecture's transcript exactly as you reviewed it before sending. "
        "No audio was sent, so the model did not hear the recording. Unclear or unsupported wording is flagged "
        "instead of being treated as verified, and formulas appear only where the transcript's words support them."
    )


def validate_cloud_notes(
    raw: dict,
    passages: list[dict],
    lecture: dict,
    *,
    provider_label: str = "",
    model: str = "",
    include_reconstruction: bool = False,
) -> tuple[dict, dict]:
    """Validate the model's document against the lecture and return (document, concept map data)."""
    if not isinstance(raw, dict):
        raise ValueError("Study notes payload must be a JSON object.")
    seconds = lecture.get("seconds")
    ctx = _Ctx(passages, seconds)

    # Sections first: only formulas the transcript supports are allowed to appear in the map or timeline later.
    topics = []
    for i, t in enumerate((raw.get("topics") if isinstance(raw.get("topics"), list) else [])[:MAX_TOPICS]):
        sec = _clean_section(t, ctx, i, prefix="topic", require_range=True)
        if sec:
            topics.append(sec)
    highlights = []
    for i, h in enumerate((raw.get("highlights") if isinstance(raw.get("highlights"), list) else [])[:MAX_TOPICS]):
        sec = _clean_section(h, ctx, i, prefix="highlight", require_range=False)
        if sec:
            highlights.append(sec)
    section_ids = [s["id"] for s in [*topics, *highlights]]

    timeline, timeline_gaps = _timeline(raw.get("timeline"), ctx)
    title = _text(raw.get("title"), 200)
    if not title:
        raise ValueError("Study notes had no title. Existing notes were kept.")

    formula_sheet = _formula_sheet(raw.get("formula_sheet"), ctx, section_ids)
    checklist = _checklist(raw.get("learning_checklist"), ctx, section_ids)
    concept_map = _map_levels(raw.get("map"), ctx, {t["id"] for t in topics})

    progression = [r for r in (_runs(p, ctx, quotes=ctx.transcript) for p in (raw.get("progression") if isinstance(raw.get("progression"), list) else [])[:MAX_LIST_ITEMS]) if r]
    connections = [c for c in (_text(c, 400) for c in (raw.get("connections") if isinstance(raw.get("connections"), list) else [])[:20]) if c]

    missing = [
        name
        for name, present in (
            ("topics", topics),
            ("timeline", timeline),
            ("overview", _text(raw.get("overview"), 2000)),
            ("concept map", concept_map["levels"]),
            ("connections", connections),
        )
        if not present
    ]
    if missing:
        raise ValueError(f"The reply was missing a usable {', '.join(missing)}, so it was not saved. Existing notes were kept.")

    effective_reconstruction = bool(include_reconstruction)
    reconstructions = _validate_reconstructions(
        raw.get("reconstructions", []),
        ctx.by_id,
        ctx.order,
        seconds,
        conflict_pids=set(),
        valid_section_ids=set(section_ids),
        default_section_id=section_ids[0] if section_ids else "",
        include_reconstruction=effective_reconstruction,
    )
    by_section: dict[str, list[dict]] = {}
    for rec in reconstructions:
        by_section.setdefault(rec["section_id"], []).append(rec)
    for sec in [*topics, *highlights]:
        if sec["id"] in by_section:
            sec["reconstructions"] = by_section[sec["id"]]

    concepts = [
        {"title": t["title"], "summary": _first_text(t), "kind": "claim", "spans": _section_spans(t)}
        for t in topics
    ]
    map_data = validate_concept_map({"concepts": concepts}, passages, seconds, reject_empty=False)

    document = {
        "version": 2,
        "mode": NOTES_MODE,
        "label": NOTES_LABEL,
        "title": title,
        "course": lecture.get("course", ""),
        "day": lecture.get("day", ""),
        "main_topic": _text(raw.get("main_topic"), 400),
        "progression": progression,
        "closing_note": _text(raw.get("closing_note"), 600),
        "overview": _text(raw.get("overview"), 2000),
        "source_note": build_source_note(provider_label, model),
        "timeline": timeline,
        "timeline_gaps": timeline_gaps,
        "map": concept_map,
        "connections": connections,
        "topics": topics,
        "highlights": highlights,
        "formula_sheet": formula_sheet,
        "learning_checklist": checklist,
        "reconstructions": reconstructions,
        "reconstructions_enabled": effective_reconstruction,
        "withheld": ctx.withheld,
        "verified_items": ctx.verified_blocks,
        "flagged_items": ctx.flagged_blocks,
    }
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
    *,
    max_cost_usd: object,
    chatgpt_config: ChatGPTAuthConfig | None,
    claude_base_url: str | None,
    cancel_event,
    progress_callback,
) -> tuple[dict, dict]:
    """Cap check, the one send, validation. Shared by real notes and the sample test; saves nothing."""
    if len(preview.outgoing_text) > MAX_OUTGOING_CHARS:
        raise ValueError(
            f"This lecture is too long to send in one request ({len(preview.outgoing_text):,} characters; "
            f"the limit is {MAX_OUTGOING_CHARS:,})."
        )
    estimate = estimate_cost(account.provider, account.model, preview.outgoing_text)
    cap = parse_cap(max_cost_usd) if estimate["billable"] else 0.0
    if estimate["billable"] and estimate["worst_case_usd"] > cap:
        raise ValueError(
            f"The worst-case cost ${estimate['worst_case_usd']:.2f} is above your ${cap:.2f} cap for this lecture. "
            "Raise the cap or redact text, then approve again. Nothing was sent."
        )
    _check_cancel(cancel_event, "Cancelled before sending. Existing notes were kept.")
    if progress_callback:
        progress_callback({"status": "sending", "message": f"Waiting for {account.label} to write the notes…"})

    usage: dict | None = None
    try:
        if account.provider == "chatgpt_plan":
            client = ChatGPTPlanClient(chatgpt_config)
            token = _ensure_chatgpt_token(vault, account, client)
            _check_cancel(cancel_event, "Cancelled before sending. Existing notes were kept.")
            raw = client.map_text_sse(token, preview, model=account.model, require_concepts=False, timeout=180)
        else:
            secret = vault.get_secret(account.id) or {}
            api_key = str(secret.get("api_key", ""))
            if not api_key:
                raise ProviderError("The Claude API key is missing. Add it again in AI Accounts.")
            _check_cancel(cancel_event, "Cancelled before sending. Existing notes were kept.")
            raw, usage = ClaudeAPIClient(claude_base_url).write_document(api_key, preview, model=account.model)
    except ProviderError as err:
        vault.record_error(account.id, str(err))
        raise
    _check_cancel(cancel_event, "Cancelled after the request was sent. Existing notes were kept.")
    if progress_callback:
        progress_callback({"status": "checking", "message": "Checking every quote, time and formula against the transcript…"})
    document, map_data = validate_cloud_notes(
        raw,
        passages,
        lecture,
        provider_label=account.label,
        model=account.model,
        include_reconstruction=preview.include_reconstruction,
    )
    if usage:
        rate_in, rate_out = CLAUDE_RATES[account.model]
        document["usage"] = {
            **usage,
            "spend_usd": round(usage["input_tokens"] * rate_in / 1e6 + usage["output_tokens"] * rate_out / 1e6, 4),
        }
    return document, map_data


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
    chatgpt_config: ChatGPTAuthConfig | None = None,
    claude_base_url: str | None = None,
    cancel_event=None,
    progress_callback=None,
) -> dict:
    """One approved send to the one selected provider. Any failure keeps the previous notes and sends nothing else."""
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
    )
    verify_consent_digest(
        lecture_id,
        preview.outgoing_text,
        approved_sha256,
        account_id=account_id or "",
        provider=expected_provider,
        model=expected_model,
        mode=NOTES_MODE,
        include_reconstruction=preview.include_reconstruction,
    )
    if not account_id:
        raise ValueError("Select ChatGPT plan or Claude in AI Accounts first.")
    account = vault.get_account(account_id)
    if not account:
        raise ValueError("Selected account is no longer connected. Choose another option.")
    if account.provider not in NOTES_PROVIDERS:
        raise ValueError("This account type can no longer write notes. Choose ChatGPT plan or Claude in AI Accounts.")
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
    document, map_data = _dispatch(
        vault,
        account,
        preview,
        passages,
        lecture,
        max_cost_usd=max_cost_usd,
        chatgpt_config=chatgpt_config,
        claude_base_url=claude_base_url,
        cancel_event=cancel_event,
        progress_callback=progress_callback,
    )
    _check_cancel(cancel_event, "Cancelled before saving. Existing notes were kept.")
    vault.clear_error(account.id)
    seconds = lecture.get("seconds")
    coverage = {
        "total_seconds": float(seconds) if seconds else 0.0,
        "excluded_ranges": [],
        "missing_ranges": [],
        "complete": True,
        "transcript_only": True,
    }
    return library.save_study_notes(
        lecture_id,
        mode=NOTES_MODE,
        provider=account.provider,
        model=account.model,
        consent_sha256=preview.sha256,
        document=document,
        coverage=coverage,
        map_data=map_data,
    )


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
        raise ValueError("Connect ChatGPT plan or Claude in AI Accounts first.")
    if vault.selected_id() != account.id:
        raise ValueError("Select this account first, then test it.")
    with _sample_library() as (library, lecture_id):
        preview = prepare_cloud_notes_preview(
            library, lecture_id, None, account_id=account.id, provider=account.provider, model=account.model
        )
        verify_consent_digest(
            lecture_id,
            preview.outgoing_text,
            approved_sha256,
            account_id=account.id,
            provider=account.provider,
            model=account.model,
            mode=NOTES_MODE,
            include_reconstruction=False,
        )
        document, _ = _dispatch(
            vault,
            account,
            preview,
            library.passages(lecture_id),
            library.get_lecture(lecture_id),
            max_cost_usd=max_cost_usd,
            chatgpt_config=chatgpt_config,
            claude_base_url=claude_base_url,
            cancel_event=cancel_event,
            progress_callback=None,
        )
    return {
        "ok": True,
        "topics": len(document["topics"]),
        "timeline": len(document["timeline"]),
        "verified_items": document["verified_items"],
        "flagged_items": document["flagged_items"],
    }
