"""Pre-send redaction and exact consent-digest binding for outgoing lecture text."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

from .reconstruction import RECONSTRUCTION_LABEL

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

STUDY_NOTES_INSTRUCTIONS = (
    "Return ONLY valid JSON matching the schema below. Transform the lecture into a structured, "
    "revision-friendly study document in class order — NOT a verbatim transcript or a list of summaries. "
    "Stay strictly faithful to the lecture. Do NOT invent claims, textbook verification, citations, "
    "missing algebra steps, quizzes, practice questions, or exercises. "
    "Mark skipped steps as kind \"gap\" (or \"unclear\" only with unclear-audio evidence); never silently fill them. "
    "Mark mere ordering as relation \"sequence\", never causation. "
    "Preserve lecturer caveats, later qualifications, and conflicts. "
    "Every concept span, qualification, section item source, formula sheet entry, and checklist entry "
    "MUST cite an existing passage_id and a non-empty verbatim quote substring from that passage. "
    "Never cite redaction placeholders. Never include HTML; represent formulas only with the structured math AST. "
    "Omit formula_sheet items for non-math lectures. Write learning_checklist items as study statements, NEVER questions.\n"
    'Schema: {"concept_relations": [{"from": str, "to": str, "relation": "builds_on"|"qualifies"|"contrasts"|"sequence", "note": str}], '
    '"concepts": [{"title": str, "summary": str, "kind": "claim"|"definition"|"example"|"caveat"|"gap", '
    '"spans": [{"passage_id": int, "start": float|null, "end": float|null, "quote": str}], '
    '"qualifications": [{"passage_id": int, "start": float|null, "end": float|null, "quote": str, "relation": str}], '
    '"gaps": [{"passage_id": int, "note": str}]}], '
    '"sections": [{"id": str, "title": str, "summary": str, "depends_on": [str], "next_reason": str, '
    '"items": [{"kind": "definition"|"formula"|"derivation"|"example"|"explanation"|"caveat"|"gap"|"unclear"|"conflict", '
    '"text": str, "sources": [{"passage_id": int, "start": float|null, "end": float|null, "quote": str}], '
    '"math": {"expr": <AST>, "text": str, "spoken": str, "boxed": bool}|null, '
    '"conflict": {"transcript_reading": str, "audio_reading": str, "note": str}|null}]}], '
    '"conflicts": [{"passage_id": int, "transcript_reading": str, "audio_reading": str, "note": str}], '
    '"formula_sheet": [{"label": str, "conditions": str, "section_id": str, '
    '"math": {"expr": <AST>, "text": str, "spoken": str, "boxed": bool}, '
    '"sources": [{"passage_id": int, "start": float|null, "end": float|null, "quote": str}]}], '
    '"learning_checklist": [{"id": str, "text": str, "section_id": str, '
    '"sources": [{"passage_id": int, "start": float|null, "end": float|null, "quote": str}]}]}\n'
    "Math AST nodes: mrow{items}, mi{value}, mn{value}, mo{value}, mtext{value}, "
    "mfrac{num,den}, msub{base,sub}, msup{base,sup}, msubsup{base,sub,sup}, "
    "int{lower?,upper?,body}, cases{rows:[{expr,cond}]}, parens{inner}."
)

JOINT_AUDIO_CLIP_INSTRUCTIONS = (
    "You are listening to one lecture audio clip paired with its aligned transcript passages. "
    "Compare what is heard in the audio with the aligned words. "
    "If speech disagrees with the transcript (for example a minus sign vs plus sign or an uncertain symbol), "
    "do NOT silently rewrite the transcript or invent a quote; record it in \"conflicts\" and as an item with kind \"conflict\" "
    "citing the exact passage_id and verbatim transcript quote. "
    "Only mark audio unclear when the audio itself is unclear, muffled, or unintelligible. "
    "A skipped board step is a \"gap\", not automatically inaudible. "
    "Use ONLY the provided passage_ids and verbatim quotes; never guess timestamps.\n"
    + STUDY_NOTES_INSTRUCTIONS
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
    audio_clips: tuple[dict, ...] = ()
    excluded_ranges: tuple[dict, ...] = ()
    ambiguous_cuts: tuple[dict, ...] = ()
    coverage: dict | None = None
    audio_bytes: int = 0
    audio_seconds: float = 0.0
    estimated_cost: str = "$0 · offline"
    retention_note: str = "Local only · zero retention · request logging disabled"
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
        if self.mode in ("notes", "notes_text_only", "notes_offline"):
            data.update(
                {
                    "audio_clips": list(self.audio_clips),
                    "clip_count": len(self.audio_clips),
                    "excluded_ranges": list(self.excluded_ranges),
                    "ambiguous_cuts": list(self.ambiguous_cuts),
                    "coverage": self.coverage,
                    "audio_bytes": self.audio_bytes,
                    "audio_seconds": round(self.audio_seconds, 4),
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
    audio_clips: list[dict] | None = None,
    excluded_ranges: list[dict] | None = None,
    ambiguous_cuts: list[dict] | None = None,
    coverage: dict | None = None,
    estimated_cost: str = "$0 · offline",
    retention_note: str = "Local only · zero retention · request logging disabled",
) -> RedactedPreview:
    """Build the exact final prompt payload (instructions + redacted passages) before consent."""
    effective_mode = mode or ("explain" if include_explanations else "map")
    effective_reconstruction = bool(include_reconstruction) and effective_mode in ("notes", "notes_text_only")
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

    if effective_mode == "notes":
        instructions = JOINT_AUDIO_CLIP_INSTRUCTIONS + (RECONSTRUCTION_INSTRUCTIONS if effective_reconstruction else "")
    elif effective_mode == "notes_text_only":
        instructions = STUDY_NOTES_INSTRUCTIONS + (RECONSTRUCTION_INSTRUCTIONS if effective_reconstruction else "")
    elif effective_mode == "notes_offline":
        instructions = STUDY_NOTES_INSTRUCTIONS
    elif effective_mode == "explain":
        instructions = EXPLANATION_INSTRUCTIONS
    else:
        instructions = MAPPER_INSTRUCTIONS

    outgoing = f"{instructions}\n\nLECTURE PASSAGES:\n" + "\n".join(formatted_lines)
    clips_tuple = tuple(audio_clips or ())
    excl_tuple = tuple(excluded_ranges or ())
    ambig_tuple = tuple(ambiguous_cuts or ())
    audio_bytes = sum(int(c.get("size_bytes", 0)) for c in clips_tuple)
    audio_seconds = sum(float(c.get("duration", 0.0)) for c in clips_tuple)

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
        audio_clips=clips_tuple,
        excluded_ranges=excl_tuple,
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
        audio_clips=clips_tuple,
        excluded_ranges=excl_tuple,
        ambiguous_cuts=ambig_tuple,
        coverage=coverage,
        audio_bytes=audio_bytes,
        audio_seconds=audio_seconds,
        estimated_cost=estimated_cost,
        retention_note=retention_note,
    )


def _audio_binding_bytes(audio_clips: tuple[dict, ...], excluded_ranges: tuple[dict, ...]) -> str:
    clip_sig = "|".join(
        f"{c.get('clip_id','')}:{c.get('start','')}:{c.get('end','')}:{c.get('sha256','')}"
        for c in audio_clips
    )
    excl_sig = "|".join(
        f"{r.get('start','')}:{r.get('end','')}:{r.get('reason','')}"
        for r in excluded_ranges
    )
    return f"{clip_sig}\0{excl_sig}"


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
    audio_clips: tuple[dict, ...] = (),
    excluded_ranges: tuple[dict, ...] = (),
) -> str:
    effective_mode = mode or ("explain" if include_explanations else "map")
    if effective_mode == "map":
        payload = f"{lecture_id}\0{account_id}\0{provider}\0{endpoint}\0{model}\0{outgoing_text}".encode("utf-8")
    elif effective_mode == "explain":
        payload = f"{lecture_id}\0{account_id}\0{provider}\0{endpoint}\0{model}\0explain\0{outgoing_text}".encode("utf-8")
    else:
        audio_sig = _audio_binding_bytes(audio_clips, excluded_ranges)
        rec_flag = "rec:1" if include_reconstruction else "rec:0"
        payload = (
            f"{lecture_id}\0{account_id}\0{provider}\0{endpoint}\0{model}\0"
            f"{effective_mode}\0{rec_flag}\0{audio_sig}\0{outgoing_text}"
        ).encode("utf-8")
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
    audio_clips: tuple[dict, ...] = (),
    excluded_ranges: tuple[dict, ...] = (),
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
        audio_clips=audio_clips,
        excluded_ranges=excluded_ranges,
    )
    if not approved_sha256:
        raise ValueError("Approve the exact outgoing text before sending or exporting.")
    if approved_sha256 != expected:
        raise ValueError(
            "The lecture text or destination changed after your consent preview. Review and approve again."
        )
