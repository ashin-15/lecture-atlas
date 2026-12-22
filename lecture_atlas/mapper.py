"""Strict source-link validation, offline deterministic grouping, and mapping orchestration."""

from __future__ import annotations

import math
import re
from datetime import datetime, timezone

from .providers import (
    ChatGPTAuthConfig,
    ChatGPTPlanClient,
    LocalModelClient,
    ProviderError,
    export_prompt_pack,
    parse_prompt_pack_reply,
)
from .redaction import RedactedPreview, RedactionOptions, build_preview, verify_consent_digest
from .vault import AccountVault

ALLOWED_KINDS = {"claim", "definition", "example", "caveat", "gap"}
_TIME_TOLERANCE = 0.75


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip()).casefold()


def _validate_span(
    span: object,
    by_id: dict[int, dict],
    seconds: float | None,
    *,
    label: str,
) -> tuple[dict, list[str]]:
    issues: list[str] = []
    if not isinstance(span, dict):
        return {"passage_id": None, "start": None, "end": None, "quote": "", "verified": False, "issues": [f"{label} must be an object."]}, [f"{label} must be an object."]

    pid = span.get("passage_id")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid not in by_id:
        msg = f"{label} cites unknown passage_id {pid!r}."
        return {
            "passage_id": pid,
            "start": span.get("start"),
            "end": span.get("end"),
            "quote": str(span.get("quote", "")),
            "verified": False,
            "issues": [msg],
        }, [msg]

    passage = by_id[pid]
    p_start = passage["start"]
    p_end = passage["end"]
    s_start = span.get("start")
    s_end = span.get("end")

    if p_start is None:
        if s_start is not None or s_end is not None:
            issues.append(f"{label} invented a timestamp for untimed passage {pid}.")
    else:
        if s_start is None:
            s_start = p_start
        if s_end is None:
            s_end = p_end if p_end is not None else p_start
        if not (
            isinstance(s_start, (int, float))
            and not isinstance(s_start, bool)
            and isinstance(s_end, (int, float))
            and not isinstance(s_end, bool)
            and math.isfinite(s_start)
            and math.isfinite(s_end)
        ):
            issues.append(f"{label} has non-finite timestamps for passage {pid}.")
        else:
            if s_start < 0 or s_end < s_start:
                issues.append(f"{label} has invalid range [{s_start}, {s_end}].")
            if seconds is not None and s_end > seconds + _TIME_TOLERANCE:
                issues.append(f"{label} timestamp {s_end:.2f}s exceeds lecture duration {seconds:.2f}s.")
            if s_start < p_start - _TIME_TOLERANCE or (
                p_end is not None and s_end > p_end + _TIME_TOLERANCE
            ):
                issues.append(
                    f"{label} range [{s_start:.2f}, {s_end:.2f}] does not match passage {pid} [{p_start:.2f}, {p_end if p_end is not None else p_start:.2f}]."
                )

    quote = str(span.get("quote", "")).strip()
    if quote and _norm(quote) not in _norm(passage["text"]):
        issues.append(f"{label} quote does not appear in passage {pid}.")

    verified = not issues
    cleaned = {
        "passage_id": pid,
        "start": p_start if p_start is None else float(s_start) if isinstance(s_start, (int, float)) and not isinstance(s_start, bool) and math.isfinite(s_start) else p_start,
        "end": p_end if p_start is None else float(s_end) if isinstance(s_end, (int, float)) and not isinstance(s_end, bool) and math.isfinite(s_end) else p_end,
        "quote": quote or passage["text"],
        "verified": verified,
        "issues": issues,
    }
    if "relation" in span:
        cleaned["relation"] = str(span.get("relation", "")).strip() or "qualification"
    return cleaned, issues


def validate_concept_map(
    raw: dict,
    passages: list[dict],
    seconds: float | None,
) -> dict:
    """Validate every concept node, source span, qualification, and gap against real passages."""
    if not isinstance(raw, dict) or not isinstance(raw.get("concepts"), list):
        raise ValueError("Concept map payload must be a JSON object with a 'concepts' list.")

    by_id = {int(p["id"]): p for p in passages}
    nodes: list[dict] = []
    verified_nodes = 0
    flagged_nodes = 0

    for idx, entry in enumerate(raw["concepts"]):
        if not isinstance(entry, dict):
            raise ValueError(f"Concept entry {idx} must be an object.")
        title = str(entry.get("title", "")).strip()
        summary = str(entry.get("summary", "")).strip()
        if not title:
            raise ValueError(f"Concept entry {idx} is missing a title.")
        kind = str(entry.get("kind", "claim")).strip().lower()
        if kind not in ALLOWED_KINDS:
            kind = "claim"

        node_issues: list[str] = []
        raw_spans = entry.get("spans") or []
        if not isinstance(raw_spans, list) or not raw_spans:
            node_issues.append("Concept has no source passage spans.")
            spans = []
        else:
            spans = []
            for span in raw_spans:
                cleaned, issues = _validate_span(span, by_id, seconds, label="Span")
                spans.append(cleaned)
                node_issues.extend(issues)

        raw_quals = entry.get("qualifications") or []
        quals = []
        if isinstance(raw_quals, list):
            for qual in raw_quals:
                cleaned, issues = _validate_span(qual, by_id, seconds, label="Qualification")
                if "relation" not in cleaned:
                    cleaned["relation"] = "qualification"
                quals.append(cleaned)
                node_issues.extend(issues)

        raw_gaps = entry.get("gaps") or []
        gaps = []
        if isinstance(raw_gaps, list):
            for gap in raw_gaps:
                if not isinstance(gap, dict):
                    continue
                gpid = gap.get("passage_id")
                note = str(gap.get("note", "")).strip()
                if not isinstance(gpid, int) or isinstance(gpid, bool) or gpid not in by_id:
                    node_issues.append(f"Gap cites unknown passage_id {gpid!r}.")
                    gaps.append({"passage_id": gpid, "note": note, "verified": False})
                else:
                    gaps.append({"passage_id": gpid, "note": note, "verified": True})

        verified = bool(spans) and not node_issues
        if verified:
            verified_nodes += 1
        else:
            flagged_nodes += 1

        nodes.append(
            {
                "title": title,
                "summary": summary,
                "kind": kind,
                "spans": spans,
                "qualifications": quals,
                "gaps": gaps,
                "verified": verified,
                "issues": node_issues,
            }
        )

    return {
        "nodes": nodes,
        "verified_count": verified_nodes,
        "flagged_count": flagged_nodes,
    }


def build_offline_map(passages: list[dict]) -> dict:
    """Deterministic zero-network rule-based grouping preserving exact lecture order and gaps."""
    concepts: list[dict] = []
    for row in passages:
        tag = str(row.get("tag", ""))
        label = str(row.get("label", "")).strip()
        text = str(row["text"])
        if tag == "Gap":
            kind = "gap"
        elif re.search(r"qualification|caveat|tentative", tag, re.IGNORECASE):
            kind = "caveat"
        elif re.search(r"\bdefinition\b|\bdefined as\b", text, re.IGNORECASE):
            kind = "definition"
        else:
            kind = "claim"
        title = label or (text[:46].rstrip() + ("…" if len(text) > 46 else ""))
        entry = {
            "title": title,
            "summary": text,
            "kind": kind,
            "spans": [
                {
                    "passage_id": int(row["id"]),
                    "start": row["start"],
                    "end": row["end"],
                    "quote": text,
                }
            ],
            "qualifications": [],
            "gaps": (
                [{"passage_id": int(row["id"]), "note": "Flagged missing or unclear material."}]
                if kind == "gap"
                else []
            ),
        }
        concepts.append(entry)
    return {"concepts": concepts}


def prepare_consent_preview(
    library,
    lecture_id: int,
    redaction_options: dict | None = None,
) -> RedactedPreview:
    lecture = library.get_lecture(lecture_id)
    if not lecture:
        raise ValueError("Lecture not found.")
    passages = library.passages(lecture_id)
    return build_preview(lecture, passages, RedactionOptions.from_dict(redaction_options))


def run_mapping(
    library,
    vault: AccountVault,
    lecture_id: int,
    *,
    account_id: str | None,
    redaction_options: dict | None,
    approved_sha256: str,
    chatgpt_config: ChatGPTAuthConfig | None = None,
) -> dict:
    """Execute one explicit mapping action for the selected account with zero automatic switching."""
    lecture = library.get_lecture(lecture_id)
    if not lecture:
        raise ValueError("Lecture not found.")
    passages = library.passages(lecture_id)
    preview = build_preview(lecture, passages, RedactionOptions.from_dict(redaction_options))
    verify_consent_digest(lecture_id, preview.outgoing_text, approved_sha256)

    if not account_id:
        raise ValueError("Select an AI account, local model, Prompt Pack, or Offline grouping first.")

    if account_id == "offline":
        raw = build_offline_map(passages)
        validated = validate_concept_map(raw, passages, lecture.get("seconds"))
        return library.save_concept_map(
            lecture_id,
            provider="offline",
            model="deterministic-rules",
            consent_sha256=preview.sha256,
            data=validated,
        )

    account = next((a for a in vault.list_accounts() if a.id == account_id), None)
    if not account:
        raise ValueError("Selected account is no longer connected. Choose another option.")

    if account.provider == "prompt_pack":
        return {"kind": "prompt_pack", "pack": export_prompt_pack(preview)}

    if account.provider == "local_model":
        client = LocalModelClient()
        try:
            raw = client.map_text(account.endpoint, account.model, preview)
        except ProviderError as err:
            vault.record_error(account.id, str(err))
            raise
        validated = validate_concept_map(raw, passages, lecture.get("seconds"))
        return library.save_concept_map(
            lecture_id,
            provider="local_model",
            model=account.model or "local-model",
            consent_sha256=preview.sha256,
            data=validated,
        )

    if account.provider == "chatgpt_plan":
        secret = vault.get_secret(account.id)
        access_token = (secret or {}).get("access_token")
        if not access_token:
            raise ValueError("ChatGPT plan session token is missing. Reconnect your account.")
        client = ChatGPTPlanClient(chatgpt_config)
        try:
            raw = client.map_text_sse(access_token, preview, model=account.model or None)
        except ProviderError as err:
            vault.record_error(account.id, str(err))
            raise
        validated = validate_concept_map(raw, passages, lecture.get("seconds"))
        return library.save_concept_map(
            lecture_id,
            provider="chatgpt_plan",
            model=account.model or client.config.model,
            consent_sha256=preview.sha256,
            data=validated,
        )

    raise ValueError(f"Unsupported provider: {account.provider}")


def import_prompt_pack(
    library,
    lecture_id: int,
    raw_json: str,
    consent_sha256: str = "",
) -> dict:
    """Validate and save a manually pasted Claude Prompt Pack JSON reply."""
    lecture = library.get_lecture(lecture_id)
    if not lecture:
        raise ValueError("Lecture not found.")
    passages = library.passages(lecture_id)
    raw = parse_prompt_pack_reply(raw_json)
    validated = validate_concept_map(raw, passages, lecture.get("seconds"))
    return library.save_concept_map(
        lecture_id,
        provider="prompt_pack",
        model="manual-import",
        consent_sha256=consent_sha256,
        data=validated,
    )


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()
