"""Check the ledger against what a wiki actually holds, and optionally correct the ledger.

Read-only on the wiki. What the ledger claims, and what the audit checks:

- A synced texture's file exists, isn't a redirect, and still holds the image AssetSync put
  there. The file's SHA1 (``wiki_sha1``) is compared first, from batched queries. A file is
  downloaded only when its SHA1 is unknown or changed, and then its pixel hash decides.
- A display-name redirect AssetSync made still exists and points where the ledger says.
- Files in the asset category tree that no ledger record knows (reported only).

With ``fix``, the ledger is corrected so the existing actions repair the wiki:

- missing file, or our own upload changed: the next pipeline run uploads the game image;
- an editor's re-upload: the texture goes to review and is never overwritten
  automatically (user decision, 2026-12-04); ``resolve --adopt`` or ``--upload`` settles it;
- a missing redirect, or one we last wrote that now points elsewhere: the next Redirects run
  rewrites it. A redirect an editor re-pointed is kept, as the redirect planner already does.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from . import ledger as L
from .wiki import MediaWikiClient, MediaWikiError
from .wikifiles import BATCH, _all

TRUSTED_ENV = "ASSETSYNC_TRUSTED_UPLOADERS"
ROOT_CATEGORY = "Category:Assets/2DArt/UI"

# File classes
OK, SEEDED, REENCODED = "ok", "seeded", "re-encoded"
EDITOR, OURS, MISSING, MOVED, NOT_CHECKED = "changed by an editor", "changed by us", "missing", "moved", "not checked"
REMOVED_GONE = "removed, file deleted"
UNDER_REDIRECT = "under a display-name redirect's title"
# Redirect classes
R_OK, R_MISSING, R_OURS, R_EDITOR, R_NOT_REDIRECT = (
    "ok", "missing", "points elsewhere (ours)", "points elsewhere (editor)", "no longer a redirect",
)


def user_key(name: str) -> str:
    """Compare user names the way MediaWiki does; a bot-password login "Name@App" is user "Name"."""
    return L.title_key(name.split("@", 1)[0])


# Edit summaries AssetSync (and its one-time setup scripts) use. The bot account is shared with
# other tools (and, on the test wiki, with the live -> test page copier), so an edit by the bot
# only counts as AssetSync's when its summary says so. "Asset sync: copy ..." edits copied another
# wiki's page, which may be an editor's work, so they don't count. Neither do "Asset sync: page
# repair" edits: they only touch categories, license and notices, so a redirect whose last edit is
# a repair still points where an editor (or the game) set it, and must not be claimed as ours.
OWN_SUMMARY = re.compile(
    r"^(Asset sync:(?! copy| page repair)|Automated asset update|Automated display-name redirect"
    r"|Asset (moved|back|folder renamed) in the game)"
)
# The live -> test copier's uploads. On a target that keeps look-alike files (``similar_db``),
# publish compared each copied file with the game's image and kept it on purpose.
COPY_SUMMARY = re.compile(r"^Asset sync: copy")


@dataclass(frozen=True)
class Trust:
    bot: frozenset[str] = frozenset()    # the account AssetSync logs in as
    extra: frozenset[str] = frozenset()  # accounts whose uploads are trusted outright
    # Uploads older than this (ISO date/time, UTC) were measured when the ledger was built (the
    # one-time reconcile), so a first audit can record their SHA1 without downloading them.
    before: str | None = None
    # Seed (record the SHA1 of) files the copier uploaded: for targets with ``similar_db``.
    copies_kept: bool = False

    def ours(self, user: str | None, comment: str | None) -> bool:
        if not user:
            return False
        key = user_key(user)
        return key in self.extra or (key in self.bot and bool(OWN_SUMMARY.match(comment or "")))

    def measured(self, timestamp: str | None, comment: str | None = None) -> bool:
        """The upload was already compared with the game's image (no download needed to seed it)."""
        return bool(self.before and timestamp and timestamp < self.before) or bool(
            self.copies_kept and COPY_SUMMARY.match(comment or ""))


def trusted_uploaders(login: str | None, extra: str | None = None, before: str | None = None,
                      copies_kept: bool = False) -> Trust:
    """The logged-in bot (its edits count when their summary is AssetSync's), plus the
    comma-separated accounts in $ASSETSYNC_TRUSTED_UPLOADERS (kept out of the public code),
    e.g. the account that did the original bulk upload the ledger was reconciled against."""
    names = (extra if extra is not None else os.environ.get(TRUSTED_ENV, "")).split(",")
    return Trust(bot=frozenset({user_key(login)} if login else ()),
                 extra=frozenset(user_key(n) for n in names if n.strip()), before=before or None,
                 copies_kept=copies_kept)


@dataclass
class FileState:
    exists: bool = False
    redirect: bool = False
    sha1: str | None = None
    url: str | None = None
    user: str | None = None
    timestamp: str | None = None
    comment: str | None = None


@dataclass
class Finding:
    kind: str
    subject: str  # texture path, or redirect file name
    wiki_file: str
    detail: str = ""


@dataclass
class AuditResult:
    files: list[Finding] = field(default_factory=list)
    redirects: list[Finding] = field(default_factory=list)
    untracked: list[str] = field(default_factory=list)
    changed: int = 0  # ledger records/entries --fix changed

    def of(self, kind: str, redirects: bool = False) -> list[Finding]:
        return [f for f in (self.redirects if redirects else self.files) if f.kind == kind]


# --- batched reads ---------------------------------------------------------------------------

def _chunks(items: list[str]) -> Iterable[list[str]]:
    for start in range(0, len(items), BATCH):
        yield items[start:start + BATCH]


def _query(client: MediaWikiClient, titles: list[str], **params: str) -> dict:
    data = client.request(
        {"action": "query", "titles": "|".join(titles), "formatversion": "2", **params}, post=False
    )
    return data.get("query", {})


def _back(query: dict) -> dict[str, str]:
    """The wiki's normalized titles, mapped back to the titles asked for."""
    return {n["to"]: n["from"] for n in query.get("normalized", [])}


def file_states(client: MediaWikiClient, names: list[str]) -> dict[str, FileState]:
    """{file name (no "File:"): its current state}, 50 files per request."""
    states: dict[str, FileState] = {}
    for chunk in _chunks(names):
        query = _query(client, [f"File:{n}" for n in chunk], prop="imageinfo|info",
                       iiprop="sha1|user|timestamp|url|comment")
        back = _back(query)
        for page in query.get("pages", []):
            name = back.get(page["title"], page["title"]).removeprefix("File:")
            info = (page.get("imageinfo") or [{}])[0]
            states[name] = FileState(
                exists=bool(info.get("sha1")) and not page.get("redirect"),
                redirect=bool(page.get("redirect")),
                sha1=info.get("sha1"),
                url=info.get("url"),
                user=info.get("user"),
                timestamp=info.get("timestamp"),
                comment=info.get("comment"),
            )
    return states


def redirect_targets(client: MediaWikiClient, titles: list[str]) -> dict[str, str | None]:
    """{title: the file it redirects to (no "File:"), "" if it isn't a redirect, None if missing}."""
    out: dict[str, str | None] = {}
    for chunk in _chunks(titles):
        query = _query(client, chunk, redirects="1")
        back = _back(query)
        for r in query.get("redirects", []):
            out[back.get(r["from"], r["from"])] = r["to"].split(":", 1)[-1]
        # With redirects=1 the pages are the targets, plus every title that isn't a redirect.
        for page in query.get("pages", []):
            title = back.get(page["title"], page["title"])
            if title in chunk and title not in out:
                out[title] = None if page.get("missing") else ""
    return out


def latest_editors(client: MediaWikiClient, titles: list[str]) -> dict[str, tuple[str, str, str]]:
    """{title: (user, timestamp, summary) of its latest revision}."""
    out: dict[str, tuple[str, str, str]] = {}
    for chunk in _chunks(titles):
        query = _query(client, chunk, prop="revisions", rvprop="user|timestamp|comment")
        back = _back(query)
        for page in query.get("pages", []):
            rev = (page.get("revisions") or [{}])[0]
            out[back.get(page["title"], page["title"])] = (
                rev.get("user", ""), rev.get("timestamp", ""), rev.get("comment", ""))
    return out


def category_files(client: MediaWikiClient, root: str = ROOT_CATEGORY) -> set[str]:
    """Every file (no "File:") in ``root`` and its subcategories."""
    files: set[str] = set()
    seen: set[str] = set()
    todo = [root]
    while todo:
        category = todo.pop()
        if category in seen:
            continue
        seen.add(category)
        members = _all(client, {"action": "query", "list": "categorymembers", "cmtitle": category,
                                "cmtype": "file|subcat", "cmlimit": "max"}, ("query", "categorymembers"))
        for m in members:
            if m["ns"] == 14:
                todo.append(m["title"])
            else:
                files.add(m["title"].split(":", 1)[-1])
    return files


# --- classification --------------------------------------------------------------------------

def _who(state: FileState) -> str:
    return f"{state.user or 'unknown'} on {(state.timestamp or '?')[:10]}"


def classify_file(
    record: L.TextureRecord,
    state: FileState | None,
    trust: Trust,
    pixels: Callable[[FileState], str | None],
) -> tuple[str, str]:
    """(class, detail) for a synced texture's wiki file. ``pixels`` downloads the file and returns
    its pixel hash, or None when the download budget is spent."""
    if state is None or (not state.exists and not state.redirect):
        return MISSING, "no such file on the wiki"
    if state.redirect:
        return MOVED, ""
    if record.wiki_sha1 and state.sha1 == record.wiki_sha1:
        return OK, ""
    by_us = trust.ours(state.user, state.comment)
    if not record.wiki_sha1 and (by_us or trust.measured(state.timestamp, state.comment)):
        return SEEDED, f"last uploaded by {_who(state)}"
    pixel = pixels(state)
    if pixel is None:
        return NOT_CHECKED, "download limit reached"
    if pixel == record.wiki_pixel_sha256:
        return REENCODED, "same pixels, different file"
    return (OURS if by_us else EDITOR), f"re-uploaded by {_who(state)}"


def apply_file_fix(record: L.TextureRecord, kind: str, state: FileState | None, detail: str,
                   pixel: str | None) -> bool:
    """Correct one record; True if it changed."""
    before = (record.status, record.review_reason, record.wiki_pixel_sha256, record.wiki_sha1)
    if kind in (SEEDED, REENCODED):
        record.wiki_sha1 = state.sha1
    elif kind == MISSING:
        record.wiki_pixel_sha256, record.wiki_sha1 = None, None  # the next pipeline run uploads it
    elif kind == OURS:
        record.wiki_pixel_sha256, record.wiki_sha1 = pixel, state.sha1  # differs from the game: re-uploaded
    elif kind == EDITOR:
        record.wiki_pixel_sha256, record.wiki_sha1 = pixel, state.sha1
        record.status = L.REVIEW
        record.review_reason = (f"{detail} (ledger audit); keep it with `resolve --adopt`, "
                                "or restore the game image with `resolve --upload`")
    elif kind == MOVED:
        record.status = L.REVIEW
        record.review_reason = f"the wiki file was {detail} (ledger audit); decide which name to keep"
    return before != (record.status, record.review_reason, record.wiki_pixel_sha256, record.wiki_sha1)


# --- the audit -------------------------------------------------------------------------------

def audit(
    ledger: L.Ledger,
    client: MediaWikiClient,
    *,
    trust: Trust,
    fix: bool = False,
    max_downloads: int | None = None,
    download: Callable[[MediaWikiClient, str, str], bytes] | None = None,
    pixel_hash: Callable[[bytes], str] | None = None,
    log: Callable[[str], None] = print,
) -> AuditResult:
    if download is None:
        from .wikifiles import download
    if pixel_hash is None:
        from .pixels import pixel_hash
    result = AuditResult()

    # Files
    synced = {t: r for t, r in sorted(ledger.textures.items()) if r.status == L.SYNCED and r.wiki_file}
    removed = {t: r for t, r in sorted(ledger.textures.items()) if r.status == L.REMOVED and r.wiki_file}
    names = sorted({r.wiki_file for r in [*synced.values(), *removed.values()]})
    log(f"Checking {len(synced)} synced and {len(removed)} removed textures' files ({len(names)} files)")
    states = file_states(client, names)
    moved_to = redirect_targets(client, [f"File:{n}" for n, s in states.items() if s.redirect])
    own_redirects = {L.title_key(r) for r in ledger.redirects}
    downloads = 0
    downloaded: dict[str, str] = {}

    def pixels(state: FileState) -> str | None:
        nonlocal downloads
        if state.sha1 in downloaded:
            return downloaded[state.sha1]
        if max_downloads is not None and downloads >= max_downloads:
            return None
        downloads += 1
        if downloads % 250 == 0:
            log(f"  downloaded {downloads} files")
        downloaded[state.sha1] = pixel_hash(download(client, state.url, state.sha1))
        return downloaded[state.sha1]

    for texture, record in synced.items():
        state = states.get(record.wiki_file)
        try:
            kind, detail = classify_file(record, state, trust, pixels)
        except MediaWikiError as exc:
            kind, detail = NOT_CHECKED, f"download failed: {exc}"
        if kind == MOVED and L.title_key(record.wiki_file) in own_redirects:
            # Uploaded over a display-name redirect: the next Redirects run moves the file to its
            # folder name and the redirect takes the title back. Nothing to correct here.
            kind = UNDER_REDIRECT
            detail = f"the page redirects to File:{moved_to.get('File:' + record.wiki_file) or '?'}"
        elif kind == MOVED:
            detail = f"moved on the wiki to File:{moved_to.get('File:' + record.wiki_file) or '?'}"
        result.files.append(Finding(kind, texture, record.wiki_file, detail))
        if fix and kind != NOT_CHECKED:
            pixel = downloaded.get(state.sha1) if state and state.sha1 else None
            result.changed += apply_file_fix(record, kind, state, detail, pixel)
    for texture, record in removed.items():
        state = states.get(record.wiki_file)
        if state is None or not state.exists:
            result.files.append(Finding(REMOVED_GONE, texture, record.wiki_file, "historical file is gone"))
    if downloads:
        log(f"  downloaded {downloads} files in all")

    # Redirects AssetSync made
    titles = {f"File:{name}": name for name in sorted(ledger.redirects)}
    log(f"Checking {len(titles)} display-name redirects")
    targets = redirect_targets(client, list(titles))
    elsewhere = [t for t, name in titles.items()
                 if targets.get(t) and L.title_key(targets[t]) != L.title_key(ledger.redirects[name])]
    editors = latest_editors(client, elsewhere)
    for title, name in titles.items():
        target, recorded = targets.get(title), ledger.redirects[name]
        if target is None:
            kind, detail = R_MISSING, "no such page"
        elif target == "":
            kind, detail = R_NOT_REDIRECT, "the page exists but isn't a redirect"
        elif L.title_key(target) == L.title_key(recorded):
            kind, detail = R_OK, ""
        else:
            user, when, comment = editors.get(title, ("", "", ""))
            kind = R_OURS if trust.ours(user, comment) else R_EDITOR
            detail = f"points at File:{target} (last edited by {user or 'unknown'} on {when[:10] or '?'})"
        result.redirects.append(Finding(kind, name, recorded, detail))
        if fix and kind == R_MISSING:
            del ledger.redirects[name]  # the next Redirects run creates it again
            result.changed += 1
        elif fix and kind == R_OURS:
            ledger.redirects[name] = target  # ours: the next Redirects run re-points it
            result.changed += 1

    # Files the ledger doesn't know
    log(f"Listing {ROOT_CATEGORY} and its subcategories")
    known = {L.title_key(L.target_name(t, r)) for t, r in ledger.textures.items()}
    known |= {L.title_key(r.wiki_file) for r in ledger.textures.values() if r.wiki_file}
    result.untracked = sorted(f for f in category_files(client) if L.title_key(f) not in known)
    return result


# --- report ----------------------------------------------------------------------------------

FILE_NOTES = {
    MISSING: "the next pipeline run uploads the game image",
    OURS: "the next pipeline run uploads the game image again",
    EDITOR: "kept; sent to review (`resolve --adopt` keeps it, `--upload` restores the game image)",
    MOVED: "sent to review",
    UNDER_REDIRECT: "the next Redirects run moves each file to its folder name and restores the redirect",
    NOT_CHECKED: "run again to check these",
    REMOVED_GONE: "report only",
}
REDIRECT_NOTES = {
    R_MISSING: "the next Redirects run creates it again",
    R_OURS: "the next Redirects run points it back",
    R_EDITOR: "kept (an editor's choice)",
    R_NOT_REDIRECT: "report only",
}


def render_report(result: AuditResult, target: str, fixed: bool) -> str:
    def counts(findings: list[Finding]) -> str:
        tally: dict[str, int] = {}
        for f in findings:
            tally[f.kind] = tally.get(f.kind, 0) + 1
        return ", ".join(f"{n} {k}" for k, n in sorted(tally.items(), key=lambda kv: -kv[1])) or "none"

    lines = [
        f"# Ledger audit: {target}",
        "",
        f"- **Files:** {counts(result.files)}",
        f"- **Redirects:** {counts(result.redirects)}",
        f"- **Untracked files in the asset categories:** {len(result.untracked)}",
        "",
        (f"The ledger was corrected ({result.changed} changes). After merging, the next pipeline run "
         "re-uploads files and the next Redirects run fixes redirects." if fixed else
         "Report only: run with **fix** to open a PR that corrects the ledger."),
        "",
    ]
    for kind, note in FILE_NOTES.items():
        found = result.of(kind)
        if found:
            lines += [f"## Files: {kind} ({len(found)}): {note}", ""]
            lines += [f"- `File:{f.wiki_file}` (`{f.subject}`)" + (f": {f.detail}" if f.detail else "")
                      for f in found] + [""]
    for kind, note in REDIRECT_NOTES.items():
        found = result.of(kind, redirects=True)
        if found:
            lines += [f"## Redirects: {kind} ({len(found)}): {note}", ""]
            lines += [f"- `File:{f.subject}` (ledger: `File:{f.wiki_file}`)" + (f": {f.detail}" if f.detail else "")
                      for f in found] + [""]
    if result.untracked:
        lines += [f"## Untracked files ({len(result.untracked)}): report only", "",
                  ("Files in the asset categories that no texture in the ledger points at "
                   "(hand uploads, renamed or deleted textures)."), ""]
        lines += [f"- `File:{f}`" for f in result.untracked] + [""]
    return "\n".join(lines)
