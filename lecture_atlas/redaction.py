"""Pre-send redaction and exact consent-digest binding for outgoing lecture text."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

from .reconstruction import RECONSTRUCTION_LABEL

NOTES_MODE = "notes_cloud"

MAPPER_INSTRUCTIONS = (
    "Return ONLY valid JSON matching the schema below. Stay strictly faithful to the lecture text. "
    "Do NOT invent claims, links, tutoring questions, or quizzes. Preserve lecturer caveats, "
    "uncertainty, and missing-material gaps. Every span and qualification MUST cite an existing "
    "passage_id and a non-empty verbatim quote substring from that passage.\n"
    'Schema: {"concepts": [{"title": str, "summary": str, '
    '"kind": "claim"|"definition"|"example"|"caveat"|"gap", '
    '"spans": [{"passage_id": int, "start": float|null, "end": float|null, "quote": str}], '
    '"qualifications": [{"passage_id": int, "start": float|null, "end": float|null, "quote": str, "relation": str}], '
    '"gaps": [{"passage_id": int, "note": str}]}]}'
)

EXPLANATION_INSTRUCTIONS = (
    "Return ONLY valid JSON matching the schema below. Stay strictly faithful to the lecture text. "
    "Do NOT invent claims, links, tutoring explanations, quizzes, or missing algebra steps. "
    "When the lecturer skips a step or board work is missing or notation is unclear, keep the jump and flag it "
    "with kind \"gap\" or \"unclear\" citing the original passage. Preserve lecturer caveats, uncertainty, and "
    "later qualifications in class order. Every span, qualification, and step source MUST cite an existing "
    "passage_id and a non-empty verbatim quote substring from that passage. Never cite redaction placeholders. "
    "Never include HTML; represent formulas only with the structured math AST.\n"
    'Schema: {"concepts": [{"title": str, "summary": str, '
    '"kind": "claim"|"definition"|"example"|"caveat"|"gap", '
    '"spans": [{"passage_id": int, "start": float|null, "end": float|null, "quote": str}], '
    '"qualifications": [{"passage_id": int, "start": float|null, "end": float|null, "quote": str, "relation": str}], '
    '"gaps": [{"passage_id": int, "note": str}], '
    '"steps": [{"kind": "transition"|"step"|"result"|"gap"|"caveat"|"unclear", "text": str, '
    '"sources": [{"passage_id": int, "start": float|null, "end": float|null, "quote": str}], '
    '"math": {"expr": <AST>, "text": str, "spoken": str, "boxed": bool}|null}]}]}\n'
    "Math AST nodes: mrow{items}, mi{value}, mn{value}, mo{value}, mtext{value}, "
    "mfrac{num,den}, msub{base,sub}, msup{base,sup}, msubsup{base,sub,sup}, "
    "int{lower?,upper?,body}, cases{rows:[{expr,cond}]}, parens{inner}."
)

_MATH_SCHEMA = (
    'MATH = {"expr": <AST>, "text": str (plain-text fallback), "spoken": str, "boxed": bool}. '
    "Math is structured JSON, never LaTeX or HTML. AST nodes: mrow{items}, mi{value}, mn{value}, mo{value}, mtext{value}, "
    "mfrac{num,den}, msub{base,sub}, msup{base,sup}, msubsup{base,sub,sup}, "
    "int{lower?,upper?,body}, sum{lower?,upper?,body}, prod{lower?,upper?,body}, cases{rows:[{expr,cond}]}, parens{inner}. "
    "A summation from n=1 to infinity is sum{lower: n=1, upper: infinity, body}. "
    "RUNS = a string, or a list whose items are strings or {\"math\": MATH} for inline symbols inside a sentence."
)

CLOUD_NOTES_INSTRUCTIONS = (
    "You are writing one complete study document for ONE lecture from its timestamped transcript. "
    "You have NOT heard the recording and must never claim you did. Return ONLY valid JSON, no markdown fences. "
    "Read the whole transcript first, then synthesise across the entire lecture: the topics, their order and how they connect "
    "come from the lecture as a whole, never from stitching together summaries of separate passages. "
    "Follow this lecture's own subject, sequence and emphasis; add no topic, claim, example, textbook fact or equation it does not contain. "
    "Preserve the lecturer's caveats, uncertainty and unfinished threads (for example what the lecturer says will continue next class).\n"
    "SOURCES: every block that states lecture content carries sources = [{\"passage_id\": int, \"quote\": str}] where quote is a short "
    "verbatim substring of that passage (exact case and symbols). Never cite redaction placeholders. "
    "TIMES: never write a clock time. Give start_passage_id and end_passage_id and the app computes the time range. "
    "FORMULAS: write an equation only when the lecture's words support it. The transcript spells equations in words, so cite the spoken words as the source. "
    "Never add a formula the speaker did not say, even a standard one. If a spoken symbol is uncertain, say so in a note block instead of guessing. "
    "Your own confidence is never evidence. Mark skipped steps or missing board work with a note block of kind \"gap\", and uncertain wording with kind \"unclear\"; never fill them in silently. "
    "Write learning_checklist entries as study statements, never questions, quizzes or exercises.\n"
    "Use this structure. title, overview, timeline, topics, connections and a map with at least one level are required, and a reply "
    "missing any of them is rejected and not saved. Everything else is optional and simply left out when the lecture has no such material: "
    "if the lecture has no equations, write no formula blocks, formula_sheet or equation cards. "
    "Every MATH \"spoken\" field must copy the lecturer's own words for that equation from a cited quote.\n"
    + _MATH_SCHEMA + "\n"
    "BLOCK = one of: "
    '{"type":"paragraph","text":RUNS,"sources":[...]}; '
    '{"type":"main_idea","text":RUNS,"sources":[...]}; '
    '{"type":"note","kind":"caveat"|"gap"|"unclear","text":RUNS,"sources":[...]}; '
    '{"type":"formula","math":MATH or "lines":[MATH,...] (one aligned multi-line display),"caption":RUNS|null,"sources":[...]} '
    "(set boxed true on the key results); "
    '{"type":"bullets","title":RUNS|null,"items":[RUNS],"sources":[...]}; '
    '{"type":"numbered","title":RUNS|null,"style":"decimal"|"letters","items":[RUNS],"sources":[...]} (letters for lettered sub-steps A, B, C); '
    '{"type":"subheading","label":str|null,"text":RUNS}; '
    '{"type":"table","headers":[RUNS],"rows":[[RUNS]],"sources":[...]} (use for comparisons and condition/meaning lists); '
    '{"type":"cards","cards":[{"title":str,"math":MATH|null,"text":RUNS|null}],"sources":[...]} (titled boxes, one per related result).\n'
    'Schema: {"title": str, "main_topic": str, "progression": [RUNS] (the lecture\'s ordered steps), "closing_note": str|null, "overview": str, '
    '"timeline": [{"title": str, "start_passage_id": int, "end_passage_id": int, "points": [RUNS]}] '
    "(consecutive rows that together cover the whole lecture in order), "
    '"map": {"intro": str|null, "levels": [{"cards": [{"title": str, "subtitle": str|null, "math": MATH|null, '
    '"tone": "primary"|"accent"|"outline"|"plain", "size": "wide"|"small", "topic_id": str|null, '
    '"sources": [...]}]}]} (levels run top to bottom; one wide card per level, or two to four small cards side by side where the lecture branches), '
    '"connections": [str] (numbered "how the concepts connect" steps), '
    '"topics": [{"id": str, "title": str, "emphasis": str|null, "start_passage_id": int, "end_passage_id": int, "time_note": str|null, '
    '"blocks": [BLOCK], "revise": [RUNS] (prerequisite ideas to revise)}], '
    '"highlights": [{"id": str, "title": str, "start_passage_id": int|null, "end_passage_id": int|null, "time_note": str|null, "blocks": [BLOCK]}] '
    "(for example the single most important idea the derivations depend on, or the formula needed for problems), "
    '"formula_sheet": [{"label": str, "conditions": str, "section_id": str (a topic or highlight id), "math": MATH, "sources": [...]}], '
    '"learning_checklist": [{"id": str, "text": str, "section_id": str, "sources": [...]}]}'
)

RECONSTRUCTION_INSTRUCTIONS = (
    f"\nOptional bounded reconstruction (Notes only, labeled {RECONSTRUCTION_LABEL!r}): "
    "You may propose short algebraic bridge steps in \"reconstructions\" ONLY between two clear, "
    "unambiguous, distinct, chronologically ordered source-backed expressions of the same worked example "
    "where an intermediate step was skipped or missing. Always keep the original gap item intact. "
    "Do NOT reconstruct an entire proof, invent a missing example, guess unheard premises, "
    "bridge unclear/conflicting/redacted expressions, or put reconstructed steps into concepts, "
    "formula_sheet, learning_checklist, or quotes/timestamps. "
    f"Every step must carry exact label {RECONSTRUCTION_LABEL!r} and no quote, timestamp, "
    "source_anchor_ids, verification badge, or speaker attribution.\n"
    'Reconstruction schema addition: {"reconstructions": [{"id": str, "section_id": str, '
    '"example_id": str, "gap_id": str, "gap_preserved": true, '
    '"start_anchor": {"anchor_id": str, "example_id": str, "passage_id": int, "expression": str, "quote": str, '
    '"start": float|null, "end": float|null, "is_clear": bool, "has_conflict": bool}, '
    '"end_anchor": {"anchor_id": str, "example_id": str, "passage_id": int, "expression": str, "quote": str, '
    '"start": float|null, "end": float|null, "is_clear": bool, "has_conflict": bool}, '
    '"steps": [{"step_id": str, "expression": str, "label": "'
    + RECONSTRUCTION_LABEL
    + '", "declared_premises": [str]}]}]}'
)

REDACTION_PLACEHOLDER_RE = re.compile(
    r"\[(?:Q&A redacted|email redacted|phone redacted|url redacted|id redacted|redacted)\]",
    re.IGNORECASE,
)


def is_redaction_placeholder(text: str) -> bool:
    return bool(REDACTION_PLACEHOLDER_RE.search(text))

_QA_LINE = re.compile(
    r"^\s*(?:student(?:\s+\d+)?|question(?:\s+\d+)?|answer(?:\s+\d+)?|q\d*|a\d+|"
    r"audience(?:\s+member)?(?:\s+\d+)?|participant(?:\s+\d+)?|caller(?:\s+\d+)?|ask(?:er)?(?:\s+\d+)?)\s*[:\-]\s*.*$"
    r"|^\s*A\s*[:\-]\s+.*$",
    re.IGNORECASE,
)
_EMAIL = re.compile(r"\b[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}\b")
_PHONE = re.compile(
    r"(?<!\w)(?:"
    r"\+\d{10,15}"
    r"|(?:\+\d{1,3}[\s.\-]?)?(?:\(\d{2,4}\)[\s.\-]?\d{3,5}[\s.\-]?\d{3,5}"
    r"|\d{2,5}[\s.\-]\d{3,5}[\s.\-]\d{3,5}"
    r"|\d{5}[\s.\-]\d{5})"
    r")(?!\w)"
)
_LABELLED_PHONE = re.compile(
    r"\b(?:phone|tel(?:ephone)?|mobile|cell)\s*[:#\-]?\s*"
    r"(?:\+\d{1,3}[\s.\-]?)?"
    r"(?:\(\d{2,4}\)[\s.\-]?\d{3,5}[\s.\-]?\d{3,5}"
    r"|\d{2,5}[\s.\-]\d{3,5}[\s.\-]\d{3,5}"
    r"|\d{5}[\s.\-]\d{5}"
    r"|\d{7,15})\b",
    re.IGNORECASE,
)
_URL = re.compile(r"\bhttps?://[^\s<>()]+", re.IGNORECASE)
_ID_TOKEN = re.compile(
    r"\b(?:student\s*id|roll\s*no\.?|enrollment\s*id|id\s*[:#])\s*[:#]?\s*[A-Za-z0-9][A-Za-z0-9\-]{2,}\b",
    re.IGNORECASE,
)


def format_clock(seconds: float | None) -> str:
    """Format exact timestamp, preserving sub-millisecond digits when present."""
    if seconds is None:
        return "untimed"
    secs_total = max(0.0, float(seconds))
    minutes = int(secs_total // 60)
    rem = secs_total - minutes * 60
    whole_secs = int(rem)
    frac = rem - whole_secs
    if frac == 0.0:
        return f"{minutes:02d}:{whole_secs:02d}"
    frac_str = f"{frac:.7f}".rstrip("0").lstrip("0")
    return f"{minutes:02d}:{whole_secs:02d}{frac_str}"


@dataclass(frozen=True)
class RedactionOptions:
    redact_qa: bool = True
    redact_emails: bool = True
    redact_phones: bool = True
    redact_urls: bool = True
    redact_ids: bool = True
    custom_terms: tuple[str, ...] = field(default_factory=tuple)

    @classmethod
    def from_dict(cls, data: dict | None) -> RedactionOptions:
        data = data or {}
        raw_terms = data.get("custom_terms", "")
        if isinstance(raw_terms, str):
            terms = tuple(t.strip() for t in re.split(r"[,;\n]", raw_terms) if t.strip())
        else:
            terms = tuple(str(t).strip() for t in raw_terms if str(t).strip())
        return cls(
            redact_qa=bool(data.get("redact_qa", True)),
            redact_emails=bool(data.get("redact_emails", True)),
            redact_phones=bool(data.get("redact_phones", True)),
            redact_urls=bool(data.get("redact_urls", True)),
            redact_ids=bool(data.get("redact_ids", True)),
            custom_terms=terms,
        )


@dataclass(frozen=True)
class RedactedPassage:
    passage_id: int
    start: float | None
    end: float | None
    text: str
    tag: str
    label: str

    def to_dict(self) -> dict:
        return {
            "passage_id": self.passage_id,
            "start": self.start,
            "end": self.end,
            "text": self.text,
            "tag": self.tag,
            "label": self.label,
        }


@dataclass(frozen=True)
class RedactedPreview:
    lecture_id: int
    seconds: float | None
    passages: tuple[RedactedPassage, ...]
    outgoing_text: str
    sha256: str
    redacted_counts: dict[str, int]
    include_explanations: bool = False
    mode: str = "map"
    estimated_cost: str = ""
    retention_note: str = ""
    include_reconstruction: bool = False

    def to_dict(self) -> dict:
        data = {
            "lecture_id": self.lecture_id,
            "seconds": self.seconds,
            "passage_count": len(self.passages),
            "char_count": len(self.outgoing_text),
            "outgoing_text": self.outgoing_text,
            "sha256": self.sha256,
            "redacted_counts": self.redacted_counts,
            "include_explanations": self.include_explanations,
            "include_reconstruction": self.include_reconstruction,
            "mode": self.mode,
        }
        if self.mode == NOTES_MODE:
            data.update(
                {
                    "estimated_cost": self.estimated_cost,
                    "retention_note": self.retention_note,
                }
            )
        return data


def redact_text(text: str, options: RedactionOptions) -> tuple[str, dict[str, int]]:
    counts = {"qa": 0, "emails": 0, "phones": 0, "urls": 0, "ids": 0, "custom": 0}
    if options.redact_qa:
        out_lines = []
        for line in text.splitlines():
            if _QA_LINE.match(line):
                out_lines.append("[Q&A redacted]")
                counts["qa"] += 1
            else:
                out_lines.append(line)
        result = "\n".join(out_lines)
    else:
        result = text

    # Match whole URLs before emails/phones so tokens like user@host inside a URL path stay intact for URL removal.
    if options.redact_urls:
        result, n = _URL.subn("[url redacted]", result)
        counts["urls"] += n
    if options.redact_emails:
        result, n = _EMAIL.subn("[email redacted]", result)
        counts["emails"] += n
    if options.redact_phones:
        result, n = _LABELLED_PHONE.subn("[phone redacted]", result)
        counts["phones"] += n
        result, n = _PHONE.subn("[phone redacted]", result)
        counts["phones"] += n
    if options.redact_ids:
        result, n = _ID_TOKEN.subn("[id redacted]", result)
        counts["ids"] += n
    for term in sorted(set(options.custom_terms), key=len, reverse=True):
        pattern = re.compile(re.escape(term), re.IGNORECASE)
        result, n = pattern.subn("[redacted]", result)
        counts["custom"] += n
    return result, counts


def build_preview(
    lecture: dict,
    passages: list[dict],
    options: RedactionOptions,
    *,
    account_id: str = "",
    provider: str = "",
    endpoint: str = "",
    model: str = "",
    include_explanations: bool = False,
    include_reconstruction: bool = False,
    mode: str = "",
    estimated_cost: str = "",
    retention_note: str = "",
) -> RedactedPreview:
    """Build the exact final prompt payload (instructions + redacted passages) before consent."""
    effective_mode = mode or ("explain" if include_explanations else "map")
    effective_reconstruction = bool(include_reconstruction) and effective_mode == NOTES_MODE
    totals = {"qa": 0, "emails": 0, "phones": 0, "urls": 0, "ids": 0, "custom": 0}
    redacted_rows: list[RedactedPassage] = []
    formatted_lines: list[str] = []

    for row in passages:
        cleaned, counts = redact_text(row["text"], options)
        for key, value in counts.items():
            totals[key] += value
        item = RedactedPassage(
            passage_id=int(row["id"]),
            start=row["start"],
            end=row["end"],
            text=cleaned,
            tag=row.get("tag", ""),
            label=row.get("label", ""),
        )
        redacted_rows.append(item)
        clock = (
            f"{format_clock(item.start)}-{format_clock(item.end)}"
            if item.start is not None
            else "untimed"
        )
        tag_part = f" [{item.tag}]" if item.tag else ""
        formatted_lines.append(f"[p:{item.passage_id} | {clock}]{tag_part} {item.text}")

    if effective_mode == NOTES_MODE:
        instructions = CLOUD_NOTES_INSTRUCTIONS + (RECONSTRUCTION_INSTRUCTIONS if effective_reconstruction else "")
    elif effective_mode == "explain":
        instructions = EXPLANATION_INSTRUCTIONS
    else:
        instructions = MAPPER_INSTRUCTIONS

    outgoing = f"{instructions}\n\nLECTURE PASSAGES:\n" + "\n".join(formatted_lines)
    digest = compute_consent_digest(
        int(lecture["id"]),
        outgoing,
        account_id=account_id,
        provider=provider,
        endpoint=endpoint,
        model=model,
        include_explanations=include_explanations,
        include_reconstruction=effective_reconstruction,
        mode=effective_mode,
    )
    return RedactedPreview(
        lecture_id=int(lecture["id"]),
        seconds=lecture.get("seconds"),
        passages=tuple(redacted_rows),
        outgoing_text=outgoing,
        sha256=digest,
        redacted_counts=totals,
        include_explanations=include_explanations,
        include_reconstruction=effective_reconstruction,
        mode=effective_mode,
        estimated_cost=estimated_cost,
        retention_note=retention_note,
    )


def compute_consent_digest(
    lecture_id: int,
    outgoing_text: str,
    *,
    account_id: str = "",
    provider: str = "",
    endpoint: str = "",
    model: str = "",
    include_explanations: bool = False,
    include_reconstruction: bool = False,
    mode: str = "",
) -> str:
    effective_mode = mode or ("explain" if include_explanations else "map")
    if effective_mode == "map":
        payload = f"{lecture_id}\0{account_id}\0{provider}\0{endpoint}\0{model}\0{outgoing_text}".encode()
    elif effective_mode == "explain":
        payload = f"{lecture_id}\0{account_id}\0{provider}\0{endpoint}\0{model}\0explain\0{outgoing_text}".encode()
    else:
        rec_flag = "rec:1" if include_reconstruction else "rec:0"
        payload = (
            f"{lecture_id}\0{account_id}\0{provider}\0{endpoint}\0{model}\0"
            f"{effective_mode}\0{rec_flag}\0{outgoing_text}"
        ).encode()
    return hashlib.sha256(payload).hexdigest()


def verify_consent_digest(
    lecture_id: int,
    outgoing_text: str,
    approved_sha256: str,
    *,
    account_id: str = "",
    provider: str = "",
    endpoint: str = "",
    model: str = "",
    include_explanations: bool = False,
    include_reconstruction: bool = False,
    mode: str = "",
) -> None:
    expected = compute_consent_digest(
        lecture_id,
        outgoing_text,
        account_id=account_id,
        provider=provider,
        endpoint=endpoint,
        model=model,
        include_explanations=include_explanations,
        include_reconstruction=include_reconstruction,
        mode=mode,
    )
    if not approved_sha256:
        raise ValueError("Approve the exact outgoing text before sending or exporting.")
    if approved_sha256 != expected:
        raise ValueError(
            "The lecture text or destination changed after your consent preview. Review and approve again."
        )
