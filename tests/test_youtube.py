"""Study notes from a YouTube link.

Intent: the request "Let's plan the addition of adding a youtube link to application and generating notes", as
approved: yt-dlp fetches captions, or else sound for local transcription, with permission asked every time, no
account and nothing kept; pasting, caption files and recordings also work; times and quote checks stay, and by
the request "No need to open video" nothing opens or plays a video; one lecture per video; the AI is never told
the link, title or channel; an older app refuses a library holding such a lecture.

The words are short excerpts of MIT OpenCourseWare 18.06, lecture 1 (CC BY-NC-SA): copied from the transcript
panel, and as yt-dlp wrote its caption tracks. yt-dlp is a stand-in; nothing here reaches YouTube.
"""

from __future__ import annotations

import functools
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent))
sys.path.insert(0, str(Path(__file__).parent / "standin"))

import test_dialog_journey as journey

import lecture_atlas.__main__ as desktop_app
from lecture_atlas import youtube
from lecture_atlas.library import AlreadyInLibrary, Library
from lecture_atlas.models import Passage
from lecture_atlas.redaction import NOTES_MODE, RedactionOptions, build_preview, redact_text
from lecture_atlas.vault import AccountVault, MemoryStore

FIXTURES = Path(__file__).parent / "youtube_fixtures"
STANDIN = Path(__file__).parent / "standin" / "youtube"
SAMPLE_WAV = sorted((Path(youtube.__file__).parent / "samples").glob("*.wav"))[0]
VIDEO = "ZK3O402wf1c"
LINK = f"https://www.youtube.com/watch?v={VIDEO}"
COPIED = (FIXTURES / "copied.txt").read_text()
# The manual track's name, as YouTube gave it for this lecture.
MANUAL = "en-qlPKC2UN_YU"
TITLE = json.loads((FIXTURES / "oembed.json").read_text())["title"]


class Heard:
    """Stands in for local transcription."""

    def check_ready(self):
        pass

    def transcribe(self, audio):
        return [Passage("This is the first lecture in MIT's course 18.06.", 0.0, 1.0)]


def temporary(test) -> Path:
    return Path(test.enterContext(tempfile.TemporaryDirectory()))


def standin(test, root: Path, **scenario) -> Path:
    """Put the stand-in yt-dlp first on PATH and return the file it records its calls in."""
    path = root / "scenario.json"
    path.write_text(json.dumps(scenario))
    test.enterContext(mock.patch.dict(os.environ, {
        "PATH": f"{STANDIN}{os.pathsep}{os.environ['PATH']}", "YT_STANDIN": str(path)}))
    return root / "scenario.json.calls"


def data_format(library: Library) -> str:
    with library.connect() as db:
        return db.execute("SELECT value FROM library_meta WHERE key='data_format'").fetchone()[0]


class LinkAndWordsTests(unittest.TestCase):
    def test_each_kind_of_video_link_gives_its_id(self):
        for link in (LINK, f"youtu.be/{VIDEO}?t=40", f"https://m.youtube.com/watch?list=PL1&v={VIDEO}",
                     f"https://www.youtube.com/live/{VIDEO}", f"https://youtube.com/shorts/{VIDEO}",
                     f"https://www.youtube-nocookie.com/embed/{VIDEO}"):
            self.assertEqual(youtube.video_id(link), VIDEO, link)

    def test_other_hosts_playlists_and_malformed_ids_are_refused(self):
        for link in ("", "linear algebra", f"https://vimeo.com/watch?v={VIDEO}",
                     f"https://youtube.com.example.org/watch?v={VIDEO}", f"ftp://youtube.com/watch?v={VIDEO}",
                     "https://www.youtube.com/playlist?list=PLE7DDD91010BC51F8",
                     "https://www.youtube.com/embed/videoseries?list=PLE7DDD91010BC51F8",
                     "https://www.youtube.com/watch?v=short"):
            with self.assertRaisesRegex(ValueError, "Paste the link of one YouTube video", msg=link):
                youtube.video_id(link)

    def test_a_copied_transcript_keeps_times_and_drops_the_spoken_labels(self):
        passages = youtube.read_pasted(COPIED)

        self.assertEqual([(p.start, p.end) for p in passages], [(0, 19), (19, 44), (44, 59), (59, 81), (81, None)])
        self.assertEqual(passages[0].text,
                         "Hi. This is the first lecture in MIT's course 18.06, linear algebra, and I'm Gilbert Strang.")
        self.assertTrue(passages[3].text.startswith("This is my plan. The fundamental problem"), passages[3].text)

    def test_times_on_their_own_lines_are_read_and_a_spoken_time_is_not_one(self):
        passages = youtube.read_pasted(
            "0:00\nHi. This is the first lecture\n9:00 is when we meet.\nChapter 2: The plan\n1:02:03\nThis is my plan.")

        self.assertEqual([(p.start, p.text) for p in passages], [
            (0, "Hi. This is the first lecture 9:00 is when we meet."), (3723, "This is my plan.")])

    def test_text_without_usable_times_is_refused(self):
        for text, reason in (("Hi. This is the first lecture.", "No times found"),
                             ("1:05 This is my plan.\n0:44 And this is lecture one.", "run backwards at 0:44"),
                             ("0:00\n0:09", "no words")):
            with self.assertRaisesRegex(ValueError, reason):
                youtube.read_pasted(text)

    def test_a_student_line_stays_on_its_own_line_so_it_can_still_be_hidden(self):
        passage, = youtube.join([Passage("Okay, so what's in the first lecture?", 0), Passage("Student: Is it\nrecorded?", 4),
                                 Passage("This is my plan.", 8)])

        hidden, _ = redact_text(passage.text, RedactionOptions())
        self.assertEqual(hidden, "Okay, so what's in the first lecture?\n[Q&A redacted]\nThis is my plan.")

    def test_a_failed_lookup_says_what_to_do(self):
        def refused(request, timeout):
            raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, io.BytesIO())

        def offline(request, timeout):
            raise urllib.error.URLError("no route")

        for opener, reason in ((refused, "private or removed"), (offline, "Check your connection")):
            with self.assertRaisesRegex(ValueError, reason):
                youtube.look_up(VIDEO, opener)


class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.root = temporary(self)
        self.library = Library(self.root / "lib")

    def add(self):
        return self.library.import_passages(youtube.read_pasted(COPIED), "18.06", TITLE, "2026-12-31", video=VIDEO)

    def test_one_lecture_per_video_until_it_is_deleted(self):
        self.assertEqual(data_format(self.library), "1")

        lecture = self.add()

        self.assertEqual(data_format(self.library), "4")
        self.assertEqual(self.library.youtube_lecture(VIDEO), lecture)
        self.assertEqual({c["id"]: bool(c["youtube"]) for c in self.library.catalog()}[lecture], True)
        with self.assertRaises(AlreadyInLibrary) as refused:
            self.add()
        self.assertEqual(refused.exception.lecture, lecture)

        self.library.delete_lecture(lecture)

        self.assertIsNone(self.library.youtube_lecture(VIDEO))
        self.assertNotEqual(self.add(), lecture)

    def test_the_request_to_the_ai_holds_the_words_and_no_link_title_or_channel(self):
        lecture = self.add()

        preview = build_preview(
            self.library.get_lecture(lecture), self.library.passages(lecture), RedactionOptions(), mode=NOTES_MODE,
            account_id="codex", provider="codex", endpoint="codex", model="gpt-5-codex")

        sent = preview.outgoing_text
        self.assertIn("This is my plan.", sent)
        for private in (VIDEO, "youtu", TITLE, "OpenCourseWare"):
            self.assertNotIn(private, sent)

    def test_a_caption_file_is_joined_into_passages(self):
        captions = self.root / "lecture.vtt"
        captions.write_text("WEBVTT\n\n00:00:08.711 --> 00:00:09.210\nHi.\n\n00:00:09.210 --> 00:00:14.230\n"
                            "This is the first lecture\nin MIT's course 18.06,\n\n00:00:26.070 --> 00:00:32.729\n"
                            "And the course web page\n")

        lecture = self.library.import_file(captions, "18.06", TITLE, "2026-12-31", Heard(), video=VIDEO)

        self.assertEqual([(p["start"], p["end"], p["text"]) for p in self.library.passages(lecture)], [
            (8.711, 26.07, "Hi. This is the first lecture in MIT's course 18.06,"),
            (26.07, 32.729, "And the course web page")])

    def test_a_recording_chosen_for_a_video_still_replays(self):
        lecture = self.library.import_file(SAMPLE_WAV, "18.06", TITLE, "2026-12-31", Heard(), video=VIDEO)

        self.assertTrue(self.library.audio(lecture).is_file())
        self.assertEqual(self.library.youtube_lecture(VIDEO), lecture)


class FetchTests(unittest.TestCase):
    def setUp(self):
        self.root = temporary(self)
        self.library = Library(self.root / "lib")

    def left_behind(self):
        return sorted(p.name for p in self.library.directory.iterdir() if p.name != "library.sqlite3")

    def test_captions_people_wrote_are_preferred_and_no_sign_in_is_used(self):
        calls = standin(self, self.root, manual=[MANUAL], tracks={
            MANUAL: str(FIXTURES / "manual.json3"), "en-orig": str(FIXTURES / "auto.json3")})

        with youtube.fetch(VIDEO, self.library.directory) as found:
            self.assertEqual(found[0].start, 8.711)
            self.assertTrue(found[0].text.startswith("Hi. This is the first lecture in MIT's course 18.06,"))

        command, = [json.loads(line) for line in calls.read_text().splitlines()]
        for flag in ("--ignore-config", "--no-plugin-dirs", "--no-cookies", "--no-cookies-from-browser",
                     "--no-playlist", "--skip-download"):
            self.assertIn(flag, command)
        self.assertEqual(command[-2:], ["--", LINK])
        self.assertEqual(self.left_behind(), [])

    def test_automatic_english_captions_are_used_without_repeated_lines(self):
        standin(self, self.root, tracks={"en-orig": str(FIXTURES / "auto.json3")})

        with youtube.fetch(VIDEO, self.library.directory) as found:
            words = " ".join(p.text for p in found)

        self.assertEqual(words.count("hi this is the first lecture"), 1)

    def test_a_translation_is_ignored_and_the_sound_is_transcribed_and_not_kept(self):
        sound = self.root / "sound.m4a"
        subprocess.run(["ffmpeg", "-nostdin", "-loglevel", "error", "-i", SAMPLE_WAV, "-t", "2", sound], check=True)
        # A plain "en" without "en-orig" is YouTube's translation of another language.
        calls = standin(self, self.root, tracks={"en": str(FIXTURES / "auto.json3")}, sound=str(sound))

        with youtube.fetch(VIDEO, self.library.directory) as found:
            lecture = self.library.import_file(
                found, "18.06", TITLE, "2026-12-31", Heard(), video=VIDEO, keep_replay=False)

        self.assertEqual([p["text"] for p in self.library.passages(lecture)], [Heard().transcribe(None)[0].text])
        self.assertIsNone(self.library.audio(lecture))
        self.assertIsNone(self.library.get_lecture(lecture)["seconds"])
        self.assertIn("bestaudio[ext=m4a]", json.loads(calls.read_text().splitlines()[1]))
        self.assertEqual(self.left_behind(), [])

    def test_a_failure_names_the_way_back_and_leaves_nothing(self):
        for stderr, reason in (("ERROR: [youtube] x: Private video", "not available"),
                               ("ERROR: HTTP Error 429: Too Many Requests", "blocked"),
                               ("ERROR: Unable to download webpage: timed out", "Could not reach YouTube"),
                               ("ERROR: Unable to extract initial player response", "may need updating")):
            standin(self, self.root, error=stderr)
            with self.assertRaisesRegex(ValueError, reason + r".*[Pp]aste"):
                with youtube.fetch(VIDEO, self.library.directory):
                    pass
        self.assertEqual(self.left_behind(), [])

    def test_a_missing_yt_dlp_is_said_plainly(self):
        with mock.patch.dict(os.environ, {"PATH": str(self.root)}):
            with self.assertRaisesRegex(ValueError, "yt-dlp is not installed"):
                with youtube.fetch(VIDEO, self.library.directory):
                    pass

    def test_a_download_cut_off_by_a_crash_is_removed_at_the_next_start(self):
        leftover = self.library.directory / (youtube.DOWNLOAD_PREFIX + "abc")
        leftover.mkdir()
        (leftover / "sound.m4a.part").write_bytes(b"partial")

        Library(self.library.directory)

        self.assertEqual(self.left_behind(), [])


DRIVER = journey.PRELUDE + """
  const form = $('#youtube-form').elements;
  const shown = () => ({open: youtubeDialog.open, error: $('#youtube-feedback').hidden ? '' : $('#youtube-feedback').textContent,
    link: form.link.value, title: form.title.value, permitted: $('#youtube-permitted').checked});
  const fill = () => {
    type(form.link, %(link)s);
    type(form.course, '18.06');
  };
  try {
    await wait(() => !$('#open-youtube').disabled && chapter, 'the library');
    $('#open-youtube').click();
    type(form.link, 'https://example.org/video');
    $('#youtube-lookup').click();
    await wait(() => !$('#youtube-feedback').hidden, 'the link refusal');
    await note('bad_link', $('#youtube-feedback').textContent);

    fill();
    $('#youtube-lookup').click();
    await wait(() => form.title.value, 'the title');
    await note('found', [form.title.value, $('#youtube-found').textContent]);

    await note('valid_without_permission', $('#youtube-form').checkValidity());
    $('#youtube-permitted').click();
    $('#youtube-form').requestSubmit();
    await wait(() => youtubeDialog.open && !$('#youtube-feedback').hidden, 'the blocked download');
    await note('blocked', shown());

    form.source.value = 'paste';
    showYoutubeSource();
    type(form.text, %(copied)s);
    $('#youtube-form').requestSubmit();
    await wait(() => !youtubeDialog.open && chapter && chapter.youtube, 'the new lecture');
    await note('added', [chapter.title, rows.map(p => p.start)]);
    $('#view-transcript').click();
    await note('times', [...document.querySelectorAll('#passages time')].map(t => t.textContent));
    await note('video_elements', document.querySelectorAll('a[href*="youtu"], iframe, video').length);
    $('#create-notes-btn') ? $('#create-notes-btn').click() : openNotesConsentDialog();
    await note('captions_warning', !$('#nred-captions').hidden);
    $('#cancel-notes-consent').click();

    await openChapter(chapters.find(c => !c.youtube).id);
    $('#open-youtube').click();
    fill();
    $('#youtube-lookup').click();
    await wait(() => !youtubeDialog.open && chapter.youtube, 'the existing lecture');
    await note('again', [$('#notice span').textContent, chapters.filter(c => c.youtube).length]);
    await note('finished', true);
  } catch (error) {
    await note('failed', String(error));
  }
  await fetch('__done', {method: 'POST', body: ''});
})();
"""


@unittest.skipUnless(shutil.which("chromium"), "needs a Chromium browser")
class YouTubeDialogJourney(unittest.TestCase):
    def test_a_link_becomes_one_lecture_with_times_and_no_video(self):
        root = temporary(self)
        library = Library(root / "lib")
        desktop, events = journey.AccountAndConsentDialogJourney._desktop(
            self, library, AccountVault(root / "vault", store=MemoryStore()))
        calls = standin(self, root, error="ERROR: HTTP Error 429: Too Many Requests")
        oembed = (FIXTURES / "oembed.json").read_bytes()
        look_up = functools.partial(youtube.look_up, opener=lambda request, timeout: io.BytesIO(oembed))
        actions = journey.JOURNEY_ACTIONS | {"youtube_open", "youtube_lookup", "youtube_add"}

        with mock.patch.object(youtube, "look_up", look_up), \
                mock.patch.object(desktop_app.GLib, "idle_add", lambda deliver: deliver()), \
                mock.patch.object(journey, "JOURNEY_ACTIONS", actions):
            _sent, logged = journey.AccountAndConsentDialogJourney._run_page(
                self, root, library, desktop, events,
                DRIVER % {"link": json.dumps(LINK), "copied": json.dumps(COPIED)})

        self.assertNotIn("failed", logged, logged.get("failed"))
        self.assertIs(logged.get("finished"), True)
        self.assertIn("Paste the link of one YouTube video", logged["bad_link"])
        self.assertEqual(logged["found"], [TITLE, "Found on YouTube · MIT OpenCourseWare"])
        self.assertIs(logged["valid_without_permission"], False)
        blocked = logged["blocked"]
        self.assertIn("YouTube blocked the download", blocked.pop("error"))
        # What was typed is kept, and permission is asked again.
        self.assertEqual(blocked, {"open": True, "link": LINK, "title": TITLE, "permitted": False})
        self.assertEqual(len(calls.read_text().splitlines()), 1)
        self.assertEqual(logged["added"], [TITLE, [0, 19, 44, 59, 81]])
        self.assertEqual(logged["times"], ["00:00", "00:19", "00:44", "00:59", "01:21"])
        self.assertEqual(logged["video_elements"], 0)
        self.assertIs(logged["captions_warning"], True)
        self.assertEqual(logged["again"], ["This video is already in your library.", 1])

    def test_the_app_downloads_nothing_without_permission(self):
        root = temporary(self)
        library = Library(root / "lib")
        desktop, events = journey.AccountAndConsentDialogJourney._desktop(
            self, library, AccountVault(root / "vault", store=MemoryStore()))
        calls = standin(self, root)

        desktop.message(None, self._from_page(desktop, {
            "action": "youtube_add", "link": LINK, "course": "18.06", "title": TITLE, "day": "2026-12-31",
            "source": "ytdlp", "permitted": False}))

        self.assertEqual([(e["event"], e["value"]) for e in events],
                         [("youtube_error", "Confirm that you have permission to download from this video.")])
        self.assertFalse(calls.exists())

    def _from_page(self, desktop, message):
        desktop.url = "http://127.0.0.1/page"
        desktop.view.get_uri.return_value = desktop.url
        return journey.FakeResult(json.dumps(message))


if __name__ == "__main__":
    unittest.main()
