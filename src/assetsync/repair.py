"""Check and fix the text of the pages AssetSync looks after (user request, 2026-12-05).

What a page should hold (filepage.repair_file_page / repair_redirect_page):

- the file of a synced texture: the standard license, its texture's folder category only,
  and no historical notice;
- the file of a removed texture: the same, in its last folder, with a historical notice;
- a display-name redirect: Category:Image Redirects (also when an editor set it up; its
  target is never touched).

Pages are read in batches of 50. A live run edits only pages whose text differs, each with
``basetimestamp``, so an editor's save since the read is never overwritten (the page is
skipped and reported). Untracked files in the asset categories are reported only.
"""

from __future__ import annotations

import difflib
from collections.abc import Callable
from dataclasses import dataclass, field

from . import ledger as L
from .audit import ROOT_CATEGORY, _back, _chunks, _query, category_files
from .filepage import redirect_target, repair_file_page, repair_redirect_page
from .wiki import MediaWikiClient, MediaWikiError

SUMMARY = "Asset sync: page repair"


@dataclass
class Page:
    exists: bool
    text: str
    timestamp: str | None


@dataclass
class Fix:
    title: str
    reasons: list[str]
    before: str
    after: str
    timestamp: str | None


@dataclass
class Repairs:
    fixes: list[Fix] = field(default_factory=list)
    notes: list[tuple[str, str]] = field(default_factory=list)  # (title, why it was left alone)
    untracked: list[str] = field(default_factory=list)
    checked: int = 0
    done: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)


def page_texts(client: MediaWikiClient, titles: list[str]) -> dict[str, Page]:
    """{title: its current text and revision timestamp}, 50 pages per request."""
    pages: dict[str, Page] = {}
    for chunk in _chunks(titles):
        query = _query(client, chunk, prop="revisions", rvprop="content|timestamp", rvslots="main")
        back = _back(query)
        for page in query.get("pages", []):
            title = back.get(page["title"], page["title"])
            rev = (page.get("revisions") or [{}])[0]
            pages[title] = Page(
                exists=not page.get("missing"),
                text=rev.get("slots", {}).get("main", {}).get("content", ""),
                timestamp=rev.get("timestamp"),
            )
    return pages


def wanted_pages(ledger: L.Ledger) -> tuple[dict[str, tuple[str, str | None]], list[tuple[str, str]]]:
    """({file page: (folder category, removed_in or None)}, notes) for the files the ledger
    holds. A file a synced texture holds is current, whatever removed texture shared it."""
    current: dict[str, list[str]] = {}
    removed: dict[str, list[str]] = {}
    for texture, record in sorted(ledger.textures.items()):
        if not record.wiki_file:
            continue
        if record.status == L.SYNCED:
            current.setdefault(L.title_key(record.wiki_file), []).append(texture)
        elif record.status == L.REMOVED:
            removed.setdefault(L.title_key(record.wiki_file), []).append(texture)
    wanted: dict[str, tuple[str, str | None]] = {}
    notes = []
    for key, textures in sorted(current.items()):
        title = f"File:{ledger.textures[textures[0]].wiki_file}"
        if len(textures) > 1:
            notes.append((title, "held by several synced textures: " + ", ".join(f"`{t}`" for t in textures)))
        elif ledger.textures[textures[0]].rename_to:
            notes.append((title, f"about to move to `File:{ledger.textures[textures[0]].rename_to}`"))
        else:
            wanted[title] = (L.category_for(textures[0]), None)
    for key, textures in sorted(removed.items()):
        if key in current:
            continue  # the file is current again (another texture holds it)
        record = ledger.textures[textures[-1]]
        title = f"File:{record.wiki_file}"
        if not record.removed_in:
            notes.append((title, "removed, but the ledger doesn't say in which version"))
        else:
            wanted[title] = (L.category_for(textures[-1]), record.removed_in)
    return wanted, notes


def plan_repairs(ledger: L.Ledger, client: MediaWikiClient, *,
                 log: Callable[[str], None] = print) -> Repairs:
    result = Repairs()
    files, result.notes = wanted_pages(ledger)
    redirects = sorted(f"File:{name}" for name in ledger.redirects)
    log(f"Reading {len(files)} file pages and {len(redirects)} display-name redirects")
    pages = page_texts(client, [*files, *redirects])
    result.checked = len(pages)
    for title, (category, removed_in) in files.items():
        page = pages.get(title)
        if page is None or not page.exists:
            result.notes.append((title, "no page (the ledger audit checks the files)"))
        elif redirect_target(page.text):
            result.notes.append((title, "the page is a redirect (the ledger audit checks the files)"))
        else:
            after, reasons = repair_file_page(page.text, category, removed_in=removed_in)
            if reasons and after != page.text:
                result.fixes.append(Fix(title, reasons, page.text, after, page.timestamp))
    for title in redirects:
        page = pages.get(title)
        if page is None or not page.exists or not redirect_target(page.text):
            continue  # missing or replaced redirects are the ledger audit's
        after, reasons = repair_redirect_page(page.text)
        if reasons and after != page.text:
            result.fixes.append(Fix(title, reasons, page.text, after, page.timestamp))
    log(f"Listing {ROOT_CATEGORY} and its subcategories")
    known = {L.title_key(L.target_name(t, r)) for t, r in ledger.textures.items()}
    known |= {L.title_key(r.wiki_file) for r in ledger.textures.values() if r.wiki_file}
    result.untracked = sorted(f for f in category_files(client) if L.title_key(f) not in known)
    return result


def apply_repairs(result: Repairs, client: MediaWikiClient, *, log: Callable[[str], None] = print) -> None:
    """Make the planned edits; an edit conflict (someone saved since the read) skips the page."""
    for fix in result.fixes:
        try:
            client.edit_page(fix.title, fix.after, f"{SUMMARY} ({', '.join(fix.reasons)})",
                             nocreate=True, basetimestamp=fix.timestamp)
            result.done.append(fix.title)
            log(f"fixed {fix.title}: {', '.join(fix.reasons)}")
        except MediaWikiError as exc:
            if "(editconflict)" in str(exc):
                result.conflicts.append(fix.title)
                log(f"skipped {fix.title}: edited on the wiki since it was read")
            else:
                result.failed.append((fix.title, str(exc)))
                log(f"FAILED {fix.title}: {exc}")


def _changes(fix: Fix, limit: int = 12) -> list[str]:
    diff = [line for line in difflib.unified_diff(fix.before.splitlines(), fix.after.splitlines(),
                                                  lineterm="", n=0)
            if not line.startswith(("---", "+++", "@@"))]
    return diff[:limit] + (["…"] if len(diff) > limit else [])


def render_report(result: Repairs, target: str, live: bool) -> str:
    tally: dict[str, int] = {}
    for fix in result.fixes:
        for reason in fix.reasons:
            tally[reason] = tally.get(reason, 0) + 1
    counts = ", ".join(f"{n} {r}" for r, n in sorted(tally.items(), key=lambda kv: -kv[1])) or "nothing to fix"
    lines = [f"# Page repair: {target}", "",
             f"- **Pages checked:** {result.checked}",
             f"- **Pages to fix:** {len(result.fixes)} ({counts})",
             f"- **Left alone:** {len(result.notes)}",
             f"- **Untracked files in the asset categories:** {len(result.untracked)}", ""]
    if live:
        lines += [(f"Edited {len(result.done)} pages; {len(result.conflicts)} skipped (edited on the wiki "
                   f"since they were read; the next run checks them again); {len(result.failed)} failed."), ""]
    else:
        lines += ["Dry run: nothing was edited.", ""]
    if result.fixes:
        lines += ["## Pages to fix" if not live else "## Pages fixed", ""]
        for fix in result.fixes:
            mark = " (skipped: edit conflict)" if fix.title in result.conflicts else ""
            mark = mark or next((f" (FAILED: {why})" for t, why in result.failed if t == fix.title), "")
            lines += [f"- `{fix.title}`: {', '.join(fix.reasons)}{mark}", "", "  ```diff"]
            lines += [f"  {line}" for line in _changes(fix)] + ["  ```", ""]
    if result.notes:
        lines += ["## Left alone", ""] + [f"- `{t}`: {why}" for t, why in result.notes] + [""]
    if result.untracked:
        lines += [f"## Untracked files ({len(result.untracked)}): report only", ""]
        lines += [f"- `File:{f}`" for f in result.untracked] + [""]
    return "\n".join(lines)
