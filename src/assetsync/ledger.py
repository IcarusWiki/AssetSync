"""The git-tracked inventory of every in-scope texture and what the wiki holds for it.

``pixel_sha256`` describes the game; ``wiki_pixel_sha256`` describes the file last
uploaded. A synced texture whose two hashes differ needs an upload, so a failed publish
is simply retried on the next run.

On a target with a similarity threshold (targets.py), ``wiki_pixel_sha256`` is also set
to the game's hash when the wiki's file was judged to look the same and was kept.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path, PurePosixPath

SYNCED = "synced"      # on the wiki under its texture name; kept up to date
# In the game but not on the wiki yet. Without a review_reason it is uploaded on the next
# publish if the wiki has nothing under its name; with one, a human decides (`resolve`).
REVIEW = "review"
REMOVED = "removed"    # gone from the game; wiki file kept and marked historical
IGNORED = "ignored"    # not a texture, or reviewed and deliberately not uploaded


@dataclass
class TextureRecord:
    pak_sha1: str
    pixel_sha256: str | None = None
    wiki_file: str | None = None
    wiki_pixel_sha256: str | None = None
    status: str = REVIEW
    first_seen: str = ""
    last_changed: str = ""
    removed_in: str | None = None
    review_reason: str | None = None  # why a human has to decide; None = upload automatically
    # The wiki file is about to be moved here (name clash); publish moves it and clears this.
    rename_to: str | None = None
    # SHA1 of the wiki file AssetSync uploaded or last verified (the ledger audit compares it).
    wiki_sha1: str | None = None


@dataclass
class Ledger:
    textures: dict[str, TextureRecord] = field(default_factory=dict)
    redirects: dict[str, str] = field(default_factory=dict)
    # Redirect names already sent to review, with the candidates they were reported with.
    redirect_review: dict[str, list[str]] = field(default_factory=dict)
    state: dict[str, str] = field(default_factory=dict)

    @classmethod
    def load(cls, root: Path) -> Ledger:
        def read(name: str) -> dict:
            path = root / name
            return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}

        return cls(
            textures={k: TextureRecord(**v) for k, v in read("textures.json").items()},
            redirects=read("redirects.json"),
            redirect_review=read("redirect_review.json"),
            state=read("state.json"),
        )

    def save(self, root: Path) -> None:
        root.mkdir(parents=True, exist_ok=True)

        def write(name: str, data: dict) -> None:
            text = json.dumps(data, indent=1, sort_keys=True, ensure_ascii=False) + "\n"
            (root / name).write_text(text, encoding="utf-8", newline="\n")

        def record(r: TextureRecord) -> dict:
            data = asdict(r)
            for optional in ("review_reason", "rename_to", "wiki_sha1"):
                if data[optional] is None:
                    del data[optional]  # keep the 7,800-row file free of always-empty fields
            return data

        write("textures.json", {k: record(v) for k, v in self.textures.items()})
        write("redirects.json", self.redirects)
        write("redirect_review.json", self.redirect_review)
        write("state.json", self.state)


def synced_textures(ledger: Ledger) -> set[str]:
    """Texture paths whose file is on the wiki under its texture name."""
    return {t for t, r in ledger.textures.items() if r.status == SYNCED and r.wiki_file}


def wiki_file_name(texture: str) -> str:
    return PurePosixPath(texture).name + ".png"


def title_key(name: str) -> str:
    """How MediaWiki sees a file name: underscores are spaces, the first letter is capitalised."""
    name = " ".join(name.replace("_", " ").split())
    return name[:1].upper() + name[1:]


def target_name(texture: str, record: TextureRecord) -> str:
    """The wiki file this texture is (or is about to be) synced to."""
    return record.rename_to or record.wiki_file or wiki_file_name(texture)


def wiki_names(ledger: Ledger) -> dict[str, str]:
    """{texture: wiki file name} for every texture in the game that is (or is about to be) on the
    wiki, so display-name redirects point at the right "<name> (<folder>).png" file."""
    return {t: target_name(t, r) for t, r in ledger.textures.items() if r.status in (SYNCED, REVIEW)}


def disambiguated_name(texture: str, depth: int = 1) -> str:
    """The wiki file name for a texture that shares its name with another: the texture name and
    its folder, e.g. "T_Icon_Map_NPC_Fisher (MapIcons).png". "/" can't be used in file names,
    so deeper folders (``depth`` > 1, needed only when parents match too) are joined by "-"."""
    path = PurePosixPath(texture)
    folders = path.parent.parts[-depth:]
    return f"{path.name} ({'-'.join(folders)}).png"


def is_pending_new(record: TextureRecord) -> bool:
    return record.status == REVIEW and not record.review_reason


def pending_export(ledger: Ledger) -> list[str]:
    """Textures whose PNG a publish still needs although the pak may not have changed:
    new ones waiting for their first upload, and synced ones whose upload never landed."""
    return sorted(
        t
        for t, r in ledger.textures.items()
        if is_pending_new(r)
        or (r.status == SYNCED and r.pixel_sha256 and r.pixel_sha256 != r.wiki_pixel_sha256)
    )


def category_for(texture: str) -> str:
    return str(PurePosixPath(texture).parent)


@dataclass
class Changes:
    changed: list[str] = field(default_factory=list)    # pak fingerprint differs
    added: list[str] = field(default_factory=list)
    removed: list[str] = field(default_factory=list)
    # Ignored assets (materials, widgets, ...) whose pak fingerprint differs. They are
    # never exported: many aren't textures at all, and Ue4Export fails on those.
    ignored: list[str] = field(default_factory=list)
    unchanged: int = 0

    @property
    def to_export(self) -> list[str]:
        return self.changed + self.added


def diff(ledger: Ledger, scanned: dict[str, str]) -> Changes:
    changes = Changes()
    for texture, pak_sha1 in scanned.items():
        record = ledger.textures.get(texture)
        if record is None or record.status == REMOVED:
            changes.added.append(texture)
        elif record.pak_sha1 != pak_sha1:
            (changes.ignored if record.status == IGNORED else changes.changed).append(texture)
        else:
            changes.unchanged += 1
    for texture, record in ledger.textures.items():
        if texture not in scanned and record.status != REMOVED:
            changes.removed.append(texture)
    for bucket in (changes.changed, changes.added, changes.removed, changes.ignored):
        bucket.sort()
    return changes


def _carry_over_moves(ledger: Ledger, changes: Changes) -> dict[str, str]:
    """A synced texture that left the game while a new one with the same wiki file name arrived
    has moved (e.g. the folder Hud became HUD). The new path takes over the record, so
    the wiki file stays current instead of being marked historical. Returns {old: new}."""
    gone: dict[str, str] = {}
    for texture in changes.removed:
        record = ledger.textures[texture]
        if record.status == SYNCED and record.wiki_file:
            gone.setdefault(title_key(record.wiki_file), texture)
    moved = {}
    for texture in changes.added:
        record = ledger.textures[texture]
        old = gone.pop(title_key(target_name(texture, record)), None)
        if old is None or record.status != REVIEW:
            continue
        previous = ledger.textures.pop(old)
        record.status, record.review_reason = SYNCED, None
        record.wiki_file, record.wiki_pixel_sha256 = previous.wiki_file, previous.wiki_pixel_sha256
        record.first_seen = previous.first_seen
        if record.pixel_sha256 == previous.pixel_sha256:
            record.last_changed = previous.last_changed
        moved[old] = texture
    return moved


EXISTS_REASON = "already exists on the wiki"  # cli.BLOCKING_WARNINGS["exists"]

# More removals than this in one run are held instead of applied. Real updates have removed
# 2 textures at a time so far. Hundreds at once means the scan missed them: build 27305688
# (2026-12-11) moved 660 UI assets from pak s20 to s21, which wasn't processed, and 515
# textures would have been marked historical. A human confirms a real mass removal with
# `assetsync accept-removals --build <id>`.
MAX_REMOVALS = 20
ACCEPT_REMOVALS_KEY = "accept_removals"  # ledger.state: the build whose removals were confirmed


def _removed_files(ledger: Ledger) -> dict[str, tuple[str, TextureRecord]]:
    """{wiki title key: (texture, copy of its record)} for removed textures that own a wiki file.
    Taken before a scan is applied, since a texture back at its old path gets a fresh record."""
    return {
        title_key(r.wiki_file): (t, replace(r))
        for t, r in sorted(ledger.textures.items())
        if r.status == REMOVED and r.wiki_file
    }


def _revive_historical(ledger: Ledger, removed: dict[str, tuple[str, TextureRecord]]) -> list[dict]:
    """A texture waiting for a wiki file name that belongs to a *removed* texture takes that file
    over: the image came back (same path) or a new texture reuses the name. User rule
    (2026-12-02): upload it without review and drop the historical notice; MediaWiki's page
    history records both the removal and the return. Returns one entry per revived texture."""
    synced = {title_key(target_name(t, r)) for t, r in ledger.textures.items() if r.status == SYNCED}
    revived = []
    for texture, record in sorted(ledger.textures.items()):
        waiting = is_pending_new(record) or (
            record.status == REVIEW and EXISTS_REASON in (record.review_reason or "")
        )
        name = title_key(target_name(texture, record))
        if not waiting or name not in removed or name in synced or not record.pixel_sha256:
            continue
        old, previous = removed[name]
        entry = {"texture": texture, "previous": old, "wiki_file": previous.wiki_file,
                 "removed_in": previous.removed_in}
        record.status, record.review_reason = SYNCED, None
        record.wiki_file = previous.wiki_file
        record.wiki_pixel_sha256 = None  # always uploaded, even if it looks the same
        if old != texture and ledger.textures[old].status == REMOVED:
            ledger.textures[old].wiki_file = None  # the file now belongs to the texture that is back
        synced.add(name)
        revived.append(entry)
    return revived


def _disambiguate(ledger: Ledger) -> list[dict]:
    """Give every texture that shares its name with another active texture its own wiki file,
    "<name> (<folder>).png" (user rule, 2026-12-02). A file already on the wiki under the shared
    name is moved (returned as {texture, from, to, others} for publish); textures not on the
    wiki yet just take their new name. Textures that already have a name of their own (from an
    earlier clash or `resolve --as`) keep it, even when the clash goes away."""
    groups: dict[str, list[str]] = {}
    for texture, record in sorted(ledger.textures.items()):
        if record.status in (SYNCED, REVIEW):
            groups.setdefault(title_key(wiki_file_name(texture)), []).append(texture)
    renames = []
    for base, members in sorted(groups.items()):
        if len(members) < 2:
            continue
        depth_limit = max(len(PurePosixPath(t).parent.parts) for t in members)
        names = None
        for depth in range(1, depth_limit + 1):
            candidate = {t: disambiguated_name(t, depth) for t in members}
            if len({title_key(n) for n in candidate.values()}) == len(members):
                names = candidate
                break
        if names is None:
            continue  # can't be told apart: the name-clash review below handles it
        moving: set[str] = set()  # each existing file is moved once; another claimant uploads afresh
        # A record whose image is what the wiki shows has the best claim to the existing file.
        out_of_sync = lambda t: ledger.textures[t].pixel_sha256 != ledger.textures[t].wiki_pixel_sha256
        for texture in sorted(members, key=out_of_sync):
            record = ledger.textures[texture]
            if title_key(target_name(texture, record)) != base:
                continue  # already has a name of its own
            others = [t for t in members if t != texture]
            if record.status == SYNCED and record.wiki_file and title_key(record.wiki_file) not in moving:
                moving.add(title_key(record.wiki_file))
                record.rename_to = names[texture]
                renames.append({"texture": texture, "from": record.wiki_file, "to": names[texture], "others": others})
            else:
                record.wiki_file = names[texture]
                if record.status == SYNCED:
                    record.wiki_pixel_sha256 = None  # nothing under the new name yet: upload it
                if record.review_reason and (
                    record.review_reason.startswith("name clash") or EXISTS_REASON in record.review_reason
                ):
                    record.review_reason = None  # those were about the shared name
    # Moves planned earlier that haven't happened yet (failed, or blocked by a taken name).
    planned = {r["texture"] for r in renames}
    for texture, record in sorted(ledger.textures.items()):
        if record.status == SYNCED and record.rename_to and record.wiki_file and texture not in planned:
            members = groups.get(title_key(wiki_file_name(texture)), [])
            renames.append({"texture": texture, "from": record.wiki_file, "to": record.rename_to,
                            "others": [t for t in members if t != texture]})
    return renames


def reserve_redirect_titles(ledger: Ledger, redirects: dict[str, str]) -> list[dict]:
    """Keep display-name redirect titles free of texture files (user rule, 2026-12-04).

    A texture can be named like another item's display-name redirect: texture ITEM_Ice_Borer
    against the Ice Borer item's "ITEM_Ice Borer.png" -> T_ITEM_Water_Borer.png. MediaWiki
    shows a file over a redirect, so the redirect would never work. As for a name clash, the
    texture takes "<name> (<folder>).png": a file already on the wiki under the redirect's title
    is moved (returned like _disambiguate's renames, plus the ``redirect`` it makes way for), a
    texture not on the wiki yet just takes the new name. ``redirects``: {redirect: target}.
    """
    reserved = {title_key(r): r for r, target in redirects.items() if title_key(r) != title_key(target)}
    renames = []
    for texture, record in sorted(ledger.textures.items()):
        if record.status not in (SYNCED, REVIEW):
            continue
        if record.status == SYNCED and record.wiki_file:
            redirect = reserved.get(title_key(record.wiki_file))
            if redirect is None:
                continue
            if not record.rename_to or title_key(record.rename_to) in reserved:
                record.rename_to = disambiguated_name(texture)
            renames.append({"texture": texture, "from": record.wiki_file, "to": record.rename_to,
                            "others": [], "redirect": redirect, "redirect_to": redirects[redirect]})
        elif (record.status == SYNCED or is_pending_new(record) or EXISTS_REASON in (record.review_reason or "")) \
                and title_key(target_name(texture, record)) in reserved:
            # Not on the wiki yet (a texture in review for other reasons keeps its name until resolved).
            record.wiki_file = disambiguated_name(texture)
            if record.status == SYNCED:
                record.wiki_pixel_sha256 = None
            if record.review_reason and EXISTS_REASON in record.review_reason:
                record.review_reason = None  # that was about the redirect's title
    return renames


def plan_update(
    ledger: Ledger,
    scanned: dict[str, str],
    changes: Changes,
    pixels: dict[str, str],
    *,
    build: str,
    version: str | None,
    not_textures: set[str] | frozenset[str] = frozenset(),
    max_removals: int | None = MAX_REMOVALS,
) -> dict:
    """Apply a scan to the ledger and return the publish plan.

    ``pixels`` holds decoded pixel hashes for every exported texture (changed, added, and
    those in ``pending_export``). ``not_textures`` lists exported assets that produced no
    image; new ones are ignored.

    New textures go to ``new`` and are uploaded unless the wiki already has a file by that
    name (checked at publish time). Two textures that would share a wiki file name go to
    ``review`` instead.

    If more than ``max_removals`` textures left the game (None: no limit), none of them is
    marked removed: their records stay as they are and they are listed in ``held_removals``.
    """
    hash_only, historical, ignored_new, held = [], [], [], []
    removed_files = _removed_files(ledger)
    for texture in changes.ignored:
        ledger.textures[texture].pak_sha1 = scanned[texture]
    for texture in changes.changed:
        record = ledger.textures[texture]
        record.pak_sha1 = scanned[texture]
        new_pixels = pixels.get(texture)
        if new_pixels is None:
            continue  # export failed; keep the old pixel hash so the change is retried
        if new_pixels == record.pixel_sha256:
            hash_only.append(texture)
        else:
            record.pixel_sha256 = new_pixels
            record.last_changed = build
    for texture in changes.added:
        previous = ledger.textures.get(texture)
        not_texture = texture in not_textures and texture not in pixels
        ledger.textures[texture] = TextureRecord(
            pak_sha1=scanned[texture],
            pixel_sha256=pixels.get(texture),
            wiki_file=previous.wiki_file if previous else None,
            wiki_pixel_sha256=previous.wiki_pixel_sha256 if previous else None,
            status=IGNORED if not_texture else REVIEW,
            first_seen=previous.first_seen if previous else build,
            last_changed=build,
        )
        if not_texture:
            ignored_new.append(texture)
    moved = _carry_over_moves(ledger, changes)
    removed = [t for t in changes.removed if t not in moved]
    if max_removals is not None and len(removed) > max_removals:
        held, removed = removed, []
    for texture in removed:
        record = ledger.textures[texture]
        record.status = REMOVED
        record.removed_in = version or build
        if record.wiki_file:
            historical.append(texture)

    # Pending new textures re-exported this run (their pak may be unchanged).
    for texture, record in ledger.textures.items():
        if is_pending_new(record) and pixels.get(texture):
            record.pixel_sha256 = pixels[texture]

    revived = _revive_historical(ledger, removed_files)
    renames = _disambiguate(ledger)
    planned = {r["texture"] for r in renames}
    renames += [r for r in reserve_redirect_titles(ledger, ledger.redirects) if r["texture"] not in planned]

    # Who holds, or is about to take, each wiki file name.
    claims: dict[str, list[str]] = {}
    for texture, record in sorted(ledger.textures.items()):
        if record.status == SYNCED or is_pending_new(record):
            claims.setdefault(title_key(target_name(texture, record)), []).append(texture)

    review, new = [], []
    for texture, record in sorted(ledger.textures.items()):
        if not is_pending_new(record):
            continue
        others = [t for t in claims[title_key(target_name(texture, record))] if t != texture]
        if others:
            record.review_reason = "name clash with " + ", ".join(f"`{t}`" for t in others)
            review.append(texture)
        elif record.pixel_sha256:
            new.append(texture)

    # Two synced records on one wiki file would overwrite each other; upload neither.
    uploads, name_conflicts = [], []
    for texture, record in sorted(ledger.textures.items()):
        if record.status == SYNCED and record.pixel_sha256 and record.pixel_sha256 != record.wiki_pixel_sha256:
            synced_owners = [
                t for t in claims[title_key(target_name(texture, record))] if ledger.textures[t].status == SYNCED
            ]
            (name_conflicts if len(synced_owners) > 1 else uploads).append(texture)
    ledger.state.update({"build": build, "version": version or ""})

    def entry(texture: str) -> dict:
        record = ledger.textures[texture]
        item = {
            "texture": texture,
            "wiki_file": target_name(texture, record),
            "category": category_for(texture),
            "pixel_sha256": record.pixel_sha256,
        }
        if record.review_reason:
            item["reason"] = record.review_reason
        return item

    return {
        "build": build,
        "version": version,
        "uploads": [entry(t) for t in uploads],
        "new": [entry(t) for t in new],
        "historical": [entry(t) for t in historical],
        "held_removals": [entry(t) for t in held],
        "max_removals": max_removals,
        "renames": renames,
        "revived": [{**entry, "category": category_for(entry["texture"]),
                     "previous_category": category_for(entry["previous"]),
                     "pixel_sha256": ledger.textures[entry["texture"]].pixel_sha256} for entry in revived],
        "moved": [
            {"from": old, "to": new, "wiki_file": ledger.textures[new].wiki_file} for old, new in sorted(moved.items())
        ],
        "review": [entry(t) for t in review],
        "name_conflicts": [entry(t) for t in name_conflicts],
        "hash_only": hash_only,
        "not_textures": ignored_new,
        "ignored_recooked": len(changes.ignored),
        "unchanged": changes.unchanged,
    }
