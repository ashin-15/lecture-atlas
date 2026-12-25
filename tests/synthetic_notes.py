"""Synthetic lecture and synthetic provider replies shared by the cloud-notes tests and render checks.

Everything here is invented for tests: a made-up lecture about discrete distributions, spoken in words the way a
transcript spells equations. It carries no real recording, screenshot or private text. sample_replies.json is real:
what Claude Code returned, request by request, for the bundled sample chapter "Symmetric matrix spectral bounds".
"""

from __future__ import annotations

import copy
import json
from pathlib import Path

SAMPLE_REPLIES = json.loads((Path(__file__).parent / "sample_replies.json").read_text())

MEAN = "\\mu = \\sum_{i=1}^{n} x_i p_i"
MEAN_WORDS = "mu equals the sum from i equals one to n of x i times p i"
VARIANCE = "\\sigma^2 = \\sum_{i=1}^{n} (x_i - \\mu)^2 p_i"
VARIANCE_WORDS = "sigma squared equals the sum of x i minus mu squared times p i"
DENSITY = "\\int_0^\\infty f(x)\\,dx = 1"
DENSITY_WORDS = "the integral from zero to infinity of f of x dx equals one"
CONSTANT = "c = \\frac{1}{a}"
CONSTANT_WORDS = "c equals one over a"

LECTURE = {"course": "STAT 120", "title": "Discrete and continuous distributions", "day": "2026-11-03"}

# (start, end, tag, label, text) - equations are spelled in words, as a transcript does.
PASSAGES = [
    (0.0, 8.0, "Intro", "Plan", "Today we compare a discrete distribution with a continuous one and the quantities each defines."),
    (8.5, 20.0, "Definition", "Mean", "The mean mu equals the sum from i equals one to n of x i times p i, a weighted average of the values."),
    (20.5, 33.0, "Equation", "Variance", "The variance sigma squared equals the sum of x i minus mu squared times p i."),
    (33.5, 45.0, "Remark", "Spread", "Notice that variance measures spread and is never negative."),
    (45.5, 58.0, "Gap", "Board work", "[Chalkboard derivation of the shortcut formula is not audible.]"),
    (58.5, 72.0, "Definition", "Density", "For a continuous variable the density f of x must satisfy the integral from zero to infinity of f of x dx equals one."),
    (72.5, 88.0, "Example", "Flat density", "A flat density has f of x equal to c when x is between zero and a and zero otherwise."),
    (88.5, 101.0, "Result", "Normalising", "So c times a equals one, which gives c equals one over a."),
    (101.5, 115.0, "Caveat", "Limits", "This only works when a is finite, so we cannot use a flat density on the whole line."),
    (115.5, 126.0, "Outro", "Next class", "Next class we continue with expectation of functions of a random variable."),
]


def build_lecture(library, *, lecture: dict | None = None) -> tuple[int, list[dict]]:
    """Insert the synthetic lecture and return its id and stored passages."""
    meta = {**LECTURE, **(lecture or {})}
    with library.connect() as db:
        cur = db.execute(
            "INSERT INTO lectures(course, title, day, seconds, audio, sample) VALUES(?,?,?,?,?,?)",
            (meta["course"], meta["title"], meta["day"], PASSAGES[-1][1], "", 0),
        )
        lid = cur.lastrowid
        for start, end, tag, label, text in PASSAGES:
            db.execute(
                "INSERT INTO passages(lecture, start, end, text, tag, label) VALUES(?,?,?,?,?,?)",
                (lid, start, end, text, tag, label),
            )
    return lid, library.passages(lid)


def full_reply(passages: list[dict]):
    return two_requests(topic_reply(passages), notes_reply())


def two_requests(topics: dict, notes: dict):
    """A stand-in's answer: the topic list for the first request, the notes for the one that carries a checked list."""
    return lambda body: notes if "\n\nEXTRACTED TOPICS:" in _request_text(body) else topics


def _request_text(body: object) -> str:
    if isinstance(body, str):
        return body
    return (body.get("messages") or body.get("input"))[0]["content"]


def _claim(kind: str, text: str, passage: dict, latex: str | None = None, garbled: bool = False) -> dict:
    return {"kind": kind, "text": text, "latex": latex, "garbled": garbled, "sources": [{"passage_id": passage["id"], "quote": passage["text"]}]}


def topic_reply(passages: list[dict]) -> dict:
    """A first reply for the synthetic lecture. The app numbers the claims c1 to c9 in this order."""
    p = passages
    return {
        "title": "Discrete and continuous distributions",
        "main_topic": "How the mean, the spread and the density condition are defined for each kind of variable.",
        "topics": [
            {
                "id": "a", "title": "Discrete quantities", "start_passage_id": p[1]["id"], "end_passage_id": p[4]["id"],
                "summary": "A weighted sum defines the mean $\\mu$ and the variance.", "emphasis": "high",
                "claims": [
                    _claim("definition", "The mean is a weighted average.", p[1], MEAN),
                    _claim("formula", "The variance formula.", p[2], VARIANCE),
                    _claim("statement", "Variance is never negative.", p[3]),
                    _claim("gap", "The shortcut derivation was not audible.", p[4]),
                ],
            },
            {
                "id": "b", "title": "Continuous densities", "start_passage_id": p[5]["id"], "end_passage_id": p[9]["id"],
                "summary": "A density must integrate to one.", "emphasis": "normal",
                "claims": [
                    _claim("definition", "The density condition.", p[5], DENSITY),
                    _claim("example", "A flat density.", p[6]),
                    _claim("step", "Solve for the constant.", p[7], CONSTANT),
                    _claim("caveat", "The width must be finite.", p[8]),
                    _claim("announcement", "Next class covers expectation of functions.", p[9]),
                ],
            },
        ],
    }


def notes_reply() -> dict:
    """A complete second reply for the synthetic lecture."""
    return copy.deepcopy({
        "title": "Discrete and continuous distributions",
        "overview": "A distribution is summarised by weighted sums; a density replaces the sum with an integral.",
        "topics": [
            {
                "id": "t1",
                "idea": {"text": "Each value counts in proportion to its probability.", "origin": "lecture", "claims": ["c1"]},
                "main_formula": {
                    "type": "formula", "name": "Mean", "latex": MEAN, "spoken": MEAN_WORDS, "conditions": "The $p_i$ add to one.",
                    "key_result": True, "origin": "lecture", "claims": ["c1"],
                },
                "meaning": [
                    {"type": "formula", "name": "Variance", "latex": VARIANCE, "spoken": VARIANCE_WORDS, "conditions": None,
                     "key_result": False, "origin": "lecture", "claims": ["c2"]},
                    {"type": "table", "headers": ["Quantity", "Meaning"], "rows": [["Mean", "Centre"], ["Variance", "Spread"]],
                     "origin": "lecture", "claims": ["c1", "c3"]},
                ],
                "working": [
                    {
                        "type": "derivation", "title": "The shortcut formula", "setup": "Expand the square.",
                        "steps": [
                            {"why": "Multiply out.", "latex": "\\sigma^2 = \\sum x_i^2 p_i - 2\\mu\\sum x_i p_i + \\mu^2", "spoken": None, "origin": None},
                            {"why": "Use the mean.", "latex": "\\sigma^2 = \\sum x_i^2 p_i - \\mu^2", "spoken": None, "origin": None},
                        ],
                        "key_result": True, "origin": "standard", "claims": ["c4"],
                    },
                ],
                "principle": {"name": "Linearity of expectation", "why": "It lets the sum be split term by term.", "origin": "standard", "claims": []},
                "remarks": [],
            },
            {
                "id": "t2",
                "idea": {"text": "A density must enclose an area of one.", "origin": "lecture", "claims": ["c5"]},
                "main_formula": {
                    "type": "formula", "name": "Density condition", "latex": DENSITY, "spoken": DENSITY_WORDS, "conditions": None,
                    "key_result": True, "origin": "lecture", "claims": ["c5"],
                },
                "meaning": [
                    {"type": "bullets", "title": None, "items": ["The area is a probability.", "The width must be finite."],
                     "origin": "lecture", "claims": ["c8"]},
                ],
                "working": [
                    {
                        "type": "example", "title": "A flat density", "setup": "Let $f(x) = c$ on $[0, a]$.",
                        "steps": [
                            {"why": "Set the area to one.", "latex": "c a = 1", "spoken": "c times a equals one", "origin": None},
                            {"why": "Divide by $a$.", "latex": CONSTANT, "spoken": CONSTANT_WORDS, "origin": None},
                        ],
                        "key_result": True, "origin": "lecture", "claims": ["c6", "c7"],
                    },
                ],
                "principle": {"name": "Normalisation", "why": "Total probability is one.", "origin": "standard", "claims": []},
                "remarks": [
                    {"type": "remark", "kind": "announcement", "text": "The lecturer continues with expectation next class.",
                     "origin": "lecture", "claims": ["c9"]},
                ],
            },
        ],
        "central_formula": {"name": "Mean", "latex": MEAN, "topic_id": "t1"},
        "map": {
            "nodes": [
                {"id": "density", "title": "Density", "latex": DENSITY, "topic_id": "t2"},
                {"id": "variance", "title": "Variance", "latex": VARIANCE, "topic_id": "t1"},
                {"id": "mean", "title": "Mean", "latex": MEAN, "topic_id": "t1"},
                {"id": "weights", "title": "Weights", "latex": None, "topic_id": "t1"},
            ],
            "links": [
                {"from": "weights", "to": "mean", "why": "The mean weights each value."},
                {"from": "mean", "to": "variance", "why": "Spread is measured from the mean."},
                {"from": "weights", "to": "density", "why": "The sum becomes an integral."},
            ],
        },
        "learning_checklist": [
            {"id": "c1", "text": "State the mean as a weighted sum", "topic_id": "t1"},
            {"id": "c2", "text": "Normalise a flat density", "topic_id": "t2"},
        ],
    })
