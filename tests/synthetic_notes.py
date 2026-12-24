"""Synthetic lecture and synthetic provider reply shared by the cloud-notes tests and render checks.

Everything here is invented for tests: a made-up lecture about discrete distributions, spoken in words the way a
transcript spells equations. It carries no real recording, screenshot or private text.
"""

from __future__ import annotations


def _num(name: str) -> dict:
    return {"type": "mi", "value": name}


def _mn(value: str) -> dict:
    return {"type": "mn", "value": value}


def _mo(value: str) -> dict:
    return {"type": "mo", "value": value}


def _sub(base: str, sub: str) -> dict:
    return {"type": "msub", "base": _num(base), "sub": _num(sub)}


def _row(*items: dict) -> dict:
    return {"type": "mrow", "items": list(items)}


def math(expr: dict, text: str, spoken: str = "", boxed: bool = False) -> dict:
    return {"expr": expr, "text": text, "spoken": spoken or text, "boxed": boxed}


MEAN = math(
    _row(
        _num("μ"),
        _mo("="),
        {
            "type": "sum",
            "lower": _row(_num("i"), _mo("="), _mn("1")),
            "upper": _num("n"),
            "body": _row(_sub("x", "i"), _sub("p", "i")),
        },
    ),
    "μ = Σ_{i=1}^{n} x_i p_i",
    "mu equals the sum from i equals one to n of x i times p i",
    boxed=True,
)
VARIANCE = math(
    _row(
        {"type": "msup", "base": _num("σ"), "sup": _mn("2")},
        _mo("="),
        {
            "type": "sum",
            "lower": _row(_num("i"), _mo("="), _mn("1")),
            "upper": _num("n"),
            "body": _row(
                {"type": "msup", "base": {"type": "parens", "inner": _row(_sub("x", "i"), _mo("−"), _num("μ"))}, "sup": _mn("2")},
                _sub("p", "i"),
            ),
        },
    ),
    "σ² = Σ (x_i − μ)² p_i",
    "sigma squared equals the sum of x i minus mu squared times p i",
)
DENSITY = math(
    _row(
        {"type": "int", "lower": _mn("0"), "upper": _num("∞"), "body": _row(_num("f"), {"type": "parens", "inner": _num("x")}, _num("dx"))},
        _mo("="),
        _mn("1"),
    ),
    "∫_0^∞ f(x) dx = 1",
    "the integral from zero to infinity of f of x dx equals one",
)
PIECE = math(
    _row(
        _num("f"),
        {"type": "parens", "inner": _num("x")},
        _mo("="),
        {
            "type": "cases",
            "rows": [
                {"expr": _num("c"), "cond": {"type": "mtext", "value": "0 ≤ x ≤ a"}},
                {"expr": _mn("0"), "cond": {"type": "mtext", "value": "otherwise"}},
            ],
        },
    ),
    "f(x) = c if 0 ≤ x ≤ a, otherwise 0",
    "f of x equal to c when x is between zero and a and zero otherwise",
)
NORM_STEP1 = math(_row(_num("c"), _num("a"), _mo("="), _mn("1")), "c a = 1", "c times a equals one")
NORM_STEP2 = math(
    _row(_num("c"), _mo("="), {"type": "mfrac", "num": _mn("1"), "den": _num("a")}),
    "c = 1/a",
    "c equals one over a",
    boxed=True,
)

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


def _src(passage: dict, quote: str | None = None) -> dict:
    return {"passage_id": passage["id"], "quote": quote if quote is not None else passage["text"]}


def model_reply(passages: list[dict]) -> dict:
    """A complete v2 reply a model could return for the synthetic lecture."""
    p = passages
    return {
        "title": "Discrete and continuous distributions",
        "main_topic": "How the mean, the spread and the density condition are defined for each kind of variable.",
        "progression": [
            "Define the mean as a weighted sum",
            ["Define the variance and see why it is never negative"],
            ["Move to a density that integrates to ", {"math": math(_mn("1"), "1")}],
            "Normalise a flat density",
        ],
        "closing_note": "Next class continues with the expectation of functions of a random variable.",
        "overview": "The lecture first fixes the discrete quantities, then repeats the idea for a continuous density.",
        "timeline": [
            {"title": "Plan and the mean", "start_passage_id": p[0]["id"], "end_passage_id": p[1]["id"],
             "points": ["The mean is a weighted average", ["Written ", {"math": MEAN}]]},
            {"title": "Variance and spread", "start_passage_id": p[2]["id"], "end_passage_id": p[4]["id"],
             "points": ["Variance is never negative", "Part of the shortcut derivation was not audible"]},
            {"title": "Densities and normalising", "start_passage_id": p[5]["id"], "end_passage_id": p[8]["id"],
             "points": ["A density integrates to one", "A flat density needs a finite width"]},
            {"title": "Where the next class picks up", "start_passage_id": p[9]["id"], "end_passage_id": p[9]["id"], "points": []},
        ],
        "map": {
            "intro": "Read top to bottom: each card builds on the one above.",
            "levels": [
                {"cards": [{"title": "Distributions", "subtitle": "Discrete and continuous", "tone": "primary", "size": "wide", "topic_id": "t-discrete", "sources": [_src(p[0])]}]},
                {"cards": [{"title": "Mean", "math": MEAN, "tone": "accent", "size": "wide", "topic_id": "t-discrete", "sources": [_src(p[1])]}]},
                {"cards": [
                    {"title": "Variance", "math": VARIANCE, "tone": "plain", "size": "small", "topic_id": "t-discrete", "sources": [_src(p[2])]},
                    {"title": "Density", "math": DENSITY, "tone": "plain", "size": "small", "topic_id": "t-continuous", "sources": [_src(p[5])]},
                    {"title": "Flat case", "math": PIECE, "tone": "plain", "size": "small", "topic_id": "t-continuous", "sources": [_src(p[6])]},
                ]},
                {"cards": [{"title": "Normalising constant", "math": NORM_STEP2, "tone": "outline", "size": "wide", "topic_id": "t-continuous", "sources": [_src(p[7])]}]},
            ],
        },
        "connections": ["The mean and the variance share one weighted-sum shape.", "The density replaces the sum with an integral."],
        "topics": [
            {
                "id": "t-discrete", "title": "Discrete quantities", "emphasis": "A weighted sum defines both quantities.",
                "start_passage_id": p[1]["id"], "end_passage_id": p[4]["id"], "time_note": None,
                "blocks": [
                    {"type": "paragraph", "text": ["The lecturer defines ", {"math": math(_num("μ"), "μ")}, " as a weighted average of the values."], "sources": [_src(p[1])]},
                    {"type": "main_idea", "text": "Each value is weighted by how likely it is.", "sources": [_src(p[1])]},
                    {"type": "formula", "math": MEAN, "sources": [_src(p[1])]},
                    {"type": "formula", "lines": [VARIANCE], "caption": "Variance written out", "sources": [_src(p[2])]},
                    {"type": "bullets", "title": "What to remember", "items": ["Spread: variance is never negative", "Weights: the probabilities add to one"], "sources": [_src(p[3])]},
                    {"type": "table", "headers": ["Quantity", "Meaning"], "rows": [["Mean", "Centre of the distribution"], ["Variance", "Spread around the centre"]], "sources": [_src(p[1])]},
                    {"type": "note", "kind": "gap", "text": "The shortcut derivation was not audible.", "sources": [_src(p[4])]},
                ],
                "revise": ["What a probability is", "How a weighted sum behaves"],
            },
            {
                "id": "t-continuous", "title": "Continuous densities", "emphasis": None,
                "start_passage_id": p[5]["id"], "end_passage_id": p[8]["id"], "time_note": None,
                "blocks": [
                    {"type": "formula", "math": DENSITY, "sources": [_src(p[5])]},
                    {"type": "formula", "math": PIECE, "sources": [_src(p[6])]},
                    {"type": "numbered", "style": "letters", "title": "Normalising the flat density", "items": ["Require the area to be one", ["Solve for ", {"math": math(_num("c"), "c")}]], "sources": [_src(p[7])]},
                    {"type": "cards", "cards": [{"title": "Area condition", "math": NORM_STEP1}, {"title": "Constant", "math": NORM_STEP2}], "sources": [_src(p[7])]},
                    {"type": "subheading", "label": "Limit", "text": "A finite width is required"},
                    {"type": "paragraph", "text": "The flat density cannot cover the whole line.", "sources": [_src(p[8])]},
                ],
                "revise": ["What an integral measures"],
            },
        ],
        "highlights": [
            {"id": "h-key", "title": "The most important idea: weights add to one", "start_passage_id": p[1]["id"], "end_passage_id": p[2]["id"], "time_note": None,
             "blocks": [{"type": "paragraph", "text": "Everything above depends on the weights adding to one.", "sources": [_src(p[1])]}]},
            {"id": "h-problems", "title": "The normalising rule, needed for problems", "start_passage_id": None, "end_passage_id": None, "time_note": "Used throughout the problem set",
             "blocks": [{"type": "formula", "math": NORM_STEP2, "sources": [_src(p[7])]}]},
        ],
        "formula_sheet": [
            {"label": "Mean", "conditions": "Discrete values", "section_id": "t-discrete", "math": MEAN, "sources": [_src(p[1])]},
            {"label": "Variance", "conditions": "Discrete values", "section_id": "t-discrete", "math": VARIANCE, "sources": [_src(p[2])]},
        ],
        "learning_checklist": [
            {"id": "c1", "text": "State the mean as a weighted sum", "section_id": "t-discrete", "sources": [_src(p[1])]},
            {"id": "c2", "text": "Normalise a flat density", "section_id": "t-continuous", "sources": [_src(p[7])]},
        ],
    }
