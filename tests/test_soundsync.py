import copy
import hashlib
import json
import urllib.parse
from email import message_from_bytes

import pytest

from assetsync import soundsync as S
from assetsync.wiki import MediaWikiClient, MediaWikiError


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


class Wiki(MediaWikiClient):
    """The real client; only the network is replaced, by a wiki with MediaWiki's upload rules."""

    def __init__(self, files=None, deleted=(), broken=()):
        super().__init__("https://wiki.invalid/api.php", user_agent="test", min_edit_interval_seconds=0)
        self.csrf_token = "token"
        self.files = dict(files or {})
        self.deleted, self.broken = set(deleted), set(broken)
        self.uploads, self.pages = [], {}

    def wait_for_read_slot(self):
        pass

    def _request_json(self, request):
        if request.get_method() == "GET":
            return self._query(dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(request.full_url).query)))
        kind = request.get_header("Content-type") or ""
        if not kind.startswith("multipart"):
            edit = dict(urllib.parse.parse_qsl(request.data.decode()))
            assert edit["action"] == "edit"
            self.pages[edit["title"]] = edit["text"]
            return {"edit": {"result": "Success"}}
        body = message_from_bytes(b"Content-Type: " + kind.encode() + b"\r\n\r\n" + request.data)
        parts = {p.get_param("name", header="content-disposition"): p.get_payload(decode=True)
                 for p in body.get_payload()}
        name = parts["filename"].decode()
        if name in self.broken:
            raise MediaWikiError("no answer")
        # A yes/no parameter counts as yes when it is sent at all, also as "0".
        if "ignorewarnings" not in parts:
            if name in self.files:
                return {"upload": {"result": "Warning", "warnings": {"exists": name}}}
            if name in self.deleted:
                return {"upload": {"result": "Warning", "warnings": {"was-deleted": name}}}
        self.files[name] = parts["file"]
        self.uploads.append((name, parts["comment"].decode(), parts["text"].decode()))
        return {"upload": {"result": "Success"}}

    def _query(self, params):
        pages = []
        for title in params["titles"].split("|"):
            page = {"title": title.replace("_", " ")}
            data = self.files.get(title.removeprefix("File:"))
            if data is not None:
                page["imageinfo"] = [{"sha1": sha1(data), "url": "u"}]
            elif title in self.pages:
                page["revisions"] = [{"slots": {"main": {"content": self.pages[title]}}}]
            else:
                page["missing"] = True
            pages.append(page)
        moved = [{"from": t, "to": t.replace("_", " ")} for t in params["titles"].split("|") if "_" in t]
        return {"query": {"normalized": moved, "pages": pages}}


@pytest.fixture
def queue(tmp_path):
    return tmp_path / "queue-sounds"


def queued(queue):
    return sorted(p.name for p in queue.glob("*")) if queue.exists() else []


def publish(ledger, queue, wiki, live=True, save=lambda: None):
    review = []
    failures = S.publish(ledger, queue, wiki, live=live, review=review, save=save)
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


def test_a_file_uploaded_during_the_run_is_not_replaced(tmp_path, queue):
    class Busy(Wiki):
        def _query(self, params):
            answer = super()._query(params)
            self.files.setdefault("WOLF.ogg", b"an editor was faster")
            return answer

    ledger, wiki = {}, Busy()
    S.queue_sounds(ledger, rendered(tmp_path, WOLF="w1"), queue, "1", None)
    failures, review = publish(ledger, queue, wiki)
    assert failures == 0 and "exists" in review[0]
    assert wiki.files["WOLF.ogg"] == b"an editor was faster"


def test_names_with_underscores_are_found_on_the_wiki(tmp_path, queue):
    ledger, wiki = {}, Wiki({"UI_WOLF.ogg": b"someone's"})
    S.queue_sounds(ledger, rendered(tmp_path, UI_WOLF="w1"), queue, "1", None)
    assert "someone else" in publish(ledger, queue, wiki)[1][0]


def test_a_missing_queue_file_blocks_only_its_own_sound(tmp_path, queue, capsys):
    ledger, wiki = {}, Wiki()
    folder = rendered(tmp_path, WOLF="w1", BEAR="b1")
    S.queue_sounds(ledger, folder, queue, "1", None)
    (queue / "WOLF.ogg").unlink()
    assert publish(ledger, queue, wiki, live=False) == (0, [])
    assert "WOLF" in capsys.readouterr().out
    assert publish(ledger, queue, wiki) == (1, [])
    assert list(wiki.files) == ["BEAR.ogg"]
    S.queue_sounds(ledger, folder, queue, "1", None)  # the next pipeline run brings it back
    assert publish(ledger, queue, wiki) == (0, [])
    assert "WOLF.ogg" in wiki.files


def test_the_ledger_is_saved_before_the_queue_file_goes(tmp_path, queue):
    ledger, seen = {}, []
    S.queue_sounds(ledger, rendered(tmp_path, WOLF="w1", BEAR="b1"), queue, "1", None)
    publish(ledger, queue, Wiki(), save=lambda: seen.append(
        [(n, ledger[n].wiki_fingerprint is not None, (queue / f"{n}.ogg").exists()) for n in sorted(ledger)]))
    assert seen == [[("BEAR", True, True), ("WOLF", False, True)], [("BEAR", True, False), ("WOLF", True, True)]]


# --- merge: main moved on while a publish was running ----------------------------------------

def test_merge_keeps_the_uploads_and_the_newer_queue(tmp_path, queue):
    before, wiki = {}, Wiki()
    S.queue_sounds(before, rendered(tmp_path, WOLF="w1", BEAR="b1", CAT="c1"), queue, "1", None)
    main, main_queue = copy.deepcopy(before), tmp_path / "main-queue"
    after = copy.deepcopy(before)
    publish(after, queue, wiki)
    # Meanwhile on main: Wolf changed again, Elk is new, Cat left the game.
    S.queue_sounds(main, rendered(tmp_path, WOLF="w2", BEAR="b1", ELK="e1"), main_queue, "2", None)
    (main_queue / "BEAR.ogg").write_bytes(b"ogg b1")

    S.merge(main, before, after, main_queue)
    assert queued(main_queue) == ["ELK.ogg", "WOLF.ogg"]
    assert main["CAT"].removed_in == "2" and main["CAT"].wiki_fingerprint == "c1"
    assert publish(main, main_queue, wiki) == (0, [])  # Wolf isn't mistaken for someone else's file
    assert wiki.files["WOLF.ogg"] == b"ogg w2" and wiki.files["ELK.ogg"] == b"ogg e1"


def test_merge_keeps_review_reasons_but_not_over_a_decision_made_meanwhile(tmp_path, queue):
    before = {}
    S.queue_sounds(before, rendered(tmp_path, WOLF="w1", BEAR="b1"), queue, "1", None)
    main, after = copy.deepcopy(before), copy.deepcopy(before)
    publish(after, queue, Wiki({"WOLF.ogg": b"x", "BEAR.ogg": b"y"}))
    main["BEAR"].decision = "ignore"
    S.merge(main, before, after, queue)
    assert "someone else" in main["WOLF"].review_reason
    assert (main["BEAR"].decision, main["BEAR"].review_reason) == ("ignore", None)


def test_merge_leaves_untouched_sounds_as_they_are_on_main(tmp_path, queue):
    before = {}
    S.queue_sounds(before, rendered(tmp_path, WOLF="w1"), queue, "1", None)
    main = copy.deepcopy(before)
    main["WOLF"].wiki_fingerprint = "w1"
    S.merge(main, before, copy.deepcopy(before), queue)
    assert main["WOLF"].wiki_fingerprint == "w1"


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


def test_resolve_upload_is_refused_when_there_is_nothing_to_upload(tmp_path, queue):
    ledger, wiki = published(tmp_path, queue, WOLF="w1")
    with pytest.raises(S.SoundSyncError, match="nothing to upload"):
        S.resolve(ledger, "WOLF", "upload", queue, wiki)
    assert ledger["WOLF"].decision == ""


def test_an_ignored_sound_can_be_uploaded_after_all(tmp_path, queue):
    ledger, wiki = in_review(tmp_path, queue)
    S.resolve(ledger, "WOLF", "ignore", queue, wiki)
    S.resolve(ledger, "WOLF", "upload", queue, wiki)
    S.queue_sounds(ledger, rendered(tmp_path, WOLF="w1"), queue, "2", None)
    assert publish(ledger, queue, wiki) == (0, [])
    assert wiki.files["WOLF.ogg"] == b"ogg w1"


def test_resolve_refuses_an_unknown_sound(queue):
    with pytest.raises(S.SoundSyncError, match="COW"):
        S.resolve({}, "COW", "ignore", queue, Wiki())


def test_ledger_survives_saving(tmp_path, queue):
    ledger, _ = published(tmp_path, queue, WOLF="w1", BEAR="b1")
    S.save(ledger, tmp_path / "ledger" / "sounds.json")
    assert S.load(tmp_path / "ledger" / "sounds.json") == ledger
    assert S.load(tmp_path / "none.json") == {}
