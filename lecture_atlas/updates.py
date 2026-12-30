"""Ask GitHub which release is the latest. Runs only when the person asks."""

import http.client
import re
import urllib.error
import urllib.request

from . import __version__

# The web link, not the API: the API allows 60 requests an hour per network address.
RELEASES = "https://github.com/ashin-15/lecture-atlas/releases"
TAG = re.compile(re.escape(RELEASES) + r"/tag/v(\d+\.\d+\.\d+)")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # The redirect's address is the whole answer; following it would fetch the release page for nothing.
    def redirect_request(self, *_args):
        return None


def release_url(version: str) -> str:
    return f"{RELEASES}/tag/v{version}"


def check(current: str = __version__) -> dict:
    """{"status": newer|current|ahead|offline|unavailable}, with "latest" when GitHub named one."""
    request = urllib.request.Request(f"{RELEASES}/latest", method="HEAD", headers={"User-Agent": "lecture-atlas"})
    location = ""
    try:
        urllib.request.build_opener(_NoRedirect).open(request, timeout=10).close()
    except urllib.error.HTTPError as error:  # an OSError too, so it must be caught first
        if error.code == 302:
            location = error.headers.get("Location", "")
        error.close()
    except OSError:
        return {"status": "offline"}
    except http.client.HTTPException:
        pass
    match = TAG.fullmatch(location)
    if not match:
        return {"status": "unavailable"}
    latest, running = (tuple(map(int, v.split("."))) for v in (match[1], current))
    status = "newer" if latest > running else "current" if latest == running else "ahead"
    return {"status": status, "latest": match[1]}
