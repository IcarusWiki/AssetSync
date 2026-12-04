"""Read the files a wiki currently holds (for the similarity check before re-uploading)."""

from __future__ import annotations

import hashlib
import time
import urllib.error
import urllib.parse
import urllib.request

from .wiki import MediaWikiClient, MediaWikiError, MediaWikiRateLimitError

BATCH = 50


def file_info(client: MediaWikiClient, names: list[str]) -> dict[str, dict]:
    """Map each file name (without "File:") to its current {"url", "sha1"}; missing files are left out."""
    info: dict[str, dict] = {}
    for start in range(0, len(names), BATCH):
        chunk = names[start:start + BATCH]
        data = client.request(
            {
                "action": "query",
                "titles": "|".join(f"File:{n}" for n in chunk),
                "prop": "imageinfo",
                "iiprop": "url|sha1",
                "formatversion": "2",
            },
            post=False,
        )
        query = data.get("query", {})
        # Map the wiki's normalized titles back to the names asked for.
        back = {n["to"]: n["from"] for n in query.get("normalized", [])}
        for page in query.get("pages", []):
            if page.get("missing") or not page.get("imageinfo"):
                continue
            title = back.get(page["title"], page["title"])
            info[title.removeprefix("File:")] = page["imageinfo"][0]
    return info


def _shown(url: str) -> str:
    """A file URL for messages, without the host: a wiki's address can be a secret."""
    return urllib.parse.unquote(urllib.parse.urlsplit(url).path)


def _fetch(client: MediaWikiClient, request: urllib.request.Request, plain: str) -> bytes:
    """GET a file, paced like API reads, backing off on HTTP 429 (honouring Retry-After)."""
    for attempt in range(1, client.max_rate_limit_retries + 2):
        client.wait_for_read_slot()
        try:
            with client.opener.open(request, timeout=60) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            if exc.code != 429:
                raise MediaWikiError(f"download failed: {_shown(plain)}: {exc}") from exc
            retry_after = exc.headers.get("Retry-After", "")
            client.backoff(
                MediaWikiRateLimitError(
                    "HTTP 429 on download", retry_after_seconds=float(retry_after) if retry_after.isdigit() else None
                ),
                attempt,
            )
        except OSError as exc:
            raise MediaWikiError(f"download failed: {_shown(plain)}: {exc}") from exc
    raise MediaWikiError(f"download failed: {_shown(plain)}")


def download(client: MediaWikiClient, url: str, sha1: str) -> bytes:
    """Fetch a wiki file and check its SHA1. A CDN may serve a recompressed copy of the plain URL,
    so on a mismatch the original is requested with a cache-busting query."""
    plain = url.split("?", 1)[0]
    for candidate in dict.fromkeys((plain, url, f"{plain}?nocache={time.time_ns()}")):
        request = urllib.request.Request(candidate, headers={"User-Agent": client.user_agent})
        if client._authorization:  # the test wiki's HTTP gate covers /images/ too
            request.add_header("Authorization", client._authorization)
        data = _fetch(client, request, plain)
        if hashlib.sha1(data).hexdigest() == sha1:
            return data
    raise MediaWikiError(f"downloaded file does not match the wiki's SHA1: {_shown(plain)}")


def _all(client: MediaWikiClient, params: dict, path: tuple[str, ...]) -> list[dict]:
    """Follow API continuation for a list/prop query; ``path`` leads to the items in each answer."""
    items: list[dict] = []
    while True:
        data = client.request({**params, "formatversion": "2"}, post=False)
        node = data
        for step in path:
            node = node.get(step, {}) if isinstance(node, dict) else node[step]
        items.extend(node or [])
        if "continue" not in data:
            return items
        params = {**params, **data["continue"]}


def redirects_to(client: MediaWikiClient, title: str) -> list[str]:
    """Titles of every redirect page pointing at ``title`` (made by anyone, not just AssetSync)."""
    items = _all(client, {"action": "query", "titles": title, "prop": "redirects", "rdlimit": "max"},
                 ("query", "pages", 0, "redirects"))
    return sorted(r["title"] for r in items)


def image_usage(client: MediaWikiClient, title: str) -> set[str]:
    """Pages that show the file ``title``."""
    items = _all(client, {"action": "query", "list": "imageusage", "iutitle": title, "iulimit": "max"},
                 ("query", "imageusage"))
    return {p["title"] for p in items}
