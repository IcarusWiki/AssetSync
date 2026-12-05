"""Page repair: the page rules (with real pages from icarus.wiki.gg, 2026-12-05) and the run."""

from __future__ import annotations

import pytest

from assetsync import ledger as L
from assetsync import repair as R
from assetsync.filepage import repair_file_page, repair_redirect_page
from assetsync.wiki import MediaWikiError

UI = "Assets/2DArt/UI"
STANDARD = "== Licensing ==\n{{License|game}}\n\n[[Category:Assets/2DArt/UI/Icons]]"


# --- page rules --------------------------------------------------------------------------

def test_a_page_that_is_already_right_is_left_alone():
    assert repair_file_page(STANDARD, f"{UI}/Icons") == (STANDARD, [])
    redirect = "#REDIRECT [[File:T_X.png]]\n[[Category:Image Redirects]]"
    assert repair_redirect_page(redirect) == (redirect, [])


def test_extra_folder_category_is_dropped():
    page = ("== Licensing == \n{{License|game}}\n\n[[Category:Assets/2DArt/UI/Icons]]\n\n"
            "[[Category:Assets/2DArt/UI/Icons/ArmorAttachments]]")
    text, reasons = repair_file_page(page, f"{UI}/Icons")
    assert reasons == ["folder category"]
    assert text == "== Licensing == \n{{License|game}}\n\n[[Category:Assets/2DArt/UI/Icons]]"


def test_missing_license_and_folder_on_a_hand_renamed_page():
    text, reasons = repair_file_page("\n[[Category:Files without License template]]",
                                     f"{UI}/FieldGuide/Creatures/Swamp")
    assert reasons == ["license added", "folder category"]
    assert text == "== Licensing ==\n{{License|game}}\n\n[[Category:Assets/2DArt/UI/FieldGuide/Creatures/Swamp]]"


def test_summary_is_kept_and_the_folder_added_in_the_standard_layout():
    page = "== Summary ==\nIcon for status effect \"Fresh Air\"\n== Licensing ==\n{{License|game}}"
    text, reasons = repair_file_page(page, f"{UI}/Icons/Weather")
    assert reasons == ["folder category"]
    assert text == page + "\n\n[[Category:Assets/2DArt/UI/Icons/Weather]]"


def test_license_goes_after_the_body_and_before_the_categories():
    page = "== Summary ==\nA crop.\n\n[[Category:Mission Select Images]]\n[[Category:Assets/2DArt/UI/Icons|Key]]"
    text, reasons = repair_file_page(page, f"{UI}/Icons")
    assert reasons == ["license added"]
    assert text == ("== Summary ==\nA crop.\n== Licensing ==\n{{License|game}}\n\n"
                    "[[Category:Mission Select Images]]\n[[Category:Assets/2DArt/UI/Icons|Key]]")


def test_current_file_loses_its_historical_notice_and_moves_folder():
    page = ("{{Historical content|Removed in [[Changelog:V3.0.35.159586]]}}\n== Licensing == \n{{License|game}}\n\n"
            "[[Category:Assets/2DArt/UI/Items/Item_Icons/Voxels]]")
    text, reasons = repair_file_page(page, f"{UI}/Items/Item_Icons/Resources")
    assert reasons == ["historical notice removed", "folder category"]
    assert text == ("== Licensing == \n{{License|game}}\n\n"
                    "[[Category:Assets/2DArt/UI/Items/Item_Icons/Resources]]")


def test_removed_file_gets_its_notice_once():
    text, reasons = repair_file_page(STANDARD, f"{UI}/Icons", removed_in="V3.0.35.159586")
    assert reasons == ["historical notice added"]
    assert text.startswith("{{Historical content|Removed in [[Changelog:V3.0.35.159586]]}}\n== Licensing ==")
    assert repair_file_page(text, f"{UI}/Icons", removed_in="V3.0.35.159586") == (text, [])


def test_redirect_gets_the_category_and_keeps_its_target():
    text, reasons = repair_redirect_page("#REDIRECT [[File:T ITEM SawBlade.png]]")
    assert reasons == ["Image Redirects category"]
    assert text == "#REDIRECT [[File:T ITEM SawBlade.png]]\n[[Category:Image Redirects]]"


@pytest.mark.parametrize("page", [
    "\n[[Category:Files without License template]]",
    "{{Historical content|Removed in [[Changelog:V1]]}}\n[[Category:Assets/2DArt/UI/Hud]]",
    "== Summary ==\nx\n[[Category:Assets/2DArt/UI/Hud]]\n[[Category:Assets/2DArt/UI/Icons]]",
])
def test_repair_is_idempotent(page):
    once, _ = repair_file_page(page, f"{UI}/Icons")
    assert repair_file_page(once, f"{UI}/Icons") == (once, [])


# --- which pages ---------------------------------------------------------------------------

def record(wiki_file, status=L.SYNCED, removed_in=None, rename_to=None):
    return L.TextureRecord(pak_sha1="k", pixel_sha256="p", wiki_file=wiki_file, wiki_pixel_sha256="p",
                           status=status, removed_in=removed_in, rename_to=rename_to)


def test_a_file_a_synced_texture_holds_is_current_even_if_a_removed_one_shared_it():
    ledger = L.Ledger(textures={
        f"{UI}/Items/Item_Icons/Voxels/T_ITEM_Cobalt_Ore": record("T_ITEM_Cobalt_Ore.png", L.REMOVED, "V3.0.35"),
        f"{UI}/Items/Item_Icons/Resources/T_ITEM_Cobalt_Ore": record("T_ITEM_Cobalt_Ore.png"),
        f"{UI}/Hud/T_Gone": record("T_Gone.png", L.REMOVED, "V3.0.36"),
        f"{UI}/Hud/T_Unknown": record("T_Unknown.png", L.REMOVED),
        f"{UI}/Hud/T_Moving": record("T_Moving.png", rename_to="T_Moving (Hud).png"),
        f"{UI}/Hud/T_Review": record(None, L.REVIEW),
    })
    wanted, notes = R.wanted_pages(ledger)
    assert wanted == {"File:T_ITEM_Cobalt_Ore.png": (f"{UI}/Items/Item_Icons/Resources", None),
                      "File:T_Gone.png": (f"{UI}/Hud", "V3.0.36")}
    assert {t for t, _ in notes} == {"File:T_Unknown.png", "File:T_Moving.png"}


# --- the run ----------------------------------------------------------------------------

class FakeWiki:
    """pages: {title: text}; answers the batched revisions query and records edits."""

    def __init__(self, pages, categories=None, conflict=(), fail=()):
        self.pages = dict(pages)
        self.categories = categories or {}
        self.conflict, self.fail = set(conflict), set(fail)
        self.edits, self.requests = [], []

    def request(self, params, *, post):
        assert not post
        self.requests.append(params)
        if params.get("list") == "categorymembers":
            members = self.categories.get(params["cmtitle"], [])
            return {"query": {"categorymembers": [{"ns": 6, "title": m} for m in members]}}
        pages = []
        for title in params["titles"].split("|"):
            if title in self.pages:
                pages.append({"title": title, "revisions": [
                    {"timestamp": "2026-12-01T00:00:00Z", "slots": {"main": {"content": self.pages[title]}}}]})
            else:
                pages.append({"title": title, "missing": True})
        return {"query": {"pages": pages}}

    def edit_page(self, title, text, summary, *, nocreate, basetimestamp=None):
        if title in self.conflict:
            raise MediaWikiError("MediaWiki API error (editconflict): Edit conflict.")
        if title in self.fail:
            raise MediaWikiError("MediaWiki API error (protectedpage): no")
        assert nocreate and basetimestamp == "2026-12-01T00:00:00Z"
        self.edits.append((title, text, summary))


def setup():
    ledger = L.Ledger(
        textures={f"{UI}/Icons/T_Ok": record("T_Ok.png"), f"{UI}/Icons/T_Bare": record("T_Bare.png"),
                  f"{UI}/Icons/T_Redirected": record("T_Redirected.png")},
        redirects={"ITEM_Ok.png": "T_Ok.png", "ITEM_Bare.png": "T_Bare.png", "ITEM_Gone.png": "T_Ok.png"},
    )
    wiki = FakeWiki(
        {"File:T_Ok.png": STANDARD.replace("Icons]]", "Icons]]"),
         "File:T_Bare.png": "== Licensing ==\n{{License|game}}",
         "File:T_Redirected.png": "#REDIRECT [[File:T_Ok.png]]",
         "File:ITEM_Ok.png": "#REDIRECT [[File:T_Ok.png]]\n[[Category:Image Redirects]]",
         "File:ITEM_Bare.png": "#REDIRECT [[File:T_Bare.png]]"},
        categories={"Category:Assets/2DArt/UI": ["File:T_Ok.png", "File:Hand_Upload.png"]},
    )
    return ledger, wiki


def test_dry_run_plans_only_what_differs_and_edits_nothing():
    ledger, wiki = setup()
    result = R.plan_repairs(ledger, wiki, log=lambda _: None)
    assert [(f.title, f.reasons) for f in result.fixes] == [
        ("File:T_Bare.png", ["folder category"]), ("File:ITEM_Bare.png", ["Image Redirects category"])]
    assert result.notes == [("File:T_Redirected.png", "the page is a redirect (the ledger audit checks the files)")]
    assert result.untracked == ["Hand_Upload.png"] and wiki.edits == []
    report = R.render_report(result, "live", live=False)
    assert "Dry run: nothing was edited." in report and "+[[Category:Assets/2DArt/UI/Icons]]" in report
    assert sum("titles" in r for r in wiki.requests) == 1  # one batch for 6 pages


def test_live_run_edits_with_basetimestamp_and_skips_conflicts():
    ledger, wiki = setup()
    wiki.conflict = {"File:ITEM_Bare.png"}
    result = R.plan_repairs(ledger, wiki, log=lambda _: None)
    R.apply_repairs(result, wiki, log=lambda _: None)
    assert [(t, s) for t, _, s in wiki.edits] == [("File:T_Bare.png", "Asset sync: page repair (folder category)")]
    assert result.done == ["File:T_Bare.png"] and result.conflicts == ["File:ITEM_Bare.png"]
    assert "skipped: edit conflict" in R.render_report(result, "live", live=True)


def test_a_failed_edit_is_reported_and_the_rest_continue():
    ledger, wiki = setup()
    wiki.fail = {"File:T_Bare.png"}
    result = R.plan_repairs(ledger, wiki, log=lambda _: None)
    R.apply_repairs(result, wiki, log=lambda _: None)
    assert [t for t, _, _ in wiki.edits] == ["File:ITEM_Bare.png"]
    assert result.failed[0][0] == "File:T_Bare.png"


def test_live_run_refuses_more_edits_than_allowed(tmp_path, monkeypatch):
    from assetsync import cli

    ledger, wiki = setup()
    ledger.save(tmp_path)

    class Target:
        name = label = "live"
        ledger_dir = "ledger"
        username_env = password_env = "UNSET_FOR_TEST"

        def ledger(self, root):
            return tmp_path

        def client(self, login):
            return wiki

    monkeypatch.setattr(cli, "_target", lambda args: Target())
    with pytest.raises(SystemExit, match="more than --max-edits 1"):
        cli.main(["repair", "--live", "--max-edits", "1"])
    assert wiki.edits == []
