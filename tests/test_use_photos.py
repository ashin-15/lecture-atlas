import base64
import hashlib
import json
import os
import stat
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from lecture_atlas.cloud_notes import (
    NOTES_LABEL,
    check_topic_list,
    prepare_cloud_notes_preview,
    run_cloud_notes,
    validate_cloud_notes,
)
from lecture_atlas.library import Library
from lecture_atlas.local_cli import CLAUDE_SYSTEM_PROMPT
from lecture_atlas.mapper import _retention_note
from lecture_atlas.providers import (
    ChatGPTPlanClient,
    ClaudeAPIClient,
    ProviderError,
    provider_info,
)
from lecture_atlas.redaction import (
    NOTES_MODE,
    RedactionOptions,
    SelectedPhoto,
    build_preview,
)
from lecture_atlas.vault import AccountMeta, AccountVault

# Pre-change (c6278ef) SHA-256 digests for the bundled MATH 301 sample with Claude Code / claude-opus-5-6 and no photos.
BASELINE_REQ1_SHA256 = "d70a5e4f06a2805bd86305f8dcb114c085ff49bd2b53b947350ec349464e7464"
BASELINE_REQ2_SHA256 = "960bed4e10143909a525f70292807ef389ab33ad3088fdbb64581d9bfbc5d0c6"
BASELINE_DIGEST = "f25ccdc523033c7ff47a1d71813eb7e71ea33e7e61a43f899c778f6a73971bec"


def _write_png(path: Path, rgba: int, width: int = 80, height: int = 60) -> Path:
    import gi

    gi.require_version("GdkPixbuf", "2.0")
    from gi.repository import GdkPixbuf

    pb = GdkPixbuf.Pixbuf.new(GdkPixbuf.Colorspace.RGB, False, 8, width, height)
    pb.fill(rgba)
    pb.savev(str(path), "png", [], [])
    return path


def _make_executable(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _sample_replies_with_board_proof(
    passages: list[dict], *, photo_num: int = 1, extra_photo_num: int | None = None
) -> tuple[dict, dict]:
    gap = next(p for p in passages if "Chalkboard proof not captured" in p["text"])
    caveat = next(p for p in passages if "nonzero" in p["text"])
    photos = [photo_num] + ([extra_photo_num] if extra_photo_num is not None else [])
    topic_reply = {
        "title": "Symmetric matrix spectral bounds",
        "main_topic": "Eigenvalue bounds from the Rayleigh quotient.",
        "topics": [
            {
                "id": "t1",
                "title": "Rayleigh quotient lower bound",
                "start_passage_id": gap["id"],
                "end_passage_id": caveat["id"],
                "summary": "The board proof gives the lower bound when x is nonzero.",
                "emphasis": "high",
                "claims": [
                    {
                        "kind": "gap",
                        "text": "Chalkboard proof not captured in the recording.",
                        "latex": None,
                        "garbled": False,
                        "sources": [{"passage_id": gap["id"], "quote": "Chalkboard proof not captured."}],
                    },
                    {
                        "kind": "formula",
                        "text": "Board proof expands x in eigenvectors for the lower bound.",
                        "latex": r"x^T A x \ge \lambda_{\min} x^T x",
                        "garbled": False,
                        "sources": [],
                        "photos": photos,
                    },
                    {
                        "kind": "caveat",
                        "text": "The bound holds only when x is nonzero.",
                        "latex": None,
                        "garbled": False,
                        "sources": [{"passage_id": caveat["id"], "quote": "holds only when x is nonzero"}],
                    },
                ],
            }
        ],
    }
    notes_reply = {
        "title": "Symmetric matrix spectral bounds",
        "overview": "Symmetric matrices have real eigenvalues and satisfy the Rayleigh quotient bound for nonzero vectors.",
        "topics": [
            {
                "id": "t1",
                "idea": {
                    "text": "The Rayleigh quotient bound holds only when x is nonzero.",
                    "origin": "lecture",
                    "claims": ["c3"],
                },
                "main_formula": {
                    "type": "formula",
                    "name": "Lower bound from board",
                    "latex": r"x^T A x \ge \lambda_{\min} x^T x",
                    "spoken": "x transpose A x at least lambda min x transpose x",
                    "conditions": "x nonzero",
                    "key_result": True,
                    "origin": "photo",
                    "claims": ["c2"],
                },
                "meaning": [
                    {
                        "type": "formula",
                        "name": "Attempted lecture repeat",
                        "latex": r"x^T A x \ge \lambda_{\min} x^T x",
                        "spoken": "",
                        "conditions": None,
                        "key_result": True,
                        "origin": "lecture",
                        "claims": ["c3"],
                    }
                ],
                "working": [
                    {
                        "type": "derivation",
                        "title": "Board expansion",
                        "setup": None,
                        "steps": [
                            {"why": "Expand in eigenvectors.", "latex": r"x = \sum_i c_i v_i", "spoken": None, "origin": "photo"},
                            {"why": "Apply lower bound.", "latex": r"x^T A x \ge \lambda_{\min} x^T x", "spoken": None, "origin": "photo"},
                        ],
                        "key_result": True,
                        "origin": "photo",
                        "claims": ["c2"],
                    }
                ],
                "principle": {
                    "name": "Spectral expansion",
                    "why": "Diagonalizing A turns the quadratic form into a weighted sum of eigenvalues.",
                    "origin": "standard",
                    "claims": [],
                },
                "remarks": [],
            }
        ],
        "related": [],
        "central_formula": {
            "name": "Rayleigh lower bound",
            "latex": r"x^T A x \ge \lambda_{\min} x^T x",
            "topic_id": "t1",
        },
        "map": {
            "nodes": [{"id": "n1", "title": "Rayleigh lower bound", "latex": r"x^T A x \ge \lambda_{\min} x^T x", "topic_id": "t1"}],
            "links": [],
        },
        "learning_checklist": [],
    }
    return topic_reply, notes_reply


def install_standin_codex(bin_dir: Path, capture_dir: Path, topic_reply: dict, notes_reply: dict) -> Path:
    script = f"""#!/usr/bin/env python3
import base64, json, pathlib, sys
args = sys.argv[1:]
if args and args[0] == "app-server":
    for line in sys.stdin:
        msg = json.loads(line)
        mid = msg.get("id")
        if mid == 1:
            print(json.dumps({{"id": 1, "result": {{}}}}), flush=True)
        elif mid == 2:
            print(json.dumps({{"id": 2, "result": {{"account": {{"type": "chatgpt", "planType": "plus"}}}}}}), flush=True)
        elif mid == 3:
            print(json.dumps({{"id": 3, "result": {{"data": [{{"model": "gpt-5-codex", "displayName": "GPT-5 Codex", "hidden": False}}]}}}}), flush=True)
    raise SystemExit(0)
cap_dir = pathlib.Path({str(capture_dir)!r})
calls = sorted(cap_dir.glob("codex-*.json"))
idx = len(calls) + 1
stdin_data = sys.stdin.read()
images = []
for arg in args:
    if arg.startswith("--image="):
        p = pathlib.Path(arg.split("=", 1)[1])
        images.append(base64.b64encode(p.read_bytes()).decode("ascii"))
(cap_dir / f"codex-{{idx}}.json").write_text(json.dumps({{"args": args, "stdin": stdin_data, "images": images}}))
reply = {json.dumps(topic_reply)!r} if idx == 1 else {json.dumps(notes_reply)!r}
print(json.dumps({{"type": "item.completed", "item": {{"type": "agent_message", "text": reply}}}}))
print(json.dumps({{"type": "turn.completed"}}))
"""
    return _make_executable(bin_dir / "codex", script)


class UsePhotosTests(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.lib_dir = self.root / "library"
        self.vault_dir = self.root / "vault"
        self.bin_dir = self.root / "bin"
        self.capture_dir = self.root / "capture"
        self.originals = self.root / "originals"
        for d in (self.vault_dir, self.bin_dir, self.capture_dir, self.originals):
            d.mkdir(parents=True)
        self.library = Library(self.lib_dir)
        self.vault = AccountVault(self.vault_dir)
        catalog = self.library.catalog()
        self.math_lecture = next(row for row in catalog if "MATH" in row["course"])
        self.lecture_id = self.math_lecture["id"]
        self.passages = self.library.passages(self.lecture_id)

        p1 = _write_png(self.originals / "board1.png", 0x114488FF)
        p2 = _write_png(self.originals / "group2.png", 0x883322FF)
        added = self.library.add_photos(self.lecture_id, [p1, p2])
        self.p1_id = added[0]["id"]
        self.p2_id = added[1]["id"]
        self.p1_bytes = self.library.photo_file(self.p1_id).read_bytes()
        self.p2_bytes = self.library.photo_file(self.p2_id).read_bytes()

    def tearDown(self):
        self.tmp.cleanup()

    def _connect_cli(self, provider: str, model: str):
        if provider == "claude_code":
            meta = AccountMeta(
                id="claude-code-test",
                provider="claude_code",
                label="Claude plan (Claude Code)",
                status="connected",
                billing_note=provider_info("claude_code")["billing_note"],
                model=model,
            )
        else:
            meta = AccountMeta(
                id="codex-test",
                provider="codex",
                label="ChatGPT plan (Codex)",
                status="connected",
                billing_note=provider_info("codex")["billing_note"],
                model=model,
                available_models=(model,),
                model_names={model: "GPT-5 Codex"},
            )
        return self.vault.upsert_account(meta, select=True)

    def _install_standin_claude(self, topic_reply: dict, notes_reply: dict) -> Path:
        script = f"""#!/usr/bin/env python3
import json, pathlib, sys
args = sys.argv[1:]
if "auth" in args and "status" in args:
    print(json.dumps({{"loggedIn": True, "authMethod": "claude.ai", "apiProvider": "firstParty", "subscriptionType": "pro"}}))
    raise SystemExit(0)
cap_dir = pathlib.Path({str(self.capture_dir)!r})
calls = sorted(cap_dir.glob("claude-*.json"))
idx = len(calls) + 1
stdin_data = sys.stdin.read()
(cap_dir / f"claude-{{idx}}.json").write_text(json.dumps({{"args": args, "stdin": stdin_data}}))
reply = {json.dumps(topic_reply)!r} if idx == 1 else {json.dumps(notes_reply)!r}
result = {{"type": "result", "is_error": False, "stop_reason": "end_turn", "result": reply, "modelUsage": {{"claude-opus-5-6": {{"outputTokens": 10}}}}}}
if "stream-json" in args:
    print(json.dumps({{"type": "system", "subtype": "init"}}))
print(json.dumps(result))
"""
        return _make_executable(self.bin_dir / "claude", script)

    def test_photoless_preview_and_cli_calls_match_baseline(self):
        # Intent: LEA-124 Change 2 - with no photo, requests match c6278ef exactly.
        acct = self._connect_cli("claude_code", "claude-opus-5-6")
        with_empty = prepare_cloud_notes_preview(
            self.library,
            self.lecture_id,
            None,
            account_id=acct.id,
            provider=acct.provider,
            model=acct.model,
            photo_ids=[],
        )
        self.assertEqual(hashlib.sha256(with_empty.outgoing_text.encode()).hexdigest(), BASELINE_REQ1_SHA256)
        self.assertEqual(hashlib.sha256(with_empty.follow_up_instructions.encode()).hexdigest(), BASELINE_REQ2_SHA256)
        self.assertEqual(with_empty.sha256, BASELINE_DIGEST)

        topic_reply, notes_reply = _sample_replies_with_board_proof(self.passages)
        self._install_standin_claude(topic_reply, notes_reply)
        with patch.dict(os.environ, {"PATH": f"{self.bin_dir}:{os.environ['PATH']}"}):
            saved = run_cloud_notes(
                self.library,
                self.vault,
                self.lecture_id,
                account_id=acct.id,
                redaction_options=None,
                approved_sha256=with_empty.sha256,
                expected_provider=acct.provider,
                expected_model=acct.model,
                sharing_confirmed=True,
                photo_ids=[],
            )
        call1 = json.loads((self.capture_dir / "claude-1.json").read_text())
        self.assertEqual(
            call1["args"],
            [
                "--setting-sources", "", "-p", "--safe-mode", "--tools", "", "--strict-mcp-config",
                "--no-session-persistence", "--system-prompt", CLAUDE_SYSTEM_PROMPT,
                "--model", "claude-opus-5-6", "--output-format", "json",
            ],
        )
        self.assertEqual(hashlib.sha256(call1["stdin"].encode()).hexdigest(), BASELINE_REQ1_SHA256)
        self.assertEqual(saved["document"]["label"], NOTES_LABEL)
        self.assertTrue(saved["coverage"]["transcript_only"])

        # Codex without photos sends no --image flags and plain text stdin matching baseline.
        codex_acct = self._connect_cli("codex", "gpt-5-codex")
        codex_empty = prepare_cloud_notes_preview(
            self.library,
            self.lecture_id,
            None,
            account_id=codex_acct.id,
            provider=codex_acct.provider,
            model=codex_acct.model,
            photo_ids=[],
        )
        self.assertEqual(hashlib.sha256(codex_empty.outgoing_text.encode()).hexdigest(), BASELINE_REQ1_SHA256)
        install_standin_codex(self.bin_dir, self.capture_dir, topic_reply, notes_reply)
        with patch.dict(os.environ, {"PATH": f"{self.bin_dir}:{os.environ['PATH']}"}):
            run_cloud_notes(
                self.library,
                self.vault,
                self.lecture_id,
                account_id=codex_acct.id,
                redaction_options=None,
                approved_sha256=codex_empty.sha256,
                expected_provider=codex_acct.provider,
                expected_model=codex_acct.model,
                sharing_confirmed=True,
                photo_ids=[],
            )
        codex1 = json.loads((self.capture_dir / "codex-1.json").read_text())
        self.assertEqual([a for a in codex1["args"] if a.startswith("--image")], [])
        self.assertEqual(codex1["args"][-1], "-")
        self.assertEqual(hashlib.sha256(codex1["stdin"].encode()).hexdigest(), BASELINE_REQ1_SHA256)

    def test_chosen_photos_reach_claude_code_in_request_1_only(self):
        # Intent: LEA-124 Change 2 - sending only photo 2 keeps number 2 everywhere; request 2 has no photo.
        acct = self._connect_cli("claude_code", "claude-opus-5-6")
        preview = prepare_cloud_notes_preview(
            self.library,
            self.lecture_id,
            None,
            account_id=acct.id,
            provider=acct.provider,
            model=acct.model,
            photo_ids=[self.p2_id],
        )
        self.assertEqual([(p.number, p.photo_id) for p in preview.photos], [(2, self.p2_id)])
        self.assertIn("ATTACHED PHOTOS: Photo 2", preview.outgoing_text)
        self.assertIn("Leave out photo-only material", preview.follow_up_instructions)

        topic_reply, notes_reply = _sample_replies_with_board_proof(self.passages, photo_num=2, extra_photo_num=9)
        self._install_standin_claude(topic_reply, notes_reply)
        with patch.dict(os.environ, {"PATH": f"{self.bin_dir}:{os.environ['PATH']}"}):
            saved = run_cloud_notes(
                self.library,
                self.vault,
                self.lecture_id,
                account_id=acct.id,
                redaction_options=None,
                approved_sha256=preview.sha256,
                expected_provider=acct.provider,
                expected_model=acct.model,
                sharing_confirmed=True,
                photo_ids=[self.p2_id],
            )
        call1 = json.loads((self.capture_dir / "claude-1.json").read_text())
        call2 = json.loads((self.capture_dir / "claude-2.json").read_text())
        self.assertIn("stream-json", call1["args"])
        self.assertIn("--input-format", call1["args"])
        self.assertIn("--verbose", call1["args"])
        msg = json.loads(call1["stdin"])
        text_labels = [b["text"] for b in msg["message"]["content"] if b.get("type") == "text"]
        self.assertIn("Photo 2:", text_labels)
        img_blocks = [b for b in msg["message"]["content"] if b.get("type") == "image"]
        self.assertEqual(len(img_blocks), 1)
        self.assertEqual(base64.b64decode(img_blocks[0]["source"]["data"]), self.p2_bytes)

        self.assertNotIn("stream-json", call2["args"])
        self.assertNotIn('"type": "image"', call2["stdin"])

        doc = saved["document"]
        self.assertEqual(doc["label"], "Cloud notes · transcript + 1 photo")
        self.assertEqual(doc["photos"], [{"number": 2, "id": self.p2_id}])
        self.assertFalse(saved["coverage"]["transcript_only"])

    def test_claude_code_preserves_selected_photo_order(self):
        # Intent: LEA-124 Change 2 - two photos reach Claude Code in selected order.
        acct = self._connect_cli("claude_code", "claude-opus-5-6")
        preview = prepare_cloud_notes_preview(
            self.library,
            self.lecture_id,
            None,
            account_id=acct.id,
            provider=acct.provider,
            model=acct.model,
            photo_ids=[self.p2_id, self.p1_id],
        )
        topic_reply, notes_reply = _sample_replies_with_board_proof(self.passages, photo_num=2)
        self._install_standin_claude(topic_reply, notes_reply)
        with patch.dict(os.environ, {"PATH": f"{self.bin_dir}:{os.environ['PATH']}"}):
            run_cloud_notes(
                self.library,
                self.vault,
                self.lecture_id,
                account_id=acct.id,
                redaction_options=None,
                approved_sha256=preview.sha256,
                expected_provider=acct.provider,
                expected_model=acct.model,
                sharing_confirmed=True,
                photo_ids=[self.p2_id, self.p1_id],
            )
        call1 = json.loads((self.capture_dir / "claude-1.json").read_text())
        msg = json.loads(call1["stdin"])
        img_blocks = [b for b in msg["message"]["content"] if b.get("type") == "image"]
        self.assertEqual([base64.b64decode(b["source"]["data"]) for b in img_blocks], [self.p2_bytes, self.p1_bytes])

    def test_chosen_photos_reach_codex_in_request_1_only(self):
        # Intent: LEA-124 Change 2 - Codex uses --image=<file> once per sent photo in request 1 only; order preserved.
        acct = self._connect_cli("codex", "gpt-5-codex")
        preview = prepare_cloud_notes_preview(
            self.library,
            self.lecture_id,
            None,
            account_id=acct.id,
            provider=acct.provider,
            model=acct.model,
            photo_ids=[self.p2_id, self.p1_id],
        )
        topic_reply, notes_reply = _sample_replies_with_board_proof(self.passages)
        install_standin_codex(self.bin_dir, self.capture_dir, topic_reply, notes_reply)
        with patch.dict(os.environ, {"PATH": f"{self.bin_dir}:{os.environ['PATH']}"}):
            run_cloud_notes(
                self.library,
                self.vault,
                self.lecture_id,
                account_id=acct.id,
                redaction_options=None,
                approved_sha256=preview.sha256,
                expected_provider=acct.provider,
                expected_model=acct.model,
                sharing_confirmed=True,
                photo_ids=[self.p2_id, self.p1_id],
            )
        call1 = json.loads((self.capture_dir / "codex-1.json").read_text())
        call2 = json.loads((self.capture_dir / "codex-2.json").read_text())
        img_args = [a for a in call1["args"] if a.startswith("--image=")]
        self.assertEqual(len(img_args), 2)
        self.assertEqual(call1["args"][-1], "-")
        self.assertEqual([base64.b64decode(b) for b in call1["images"]], [self.p2_bytes, self.p1_bytes])
        self.assertEqual([a for a in call2["args"] if a.startswith("--image")], [])

    def test_changed_photos_or_order_cancels_approval(self):
        # Intent: LEA-124 Change 2 - digest covers sent photos and order; changing either rejects approval.
        acct = self._connect_cli("claude_code", "claude-opus-5-6")
        approved = prepare_cloud_notes_preview(
            self.library,
            self.lecture_id,
            None,
            account_id=acct.id,
            provider=acct.provider,
            model=acct.model,
            photo_ids=[self.p1_id, self.p2_id],
        )
        topic_reply, notes_reply = _sample_replies_with_board_proof(self.passages)
        self._install_standin_claude(topic_reply, notes_reply)
        with patch.dict(os.environ, {"PATH": f"{self.bin_dir}:{os.environ['PATH']}"}):
            for changed in ([], [self.p1_id], [self.p2_id], [self.p2_id, self.p1_id]):
                with self.assertRaisesRegex(ValueError, "changed after your consent preview"):
                    run_cloud_notes(
                        self.library,
                        self.vault,
                        self.lecture_id,
                        account_id=acct.id,
                        redaction_options=None,
                        approved_sha256=approved.sha256,
                        expected_provider=acct.provider,
                        expected_model=acct.model,
                        sharing_confirmed=True,
                        photo_ids=changed,
                    )
        self.assertEqual(list(self.capture_dir.glob("claude-*.json")), [])

        # Replacing photo 2 with a different image under the same number keeps identical request text,
        # so only the photo SHA-256 hash inside the consent digest catches the swap.
        photo2_approved = prepare_cloud_notes_preview(
            self.library,
            self.lecture_id,
            None,
            account_id=acct.id,
            provider=acct.provider,
            model=acct.model,
            photo_ids=[self.p2_id],
        )
        self.library.delete_photo(self.lecture_id, self.p2_id)
        replacement = _write_png(self.originals / "replacement2.png", 0x229944FF)
        replacement_id = self.library.add_photos(self.lecture_id, [replacement])[-1]["id"]
        replacement_preview = prepare_cloud_notes_preview(
            self.library,
            self.lecture_id,
            None,
            account_id=acct.id,
            provider=acct.provider,
            model=acct.model,
            photo_ids=[replacement_id],
        )
        self.assertEqual(replacement_preview.outgoing_text, photo2_approved.outgoing_text)
        self.assertNotEqual(replacement_preview.sha256, photo2_approved.sha256)
        with patch.dict(os.environ, {"PATH": f"{self.bin_dir}:{os.environ['PATH']}"}):
            with self.assertRaisesRegex(ValueError, "changed after your consent preview"):
                run_cloud_notes(
                    self.library,
                    self.vault,
                    self.lecture_id,
                    account_id=acct.id,
                    redaction_options=None,
                    approved_sha256=photo2_approved.sha256,
                    expected_provider=acct.provider,
                    expected_model=acct.model,
                    sharing_confirmed=True,
                    photo_ids=[replacement_id],
                )
        self.assertEqual(list(self.capture_dir.glob("claude-*.json")), [])

    def test_other_providers_reject_photos(self):
        # Intent: LEA-124 - ChatGPT plan and Claude API key stay transcript only.
        for provider in ("chatgpt_plan", "claude_api"):
            with self.assertRaisesRegex(ValueError, "transcript text only"):
                prepare_cloud_notes_preview(
                    self.library,
                    self.lecture_id,
                    None,
                    account_id="acct-1",
                    provider=provider,
                    model="claude-opus-5-6",
                    photo_ids=[self.p1_id],
                )
        dummy = build_preview(
            self.library.get_lecture(self.lecture_id),
            self.passages,
            RedactionOptions(),
            mode=NOTES_MODE,
            photos=[{"id": self.p1_id, "sha256": "a" * 64, "path": str(self.library.photo_file(self.p1_id))}],
        )
        with self.assertRaisesRegex(ProviderError, "transcript text only"):
            ChatGPTPlanClient().map_text_sse("tok", dummy, model="gpt-5")
        with self.assertRaisesRegex(ProviderError, "transcript text only"):
            ClaudeAPIClient().write_document("sk-ant-test", dummy, model="claude-opus-5-6")

    def test_photo_origin_unsent_dropped_and_never_lecture_evidence(self):
        # Intent: LEA-124 Change 2 - unsent photo numbers dropped; photo origin untimed, never spoken/lecture evidence.
        sent = (SelectedPhoto(photo_id=self.p1_id, number=1, sha256="a" * 64, path=str(self.library.photo_file(self.p1_id))),)
        topic_reply, notes_reply = _sample_replies_with_board_proof(self.passages, extra_photo_num=9)
        checked = check_topic_list(topic_reply, self.passages, self.math_lecture, RedactionOptions(), sent_photos=sent)
        c2 = next(c for c in checked["topics"][0]["claims"] if c["id"] == "c2")
        self.assertEqual(c2["photos"], [1])

        doc, _ = validate_cloud_notes(
            notes_reply,
            checked,
            self.passages,
            self.math_lecture,
            provider_label="Claude Code",
            model="claude-opus-5-6",
            sent_photos=sent,
        )
        topic = doc["topics"][0]
        main = topic["main_formula"]
        self.assertEqual(main["origin"], "photo")
        self.assertEqual(main["sources"], [])
        self.assertEqual(main["photo_sources"], [{"number": 1, "id": self.p1_id}])
        self.assertFalse(main["matched"])
        self.assertFalse(main["key_result"])
        self.assertEqual(doc["formula_sheet"], [])
        # The later lecture formula must NOT borrow spoken status from the photo formula.
        repeated = topic["meaning"][0]
        self.assertEqual(repeated["origin"], "lecture")
        self.assertFalse(repeated["matched"])
        self.assertNotIn("photo_items", doc)

        # A photo-origin idea carries photo_sources and no transcript spans into the Explanation tab map node.
        notes_reply["topics"][0]["idea"] = {"text": "Board expansion gives the lower bound.", "origin": "photo", "claims": ["c2"]}
        photo_doc, photo_map = validate_cloud_notes(
            notes_reply,
            checked,
            self.passages,
            self.math_lecture,
            provider_label="Claude Code",
            model="claude-opus-5-6",
            sent_photos=sent,
        )
        self.assertEqual(photo_doc["topics"][0]["idea"]["origin"], "photo")
        self.assertEqual(photo_map["nodes"][0]["origin"], "photo")
        self.assertEqual(photo_map["nodes"][0]["spans"], [])
        self.assertEqual(photo_map["nodes"][0]["photo_sources"], [{"number": 1, "id": self.p1_id}])

        # A photo-origin block citing no sent photo is downgraded to standard.
        notes_reply["topics"][0]["main_formula"]["claims"] = []
        downgraded, _ = validate_cloud_notes(
            notes_reply,
            checked,
            self.passages,
            self.math_lecture,
            provider_label="Claude Code",
            model="claude-opus-5-6",
            sent_photos=sent,
        )
        self.assertEqual(downgraded["topics"][0]["main_formula"]["origin"], "standard")
        self.assertTrue(any("cited no sent photo" in s for s in downgraded["shortfalls"]))

    def test_retention_note_reflects_photo_support(self):
        # Intent: LEA-124 Change 2 - retention notes show photo counts on CLI accounts only.
        for pid in ("claude_code", "codex"):
            self.assertIn("1 note photo", _retention_note(pid, photo_count=1))
            self.assertIn("2 note photos", _retention_note(pid, photo_count=2))
        for pid in ("chatgpt_plan", "claude_api"):
            note = _retention_note(pid, photo_count=0)
            self.assertIn("Transcript text only", note)
            self.assertNotIn("note photo", note)


if __name__ == "__main__":
    unittest.main()
