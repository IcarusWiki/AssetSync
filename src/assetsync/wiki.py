#!/usr/bin/env python3
"""
Minimal MediaWiki API client for wiki.gg automation scripts.

Copied from IcarusWiki/Data scripts/wiki_client.py. Additions: writes carry the bot flag,
maxlag and format=json (upstream's edit omits it and relies on re-reading the page), a
maxlag response is retried like a rate limit, move_page, an optional HTTP Basic Auth
gate (``http_auth``) for login-protected wikis, and reads (queries, logins) that are paced,
carry maxlag and back off on rate limits like writes do.
"""

from __future__ import annotations

import base64
import http.cookiejar
import json
import mimetypes
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

REQUEST_TIMEOUT_SECONDS = 30
DEFAULT_MIN_EDIT_INTERVAL_SECONDS = 10.0
DEFAULT_RATE_LIMIT_RETRY_SECONDS = 30.0
DEFAULT_MAX_RATE_LIMIT_RETRIES = 3
# Reads (API queries and file downloads) are paced too: a burst of thousands of downloads
# got the login-gated test wiki to answer HTTP 429 (2026-12-02).
DEFAULT_MIN_READ_INTERVAL_SECONDS = 0.5
MAXLAG_SECONDS = "5"


class MediaWikiError(RuntimeError):
    """Raised when the MediaWiki API request fails."""


class MediaWikiRateLimitError(MediaWikiError):
    """Raised when the MediaWiki API signals that the client is rate limited."""

    def __init__(
        self,
        message: str,
        *,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(message)
        self.retry_after_seconds = retry_after_seconds


class MediaWikiInvalidResponseError(MediaWikiError):
    """Raised when the MediaWiki API returns a non-JSON response body."""


def normalize_text(text: str) -> str:
    return text.replace("\r\n", "\n")


@dataclass(slots=True)
class WikiPage:
    title: str
    exists: bool
    text: str


class MediaWikiClient:
    def __init__(
        self,
        api_url: str,
        *,
        user_agent: str,
        username: str | None = None,
        password: str | None = None,
        min_edit_interval_seconds: float = DEFAULT_MIN_EDIT_INTERVAL_SECONDS,
        rate_limit_retry_seconds: float = DEFAULT_RATE_LIMIT_RETRY_SECONDS,
        max_rate_limit_retries: int = DEFAULT_MAX_RATE_LIMIT_RETRIES,
        http_auth: tuple[str, str] | None = None,
        min_read_interval_seconds: float = DEFAULT_MIN_READ_INTERVAL_SECONDS,
    ) -> None:
        self.api_url = api_url
        self.user_agent = user_agent
        self.username = (username or "").strip()
        self.password = (password or "").strip()
        self.csrf_token = ""
        self.min_edit_interval_seconds = max(0.0, float(min_edit_interval_seconds))
        self.rate_limit_retry_seconds = max(1.0, float(rate_limit_retry_seconds))
        self.max_rate_limit_retries = max(0, int(max_rate_limit_retries))
        self._last_edit_request_finished_at: float | None = None
        self.min_read_interval_seconds = max(0.0, float(min_read_interval_seconds))
        self._last_read_at: float | None = None
        self._authorization = (
            "Basic " + base64.b64encode(f"{http_auth[0]}:{http_auth[1]}".encode("utf-8")).decode("ascii")
            if http_auth
            else None
        )
        cookie_jar = http.cookiejar.CookieJar()
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(cookie_jar)
        )

    def _parse_retry_after_seconds(
        self,
        response_headers: urllib.error.HTTPError | Any,
    ) -> float | None:
        retry_after = response_headers.get("Retry-After")
        if retry_after is None:
            return None
        candidate = retry_after.strip()
        try:
            seconds = float(candidate)
        except ValueError:
            return None
        return max(0.0, seconds)

    def _wait_for_write_slot(self) -> None:
        if self.min_edit_interval_seconds <= 0:
            return
        if self._last_edit_request_finished_at is None:
            return
        elapsed = time.monotonic() - self._last_edit_request_finished_at
        remaining = self.min_edit_interval_seconds - elapsed
        if remaining > 0:
            time.sleep(remaining)

    def wait_for_read_slot(self) -> None:
        """Pace reads (API GETs, logins, file downloads) at min_read_interval_seconds."""
        if self._last_read_at is not None:
            remaining = self.min_read_interval_seconds - (time.monotonic() - self._last_read_at)
            if remaining > 0:
                time.sleep(remaining)
        self._last_read_at = time.monotonic()

    def backoff(self, exc: "MediaWikiRateLimitError", attempt: int) -> None:
        """Sleep before retrying a rate-limited read; re-raises once retries are used up."""
        if attempt > self.max_rate_limit_retries:
            raise exc
        delay = exc.retry_after_seconds or self.rate_limit_retry_seconds * attempt
        print(f"  rate limited; retrying in {delay:.0f}s")
        time.sleep(delay)

    def _record_write_attempt(self) -> None:
        self._last_edit_request_finished_at = time.monotonic()

    def _get_retry_delay_seconds(
        self,
        retry_after_seconds: float | None,
        *,
        attempt_number: int,
    ) -> float:
        if retry_after_seconds is not None:
            return max(retry_after_seconds, self.min_edit_interval_seconds)
        return self.rate_limit_retry_seconds * attempt_number

    def _request_json(self, request: urllib.request.Request) -> dict[str, Any]:
        if self._authorization:
            request.add_header("Authorization", self._authorization)
        try:
            with self.opener.open(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:
                raw_body = response.read().decode("utf-8")
                content_type = response.headers.get("Content-Type", "")
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                raise MediaWikiRateLimitError(
                    "MediaWiki API rate limit exceeded (HTTP 429).",
                    retry_after_seconds=self._parse_retry_after_seconds(exc.headers),
                ) from exc
            raise MediaWikiError(f"MediaWiki API HTTP error {exc.code}: {exc.reason}") from exc
        except urllib.error.URLError as exc:
            raise MediaWikiError(f"Failed to reach MediaWiki API: {exc}") from exc
        except socket.timeout as exc:
            raise MediaWikiError(
                "Timed out while waiting for the MediaWiki API "
                f"after {REQUEST_TIMEOUT_SECONDS} seconds."
            ) from exc

        try:
            data = json.loads(raw_body)
        except json.JSONDecodeError as exc:
            body_preview = raw_body[:200].replace("\r", " ").replace("\n", " ").strip()
            if not body_preview:
                body_preview = "<empty response body>"
            raise MediaWikiInvalidResponseError(
                "MediaWiki API returned invalid JSON: "
                f"{exc}. Content-Type: {content_type or '<missing>'}. "
                f"Response preview: {body_preview}"
            ) from exc

        if "error" in data:
            error = data["error"]
            code = error.get("code", "unknown")
            info = error.get("info", "Unknown API error")
            if code in {"ratelimited", "maxlag"}:
                raise MediaWikiRateLimitError(
                    f"MediaWiki API error ({code}): {info}",
                )
            raise MediaWikiError(f"MediaWiki API error ({code}): {info}")

        return data

    def request(self, params: dict[str, str], *, post: bool) -> dict[str, Any]:
        request_headers = {
            "Accept": "application/json",
            "User-Agent": self.user_agent,
        }
        payload = dict(params)
        payload["format"] = "json"
        payload.setdefault("maxlag", MAXLAG_SECONDS)

        if post:
            request = urllib.request.Request(
                self.api_url,
                data=urllib.parse.urlencode(payload).encode("utf-8"),
                headers=request_headers,
                method="POST",
            )
        else:
            query = urllib.parse.urlencode(payload)
            request = urllib.request.Request(
                f"{self.api_url}?{query}",
                headers=request_headers,
                method="GET",
            )

        # Reads and logins back off on HTTP 429 too (writes have their own loop below):
        # the login-gated test wiki rate-limits reads after a few thousand file downloads.
        for attempt in range(1, self.max_rate_limit_retries + 2):
            self.wait_for_read_slot()
            try:
                return self._request_json(request)
            except MediaWikiRateLimitError as exc:
                self.backoff(exc, attempt)
        raise MediaWikiError("request failed unexpectedly.")

    def _perform_write_request(
        self,
        request_factory: Callable[[], urllib.request.Request],
        *,
        error_context: str,
    ) -> dict[str, Any]:
        for attempt in range(1, self.max_rate_limit_retries + 2):
            self._wait_for_write_slot()
            try:
                data = self._request_json(request_factory())
            except MediaWikiRateLimitError as exc:
                self._record_write_attempt()
                if attempt > self.max_rate_limit_retries:
                    raise MediaWikiError(
                        f"{error_context} rate limit persisted: {exc}"
                    ) from exc
                retry_delay = self._get_retry_delay_seconds(
                    exc.retry_after_seconds,
                    attempt_number=attempt,
                )
                time.sleep(retry_delay)
                continue
            except Exception:
                self._record_write_attempt()
                raise

            self._record_write_attempt()
            return data

        raise MediaWikiError(f"{error_context} failed unexpectedly.")

    def _build_multipart_request(
        self,
        fields: dict[str, str],
        *,
        file_field_name: str,
        filename: str,
        file_bytes: bytes,
        content_type: str,
    ) -> urllib.request.Request:
        boundary = f"----CodexBoundary{uuid.uuid4().hex}"
        body = bytearray()

        def append_text_part(name: str, value: str) -> None:
            body.extend(f"--{boundary}\r\n".encode("utf-8"))
            body.extend(
                f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8")
            )
            body.extend(value.encode("utf-8"))
            body.extend(b"\r\n")

        for name, value in fields.items():
            append_text_part(name, value)

        body.extend(f"--{boundary}\r\n".encode("utf-8"))
        body.extend(
            (
                f'Content-Disposition: form-data; name="{file_field_name}"; '
                f'filename="{Path(filename).name}"\r\n'
            ).encode("utf-8")
        )
        body.extend(f"Content-Type: {content_type}\r\n\r\n".encode("utf-8"))
        body.extend(file_bytes)
        body.extend(b"\r\n")
        body.extend(f"--{boundary}--\r\n".encode("utf-8"))

        return urllib.request.Request(
            self.api_url,
            data=bytes(body),
            headers={
                "Accept": "application/json",
                "Content-Type": f"multipart/form-data; boundary={boundary}",
                "User-Agent": self.user_agent,
            },
            method="POST",
        )

    def login(self) -> None:
        if not self.username:
            raise MediaWikiError("Missing MediaWiki username.")
        if not self.password:
            raise MediaWikiError("Missing MediaWiki password.")

        token_data = self.request(
            {
                "action": "query",
                "meta": "tokens",
                "type": "login",
            },
            post=False,
        )
        login_token = token_data["query"]["tokens"]["logintoken"]

        login_data = self.request(
            {
                "action": "login",
                "lgname": self.username,
                "lgpassword": self.password,
                "lgtoken": login_token,
            },
            post=True,
        )
        login_result = login_data.get("login", {})
        if login_result.get("result") != "Success":
            raise MediaWikiError(f"Wiki login failed: {login_result}")

        csrf_data = self.request(
            {
                "action": "query",
                "meta": "tokens",
                "type": "csrf",
            },
            post=False,
        )
        self.csrf_token = csrf_data["query"]["tokens"]["csrftoken"]
        if not self.csrf_token:
            raise MediaWikiError("Failed to obtain CSRF token after login.")

    def fetch_page(self, page_title: str) -> WikiPage:
        page_data = self.request(
            {
                "action": "query",
                "prop": "revisions",
                "titles": page_title,
                "rvprop": "content",
                "rvslots": "main",
                "formatversion": "2",
            },
            post=False,
        )
        pages = page_data["query"]["pages"]
        if not pages:
            raise MediaWikiError(f"Wiki returned no page results for {page_title!r}")

        page = pages[0]
        resolved_title = page.get("title", page_title)
        if page.get("missing"):
            return WikiPage(title=resolved_title, exists=False, text="")

        revisions = page.get("revisions", [])
        if not revisions:
            return WikiPage(title=resolved_title, exists=True, text="")

        slot = revisions[0].get("slots", {}).get("main", {})
        return WikiPage(
            title=resolved_title,
            exists=True,
            text=normalize_text(slot.get("content", "")),
        )

    def page_exists(self, page_title: str) -> bool:
        return self.fetch_page(page_title).exists

    def edit_page(
        self, page_title: str, text: str, summary: str, *, nocreate: bool, basetimestamp: str | None = None
    ) -> None:
        """``basetimestamp``: the revision the new text was based on; if someone saved the page
        since, MediaWiki refuses with an ``editconflict`` error instead of overwriting them."""
        if not self.csrf_token:
            raise MediaWikiError("Cannot edit wiki page before calling login().")

        payload = {
            "action": "edit",
            "title": page_title,
            "text": normalize_text(text),
            "summary": summary,
            "bot": "1",
            "maxlag": MAXLAG_SECONDS,
            "token": self.csrf_token,
            "format": "json",
        }
        if nocreate:
            payload["nocreate"] = "1"
        if basetimestamp:
            payload["basetimestamp"] = basetimestamp

        try:
            edit_data = self._perform_write_request(
                lambda: urllib.request.Request(
                    self.api_url,
                    data=urllib.parse.urlencode(payload).encode("utf-8"),
                    headers={
                        "Accept": "application/json",
                        "User-Agent": self.user_agent,
                    },
                    method="POST",
                ),
                error_context=f"Edit for {page_title}",
            )
        except MediaWikiInvalidResponseError as exc:
            verification_page = self.fetch_page(page_title)
            if verification_page.exists and normalize_text(verification_page.text) == normalize_text(
                text
            ):
                return
            raise MediaWikiError(
                f"Edit for {page_title} may not have completed cleanly: {exc}"
            ) from exc

        edit_result = edit_data.get("edit", {})
        if edit_result.get("result") != "Success":
            raise MediaWikiError(f"Edit failed for {page_title}: {edit_result}")

    def move_page(self, from_title: str, to_title: str, reason: str, *, leave_redirect: bool = True) -> None:
        if not self.csrf_token:
            raise MediaWikiError("Cannot move wiki page before calling login().")

        payload = {
            "action": "move",
            "from": from_title,
            "to": to_title,
            "reason": reason,
            "movetalk": "1",
            "bot": "1",
            "maxlag": MAXLAG_SECONDS,
            "token": self.csrf_token,
            "format": "json",
        }
        if not leave_redirect:
            payload["noredirect"] = "1"

        move_data = self._perform_write_request(
            lambda: urllib.request.Request(
                self.api_url,
                data=urllib.parse.urlencode(payload).encode("utf-8"),
                headers={
                    "Accept": "application/json",
                    "User-Agent": self.user_agent,
                },
                method="POST",
            ),
            error_context=f"Move {from_title} -> {to_title}",
        )
        if "move" not in move_data:
            raise MediaWikiError(f"Move failed for {from_title}: {move_data}")

    def upload_file(
        self,
        filename: str,
        file_bytes: bytes,
        *,
        comment: str,
        text: str,
        content_type: str | None = None,
        ignore_warnings: bool = True,
    ) -> dict:
        """Upload ``file_bytes`` and return MediaWiki's ``upload`` result.

        With ``ignore_warnings=False`` a file that already exists, duplicates another file,
        or was deleted is *not* published: the result is ``"Warning"`` and ``warnings``
        says why, for the caller to decide.
        """
        if not self.csrf_token:
            raise MediaWikiError("Cannot upload wiki file before calling login().")

        detected_content_type = content_type or mimetypes.guess_type(filename)[0]
        upload_content_type = (detected_content_type or "application/octet-stream").split(
            ";",
            1,
        )[0]
        payload = {
            "action": "upload",
            "filename": Path(filename).name,
            "comment": comment,
            "text": normalize_text(text),
            "bot": "1",
            "maxlag": MAXLAG_SECONDS,
            "token": self.csrf_token,
            "format": "json",
        }
        # MediaWiki reads a yes/no parameter as yes whenever it is present, also "0".
        if ignore_warnings:
            payload["ignorewarnings"] = "1"

        upload_data = self._perform_write_request(
            lambda: self._build_multipart_request(
                payload,
                file_field_name="file",
                filename=filename,
                file_bytes=file_bytes,
                content_type=upload_content_type,
            ),
            error_context=f"Upload for {filename}",
        )
        upload_result = upload_data.get("upload", {})
        result = upload_result.get("result")
        if result not in {"Success", "Warning"}:
            raise MediaWikiError(f"Upload failed for {filename}: {upload_result}")
        return upload_result
