import json
import os
import re
import secrets
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlsplit

from . import __version__
from .library import Library

WEB = Path(__file__).parent / "web"
ASSETS = {
    "index.html": "text/html",
    "style.css": "text/css",
    "app.js": "text/javascript",
    "katex/katex.min.css": "text/css",
    "katex/katex.min.js": "text/javascript",
}
AUDIO_TYPES = {".wav": "audio/wav", ".opus": "audio/ogg"}
KATEX_FONT = re.compile(r"katex/fonts/KaTeX_[A-Za-z0-9]+-[A-Za-z]+\.woff2")


def byte_range(value: str, size: int) -> tuple[int, int]:
    # HTTP endpoints are inclusive, including the last byte of a suffix request.
    match = re.fullmatch(r"bytes=(\d*)-(\d*)", value)
    if not match:
        raise ValueError
    left, right = match.groups()
    if left:
        start = int(left)
        end = min(int(right), size - 1) if right else size - 1
    else:
        start, end = max(0, size - int(right)), size - 1
    if start > end:
        raise ValueError
    return start, end


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        # Request URLs carry the per-launch capability and may include search text.
        pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; object-src 'none'; frame-ancestors 'none'; "
            "base-uri 'none'; form-action 'none'",
        )
        super().end_headers()

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        url = urlsplit(self.path)
        if self.headers.get("Host") != self.server.host or not url.path.startswith(
            self.server.prefix
        ):
            return self.send_error(404)
        route = url.path.removeprefix(self.server.prefix) or "index.html"
        library = self.server.library
        try:
            if route in ASSETS:
                return self.reply(ASSETS[route], (WEB / route).read_bytes())
            if KATEX_FONT.fullmatch(route) and (WEB / route).is_file():
                return self.reply("font/woff2", (WEB / route).read_bytes())
            if route == "version":
                data = __version__
            elif route == "catalog":
                data = library.catalog()
            elif route == "last-read":
                data = library.last_read()
            elif route == "courses":
                data = library.known_courses()
            elif route == "search":
                query = parse_qs(url.query).get("q", [""])[0]
                data = library.search(query[:200]) if query.strip() else []
            elif match := re.fullmatch(r"photo/([0-9a-f]{32})", route):
                photo = library.photo_file(match[1])
                if not photo:
                    return self.send_error(404)
                try:
                    data = photo.read_bytes()
                except OSError:
                    return self.send_error(404)
                return self.reply("image/jpeg", data)
            elif match := re.fullmatch(r"(passages|audio|concept-map|study-notes|photos)/([0-9]{1,18})", route):
                lecture = int(match[2])
                if match[1] == "audio":
                    audio = library.audio(lecture)
                    if not audio or not audio.is_file():
                        return self.send_error(404)
                    return self.stream(audio)
                if match[1] == "concept-map":
                    data = library.concept_map(lecture)
                elif match[1] == "study-notes":
                    data = library.study_notes(lecture)
                elif match[1] == "photos":
                    data = library.photos(lecture)
                else:
                    data = library.passages(lecture)
            else:
                return self.send_error(404)
            self.reply("application/json", json.dumps(data, allow_nan=False).encode())
        except (BrokenPipeError, ConnectionResetError):
            # WebKit closes an in-flight range when the user seeks or switches chapters.
            return

    def reply(self, mime: str, data: bytes):
        self.send_response(200)
        content_type = mime if mime == "image/jpeg" else f"{mime}; charset=utf-8"
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def stream(self, path: Path):
        try:
            audio = path.open("rb")
        except (FileNotFoundError, OSError):
            return self.send_error(404)
        with audio:
            try:
                size = os.fstat(audio.fileno()).st_size
            except OSError:
                return self.send_error(404)
            start, end = 0, size - 1
            if "Range" in self.headers:
                try:
                    start, end = byte_range(self.headers["Range"], size)
                except ValueError:
                    self.send_response(416)
                    self.send_header("Content-Range", f"bytes */{size}")
                    self.end_headers()
                    return
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            else:
                self.send_response(200)
            remaining = end - start + 1
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Type", AUDIO_TYPES[path.suffix])
            self.send_header("Content-Length", str(remaining))
            self.end_headers()
            if self.command != "HEAD":
                audio.seek(start)
                while remaining and (data := audio.read(min(65536, remaining))):
                    self.wfile.write(data)
                    remaining -= len(data)


@contextmanager
def serve(library: Library):
    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.library = library
        server.prefix = f"/{secrets.token_urlsafe(32)}/"
        server.host = f"127.0.0.1:{server.server_port}"
        thread = Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        thread.start()
        try:
            yield f"http://{server.host}{server.prefix}"
        finally:
            server.shutdown()
            thread.join()
