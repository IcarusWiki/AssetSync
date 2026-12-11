"""assetsync command line.

  scan       fingerprint in-scope textures in local paks (diagnostics)
  processor  [CI, inside IcarusWiki/Data's pak pipeline] diff one pak against the ledger, export changed PNGs
  finalize   [CI] apply processor output to the ledger and queue a publish plan
  redirects  queue display-name redirects (ITEM_, ACH_ and CRE_; see redirects.py)
  publish    carry out queued plans on the wiki (dry run unless --live)
  resolve    record a decision about a texture in review (--upload / --adopt / --ignore)
  audit      check the ledger against the wiki (read-only); --fix corrects the ledger
  repair     check the text of file pages and redirects (license, categories, notices); --live fixes it

Every command takes --target (default: $ASSETSYNC_TARGET, else live). A target is one wiki
with its own ledger and queue folders; see targets.py.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from . import ledger as L
from .categories import CATEGORY_PAGE, plan_categories
from .export import export_textures, find_png, hash_exports
from .filepage import (
    folder_categories,
    keep_folder_category,
    mark_historical,
    new_file_page,
    redirect_page,
    redirect_target,
    retarget_redirect,
    revive_file_page,
)
from .pixels import psnr
from .redirects import (
    KEEP,
    WRITE,
    all_redirects,
    new_reviews,
    plan_redirects,
    redirect_action,
)
from .targets import TARGETS, Target, default_target_name
from .wiki import MediaWikiClient, MediaWikiError
from .wikifiles import download, file_info, image_usage, redirects_to

# Finalizers run from the Data workspace; it tells us where this repo is checked out.
REPO_ROOT = Path(os.environ.get("ICARUS_CONSUMER_REPO_DIR") or Path.cwd())
REDIRECT_PURPOSE = {"ITEM": "{{Item icon}}", "ACH": "achievement icons", "CRE": "creature icons"}


def _env_path(name: str) -> Path:
    value = os.environ.get(name)
    if not value:
        sys.exit(f"Missing environment variable {name}")
    return Path(value)


def _build_label(explicit: str | None) -> str:
    return explicit or os.environ.get("ICARUS_BUILD_ID") or dt.date.today().isoformat()


def _target(args: argparse.Namespace) -> Target:
    return TARGETS[args.target]


def _write_json(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n", encoding="utf-8", newline="\n")


def game_version(version_file: Path) -> str:
    """The build's own version label from a version.json ({"Version": {"Major", "Minor", "Patch",
    "Changelist"}}), e.g. V3.0.26.156677: what the game shows as "REV. 3.0.26.156677-...".

    The label is used even when the wiki has no changelog page for it yet: knowing the exact
    build matters more (user rule, 2026-12-02).
    """
    v = json.loads(version_file.read_text(encoding="utf-8-sig"))["Version"]
    return f"V{v['Major']}.{v['Minor']}.{v['Patch']}.{v['Changelist']}"


def latest_changelog_version(client: MediaWikiClient) -> str | None:
    """Highest V<a.b.c.d> among Changelog: pages, e.g. 'V3.0.26.156677'."""
    info = client.request({"action": "query", "meta": "siteinfo", "siprop": "namespaces"}, post=False)
    ns = next(
        (k for k, v in info["query"]["namespaces"].items() if v.get("canonical", v.get("*")) == "Changelog"),
        None,
    )
    if ns is None:
        return None
    versions, cont = [], {}
    while True:
        data = client.request(
            {"action": "query", "list": "allpages", "apnamespace": ns, "aplimit": "500", **cont},
            post=False,
        )
        for page in data["query"]["allpages"]:
            match = re.search(r":V(\d+(?:\.\d+){3})$", page["title"], re.IGNORECASE)
            if match:
                versions.append(tuple(int(x) for x in match.group(1).split(".")))
        if "continue" not in data:
            break
        cont = data["continue"]
    return "V" + ".".join(map(str, max(versions))) if versions else None


# --- commands ---------------------------------------------------------------------------


def cmd_scan(args: argparse.Namespace) -> None:
    from .manifest import scan  # pyuepak is only needed where paks are read

    paks = sorted(args.paks.glob("*.pak")) if args.paks.is_dir() else [args.paks]
    textures = scan(paks)
    _write_json(args.out, textures)
    print(f"{len(textures)} textures -> {args.out}")


def cmd_processor(args: argparse.Namespace) -> None:
    pak_file = _env_path("ICARUS_PAK_FILE")
    artifact = _env_path("ICARUS_PAK_ARTIFACT_ROOT")
    ue4export = _env_path("UE4EXPORT_EXE")
    from .manifest import scan

    ledger = L.Ledger.load(_target(args).ledger(REPO_ROOT))

    scanned = scan([pak_file])
    if not scanned:
        print(f"No in-scope textures in {pak_file.name}; nothing to do.")
        return
    changes = L.diff(ledger, scanned)
    print(
        f"{pak_file.name}: {len(scanned)} textures, {changes.unchanged} unchanged, "
        f"{len(changes.changed)} changed, {len(changes.added)} added, {len(changes.removed)} removed, "
        f"{len(changes.ignored)} ignored assets re-cooked"
    )
    # Written first so the finalizer still gets the scan if the export step fails.
    _write_json(artifact / "scan.json", scanned)
    to_export = changes.to_export
    # Queued PNGs are deleted after a publish, so anything still waiting for an upload
    # (new textures, uploads that failed) is exported again.
    pending = [t for t in L.pending_export(ledger) if t in scanned and t not in to_export]
    if pending:
        print(f"{len(pending)} textures still waiting for an upload are exported again")
    to_export = to_export + pending
    exported = export_textures(
        to_export,
        ue4export=ue4export,
        paks_dir=pak_file.parent,
        out_dir=artifact / "export",
    )
    not_textures = sorted(set(to_export) - set(exported))
    if not_textures:
        print(f"{len(not_textures)} assets produced no image: " + ", ".join(not_textures))
    _write_json(artifact / "not_textures.json", not_textures)
    _write_json(artifact / "pixels.json", hash_exports(exported))


@dataclass
class Partials:
    scanned: dict[str, str]
    pixels: dict[str, str]
    not_textures: set[str]
    export_roots: list[Path]  # Ue4Export output directories (see export.find_png)

    def png(self, texture: str) -> Path | None:
        for root in self.export_roots:
            if (path := find_png(root, texture)) is not None:
                return path
        return None


def load_partials(partials: Path) -> Partials | None:
    """Merge processor output: either one directory, or one subdirectory per pak.

    The Data pipeline stages each pak's artifact as ``<partials>/<pak_slug>/``.
    """
    dirs = [partials] if (partials / "scan.json").exists() else sorted(
        d for d in partials.glob("*/") if (d / "scan.json").exists()
    )
    if not dirs:
        return None

    def read(path: Path, default):
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else default

    merged = Partials({}, {}, set(), [])
    for d in dirs:
        merged.scanned.update(read(d / "scan.json", {}))
        merged.pixels.update(read(d / "pixels.json", {}))
        merged.not_textures.update(read(d / "not_textures.json", []))
        merged.export_roots.append(d / "export")
    return merged


def cmd_finalize(args: argparse.Namespace) -> None:
    partials = load_partials(args.partials_dir)
    if partials is None:
        print(f"No processor output (scan.json) under {args.partials_dir}; nothing to finalize.")
        return
    scanned, pixels = partials.scanned, partials.pixels
    target = _target(args)
    ledger_dir = target.ledger(REPO_ROOT)
    ledger = L.Ledger.load(ledger_dir)
    build = _build_label(args.build)
    version_file = args.version_file or (Path(f) if (f := os.environ.get("ICARUS_VERSION_FILE")) else None)
    if args.version:
        version = args.version
    elif version_file is not None:
        version = game_version(version_file)
    else:  # no install at hand: assume the newest changelog on the wiki
        version = latest_changelog_version(target.client(login=False))

    changes = L.diff(ledger, scanned)
    accepted = ledger.state.get(L.ACCEPT_REMOVALS_KEY) == build
    plan = L.plan_update(
        ledger, scanned, changes, pixels, build=build, version=version, not_textures=partials.not_textures,
        max_removals=None if accepted else L.MAX_REMOVALS,
    )
    if accepted:
        del ledger.state[L.ACCEPT_REMOVALS_KEY]  # one build only
        print(f"Removals for build {build} were confirmed with accept-removals: no limit applied.")
    if plan["held_removals"]:
        print(
            f"::warning::{len(plan['held_removals'])} textures are missing from the scan, more than "
            f"{L.MAX_REMOVALS} at once: held, not marked historical. See the queue's REPORT.md."
        )

    queue = target.queue(REPO_ROOT) / build
    for item in plan["uploads"] + plan["new"]:
        png = partials.png(item["texture"])
        if png is not None:
            item["png"] = f"png/{item['texture']}.png"
            dest = queue / item["png"]
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(png, dest)
    _write_json(queue / "plan.json", plan)
    (queue / "REPORT.md").write_text(render_report(plan), encoding="utf-8")
    ledger.save(ledger_dir)
    print(
        f"Queued build {build}: {len(plan['uploads'])} uploads, {len(plan['new'])} new, "
        f"{len(plan['historical'])} removed, {len(plan['held_removals'])} removals held, "
        f"{len(plan['review'])} for review, "
        f"{len(plan['hash_only'])} re-cooked without pixel changes"
    )


def cmd_redirects(args: argparse.Namespace) -> None:
    target = _target(args)
    ledger_dir = target.ledger(REPO_ROOT)
    ledger = L.Ledger.load(ledger_dir)
    found = all_redirects(args.data_root, L.synced_textures(ledger), L.wiki_names(ledger))
    # A texture file under a redirect's title hides the redirect: move it to its folder name
    # first (in this same batch), then write the redirect at the freed title.
    renames = L.reserve_redirect_titles(ledger, {**ledger.redirects, **found.wanted})
    if renames:
        found = all_redirects(args.data_root, L.synced_textures(ledger), L.wiki_names(ledger))
    freed = {L.title_key(r["redirect"]) for r in renames}
    plan = plan_redirects({k: v for k, v in ledger.redirects.items() if L.title_key(k) not in freed}, found.wanted)
    for item in plan["create"]:
        if L.title_key(item["redirect"]) in freed:
            item["after_move"] = True
    plan["conflicts"] = found.conflicts
    plan["skipped"] = found.skipped
    plan["review"] = new_reviews(found.review, ledger.redirect_review)
    build = _build_label(args.build)
    queue = target.queue(REPO_ROOT) / build
    _write_json(queue / "redirects.json", plan)
    if renames:
        _write_json(queue / "plan.json", {"build": build, "version": None, "uploads": [], "new": [],
                                          "historical": [], "review": [], "renames": renames})
        lines = ["## Files moved off display-name redirect titles", "",
                 ("MediaWiki shows a file over a redirect, so each file moves to its folder name "
                  "(no redirect left behind) and the display-name redirect takes its title."), ""]
        lines += [f"- `File:{r['from']}` -> `File:{r['to']}`; then `File:{r['redirect']}` -> `File:{r['redirect_to']}`"
                  for r in renames]
        (queue / "REPORT.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
        ledger.save(ledger_dir)
        print(f"{len(renames)} texture files to move off display-name redirect titles")
    per_prefix: dict[str, int] = {}
    for name in found.wanted:
        prefix = name.split("_", 1)[0]
        per_prefix[prefix] = per_prefix.get(prefix, 0) + 1
    counts = ", ".join(f"{n} {p}_" for p, n in sorted(per_prefix.items()))
    print(
        f"{len(found.wanted)} display-name redirects wanted ({counts}): {len(plan['create'])} to create, "
        f"{len(plan['retarget'])} to retarget, {len(found.conflicts)} conflicts, "
        f"{len(plan['review'])} new for review"
    )


def cmd_publish(args: argparse.Namespace) -> None:
    target = _target(args)
    ledger_dir = target.ledger(REPO_ROOT)
    ledger = L.Ledger.load(ledger_dir)
    queue_root = target.queue(REPO_ROOT)
    batches = sorted(p for p in queue_root.iterdir() if p.is_dir()) if queue_root.exists() else []
    if not batches:
        print("Queue is empty.")
        return

    print(f"Target: {target.label}, ledger {target.ledger_dir}/")
    client = target.client(login=True) if args.live else None
    reader = client or target.client(login=False)

    review_lines: list[str] = []
    for batch in batches:
        failures = publish_batch(batch, ledger, client, review_lines, reader=reader, similar_db=target.similar_db)
        ledger.save(ledger_dir)  # record progress even if a later batch fails
        if args.live and not failures:
            shutil.rmtree(batch)
        elif failures:
            print(f"{batch.name}: {failures} failures; batch kept in the queue for the next run.")

    if review_lines and args.review_out:
        if any(line.startswith("- [ ] `Assets/") for line in review_lines):
            review_lines = [resolve_help(target), ""] + review_lines
        args.review_out.write_text("\n".join(review_lines) + "\n", encoding="utf-8")


def cmd_audit(args: argparse.Namespace) -> None:
    """Check the ledger against the wiki; with --fix, correct the ledger (never the wiki)."""
    from .audit import audit, render_report, trusted_uploaders

    target = _target(args)
    ledger_dir = target.ledger(REPO_ROOT)
    if not (ledger_dir / "textures.json").exists():
        sys.exit(f"No ledger for {target.name} at {target.ledger_dir}/")
    ledger = L.Ledger.load(ledger_dir)
    login = bool(os.environ.get(target.username_env)) and bool(os.environ.get(target.password_env))
    client = target.client(login=login)  # a bot login gets higher query limits; reads only
    trust = trusted_uploaders(client.username if login else None, before=args.trust_uploads_before,
                              copies_kept=target.similar_db is not None)
    print(f"Target: {target.label}, ledger {target.ledger_dir}/; "
          f"trusted: the bot's AssetSync edits, plus {len(trust.extra)} listed accounts")
    result = audit(ledger, client, trust=trust, fix=args.fix, max_downloads=args.max_downloads)
    report = render_report(result, target.name, args.fix)
    if args.report:
        args.report.write_text(report, encoding="utf-8", newline="\n")
    print(report.split("\n\n", 2)[1])  # the counts
    if args.fix:
        ledger.save(ledger_dir)
        print(f"Ledger corrected: {result.changed} changes")


def cmd_repair(args: argparse.Namespace) -> None:
    """Check the text of the pages AssetSync looks after; with --live, fix it on the wiki."""
    from .repair import apply_repairs, plan_repairs, render_report

    target = _target(args)
    ledger_dir = target.ledger(REPO_ROOT)
    if not (ledger_dir / "textures.json").exists():
        sys.exit(f"No ledger for {target.name} at {target.ledger_dir}/")
    ledger = L.Ledger.load(ledger_dir)
    login = args.live or (bool(os.environ.get(target.username_env)) and bool(os.environ.get(target.password_env)))
    client = target.client(login=login)
    print(f"Target: {target.label}, ledger {target.ledger_dir}/" + ("" if args.live else " (dry run)"))
    result = plan_repairs(ledger, client)
    print(f"repair: {len(result.fixes)} pages to fix")
    if args.live and len(result.fixes) > args.max_edits:
        sys.exit(f"{len(result.fixes)} pages to fix is more than --max-edits {args.max_edits}; "
                 "check the dry-run report, then run again with a higher limit")
    if args.live:
        apply_repairs(result, client)
    else:
        for fix in result.fixes:
            print(f"[dry run] fix {fix.title}: {', '.join(fix.reasons)}")
    report = render_report(result, target.name, args.live)
    if args.report:
        args.report.write_text(report, encoding="utf-8", newline="\n")
    if result.failed:
        sys.exit(f"{len(result.failed)} edits failed")


def current_sha1(target: Target, name: str) -> str | None:
    """The SHA1 of File:<name> on the wiki now, or None if it can't be read (one query)."""
    try:
        login = bool(os.environ.get(target.username_env)) and bool(os.environ.get(target.password_env))
        return file_info(target.client(login=login), [name]).get(name, {}).get("sha1")
    except (MediaWikiError, OSError) as exc:
        print(f"  (couldn't read File:{name}'s SHA1 from the wiki: {exc}; the next audit records it)")
        return None


def cmd_accept_removals(args: argparse.Namespace) -> None:
    """Confirm that a build really removed more textures than finalize applies on its own."""
    ledger_dir = _target(args).ledger(REPO_ROOT)
    ledger = L.Ledger.load(ledger_dir)
    ledger.state[L.ACCEPT_REMOVALS_KEY] = args.build
    ledger.save(ledger_dir)
    print(
        f"The next finalize of build {args.build} marks every missing texture removed (no limit). "
        "Commit and push the ledger, then run the Data pipeline for that build again."
    )


def cmd_resolve(args: argparse.Namespace) -> None:
    """Record a human decision about a texture in review."""
    target = _target(args)
    ledger_dir = target.ledger(REPO_ROOT)
    ledger = L.Ledger.load(ledger_dir)
    texture = args.texture.removeprefix("Icarus/Content/").removeprefix("/Game/")
    record = ledger.textures.get(texture)
    if record is None:
        sys.exit(f"Not in the ledger: {texture}")
    if args.ignore:
        record.status, record.review_reason = L.IGNORED, None
        print(f"{texture}: ignored, never uploaded")
    else:
        name = args.as_name or record.wiki_file or L.wiki_file_name(texture)
        clash = [
            t for t, r in ledger.textures.items()
            if t != texture and r.status == L.SYNCED and L.title_key(L.target_name(t, r)) == L.title_key(name)
        ]
        if clash:
            sys.exit(f"File:{name} already belongs to {clash[0]}; pick another name with --as")
        record.status, record.review_reason, record.wiki_file = L.SYNCED, None, name
        if args.upload:
            record.wiki_pixel_sha256 = None  # differs from the game, so the next run uploads it
            print(f"{texture}: will be uploaded as File:{name} on the next run, replacing what is there")
        else:
            record.wiki_pixel_sha256 = record.pixel_sha256
            # The file stays as it is; the ledger audit compares against this SHA1 from now on.
            record.wiki_sha1 = current_sha1(target, name)
            print(f"{texture}: File:{name} on the wiki is taken as is; later game changes are uploaded")
    ledger.save(ledger_dir)


def publish_batch(
    batch: Path,
    ledger: L.Ledger,
    client: MediaWikiClient | None,
    review: list[str],
    *,
    reader: MediaWikiClient | None = None,
    similar_db: float | None = None,
) -> int:
    """Carry out one queued batch. ``client`` writes (None = dry run); ``reader`` answers dry-run reads.

    With ``similar_db``, a changed texture whose wiki file already looks the same (see
    ``looks_unchanged``) is not uploaded; the ledger takes the wiki file as the new image.
    """
    live = client is not None
    reader = client or reader or TARGETS["live"].client(login=False)
    failures = 0

    def act(label: str, func, *args, **kwargs) -> bool:
        nonlocal failures
        print(("" if live else "[dry run] ") + label)
        if not live:
            return False
        try:
            func(*args, **kwargs)
            return True
        except MediaWikiError as exc:
            failures += 1
            print(f"  FAILED: {exc}")
            return False

    # File names given up for a name clash: a redirect still aimed at one (or at the file it
    # moved to) no longer says which of the two images an editor meant, so the game data decides.
    clash_names: set[str] = set()
    under_files: set[str] = set()  # display-name redirect titles whose file didn't move this run
    plan_path = batch / "plan.json"
    if plan_path.exists():
        plan = json.loads(plan_path.read_text(encoding="utf-8"))
        version = plan.get("version")
        changelog = f"[[Changelog:{version}]]" if version else f"build {plan['build']}"
        summary = f"Automated asset update - {changelog} (build {plan['build']})"
        moves = [
            (f"File:{L.title_key(m['wiki_file'])}", L.category_for(m["from"]), L.category_for(m["to"]))
            for m in plan.get("moved", [])
            if m.get("wiki_file")
        ]
        needed = {item["category"] for item in plan.get("new", []) if "png" in item}
        needed |= {item["category"] for item in plan.get("revived", [])}
        revived = {item["texture"]: item for item in plan.get("revived", [])}
        categories = plan_categories(needed, moves, *category_reader(reader)) if moves or needed else None
        if categories:
            for line in categories.review:
                review.append(f"- [ ] {line} (build {plan['build']})")
                print(f"category for review: {line}")
            for old, new in categories.renames:
                act(
                    f"rename Category:{old} -> Category:{new} (no redirect: the old name is no longer used)",
                    client and client.move_page,
                    f"Category:{old}",
                    f"Category:{new}",
                    f"Asset folder renamed in the game - {changelog} (build {plan['build']})",
                    leave_redirect=False,
                )
            for category in categories.creates:
                act(
                    f"create Category:{category}",
                    client and client.edit_page,
                    f"Category:{category}",
                    CATEGORY_PAGE,
                    f"New asset folder - {changelog} (build {plan['build']})",
                    nocreate=False,
                )
        # Name clashes: move the existing file to its "<name> (<folder>).png" name first, so the
        # uploads below (which use the new names) land on it.
        renaming, blocked, failed = rename_clashing_files(plan, ledger, client, reader, review, changelog)
        clash_names |= {L.title_key(n) for r in plan.get("renames", []) for n in (r["from"], r["to"])}
        under_files |= {L.title_key(r["redirect"]) for r in plan.get("renames", [])
                        if r.get("redirect") and (rec := ledger.textures.get(r["texture"])) and rec.rename_to}
        failures += failed
        comparable = [
            {**i, "wiki_file": renaming.get(i["texture"], i["wiki_file"])}  # dry run: the file isn't moved yet
            for i in plan["uploads"]
            if "png" in i and i["texture"] not in revived and i["texture"] not in blocked
        ]
        same, unchecked, kept_sha1 = (
            looks_unchanged(batch, comparable, reader, similar_db) if similar_db and comparable else ({}, set(), {})
        )
        if unchecked:
            failures += len(unchecked)
            print(f"{len(unchecked)} uploads not compared with the wiki (download failed); left for the next run")
        for item in plan["uploads"]:
            if "png" not in item or item["texture"] in unchecked or item["texture"] in blocked:
                continue
            if item["texture"] in same:
                print(
                    ("" if live else "[dry run] ")
                    + f"keep File:{item['wiki_file']}: looks the same as the new image ({same[item['texture']]:.1f} dB)"
                )
                if live:
                    record = ledger.textures[item["texture"]]
                    record.wiki_file = item["wiki_file"]
                    record.wiki_pixel_sha256 = item["pixel_sha256"]
                    record.wiki_sha1 = kept_sha1.get(item["texture"])  # the file that stays
                continue
            data = (batch / item["png"]).read_bytes()
            if act(
                f"upload File:{item['wiki_file']}",
                client and client.upload_file,
                item["wiki_file"],
                data,
                comment=summary,
                text=new_file_page(item["category"]),
            ):
                record = ledger.textures[item["texture"]]
                record.wiki_file = item["wiki_file"]
                record.wiki_pixel_sha256 = item["pixel_sha256"]
                record.wiki_sha1 = hashlib.sha1(data).hexdigest()  # what the wiki now stores
        new_items = [
            item for item in plan.get("new", [])
            if "png" in item and (r := ledger.textures.get(item["texture"])) is not None and L.is_pending_new(r)
        ]  # others: no image this run, or already handled (by an earlier batch or `resolve`)
        # Read-only preview of the live guard (one batched query), so the approver sees what will be held back.
        existing = set() if live or not new_items else set(file_info(reader, [i["wiki_file"] for i in new_items]))
        for item in new_items:
            record = ledger.textures[item["texture"]]
            if not live:
                taken = item["wiki_file"] in existing
                note = " (already exists on the wiki: will go to review, not overwritten)" if taken else ""
                print(f"[dry run] upload (new) File:{item['wiki_file']}{note}")
                continue
            print(f"upload (new) File:{item['wiki_file']}")
            try:
                reason = upload_new(client, ledger, item, (batch / item["png"]).read_bytes(), summary)
            except MediaWikiError as exc:
                failures += 1
                print(f"  FAILED: {exc}")
                continue
            if reason:
                print(f"  not uploaded: {reason}")
                record.review_reason = reason
                review.append(review_line(item["texture"], item["wiki_file"], plan["build"], reason))
            else:
                record.status = L.SYNCED
                record.wiki_file = item["wiki_file"]
                record.wiki_pixel_sha256 = item["pixel_sha256"]
                record.wiki_sha1 = hashlib.sha1((batch / item["png"]).read_bytes()).hexdigest()

        def mark(title: str, label: str) -> None:
            page = client.fetch_page(title)
            if page.exists:
                client.edit_page(title, mark_historical(page.text, label), summary, nocreate=True)

        for item in plan["historical"]:
            title = f"File:{item['wiki_file']}"
            act(f"mark historical {title}", mark, title, version or plan["build"])

        def recategorize(title: str, old: str, new: str) -> None:
            page = client.fetch_page(title)
            text = keep_folder_category(page.text, new)
            if page.exists and text != page.text:
                client.edit_page(title, text, f"Asset moved in the game - {changelog}", nocreate=True)

        for title, old, new in moves:
            if L.title_key(old) != L.title_key(new):
                act(f"recategorize {title}: Category:{old} -> Category:{new}", recategorize, title, old, new)

        def revive(title: str, item: dict) -> None:
            page = client.fetch_page(title)
            text = revive_file_page(page.text, item["previous_category"], item["category"])
            if page.exists and text != page.text:
                client.edit_page(title, text, f"Asset back in the game - {changelog}", nocreate=True)

        for item in revived.values():
            # A name clash in this same batch may have moved the file already: edit it where it is.
            record = ledger.textures.get(item["texture"])
            name = L.target_name(item["texture"], record) if record else item["wiki_file"]
            title = f"File:{name}"
            if act(f"restore {title}: remove the historical notice, category {item['category']}", revive, title, item):
                review.append(review_line(
                    item["texture"], name, plan["build"],
                    f"back in the game after being removed in {item.get('removed_in') or 'an earlier build'}"
                    + (f" (was `{item['previous']}`)" if item["previous"] != item["texture"] else "")
                    + "; uploaded over the historical file and its notice removed. Check it",
                ))
        for item in plan["review"] + plan.get("name_conflicts", []):
            reason = item.get("reason") or "shares its wiki file name with another synced texture"
            review.append(review_line(item["texture"], item["wiki_file"], plan["build"], reason))
        if plan.get("held_removals"):
            review.append(
                f"- [ ] {len(plan['held_removals'])} textures are missing from the scan and were NOT marked "
                f"historical (more than {plan.get('max_removals')} at once; probably moved to another pak). "
                f"See `queue/{plan['build']}/REPORT.md` in the commit that queued it (build {plan['build']})"
            )

    redirects_path = batch / "redirects.json"
    if redirects_path.exists():
        plan = json.loads(redirects_path.read_text(encoding="utf-8"))
        for name, candidates in plan.get("review", {}).items():
            options = ", ".join(f"`File:{c}`" for c in candidates)
            review.append(f"- [ ] redirect `File:{name}`: candidates {options} (set it up by hand)")
            if live:
                ledger.redirect_review[name] = candidates
        for item in plan["create"] + plan["retarget"]:
            title = f"File:{item['redirect']}"
            # What this tool last wrote may have changed since planning (a name-clash rename
            # re-points redirects), so compare with the ledger, not the plan.
            if item["redirect"] in ledger.redirects:
                item = {**item, "previous": ledger.redirects[item["redirect"]]}
            purpose = REDIRECT_PURPOSE.get(item["redirect"].split("_", 1)[0])
            summary = "Automated display-name redirect" + (f" for {purpose}" if purpose else "")
            if item.get("after_move") and not live:
                continue  # previewed with the move above
            page = reader.fetch_page(title)
            current = redirect_target(page.text)
            if item.get("after_move") and L.title_key(item["redirect"]) in under_files:
                print(f"keep {title}: the file there didn't move; left for the next run")
                continue
            if current and L.title_key(current) in clash_names:
                item = {**item, "previous": current}
            decision = redirect_action(page.exists, current, item)
            if decision == KEEP:
                print(f"keep {title}: already exists and was set up differently by an editor")
            elif decision == WRITE and not act(
                f"redirect {title} -> File:{item['target']}",
                client and client.edit_page,
                title,
                redirect_page(item["target"]),
                summary,
                nocreate=False,
            ):
                continue
            # Remember the game's target even when an editor's choice is kept, so it isn't re-planned.
            ledger.redirects[item["redirect"]] = item["target"]
    return failures


def rename_clashing_files(
    plan: dict,
    ledger: L.Ledger,
    client: MediaWikiClient | None,
    reader: MediaWikiClient,
    review: list[str],
    changelog: str,
) -> tuple[dict[str, str], set[str], int]:
    """Carry out ``plan["renames"]``: move each file to its new name without leaving a redirect,
    and point every redirect that led to the old name at the new one (user rule, 2026-12-02).

    Pages that link the old name directly would now show a red link; they are listed for
    review. Returns ({texture: current wiki name} for renames still to happen (dry run),
    {textures whose rename failed or is blocked: their uploads wait}, number of failed moves).
    An unfinished rename stays in the ledger (``rename_to``) and is planned again next run.
    """
    live = client is not None
    failed = 0
    pending: dict[str, str] = {}
    blocked: set[str] = set()
    for item in plan.get("renames", []):
        record = ledger.textures.get(item["texture"])
        if record is None or record.rename_to != item["to"]:
            continue  # already done by an earlier batch, or re-planned since
        old, new = f"File:{item['from']}", f"File:{item['to']}"
        others = ", ".join(f"`{t}`" for t in item.get("others", []))
        why = (f"to make way for the display-name redirect `File:{item['redirect']}`" if item.get("redirect")
               else f"for the name clash with {others}")
        if reader.page_exists(new):
            blocked.add(item["texture"])
            review.append(review_line(item["texture"], item["to"], plan["build"],
                                      f"can't move `{old}` here {why}: the name is taken"))
            print(f"rename {old} -> {new}: the new name is taken; left for review")
            continue
        redirects = redirects_to(reader, old)
        via_redirects: set[str] = set()
        for redirect in redirects:
            via_redirects |= image_usage(reader, redirect)
        # Pages linking a display-name redirect's title meant the redirect, which takes it back.
        direct = [] if item.get("redirect") else sorted(image_usage(reader, old) - via_redirects)
        prefix = "" if live else "[dry run] "
        folder = L.category_for(item["texture"])
        if item.get("redirect"):
            print(f"{prefix}rename {old} -> {new} (no redirect; its title belongs to a display-name redirect)")
        else:
            print(f"{prefix}rename {old} -> {new} (no redirect; name clash with {others or 'another texture'})")
        for redirect in redirects:
            print(f"{prefix}  re-point {redirect} -> {new}")
        if item.get("redirect"):
            print(f"{prefix}  then redirect File:{item['redirect']} -> File:{item.get('redirect_to') or '?'}")
        if not live:
            before = reader.fetch_page(old).text
            if redirect_target(before):
                print(f"{prefix}  its page is a redirect: make it a file page (license, Category:{folder})")
            elif keep_folder_category(before, folder) != before:
                dropped = [c for c in folder_categories(before) if L.title_key(c) != L.title_key(folder)]
                print(f"{prefix}  keep only Category:{folder}"
                      + (" (drop " + ", ".join(f"Category:{c}" for c in dropped) + ")" if dropped else ""))
        for page in direct:
            print(f"  {page} links {old} directly and will show a red link")
            review.append(f"- [ ] [[{page}]] links `{old}` directly; it is now `{new}` (build {plan['build']})")
        if not live:
            pending[item["texture"]] = item["from"]
            continue
        reason = (f"make way for the display-name redirect File:{item['redirect']}" if item.get("redirect")
                  else f"name clash with {others}")
        try:
            client.move_page(old, new, f"Asset sync: {reason} - {changelog}", leave_redirect=False)
        except MediaWikiError as exc:
            blocked.add(item["texture"])
            failed += 1
            print(f"  FAILED: {exc}")
            continue
        record.wiki_file, record.rename_to = item["to"], None
        try:  # the shared file may have been filed under both textures' folders
            page = client.fetch_page(new)
            if redirect_target(page.text):  # the file sat under a redirect's title: its text is that redirect
                client.edit_page(new, new_file_page(folder),
                                 f"Asset sync: file page for the moved file - {changelog}", nocreate=True)
                print(f"  file page: license, Category:{folder}")
            elif page.exists and (text := keep_folder_category(page.text, folder)) != page.text:
                client.edit_page(new, text, f"Asset sync: keep only its own folder's category - {changelog}",
                                 nocreate=True)
                print(f"  keep only Category:{folder}")
        except MediaWikiError as exc:
            print(f"  FAILED to fix the categories of {new}: {exc}")
            review.append(f"- [ ] `{new}`: keep only `Category:{folder}` (build {plan['build']}): {exc}")
        repointed = 0
        for redirect in redirects:
            try:
                page = client.fetch_page(redirect)
                client.edit_page(redirect, retarget_redirect(page.text, item["to"]),
                                 "Asset sync: file renamed " + ("for a display-name redirect" if item.get("redirect")
                                                                else "for a name clash"), nocreate=True)
                repointed += 1
            except MediaWikiError as exc:
                print(f"  FAILED to re-point {redirect}: {exc}")
                review.append(f"- [ ] re-point `{redirect}` to `{new}` by hand (build {plan['build']}): {exc}")
        for name, target in ledger.redirects.items():
            if L.title_key(target) == L.title_key(item["from"]):
                ledger.redirects[name] = item["to"]
        if item.get("redirect"):
            # The title is free now: the display-name redirect takes it (whichever batch moved the file).
            redirect, target = item["redirect"], item.get("redirect_to")
            for name in [n for n in ledger.redirects if L.title_key(n) == L.title_key(redirect)]:
                del ledger.redirects[name]  # if this write fails, the next Redirects run creates it
            if target:
                purpose = REDIRECT_PURPOSE.get(redirect.split("_", 1)[0])
                try:
                    client.edit_page(f"File:{redirect}", redirect_page(target),
                                     "Automated display-name redirect" + (f" for {purpose}" if purpose else ""),
                                     nocreate=False)
                    ledger.redirects[redirect] = target
                    print(f"  redirect File:{redirect} -> File:{target}")
                except MediaWikiError as exc:
                    print(f"  FAILED to write the redirect File:{redirect}: {exc}")
        review.append(review_line(
            item["texture"], item["to"], plan["build"],
            f"renamed from `{old}` {why}; {repointed} of {len(redirects)} redirects re-pointed",
        ))
    return pending, blocked, failed


def category_reader(reader: MediaWikiClient):
    """exists(category) and members(category) callables for plan_categories, cached per run."""
    found: dict[str, bool] = {}

    def exists(category: str) -> bool:
        title = f"Category:{category}"
        if title not in found:
            found[title] = reader.page_exists(title)
        return found[title]

    def members(category: str) -> set[str]:
        titles: set[str] = set()
        params = {"action": "query", "list": "categorymembers", "cmtitle": f"Category:{category}",
                  "cmlimit": "500", "cmprop": "title", "formatversion": "2"}
        while True:
            data = reader.request(params, post=False)
            titles |= {m["title"] for m in data["query"]["categorymembers"]}
            if "continue" not in data:
                return titles
            params = {**params, **data["continue"]}

    return exists, members


def looks_unchanged(
    batch: Path, uploads: list[dict], reader: MediaWikiClient, threshold: float
) -> tuple[dict[str, float], set[str], dict[str, str]]:
    """Compare each queued upload with the wiki's current file.

    Returns ({texture: PSNR} for those at or above ``threshold``, {textures that couldn't be
    compared}, {texture: the kept wiki file's SHA1}). Results are kept in ``<batch>/similarity.json`` (keyed by the wiki file's SHA1
    and the new image's pixel hash), so a dry run's downloads aren't repeated by the live run.
    """
    cache_path = batch / "similarity.json"
    cache = json.loads(cache_path.read_text(encoding="utf-8")) if cache_path.exists() else {}
    info = file_info(reader, [item["wiki_file"] for item in uploads])
    same: dict[str, float] = {}
    unchecked: set[str] = set()
    sha1s: dict[str, str] = {}
    downloaded = 0
    for n, item in enumerate(uploads, 1):
        current = info.get(item["wiki_file"])
        if current is None:
            continue  # nothing on the wiki to compare with: upload
        key = f"{current['sha1']}:{item['pixel_sha256']}"
        db = cache.get(item["wiki_file"], {}).get(key)
        if db is None:
            try:
                data = download(reader, current["url"], current["sha1"])
            except MediaWikiError as exc:
                print(f"  could not compare File:{item['wiki_file']}: {exc}")
                unchecked.add(item["texture"])
                continue
            db = round(psnr(batch / item["png"], data), 2)
            cache[item["wiki_file"]] = {key: db}
            downloaded += 1
            if downloaded % 250 == 0:
                _write_json(cache_path, cache)
                print(f"  compared {n}/{len(uploads)} uploads with the wiki")
        if db >= threshold:
            same[item["texture"]] = db
            sha1s[item["texture"]] = current["sha1"]
    if downloaded:
        _write_json(cache_path, cache)
    print(
        f"Similarity check ({threshold:g} dB): {len(same)} of {len(uploads)} changed textures look the same "
        f"as the wiki's file and are kept; {len(uploads) - len(same) - len(unchecked)} will be uploaded"
    )
    return same, unchecked, sha1s


def resolve_help(target: Target) -> str:
    flag = "" if target.name == "live" else f" --target {target.name}"
    return (
        f"Resolve a texture with `python -m assetsync resolve{flag} <texture> --upload [--as NAME.png] | --adopt"
        f" | --ignore` and commit `{target.ledger_dir}/`."
    )


def review_line(texture: str, wiki_file: str, build: str, reason: str) -> str:
    return f"- [ ] `{texture}` -> `File:{wiki_file}` (build {build}): {reason}"


# Upload warnings that mean "a human should look first". `duplicate` is handled separately.
BLOCKING_WARNINGS = {
    "exists": "`File:{}` already exists on the wiki",
    "exists-normalized": "a file with a similar name exists: `File:{}`",
    "was-deleted": "a file with this name was deleted before",
    "filewasdeleted": "a file with this name was deleted before",
    "duplicate-archive": "the same image was uploaded and deleted before as `File:{}`",
    "page-exists": "a non-file page already uses this name",
    "badfilename": "MediaWiki changed the name to `{}`",
}


def upload_new(client: MediaWikiClient, ledger: L.Ledger, item: dict, data: bytes, summary: str) -> str | None:
    """Upload a new texture only if the wiki has nothing in its way.

    Returns None when uploaded, else the reason it was left for review.
    """
    kwargs = {"comment": summary, "text": new_file_page(item["category"])}
    result = client.upload_file(item["wiki_file"], data, ignore_warnings=False, **kwargs)
    if result.get("result") == "Success":
        return None
    warnings = dict(result.get("warnings") or {})
    duplicates = warnings.pop("duplicate", None) or []
    if isinstance(duplicates, str):
        duplicates = [duplicates]
    reasons = []
    for key, value in warnings.items():
        template = BLOCKING_WARNINGS.get(key, f"MediaWiki warning `{key}`" + (": {}" if value else ""))
        reasons.append(template.format(value if isinstance(value, str) else ", ".join(map(str, value))))
    # The same pixels are already on the wiki under another name. Fine when that file is
    # another game texture (name = texture name, so both should exist); otherwise someone
    # uploaded this image by hand and should decide.
    ours = {L.title_key(L.target_name(t, r)) for t, r in ledger.textures.items() if r.status == L.SYNCED}
    foreign = [d for d in duplicates if L.title_key(d) not in ours]
    if foreign:
        reasons.append("the same image is already on the wiki as " + ", ".join(f"`File:{d}`" for d in foreign))
    if reasons:
        return "; ".join(reasons)
    client.upload_file(item["wiki_file"], data, ignore_warnings=True, **kwargs)
    return None


def render_report(plan: dict) -> str:
    lines = [
        f"# Asset update for build {plan['build']}",
        "",
        f"Changelog version: **{plan.get('version') or 'unknown'}** (confirm before approving).",
        "",
        "| | Count |",
        "|---|---|",
        f"| Unchanged | {plan['unchanged']} |",
        f"| Re-cooked, pixels identical (no upload) | {len(plan['hash_only'])} |",
        f"| **Uploads** (pixels changed) | {len(plan['uploads'])} |",
        f"| **New textures** (uploaded unless the name is taken on the wiki) | {len(plan.get('new', []))} |",
        f"| Removed from game (mark historical) | {len(plan['historical'])} |",
        f"| **Missing from the scan, held** (not marked historical) | {len(plan.get('held_removals', []))} |",
        f"| Moved in the game (same wiki file, no action) | {len(plan.get('moved', []))} |",
        f"| Back after removal (uploaded over the historical file) | {len(plan.get('revived', []))} |",
        f"| Renamed for a name clash (file moved, redirects re-pointed) | {len(plan.get('renames', []))} |",
        f"| For review (wiki name clash) | {len(plan['review']) + len(plan.get('name_conflicts', []))} |",
        f"| New assets with no image (ignored) | {len(plan.get('not_textures', []))} |",
        f"| Ignored assets re-cooked (not exported) | {plan.get('ignored_recooked', 0)} |",
        "",
    ]
    if plan.get("held_removals"):
        held = plan["held_removals"]
        folders: dict[str, int] = {}
        for item in held:
            folders[item["category"]] = folders.get(item["category"], 0) + 1
        lines += [
            "## Missing from the scan, held",
            "",
            (
                f"{len(held)} textures are missing from this build's scan, more than the "
                f"{plan.get('max_removals')} that are marked historical without asking. Usually that means "
                "they moved to a pak the Data pipeline doesn't run AssetSync on "
                "(`.github/icarus-pak-processors.yml`, rule `asset-sync`). Find their pak with "
                "`tools/pak_manifest.py` on the new build and add it to the rule."
            ),
            "",
            (
                f"If they really are gone: `python -m assetsync accept-removals --build {plan['build']}`, "
                "commit and push the ledger, then run the Data pipeline again."
            ),
            "",
            "| Folder | Missing |",
            "|---|---|",
        ]
        lines += [f"| `{folder}` | {n} |" for folder, n in sorted(folders.items())] + [""]
    sections = (("Uploads", "uploads"), ("New textures", "new"), ("Removed", "historical"),
                ("For review", "review"), ("Name conflicts (not uploaded)", "name_conflicts"))
    for title, key in sections:
        if plan.get(key):
            lines += [f"## {title}", ""]
            lines += [
                f"- `File:{i['wiki_file']}` ({i['texture']})" + (f": {i['reason']}" if i.get("reason") else "")
                for i in plan[key]
            ] + [""]
    if plan.get("renames"):
        lines += ["## Renamed for a name clash (moved without a redirect; redirects re-pointed)", ""]
        lines += [f"- `File:{r['from']}` -> `File:{r['to']}` ({r['texture']})" for r in plan["renames"]] + [""]
    if plan.get("revived"):
        lines += ["## Back after removal (uploaded over the historical file, notice removed)", ""]
        lines += [
            f"- `File:{r['wiki_file']}` ({r['texture']}), removed in {r.get('removed_in') or '?'}"
            + (f", was `{r['previous']}`" if r["previous"] != r["texture"] else "")
            for r in plan["revived"]
        ] + [""]
    if plan.get("moved"):
        lines += ["## Moved (the wiki file follows the texture)", ""]
        lines += [f"- `{m['from']}` -> `{m['to']}`" for m in plan["moved"]] + [""]
    if plan.get("not_textures"):
        lines += ["## Ignored: no image exported (materials, widgets, ...)", ""]
        lines += [f"- `{t}`" for t in plan["not_textures"]] + [""]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="assetsync", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--target", choices=sorted(TARGETS), default=default_target_name(),
                        help="Which wiki and ledger to use (default: $ASSETSYNC_TARGET, else live)")

    p = sub.add_parser("scan", parents=[common])
    p.add_argument("paks", type=Path)
    p.add_argument("--out", type=Path, required=True)
    p.set_defaults(func=cmd_scan)

    p = sub.add_parser("processor", parents=[common])
    p.set_defaults(func=cmd_processor)

    p = sub.add_parser("finalize", parents=[common])
    p.add_argument("--partials-dir", type=Path, required=True)
    p.add_argument("--build")
    p.add_argument("--version", help="Changelog version label, e.g. V3.0.26.156677")
    p.add_argument("--version-file", type=Path,
                   help="A version.json with the build's exact version (default: $ICARUS_VERSION_FILE)")
    p.set_defaults(func=cmd_finalize)

    p = sub.add_parser("redirects", parents=[common])
    p.add_argument("--data-root", type=Path, required=True, help="InGameFiles directory")
    p.add_argument("--build")
    p.set_defaults(func=cmd_redirects)

    p = sub.add_parser("publish", parents=[common])
    p.add_argument("--live", action="store_true", help="Edit the wiki (default is a dry run)")
    p.add_argument("--review-out", type=Path, help="Write the review checklist here (for a GitHub issue)")
    p.set_defaults(func=cmd_publish)

    p = sub.add_parser("accept-removals", parents=[common],
                       help=f"Confirm a build that removed more than {L.MAX_REMOVALS} textures at once")
    p.add_argument("--build", required=True, help="The Steam build id from the held REPORT.md")
    p.set_defaults(func=cmd_accept_removals)

    p = sub.add_parser("resolve", parents=[common], help="Decide what happens to a texture in review")
    p.add_argument("texture", help="e.g. Assets/2DArt/UI/Icons/MapIcons/T_Icon_Map_NPC_Farmer")
    action = p.add_mutually_exclusive_group(required=True)
    action.add_argument("--upload", action="store_true",
                        help="Upload it on the next run, overwriting any wiki file of that name")
    action.add_argument("--adopt", action="store_true",
                        help="The wiki file already is this texture; keep it and sync future changes")
    action.add_argument("--ignore", action="store_true", help="Never upload it")
    p.add_argument("--as", dest="as_name", metavar="NAME.png",
                   help="Wiki file name to use instead of the texture name (for name clashes)")
    p.set_defaults(func=cmd_resolve)

    p = sub.add_parser("audit", parents=[common], help="Check the ledger against the wiki (read-only)")
    p.add_argument("--fix", action="store_true", help="Correct the ledger (never the wiki)")
    p.add_argument("--report", type=Path, help="Write the Markdown report here")
    p.add_argument("--trust-uploads-before", metavar="DATE",
                   help="Files last uploaded before this UTC date were measured into the ledger (the one-time "
                        "reconcile); a first audit records their SHA1 without downloading them")
    p.add_argument("--max-downloads", type=int, metavar="N",
                   help="Download at most N files to compare (the rest are reported as not checked)")
    p.set_defaults(func=cmd_audit)

    p = sub.add_parser("repair", parents=[common],
                       help="Check the text of file pages and redirects (dry run unless --live)")
    p.add_argument("--live", action="store_true", help="Edit the pages that need it")
    p.add_argument("--report", type=Path, help="Write the Markdown report here")
    p.add_argument("--max-edits", type=int, default=100, metavar="N",
                   help="Refuse a live run that would edit more than N pages (default 100)")
    p.set_defaults(func=cmd_repair)

    args = parser.parse_args(argv)
    args.func(args)


if __name__ == "__main__":
    main()
