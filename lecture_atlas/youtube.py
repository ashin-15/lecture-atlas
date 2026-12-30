"""A YouTube video's ID, title and words. Nothing here opens or plays a video."""

import json
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from .models import Passage
from .redaction import is_qa_line

PASSAGE_SECONDS = 15
MAX_PASTE = 2_000_000
DOWNLOAD_PREFIX = "youtube-download-"
NO_LINK = "Paste the link of one YouTube video, such as https://www.youtube.com/watch?v=… or https://youtu.be/…"
_ID = re.compile(r"[A-Za-z0-9_-]{11}")
_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com", "youtube-nocookie.com", "www.youtube-nocookie.com"}
# English caption tracks. A track its uploader named is "en-" and an 11-character ID;
# YouTube's translations, such as "en-pt-BR", must not match.
_ENGLISH = r"en(?:-US|-GB|-IN|-[A-Za-z0-9_-]{11})?"
_STAMP = re.compile(r"\s*(?:(\d{1,2}):([0-5]\d)|(\d{1,3})):([0-5]\d)")
# Copying YouTube's transcript panel also copies the hidden label read aloud for each time,
# glued to the time itself: "1:051 minute, 5 secondsThe words".
_SPOKEN = re.compile(r"(?:(\d+) hours?(?:, )?)?(?:(\d+) minutes?(?:, )?)?(?:(\d+) seconds?)?")


def video_id(link: str) -> str:
    link = str(link).strip()
    try:
        url = urlsplit(link if "://" in link else "https://" + link)
        host = (url.hostname or "").lower()
    except ValueError:
        raise ValueError(NO_LINK) from None
    parts = url.path.strip("/").split("/")
    found = ""
    if url.scheme in ("http", "https"):
        if host == "youtu.be":
            found = parts[0]
        elif host in _HOSTS:
            if parts == ["watch"]:
                found = parse_qs(url.query).get("v", [""])[0]
            elif len(parts) == 2 and parts[0] in ("live", "shorts", "embed"):
                found = parts[1]
    # "videoseries" is the address of an embedded playlist, and happens to be 11 characters.
    if found == "videoseries" or not _ID.fullmatch(found):
        raise ValueError(NO_LINK)
    return found


def _watch_url(video: str) -> str:
    return f"https://www.youtube.com/watch?v={video}"


def look_up(video: str, opener=urllib.request.urlopen) -> dict:
    """The title and channel from YouTube's public oEmbed address."""
    address = "https://www.youtube.com/oembed?" + urlencode({"url": _watch_url(video), "format": "json"})
    request = urllib.request.Request(address, headers={"User-Agent": "lecture-atlas"})
    try:
        with opener(request, timeout=10) as reply:
            data = json.loads(reply.read(100_000))
        return {"title": str(data["title"])[:240], "channel": str(data.get("author_name", ""))[:240]}
    except urllib.error.HTTPError as error:
        error.close()
        raise ValueError(
            "YouTube would not describe this video. It may be private or removed. Check the link, or type the title."
        ) from None
    except (OSError, ValueError, KeyError, TypeError):
        raise ValueError("Could not reach YouTube. Check your connection, or type the title.") from None


def _clock(seconds: float) -> str:
    hours, rest = divmod(int(seconds), 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


def _stamp(line: str) -> tuple[int, str, bool] | None:
    """(seconds, the words after the time, whether a spoken label was there)."""
    match = _STAMP.match(line)
    if not match:
        return None
    hours, minutes, only_minutes, seconds = match.groups()
    at = int(hours or 0) * 3600 + int(minutes or only_minutes) * 60 + int(seconds)
    rest = line[match.end():]
    spoken = _SPOKEN.match(rest)
    h, m, s = (int(part or 0) for part in spoken.groups())
    if spoken.end() and h * 3600 + m * 60 + s == at:
        return at, rest[spoken.end():].strip(), True
    return at, rest.strip(), False


def read_pasted(text: str) -> list[Passage]:
    """A transcript copied from YouTube, or typed with m:ss or h:mm:ss before the words."""
    if len(text) > MAX_PASTE:
        raise ValueError("That is too long for one lecture's transcript.")
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    stamps = [_stamp(line) for line in lines]
    found = [stamp for stamp in stamps if stamp]
    if not found:
        raise ValueError(
            "No times found. Copy the transcript with its times, such as 1:05, or choose an SRT or VTT file."
        )
    # Where times sit on their own lines, a spoken "10:30" opening a line is not another time.
    alone = 2 * sum(not words for _, words, _ in found) >= len(found)
    # With spoken labels every cue is one line, so any other line is a chapter heading.
    labelled = any(spoken for _, _, spoken in found)
    cues: list[list] = []
    for line, stamp in zip(lines, stamps, strict=True):
        if stamp and not (alone and not labelled and stamp[1]):
            at, words, _ = stamp
            if cues and at < cues[-1][0]:
                raise ValueError(
                    f"The times run backwards at {_clock(at)}. Copy the transcript again, from the top."
                )
            cues.append([at, [words] if words else []])
        elif cues and not labelled and not re.match(r"Chapter \d+: ", line):
            cues[-1][1].append(line)
    return join([Passage("\n".join(words), at) for at, words in cues if words])


def _lines(cue: str) -> list[tuple[str, bool]]:
    """A cue's lines as (words, is a student line). The rest of a student's cue is still theirs."""
    lines: list[tuple[str, bool]] = []
    for line in filter(None, (line.strip() for line in cue.splitlines())):
        if lines and lines[-1][1]:
            lines[-1] = (f"{lines[-1][0]} {line}", True)
        else:
            lines.append((line, is_qa_line(line)))
    return lines


def join(cues: list[Passage]) -> list[Passage]:
    """Neighbouring cues as passages of about 15 seconds, each ending where the next starts."""
    groups: list[list[Passage]] = []
    for cue in sorted(cues, key=lambda c: c.start):
        if not groups or cue.start - groups[-1][0].start >= PASSAGE_SECONDS:
            groups.append([])
        groups[-1].append(cue)
    if not groups:
        raise ValueError("The transcript has times but no words.")
    passages = []
    for index, group in enumerate(groups):
        text = ""
        previous_question = False
        for line, question in (piece for cue in group for piece in _lines(cue.text)):
            # A labelled student line keeps a line of its own, where redaction looks for it.
            text += ("" if not text else "\n" if question or previous_question else " ") + line
            previous_question = question
        following = index + 1 < len(groups)
        # The last cue's own end is not the video's length, and pasted text has none.
        end = groups[index + 1][0].start if following else group[-1].end
        passages.append(Passage(text, group[0].start, end))
    return passages


def read_json3(data: dict) -> list[Passage]:
    """YouTube's own caption format. Unlike its VTT, automatic captions do not repeat lines."""
    cues = []
    for event in data.get("events", []):
        words = "".join(seg.get("utf8", "") for seg in event.get("segs", [])).strip()
        if words:
            start = event.get("tStartMs", 0) / 1000
            cues.append(Passage(words, start, start + event.get("dDurationMs", 0) / 1000))
    return join(cues)


def _explain(stderr: str) -> str:
    low = stderr.lower()
    if any(sign in low for sign in ("private video", "video unavailable", "has been removed", "members-only")):
        return "YouTube says this video is not available to download. Paste its transcript instead."
    if any(sign in low for sign in ("429", "403", "sign in to confirm", "not a bot")):
        return "YouTube blocked the download. Try again later, or paste the transcript instead."
    if any(sign in low for sign in ("getaddrinfo", "name resolution", "timed out", "network is unreachable",
                                    "connection refused")):
        return "Could not reach YouTube. Check your connection, or paste the transcript instead."
    return "yt-dlp could not read this video. It may need updating. Paste the transcript instead."


def _yt_dlp(program: str, folder: Path, video: str, run, *options: str) -> None:
    result = run(
        [
            program,
            # No configuration file or plugin may add cookies, an account or another download.
            "--ignore-config", "--no-plugin-dirs", "--no-cache-dir", "--no-cookies",
            "--no-cookies-from-browser", "--no-playlist", "--socket-timeout", "20",
            *options, "--paths", str(folder), "--", _watch_url(video),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        encoding="utf-8",
        errors="replace",
    )
    if result.returncode:
        raise ValueError(_explain(result.stderr))


@contextmanager
def fetch(video: str, directory: Path, run=subprocess.run):
    """Yield the video's captions as passages, or else its downloaded sound as a file.

    The download is deleted when the block ends, however it ends.
    """
    program = shutil.which("yt-dlp")
    if not program:
        raise ValueError("yt-dlp is not installed on this computer. Install it, or paste the transcript instead.")
    with tempfile.TemporaryDirectory(prefix=DOWNLOAD_PREFIX, dir=directory) as name:
        folder = Path(name)
        _yt_dlp(
            program, folder, video, run,
            "--skip-download", "--write-info-json", "--write-subs", "--write-auto-subs",
            "--sub-format", "json3", "--sub-langs", f"{_ENGLISH},en-orig",
            "--output", "video",
        )
        try:
            written_by_people = json.loads((folder / "video.info.json").read_text()).get("subtitles") or {}
        except (OSError, ValueError):
            raise ValueError(_explain("")) from None
        # "en-orig" exists only when the speech is English. A plain automatic "en" without it is
        # YouTube's translation, whose words the lecturer never said.
        chosen = sorted(lang for lang in written_by_people if re.fullmatch(_ENGLISH, lang))
        captions = next((path for lang in [*chosen, "en-orig"]
                         if (path := folder / f"video.{lang}.json3").is_file()), None)
        if captions:
            try:
                passages = read_json3(json.loads(captions.read_text(encoding="utf-8")))
            except (ValueError, TypeError, AttributeError):
                raise ValueError("The captions could not be read. Paste the transcript instead.") from None
            yield passages
            return
        _yt_dlp(
            program, folder, video, run,
            "--format", "bestaudio[ext=m4a]", "--fixup", "never", "--match-filters", "!is_live",
            "--max-filesize", "1G", "--output", "sound.%(ext)s",
        )
        sound = folder / "sound.m4a"
        if not sound.is_file():
            raise ValueError(
                "No English captions, and the sound was not downloaded (a live or very large video). "
                "Paste the transcript or choose your own recording."
            )
        yield sound


def remove_leftover_downloads(directory: Path) -> None:
    """A download interrupted by a crash or power cut must not stay."""
    for folder in directory.glob(DOWNLOAD_PREFIX + "*"):
        shutil.rmtree(folder, ignore_errors=True)
