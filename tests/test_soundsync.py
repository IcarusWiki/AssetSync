import hashlib
import json

import pytest

from assetsync import soundsync as S
from assetsync.wiki import MediaWikiError


def sha1(data: bytes) -> str:
    return hashlib.sha1(data).hexdigest()


def rendered(tmp_path, **sounds):
    """A folder as `assetsync.sounds` leaves it: one OGG per sound and the list."""
    folder = tmp_path / f"rendered{len(list(tmp_path.iterdir()))}"
    folder.mkdir()
    for name, fingerprint in sounds.items():
        (folder / f"{name}.ogg").write_bytes(f"ogg {fingerprint}".encode())
    (folder / "sounds.json").write_text(json.dumps({n: {"fingerprint": f} for n, f in sounds.items()}))
    return folder


class Wiki:
    """Files on a made-up wiki, with MediaWiki's upload rules."""

    def __init__(self, files=None, deleted=(), broken=()):
        self.files = dict(files or {})
        self.deleted, self.broken = set(deleted), set(broken)
        self.uploads, self.pages = [], {}

    def request(self, params, *, post):
        pages = []
        for title in params["titles"].split("|"):
            data = self.files.get(title.removeprefix("File:"))
            pages.append({"title": title, "missing": True} if data is None
                         else {"title": title, "imageinfo": [{"sha1": sha1(data), "url": "u"}]})
        return {"query": {"pages": pages}}

    def upload_file(self, name, data, *, ignore_warnings, comment, text):
        if name in self.broken:
            raise MediaWikiError("no answer")
        if not ignore_warnings and name in self.files:
            return {"result": "Warning", "warnings": {"exists": name}}
        if not ignore_warnings and name in self.deleted:
            return {"result": "Warning", "warnings": {"was-deleted": name}}
        self.files[name] = data
        self.uploads.append((name, comment, text))
        return {"result": "Success"}

    def page_exists(self, title):
        return title in self.pages

    def edit_page(self, title, text, summary, **kwargs):
        self.pages[title] = text


@pytest.fixture
def queue(tmp_path):
    return tmp_path / "queue-sounds"


def queued(queue):
    return sorted(p.name for p in queue.glob("*")) if queue.exists() else []


def publish(ledger, queue, wiki, live=True):
    review = []
    failures = S.publish(ledger, queue, wiki, live=live, review=review)
    return failures, review


def published(tmp_path, queue, **sounds):
    """Ledger and wiki after these sounds have been uploaded."""
    ledger, wiki = {}, Wiki()
    S.queue_sounds(ledger, rendered(tmp_path, **sounds), queue, "1", "V1")
    assert publish(ledger, queue, wiki) == (0, [])
    wiki.uploads.clear()
    return ledger, wiki


# --- queue ---------------------------------------------------------------------------------

def test_new_sounds_are_queued(tmp_path, queue):
    ledger = {}
    S.queue_sounds(ledger, rendered(tmp_path, WOLF="w1", BEAR="b1"), queue, "1", "V1")
    assert queued(queue) == ["BEAR.ogg", "WOLF.ogg"]
    assert (ledger["WOLF"].fingerprint, ledger["WOLF"].wiki_fingerprint, ledger["WOLF"].build) == ("w1", None, "1")


def test_only_a_changed_sound_is_queued_again(tmp_path, queue):
    ledger, _ = published(tmp_path, queue, WOLF="w1", BEAR="b1")
    S.queue_sounds(ledger, rendered(tmp_path, WOLF="w2", BEAR="b1"), queue, "2", "V2")
    assert queued(queue) == ["WOLF.ogg"]
    assert (ledger["WOLF"].build, ledger["BEAR"].build) == ("2", "1")


def test_a_waiting_file_is_not_rewritten_when_nothing_changed(tmp_path, queue):
    ledger = {}
    S.queue_sounds(ledger, rendered(tmp_path, WOLF="w1"), queue, "1", None)
    (queue / "WOLF.ogg").write_bytes(b"first encoding")
    S.queue_sounds(ledger, rendered(tmp_path, WOLF="w1"), queue, "2", None)
    assert (queue / "WOLF.ogg").read_bytes() == b"first encoding"


def test_a_newer_version_replaces_the_waiting_one(tmp_path, queue):
    ledger = {}
    S.queue_sounds(ledger, rendered(tmp_path, WOLF="w1"), queue, "1", None)
    S.queue_sounds(ledger, rendered(tmp_path, WOLF="w2"), queue, "2", None)
    assert (queue / "WOLF.ogg").read_bytes() == b"ogg w2"


def test_a_change_that_is_undone_before_upload_leaves_the_queue(tmp_path, queue):
    ledger, _ = published(tmp_path, queue, WOLF="w1")
    S.queue_sounds(ledger, rendered(tmp_path, WOLF="w2"), queue, "2", None)
    S.queue_sounds(ledger, rendered(tmp_path, WOLF="w1"), queue, "3", None)
    assert queued(queue) == []


def test_a_sound_gone_from_the_game_stays_on_the_wiki_and_can_come_back(tmp_path, queue):
    ledger, wiki = published(tmp_path, queue, WOLF="w1", BEAR="b1")
    S.queue_sounds(ledger, rendered(tmp_path, BEAR="b1"), queue, "2", None)
    assert ledger["WOLF"].removed_in == "2"
    assert publish(ledger, queue, wiki) == (0, [])
    assert "WOLF.ogg" in wiki.files and wiki.uploads == []
    S.queue_sounds(ledger, rendered(tmp_path, WOLF="w1", BEAR="b1"), queue, "3", None)
    assert ledger["WOLF"].removed_in is None and queued(queue) == []


def test_a_waiting_sound_gone_from_the_game_leaves_the_queue(tmp_path, queue):
    ledger = {}
    S.queue_sounds(ledger, rendered(tmp_path, WOLF="w1", BEAR="b1"), queue, "1", None)
    S.queue_sounds(ledger, rendered(tmp_path, BEAR="b1"), queue, "2", None)
    assert queued(queue) == ["BEAR.ogg"]


def test_queue_stops_when_most_known_sounds_are_missing(tmp_path, queue):
    ledger, _ = published(tmp_path, queue, A="1", B="1", C="1")
    before = json.dumps(S.dump(ledger))
    with pytest.raises(S.SoundSyncError, match="1 of 3"):
        S.queue_sounds(ledger, rendered(tmp_path, A="2"), queue, "2", None)
    assert json.dumps(S.dump(ledger)) == before and queued(queue) == []


def test_queue_stops_when_a_listed_file_is_missing(tmp_path, queue):
    folder = rendered(tmp_path, WOLF="w1")
    (folder / "WOLF.ogg").unlink()
    ledger = {}
    with pytest.raises(S.SoundSyncError, match="WOLF"):
        S.queue_sounds(ledger, folder, queue, "1", None)
    assert ledger == {}


# --- publish -------------------------------------------------------------------------------

def test_dry_run_changes_nothing(tmp_path, queue, capsys):
    ledger, wiki = {}, Wiki({"BEAR.ogg": b"someone's"})
    S.queue_sounds(ledger, rendered(tmp_path, WOLF="w1", BEAR="b1"), queue, "1", None)
    before = S.dump(ledger)
    assert publish(ledger, queue, wiki, live=False) == (0, [])
    assert S.dump(ledger) == before and wiki.uploads == [] and wiki.pages == {}
    assert queued(queue) == ["BEAR.ogg", "WOLF.ogg"]
    out = capsys.readouterr().out
    assert "[dry run] upload (new) File:WOLF.ogg" in out
    assert "[dry run] review File:BEAR.ogg" in out


def test_publish_uploads_new_sounds_with_licence_category_and_version(tmp_path, queue):
    ledger, wiki = {}, Wiki()
    S.queue_sounds(ledger, rendered(tmp_path, WOLF="w1"), queue, "77", "V3.0.1.2")
    assert publish(ledger, queue, wiki) == (0, [])
    [(name, comment, text)] = wiki.uploads
    assert name == "WOLF.ogg"
    assert "[[Changelog:V3.0.1.2]]" in comment and "77" in comment
    assert "{{License|game}}" in text and "[[Category:Creature sounds]]" in text
    assert wiki.pages == {"Category:Creature sounds": "[[Category:Media]]"}
    assert queued(queue) == []
    assert (ledger["WOLF"].wiki_fingerprint, ledger["WOLF"].wiki_sha1) == ("w1", sha1(b"ogg w1"))


def test_publish_replaces_its_own_older_file(tmp_path, queue):
    ledger, wiki = published(tmp_path, queue, WOLF="w1")
    S.queue_sounds(ledger, rendered(tmp_path, WOLF="w2"), queue, "2", None)
    assert publish(ledger, queue, wiki) == (0, [])
    assert wiki.files["WOLF.ogg"] == b"ogg w2"


def test_publish_never_replaces_someone_elses_file(tmp_path, queue):
    ledger, wiki = published(tmp_path, queue, WOLF="w1")
    wiki.files["WOLF.ogg"] = b"an editor's version"
    S.queue_sounds(ledger, rendered(tmp_path, WOLF="w2"), queue, "2", None)
    failures, review = publish(ledger, queue, wiki)
    assert failures == 0 and len(review) == 1 and "WOLF" in review[0]
    assert wiki.files["WOLF.ogg"] == b"an editor's version"
    assert queued(queue) == ["WOLF.ogg"]  # kept for `resolve --upload`
    assert publish(ledger, queue, wiki) == (0, [])  # reported once only


def test_publish_asks_before_restoring_a_deleted_file(tmp_path, queue):
    ledger, wiki = {}, Wiki(deleted=["WOLF.ogg"])
    S.queue_sounds(ledger, rendered(tmp_path, WOLF="w1"), queue, "1", None)
    failures, review = publish(ledger, queue, wiki)
    assert failures == 0 and "was-deleted" in review[0] and wiki.uploads == []


def test_an_upload_that_was_not_recorded_is_recognised(tmp_path, queue):
    ledger, wiki = {}, Wiki({"WOLF.ogg": b"ogg w1"})
    S.queue_sounds(ledger, rendered(tmp_path, WOLF="w1"), queue, "1", None)
    assert publish(ledger, queue, wiki) == (0, [])
    assert wiki.uploads == [] and ledger["WOLF"].wiki_fingerprint == "w1" and queued(queue) == []


def test_one_failed_upload_stays_queued_and_the_others_go_on(tmp_path, queue):
    ledger, wiki = {}, Wiki(broken=["BEAR.ogg"])
    S.queue_sounds(ledger, rendered(tmp_path, WOLF="w1", BEAR="b1"), queue, "1", None)
    assert publish(ledger, queue, wiki) == (1, [])
    assert queued(queue) == ["BEAR.ogg"] and ledger["BEAR"].wiki_fingerprint is None
    wiki.broken.clear()
    assert publish(ledger, queue, wiki) == (0, [])
    assert queued(queue) == []


# --- resolve -------------------------------------------------------------------------------

def in_review(tmp_path, queue):
    ledger, wiki = {}, Wiki({"WOLF.ogg": b"someone's"})
    S.queue_sounds(ledger, rendered(tmp_path, WOLF="w1"), queue, "1", None)
    publish(ledger, queue, wiki)
    return ledger, wiki


def test_resolve_adopt_keeps_the_wikis_file_and_later_changes_replace_it(tmp_path, queue):
    ledger, wiki = in_review(tmp_path, queue)
    S.resolve(ledger, "WOLF", "adopt", queue, wiki)
    assert queued(queue) == [] and wiki.files["WOLF.ogg"] == b"someone's"
    S.queue_sounds(ledger, rendered(tmp_path, WOLF="w2"), queue, "2", None)
    assert publish(ledger, queue, wiki) == (0, [])
    assert wiki.files["WOLF.ogg"] == b"ogg w2"


def test_resolve_adopt_needs_a_file_on_the_wiki(tmp_path, queue):
    ledger = {}
    S.queue_sounds(ledger, rendered(tmp_path, WOLF="w1"), queue, "1", None)
    with pytest.raises(S.SoundSyncError, match="not on the wiki"):
        S.resolve(ledger, "WOLF", "adopt", queue, Wiki())


def test_resolve_upload_replaces_the_file_once(tmp_path, queue):
    ledger, wiki = in_review(tmp_path, queue)
    S.resolve(ledger, "WOLF", "upload", queue, wiki)
    assert publish(ledger, queue, wiki) == (0, [])
    assert wiki.files["WOLF.ogg"] == b"ogg w1" and ledger["WOLF"].decision == ""


def test_resolve_ignore_never_uploads(tmp_path, queue):
    ledger, wiki = in_review(tmp_path, queue)
    S.resolve(ledger, "WOLF", "ignore", queue, wiki)
    S.queue_sounds(ledger, rendered(tmp_path, WOLF="w2"), queue, "2", None)
    assert queued(queue) == [] and publish(ledger, queue, wiki) == (0, [])
    assert wiki.files["WOLF.ogg"] == b"someone's"


def test_resolve_refuses_an_unknown_sound(queue):
    with pytest.raises(S.SoundSyncError, match="COW"):
        S.resolve({}, "COW", "ignore", queue, Wiki())


def test_ledger_survives_saving(tmp_path, queue):
    ledger, _ = published(tmp_path, queue, WOLF="w1", BEAR="b1")
    S.save(ledger, tmp_path / "ledger" / "sounds.json")
    assert S.load(tmp_path / "ledger" / "sounds.json") == ledger
    assert S.load(tmp_path / "none.json") == {}
