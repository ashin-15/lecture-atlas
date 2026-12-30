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

_LATEX_RULES = (
    "Write maths as LaTeX for KaTeX: between single dollar signs in text, without them in latex fields. "
    "Double every backslash. No Markdown or HTML."
)

TOPIC_INSTRUCTIONS = (
    "List what this lecture teaches. A second request writes study notes from your list without seeing the "
    "transcript, so include everything a student needs. Add nothing the lecture does not say.\n"
    "\n"
    "- Split the lecture into topics, each covering one run of passages.\n"
    "- Make each definition, formula, derivation step, example and remark its own claim.\n"
    "- Support each claim with one to three quotes, each copied exactly from one passage.\n"
    "- If speech recognition garbled the maths, quote it as heard, set garbled to true and put the likely formula "
    "in latex.\n"
    '- Use kind "gap" for work skipped or left on the board.\n'
    "\n"
    + _LATEX_RULES
    + (
        "\n"
        "\n"
        "Return only JSON:\n"
        '{"title": str, "main_topic": str (one sentence), "topics": [{"id": str, "title": str, "start_passage_id": '
        'int, "end_passage_id": int, "summary": str (one sentence), "emphasis": "high"|"normal"|"brief", "claims": '
        '[{"kind": '
        '"definition"|"formula"|"step"|"example"|"statement"|"condition"|"caveat"|"exam_hint"|"opinion"|"announcement"|"gap", '
        '"text": str, "latex": str|null, "garbled": bool, "sources": [{"passage_id": int, "quote": str}]}]}]}'
    )
)

NOTES_INSTRUCTIONS = (
    "Write study notes that teach this lecture to a student who missed it. The topics and claims below come from "
    "its transcript; follow their order and emphasis.\n"
    "\n"
    "- Explain the subject directly. Mention the lecturer or transcript only in a remark.\n"
    "- Give each topic its idea, main formula, meaning, then a derivation or example. Write each step as an "
    "equation with a short reason. Name the principle behind the topic and why it matters.\n"
    "- If a step, formula or condition depends on an idea the lecture never explains, teach that idea once as a "
    "related topic: what it is, why it matters, its key results and how the lecture uses it. Leave out ideas that "
    "are only interesting.\n"
    "- Write key formulas in full. Mark final results as key_result.\n"
    "- Build the map from what each idea depends on, not lecture order. Include the central formula and every "
    "related topic.\n"
    "\n"
    "Set an origin on every block:\n"
    '- "lecture": the lecture said it. List its claims. For a formula or step, copy the words for that whole formula from a quote.\n'
    '- "standard": you added it, filled in a skipped step or corrected garbled words.\n'
    '- "uncertain": subject knowledge cannot settle it. Say what is missing.\n'
    "Never credit the lecture with something it did not say.\n"
    "\n"
    + _LATEX_RULES
    + (
        "\n"
        "\n"
        "Return only JSON, built from these parts:\n"
        'ORIGIN = "origin": "lecture"|"standard"|"uncertain", "claims": [str]\n'
        'FORMULA = {"type": "formula", "name": str, "latex": str, "spoken": str|null, "conditions": str|null, '
        '"key_result": bool, ORIGIN}\n'
        'WORKING = {"type": "derivation"|"example", "title": str, "setup": str|null, "steps": [{"why": str, "latex": '
        'str, "spoken": str|null, "origin": str|null (if different)}], "key_result": bool, ORIGIN}\n'
        'BLOCK = FORMULA, WORKING, {"type": "paragraph", "text": str, ORIGIN}, {"type": "bullets"|"numbered", "title": '
        'str|null, "items": [str], ORIGIN} or {"type": "table", "headers": [str], "rows": [[str]], ORIGIN}\n'
        'BODY = "idea": {"text": str (one sentence), ORIGIN}, "main_formula": FORMULA|null, "meaning": [BLOCK], '
        '"working": [BLOCK]\n'
        "\n"
        '{"title": str, "overview": str (two or three sentences),\n'
        '"topics": [{"id": str (from the list), BODY, "principle": {"name": str, "why": str, ORIGIN}|null, "remarks": '
        '[{"type": "remark", "kind": "exam_hint"|"opinion"|"announcement", "text": str, "origin": "lecture", "claims": '
        "[str]}]}],\n"
        '"related": [{"id": "r1"|"r2"|"r3", "title": str, "needed_for": [topic id], BODY}] (at most three; empty if '
        "none),\n"
        '"central_formula": {"name": str, "latex": str, "topic_id": str}|null,\n'
        '"map": {"nodes": [{"id": str, "title": str, "latex": str|null, "topic_id": str|null}], "links": [{"from": str '
        '(needed first), "to": str, "why": str}]},\n'
        '"learning_checklist": [{"id": str, "text": str (a statement), "topic_id": str}]}'
    )
)

TOPIC_PHOTO_INSTRUCTIONS = (
    "\n\nPhotos (Photo 1, Photo 2, ...) are extra context for this lecture. "
    "Use them only for this lecture's topics; leave out unrelated facts. "
    'Add "photos": [int] on any claim that uses a photo, and never guess times from photos.'
)

NOTES_PHOTO_INSTRUCTIONS = (
    "\n\nPhotos were included in request 1. "
    'Use origin "photo" for material from a photo (list its claims; never cite it as lecture evidence or give it a time). '
    'If a photo disagrees with the lecture, follow the lecture and mark the photo\'s version "uncertain". '
    "Leave out photo-only material the lecture never mentions."
)

TOPICS_HEADING = "EXTRACTED TOPICS:"

RECONSTRUCTION_INSTRUCTIONS = (
    f"\nOptional bounded reconstruction (Notes only, labeled {RECONSTRUCTION_LABEL!r}): "
    "You may propose short algebraic bridge steps in \"reconstructions\" ONLY between two clear, "
    "unambiguous, distinct, chronologically ordered source-backed expressions of the same worked example "
    "where an intermediate step was skipped or missing, quoting the extracted claims. Always keep the original gap item intact. "
    "Do NOT reconstruct an entire proof, invent a missing example, guess unheard premises, "
    "bridge unclear/conflicting/redacted expressions, or put reconstructed steps into concepts, "
    "learning_checklist, or quotes/timestamps. "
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


def is_qa_line(line: str) -> bool:
    return bool(_QA_LINE.match(line))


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
class SelectedPhoto:
    photo_id: str
    number: int
    sha256: str
    path: str

    def to_dict(self) -> dict:
        return {
            "id": self.photo_id,
            "number": self.number,
            "sha256": self.sha256,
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
    # Study notes only: the fixed start of the second request. The checked topic list from the first reply follows it.
    follow_up_instructions: str = ""
    # Study notes only, request 1 only: ordered note photos approved for sending.
    photos: tuple[SelectedPhoto, ...] = ()

    @property
    def approved_text(self) -> str:
        """Everything a yes covers that is known before the first reply; the consent digest binds it."""
        return _approved_text(self.outgoing_text, self.follow_up_instructions)

    def to_dict(self) -> dict:
        return {
            "lecture_id": self.lecture_id,
            "seconds": self.seconds,
            "passage_count": len(self.passages),
            "char_count": len(self.outgoing_text),
            "outgoing_text": self.outgoing_text,
            "follow_up_instructions": self.follow_up_instructions,
            "sha256": self.sha256,
            "redacted_counts": self.redacted_counts,
            "include_explanations": self.include_explanations,
            "include_reconstruction": self.include_reconstruction,
            "mode": self.mode,
            "estimated_cost": self.estimated_cost,
            "retention_note": self.retention_note,
            "photos": [p.to_dict() for p in self.photos],
        }


def _approved_text(outgoing_text: str, follow_up_instructions: str) -> str:
    return f"{outgoing_text}\0then\0{follow_up_instructions}" if follow_up_instructions else outgoing_text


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
    photos: list[dict] | tuple[dict, ...] | None = None,
) -> RedactedPreview:
    """Build the exact final prompt payload (instructions + redacted passages) before consent."""
    effective_mode = mode or ("explain" if include_explanations else "map")
    effective_reconstruction = bool(include_reconstruction) and effective_mode == NOTES_MODE
    selected_photos = (
        tuple(
            SelectedPhoto(
                photo_id=str(p["id"]),
                number=int(p.get("number", idx)),
                sha256=str(p["sha256"]),
                path=str(p["path"]),
            )
            for idx, p in enumerate(photos, 1)
        )
        if effective_mode == NOTES_MODE and photos
        else ()
    )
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
        # Study notes take their times from passage ids, so their request carries no clocks.
        clock = ""
        if effective_mode != NOTES_MODE:
            span = f"{format_clock(item.start)}-{format_clock(item.end)}" if item.start is not None else "untimed"
            clock = f" | {span}"
        tag_part = f" [{item.tag}]" if item.tag else ""
        formatted_lines.append(f"[p:{item.passage_id}{clock}]{tag_part} {item.text}")

    follow_up = ""
    if effective_mode == NOTES_MODE:
        instructions = TOPIC_INSTRUCTIONS + (TOPIC_PHOTO_INSTRUCTIONS if selected_photos else "")
        follow_up = (
            NOTES_INSTRUCTIONS
            + (NOTES_PHOTO_INSTRUCTIONS if selected_photos else "")
            + (RECONSTRUCTION_INSTRUCTIONS if effective_reconstruction else "")
        )
    elif effective_mode == "explain":
        instructions = EXPLANATION_INSTRUCTIONS
    else:
        instructions = MAPPER_INSTRUCTIONS

    outgoing = f"{instructions}\n\nLECTURE PASSAGES:\n" + "\n".join(formatted_lines)
    if selected_photos:
        labels = ", ".join(f"Photo {p.number}" for p in selected_photos)
        outgoing += f"\n\nATTACHED PHOTOS: {labels}"
    photo_sha256s = tuple(p.sha256 for p in selected_photos)
    digest = compute_consent_digest(
        int(lecture["id"]),
        _approved_text(outgoing, follow_up),
        account_id=account_id,
        provider=provider,
        endpoint=endpoint,
        model=model,
        include_explanations=include_explanations,
        include_reconstruction=effective_reconstruction,
        mode=effective_mode,
        photo_sha256s=photo_sha256s,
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
        follow_up_instructions=follow_up,
        photos=selected_photos,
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
    photo_sha256s: tuple[str, ...] | list[str] = (),
) -> str:
    effective_mode = mode or ("explain" if include_explanations else "map")
    if effective_mode == "map":
        payload_text = f"{lecture_id}\0{account_id}\0{provider}\0{endpoint}\0{model}\0{outgoing_text}"
    elif effective_mode == "explain":
        payload_text = f"{lecture_id}\0{account_id}\0{provider}\0{endpoint}\0{model}\0explain\0{outgoing_text}"
    else:
        rec_flag = "rec:1" if include_reconstruction else "rec:0"
        payload_text = (
            f"{lecture_id}\0{account_id}\0{provider}\0{endpoint}\0{model}\0"
            f"{effective_mode}\0{rec_flag}\0{outgoing_text}"
        )
    if photo_sha256s:
        payload_text += "\0photos:" + ",".join(photo_sha256s)
    return hashlib.sha256(payload_text.encode()).hexdigest()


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
    photo_sha256s: tuple[str, ...] | list[str] = (),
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
        photo_sha256s=photo_sha256s,
    )
    if not approved_sha256:
        raise ValueError("Approve the exact outgoing text before sending or exporting.")
    if approved_sha256 != expected:
        raise ValueError(
            "The lecture text, selected photos or destination changed after your consent preview. Review and approve again."
        )
