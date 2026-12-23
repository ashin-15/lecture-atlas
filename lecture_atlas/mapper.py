"""Strict source-link validation, offline deterministic grouping, and mapping orchestration."""

from __future__ import annotations

import math
import re
import time

from .models import Passage, annotate
from .audio_notes import (
    GEMMA_MODEL_LABEL,
    AudioNotesError,
    LocalGemmaAudioClient,
    ManagedLlamaServer,
    _is_managed_pair_path,
    build_clip_prompt,
    compute_coverage,
    derive_excluded_audio_ranges,
    extract_clip_wav_bytes,
    find_local_gemma_status,
    merge_clip_results,
    pair_model_label,
    plan_audio_clips,
    probe_audio_capability,
)
from .gemma_download import GemmaDownloader, GemmaDownloadError
from .providers import (
    REQUIRED_CHATGPT_SCOPE,
    ChatGPTAuthConfig,
    ChatGPTPlanClient,
    LocalModelClient,
    ProviderError,
    export_prompt_pack,
    parse_prompt_pack_reply,
)
from .redaction import (
    JOINT_AUDIO_CLIP_INSTRUCTIONS,
    RECONSTRUCTION_INSTRUCTIONS,
    RedactedPreview,
    RedactionOptions,
    build_preview,
    is_redaction_placeholder,
    redact_text,
    verify_consent_digest,
)
from .reconstruction import (
    RECONSTRUCTION_LABEL,
    ReconstructedStep,
    ReconstructionCandidate,
    SourceAnchor,
    filter_for_surface,
    validate_reconstruction,
)
from .vault import AccountVault

ALLOWED_KINDS = {"claim", "definition", "example", "caveat", "gap"}
ALLOWED_STEP_KINDS = {"transition", "step", "result", "gap", "caveat", "unclear"}
ALLOWED_NOTE_ITEM_KINDS = {
    "definition", "formula", "derivation", "example", "explanation",
    "caveat", "gap", "unclear", "conflict",
}
ALLOWED_RELATION_KINDS = {"builds_on", "qualifies", "contrasts", "sequence"}
_QUESTION_START_RE = re.compile(
    r"^\s*(?:can|could|would|should|do|does|did|is|are|was|were|what|why|how|when|where|which|who|prove|show|find|calculate|solve|quiz)\b",
    re.IGNORECASE,
)
ALLOWED_MATH_OPERATORS = {
    "=", "≠", "≈", "≡", "<", ">", "≤", "≥", "+", "-", "−", "±", "∓",
    "×", "·", "÷", "/", "(", ")", "[", "]", "{", "}", ",", ".", ";", ":",
    "∫", "∑", "∏", "∞", "→", "⇒", "⇔", "∂", "∇", "√", "∈", "∉", "⊂", "⊆",
    "|", "‖", "!", "′", "'",
}
MAX_MATH_DEPTH = 12
MAX_MATH_NODES = 120
MAX_MATH_TEXT_LEN = 240


def _norm_exact(text: str) -> str:
    # Preserve case and mathematical symbols (e.g. Σ vs σ, Δ vs δ) while normalizing whitespace.
    return re.sub(r"\s+", " ", text.strip())


def _is_finite_number(value: object) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _passage_supports_gap(passage: dict) -> bool:
    if passage.get("tag") == "Gap":
        return True
    annotated = annotate(Passage(text=str(passage.get("text", "")), start=passage.get("start"), end=passage.get("end")))
    return annotated.tag == "Gap"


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
    elif is_redaction_placeholder(quote):
        issues.append(f"{label} cannot use a redaction placeholder as evidence from passage {pid}.")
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
        "issues": list(issues),
    }
    if "relation" in span:
        rel = span.get("relation")
        cleaned["relation"] = rel.strip() if isinstance(rel, str) and rel.strip() else "qualification"
    return cleaned, issues


def _clean_math_node(node: object, *, depth: int, counter: list[int]) -> dict:
    if depth > MAX_MATH_DEPTH:
        raise ValueError("Math expression exceeds maximum nesting depth.")
    counter[0] += 1
    if counter[0] > MAX_MATH_NODES:
        raise ValueError("Math expression exceeds maximum node count.")
    if not isinstance(node, dict):
        raise ValueError("Math AST node must be an object.")
    ntype = node.get("type")
    if ntype in ("mi", "mn", "mtext"):
        val = node.get("value")
        if not isinstance(val, str) or not val.strip() or len(val) > 80:
            raise ValueError(f"Math {ntype} node must have a short non-empty text value.")
        return {"type": ntype, "value": val}
    if ntype == "mo":
        val = node.get("value")
        if not isinstance(val, str) or val.strip() not in ALLOWED_MATH_OPERATORS:
            raise ValueError(f"Disallowed math operator {val!r}.")
        return {"type": "mo", "value": val.strip()}
    if ntype == "mrow":
        items = node.get("items")
        if not isinstance(items, list) or not items:
            raise ValueError("Math mrow node must contain a non-empty items list.")
        return {"type": "mrow", "items": [_clean_math_node(i, depth=depth + 1, counter=counter) for i in items]}
    if ntype == "mfrac":
        return {
            "type": "mfrac",
            "num": _clean_math_node(node.get("num"), depth=depth + 1, counter=counter),
            "den": _clean_math_node(node.get("den"), depth=depth + 1, counter=counter),
        }
    if ntype == "msub":
        return {
            "type": "msub",
            "base": _clean_math_node(node.get("base"), depth=depth + 1, counter=counter),
            "sub": _clean_math_node(node.get("sub"), depth=depth + 1, counter=counter),
        }
    if ntype == "msup":
        return {
            "type": "msup",
            "base": _clean_math_node(node.get("base"), depth=depth + 1, counter=counter),
            "sup": _clean_math_node(node.get("sup"), depth=depth + 1, counter=counter),
        }
    if ntype == "msubsup":
        return {
            "type": "msubsup",
            "base": _clean_math_node(node.get("base"), depth=depth + 1, counter=counter),
            "sub": _clean_math_node(node.get("sub"), depth=depth + 1, counter=counter),
            "sup": _clean_math_node(node.get("sup"), depth=depth + 1, counter=counter),
        }
    if ntype == "int":
        cleaned = {
            "type": "int",
            "body": _clean_math_node(node.get("body"), depth=depth + 1, counter=counter),
        }
        if node.get("lower") is not None:
            cleaned["lower"] = _clean_math_node(node.get("lower"), depth=depth + 1, counter=counter)
        if node.get("upper") is not None:
            cleaned["upper"] = _clean_math_node(node.get("upper"), depth=depth + 1, counter=counter)
        return cleaned
    if ntype == "parens":
        return {
            "type": "parens",
            "inner": _clean_math_node(node.get("inner"), depth=depth + 1, counter=counter),
        }
    if ntype == "cases":
        rows = node.get("rows")
        if not isinstance(rows, list) or not rows:
            raise ValueError("Math cases node must contain a non-empty rows list.")
        cleaned_rows = []
        for row in rows:
            if not isinstance(row, dict):
                raise ValueError("Math cases row must be an object.")
            cleaned_rows.append(
                {
                    "expr": _clean_math_node(row.get("expr"), depth=depth + 1, counter=counter),
                    "cond": _clean_math_node(row.get("cond"), depth=depth + 1, counter=counter),
                }
            )
        return {"type": "cases", "rows": cleaned_rows}
    raise ValueError(f"Unsupported math AST node type {ntype!r}.")


def validate_math_ast(raw_math: object) -> tuple[dict | None, list[str]]:
    """Validate structured math AST payload for safe local MathML rendering."""
    if raw_math is None:
        return None, []
    if not isinstance(raw_math, dict):
        return None, ["Math payload must be an object."]
    plain_text = raw_math.get("text")
    spoken = raw_math.get("spoken")
    if not isinstance(plain_text, str) or not plain_text.strip() or len(plain_text) > MAX_MATH_TEXT_LEN:
        return None, ["Math payload requires a short non-empty plain-text fallback."]
    if not isinstance(spoken, str) or not spoken.strip() or len(spoken) > MAX_MATH_TEXT_LEN * 2:
        spoken_clean = plain_text.strip()
    else:
        spoken_clean = spoken.strip()
    try:
        expr = _clean_math_node(raw_math.get("expr"), depth=0, counter=[0])
    except ValueError as err:
        return None, [str(err)]
    return {
        "expr": expr,
        "text": plain_text.strip(),
        "spoken": spoken_clean,
        "boxed": bool(raw_math.get("boxed", False)),
    }, []


def _validate_step(
    step: object,
    by_id: dict[int, dict],
    order_index: dict[int, int],
    seconds: float | None,
    *,
    concept_idx: int,
    step_idx: int,
    default_attribution: str = "paraphrase",
) -> tuple[dict, list[str]]:
    label = f"Step {step_idx + 1}"
    if not isinstance(step, dict):
        raise ValueError(f"Concept entry {concept_idx} {label.lower()} must be an object.")
    raw_kind = str(step.get("kind", "step")).strip().lower()
    issues: list[str] = []
    if raw_kind not in ALLOWED_STEP_KINDS:
        issues.append(f"{label} has unsupported kind {raw_kind!r}.")
        kind = "step"
    else:
        kind = raw_kind

    raw_text = step.get("text")
    if not isinstance(raw_text, str) or not raw_text.strip():
        issues.append(f"{label} is missing explanation text.")
        text = ""
    else:
        text = raw_text.strip()

    raw_sources = step.get("sources")
    if raw_sources is None:
        raw_sources = []
    if not isinstance(raw_sources, list):
        raise ValueError(f"Concept entry {concept_idx} {label.lower()} sources must be a list.")

    sources: list[dict] = []
    if not raw_sources:
        issues.append(f"{label} has no cited source passages.")
    else:
        for src in raw_sources:
            cleaned_src, src_issues = _validate_span(
                src, by_id, order_index, seconds, label=f"{label} source"
            )
            cleaned_src.pop("order", None)
            sources.append(cleaned_src)
            issues.extend(src_issues)

    verified_sources = [s for s in sources if s["verified"]]
    if kind == "gap" and not any(
        isinstance(s.get("passage_id"), int)
        and s["passage_id"] in by_id
        and _passage_supports_gap(by_id[s["passage_id"]])
        for s in verified_sources
    ):
        issues.append(f"{label} marked as gap has no supported gap passage.")

    math_obj = None
    if step.get("math") is not None:
        math_obj, math_issues = validate_math_ast(step.get("math"))
        issues.extend(math_issues)

    verified = bool(text) and bool(sources) and not issues
    withheld = (kind in ("step", "result")) and not verified_sources

    if kind == "gap":
        attribution = "gap"
    elif kind == "unclear":
        attribution = "unclear"
    elif default_attribution == "excerpt" and verified_sources and any(
        _norm_exact(text) == _norm_exact(s["quote"]) for s in verified_sources
    ):
        attribution = "excerpt"
    elif text and verified_sources and any(
        _norm_exact(text) == _norm_exact(s["quote"]) for s in verified_sources
    ):
        attribution = "verbatim"
    else:
        attribution = "paraphrase"

    cleaned = {
        "kind": kind,
        "text": text,
        "attribution": attribution,
        "sources": sources,
        "verified": verified,
        "withheld": withheld,
        "issues": issues,
    }
    if math_obj is not None:
        cleaned["math"] = math_obj
    return cleaned, issues


def validate_concept_map(
    raw: dict,
    passages: list[dict],
    seconds: float | None,
    *,
    reject_empty: bool = False,
    reject_unverified: bool = False,
    default_attribution: str = "paraphrase",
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

        verified_spans = [s for s in spans if s["verified"]]
        earliest_order = min((s["order"] for s in verified_spans), default=None)
        earliest_start = min(
            (s["start"] for s in verified_spans if _is_finite_number(s.get("start"))),
            default=None,
        )

        if kind == "gap" and not any(
            isinstance(s.get("passage_id"), int) and s["passage_id"] in by_id and _passage_supports_gap(by_id[s["passage_id"]])
            for s in verified_spans
        ):
            node_issues.append("Concept marked as gap has no supported gap passage.")

        quals = []
        for qual in raw_quals:
            cleaned, issues = _validate_span(
                qual, by_id, order_index, seconds, label="Qualification"
            )
            if "relation" not in cleaned:
                cleaned["relation"] = "qualification"
            if cleaned["verified"]:
                if earliest_order is None:
                    order_msg = "Qualification has no verified source passage to qualify."
                    cleaned["verified"] = False
                    cleaned["issues"].append(order_msg)
                    issues = [*issues, order_msg]
                else:
                    q_order = cleaned.get("order")
                    q_start = cleaned.get("start")
                    order_msg = None
                    if q_order is not None and q_order < earliest_order:
                        order_msg = f"Qualification cites passage {cleaned['passage_id']} before the concept's source passage."
                    elif (
                        earliest_start is not None
                        and _is_finite_number(q_start)
                        and q_start < earliest_start
                    ):
                        order_msg = f"Qualification timestamp {q_start:.3f}s precedes the concept's source time."
                    elif q_order == earliest_order and (
                        earliest_start is None
                        or not _is_finite_number(q_start)
                        or q_start <= earliest_start
                    ):
                        order_msg = f"Qualification on passage {cleaned['passage_id']} does not cite a later occurrence."
                    if order_msg:
                        cleaned["verified"] = False
                        cleaned["issues"].append(order_msg)
                        issues = [*issues, order_msg]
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
                if not _passage_supports_gap(by_id[gpid]):
                    msg = f"Gap flag on passage {gpid} has no gap tag or missing-material cue."
                    node_issues.append(msg)
                    gaps.append({"passage_id": gpid, "note": note, "verified": False, "issue": msg})
                else:
                    gaps.append({"passage_id": gpid, "note": note, "verified": True})

        for item in spans:
            item.pop("order", None)
        for item in quals:
            item.pop("order", None)

        raw_steps = entry.get("steps")
        has_steps = raw_steps is not None
        cleaned_steps: list[dict] = []
        if has_steps:
            if not isinstance(raw_steps, list):
                raise ValueError(f"Concept entry {idx} steps must be a list.")
            for step_idx, step in enumerate(raw_steps):
                cleaned_step, step_issues = _validate_step(
                    step,
                    by_id,
                    order_index,
                    seconds,
                    concept_idx=idx,
                    step_idx=step_idx,
                    default_attribution=default_attribution,
                )
                cleaned_steps.append(cleaned_step)
                node_issues.extend(step_issues)

        verified = bool(spans) and not node_issues
        if verified:
            verified_nodes += 1
        else:
            flagged_nodes += 1

        node_record = {
            "title": title,
            "summary": summary,
            "kind": kind,
            "spans": spans,
            "qualifications": quals,
            "gaps": gaps,
            "verified": verified,
            "issues": node_issues,
        }
        if has_steps:
            node_record["steps"] = cleaned_steps
        nodes.append(node_record)

    if reject_unverified and flagged_nodes > 0:
        first_issue = next((n["issues"][0] for n in nodes if n["issues"]), "Unverified source link.")
        raise ValueError(f"Rejected Prompt Pack reply: {first_issue} Existing map was kept.")

    return {
        "nodes": nodes,
        "verified_count": verified_nodes,
        "flagged_count": flagged_nodes,
    }


def build_offline_map(passages: list[dict], *, include_explanations: bool = False) -> dict:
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
        span = {
            "passage_id": int(row["id"]),
            "start": row["start"],
            "end": row["end"],
            "quote": text,
        }
        node = {
            "title": title,
            "summary": text,
            "kind": kind,
            "spans": [span],
            "qualifications": [],
            "gaps": (
                [{"passage_id": int(row["id"]), "note": "Flagged missing or unclear material."}]
                if kind == "gap"
                else []
            ),
        }
        if include_explanations:
            step_kind = "gap" if kind == "gap" else "caveat" if kind == "caveat" else "step"
            node["steps"] = [
                {
                    "kind": step_kind,
                    "text": text,
                    "sources": [dict(span)],
                }
            ]
        concepts.append(node)
    return {"concepts": concepts}


def prepare_consent_preview(
    library,
    lecture_id: int,
    redaction_options: dict | None = None,
    *,
    account_id: str = "",
    provider: str = "",
    endpoint: str = "",
    model: str = "",
    include_explanations: bool = False,
) -> RedactedPreview:
    lecture = library.get_lecture(lecture_id)
    if not lecture:
        raise ValueError("Lecture not found.")
    passages = library.passages(lecture_id)
    return build_preview(
        lecture,
        passages,
        RedactionOptions.from_dict(redaction_options),
        account_id=account_id,
        provider=provider,
        endpoint=endpoint,
        model=model,
        include_explanations=include_explanations,
    )


def _ensure_chatgpt_token(
    vault: AccountVault,
    account,
    client: ChatGPTPlanClient,
) -> str:
    with vault.session_lock(account.id):
        current = vault.get_account(account.id)
        if not current:
            raise ValueError("Selected account was disconnected. Choose another option.")
        secret = vault.get_secret(account.id)
        if not secret or not secret.get("access_token"):
            raise ValueError("ChatGPT plan session token is missing. Reconnect your account.")

        raw_scope = str(secret.get("scope", ""))
        scopes = tuple(s for s in raw_scope.split() if s)
        if REQUIRED_CHATGPT_SCOPE not in scopes:
            raise ProviderError(
                f"This credential does not grant '{REQUIRED_CHATGPT_SCOPE}'. Plan mapping stays disabled."
            )

        if current.expires_at and time.time() >= current.expires_at - 60:
            refresh_token = str(secret.get("refresh_token", ""))
            client_id = str(secret.get("client_id") or current.client_id)
            resource = client.config.resource
            updated_secret, new_expiry, new_scopes = client.refresh_tokens(
                client_id=client_id,
                refresh_token=refresh_token,
                resource=resource,
            )
            updated_secret["id_token"] = secret.get("id_token", "")
            vault.update_secret(
                account.id,
                updated_secret,
                expires_at=new_expiry,
                scopes=new_scopes,
            )
            if REQUIRED_CHATGPT_SCOPE not in new_scopes:
                raise ProviderError(
                    f"Refreshed credential did not grant '{REQUIRED_CHATGPT_SCOPE}'. Reconnect your account."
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
    expected_provider: str,
    expected_endpoint: str = "",
    expected_model: str = "",
    sharing_confirmed: bool = False,
    chatgpt_config: ChatGPTAuthConfig | None = None,
    include_explanations: bool = False,
) -> dict:
    """Execute one explicit mapping action bound to the previewed destination and payload."""
    lecture = library.get_lecture(lecture_id)
    if not lecture:
        raise ValueError("Lecture not found.")
    passages = library.passages(lecture_id)
    preview = build_preview(
        lecture,
        passages,
        RedactionOptions.from_dict(redaction_options),
        account_id=account_id or "",
        provider=expected_provider,
        endpoint=expected_endpoint,
        model=expected_model,
        include_explanations=include_explanations,
    )
    verify_consent_digest(
        lecture_id,
        preview.outgoing_text,
        approved_sha256,
        account_id=account_id or "",
        provider=expected_provider,
        endpoint=expected_endpoint,
        model=expected_model,
        include_explanations=include_explanations,
    )

    if not account_id:
        raise ValueError("Select an AI account, local model, Prompt Pack, or Offline grouping first.")

    if account_id == "offline":
        if expected_provider != "offline":
            raise ValueError("Selected destination changed after preview. Review and approve again.")
        raw = build_offline_map(passages, include_explanations=include_explanations)
        validated = validate_concept_map(
            raw,
            passages,
            lecture.get("seconds"),
            reject_empty=True,
            default_attribution="excerpt",
        )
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
    if account.provider != expected_provider:
        raise ValueError("Selected provider changed after preview. Review and approve again.")
    if account.provider == "local_model" and (not expected_endpoint or account.endpoint != expected_endpoint):
        raise ValueError("Selected local endpoint changed after preview. Review and approve again.")
    if account.provider in ("chatgpt_plan", "local_model") and (not expected_model or account.model != expected_model):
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
    server_consent_sha256: str = "",
) -> dict:
    """Validate and save a manually pasted Prompt Pack reply; reject fabricated links before save."""
    lecture = library.get_lecture(lecture_id)
    if not lecture:
        raise ValueError("Lecture not found.")
    passages = library.passages(lecture_id)
    raw = parse_prompt_pack_reply(raw_json)
    validated = validate_concept_map(
        raw,
        passages,
        lecture.get("seconds"),
        reject_empty=True,
        reject_unverified=True,
    )
    return library.save_concept_map(
        lecture_id,
        provider="prompt_pack",
        model="manual-import",
        consent_sha256=server_consent_sha256,
        data=validated,
    )


def _validate_note_item(
    item: object,
    by_id: dict[int, dict],
    order_index: dict[int, int],
    seconds: float | None,
    *,
    section_title: str,
    item_idx: int,
    default_attribution: str = "paraphrase",
) -> tuple[dict, list[str]]:
    label = f"{section_title} item {item_idx + 1}"
    issues: list[str] = []
    if not isinstance(item, dict):
        raise ValueError(f"{label} must be an object.")
    raw_kind = str(item.get("kind", "explanation")).strip().lower()
    if raw_kind not in ALLOWED_NOTE_ITEM_KINDS:
        issues.append(f"{label} has unsupported kind {raw_kind!r}.")
        kind = "explanation"
    else:
        kind = raw_kind
    raw_text = item.get("text")
    text = raw_text.strip() if isinstance(raw_text, str) else ""
    if not text:
        issues.append(f"{label} is missing text.")

    raw_sources = item.get("sources")
    if raw_sources is None:
        raw_sources = []
    if not isinstance(raw_sources, list):
        raise ValueError(f"{label} sources must be a list.")

    sources: list[dict] = []
    if not raw_sources:
        issues.append(f"{label} has no cited source passages.")
    else:
        for src in raw_sources:
            cleaned_src, src_issues = _validate_span(
                src, by_id, order_index, seconds, label=f"{label} source"
            )
            cleaned_src.pop("order", None)
            sources.append(cleaned_src)
            issues.extend(src_issues)

    verified_sources = [s for s in sources if s["verified"]]
    if kind == "gap" and not any(
        isinstance(s.get("passage_id"), int)
        and s["passage_id"] in by_id
        and _passage_supports_gap(by_id[s["passage_id"]])
        for s in verified_sources
    ):
        issues.append(f"{label} marked as gap has no supported gap passage.")

    math_obj = None
    if item.get("math") is not None:
        math_obj, math_issues = validate_math_ast(item.get("math"))
        issues.extend(math_issues)

    conflict_obj = None
    if kind == "conflict" or isinstance(item.get("conflict"), dict):
        raw_cf = item.get("conflict") if isinstance(item.get("conflict"), dict) else {}
        conflict_obj = {
            "transcript_reading": str(raw_cf.get("transcript_reading", "")).strip(),
            "audio_reading": str(raw_cf.get("audio_reading", "")).strip(),
            "note": str(raw_cf.get("note", "")).strip(),
        }

    verified = bool(text) and bool(sources) and not issues
    withheld = kind not in ("gap", "unclear", "conflict") and not verified_sources

    if kind == "gap":
        attribution = "gap"
    elif kind == "unclear":
        attribution = "unclear"
    elif kind == "conflict":
        attribution = "conflict"
    elif default_attribution == "excerpt" and verified_sources and any(
        _norm_exact(text) == _norm_exact(s["quote"]) for s in verified_sources
    ):
        attribution = "excerpt"
    elif text and verified_sources and any(
        _norm_exact(text) == _norm_exact(s["quote"]) for s in verified_sources
    ):
        attribution = "verbatim"
    else:
        attribution = "paraphrase"

    cleaned = {
        "kind": kind,
        "text": text,
        "attribution": attribution,
        "sources": sources,
        "verified": verified,
        "withheld": withheld,
        "issues": issues,
    }
    if math_obj is not None:
        cleaned["math"] = math_obj
    if conflict_obj is not None:
        cleaned["conflict"] = conflict_obj
    return cleaned, issues


def _build_source_anchor(
    raw_anchor: object,
    by_id: dict[int, dict],
    order_index: dict[int, int],
    seconds: float | None,
    conflict_pids: set[int],
    *,
    field_label: str,
) -> tuple[SourceAnchor | None, dict | None, list[str]]:
    if raw_anchor is None:
        return None, None, []
    if not isinstance(raw_anchor, dict):
        return None, None, [f"{field_label} must be an object."]
    pid = raw_anchor.get("passage_id")
    quote_raw = str(raw_anchor.get("quote", "")).strip()
    expr_raw = str(raw_anchor.get("expression", "")).strip()
    anchor_id = str(raw_anchor.get("anchor_id", "")).strip()
    example_id = str(raw_anchor.get("example_id", "")).strip()

    span_issues: list[str] = []
    span_info: dict | None = None
    verified_span = False
    resolved_order = -1
    start_time = raw_anchor.get("start")
    end_time = raw_anchor.get("end")
    is_gap_only = bool(raw_anchor.get("is_gap_only", False))
    is_redacted = bool(raw_anchor.get("is_redacted", False)) or is_redaction_placeholder(f"{expr_raw} {quote_raw}")
    has_conflict = bool(raw_anchor.get("has_conflict", False))
    is_clear = bool(raw_anchor.get("is_clear", True))

    if isinstance(pid, int) and not isinstance(pid, bool) and pid in by_id:
        passage = by_id[pid]
        resolved_order = order_index[pid]
        if pid in conflict_pids:
            has_conflict = True
        if _passage_supports_gap(passage):
            is_gap_only = True
        cleaned_span, span_issues = _validate_span(
            {
                "passage_id": pid,
                "start": start_time,
                "end": end_time,
                "quote": quote_raw,
            },
            by_id,
            order_index,
            seconds,
            label=field_label,
        )
        cleaned_span.pop("order", None)
        verified_span = bool(cleaned_span.get("verified"))
        start_time = cleaned_span.get("start")
        end_time = cleaned_span.get("end")
        span_info = {
            "anchor_id": anchor_id,
            "example_id": example_id,
            "expression": expr_raw,
            "passage_id": pid,
            "start": start_time,
            "end": end_time,
            "quote": quote_raw,
            "verified": verified_span,
        }
        if not verified_span:
            is_clear = False
    else:
        is_clear = False
        span_issues.append(f"{field_label} does not reference an existing lecture passage.")

    anchor = SourceAnchor(
        anchor_id=anchor_id,
        example_id=example_id,
        order=resolved_order,
        expression=expr_raw,
        quote=quote_raw,
        is_clear=is_clear,
        has_conflict=has_conflict,
        is_redacted=is_redacted,
        is_gap_only=is_gap_only,
        start_time=start_time,
        end_time=end_time,
    )
    return anchor, span_info, span_issues


def _validate_reconstructions(
    raw_reconstructions: object,
    by_id: dict[int, dict],
    order_index: dict[int, int],
    seconds: float | None,
    *,
    conflict_pids: set[int],
    valid_section_ids: set[str],
    default_section_id: str,
    include_reconstruction: bool,
) -> list[dict]:
    if not isinstance(raw_reconstructions, list):
        return []
    validated: list[dict] = []
    for r_idx, raw_rec in enumerate(raw_reconstructions):
        if not isinstance(raw_rec, dict):
            continue
        rec_id = re.sub(
            r"[^a-zA-Z0-9_-]+",
            "-",
            str(raw_rec.get("id", f"rec-{r_idx + 1}")).strip(),
        ).strip("-") or f"rec-{r_idx + 1}"
        sec_ref = str(raw_rec.get("section_id", "")).strip()
        if sec_ref not in valid_section_ids:
            sec_ref = default_section_id
        example_id = str(raw_rec.get("example_id", "")).strip()
        gap_id = str(raw_rec.get("gap_id", "")).strip()

        start_anchor, start_info, start_issues = _build_source_anchor(
            raw_rec.get("start_anchor"),
            by_id,
            order_index,
            seconds,
            conflict_pids,
            field_label=f"Reconstruction {r_idx + 1} start anchor",
        )
        end_anchor, end_info, end_issues = _build_source_anchor(
            raw_rec.get("end_anchor"),
            by_id,
            order_index,
            seconds,
            conflict_pids,
            field_label=f"Reconstruction {r_idx + 1} end anchor",
        )

        raw_steps = raw_rec.get("steps") if isinstance(raw_rec.get("steps"), list) else []
        steps: list[ReconstructedStep] = []
        for s_idx, st in enumerate(raw_steps):
            if not isinstance(st, dict):
                continue
            raw_src_ids = st.get("source_anchor_ids") or ()
            src_ids = tuple(str(x) for x in raw_src_ids) if isinstance(raw_src_ids, (list, tuple)) else (str(raw_src_ids),)
            raw_premises = st.get("declared_premises") or ()
            premises = tuple(str(x) for x in raw_premises) if isinstance(raw_premises, (list, tuple)) else (str(raw_premises),)
            steps.append(
                ReconstructedStep(
                    step_id=str(st.get("step_id", f"s-{s_idx + 1}")).strip(),
                    expression=str(st.get("expression", "")),
                    label=str(st.get("label", RECONSTRUCTION_LABEL)),
                    quote=st.get("quote"),
                    start_time=st.get("start_time"),
                    end_time=st.get("end_time"),
                    timestamp=st.get("timestamp"),
                    source_anchor_ids=src_ids,
                    verified=bool(st.get("verified", False)),
                    verification_badge=st.get("verification_badge"),
                    attribution=st.get("attribution"),
                    declared_premises=premises,
                )
            )

        raw_targets = raw_rec.get("revision_targets") or ()
        revision_targets = (
            tuple(str(t) for t in raw_targets)
            if isinstance(raw_targets, (list, tuple))
            else (str(raw_targets),)
        )
        raw_unsupported = raw_rec.get("unsupported_premises") or ()
        unsupported_premises = (
            tuple(str(p) for p in raw_unsupported)
            if isinstance(raw_unsupported, (list, tuple))
            else (str(raw_unsupported),)
        )

        candidate = ReconstructionCandidate(
            example_id=example_id,
            gap_id=gap_id,
            gap_preserved=bool(raw_rec.get("gap_preserved", True)),
            start_anchor=start_anchor,
            end_anchor=end_anchor,
            steps=tuple(steps),
            known_inputs_separate=bool(raw_rec.get("known_inputs_separate", True)),
            hideable=bool(raw_rec.get("hideable", True)),
            lecture_account_unchanged=bool(raw_rec.get("lecture_account_unchanged", True)),
            revision_targets=revision_targets,
            is_complete_proof=bool(raw_rec.get("is_complete_proof", False)),
            reconstructs_missing_example=bool(raw_rec.get("reconstructs_missing_example", False)),
            unsupported_premises=unsupported_premises,
        )

        result = validate_reconstruction(candidate)
        notes_steps = filter_for_surface(result, "notes") if include_reconstruction else ()
        issues = [
            {"code": issue.code, "message": issue.message, "field": issue.field}
            for issue in result.issues
        ]
        for msg in (*start_issues, *end_issues):
            issues.append({"code": "span_verification_failed", "message": msg, "field": "anchor"})
        if not include_reconstruction:
            issues.append(
                {
                    "code": "reconstruction_not_enabled",
                    "message": "Reconstruction was not enabled during review.",
                    "field": "include_reconstruction",
                }
            )

        allowed = bool(include_reconstruction and result.allowed and not start_issues and not end_issues and notes_steps)
        validated.append(
            {
                "id": rec_id,
                "section_id": sec_ref,
                "example_id": example_id,
                "gap_id": gap_id,
                "label": result.label,
                "allowed": allowed,
                "preserve_gap": True,
                "hideable": True,
                "structural_only": result.structural_only,
                "verification_scope": result.verification_scope,
                "mathematical_correctness": result.mathematical_correctness,
                "known_inputs": {
                    "start": start_info,
                    "end": end_info,
                },
                "steps": [
                    {
                        "step_id": st.step_id,
                        "expression": st.expression,
                        "label": st.label,
                    }
                    for st in (notes_steps if allowed else ())
                ],
                "issues": issues if not allowed else [],
            }
        )
    return validated


def validate_study_notes(
    raw: dict,
    passages: list[dict],
    seconds: float | None,
    *,
    mode: str = "notes",
    coverage: dict | None = None,
    excluded_ranges: list[dict] | None = None,
    default_attribution: str = "paraphrase",
    include_reconstruction: bool = False,
) -> tuple[dict, dict]:
    """Validate structured study notes document and return (document, matching_map_data)."""
    if not isinstance(raw, dict):
        raise ValueError("Study notes payload must be a JSON object.")

    by_id = {int(p["id"]): p for p in passages}
    order_index = {int(p["id"]): idx for idx, p in enumerate(passages)}

    # Validate concepts using existing strict validator.
    raw_concepts = raw.get("concepts") if isinstance(raw.get("concepts"), list) else []
    map_data = validate_concept_map(
        {"concepts": raw_concepts},
        passages,
        seconds,
        reject_empty=False,
        default_attribution=default_attribution,
    )

    # Validate ordered concept relationships (sequence != causation).
    cleaned_relations: list[dict] = []
    for rel in raw.get("concept_relations", []) if isinstance(raw.get("concept_relations"), list) else []:
        if not isinstance(rel, dict):
            continue
        r_from = str(rel.get("from", "")).strip()
        r_to = str(rel.get("to", "")).strip()
        r_kind = str(rel.get("relation", "sequence")).strip().lower()
        if r_kind not in ALLOWED_RELATION_KINDS:
            r_kind = "sequence"
        if r_from and r_to:
            cleaned_relations.append(
                {
                    "from": r_from,
                    "to": r_to,
                    "relation": r_kind,
                    "note": str(rel.get("note", "")).strip(),
                }
            )

    # Validate ordered teaching sections.
    cleaned_sections: list[dict] = []
    valid_section_ids: set[str] = set()
    raw_sections = raw.get("sections") if isinstance(raw.get("sections"), list) else []
    verified_items = 0
    flagged_items = 0
    for s_idx, sec in enumerate(raw_sections):
        if not isinstance(sec, dict):
            continue
        sec_title = str(sec.get("title", "")).strip() or f"Section {s_idx + 1}"
        sec_id = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(sec.get("id", f"sec-{s_idx + 1}")).strip()).strip("-")
        if not sec_id or sec_id in valid_section_ids:
            sec_id = f"sec-{s_idx + 1}"
        valid_section_ids.add(sec_id)

        raw_items = sec.get("items") if isinstance(sec.get("items"), list) else []
        cleaned_items: list[dict] = []
        sec_issues: list[str] = []
        for i_idx, item in enumerate(raw_items):
            cleaned_item, item_issues = _validate_note_item(
                item,
                by_id,
                order_index,
                seconds,
                section_title=sec_title,
                item_idx=i_idx,
                default_attribution=default_attribution,
            )
            if cleaned_item["verified"]:
                verified_items += 1
            else:
                flagged_items += 1
            cleaned_items.append(cleaned_item)
            sec_issues.extend(item_issues)

        depends_on = [str(d).strip() for d in (sec.get("depends_on") or []) if str(d).strip()]
        cleaned_sections.append(
            {
                "id": sec_id,
                "title": sec_title,
                "summary": str(sec.get("summary", "")).strip(),
                "depends_on": depends_on,
                "next_reason": str(sec.get("next_reason", "")).strip(),
                "items": cleaned_items,
                "verified": bool(cleaned_items) and not sec_issues,
                "issues": sec_issues,
            }
        )

    # Validate audio-vs-transcript conflicts.
    cleaned_conflicts: list[dict] = []
    for cf in raw.get("conflicts", []) if isinstance(raw.get("conflicts"), list) else []:
        if not isinstance(cf, dict):
            continue
        pid = cf.get("passage_id")
        if not isinstance(pid, int) or isinstance(pid, bool) or pid not in by_id:
            continue
        passage = by_id[pid]
        cleaned_conflicts.append(
            {
                "passage_id": pid,
                "start": passage["start"],
                "end": passage["end"],
                "transcript_reading": str(cf.get("transcript_reading", "")).strip() or passage["text"],
                "audio_reading": str(cf.get("audio_reading", "")).strip(),
                "note": str(cf.get("note", "")).strip(),
            }
        )

    # Validate consolidated deduplicated formula sheet (omit empty for non-math lectures).
    cleaned_formulas: list[dict] = []
    seen_formula_texts: set[str] = set()
    for f_idx, f in enumerate(raw.get("formula_sheet", []) if isinstance(raw.get("formula_sheet"), list) else []):
        if not isinstance(f, dict):
            continue
        if f.get("is_reconstruction") or RECONSTRUCTION_LABEL.lower() in str(f.get("label", "")).lower():
            continue
        math_obj, math_issues = validate_math_ast(f.get("math"))
        if math_obj is None or math_issues:
            continue
        norm_key = _norm_exact(math_obj["text"]).lower()
        if norm_key in seen_formula_texts:
            continue
        sources: list[dict] = []
        for src in f.get("sources", []) if isinstance(f.get("sources"), list) else []:
            cleaned_src, _ = _validate_span(src, by_id, order_index, seconds, label=f"Formula {f_idx + 1} source")
            cleaned_src.pop("order", None)
            sources.append(cleaned_src)
        verified_srcs = [s for s in sources if s["verified"]]
        if not verified_srcs:
            continue
        seen_formula_texts.add(norm_key)
        sec_ref = str(f.get("section_id", "")).strip()
        if sec_ref not in valid_section_ids:
            sec_ref = cleaned_sections[0]["id"] if cleaned_sections else ""
        cleaned_formulas.append(
            {
                "id": f"formula-{len(cleaned_formulas) + 1}",
                "label": str(f.get("label", "")).strip() or math_obj["text"],
                "conditions": str(f.get("conditions", "")).strip(),
                "section_id": sec_ref,
                "math": math_obj,
                "sources": verified_srcs,
                "verified": True,
            }
        )

    # Validate learning checklist as statements (NEVER quiz questions).
    cleaned_checklist: list[dict] = []
    for c_idx, ch in enumerate(raw.get("learning_checklist", []) if isinstance(raw.get("learning_checklist"), list) else []):
        if not isinstance(ch, dict):
            continue
        text = str(ch.get("text", "")).strip()
        if not text:
            continue
        if ch.get("is_reconstruction") or RECONSTRUCTION_LABEL.lower() in text.lower():
            continue
        if text.endswith("?") or _QUESTION_START_RE.match(text):
            continue
        sources = []
        for src in ch.get("sources", []) if isinstance(ch.get("sources"), list) else []:
            cleaned_src, _ = _validate_span(src, by_id, order_index, seconds, label=f"Checklist {c_idx + 1} source")
            cleaned_src.pop("order", None)
            sources.append(cleaned_src)
        verified_srcs = [s for s in sources if s["verified"]]
        if not verified_srcs:
            continue
        sec_ref = str(ch.get("section_id", "")).strip()
        if sec_ref not in valid_section_ids:
            sec_ref = cleaned_sections[0]["id"] if cleaned_sections else ""
        cid = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(ch.get("id", f"check-{len(cleaned_checklist) + 1}")).strip()).strip("-")
        if not cid:
            cid = f"check-{len(cleaned_checklist) + 1}"
        cleaned_checklist.append(
            {
                "id": cid,
                "text": text,
                "section_id": sec_ref,
                "sources": verified_srcs,
                "verified": True,
            }
        )

    if not cleaned_sections and not map_data["nodes"]:
        raise ValueError("Study notes contained no sections or concepts. Existing notes were kept.")

    conflict_pids = {int(cf["passage_id"]) for cf in cleaned_conflicts}
    effective_reconstruction = bool(include_reconstruction) and mode in ("notes", "notes_text_only")
    validated_reconstructions = _validate_reconstructions(
        raw.get("reconstructions", []),
        by_id,
        order_index,
        seconds,
        conflict_pids=conflict_pids,
        valid_section_ids=valid_section_ids,
        default_section_id=cleaned_sections[0]["id"] if cleaned_sections else "",
        include_reconstruction=effective_reconstruction,
    )
    recs_by_section: dict[str, list[dict]] = {}
    for rec in validated_reconstructions:
        recs_by_section.setdefault(rec["section_id"], []).append(rec)
    for sec in cleaned_sections:
        sec_recs = recs_by_section.get(sec["id"], [])
        if sec_recs:
            sec["reconstructions"] = sec_recs

    label = {
        "notes": "Audio + transcript",
        "notes_text_only": "Transcript only",
        "notes_offline": "Offline excerpts · not AI study notes",
    }.get(mode, str(raw.get("label", "Audio + transcript")))

    document = {
        "label": label,
        "mode": mode,
        "concept_relations": cleaned_relations,
        "sections": cleaned_sections,
        "conflicts": cleaned_conflicts,
        "reconstructions": validated_reconstructions,
        "reconstructions_enabled": effective_reconstruction,
        "formula_sheet": cleaned_formulas,
        "learning_checklist": cleaned_checklist,
        "excluded_ranges": list(excluded_ranges or []),
        "coverage": coverage or raw.get("coverage") or {},
        "verified_items": verified_items,
        "flagged_items": flagged_items,
    }
    return document, map_data


def build_offline_study_notes(
    passages: list[dict],
    seconds: float | None = None,
) -> dict:
    """Deterministic zero-network excerpts structured for the notes-first reader."""
    base_map = build_offline_map(passages, include_explanations=True)
    sections: list[dict] = []
    relations: list[dict] = []
    prev_title = ""
    for idx, row in enumerate(passages):
        tag = str(row.get("tag", ""))
        label = str(row.get("label", "")).strip()
        text = str(row["text"])
        if tag == "Gap":
            kind = "gap"
        elif re.search(r"qualification|caveat|tentative", tag, re.IGNORECASE):
            kind = "caveat"
        elif re.search(r"\bdefinition\b|\bdefined as\b", text, re.IGNORECASE):
            kind = "definition"
        elif re.search(r"\bexample\b|\btake a\b", text, re.IGNORECASE):
            kind = "example"
        else:
            kind = "explanation"
        title = label or (text[:48].rstrip() + ("…" if len(text) > 48 else ""))
        sec_id = f"sec-{idx + 1}"
        span = {
            "passage_id": int(row["id"]),
            "start": row["start"],
            "end": row["end"],
            "quote": text,
        }
        sections.append(
            {
                "id": sec_id,
                "title": title,
                "summary": "",
                "depends_on": [f"sec-{idx}"] if idx > 0 else [],
                "next_reason": "sequence" if idx > 0 else "",
                "items": [
                    {
                        "kind": kind,
                        "text": text,
                        "sources": [span],
                    }
                ],
            }
        )
        if prev_title:
            relations.append(
                {
                    "from": prev_title,
                    "to": title,
                    "relation": "sequence",
                    "note": "Follows in class order.",
                }
            )
        prev_title = title

    return {
        "label": "Offline excerpts · not AI study notes",
        "concepts": base_map["concepts"],
        "concept_relations": relations,
        "sections": sections,
        "conflicts": [],
        "formula_sheet": [],
        "learning_checklist": [],
        "coverage": {
            "total_seconds": float(seconds) if seconds else 0.0,
            "allowed_seconds": float(seconds) if seconds else 0.0,
            "covered_seconds": float(seconds) if seconds else 0.0,
            "excluded_ranges": [],
            "missing_ranges": [],
            "complete": True,
        },
    }


def prepare_notes_consent_preview(
    library,
    lecture_id: int,
    redaction_options: dict | None = None,
    *,
    mode: str = "notes",
    account_id: str = "",
    provider: str = "",
    endpoint: str = "",
    model: str = "",
    manual_exclusions: list[dict] | None = None,
    max_clip_seconds: float = 28.0,
    overlap_seconds: float = 2.0,
    compute_hashes: bool = True,
    include_reconstruction: bool = False,
) -> RedactedPreview:
    """Build exact pre-send review binding both outgoing text and actual audio clip bytes."""
    lecture = library.get_lecture(lecture_id)
    if not lecture:
        raise ValueError("Lecture not found.")
    passages = library.passages(lecture_id)
    options = RedactionOptions.from_dict(redaction_options)
    seconds = lecture.get("seconds")

    if mode == "notes":
        audio_path = library.audio(lecture_id)
        excluded_ranges, ambiguous_cuts = derive_excluded_audio_ranges(
            passages,
            options,
            manual_exclusions=manual_exclusions,
            total_seconds=seconds,
        )
        clips = plan_audio_clips(
            audio_path,
            passages,
            excluded_ranges,
            total_seconds=seconds,
            max_clip_seconds=max_clip_seconds,
            overlap_seconds=overlap_seconds,
            compute_hashes=compute_hashes,
        )
        coverage = compute_coverage(seconds, excluded_ranges, clips, [])
        estimated_cost = "$0 · offline local Gemma 4 E4B"
        retention_note = "Local only · zero retention · request logging disabled · temporary audio cleared"
    else:
        excluded_ranges = []
        ambiguous_cuts = []
        clips = []
        coverage = compute_coverage(seconds, [], [], [])
        estimated_cost = "$0 · offline" if provider in ("offline", "local_model", "local_gemma") else "See selected provider"
        retention_note = (
            "Text only (no audio sent). "
            + ("Stays on this device." if provider in ("offline", "local_model", "local_gemma") else "Subject to selected provider retention.")
        )

    return build_preview(
        lecture,
        passages,
        options,
        account_id=account_id,
        provider=provider,
        endpoint=endpoint,
        model=model,
        mode=mode,
        include_reconstruction=bool(include_reconstruction) and mode in ("notes", "notes_text_only"),
        audio_clips=clips,
        excluded_ranges=excluded_ranges,
        ambiguous_cuts=ambiguous_cuts,
        coverage=coverage,
        estimated_cost=estimated_cost,
        retention_note=retention_note,
    )


def run_study_notes(
    library,
    vault: AccountVault,
    lecture_id: int,
    *,
    mode: str = "notes",
    account_id: str | None = None,
    redaction_options: dict | None = None,
    manual_exclusions: list[dict] | None = None,
    approved_sha256: str = "",
    expected_provider: str = "",
    expected_endpoint: str = "",
    expected_model: str = "",
    voice_permission_confirmed: bool = False,
    sharing_confirmed: bool = False,
    include_reconstruction: bool = False,
    gemma_model_path: str = "",
    gemma_mmproj_path: str = "",
    llama_server_bin: str = "",
    max_clip_seconds: float = 28.0,
    overlap_seconds: float = 2.0,
    cancel_event=None,
    progress_callback=None,
    chatgpt_config: ChatGPTAuthConfig | None = None,
    audio_client_factory=None,
    server_factory=None,
) -> dict:
    """Run reviewed study notes generation with strict consent, audio redaction, and safe recovery."""
    lecture = library.get_lecture(lecture_id)
    if not lecture:
        raise ValueError("Lecture not found.")
    passages = library.passages(lecture_id)
    seconds = lecture.get("seconds")
    options = RedactionOptions.from_dict(redaction_options)

    effective_reconstruction = bool(include_reconstruction) and mode in ("notes", "notes_text_only")
    preview = prepare_notes_consent_preview(
        library,
        lecture_id,
        redaction_options,
        mode=mode,
        account_id=account_id or "",
        provider=expected_provider,
        endpoint=expected_endpoint,
        model=expected_model,
        manual_exclusions=manual_exclusions,
        max_clip_seconds=max_clip_seconds,
        overlap_seconds=overlap_seconds,
        compute_hashes=True,
        include_reconstruction=effective_reconstruction,
    )
    verify_consent_digest(
        lecture_id,
        preview.outgoing_text,
        approved_sha256,
        account_id=account_id or "",
        provider=expected_provider,
        endpoint=expected_endpoint,
        model=expected_model,
        mode=mode,
        include_reconstruction=effective_reconstruction,
        audio_clips=preview.audio_clips,
        excluded_ranges=preview.excluded_ranges,
    )

    if mode == "notes_offline" or account_id == "offline":
        if expected_provider != "offline":
            raise ValueError("Selected destination changed after preview. Review and approve again.")
        raw = build_offline_study_notes(passages, seconds=seconds)
        doc, map_data = validate_study_notes(
            raw,
            passages,
            seconds,
            mode="notes_offline",
            coverage=raw["coverage"],
            default_attribution="excerpt",
        )
        return library.save_study_notes(
            lecture_id,
            mode="notes_offline",
            provider="offline",
            model="deterministic-rules",
            consent_sha256=preview.sha256,
            document=doc,
            coverage=raw["coverage"],
            map_data=map_data,
        )

    if mode == "notes":
        if not voice_permission_confirmed:
            raise ValueError(
                "Confirm affirmative permission to process these lecture audio clips before running joint analysis."
            )
        if preview.ambiguous_cuts:
            raise ValueError(
                "Joint audio analysis is blocked until ambiguous redacted audio cuts are resolved: "
                + preview.ambiguous_cuts[0]["reason"]
            )
        audio_path = library.audio(lecture_id)
        if not audio_path or not audio_path.is_file():
            raise ValueError(
                "This lecture has no local audio file. Choose Transcript only explicitly if you want text-only notes."
            )
        if not preview.audio_clips:
            raise ValueError(
                "No allowed audio intervals remain after exclusions. Adjust exclusions or cancel."
            )

        # Prepare redacted passage lookup so excluded text never leaks into any clip prompt.
        redacted_by_id = {p.passage_id: p.to_dict() for p in preview.passages}
        server = None
        completed_clip_ids: list[str] = []
        clip_results: list[dict] = []

        effective_model = expected_model or GEMMA_MODEL_LABEL
        try:
            if audio_client_factory is not None:
                client = audio_client_factory()
            else:
                if expected_provider == "local_gemma":
                    status = find_local_gemma_status(
                        model_path=gemma_model_path,
                        mmproj_path=gemma_mmproj_path,
                        llama_server_bin=llama_server_bin,
                        data_dir=library.directory,
                    )
                    if not status["files_present"]:
                        raise AudioNotesError(
                            "Local Gemma 4 E4B is not ready (missing: "
                            + ", ".join(status["missing"])
                            + "). No weights are downloaded automatically."
                        )
                    if _is_managed_pair_path(library.directory, status["model_path"], status["mmproj_path"]):
                        dl = GemmaDownloader(library.directory)
                        try:
                            ok_int, reason = dl.verify_installed_integrity(cancel_event=cancel_event)
                        except GemmaDownloadError as exc:
                            raise AudioNotesError(str(exc)) from exc
                        if not ok_int:
                            msg = reason or "Managed Gemma 4 E4B files failed integrity check."
                            dl.record_integrity_failure(msg)
                            raise AudioNotesError(msg)
                    if not status["verified"]:
                        raise AudioNotesError(
                            status["verification_message"]
                            or "Local Gemma 4 E4B has not passed the offline joint-input check. Run Test offline in AI Accounts first."
                        )
                    actual_model = pair_model_label(status["model_path"], status["mmproj_path"])
                    if not expected_model or expected_model != actual_model:
                        raise ValueError(
                            "The active Gemma 4 E4B pair changed after your consent preview. Review and approve again."
                        )
                    effective_model = actual_model
                    device_mode = str(status.get("verification_device", "auto"))
                    factory = server_factory or ManagedLlamaServer
                    server = factory(
                        server_binary=status["server_binary"],
                        model_path=status["model_path"],
                        mmproj_path=status["mmproj_path"],
                        device_mode=device_mode,
                    )
                    base_url = server.start(cancel_event=cancel_event)
                    ok, msg = probe_audio_capability(base_url, api_key=server.api_key, strict_props=True)
                    if not ok:
                        raise AudioNotesError(msg)
                    client = LocalGemmaAudioClient(
                        base_url,
                        model=effective_model,
                        api_key=server.api_key,
                    )
                elif expected_provider == "local_model":
                    account = vault.get_account(account_id or "")
                    if not account or not account.endpoint:
                        raise ValueError("Selected local model is unavailable.")
                    ok, msg = probe_audio_capability(account.endpoint)
                    if not ok:
                        raise AudioNotesError(msg)
                    client = LocalGemmaAudioClient(
                        account.endpoint,
                        model=account.model or GEMMA_MODEL_LABEL,
                    )
                else:
                    raise AudioNotesError(
                        "Selected provider does not support paired local audio + transcript analysis. "
                        "Use Local Gemma 4 E4B or explicitly choose Transcript only."
                    )

            total_clips = len(preview.audio_clips)
            for idx, clip in enumerate(preview.audio_clips):
                if cancel_event and cancel_event.is_set():
                    coverage = compute_coverage(
                        seconds,
                        list(preview.excluded_ranges),
                        list(preview.audio_clips),
                        completed_clip_ids,
                    )
                    raise AudioNotesError(
                        f"Cancelled after {len(completed_clip_ids)}/{total_clips} clips. Existing notes were kept."
                    )
                if progress_callback:
                    progress_callback(idx, total_clips, clip)

                aligned = [
                    redacted_by_id[pid]
                    for pid in clip["passage_ids"]
                    if pid in redacted_by_id
                ]
                clip_instructions = JOINT_AUDIO_CLIP_INSTRUCTIONS + (
                    RECONSTRUCTION_INSTRUCTIONS if effective_reconstruction else ""
                )
                clip_prompt = build_clip_prompt(clip_instructions, clip, aligned)
                wav_bytes = extract_clip_wav_bytes(audio_path, clip["start"], clip["end"])
                try:
                    reply = client.analyze_clip(
                        clip=clip,
                        wav_bytes=wav_bytes,
                        prompt_text=clip_prompt,
                        cancel_event=cancel_event,
                    )
                finally:
                    del wav_bytes
                clip_results.append(reply)
                completed_clip_ids.append(clip["clip_id"])
                if progress_callback:
                    progress_callback(idx + 1, total_clips, clip)

            coverage = compute_coverage(
                seconds,
                list(preview.excluded_ranges),
                list(preview.audio_clips),
                completed_clip_ids,
            )
            merged = merge_clip_results(clip_results, coverage, label="Audio + transcript")
            doc, map_data = validate_study_notes(
                merged,
                passages,
                seconds,
                mode="notes",
                coverage=coverage,
                excluded_ranges=list(preview.excluded_ranges),
                include_reconstruction=effective_reconstruction,
            )
            return library.save_study_notes(
                lecture_id,
                mode="notes",
                provider=expected_provider or "local_gemma",
                model=effective_model,
                consent_sha256=preview.sha256,
                document=doc,
                coverage=coverage,
                map_data=map_data,
            )
        finally:
            if server is not None:
                server.stop()

    # Explicit Transcript-only fallback (never silent downgrade).
    if mode == "notes_text_only":
        account = vault.get_account(account_id or "")
        if not account:
            raise ValueError("Selected account is no longer connected. Choose another option.")
        if account.provider != expected_provider:
            raise ValueError("Selected provider changed after preview. Review and approve again.")
        if account.provider in ("chatgpt_plan", "prompt_pack") and not sharing_confirmed:
            raise ValueError(
                "Confirm you have permission to share this text and that it excludes prohibited children's data."
            )
        if account.provider == "local_model":
            raw = LocalModelClient().map_text(account.endpoint, account.model, preview)
        elif account.provider == "chatgpt_plan":
            client = ChatGPTPlanClient(chatgpt_config)
            token = _ensure_chatgpt_token(vault, account, client)
            raw = client.map_text_sse(token, preview, model=account.model)
        else:
            raise ValueError(f"Unsupported provider for transcript-only notes: {account.provider}")
        coverage = compute_coverage(seconds, [], [], [])
        doc, map_data = validate_study_notes(
            raw,
            passages,
            seconds,
            mode="notes_text_only",
            coverage=coverage,
            include_reconstruction=effective_reconstruction,
        )
        return library.save_study_notes(
            lecture_id,
            mode="notes_text_only",
            provider=account.provider,
            model=account.model,
            consent_sha256=preview.sha256,
            document=doc,
            coverage=coverage,
            map_data=map_data,
        )

    raise ValueError(f"Unsupported study notes mode: {mode!r}")
