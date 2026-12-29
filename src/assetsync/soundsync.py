"""Creature sounds: decide which rendered sounds the wiki needs, and upload them.

    python -m assetsync.soundsync queue --rendered DIR --build ID [--version V3.0.26.156677]
    python -m assetsync.soundsync publish [--live] [--review-out FILE]
    python -m assetsync.soundsync resolve NAME --upload | --adopt | --ignore
    python -m assetsync.soundsync merge --before FILE --after FILE   [CI, after publish]

`queue` takes the folder that sounds.py made. ``ledger/sounds.json`` holds each sound's fingerprint
in the game and on the wiki; where they differ, the OGG waits in ``queue-sounds/``. There is one
file per sound, so a newer version replaces one still waiting for approval. Kept apart from the
pictures' ledger and queue, so neither waits for the other. Live wiki only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path

from .filepage import new_file_page
from .targets import TARGETS
from .wiki import MediaWikiClient, MediaWikiError
from .wikifiles import file_info

REPO_ROOT = Path(os.environ.get("ICARUS_CONSUMER_REPO_DIR") or Path.cwd())
CATEGORY = "Creature sounds"
CATEGORY_TEXT = "[[Category:Media]]"
LIST = "sounds.json"  # written by sounds.py, which needs numpy; so not imported from there


class SoundSyncError(RuntimeError):
    pass


@dataclass
class SoundRecord:
    fingerprint: str  # of the sound in the game
    build: str  # the game build that brought this fingerprint
    version: str | None = None
    wiki_fingerprint: str | None = None  # of the sound last uploaded
    wiki_sha1: str | None = None  # of the file last uploaded or adopted
    removed_in: str | None = None  # gone from the game; the wiki keeps the file
    review_reason: str | None = None  # why a person has to decide
    decision: str = ""  # "upload" (over whatever is there, once) or "ignore"

    @property
    def waiting(self) -> bool:
        """The wiki doesn't have this sound yet, and should."""
        return not self.removed_in and self.decision != "ignore" and self.fingerprint != self.wiki_fingerprint


Ledger = dict[str, SoundRecord]


def load(path: Path) -> Ledger:
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    return {name: SoundRecord(**record) for name, record in data.items()}


def dump(ledger: Ledger) -> dict:
    return {n: {k: v for k, v in asdict(r).items() if v not in (None, "")} for n, r in sorted(ledger.items())}


def save(ledger: Ledger, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(dump(ledger), indent=1) + "\n", encoding="utf-8", newline="\n")


def queue_sounds(ledger: Ledger, rendered: Path, queue: Path, build: str, version: str | None) -> None:
    """Record what the game has now, and queue the sounds that are new or changed."""
    sounds = json.loads((rendered / LIST).read_text(encoding="utf-8"))
    for name in sounds:
        if not (rendered / f"{name}.ogg").is_file():
            raise SoundSyncError(f"{name}.ogg is in the list but not in the folder")
    known = [name for name, record in ledger.items() if not record.removed_in]
    found = sum(name in sounds for name in known)
    if found * 2 < len(known):
        raise SoundSyncError(f"only {found} of {len(known)} known sounds were found; nothing was changed")

    queue.mkdir(parents=True, exist_ok=True)
    for name, sound in sorted(sounds.items()):
        record = ledger.get(name)
        changed = record is None or record.fingerprint != sound["fingerprint"]
        if record is None:
            record = ledger[name] = SoundRecord(sound["fingerprint"], build, version)
        elif changed:
            record.fingerprint, record.build, record.version = sound["fingerprint"], build, version
        record.removed_in = None
        waiting = queue / f"{name}.ogg"
        # The encoder never writes the same bytes twice, so an unchanged file is left alone.
        if record.waiting and (changed or not waiting.exists()):
            shutil.copyfile(rendered / f"{name}.ogg", waiting)
            print(f"queued {name} ({'changed' if record.wiki_fingerprint else 'new'})")
    for name in known:
        if name not in sounds:
            ledger[name].removed_in = build
            print(f"no longer in the game: {name} (its file stays on the wiki)")
    _drop_finished(ledger, queue)


def _drop_finished(ledger: Ledger, queue: Path) -> None:
    for name, record in ledger.items():
        if not record.waiting:
            (queue / f"{name}.ogg").unlink(missing_ok=True)


def _summary(record: SoundRecord) -> str:
    source = f"[[Changelog:{record.version}]] (build {record.build})" if record.version else f"build {record.build}"
    return f"Automated asset update - {source}"


def _upload(client: MediaWikiClient, name: str, record: SoundRecord, data: bytes, *, replace: bool) -> str | None:
    """Upload one sound. Returns None when done, else MediaWiki's reason for not taking it."""
    result = client.upload_file(
        f"{name}.ogg", data, ignore_warnings=replace, comment=_summary(record), text=new_file_page(CATEGORY)
    )
    if result.get("result") == "Success":
        return None
    warnings = result.get("warnings") or {"result": result.get("result")}
    return "MediaWiki warned: " + ", ".join(f"{key} ({value})" for key, value in warnings.items())


def publish(
    ledger: Ledger,
    queue: Path,
    client: MediaWikiClient,
    *,
    live: bool,
    review: list[str],
    save: Callable[[], None],
) -> int:
    """Upload the waiting sounds. Returns how many failed; those are tried again by the next run.

    ``save`` stores the ledger. It is called after each sound, before its queue file is deleted,
    so a run that is cut off never forgets an upload.
    """
    names = [n for n, r in sorted(ledger.items()) if r.waiting and not r.review_reason]
    if not names:
        print("No sounds to upload.")
        return 0
    failures = 0
    for name in [n for n in names if not (queue / f"{n}.ogg").is_file()]:
        failures += live
        names.remove(name)
        print(f"SKIPPED {name}: not in the queue folder; the next `queue` run adds it again")
    on_wiki = file_info(client, [f"{n}.ogg" for n in names])
    if live and not client.page_exists(f"Category:{CATEGORY}"):
        client.edit_page(f"Category:{CATEGORY}", CATEGORY_TEXT, "Automated asset update", nocreate=False)

    for name in names:
        record, path = ledger[name], queue / f"{name}.ogg"
        data = path.read_bytes()
        sha1 = hashlib.sha1(data).hexdigest()
        current = on_wiki.get(f"{name}.ogg", {}).get("sha1")
        ours = current is not None and current == record.wiki_sha1
        # Uploaded by a run that stopped before it could save the ledger.
        done = current == sha1
        blocked = current is not None and not (ours or done) and record.decision != "upload"
        reason = "someone else's file has this name" if blocked else None
        action = "review" if blocked else "already there" if done else f"upload ({'changed' if current else 'new'})"
        print(f"{'' if live else '[dry run] '}{action} File:{name}.ogg" + (f": {reason}" if reason else ""))
        if not live:
            continue
        if not (blocked or done):
            try:
                reason = _upload(client, name, record, data, replace=ours or record.decision == "upload")
            except MediaWikiError as exc:
                failures += 1
                print(f"  FAILED: {exc}")
                continue
        if reason:
            print(f"  not uploaded: {reason}")
            record.review_reason = reason
            review.append(f"- [ ] `{name}` -> `File:{name}.ogg` (build {record.build}): {reason}")
            save()
            continue
        record.wiki_fingerprint, record.wiki_sha1, record.decision = record.fingerprint, sha1, ""
        save()
        path.unlink()
    return failures


def merge(ledger: Ledger, before: Ledger, after: Ledger, queue: Path) -> None:
    """Add what a publish run did (``before`` -> ``after``) to the ledger as main has it now.

    main can have moved on during the run: sounds queued, removed or changed again. Merging the
    file as text would conflict then, and the uploads would be forgotten.
    """
    for name, result in after.items():
        record = ledger.get(name)
        if record is None or result == before.get(name):
            continue
        if result.review_reason:
            if not record.decision:
                record.review_reason = result.review_reason
            continue
        record.wiki_fingerprint, record.wiki_sha1 = result.wiki_fingerprint, result.wiki_sha1
        record.review_reason = None
        if record.decision == "upload":
            record.decision = ""
    _drop_finished(ledger, queue)


def resolve(ledger: Ledger, name: str, decision: str, queue: Path, client: MediaWikiClient) -> None:
    record = ledger.get(name)
    if record is None:
        raise SoundSyncError(f"unknown sound: {name}")
    if decision == "adopt":
        current = file_info(client, [f"{name}.ogg"]).get(f"{name}.ogg")
        if not current:
            raise SoundSyncError(f"File:{name}.ogg is not on the wiki")
        record.wiki_fingerprint, record.wiki_sha1, record.decision = record.fingerprint, current["sha1"], ""
    else:
        # Kept until it is used, so it must not wait for some future version of the sound.
        if decision == "upload" and (record.removed_in or record.fingerprint == record.wiki_fingerprint):
            raise SoundSyncError(f"{name}: nothing to upload")
        record.decision = decision
        if decision == "upload" and not (queue / f"{name}.ogg").is_file():
            print(f"{name} isn't in the queue folder; the next `queue` run adds it")
    record.review_reason = None
    _drop_finished(ledger, queue)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Keep the wiki's creature sounds in step with the game.")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("queue", help="Compare rendered sounds with the ledger and queue the new ones")
    p.add_argument("--rendered", type=Path, required=True, help="the folder sounds.py made")
    p.add_argument("--build", required=True, help="Steam build id")
    p.add_argument("--version", help="Changelog version label, e.g. V3.0.26.156677")
    p = sub.add_parser("publish", help="Upload what is queued (dry run unless --live)")
    p.add_argument("--live", action="store_true", help="Edit the wiki")
    p.add_argument("--review-out", type=Path, help="Write the review checklist here (for a GitHub issue)")
    p = sub.add_parser("resolve", help="Decide what happens to a sound in review")
    p.add_argument("name", help="e.g. UI_BESTIARY_CRE_WOLF")
    action = p.add_mutually_exclusive_group(required=True)
    action.add_argument("--upload", dest="decision", action="store_const", const="upload",
                        help="Upload the game's sound over the wiki's file")
    action.add_argument("--adopt", dest="decision", action="store_const", const="adopt",
                        help="Keep the wiki's file until the sound changes in the game")
    action.add_argument("--ignore", dest="decision", action="store_const", const="ignore", help="Never upload it")
    p = sub.add_parser("merge", help="Add a publish run's results to a newer ledger")
    p.add_argument("--before", type=Path, required=True, help="sounds.json as the run found it")
    p.add_argument("--after", type=Path, required=True, help="sounds.json as the run left it")
    args = parser.parse_args(argv)

    target = TARGETS["live"]
    path, queue = target.ledger(REPO_ROOT) / "sounds.json", REPO_ROOT / "queue-sounds"
    ledger = load(path)
    failures, review = 0, []
    try:
        if args.command == "queue":
            queue_sounds(ledger, args.rendered, queue, args.build, args.version)
        elif args.command == "resolve":
            resolve(ledger, args.name, args.decision, queue, target.client(login=False))
        elif args.command == "merge":
            merge(ledger, load(args.before), load(args.after), queue)
        else:
            failures = publish(ledger, queue, target.client(login=args.live), live=args.live, review=review,
                               save=lambda: save(ledger, path))
            if review and args.review_out:
                args.review_out.write_text("\n".join(review) + "\n", encoding="utf-8")
    except (SoundSyncError, MediaWikiError) as exc:
        sys.exit(str(exc))
    if args.command != "publish":
        save(ledger, path)
    if failures:
        sys.exit(f"{failures} uploads failed; they stay queued for the next run.")


if __name__ == "__main__":
    main()
