import html
import re
import subprocess
import wave
from pathlib import Path

from .models import Passage

AUDIO = {".wav": "wav", ".mp3": "mp3", ".m4a": "mov"}
TRANSCRIPTS = {".srt", ".vtt", ".txt"}
_CLOCK = re.compile(r"(?:(\d{1,6}):)?([0-5]\d):([0-5]\d)[,.](\d{3})")
_TIMING = re.compile(rf"\s*{_CLOCK.pattern}\s*-->\s*{_CLOCK.pattern}(?:\s+.*)?")
_VTT_CONTROL = re.compile(
    rf"<{_CLOCK.pattern}>|</?(?:c|i|b|u|ruby|rt)(?:\.[^\s>]+)?>|"
    r"</?(?:lang|v)(?:\.[^\s>]+)?(?:[ \t]+[^<>\n]+)?>"
)
_SRT_CONTROL = re.compile(r"</?(?:i|b|u|s)>|</?font(?:\s+[^<>]+)?>|<br\s*/?>", re.IGNORECASE)
_ESCAPE = re.compile(r"&(?:[a-zA-Z][a-zA-Z0-9]*|#\d+|#[xX][0-9a-fA-F]+);")


def _caption_text(payload: str, vtt: bool) -> str:
    def plain(match: re.Match) -> str:
        tag = match.group()
        if tag.startswith("<v"):
            speaker = tag[1:-1].split(maxsplit=1)
            if len(speaker) == 2:
                separator = (
                    "\n" if match.start() and not payload[match.start() - 1].isspace() else ""
                )
                return separator + speaker[1] + ": "
        return "\n" if tag.lower().startswith("<br") else ""

    def decode(match: re.Match) -> str:
        entity = match.group()
        if entity.startswith("&#"):
            return html.unescape(entity)
        # html.unescape also decodes prefixes of unknown names in code examples.
        return html.entities.html5.get(entity[1:], entity)

    # Decode escapes last: an escaped <i> is lecture text, not an italic control.
    text = (_VTT_CONTROL if vtt else _SRT_CONTROL).sub(plain, payload)
    return _ESCAPE.sub(decode, text)


def _seconds(token: str) -> float:
    match = _CLOCK.fullmatch(token)
    if not match:
        raise ValueError(f"Invalid caption timestamp: {token[:32]}")
    h, m, s, ms = map(int, match.groups("0"))
    return h * 3600 + m * 60 + s + ms / 1000


def read_transcript(path: Path) -> list[Passage]:
    try:
        text = path.read_text(encoding="utf-8-sig")
    except UnicodeError:
        raise ValueError("Save the transcript as UTF-8, then import again.") from None
    if not text.strip() or "\0" in text:
        raise ValueError("Choose a non-empty text transcript.")
    if path.suffix.lower() == ".txt":
        return [Passage(line) for line in text.splitlines() if line.strip()]

    passages = []
    vtt = path.suffix.lower() == ".vtt"
    for block in re.split(r"\n[ \t]*\n+", text):
        lines = block.strip().splitlines()
        if not lines:
            continue
        if vtt and re.match(r"^(WEBVTT|NOTE|REGION|STYLE)(\s|$)", lines[0]) and "-->" not in block:
            continue
        if "-->" not in lines[0]:
            lines.pop(0)  # Optional SRT index or WebVTT cue identifier.
        if len(lines) < 2 or "-->" not in lines[0]:
            raise ValueError(
                "Each caption needs a time range and text, separated from the next by a blank line."
            )
        left, _, right = lines[0].partition("-->")
        start = _seconds(left.strip())
        end = _seconds(re.split(r"\s+", right.strip(), maxsplit=1)[0])
        if end <= start or any(
            "-->" in line if vtt else _TIMING.fullmatch(line) for line in lines[1:]
        ):
            raise ValueError("Check the caption times and blank lines between cues.")
        words = _caption_text("\n".join(lines[1:]), vtt)
        if not words.strip():
            raise ValueError("Each caption needs text.")
        passages.append(Passage(words, start, end))
    if not passages:
        raise ValueError("No timestamped captions found.")
    return passages


def decode_audio(source: Path, target: Path, run=subprocess.run) -> None:
    # Force a local demuxer and a single already-open input. A renamed playlist
    # must not be able to make FFmpeg fetch a URL or read another file.
    with source.open("rb") as stream:
        fd = stream.fileno()
        result = run(
            [
                "ffmpeg",
                "-nostdin",
                "-loglevel",
                "error",
                "-xerror",
                "-y",
                "-protocol_whitelist",
                "fd",
                "-f",
                AUDIO[source.suffix.lower()],
                "-fd",
                str(fd),
                "-i",
                "fd:",
                "-map",
                "0:a:0",
                "-map_metadata",
                "-1",
                "-ar",
                "16000",
                "-ac",
                "1",
                "-c:a",
                "pcm_s16le",
                target,
            ],
            pass_fds=(fd,),
            stderr=subprocess.DEVNULL,
        )
    if result.returncode or not duration(target):
        raise ValueError("Cannot decode audio. Choose a valid WAV, MP3 or M4A recording.")


def encode_replay(wav: Path, run=subprocess.run) -> Path:
    """Return the Opus copy of a decoded recording, or the WAV itself when FFmpeg cannot make one."""
    # Ogg Opus at speech settings; about 10 MB a recorded hour against 115 MB as WAV.
    target = wav.with_suffix(".opus")
    result = run(
        ["ffmpeg", "-nostdin", "-loglevel", "error", "-y", "-i", wav,
         "-c:a", "libopus", "-b:a", "24k", "-application", "voip", target],
        stderr=subprocess.DEVNULL,
    )
    if result.returncode:
        # A large copy is better than throwing away a finished transcription.
        target.unlink(missing_ok=True)
        return wav
    return target


def duration(path: Path) -> float:
    with wave.open(str(path)) as audio:
        return audio.getnframes() / audio.getframerate()
