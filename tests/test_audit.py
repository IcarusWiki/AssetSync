"""Ledger audit against a fake wiki that answers the batched queries like MediaWiki does."""

from __future__ import annotations

import pytest

from assetsync import audit as A
from assetsync import ledger as L
from assetsync.redirects import plan_redirects

UI = "Assets/2DArt/UI/Items"
BOT, EDITOR = "AssetBot", "Some Editor"


def norm(title: str) -> str:
    ns, _, name = title.rpartition(":")
    name = name.replace("_", " ")
    return f"{ns}:{name[:1].upper()}{name[1:]}" if ns else name


class FakeWiki:
    """files: {name: (sha1, uploader)}; pages: {title: redirect target or "" for a plain page};
    editors: {title: user}; categories: {category: [member titles]}."""

    username = ""

    def __init__(self, files=None, pages=None, editors=None, categories=None):
        self.files = {norm(f"File:{n}"): v for n, v in (files or {}).items()}
        self.pages = {norm(t): v for t, v in (pages or {}).items()}
        self.editors = {norm(t): u for t, u in (editors or {}).items()}
        self.categories = categories or {}
        self.requests = []

    def request(self, params, *, post):
        assert not post, "the audit must never write"
        self.requests.append(params)
        if params.get("list") == "categorymembers":
            members = self.categories.get(params["cmtitle"], [])
            return {"query": {"categorymembers": [{"ns": 14 if m.startswith("Category:") else 6, "title": m}
                                                  for m in members]}}
        titles = params["titles"].split("|")
        normalized = [{"from": t, "to": norm(t)} for t in titles if norm(t) != t]
        query = {"normalized": normalized, "pages": []}
        if params.get("redirects"):
            query["redirects"] = []
            for t in map(norm, titles):
                target = self.pages.get(t)
                if target:
                    query["redirects"].append({"from": t, "to": f"File:{target}"})
                    query["pages"].append({"title": norm(f"File:{target}")})
                elif target == "" or t in self.files:
                    query["pages"].append({"title": t})
                else:
                    query["pages"].append({"title": t, "missing": True})
            return {"query": query}
        for t in map(norm, titles):
            page = {"title": t}
            if params.get("prop") == "revisions":
                user, *comment = self.editors.get(t, (BOT,))
                summary = comment[0] if comment else ("Automated display-name redirect" if user == BOT else "")
                page["revisions"] = [{"user": user, "timestamp": "2026-12-01T00:00:00Z", "comment": summary}]
            elif t in self.files:
                sha1, user, *comment = self.files[t]
                summary = comment[0] if comment else ("Automated asset update" if user == BOT else "better crop")
                page["imageinfo"] = [{"sha1": sha1, "user": user, "timestamp": "2026-11-30T10:00:00Z",
                                      "url": f"https://wiki.example/images/{sha1}.png", "comment": summary}]
            elif self.pages.get(t):
                page["redirect"] = True
            else:
                page["missing"] = True
            query["pages"].append(page)
        return {"query": query}


def record(wiki_file, pixel="p", wiki_pixel="p", sha1=None, status=L.SYNCED):
    return L.TextureRecord(pak_sha1="k", pixel_sha256=pixel, wiki_file=wiki_file,
                           wiki_pixel_sha256=wiki_pixel, status=status, wiki_sha1=sha1)


def run(ledger, wiki, *, fix=False, pixels=None, max_downloads=None, trust=None):
    pixels = pixels or {}
    fetched = []

    def download(client, url, sha1):
        fetched.append(sha1)
        return sha1.encode()

    result = A.audit(ledger, wiki, trust=trust or A.Trust(bot=frozenset({BOT})), fix=fix, max_downloads=max_downloads, download=download,
                     pixel_hash=lambda data: pixels[data.decode()], log=lambda _: None)
    return result, fetched


def kinds(result, redirects=False):
    return {f.subject: f.kind for f in (result.redirects if redirects else result.files)}


def test_trust_needs_the_bot_and_an_assetsync_summary_or_a_listed_account():
    trust = A.trusted_uploaders("Asset_Bot@ci", "bulk uploader, ")
    assert trust.bot == {"Asset Bot"} and trust.extra == {"Bulk uploader"}
    assert trust.ours("Asset Bot", "Automated display-name redirect for {{Item icon}}")
    assert trust.ours("Asset Bot", "Asset sync: name clash with x - [[Changelog:V1]]")
    assert not trust.ours("Asset Bot", "Copy from live")  # same account, another tool
    assert not trust.ours("Asset Bot", "Asset sync: copy from the live wiki")  # someone else's content
    assert trust.ours("Bulk_uploader", "auto-scripted upload")
    assert not trust.ours("Someone", "Automated asset update")
    assert A.trusted_uploaders(None, "") == A.Trust()


def test_every_file_class_and_its_fix():
    ledger = L.Ledger(textures={
        f"{UI}/T_Ok": record("T_Ok.png", sha1="s-ok"),
        f"{UI}/T_Seed": record("T_Seed.png"),
        f"{UI}/T_Reencoded": record("T_Reencoded.png", sha1="old"),
        f"{UI}/T_Editor": record("T_Editor.png", sha1="old"),
        f"{UI}/T_Ours": record("T_Ours.png", sha1="old"),
        f"{UI}/T_Missing": record("T_Missing.png", sha1="s"),
        f"{UI}/T_Moved": record("T_Moved.png"),
    })
    wiki = FakeWiki(
        files={"T_Ok.png": ("s-ok", EDITOR), "T_Seed.png": ("s-seed", BOT), "T_Reencoded.png": ("s-re", EDITOR),
               "T_Editor.png": ("s-ed", EDITOR), "T_Ours.png": ("s-ours", BOT), "T_New.png": ("s-new", BOT)},
        pages={"File:T_Moved.png": "T_Moved_Elsewhere.png"},
    )
    pixels = {"s-re": "p", "s-ed": "edited", "s-ours": "broken"}
    result, fetched = run(ledger, wiki, fix=True, pixels=pixels)
    assert kinds(result) == {
        f"{UI}/T_Ok": A.OK, f"{UI}/T_Seed": A.SEEDED, f"{UI}/T_Reencoded": A.REENCODED,
        f"{UI}/T_Editor": A.EDITOR, f"{UI}/T_Ours": A.OURS, f"{UI}/T_Missing": A.MISSING, f"{UI}/T_Moved": A.MOVED,
    }
    assert sorted(fetched) == ["s-ed", "s-ours", "s-re"]  # only unknown/changed SHA1s are downloaded
    t = ledger.textures
    assert t[f"{UI}/T_Seed"].wiki_sha1 == "s-seed" and t[f"{UI}/T_Reencoded"].wiki_sha1 == "s-re"
    # an editor's upload is kept: review, never re-uploaded automatically
    editor = t[f"{UI}/T_Editor"]
    assert (editor.status, editor.wiki_pixel_sha256, editor.wiki_sha1) == (L.REVIEW, "edited", "s-ed")
    assert EDITOR in editor.review_reason and not L.is_pending_new(editor)
    # our own drift and missing files: the next pipeline run uploads the game image
    assert {f"{UI}/T_Ours", f"{UI}/T_Missing"} <= set(L.pending_export(ledger))
    assert f"{UI}/T_Editor" not in L.pending_export(ledger)
    assert t[f"{UI}/T_Moved"].status == L.REVIEW and "T_Moved_Elsewhere.png" in t[f"{UI}/T_Moved"].review_reason
    assert result.changed == 6


def test_report_only_changes_nothing_and_says_so():
    ledger = L.Ledger(textures={f"{UI}/T_Editor": record("T_Editor.png", sha1="old")})
    before = repr(ledger)
    result, _ = run(ledger, FakeWiki(files={"T_Editor.png": ("s-ed", EDITOR)}), pixels={"s-ed": "edited"})
    assert repr(ledger) == before and result.changed == 0
    report = A.render_report(result, "live", fixed=False)
    assert "1 changed by an editor" in report and "Some Editor on 2026-11-30" in report
    assert "run with **fix**" in report


def test_download_budget_leaves_the_rest_unchecked_and_untouched():
    ledger = L.Ledger(textures={f"{UI}/T_A": record("T_A.png"), f"{UI}/T_B": record("T_B.png")})
    wiki = FakeWiki(files={"T_A.png": ("a", EDITOR), "T_B.png": ("b", EDITOR)})
    result, fetched = run(ledger, wiki, fix=True, pixels={"a": "p", "b": "p"}, max_downloads=1)
    assert sorted(kinds(result).values()) == [A.NOT_CHECKED, A.REENCODED] and len(fetched) == 1
    assert [r.wiki_sha1 for r in ledger.textures.values()].count(None) == 1


def test_redirect_classes_and_fixes_feed_the_redirect_planner():
    ledger = L.Ledger(redirects={
        "ITEM_Ok.png": "T_A.png", "ITEM_Gone.png": "T_A.png", "ITEM_Bot Moved.png": "T_A.png",
        "ITEM_Editor Moved.png": "T_A.png", "ITEM_Page.png": "T_A.png", "ITEM_Copied.png": "T_A.png",
    })
    wiki = FakeWiki(
        files={"T_A.png": ("a", BOT), "T_B.png": ("b", BOT)},
        pages={"File:ITEM_Ok.png": "T_A.png", "File:ITEM_Bot Moved.png": "T_B.png",
               "File:ITEM_Editor Moved.png": "T_B.png", "File:ITEM_Page.png": "",
               "File:ITEM_Copied.png": "T_B.png"},
        editors={"File:ITEM_Editor Moved.png": (EDITOR,), "File:ITEM_Copied.png": (BOT, "Copy from live")},
    )
    result, _ = run(ledger, wiki, fix=True)
    assert kinds(result, redirects=True) == {
        "ITEM_Ok.png": A.R_OK, "ITEM_Gone.png": A.R_MISSING, "ITEM_Bot Moved.png": A.R_OURS,
        "ITEM_Editor Moved.png": A.R_EDITOR, "ITEM_Page.png": A.R_NOT_REDIRECT,
        "ITEM_Copied.png": A.R_EDITOR,  # the bot account, but another tool's edit: kept
    }
    assert "ITEM_Gone.png" not in ledger.redirects
    assert ledger.redirects["ITEM_Bot Moved.png"] == "T_B.png"
    assert ledger.redirects["ITEM_Editor Moved.png"] == "T_A.png"  # an editor's choice: left alone
    # The redirect planner now recreates the missing one and points ours back.
    wanted = {"ITEM_Gone.png": "T_A.png", "ITEM_Bot Moved.png": "T_A.png", "ITEM_Ok.png": "T_A.png"}
    plan = plan_redirects(ledger.redirects, wanted)
    assert [i["redirect"] for i in plan["create"]] == ["ITEM_Gone.png"]
    assert [(i["redirect"], i["previous"]) for i in plan["retarget"]] == [("ITEM_Bot Moved.png", "T_B.png")]


def test_untracked_files_in_the_category_tree():
    ledger = L.Ledger(textures={f"{UI}/T_A": record("T_A.png", sha1="a"),
                                f"{UI}/T_Old": record("T_Old.png", status=L.REMOVED)})
    wiki = FakeWiki(
        files={"T_A.png": ("a", BOT), "T_Old.png": ("o", BOT), "Hand upload.png": ("h", EDITOR)},
        categories={A.ROOT_CATEGORY: ["Category:Assets/2DArt/UI/Items", "File:T A.png"],
                    "Category:Assets/2DArt/UI/Items": ["File:Hand upload.png", "File:T Old.png",
                                                       "Category:Assets/2DArt/UI"]},  # a loop is harmless
    )
    result, _ = run(ledger, wiki)
    assert result.untracked == ["Hand upload.png"]


def test_removed_texture_whose_historical_file_was_deleted():
    ledger = L.Ledger(textures={f"{UI}/T_Old": record("T_Old.png", status=L.REMOVED)})
    result, _ = run(ledger, FakeWiki())
    assert kinds(result) == {f"{UI}/T_Old": A.REMOVED_GONE}


def test_queries_are_batched():
    names = [f"T_{i}.png" for i in range(120)]
    ledger = L.Ledger(textures={f"{UI}/T_{i}": record(n, sha1=f"s{i}") for i, n in enumerate(names)})
    wiki = FakeWiki(files={n: (f"s{i}", BOT) for i, n in enumerate(names)})
    result, _ = run(ledger, wiki)
    assert all(k == A.OK for k in kinds(result).values())
    assert sum("imageinfo" in r.get("prop", "") for r in wiki.requests) == 3  # 50 + 50 + 20


@pytest.mark.parametrize("ours", [True, False])
def test_publish_records_the_sha1_of_what_it_uploads(tmp_path, ours):
    import hashlib
    import json

    from assetsync import cli

    texture = f"{UI}/T_X"
    ledger = L.Ledger(textures={texture: record("T_X.png", pixel="new", wiki_pixel="old", sha1="old")})
    batch = tmp_path / "1"
    (batch / "png").mkdir(parents=True)
    (batch / "png" / "x.png").write_bytes(b"new image")
    plan = {"build": "1", "uploads": [{"texture": texture, "wiki_file": "T_X.png", "png": "png/x.png",
                                       "pixel_sha256": "new", "category": UI}],
            "new": [], "historical": [], "review": []}
    (batch / "plan.json").write_text(json.dumps(plan))

    class Wiki:
        def upload_file(self, *a, **k):
            return {"result": "Success"}

    same = {texture: 50.0} if not ours else {}
    cli_looks = cli.looks_unchanged
    try:
        cli.looks_unchanged = lambda *a: (same, set(), {texture: "kept-sha"} if same else {})
        cli.publish_batch(batch, ledger, Wiki(), [], reader=Wiki(), similar_db=40.0)
    finally:
        cli.looks_unchanged = cli_looks
    expected = hashlib.sha1(b"new image").hexdigest() if ours else "kept-sha"
    assert ledger.textures[texture].wiki_sha1 == expected


def test_uploads_older_than_the_ledger_are_seeded_without_a_download():
    ledger = L.Ledger(textures={f"{UI}/T_Old": record("T_Old.png")})
    wiki = FakeWiki(files={"T_Old.png": ("s", EDITOR)})  # uploaded 2026-11-30
    result, fetched = run(ledger, wiki, fix=True, trust=A.Trust(before="2026-12-01"))
    assert kinds(result) == {f"{UI}/T_Old": A.SEEDED} and fetched == []
    result, fetched = run(L.Ledger(textures={f"{UI}/T_Old": record("T_Old.png")}), wiki,
                          pixels={"s": "p"}, trust=A.Trust(before="2026-11-01"))
    assert kinds(result) == {f"{UI}/T_Old": A.REENCODED} and fetched == ["s"]


def test_file_uploaded_under_a_display_name_redirect_is_left_for_the_redirects_run():
    ledger = L.Ledger(textures={f"{UI}/ITEM_Ice_Borer": record("ITEM_Ice_Borer.png", sha1="s")},
                      redirects={"ITEM_Ice Borer.png": "T_ITEM_Water_Borer.png"})
    wiki = FakeWiki(pages={"File:ITEM_Ice_Borer.png": "T_ITEM_Water_Borer.png"},
                    files={"T_ITEM_Water_Borer.png": ("w", BOT)})
    result, _ = run(ledger, wiki, fix=True)
    assert kinds(result) == {f"{UI}/ITEM_Ice_Borer": A.UNDER_REDIRECT}
    assert ledger.textures[f"{UI}/ITEM_Ice_Borer"].status == L.SYNCED and result.changed == 0


def test_a_page_repair_edit_does_not_make_an_editors_redirect_ours():
    """Page repair only adds a category; the redirect still points where an editor set it."""
    trust = A.Trust(bot=frozenset({BOT}))
    assert not trust.ours(BOT, "Asset sync: page repair (Image Redirects category)")
    ledger = L.Ledger(textures={}, redirects={"CRE_Mammoth.png": "T_Bestiary_Mammoth.png"})
    wiki = FakeWiki(pages={"File:CRE_Mammoth.png": "ITEM_Mammoth_Head.png"},
                    files={"ITEM_Mammoth_Head.png": ("m", EDITOR), "T_Bestiary_Mammoth.png": ("b", BOT)},
                    editors={"File:CRE_Mammoth.png": (BOT, "Asset sync: page repair (Image Redirects category)")})
    result, _ = run(ledger, wiki, fix=True)
    assert kinds(result, redirects=True) == {"CRE_Mammoth.png": A.R_EDITOR}
    assert ledger.redirects["CRE_Mammoth.png"] == "T_Bestiary_Mammoth.png"  # the editor's choice is kept


def test_copier_uploads_are_seeded_where_publish_keeps_look_alike_files():
    copy = "Asset sync: copy the current file from the source wiki"
    ledger = L.Ledger(textures={f"{UI}/T_Copied": record("T_Copied.png")})
    wiki = FakeWiki(files={"T_Copied.png": ("s-copy", BOT, copy)})
    result, fetched = run(ledger, wiki, fix=True, pixels={"s-copy": "live pixels"},
                          trust=A.trusted_uploaders(BOT, "", copies_kept=True))
    assert kinds(result) == {f"{UI}/T_Copied": A.SEEDED} and fetched == []
    assert ledger.textures[f"{UI}/T_Copied"].status == L.SYNCED
    # elsewhere a copy is checked like anyone else's upload
    ledger = L.Ledger(textures={f"{UI}/T_Copied": record("T_Copied.png")})
    result, fetched = run(ledger, wiki, pixels={"s-copy": "live pixels"},
                          trust=A.trusted_uploaders(BOT, ""))
    assert kinds(result) == {f"{UI}/T_Copied": A.EDITOR} and fetched == ["s-copy"]
