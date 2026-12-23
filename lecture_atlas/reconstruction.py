"""Standalone structural validation for LEA-26 bounded algebra reconstruction.

Interface for LEA-26 integration
----------------------------------
This module has no dependency on Notes, reader, provider, consent, or document
schema code. Pass simple immutable inputs describing the two known source
anchors and the proposed AI bridge steps:

    from lecture_atlas.reconstruction import (
        RECONSTRUCTION_LABEL,
        ReconstructedStep,
        ReconstructionCandidate,
        SourceAnchor,
        filter_for_surface,
        validate_reconstruction,
    )

    result = validate_reconstruction(candidate)
    if result.allowed:
        notes_steps = filter_for_surface(result, "notes")
    else:
        # Withhold steps and keep the original gap plus known anchors visible.
        notes_steps = ()

Guarantees and boundary
-----------------------
``validate_reconstruction`` performs **structural validation only**. It checks:
- Both a clear starting anchor and a clear ending anchor exist in the same
  worked example, are distinct, and appear in strict chronological order.
- Neither anchor is unclear, conflicting (e.g., audio minus vs transcript plus),
  redacted, gap-only, or contains ambiguous sign/uncertainty markers.
- The original gap is preserved beside the bridge, known inputs stay separate,
  and the reconstruction is hideable without altering the lecture account.
- Every step carries the exact label ``"AI reconstruction · not spoken"``.
- No step introduces a lecture quote, timestamp, source anchor reference,
  spoken/source attribution, verification badge, or unsupported premise.
- No candidate reconstructs an entire proof, invents a missing example, or
  exceeds the short-algebra bounds.
- No candidate leaks into ``explanation``, ``formula_sheet``,
  ``learning_checklist``, or ``future_evidence``.

This validator does **not** verify mathematical correctness. A structurally
valid bridge can still contain a mistaken algebraic step; ``ValidationResult``
always sets ``structural_only=True`` and ``mathematical_correctness="not_verified"``.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

RECONSTRUCTION_LABEL = "AI reconstruction · not spoken"
VERIFICATION_SCOPE = "structural_only"
MATHEMATICAL_CORRECTNESS_STATUS = "not_verified"

ALLOWED_DISPLAY_SURFACES = frozenset({"notes"})
FORBIDDEN_REVISION_TARGETS = frozenset(
    {
        "explanation",
        "formula_sheet",
        "learning_checklist",
        "future_evidence",
    }
)

MAX_BRIDGE_STEPS = 8
MAX_STEP_TEXT_LEN = 320
MAX_PREMISE_TEXT_LEN = 240

_AMBIGUOUS_EXPR_RE = re.compile(
    r"±|∓|\+/-|-/\+|\(\s*\+\s*or\s*-\s*\)|\(\s*-\s*or\s*\+\s*\)"
    r"|\(\s*\?\s*\)|\[\s*\?\s*\]"
    r"|\[(?:unclear|inaudible|unintelligible|muffled|unheard|redacted|gap|"
    r"conflicting|ambiguous|board\s+not\s+captured|missing)[^\]]*\]"
    r"|\b(?:inaudible|unintelligible|muffled|unclear\s+(?:sign|audio|speech|words?)|"
    r"conflicting\s+sign|ambiguous\s+sign)\b",
    re.IGNORECASE,
)

_REDACTION_MARKER_RE = re.compile(
    r"\[(?:redacted|omitted|removed|withheld)[^\]]*\]|\bredacted\b",
    re.IGNORECASE,
)

# Catches spoken/source attribution phrases smuggled into prose instead of fields.
_ATTRIBUTION_PHRASE_RE = re.compile(
    r"\b(?:"
    r"(?:as\s+)?the\s+(?:professor|lecturer|instructor|teacher|speaker)\s+"
    r"(?:said|stated|wrote|derived|noted|explained|showed)"
    r"|from\s+the\s+(?:lecture|recording|audio|transcript|board|chalkboard|whiteboard|slide)"
    r"|in\s+the\s+(?:recording|audio|transcript)"
    r"|according\s+to\s+the\s+(?:professor|lecturer|instructor|recording|transcript)"
    r"|directly\s+quoted"
    r")\b",
    re.IGNORECASE,
)


def _is_valid_order(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _is_finite_non_negative(value: object) -> bool:
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    return math.isfinite(value) and value >= 0.0


def _norm_text(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip())


def check_sign_ambiguity(expression: str) -> bool:
    """Return True when an expression contains ambiguous sign or uncertainty markers."""
    return bool(_AMBIGUOUS_EXPR_RE.search(expression))


@dataclass(frozen=True)
class SourceAnchor:
    """Known, source-linked expression from a worked example."""

    anchor_id: str
    example_id: str
    order: int
    expression: str
    quote: str
    is_clear: bool = True
    has_conflict: bool = False
    is_redacted: bool = False
    is_gap_only: bool = False
    start_time: float | None = None
    end_time: float | None = None


@dataclass(frozen=True)
class ReconstructedStep:
    """One proposed AI algebra step between two clear source anchors."""

    step_id: str
    expression: str
    label: str = RECONSTRUCTION_LABEL
    quote: str | None = None
    start_time: float | None = None
    end_time: float | None = None
    timestamp: float | None = None
    source_anchor_ids: tuple[str, ...] = ()
    verified: bool = False
    verification_badge: str | None = None
    attribution: str | None = None
    declared_premises: tuple[str, ...] = ()


@dataclass(frozen=True)
class ReconstructionCandidate:
    """Input bundle evaluated by ``validate_reconstruction``."""

    example_id: str
    gap_id: str
    gap_preserved: bool
    start_anchor: SourceAnchor | None
    end_anchor: SourceAnchor | None
    steps: tuple[ReconstructedStep, ...]
    known_inputs_separate: bool = True
    hideable: bool = True
    lecture_account_unchanged: bool = True
    revision_targets: tuple[str, ...] = ()
    is_complete_proof: bool = False
    reconstructs_missing_example: bool = False
    unsupported_premises: tuple[str, ...] = ()


@dataclass(frozen=True)
class ValidationIssue:
    """Single structural validation failure."""

    code: str
    message: str
    field: str


@dataclass(frozen=True)
class ValidationResult:
    """Result of structural validation for a reconstruction candidate.

    ``structural_only`` is always True and ``mathematical_correctness`` is
    always ``"not_verified"`` so callers cannot treat a passing result as proof
    that the reconstructed algebra is mathematically sound.
    """

    allowed: bool
    preserve_gap: bool
    issues: tuple[ValidationIssue, ...]
    display_steps: tuple[ReconstructedStep, ...]
    known_anchor_ids: tuple[str, ...]
    label: str = RECONSTRUCTION_LABEL
    structural_only: bool = True
    verification_scope: str = VERIFICATION_SCOPE
    mathematical_correctness: str = MATHEMATICAL_CORRECTNESS_STATUS


def _validate_anchor(
    anchor: SourceAnchor,
    field: str,
    issues: list[ValidationIssue],
) -> None:
    if not isinstance(anchor.anchor_id, str) or not anchor.anchor_id.strip():
        issues.append(
            ValidationIssue("invalid_anchor_id", "Source anchor requires a non-empty anchor_id.", f"{field}.anchor_id")
        )
    if not isinstance(anchor.example_id, str) or not anchor.example_id.strip():
        issues.append(
            ValidationIssue("invalid_example_id", "Source anchor requires a non-empty example_id.", f"{field}.example_id")
        )
    if not _is_valid_order(anchor.order):
        issues.append(
            ValidationIssue("anchor_order_invalid", "Source anchor order must be a non-negative integer.", f"{field}.order")
        )
    if not isinstance(anchor.expression, str) or not anchor.expression.strip():
        issues.append(
            ValidationIssue("empty_anchor_expression", "Source anchor requires a non-empty expression.", f"{field}.expression")
        )
    if not isinstance(anchor.quote, str) or not anchor.quote.strip():
        issues.append(
            ValidationIssue("missing_anchor_quote", "Source anchor must carry a backing quote.", f"{field}.quote")
        )
    if anchor.is_redacted or _REDACTION_MARKER_RE.search(f"{anchor.expression} {anchor.quote}"):
        issues.append(
            ValidationIssue("redacted_anchor", "Redacted anchors cannot ground a reconstruction.", field)
        )
    if anchor.is_gap_only:
        issues.append(
            ValidationIssue("gap_only_anchor", "A gap-only passage cannot serve as a known expression anchor.", field)
        )
    if not anchor.is_clear:
        issues.append(
            ValidationIssue("unclear_anchor", "Unclear anchors cannot ground a reconstruction.", field)
        )
    if anchor.has_conflict:
        issues.append(
            ValidationIssue("conflicting_anchor", "Conflicting audio/transcript anchors cannot ground a reconstruction.", field)
        )
    if isinstance(anchor.expression, str) and check_sign_ambiguity(anchor.expression):
        issues.append(
            ValidationIssue(
                "ambiguous_expression",
                "Anchor expression contains an ambiguous sign or uncertainty marker.",
                f"{field}.expression",
            )
        )
    if anchor.start_time is not None and not _is_finite_non_negative(anchor.start_time):
        issues.append(
            ValidationIssue("invalid_anchor_time", "Anchor start_time must be a finite non-negative number.", f"{field}.start_time")
        )
    if anchor.end_time is not None and not _is_finite_non_negative(anchor.end_time):
        issues.append(
            ValidationIssue("invalid_anchor_time", "Anchor end_time must be a finite non-negative number.", f"{field}.end_time")
        )
    if (
        anchor.start_time is not None
        and anchor.end_time is not None
        and _is_finite_non_negative(anchor.start_time)
        and _is_finite_non_negative(anchor.end_time)
        and anchor.end_time < anchor.start_time
    ):
        issues.append(
            ValidationIssue("invalid_anchor_time", "Anchor end_time cannot precede start_time.", f"{field}.end_time")
        )


def _known_anchor_texts(start: SourceAnchor | None, end: SourceAnchor | None) -> set[str]:
    texts: set[str] = set()
    for anchor in (start, end):
        if anchor is None:
            continue
        if isinstance(anchor.expression, str) and anchor.expression.strip():
            texts.add(_norm_text(anchor.expression).casefold())
        if isinstance(anchor.quote, str) and anchor.quote.strip():
            texts.add(_norm_text(anchor.quote).casefold())
    return texts


def _validate_step(
    step: ReconstructedStep,
    index: int,
    allowed_premises: set[str],
    issues: list[ValidationIssue],
) -> None:
    prefix = f"steps[{index}]"
    if not isinstance(step.step_id, str) or not step.step_id.strip():
        issues.append(ValidationIssue("invalid_step_id", "Reconstructed step requires a non-empty step_id.", f"{prefix}.step_id"))
    if not isinstance(step.expression, str) or not step.expression.strip():
        issues.append(ValidationIssue("empty_step_expression", "Reconstructed step requires a non-empty expression.", f"{prefix}.expression"))
    elif len(step.expression) > MAX_STEP_TEXT_LEN:
        issues.append(
            ValidationIssue("step_too_long", f"Reconstructed step exceeds {MAX_STEP_TEXT_LEN} characters.", f"{prefix}.expression")
        )
    else:
        if check_sign_ambiguity(step.expression):
            issues.append(
                ValidationIssue(
                    "ambiguous_step_expression",
                    "Reconstructed step contains an ambiguous sign or uncertainty marker.",
                    f"{prefix}.expression",
                )
            )
        if _ATTRIBUTION_PHRASE_RE.search(step.expression):
            issues.append(
                ValidationIssue(
                    "invented_attribution",
                    "Reconstructed step text must not attribute AI algebra to the lecturer or recording.",
                    f"{prefix}.expression",
                )
            )
    if step.label != RECONSTRUCTION_LABEL:
        issues.append(
            ValidationIssue(
                "wrong_label",
                f"Reconstructed step label must equal {RECONSTRUCTION_LABEL!r}.",
                f"{prefix}.label",
            )
        )
    if step.quote is not None and str(step.quote).strip():
        issues.append(
            ValidationIssue("invented_quote", "Reconstructed step must not carry a lecture quote.", f"{prefix}.quote")
        )
    if step.start_time is not None or step.end_time is not None or step.timestamp is not None:
        issues.append(
            ValidationIssue("invented_timestamp", "Reconstructed step must not carry any timestamp.", prefix)
        )
    if step.source_anchor_ids:
        issues.append(
            ValidationIssue(
                "invented_attribution",
                "Reconstructed step must not link directly to source anchor IDs as lecture evidence.",
                f"{prefix}.source_anchor_ids",
            )
        )
    if step.verified:
        issues.append(
            ValidationIssue(
                "verification_badge_forbidden",
                "Reconstructed step must not be marked verified.",
                f"{prefix}.verified",
            )
        )
    if step.verification_badge is not None and str(step.verification_badge).strip():
        issues.append(
            ValidationIssue(
                "verification_badge_forbidden",
                "Reconstructed step must not carry a verification badge.",
                f"{prefix}.verification_badge",
            )
        )
    if step.attribution is not None and str(step.attribution).strip():
        issues.append(
            ValidationIssue(
                "invented_attribution",
                "Reconstructed step must not carry source attribution text.",
                f"{prefix}.attribution",
            )
        )
    for premise_idx, premise in enumerate(step.declared_premises):
        if not isinstance(premise, str) or not premise.strip() or len(premise) > MAX_PREMISE_TEXT_LEN:
            issues.append(
                ValidationIssue(
                    "unsupported_premise",
                    "Declared premise must be a short non-empty string backed by a known anchor.",
                    f"{prefix}.declared_premises[{premise_idx}]",
                )
            )
            continue
        norm_premise = _norm_text(premise).casefold()
        # A premise is only considered supported if it matches known anchor text directly.
        if not any(norm_premise in text for text in allowed_premises):
            issues.append(
                ValidationIssue(
                    "unsupported_premise",
                    f"Declared premise {premise!r} is not supported by either known anchor.",
                    f"{prefix}.declared_premises[{premise_idx}]",
                )
            )


def validate_reconstruction(
    candidate: ReconstructionCandidate,
    *,
    max_steps: int = MAX_BRIDGE_STEPS,
) -> ValidationResult:
    """Validate a bounded algebra reconstruction candidate structurally.

    Always preserves the original gap (``preserve_gap=True``) and withholds
    all AI steps (``display_steps=()``) when any issue is found.
    """
    issues: list[ValidationIssue] = []

    if not isinstance(candidate.example_id, str) or not candidate.example_id.strip():
        issues.append(
            ValidationIssue("invalid_example_id", "Candidate requires a non-empty example_id.", "example_id")
        )
    if not isinstance(candidate.gap_id, str) or not candidate.gap_id.strip():
        issues.append(
            ValidationIssue("missing_gap_id", "Candidate must name the original gap_id it sits beside.", "gap_id")
        )
    if not candidate.gap_preserved:
        issues.append(
            ValidationIssue("gap_not_preserved", "The original gap must stay visible beside reconstructed algebra.", "gap_preserved")
        )
    if not candidate.known_inputs_separate:
        issues.append(
            ValidationIssue("inputs_not_separate", "Known source expressions must remain separate from AI steps.", "known_inputs_separate")
        )
    if not candidate.hideable:
        issues.append(
            ValidationIssue("not_hideable", "Reconstructed algebra must be hideable.", "hideable")
        )
    if not candidate.lecture_account_unchanged:
        issues.append(
            ValidationIssue(
                "lecture_account_changed",
                "Showing or hiding reconstructed algebra must not change the lecture account.",
                "lecture_account_unchanged",
            )
        )
    if candidate.is_complete_proof:
        issues.append(
            ValidationIssue("proof_too_large", "Reconstructing an entire proof is not allowed.", "is_complete_proof")
        )
    if candidate.reconstructs_missing_example:
        issues.append(
            ValidationIssue("missing_example_forbidden", "Inventing a missing worked example is not allowed.", "reconstructs_missing_example")
        )
    for premise_idx, premise in enumerate(candidate.unsupported_premises):
        if isinstance(premise, str) and premise.strip():
            issues.append(
                ValidationIssue(
                    "unsupported_premise",
                    f"Unsupported premise introduced: {premise.strip()!r}.",
                    f"unsupported_premises[{premise_idx}]",
                )
            )
        else:
            issues.append(
                ValidationIssue(
                    "unsupported_premise",
                    "Candidate declares an unsupported premise.",
                    f"unsupported_premises[{premise_idx}]",
                )
            )

    for target_idx, target in enumerate(candidate.revision_targets):
        normalized_target = target.strip().casefold() if isinstance(target, str) else ""
        if normalized_target in FORBIDDEN_REVISION_TARGETS:
            issues.append(
                ValidationIssue(
                    "revision_leakage",
                    f"Reconstructed algebra cannot be included in {normalized_target!r}.",
                    f"revision_targets[{target_idx}]",
                )
            )

    known_ids: list[str] = []
    start = candidate.start_anchor
    end = candidate.end_anchor

    if start is None:
        issues.append(
            ValidationIssue(
                "missing_start_anchor",
                "A clear starting source anchor is required; preserve the gap when only a final expression is known.",
                "start_anchor",
            )
        )
    else:
        _validate_anchor(start, "start_anchor", issues)
        if isinstance(start.anchor_id, str) and start.anchor_id.strip():
            known_ids.append(start.anchor_id)

    if end is None:
        issues.append(
            ValidationIssue(
                "missing_end_anchor",
                "A clear ending source anchor is required.",
                "end_anchor",
            )
        )
    else:
        _validate_anchor(end, "end_anchor", issues)
        if isinstance(end.anchor_id, str) and end.anchor_id.strip() and end.anchor_id not in known_ids:
            known_ids.append(end.anchor_id)

    if start is not None and end is not None:
        if start.anchor_id == end.anchor_id:
            issues.append(
                ValidationIssue("duplicate_anchor", "Start and end anchors must be distinct expressions.", "end_anchor.anchor_id")
            )
        if start.example_id != end.example_id or start.example_id != candidate.example_id:
            issues.append(
                ValidationIssue(
                    "mismatched_example",
                    "Both source anchors and the candidate must belong to the same worked example.",
                    "end_anchor.example_id",
                )
            )
        if _is_valid_order(start.order) and _is_valid_order(end.order) and start.order >= end.order:
            issues.append(
                ValidationIssue(
                    "anchor_order_invalid",
                    "Start anchor must strictly precede end anchor in class/example order.",
                    "end_anchor.order",
                )
            )
        if (
            start.end_time is not None
            and end.start_time is not None
            and _is_finite_non_negative(start.end_time)
            and _is_finite_non_negative(end.start_time)
            and end.start_time < start.end_time
        ):
            issues.append(
                ValidationIssue(
                    "anchor_order_invalid",
                    "End anchor timestamp cannot precede start anchor timestamp.",
                    "end_anchor.start_time",
                )
            )

    if not candidate.steps:
        issues.append(
            ValidationIssue("empty_steps", "Reconstruction candidate must include at least one algebraic step.", "steps")
        )
    elif len(candidate.steps) > max_steps:
        issues.append(
            ValidationIssue(
                "proof_too_large",
                f"Reconstruction exceeds the maximum of {max_steps} short algebra steps.",
                "steps",
            )
        )

    allowed_premises = _known_anchor_texts(start, end)
    seen_step_ids: set[str] = set()
    for idx, step in enumerate(candidate.steps):
        _validate_step(step, idx, allowed_premises, issues)
        if isinstance(step.step_id, str) and step.step_id.strip():
            if step.step_id in seen_step_ids:
                issues.append(
                    ValidationIssue("duplicate_step_id", f"Duplicate step_id {step.step_id!r}.", f"steps[{idx}].step_id")
                )
            seen_step_ids.add(step.step_id)

    allowed = not issues
    return ValidationResult(
        allowed=allowed,
        preserve_gap=True,
        issues=tuple(issues),
        display_steps=tuple(candidate.steps) if allowed else (),
        known_anchor_ids=tuple(known_ids),
    )


def filter_for_surface(result: ValidationResult, surface: str) -> tuple[ReconstructedStep, ...]:
    """Return reconstructed steps only for allowed display surfaces (``"notes"``).

    Explanation, formula sheet, learning checklist, and future evidence never
    receive reconstructed steps.
    """
    if not result.allowed:
        return ()
    if not isinstance(surface, str):
        return ()
    if surface.strip().casefold() in ALLOWED_DISPLAY_SURFACES:
        return result.display_steps
    return ()
