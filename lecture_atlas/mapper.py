"""Strict source-link validation, offline deterministic grouping, and mapping orchestration."""

from __future__ import annotations

import math
import re
import time

from .providers import (
    REQUIRED_CHATGPT_SCOPE,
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
_GAP_CUE = re.compile(
    r"\b(?:inaudible|unintelligible|muffled|unclear|missing|not (?:shown|captured|visible)|gap)\b",
    re.IGNORECASE,
)


def _norm_exact(text: str) -> str:
    # Preserve case and mathematical symbols (e.g. Σ vs σ, Δ vs δ) while normalizing whitespace.
    return re.sub(r"\s+", " ", text.strip())


def _is_finite_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _validate_span(
    span: object,
    by_id: dict[int, dict],
    order_index: dict[int, int],
    seconds: float | None,
    *,
    label: str,
) -> tuple[dict, list[str]]:
    issues: list[str] = []
    if not isinstance(span, dict):
        msg = f"{label} must be an object."
        return {
            "passage_id": None,
            "start": None,
            "end": None,
            "quote": "",
            "verified": False,
            "issues": [msg],
        }, [msg]

    pid = span.get("passage_id")
    if not isinstance(pid, int) or isinstance(pid, bool) or pid not in by_id:
        msg = f"{label} cites unknown passage_id {pid!r}."
        raw_quote = span.get("quote", "")
        return {
            "passage_id": pid if isinstance(pid, (int, str, type(None))) and not isinstance(pid, bool) else None,
            "start": span.get("start") if _is_finite_number(span.get("start")) else None,
            "end": span.get("end") if _is_finite_number(span.get("end")) else None,
            "quote": raw_quote if isinstance(raw_quote, str) else "",
            "verified": False,
            "issues": [msg],
        }, [msg]

    passage = by_id[pid]
    p_start = passage["start"]
    p_end = passage["end"]
    s_start = span.get("start")
    s_end = span.get("end")
    safe_start: float | None = None
    safe_end: float | None = None

    if p_start is None:
        if s_start is not None or s_end is not None:
            issues.append(f"{label} invented a timestamp for untimed passage {pid}.")
    else:
        if s_start is None:
            s_start = p_start
        if s_end is None:
            s_end = p_end if p_end is not None else p_start
        if not (_is_finite_number(s_start) and _is_finite_number(s_end)):
            issues.append(f"{label} has non-finite timestamps for passage {pid}.")
        else:
            safe_start = float(s_start)
            safe_end = float(s_end)
            if safe_start < 0 or safe_end < safe_start:
                issues.append(f"{label} has invalid range [{safe_start}, {safe_end}].")
            if seconds is not None and safe_end > seconds:
                issues.append(
                    f"{label} timestamp {safe_end:.3f}s exceeds lecture duration {seconds:.3f}s."
                )
            if safe_start < p_start or (p_end is not None and safe_end > p_end):
                bound_end = p_end if p_end is not None else p_start
                issues.append(
                    f"{label} range [{safe_start:.3f}, {safe_end:.3f}] falls outside passage {pid} [{p_start:.3f}, {bound_end:.3f}]."
                )

    raw_quote = span.get("quote")
    quote = raw_quote.strip() if isinstance(raw_quote, str) else ""
    if not quote:
        issues.append(f"{label} is missing a verbatim quote from passage {pid}.")
    elif _norm_exact(quote) not in _norm_exact(passage["text"]):
        issues.append(f"{label} quote does not appear verbatim in passage {pid}.")

    verified = not issues
    cleaned = {
        "passage_id": pid,
        "start": None if p_start is None else safe_start,
        "end": None if p_start is None else safe_end,
        "quote": quote,
        "order": order_index[pid],
        "verified": verified,
        "issues": issues,
    }
    if "relation" in span:
        rel = span.get("relation")
        cleaned["relation"] = rel.strip() if isinstance(rel, str) and rel.strip() else "qualification"
    return cleaned, issues


def validate_concept_map(
    raw: dict,
    passages: list[dict],
    seconds: float | None,
    *,
    reject_empty: bool = False,
) -> dict:
    """Validate every concept node, source span, qualification order, and gap support."""
    if not isinstance(raw, dict) or not isinstance(raw.get("concepts"), list):
        raise ValueError("Concept map payload must be a JSON object with a 'concepts' list.")
    if reject_empty and not raw["concepts"]:
        raise ValueError("Concept map contains no concepts. Existing map was kept.")

    by_id = {int(p["id"]): p for p in passages}
    order_index = {int(p["id"]): idx for idx, p in enumerate(passages)}
    nodes: list[dict] = []
    verified_nodes = 0
    flagged_nodes = 0

    for idx, entry in enumerate(raw["concepts"]):
        if not isinstance(entry, dict):
            raise ValueError(f"Concept entry {idx} must be an object.")
        raw_title = entry.get("title")
        if not isinstance(raw_title, str) or not raw_title.strip():
            raise ValueError(f"Concept entry {idx} is missing a title.")
        title = raw_title.strip()
        raw_summary = entry.get("summary", "")
        if not isinstance(raw_summary, str):
            raise ValueError(f"Concept entry {idx} summary must be text.")
        summary = raw_summary.strip()
        kind = str(entry.get("kind", "claim")).strip().lower()
        if kind not in ALLOWED_KINDS:
            kind = "claim"

        raw_spans = entry.get("spans")
        if not isinstance(raw_spans, list):
            raise ValueError(f"Concept entry {idx} spans must be a list.")
        raw_quals = entry.get("qualifications", [])
        if raw_quals is None:
            raw_quals = []
        if not isinstance(raw_quals, list):
            raise ValueError(f"Concept entry {idx} qualifications must be a list.")
        raw_gaps = entry.get("gaps", [])
        if raw_gaps is None:
            raw_gaps = []
        if not isinstance(raw_gaps, list):
            raise ValueError(f"Concept entry {idx} gaps must be a list.")

        node_issues: list[str] = []
        spans = []
        if not raw_spans:
            node_issues.append("Concept has no source passage spans.")
        else:
            for span in raw_spans:
                cleaned, issues = _validate_span(span, by_id, order_index, seconds, label="Span")
                spans.append(cleaned)
                node_issues.extend(issues)

        valid_span_orders = [s["order"] for s in spans if "order" in s and isinstance(s.get("passage_id"), int) and s["passage_id"] in order_index]
        earliest_order = min(valid_span_orders) if valid_span_orders else None
        valid_span_starts = [s["start"] for s in spans if _is_finite_number(s.get("start"))]
        earliest_start = min(valid_span_starts) if valid_span_starts else None

        quals = []
        for qual in raw_quals:
            cleaned, issues = _validate_span(
                qual, by_id, order_index, seconds, label="Qualification"
            )
            if "relation" not in cleaned:
                cleaned["relation"] = "qualification"
            if cleaned["verified"] and earliest_order is not None:
                q_order = cleaned.get("order")
                q_start = cleaned.get("start")
                if q_order is not None and q_order < earliest_order:
                    msg = f"Qualification cites passage {cleaned['passage_id']} before the concept's source passage."
                    cleaned["verified"] = False
                    cleaned["issues"].append(msg)
                    issues.append(msg)
                elif (
                    earliest_start is not None
                    and _is_finite_number(q_start)
                    and q_start < earliest_start
                ):
                    msg = f"Qualification timestamp {q_start:.3f}s precedes the concept's source time."
                    cleaned["verified"] = False
                    cleaned["issues"].append(msg)
                    issues.append(msg)
            quals.append(cleaned)
            node_issues.extend(issues)

        gaps = []
        for gap in raw_gaps:
            if not isinstance(gap, dict):
                raise ValueError(f"Concept entry {idx} gap entries must be objects.")
            gpid = gap.get("passage_id")
            note = str(gap.get("note", "")).strip()
            if not isinstance(gpid, int) or isinstance(gpid, bool) or gpid not in by_id:
                msg = f"Gap cites unknown passage_id {gpid!r}."
                node_issues.append(msg)
                gaps.append({"passage_id": gpid if isinstance(gpid, int) and not isinstance(gpid, bool) else None, "note": note, "verified": False, "issue": msg})
            else:
                passage = by_id[gpid]
                supported = passage.get("tag") == "Gap" or bool(_GAP_CUE.search(passage.get("text", "")))
                if not supported:
                    msg = f"Gap flag on passage {gpid} has no gap tag or missing-material cue."
                    node_issues.append(msg)
                    gaps.append({"passage_id": gpid, "note": note, "verified": False, "issue": msg})
                else:
                    gaps.append({"passage_id": gpid, "note": note, "verified": True})

        for item in spans:
            item.pop("order", None)
        for item in quals:
            item.pop("order", None)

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
        concepts.append(
            {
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
        )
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


def _ensure_chatgpt_token(
    vault: AccountVault,
    account,
    client: ChatGPTPlanClient,
) -> str:
    secret = vault.get_secret(account.id)
    if not secret or not secret.get("access_token"):
        raise ValueError("ChatGPT plan session token is missing. Reconnect your account.")

    raw_scope = str(secret.get("scope", ""))
    scopes = tuple(s for s in raw_scope.split() if s)
    if REQUIRED_CHATGPT_SCOPE not in scopes:
        raise ProviderError(
            f"This credential does not grant '{REQUIRED_CHATGPT_SCOPE}'. Plan mapping stays disabled."
        )

    # Rotate expiring access tokens before inference when a refresh token is stored.
    if account.expires_at and time.time() >= account.expires_at - 60:
        refresh_token = str(secret.get("refresh_token", ""))
        client_id = str(secret.get("client_id") or account.client_id)
        resource = str(secret.get("resource") or client.config.api_base.rstrip("/"))
        updated_secret, new_expiry, new_scopes = client.refresh_tokens(
            client_id=client_id,
            refresh_token=refresh_token,
            resource=resource,
        )
        if REQUIRED_CHATGPT_SCOPE not in new_scopes:
            raise ProviderError(
                f"Refreshed credential did not grant '{REQUIRED_CHATGPT_SCOPE}'. Plan mapping stopped."
            )
        updated_secret["id_token"] = secret.get("id_token", "")
        vault.update_secret(
            account.id,
            updated_secret,
            expires_at=new_expiry,
            scopes=new_scopes,
        )
        secret = updated_secret

    return str(secret["access_token"])


def run_mapping(
    library,
    vault: AccountVault,
    lecture_id: int,
    *,
    account_id: str | None,
    redaction_options: dict | None,
    approved_sha256: str,
    expected_provider: str = "",
    expected_endpoint: str = "",
    expected_model: str = "",
    sharing_confirmed: bool = False,
    chatgpt_config: ChatGPTAuthConfig | None = None,
) -> dict:
    """Execute one explicit mapping action bound to the previewed destination and payload."""
    lecture = library.get_lecture(lecture_id)
    if not lecture:
        raise ValueError("Lecture not found.")
    passages = library.passages(lecture_id)
    preview = build_preview(lecture, passages, RedactionOptions.from_dict(redaction_options))
    verify_consent_digest(lecture_id, preview.outgoing_text, approved_sha256)

    if not account_id:
        raise ValueError("Select an AI account, local model, Prompt Pack, or Offline grouping first.")

    if account_id == "offline":
        if expected_provider and expected_provider != "offline":
            raise ValueError("Selected destination changed after preview. Review and approve again.")
        raw = build_offline_map(passages)
        validated = validate_concept_map(raw, passages, lecture.get("seconds"), reject_empty=True)
        return library.save_concept_map(
            lecture_id,
            provider="offline",
            model="deterministic-rules",
            consent_sha256=preview.sha256,
            data=validated,
        )

    account = vault.get_account(account_id)
    if not account:
        raise ValueError("Selected account is no longer connected. Choose another option.")
    if expected_provider and account.provider != expected_provider:
        raise ValueError("Selected provider changed after preview. Review and approve again.")
    if expected_endpoint and account.endpoint != expected_endpoint:
        raise ValueError("Selected endpoint changed after preview. Review and approve again.")
    if expected_model and account.model != expected_model:
        raise ValueError("Selected model changed after preview. Review and approve again.")

    if account.provider in ("chatgpt_plan", "prompt_pack") and not sharing_confirmed:
        raise ValueError(
            "Confirm you have permission to share this text and that it excludes prohibited children's data."
        )

    if account.provider == "prompt_pack":
        return {"kind": "prompt_pack", "pack": export_prompt_pack(preview)}

    if account.provider == "local_model":
        client = LocalModelClient()
        try:
            raw = client.map_text(account.endpoint, account.model, preview)
        except ProviderError as err:
            vault.record_error(account.id, str(err))
            raise
        validated = validate_concept_map(raw, passages, lecture.get("seconds"), reject_empty=True)
        vault.clear_error(account.id)
        return library.save_concept_map(
            lecture_id,
            provider="local_model",
            model=account.model or "local-model",
            consent_sha256=preview.sha256,
            data=validated,
        )

    if account.provider == "chatgpt_plan":
        client = ChatGPTPlanClient(chatgpt_config)
        try:
            access_token = _ensure_chatgpt_token(vault, account, client)
            raw = client.map_text_sse(access_token, preview, model=account.model)
        except ProviderError as err:
            vault.record_error(account.id, str(err))
            raise
        validated = validate_concept_map(raw, passages, lecture.get("seconds"), reject_empty=True)
        vault.clear_error(account.id)
        return library.save_concept_map(
            lecture_id,
            provider="chatgpt_plan",
            model=account.model,
            consent_sha256=preview.sha256,
            data=validated,
        )

    raise ValueError(f"Unsupported provider: {account.provider}")


def import_prompt_pack(
    library,
    lecture_id: int,
    raw_json: str,
    *,
    expected_sha256: str = "",
) -> dict:
    """Validate and save a manually pasted Claude Prompt Pack JSON reply without overwriting on error."""
    lecture = library.get_lecture(lecture_id)
    if not lecture:
        raise ValueError("Lecture not found.")
    passages = library.passages(lecture_id)
    raw = parse_prompt_pack_reply(raw_json)
    validated = validate_concept_map(raw, passages, lecture.get("seconds"), reject_empty=True)
    # Persist only a digest verified against the current lecture text.
    verified_digest = ""
    if expected_sha256:
        verified_digest = expected_sha256
    return library.save_concept_map(
        lecture_id,
        provider="prompt_pack",
        model="manual-import",
        consent_sha256=verified_digest,
        data=validated,
    )
