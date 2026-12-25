"""Text and LaTeX as a model returns them, turned into the runs the reader draws. Nothing here judges the maths itself."""

from __future__ import annotations

import re

MAX_LATEX_CHARS = 2000

# JSON reads an undoubled \frac, \beta, \theta, \rho or \nabla as a control character plus the rest of the command.
_LOST_BACKSLASH = {"\x0c": r"\f", "\x08": r"\b", "\t": r"\t", "\r": r"\r"}
_LOST_N = re.compile(r"\n(?=(?:abla|atural|e|earrow|eg|eq|eqq|exists|i|mid|ot|otin|parallel|rightarrow|u|warrow)(?![a-z]))")
_LOST_LETTER = re.compile(r"[\x08\x0c\t\r](?=[A-Za-z])")

_WRAPPERS = (("$$", "$$"), ("$", "$"), (r"\[", r"\]"), (r"\(", r"\)"))
# An opening dollar touches what follows; a closing one touches what precedes it and is not followed by a digit,
# so "$5 and $6" stays money.
_INLINE = re.compile(r"\\\$|\$\$(?P<double>.+?)\$\$|\\\((?P<paren>.+?)\\\)|\$(?P<single>(?=\S|[\t\r\n][a-z])(?:\\.|[^$\\])*?(?<=\S))\$(?!\d)", re.DOTALL)

_SPACING = re.compile(r"\\(?:[,;:! ]|quad\b|qquad\b|left\b|right\b|displaystyle\b|limits\b|big[lr]?\b|Big[lr]?\b)|~|\s+|[.,;]$")
_SINGLE_BRACES = re.compile(r"\{([A-Za-z0-9])\}")
_RELATION = re.compile(r"=|<|>|\\(?:neq?|leq?|geq?|approx|equiv|sim|simeq|cong|propto|to|rightarrow|implies|iff|Rightarrow|Leftrightarrow)\b")
_ATOM = re.compile(r"-?(?:\\[A-Za-z]+|[A-Za-z0-9.]+)(?:_(?:\{\w+\}|\w))?'*")


def restore_backslashes(text: str) -> str:
    return _LOST_N.sub(r"\\n", _LOST_LETTER.sub(lambda m: _LOST_BACKSLASH[m[0]], text))


def clean_latex(raw: object) -> str:
    """The formula without dollar signs or lost backslashes, or "" when there is none short enough to draw."""
    if not isinstance(raw, str):
        return ""
    text = restore_backslashes(raw).strip()
    for left, right in _WRAPPERS:
        if len(text) > len(left) + len(right) and text.startswith(left) and text.endswith(right):
            text = text[len(left):-len(right)].strip()
            break
    return text if len(text) <= MAX_LATEX_CHARS else ""


def same_formula_key(latex: str) -> str:
    """Two spellings of one formula, such as \\dfrac{1}{2} with thin spaces and \\frac{1}{2}, share this key."""
    text = re.sub(r"\\[dt]frac", r"\\frac", latex)
    text = _SPACING.sub("", text)
    return _SINGLE_BRACES.sub(r"\1", text).rstrip(".,;")


def states_relation(latex: str) -> bool:
    """True when the formula claims something. Naming a value or a range, such as n = 0, claims nothing worth a check."""
    parts = [p.strip() for p in _RELATION.split(latex)]
    return len(parts) > 1 and not all(_ATOM.fullmatch(p) for p in parts)


def text_runs(raw: object, limit: int) -> list:
    """Text split at its inline maths: strings and {"math": {"latex": ...}}."""
    if not isinstance(raw, str):
        return []
    # No real text holds a form feed or a backspace; a tab or line break may be meant, so those wait for the formula itself.
    text = raw.replace("\x0c", r"\f").replace("\x08", r"\b").strip()[:limit]
    runs: list = []

    def add(part: str) -> None:
        if not part:
            return
        if runs and isinstance(runs[-1], str):
            runs[-1] += part
        else:
            runs.append(part)

    at = 0
    for match in _INLINE.finditer(text):
        add(text[at:match.start()])
        at = match.end()
        body = match["double"] or match["paren"] or match["single"]
        latex = clean_latex(body) if body else ""
        if latex:
            runs.append({"math": {"latex": latex}})
        else:
            add("$" if match[0] == r"\$" else match[0])
    add(text[at:])
    return runs


def plain_text(runs: list) -> str:
    return "".join(r if isinstance(r, str) else r["math"]["latex"] for r in runs).strip()
