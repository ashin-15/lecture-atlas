import re
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class Passage:
    text: str
    # Untimed notes have no source clock. Zero is a real timestamp.
    start: float | None = None
    end: float | None = None
    tag: str = ""
    label: str = ""


_GAP = re.compile(
    r"\b(?:inaudible|unintelligible|muffled|unclear (?:speech|audio|words?)|"
    r"(?:language|speaker language) switch|missing (?:board|blackboard|whiteboard|code|slide)|"
    r"(?:board|chalkboard|blackboard|whiteboard|chart|diagram|code|slide|speech|audio)(?: (?:chart|step|proof|example|snippet))? (?:is )?(?:missing|unclear|not (?:shown|captured|visible)))\b"
    r"|[\[(](?:gap|unclear|foreign language|unheard)\b",
    re.IGNORECASE,
)


def annotate(passage: Passage) -> Passage:
    if passage.tag:
        return passage
    if _GAP.search(" ".join(passage.text.split())):
        return replace(passage, tag="Gap")
    return passage
