"""Synthetic tests for standalone bounded algebra reconstruction checks.

Each test states the intent it guards. All fixtures are disposable
and independent of unfinished Notes code, live services, or private lectures.
"""

from __future__ import annotations

import math
import unittest
from dataclasses import replace

from lecture_atlas.reconstruction import (
    FORBIDDEN_REVISION_TARGETS,
    MAX_BRIDGE_STEPS,
    RECONSTRUCTION_LABEL,
    ReconstructedStep,
    ReconstructionCandidate,
    SourceAnchor,
    check_sign_ambiguity,
    filter_for_surface,
    validate_reconstruction,
)


def _basel_start() -> SourceAnchor:
    return SourceAnchor(
        anchor_id="a-basel-start",
        example_id="ex-basel",
        order=1,
        expression="π² = π²/3 + 4S",
        quote="From Parseval we have pi squared equals pi squared over three plus 4S.",
        start_time=120.0,
        end_time=128.5,
    )


def _basel_end() -> SourceAnchor:
    return SourceAnchor(
        anchor_id="a-basel-end",
        example_id="ex-basel",
        order=3,
        expression="S = π²/6",
        quote="So S equals pi squared over six.",
        start_time=140.0,
        end_time=144.2,
    )


def _basel_steps() -> tuple[ReconstructedStep, ...]:
    return (
        ReconstructedStep(
            step_id="s-1",
            expression="Subtract π²/3 from both sides: 4S = 2π²/3.",
        ),
        ReconstructedStep(
            step_id="s-2",
            expression="Divide both sides by 4: S = π²/6.",
        ),
    )


def _basel_candidate(**overrides) -> ReconstructionCandidate:
    base = ReconstructionCandidate(
        example_id="ex-basel",
        gap_id="gap-basel-1",
        gap_preserved=True,
        start_anchor=_basel_start(),
        end_anchor=_basel_end(),
        steps=_basel_steps(),
    )
    return replace(base, **overrides)


class ReconstructionValidationTests(unittest.TestCase):
    """Intent: the approved bridge rules and standalone contract."""

    def test_valid_basel_bridge_between_two_clear_ordered_anchors(self) -> None:
        # Intent: bridge rules, Basel worked example allows short labeled algebra between clear ordered anchors.
        result = validate_reconstruction(_basel_candidate())
        self.assertTrue(result.allowed)
        self.assertTrue(result.preserve_gap)
        self.assertEqual(result.issues, ())
        self.assertEqual(len(result.display_steps), 2)
        self.assertEqual(result.label, "AI reconstruction · not spoken")
        self.assertEqual(result.known_anchor_ids, ("a-basel-start", "a-basel-end"))
        self.assertTrue(result.structural_only)
        self.assertEqual(result.mathematical_correctness, "not_verified")
        self.assertEqual(result.verification_scope, "structural_only")
        self.assertEqual(filter_for_surface(result, "notes"), result.display_steps)

    def test_basel_final_only_preserves_gap_and_withholds_steps(self) -> None:
        # Intent: bridge rules, explicitly states final-only Basel sum must preserve the gap without guessing.
        candidate = _basel_candidate(start_anchor=None)
        result = validate_reconstruction(candidate)
        self.assertFalse(result.allowed)
        self.assertTrue(result.preserve_gap)
        self.assertEqual(result.display_steps, ())
        self.assertEqual(result.known_anchor_ids, ("a-basel-end",))
        codes = {issue.code for issue in result.issues}
        self.assertIn("missing_start_anchor", codes)
        self.assertEqual(filter_for_surface(result, "notes"), ())

    def test_missing_end_anchor_is_rejected(self) -> None:
        # Intent: Two clear anchors are required; start-only cannot bridge to an unknown result.
        result = validate_reconstruction(_basel_candidate(end_anchor=None))
        self.assertFalse(result.allowed)
        self.assertTrue(result.preserve_gap)
        self.assertIn("missing_end_anchor", {i.code for i in result.issues})
        self.assertEqual(result.known_anchor_ids, ("a-basel-start",))

    def test_structural_validation_does_not_claim_mathematical_correctness(self) -> None:
        # Intent: the standalone contract must distinguish structural validation from mathematical correctness.
        wrong_math_steps = (
            ReconstructedStep(step_id="s-wrong-1", expression="Subtract π²/3 incorrectly: 4S = π²/3."),
            ReconstructedStep(step_id="s-wrong-2", expression="Divide by 4: S = π²/12."),
        )
        result = validate_reconstruction(_basel_candidate(steps=wrong_math_steps))
        self.assertTrue(result.allowed)
        self.assertTrue(result.structural_only)
        self.assertEqual(result.verification_scope, "structural_only")
        self.assertEqual(result.mathematical_correctness, "not_verified")

    def test_unclear_and_conflicting_sign_anchors_are_rejected(self) -> None:
        # Intent: bridge rules, forbids reconstructing across unclear audio or conflicting audio/transcript signs.
        unclear_start = replace(_basel_start(), is_clear=False)
        res_unclear = validate_reconstruction(_basel_candidate(start_anchor=unclear_start))
        self.assertFalse(res_unclear.allowed)
        self.assertIn("unclear_anchor", {i.code for i in res_unclear.issues})

        conflict_end = replace(_basel_end(), has_conflict=True, expression="S = -π²/6")
        res_conflict = validate_reconstruction(_basel_candidate(end_anchor=conflict_end))
        self.assertFalse(res_conflict.allowed)
        self.assertIn("conflicting_anchor", {i.code for i in res_conflict.issues})

        ambiguous_start = replace(_basel_start(), expression="π² = π²/3 ± 4S")
        self.assertTrue(check_sign_ambiguity(ambiguous_start.expression))
        res_ambiguous = validate_reconstruction(_basel_candidate(start_anchor=ambiguous_start))
        self.assertFalse(res_ambiguous.allowed)
        self.assertIn("ambiguous_expression", {i.code for i in res_ambiguous.issues})

    def test_ambiguous_sign_in_step_is_rejected(self) -> None:
        # Intent: Reconstructed steps must not introduce ambiguous signs like +/- or [unclear].
        steps = (ReconstructedStep(step_id="s-1", expression="4S = +/- 2π²/3"),)
        result = validate_reconstruction(_basel_candidate(steps=steps))
        self.assertFalse(result.allowed)
        self.assertIn("ambiguous_step_expression", {i.code for i in result.issues})

    def test_mismatched_examples_are_rejected(self) -> None:
        # Intent: Both anchors must come from the same worked example (do not mix square wave and Basel).
        square_wave_start = SourceAnchor(
            anchor_id="a-sq-1",
            example_id="ex-square-wave",
            order=1,
            expression="S(x) = [f(x⁻) + f(x⁺)] / 2",
            quote="At a jump the series converges to the midpoint.",
            start_time=60.0,
            end_time=65.0,
        )
        result = validate_reconstruction(_basel_candidate(start_anchor=square_wave_start))
        self.assertFalse(result.allowed)
        self.assertIn("mismatched_example", {i.code for i in result.issues})

        wrong_candidate_id = _basel_candidate(example_id="ex-other")
        res_candidate = validate_reconstruction(wrong_candidate_id)
        self.assertFalse(res_candidate.allowed)
        self.assertIn("mismatched_example", {i.code for i in res_candidate.issues})

    def test_out_of_order_and_duplicate_anchors_are_rejected(self) -> None:
        # Intent: Source anchors must be distinct and strictly ordered.
        reversed_start = replace(_basel_start(), order=5)
        res_rev = validate_reconstruction(_basel_candidate(start_anchor=reversed_start))
        self.assertFalse(res_rev.allowed)
        self.assertIn("anchor_order_invalid", {i.code for i in res_rev.issues})

        same_order = replace(_basel_start(), order=3)
        res_same = validate_reconstruction(_basel_candidate(start_anchor=same_order))
        self.assertFalse(res_same.allowed)
        self.assertIn("anchor_order_invalid", {i.code for i in res_same.issues})

        dup_end = replace(_basel_end(), anchor_id=_basel_start().anchor_id)
        res_dup = validate_reconstruction(_basel_candidate(end_anchor=dup_end))
        self.assertFalse(res_dup.allowed)
        self.assertIn("duplicate_anchor", {i.code for i in res_dup.issues})

        bad_time_end = replace(_basel_end(), start_time=125.0, end_time=126.0)
        res_time = validate_reconstruction(_basel_candidate(end_anchor=bad_time_end))
        self.assertFalse(res_time.allowed)
        self.assertIn("anchor_order_invalid", {i.code for i in res_time.issues})

    def test_non_finite_or_reversed_anchor_times_are_rejected(self) -> None:
        # Intent: Anchor timestamps must be valid non-negative finite ranges when supplied.
        nan_start = replace(_basel_start(), start_time=math.nan)
        self.assertIn("invalid_anchor_time", {i.code for i in validate_reconstruction(_basel_candidate(start_anchor=nan_start)).issues})

        rev_end = replace(_basel_end(), start_time=150.0, end_time=140.0)
        self.assertIn("invalid_anchor_time", {i.code for i in validate_reconstruction(_basel_candidate(end_anchor=rev_end)).issues})

    def test_redacted_and_gap_only_anchors_are_rejected(self) -> None:
        # Intent: Redacted passages and gap-only markers cannot ground a reconstruction.
        redacted_start = replace(_basel_start(), is_redacted=True)
        self.assertIn("redacted_anchor", {i.code for i in validate_reconstruction(_basel_candidate(start_anchor=redacted_start)).issues})

        placeholder_start = replace(_basel_start(), quote="Then [REDACTED] gives this.")
        self.assertIn("redacted_anchor", {i.code for i in validate_reconstruction(_basel_candidate(start_anchor=placeholder_start)).issues})

        gap_only_start = replace(_basel_start(), is_gap_only=True)
        self.assertIn("gap_only_anchor", {i.code for i in validate_reconstruction(_basel_candidate(start_anchor=gap_only_start)).issues})

    def test_gap_must_stay_preserved_and_inputs_hideable(self) -> None:
        # Intent: bridge rules, requires preserving the gap, keeping inputs separate, and allowing hiding without changing the lecture account.
        self.assertIn("gap_not_preserved", {i.code for i in validate_reconstruction(_basel_candidate(gap_preserved=False)).issues})
        self.assertIn("missing_gap_id", {i.code for i in validate_reconstruction(_basel_candidate(gap_id="")).issues})
        self.assertIn("inputs_not_separate", {i.code for i in validate_reconstruction(_basel_candidate(known_inputs_separate=False)).issues})
        self.assertIn("not_hideable", {i.code for i in validate_reconstruction(_basel_candidate(hideable=False)).issues})
        self.assertIn("lecture_account_changed", {i.code for i in validate_reconstruction(_basel_candidate(lecture_account_unchanged=False)).issues})

    def test_wrong_label_is_rejected(self) -> None:
        # Intent: Every reconstructed step must carry the exact approved label.
        steps = (replace(_basel_steps()[0], label="AI suggestion"),)
        result = validate_reconstruction(_basel_candidate(steps=steps))
        self.assertFalse(result.allowed)
        self.assertIn("wrong_label", {i.code for i in result.issues})

    def test_invented_quote_timestamp_attribution_and_badge_are_rejected(self) -> None:
        # Intent: Reconstructed steps must carry no lecture quote, timestamp, source link, attribution, or verification badge.
        bad_steps = (
            ReconstructedStep(
                step_id="s-bad",
                expression="As the professor said, 4S = 2π²/3.",
                label=RECONSTRUCTION_LABEL,
                quote="subtract pi squared over three",
                start_time=130.0,
                end_time=132.0,
                timestamp=131.0,
                source_anchor_ids=("a-basel-start",),
                verified=True,
                verification_badge="checked",
                attribution="From the lecture audio",
            ),
        )
        result = validate_reconstruction(_basel_candidate(steps=bad_steps))
        self.assertFalse(result.allowed)
        codes = {i.code for i in result.issues}
        self.assertTrue(
            {
                "invented_quote",
                "invented_timestamp",
                "invented_attribution",
                "verification_badge_forbidden",
            }.issubset(codes)
        )

    def test_unsupported_premises_are_rejected(self) -> None:
        # Intent: bridge rules, forbids inferring unheard premises.
        res_candidate = validate_reconstruction(
            _basel_candidate(unsupported_premises=("Assume Parseval identity on [-π, π]",))
        )
        self.assertFalse(res_candidate.allowed)
        self.assertIn("unsupported_premise", {i.code for i in res_candidate.issues})

        step_with_unheard_premise = (
            ReconstructedStep(
                step_id="s-1",
                expression="Using the unheard identity, 4S = 2π²/3.",
                declared_premises=("ζ(2) equals π²/6",),
            ),
        )
        res_step = validate_reconstruction(_basel_candidate(steps=step_with_unheard_premise))
        self.assertFalse(res_step.allowed)
        self.assertIn("unsupported_premise", {i.code for i in res_step.issues})

        step_with_known_premise = (
            ReconstructedStep(
                step_id="s-1",
                expression="Subtract π²/3 from both sides: 4S = 2π²/3.",
                declared_premises=("π² = π²/3 + 4S",),
            ),
        )
        res_ok = validate_reconstruction(_basel_candidate(steps=step_with_known_premise))
        self.assertTrue(res_ok.allowed)

    def test_revision_leakage_is_rejected_and_filtered_out(self) -> None:
        # Intent: bridge rules, excludes reconstructions from Explanation, formula sheet, checklist, and future evidence.
        for target in sorted(FORBIDDEN_REVISION_TARGETS):
            with self.subTest(target=target):
                result = validate_reconstruction(_basel_candidate(revision_targets=(target,)))
                self.assertFalse(result.allowed)
                self.assertIn("revision_leakage", {i.code for i in result.issues})

        valid = validate_reconstruction(_basel_candidate())
        self.assertEqual(filter_for_surface(valid, "notes"), valid.display_steps)
        for target in sorted(FORBIDDEN_REVISION_TARGETS):
            self.assertEqual(filter_for_surface(valid, target), ())
        self.assertEqual(filter_for_surface(valid, "unknown_surface"), ())

    def test_complete_proof_missing_example_and_step_bounds_are_rejected(self) -> None:
        # Intent: Only short algebra inside an existing worked example is permitted.
        self.assertIn("proof_too_large", {i.code for i in validate_reconstruction(_basel_candidate(is_complete_proof=True)).issues})
        self.assertIn(
            "missing_example_forbidden",
            {i.code for i in validate_reconstruction(_basel_candidate(reconstructs_missing_example=True)).issues},
        )
        self.assertIn("empty_steps", {i.code for i in validate_reconstruction(_basel_candidate(steps=())).issues})

        too_many_steps = tuple(
            ReconstructedStep(step_id=f"s-{i}", expression=f"Step {i}: 4S = 2π²/3.")
            for i in range(MAX_BRIDGE_STEPS + 1)
        )
        self.assertIn("proof_too_large", {i.code for i in validate_reconstruction(_basel_candidate(steps=too_many_steps)).issues})

    def test_duplicate_step_ids_are_rejected(self) -> None:
        # Intent: Steps in a bridge need unique identifiers for stable rendering/hiding.
        dup_steps = (
            ReconstructedStep(step_id="s-1", expression="4S = 2π²/3."),
            ReconstructedStep(step_id="s-1", expression="S = π²/6."),
        )
        self.assertIn("duplicate_step_id", {i.code for i in validate_reconstruction(_basel_candidate(steps=dup_steps)).issues})


if __name__ == "__main__":
    unittest.main()
