"""Pre-send redaction and exact consent-digest binding for outgoing lecture text."""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field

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

    def to_dict(self) -> dict:
        return {
            "lecture_id": self.lecture_id,
            "seconds": self.seconds,
            "passage_count": len(self.passages),
            "char_count": len(self.outgoing_text),
            "outgoing_text": self.outgoing_text,
            "sha256": self.sha256,
            "redacted_counts": self.redacted_counts,
            "include_explanations": self.include_explanations,
        }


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
) -> RedactedPreview:
    """Build the exact final prompt payload (instructions + redacted passages) before consent."""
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

    instructions = EXPLANATION_INSTRUCTIONS if include_explanations else MAPPER_INSTRUCTIONS
    outgoing = f"{instructions}\n\nLECTURE PASSAGES:\n" + "\n".join(formatted_lines)
    digest = compute_consent_digest(
        int(lecture["id"]),
        outgoing,
        account_id=account_id,
        provider=provider,
        endpoint=endpoint,
        model=model,
        include_explanations=include_explanations,
    )
    return RedactedPreview(
        lecture_id=int(lecture["id"]),
        seconds=lecture.get("seconds"),
        passages=tuple(redacted_rows),
        outgoing_text=outgoing,
        sha256=digest,
        redacted_counts=totals,
        include_explanations=include_explanations,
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
) -> str:
    mode = "explain" if include_explanations else "map"
    payload = (
        f"{lecture_id}\0{account_id}\0{provider}\0{endpoint}\0{model}\0{outgoing_text}".encode("utf-8")
        if mode == "map"
        else f"{lecture_id}\0{account_id}\0{provider}\0{endpoint}\0{model}\0{mode}\0{outgoing_text}".encode("utf-8")
    )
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
) -> None:
    expected = compute_consent_digest(
        lecture_id,
        outgoing_text,
        account_id=account_id,
        provider=provider,
        endpoint=endpoint,
        model=model,
        include_explanations=include_explanations,
    )
    if not approved_sha256:
        raise ValueError("Approve the exact outgoing text before sending or exporting.")
    if approved_sha256 != expected:
        raise ValueError(
            "The lecture text or destination changed after your consent preview. Review and approve again."
        )
