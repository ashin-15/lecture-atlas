"""Strict source-link validation, concept-map checks, the one send per approval and plain-map orchestration."""

from __future__ import annotations

import math
import re
import time
from dataclasses import replace

from .local_cli import ClaudeCodeClient, CodexClient, codex_instructions_file
from .models import Passage, annotate
from .providers import (
    CLAUDE_RATES,
    REQUIRED_CHATGPT_SCOPE,
    ChatGPTAuthConfig,
    ChatGPTPlanClient,
    ClaudeAPIClient,
    ProviderError,
    check_cap,
    estimate_cost,
    parse_cap,
    parse_model_json,
)
from .reconstruction import (
    RECONSTRUCTION_LABEL,
    ReconstructedStep,
    ReconstructionCandidate,
    SourceAnchor,
    filter_for_surface,
    validate_reconstruction,
)
from .redaction import (
    RedactedPreview,
    RedactionOptions,
    build_preview,
    is_redaction_placeholder,
    verify_consent_digest,
)
from .vault import AccountVault

ALLOWED_KINDS = {"claim", "definition", "example", "caveat", "gap"}
ALLOWED_STEP_KINDS = {"transition", "step", "result", "gap", "caveat", "unclear"}
ALLOWED_RELATION_KINDS = {"builds_on", "qualifies", "contrasts", "sequence"}
_QUESTION_START_RE = re.compile(
    r"^\s*(?:can|could|would|should|do|does|did|is|are|was|were|what|why|how|when|where|which|who|prove|show|find|calculate|solve|quiz)\b",
    re.IGNORECASE,
)
ALLOWED_MATH_OPERATORS = {
    "=", "≠", "≈", "≡", "<", ">", "≤", "≥", "+", "-", "−", "±", "∓",
    "×", "·", "÷", "/", "(", ")", "[", "]", "{", "}", ",", ".", ";", ":",
    "∫", "∑", "∏", "∞", "→", "⇒", "⇔", "∂", "∇", "√", "∈", "∉", "⊂", "⊆",
    "|", "‖", "!", "′", "'", "⋯", "…", "∼", "⟨", "⟩", "∠",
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
    if ntype in ("int", "sum", "prod"):
        cleaned = {
            "type": ntype,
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

    return {
        "nodes": nodes,
        "verified_count": verified_nodes,
        "flagged_count": flagged_nodes,
    }


def _retention_note(provider: str, *, photo_count: int = 0) -> str:
    if provider == "claude_api":
        return "Transcript text only, no audio or photos. Sent to Anthropic's Messages API; kept under your Console organization's retention terms."
    if provider == "claude_code":
        what = (
            f"Transcript text and {photo_count} ticked {'photo' if photo_count == 1 else 'photos'}, no audio."
            if photo_count
            else "Transcript text (and any note photos you tick), no audio."
        )
        return (
            f"{what} Sent to Anthropic by Claude Code with a one-line instruction and its own short "
            "details (date, operating system, possibly your account email). Anthropic keeps it 30 days, or 5 years if you "
            "allow model improvement."
        )
    if provider == "codex":
        what = (
            f"Transcript text and {photo_count} ticked {'photo' if photo_count == 1 else 'photos'}, no audio."
            if photo_count
            else "Transcript text (and any note photos you tick), no audio."
        )
        note = f"{what} Sent to OpenAI by Codex with its own instructions; kept as your ChatGPT data controls say."
        instructions = codex_instructions_file()
        if instructions:
            note += f" Codex also sends your global instructions file, {instructions}."
        return note
    return "Transcript text only, no audio or photos. Sent to OpenAI with store=false; OpenAI may keep abuse-monitoring logs."


def destination_notes(
    provider: str, model: str, outgoing_text: str, max_cost_usd: object, *, follow_up_bytes: int = 0, photo_count: int = 0
) -> tuple[str, str]:
    """(cost line, retention line) that a review dialog shows before consent."""
    estimate = estimate_cost(provider, model, outgoing_text, follow_up_bytes=follow_up_bytes)
    cost_line = estimate["summary"]
    if estimate["billable"]:
        cost_line += f" Your cap for this lecture: ${parse_cap(max_cost_usd):.2f}."
    return cost_line, _retention_note(provider, photo_count=photo_count)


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
    max_cost_usd: object = None,
) -> RedactedPreview:
    lecture = library.get_lecture(lecture_id)
    if not lecture:
        raise ValueError("Lecture not found.")
    passages = library.passages(lecture_id)
    options = RedactionOptions.from_dict(redaction_options)
    bound = dict(account_id=account_id, provider=provider, endpoint=endpoint, model=model,
                 include_explanations=include_explanations)
    preview = build_preview(lecture, passages, options, **bound)
    if not provider:
        return preview
    cost_line, retention_note = destination_notes(provider, model, preview.outgoing_text, max_cost_usd)
    return replace(preview, estimated_cost=cost_line, retention_note=retention_note)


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


MODELS_TTL_SECONDS = 3600


def list_account_models(vault: AccountVault, account, *, chatgpt_config=None, claude_base_url=None) -> dict[str, str]:
    """Ask the account what it can use now, as {model: display name}. No lecture text leaves."""
    if account.provider == "codex":
        return CodexClient().account_and_models()[1]
    if account.provider == "chatgpt_plan":
        client = ChatGPTPlanClient(chatgpt_config)
        return client.fetch_models(_ensure_chatgpt_token(vault, account, client))
    if account.provider == "claude_api":
        api_key = str((vault.get_secret(account.id) or {}).get("api_key", ""))
        if not api_key:
            raise ProviderError("The Claude API key is missing. Add it again in AI Accounts.")
        names = {model: model for model in ClaudeAPIClient(claude_base_url).list_models(api_key) if model in CLAUDE_RATES}
        if not names:
            raise ProviderError("This key lists no Claude model with a verified price.")
        return names
    raise ValueError("This account has no model list.")


def refresh_account_models(vault: AccountVault, account, **endpoints):
    """Save the account's current model list. A chosen model that is gone is cleared, never swapped for another."""
    names = list_account_models(vault, account, **endpoints)
    return vault.update_models(account.id, names, fetched_at=time.time())


def require_listed_model(vault: AccountVault, account, **endpoints):
    """Before a send, re-read a plan model list so a withdrawn model is reported before any text leaves."""
    if not account.model:
        raise ValueError("Choose a model for this account in AI Accounts first.")
    # Codex's sign-in can be changed outside this app at any time, and an API key there would bill this send, so it
    # is asked every time; asking also returns the current models.
    stale = time.time() - account.models_fetched_at > MODELS_TTL_SECONDS
    if account.provider == "codex" or (account.provider == "chatgpt_plan" and stale):
        refreshed = refresh_account_models(vault, account, **endpoints)
        if refreshed.model != account.model:
            raise ProviderError(
                f"The model you chose ({account.model}) is no longer listed for this account. "
                "Choose a model in AI Accounts, then review again. Nothing was sent."
            )
        return refreshed
    return account


def send_approved_text(
    vault: AccountVault,
    account,
    preview: RedactedPreview,
    *,
    require_concepts: bool,
    chatgpt_config: ChatGPTAuthConfig | None = None,
    claude_base_url: str | None = None,
    cancel_event=None,
) -> tuple[dict, dict | None, str]:
    """The one request to the one selected account. Returns (parsed JSON, billed token usage, model that replied)."""
    def check_cancel():
        if cancel_event is not None and cancel_event.is_set():
            raise ValueError("Cancelled before sending. Existing notes were kept.")

    try:
        account = require_listed_model(vault, account, chatgpt_config=chatgpt_config, claude_base_url=claude_base_url)
        check_cancel()
        if account.provider == "claude_code":
            text, replied = ClaudeCodeClient().write(preview, model=account.model, cancel_event=cancel_event)
            return parse_model_json(text, "Claude reply", require_concepts=require_concepts), None, replied
        if account.provider == "codex":
            text, replied = CodexClient().write(preview, model=account.model, cancel_event=cancel_event)
            return parse_model_json(text, "Codex reply", require_concepts=require_concepts), None, replied
        if account.provider == "chatgpt_plan":
            client = ChatGPTPlanClient(chatgpt_config)
            token = _ensure_chatgpt_token(vault, account, client)
            check_cancel()
            raw = client.map_text_sse(token, preview, model=account.model, require_concepts=require_concepts, timeout=180)
            return raw, None, account.model
        if account.provider == "claude_api":
            api_key = str((vault.get_secret(account.id) or {}).get("api_key", ""))
            if not api_key:
                raise ProviderError("The Claude API key is missing. Add it again in AI Accounts.")
            check_cancel()
            raw, usage = ClaudeAPIClient(claude_base_url).write_document(
                api_key, preview, model=account.model, require_concepts=require_concepts
            )
            return raw, usage, account.model
    except ProviderError as err:
        vault.record_error(account.id, str(err))
        raise
    raise ValueError("This account cannot send text. Choose another option in AI Accounts.")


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
    max_cost_usd: object = None,
    chatgpt_config: ChatGPTAuthConfig | None = None,
    claude_base_url: str | None = None,
    cancel_event=None,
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
        raise ValueError("Connect and select an account in AI Accounts first.")

    account = vault.get_account(account_id)
    if not account:
        raise ValueError("Selected account is no longer connected. Choose another option.")
    if account.provider != expected_provider:
        raise ValueError("Selected provider changed after preview. Review and approve again.")
    if not expected_model or account.model != expected_model:
        raise ValueError("Selected model changed after preview. Review and approve again.")
    if not sharing_confirmed:
        raise ValueError(
            "Confirm you have permission to share this text and that it excludes prohibited children's data."
        )
    check_cap(account.provider, account.model, preview.outgoing_text, max_cost_usd)

    raw, _, replied = send_approved_text(
        vault,
        account,
        preview,
        require_concepts=True,
        chatgpt_config=chatgpt_config,
        claude_base_url=claude_base_url,
        cancel_event=cancel_event,
    )
    if cancel_event is not None and cancel_event.is_set():
        raise ValueError("Cancelled after the request was sent. The existing map was kept.")
    validated = validate_concept_map(raw, passages, lecture.get("seconds"), reject_empty=True)
    vault.clear_error(account.id)
    return library.save_concept_map(
        lecture_id,
        provider=account.provider,
        model=replied,
        consent_sha256=preview.sha256,
        data=validated,
    )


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
