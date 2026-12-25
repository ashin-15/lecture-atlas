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
    "Write every formula as LaTeX that KaTeX can draw, without surrounding dollar signs in a latex field. Inside a text field put inline "
    "maths between single dollar signs, such as $a_n$, and write a currency dollar as \\$. The reply is JSON, so write every LaTeX "
    "backslash twice. Use no markdown and no HTML."
)

TOPIC_INSTRUCTIONS = (
    "This is the first of two passes over ONE lecture. Read the whole timestamped transcript below, then list its topics, their "
    "passages and what is claimed in each. A second pass writes the study notes from your list alone and never sees the transcript, "
    "so leave out nothing a student would need. Do not teach or explain here. Return ONLY valid JSON.\n"
    "- Split the lecture into its topics in the order taught. Each covers one run of passages: give start_passage_id and "
    "end_passage_id, never a clock time.\n"
    "- For each topic list every definition, formula, derivation step, worked example, condition, caveat, exam hint, opinion and "
    "announcement as a separate claim.\n"
    "- Every claim carries sources: one to three quotes, each copied character for character from a single passage, with that "
    "passage's id. Never quote a redaction placeholder such as [email redacted].\n"
    "- Speech recognition garbles mathematics. For a formula or step, quote the words that were spoken even when they are wrong, and "
    "put your best reading in latex. When the words are garbled, set garbled to true and say in text what was heard and what it most "
    "likely means.\n"
    "- Mark work the lecturer skipped, left on the board or set as an exercise with kind \"gap\".\n"
    "- Add no claim the lecture does not make. The second pass adds standard knowledge.\n"
    + _LATEX_RULES + "\n"
    'Schema: {"title": str, "main_topic": str (one sentence), "topics": [{"id": str, "title": str, "start_passage_id": int, '
    '"end_passage_id": int, "summary": str (one sentence), "emphasis": "high"|"normal"|"brief", "claims": [{"kind": '
    '"definition"|"formula"|"step"|"example"|"statement"|"condition"|"caveat"|"exam_hint"|"opinion"|"announcement"|"gap", '
    '"text": str, "latex": str|null, "garbled": bool, "sources": [{"passage_id": int, "quote": str}]}]}]}'
)

NOTES_INSTRUCTIONS = (
    "This is the second of two passes over ONE lecture. The first pass extracted the topics and claims below from its transcript.\n"
    "Write study notes that teach this lecture's material to a student who missed it. Use the extracted topics for scope, order and "
    "emphasis.\n\n"
    "- Explain the subject directly. Do not narrate (\"the lecturer says\") unless it is an exam hint, an opinion or an announcement.\n"
    "- For each topic: the idea in one sentence, the main formula, its expansion or meaning, then the derivation or an example.\n"
    "- State every key formula in full LaTeX. Mark final results as key_result.\n"
    "- Show each derivation step as an equation with a short line between steps.\n"
    "- If the transcript is garbled but standard knowledge settles the meaning, write the correct version and set origin to "
    "\"standard\".\n"
    "- Use \"uncertain\" only when the meaning cannot be recovered. Never invent examples, numbers, applications or remarks and "
    "attribute them to the lecture.\n"
    "- Name the underlying principle (e.g. orthogonality) and explain why it matters.\n"
    "- Build the concept map from dependencies between ideas, not lecture order. Include the central formula.\n\n"
    "Give each block an origin:\n"
    "- lecture: said in the transcript. List the ids of the claims it rests on. A formula or step with this origin also needs spoken: "
    "the words for that whole formula, copied exactly from a quote of one of those claims.\n"
    "- standard: textbook maths or subject knowledge added to complete the explanation, or a garbled passage corrected. List the "
    "garbled claim it corrects, if any.\n"
    "- uncertain: can't be resolved even with subject knowledge. Say in plain words what is missing.\n"
    "When a derivation mixes both, set origin on each step. Complete a derivation the lecture skipped or garbled with standard steps "
    "instead of describing the gap. State a correction as plain fact: do not discuss the transcript, the recording or these "
    "instructions.\n\n"
    "Return ONLY valid JSON. Use each extracted topic id once. title, overview, topics, map and learning_checklist are required; a "
    "reply without a usable topic, overview or map is rejected.\n"
    + _LATEX_RULES + "\n"
    'ORIGIN = "origin": "lecture"|"standard"|"uncertain", "claims": [str]. '
    'FORMULA = {"type":"formula","name":str,"latex":str,"spoken":str|null,"conditions":str|null,"key_result":bool,ORIGIN}. '
    'WORKING = {"type":"derivation"|"example","title":str,"setup":str|null,"steps":[{"why":str (the short line that leads to this '
    'equation),"latex":str,"spoken":str|null,"origin":str|null (only when it differs)}],"key_result":bool (the last step is a final '
    'result),ORIGIN}. '
    'BLOCK = FORMULA, WORKING or one of {"type":"paragraph","text":str,ORIGIN}; '
    '{"type":"bullets"|"numbered","title":str|null,"items":[str],ORIGIN}; '
    '{"type":"table","headers":[str],"rows":[[str]],ORIGIN}; '
    '{"type":"remark","kind":"exam_hint"|"opinion"|"announcement","text":str,"origin":"lecture","claims":[str]} (the only place that '
    "may narrate).\n"
    'Schema: {"title": str, "overview": str (two or three sentences), '
    '"topics": [{"id": str, "idea": {"text": str (one sentence), ORIGIN}, "main_formula": FORMULA|null (null when the topic has none), '
    '"meaning": [BLOCK] (what the formula or idea means, or its expansion), "working": [BLOCK] (the derivation or an example), '
    '"principle": {"name": str, "why": str, ORIGIN}|null, "remarks": [BLOCK]}], '
    '"central_formula": {"name": str, "latex": str, "topic_id": str}|null (the formula the lecture turns on, as written in its topic and in one map node), '
    '"map": {"nodes": [{"id": str, "title": str, "latex": str|null, "topic_id": str|null}], '
    '"links": [{"from": str, "to": str, "why": str}]} (from is the idea needed first, to is the idea that depends on it), '
    '"learning_checklist": [{"id": str, "text": str (a study statement, never a question), "topic_id": str}]}'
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
    # Study notes only: the fixed start of the second request. The checked topic list from the first reply follows it.
    follow_up_instructions: str = ""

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

    follow_up = ""
    if effective_mode == NOTES_MODE:
        instructions = TOPIC_INSTRUCTIONS
        follow_up = NOTES_INSTRUCTIONS + (RECONSTRUCTION_INSTRUCTIONS if effective_reconstruction else "")
    elif effective_mode == "explain":
        instructions = EXPLANATION_INSTRUCTIONS
    else:
        instructions = MAPPER_INSTRUCTIONS

    outgoing = f"{instructions}\n\nLECTURE PASSAGES:\n" + "\n".join(formatted_lines)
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
