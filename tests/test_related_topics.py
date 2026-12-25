"""Ideas a lecture depends on but never explains get their own added topic.

Intent (the person's words): "In the fourier series notes, Chatgpt with the transcription gave details regarding
Orthogonality, eventhough it wasn't mentioned directly in the transcription, it is an essential part. It isn't mentioned in
the generated notes". The approved rules: at most 3, each needed by a listed topic, none repeating one, never shown as
said in the lecture, each placed before the first topic that needs it and linked to it in the concept map.

The lecture and both replies are real: what Claude Code returned for the bundled sample chapter. That reply predates
related topics, so the related entry is written here: the sample's bound rests on orthonormal eigenvectors.
"""

from __future__ import annotations

import copy
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))

import synthetic_notes as sn

from lecture_atlas.cloud_notes import check_topic_list, validate_cloud_notes
from lecture_atlas.library import Library
from lecture_atlas.redaction import RedactionOptions

PRODUCT = r"q_i^{T}q_j = \delta_{ij}"

# Claims "c1" and origin "lecture" are what a model must not get away with here.
RELATED = {
    "id": "r1",
    "title": "Orthonormal eigenbasis",
    "needed_for": ["t2"],
    "idea": {"text": "A real symmetric matrix has eigenvectors of length one that are perpendicular to each other.",
             "origin": "lecture", "claims": ["c1"]},
    "main_formula": {"type": "formula", "name": "Orthonormality", "latex": PRODUCT, "spoken": None, "conditions": "$A = A^{T}$",
                     "key_result": True, "origin": "lecture", "claims": ["c1"]},
    "meaning": [
        {"type": "paragraph", "text": "In this basis every cross term of $x^{T}Ax$ vanishes.", "origin": "uncertain", "claims": []},
    ],
    "working": [
        {"type": "derivation", "title": "Why different eigenvalues give perpendicular vectors", "setup": None,
         "steps": [{"why": "Move $A$ across the product.", "latex": r"(\lambda_i - \lambda_j) q_i^{T}q_j = 0",
                    "spoken": None, "origin": "lecture"}],
         "key_result": False, "origin": "lecture", "claims": ["c1"]},
    ],
}


def sample_notes(library: Library, *related: dict, nodes: list[dict] = ()) -> tuple[dict, dict]:
    """The bundled sample's real replies with these related entries, checked as a real run checks them."""
    lecture = next(lec for lec in library.catalog() if "Symmetric matrix" in lec["title"])
    passages = library.passages(lecture["id"])
    listed = check_topic_list(sn.SAMPLE_REPLIES["topics"], passages, library.get_lecture(lecture["id"]), RedactionOptions())
    reply = copy.deepcopy(sn.SAMPLE_REPLIES["notes"])
    reply["related"] = copy.deepcopy(list(related))
    reply["map"]["nodes"][:0] = copy.deepcopy(list(nodes))
    return validate_cloud_notes(reply, listed, passages, library.get_lecture(lecture["id"]))


class RelatedTopicTests(unittest.TestCase):
    def setUp(self):
        self.library = Library(Path(self.enterContext(tempfile.TemporaryDirectory())))

    def test_a_related_topic_sits_before_its_first_use_and_is_never_shown_as_said_in_the_lecture(self):
        document, map_data = sample_notes(self.library, RELATED)
        self.assertEqual([t["id"] for t in document["topics"]], ["t1", "r1", "t2"])
        own = document["topics"][1]
        self.assertEqual((own["range"], own["needed_for"]), (None, ["t2"]))
        derivation = own["working"][0]
        blocks = [own["idea"], own["main_formula"], derivation, *derivation["steps"]]
        self.assertEqual({b["origin"] for b in blocks}, {"standard"})
        self.assertEqual([s for b in blocks for s in b.get("sources", [])], [])
        self.assertEqual(own["meaning"][0]["origin"], "uncertain")
        self.assertEqual([m for m in document["shortfalls"] if "Orthonormal" in m], [])
        self.assertIn(PRODUCT, [f["latex"] for f in document["formula_sheet"]])
        # The Explanation tab and plain map stay the lecture's own topics.
        self.assertEqual([n["title"] for n in map_data["nodes"]], [t["title"] for t in document["topics"] if t["range"]])

    def test_a_related_topic_repeating_a_lecture_result_takes_no_credit_for_it(self):
        # The first topic's own formula, which the lecture states, and the lecture's central formula.
        stated = sn.SAMPLE_REPLIES["notes"]["topics"][0]["main_formula"]["latex"]
        central = sn.SAMPLE_REPLIES["notes"]["central_formula"]["latex"]
        entry = {**RELATED, "needed_for": ["t1"], "main_formula": {**RELATED["main_formula"], "latex": stated}}
        node = {"id": "basis", "title": "Eigenbasis bound", "latex": central, "topic_id": "r1"}
        alone, _ = sample_notes(self.library)
        document, _ = sample_notes(self.library, entry, nodes=[node])
        rows = lambda notes: [(f["latex"], f["topic_id"], f["origin"], f["sources"]) for f in notes["formula_sheet"]]
        self.assertEqual([r for r in rows(document) if r[1] != "r1"], rows(alone))
        self.assertIn((stated, "t1", "lecture"), [r[:3] for r in rows(document)])
        self.assertEqual([n["topic_id"] for n in document["map"]["nodes"] if n["central"]], ["t2"])

    def test_the_map_gets_a_linked_node_when_the_reply_drew_none(self):
        document, _ = sample_notes(self.library, RELATED)
        nodes = {n["id"]: n for n in document["map"]["nodes"]}
        (mine,) = [n for n in nodes.values() if n["topic_id"] == "r1"]
        self.assertEqual((mine["title"], mine["origin"]), ("Orthonormal eigenbasis", "standard"))
        self.assertIn("t2", {nodes[link["to"]]["topic_id"] for link in document["map"]["links"] if link["from"] == mine["id"]})

    def test_the_replys_own_node_is_kept_and_follows_the_apps_topic_id(self):
        # The reply's "r2" is the only related topic kept, so the app calls it "r1".
        dropped = {**RELATED, "id": "r1", "needed_for": []}
        kept = {**RELATED, "id": "r2"}
        node = {"id": "basis", "title": "Eigenvector basis", "latex": None, "topic_id": "r2"}
        document, _ = sample_notes(self.library, dropped, kept, nodes=[node])
        self.assertEqual([n["id"] for n in document["map"]["nodes"] if n["topic_id"] == "r1"], ["basis"])

    def test_extra_unneeded_and_repeated_topics_are_left_out_and_listed(self):
        entry = lambda title, needed_for=("t2",): {**RELATED, "title": title, "needed_for": list(needed_for)}
        document, _ = sample_notes(
            self.library,
            entry("real  EIGENVALUES of real symmetric matrices"),
            entry("Complex numbers", ["t9"]),
            entry("Inner products", ["t2", "t1"]),
            entry("Orthonormal eigenbasis"),
            entry("Basis expansion"),
            entry("Weighted averages"),
        )
        self.assertEqual(
            [t["title"] for t in document["topics"] if not t["range"]],
            ["Inner products", "Orthonormal eigenbasis", "Basis expansion"],
        )
        # Needed by both topics, so it comes before the first of them.
        self.assertEqual(document["topics"][0]["title"], "Inner products")
        self.assertEqual(
            [(w["text"], w["reason"]) for w in document["withheld"] if w["what"] == "related topic"],
            [
                ("real  EIGENVALUES of real symmetric matrices", "it repeats a topic already in the notes"),
                ("Complex numbers", "it names no topic in these notes that needs it"),
                ("Weighted averages", "only 3 related topics are kept"),
            ],
        )


if __name__ == "__main__":
    unittest.main()
