"""Sync targets: one game build feeding one wiki, each with its own ledger and queue.

The ledger's wiki-side state (what each File: currently shows, which redirects exist)
belongs to one wiki, so every wiki gets its own ledger folder. ``live`` is the original
layout (``ledger/`` + ``queue/``) and what CI uses.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from .wiki import MediaWikiClient, MediaWikiError

USER_AGENT = "IcarusWiki-AssetSync/0.1 (https://github.com/IcarusWiki/AssetSync)"
BOT_MIN_WRITE_INTERVAL_SECONDS = 2.0
TARGET_ENV = "ASSETSYNC_TARGET"


@dataclass(frozen=True)
class Target:
    name: str
    ledger_dir: str  # relative to the repo root
    queue_dir: str
    username_env: str
    password_env: str
    # The wiki's address: written here, or read from a secret so it never appears in code,
    # logs or notes (the site's base URL or its api.php).
    url: str | None = None
    url_env: str | None = None
    # Optional HTTP Basic Auth gate in front of the whole site (separate from the wiki login).
    http_username_env: str | None = None
    http_password_env: str | None = None
    # The wiki can't be read anonymously, so dry runs log in too.
    login_for_reads: bool = False
    # Skip re-uploading a changed texture when it looks the same as the wiki's current file
    # (PSNR at or above this many dB). None = upload every pixel change.
    similar_db: float | None = None

    @property
    def api_url(self) -> str:
        url = self.url or (os.environ.get(self.url_env) if self.url_env else None)
        if not url:
            raise MediaWikiError(f"{self.name} wiki's address is not set: set {self.url_env}")
        url = url.strip().rstrip("/")
        return url if url.endswith("api.php") else f"{url}/api.php"

    @property
    def label(self) -> str:
        """How logs name the wiki: its address only when that isn't a secret."""
        return f"{self.name} ({self.url})" if self.url else self.name

    def ledger(self, repo_root: Path) -> Path:
        return repo_root / self.ledger_dir

    def queue(self, repo_root: Path) -> Path:
        return repo_root / self.queue_dir

    def http_auth(self) -> tuple[str, str] | None:
        if not self.http_username_env:
            return None
        user = os.environ.get(self.http_username_env)
        password = os.environ.get(self.http_password_env or "")
        if not user or not password:
            raise MediaWikiError(
                f"{self.name} wiki needs HTTP auth: set {self.http_username_env} and {self.http_password_env}"
            )
        return user, password

    def client(self, *, login: bool) -> MediaWikiClient:
        """A client for this wiki; logged in when writing, or when the wiki can't be read anonymously."""
        client = MediaWikiClient(
            self.api_url,
            user_agent=USER_AGENT,
            username=os.environ.get(self.username_env),
            password=os.environ.get(self.password_env),
            min_edit_interval_seconds=BOT_MIN_WRITE_INTERVAL_SECONDS,
            http_auth=self.http_auth(),
        )
        if login or self.login_for_reads:
            client.login()
        return client


TARGETS = {
    "live": Target(
        name="live",
        url="https://icarus.wiki.gg/api.php",
        ledger_dir="ledger",
        queue_dir="queue",
        username_env="WIKIGG_USERNAME",
        password_env="WIKIGG_APP_PASSWORD",
    ),
    # The login-gated test wiki. Its address is a secret; it uses the same wiki account as live.
    "test": Target(
        name="test",
        url_env="ICARUS_TEST_WIKI_URL",
        ledger_dir="ledger-test",
        queue_dir="queue-test",
        username_env="WIKIGG_USERNAME",
        password_env="WIKIGG_APP_PASSWORD",
        http_username_env="ICARUS_TEST_HTTP_USERNAME",
        http_password_env="ICARUS_TEST_HTTP_PASSWORD",
        login_for_reads=True,
        # A re-cook can re-encode textures with invisible differences (40-60 dB); real art
        # changes land below ~38 dB. The user chose this for test only (2026-12-02).
        similar_db=40.0,
    ),
}


def default_target_name() -> str:
    return os.environ.get(TARGET_ENV) or "live"
