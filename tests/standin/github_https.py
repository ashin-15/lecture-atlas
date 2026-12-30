"""Stand-in for GitHub as the installer and the install command reach it, with no network or account.

An HTTPS proxy on loopback: clients given `env()` tunnel to it and it answers as GitHub's hosts, with
a certificate from a throwaway authority that only they are told to trust. So the real HTTPS client,
certificate check and redirect handling all run. It serves a fixture folder: releases.json
(tag -> release object), refs.json (tag -> commit), assets/<tag>/<name> (the served bytes) and
raw/<commit>/install.py. `replies` overrides one host and path with (status, headers, body), and
`requests` records what was asked for.
"""

import http.client
import json
import socketserver
import ssl
import subprocess
import tempfile
import threading
from pathlib import Path

REPO = "ashin-15/lecture-atlas"
CDN = "release-assets.githubusercontent.com"
HOSTS = ("api.github.com", "github.com", CDN, "raw.githubusercontent.com")


def certificates(folder: Path) -> tuple[Path, Path, Path]:
    """A CA and one server certificate for HOSTS; returns (ca, certificate, key)."""
    def openssl(*args):
        subprocess.run(["openssl", *args], check=True, capture_output=True)

    ca, ca_key, cert, key = (folder / n for n in ("ca.pem", "ca.key", "server.pem", "server.key"))
    new = ("req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes", "-days", "2")
    openssl(*new, "-keyout", str(ca_key), "-out", str(ca), "-subj", "/CN=stand-in authority",
            "-addext", "keyUsage=critical,keyCertSign")
    openssl(*new, "-keyout", str(key), "-out", str(cert), "-subj", "/CN=stand-in GitHub",
            "-CA", str(ca), "-CAkey", str(ca_key),
            "-addext", "basicConstraints=critical,CA:FALSE",
            "-addext", "extendedKeyUsage=serverAuth",
            "-addext", "subjectAltName=" + ",".join(f"DNS:{h}" for h in HOSTS))
    return ca, cert, key


class GitHub:
    def __init__(self, fixture: Path):
        self.fixture = Path(fixture)
        self.replies = {}
        self.requests = []  # (host, path, header names in lower case)
        self.tunnels = []  # every host a client asked the proxy to reach

    def __enter__(self):
        self._certs = tempfile.TemporaryDirectory()
        self.ca, cert, key = certificates(Path(self._certs.name))
        context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
        context.load_cert_chain(cert, key)
        github = self

        class Tunnel(socketserver.StreamRequestHandler):
            rbufsize = 0  # nothing past the CONNECT headers may be read before the TLS handshake

            def handle(self):
                line = self.rfile.readline().decode().split()
                http.client.parse_headers(self.rfile)
                if not line or line[0] != "CONNECT":
                    return
                host = line[1].rsplit(":", 1)[0]
                github.tunnels.append(host)
                if host not in HOSTS:
                    self.wfile.write(b"HTTP/1.1 403 Forbidden\r\n\r\n")
                    return
                self.wfile.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
                with context.wrap_socket(self.connection, server_side=True) as tls, tls.makefile("rb") as request:
                    _method, path, _version = request.readline().decode().split()
                    headers = http.client.parse_headers(request)
                    github.requests.append((host, path, [name.lower() for name in headers]))
                    status, extra, body = github.answer(host, path)
                    head = {"Content-Length": str(len(body)), "Connection": "close", **extra}
                    tls.sendall(f"HTTP/1.1 {status} Stand-in\r\n".encode()
                                + "".join(f"{k}: {v}\r\n" for k, v in head.items()).encode() + b"\r\n" + body)

        class Server(socketserver.ThreadingTCPServer):
            daemon_threads = True

            def handle_error(self, request, client_address):
                pass  # a client that refuses an answer part way closes the connection

        self._server = Server(("127.0.0.1", 0), Tunnel)
        self._thread = threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05},
                                        daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_exc):
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()
        self._certs.cleanup()

    def env(self) -> dict:
        proxy = f"http://127.0.0.1:{self._server.server_address[1]}"
        return {"HTTPS_PROXY": proxy, "SSL_CERT_FILE": str(self.ca), "CURL_CA_BUNDLE": str(self.ca)}

    def downloads(self) -> list[str]:
        return [path for host, path, _ in self.requests if host == "github.com" and "/releases/download/" in path]

    def load(self, name: str) -> dict:
        path = self.fixture / name
        return json.loads(path.read_text()) if path.exists() else {}

    def answer(self, host: str, path: str) -> tuple[int, dict, bytes]:
        if (host, path) in self.replies:
            return self.replies[host, path]
        found = self.route(host, path)
        if found is None:
            return 404, {}, b'{"message": "Not Found"}'
        return found

    def route(self, host: str, path: str):
        def ok(value):
            return 200, {}, value if isinstance(value, bytes) else json.dumps(value).encode()

        def file(*parts):
            target = self.fixture.joinpath(*parts)
            return ok(target.read_bytes()) if target.is_file() else None

        parts = path.split("?")[0].strip("/").split("/")
        if host == "api.github.com" and parts[:1] == ["repos"] and "/".join(parts[1:3]) == REPO:
            rest, releases = parts[3:], self.load("releases.json")
            if rest == ["releases", "latest"]:
                stable = [t for t, r in releases.items() if not r.get("draft") and not r.get("prerelease")]
                return ok(releases[max(stable, key=lambda t: tuple(map(int, t[1:].split("."))))]) if stable else None
            if rest[:2] == ["releases", "tags"]:
                return ok(releases[rest[2]]) if rest[2] in releases else None
            if rest[:3] == ["git", "ref", "tags"]:
                refs = self.load("refs.json")
                return ok({"object": {"type": "commit", "sha": refs[rest[3]]}}) if rest[3] in refs else None
        if host == "github.com" and "/".join(parts[:2]) == REPO and parts[2:] == ["releases", "latest"]:
            releases = self.load("releases.json")
            stable = [t for t, r in releases.items() if not r.get("draft") and not r.get("prerelease")]
            latest = f"tag/{max(stable, key=lambda t: tuple(map(int, t[1:].split('.'))))}" if stable else ""
            return 302, {"Location": f"https://github.com/{REPO}/releases/{latest}".rstrip("/")}, b""
        if host == "github.com" and "/".join(parts[:2]) == REPO and parts[2:4] == ["releases", "download"]:
            tag, name = parts[4:]
            return 302, {"Location": f"https://{CDN}/{tag}/{name}?sig=stand-in"}, b""
        if host == CDN:
            return file("assets", *parts)
        if host == "raw.githubusercontent.com" and "/".join(parts[:2]) == REPO:
            return file("raw", *parts[2:])
        return None
