import io

from PIL import Image

from assetsync import ledger as L
from assetsync.filepage import (
    ensure_category,
    has_category,
    mark_historical,
    new_file_page,
    redirect_page,
    redirect_target,
)
from assetsync.manifest import texture_hashes
from assetsync.pixels import pixel_hash
from assetsync.redirects import display_name, icon_texture, plan_redirects, wanted_redirects

GUN = "Assets/2DArt/UI/Items/Item_Icons/Weapons/Guns/ITEM_Pistol_Handgun"


def png(pixels, size=(2, 1)):
    im = Image.new("RGBA", size)
    im.putdata(pixels)
    buf = io.BytesIO()
    im.save(buf, "PNG")
    return buf.getvalue()


# --- pixels ------------------------------------------------------------------------------

def test_pixel_hash_ignores_colour_under_transparent_pixels():
    a = png([(255, 0, 0, 255), (10, 20, 30, 0)])
    b = png([(255, 0, 0, 255), (0, 0, 0, 0)])
    assert pixel_hash(a) == pixel_hash(b)


def test_pixel_hash_sees_visible_changes():
    a = png([(255, 0, 0, 255), (0, 0, 0, 0)])
    b = png([(255, 0, 0, 254), (0, 0, 0, 0)])
    assert pixel_hash(a) != pixel_hash(b)


def test_pixel_hash_includes_size():
    assert pixel_hash(png([(0, 0, 0, 0)] * 2, (2, 1))) != pixel_hash(png([(0, 0, 0, 0)] * 2, (1, 2)))


# --- manifest ----------------------------------------------------------------------------

def test_texture_hashes_combine_parts_and_skip_orphans():
    files = {f"{GUN}.uasset": "aa", f"{GUN}.uexp": "bb", "Assets/2DArt/UI/x.ubulk": "cc"}
    combined = texture_hashes(files)
    assert list(combined) == [GUN]
    files[f"{GUN}.uexp"] = "bc"
    assert texture_hashes(files)[GUN] != combined[GUN]


# --- ledger ------------------------------------------------------------------------------

def synced(pak, pixels, wiki=None):
    return L.TextureRecord(pak_sha1=pak, pixel_sha256=pixels, wiki_file=GUN.rsplit("/", 1)[1] + ".png",
                           wiki_pixel_sha256=wiki or pixels, status=L.SYNCED)


def test_recook_without_pixel_change_is_not_uploaded():
    ledger = L.Ledger(textures={GUN: synced("p1", "x1")})
    scanned = {GUN: "p2"}
    changes = L.diff(ledger, scanned)
    assert changes.changed == [GUN]
    plan = L.plan_update(ledger, scanned, changes, {GUN: "x1"}, build="200", version="V3.0.27.1")
    assert plan["uploads"] == [] and plan["hash_only"] == [GUN]
    assert ledger.textures[GUN].pak_sha1 == "p2"


def test_pixel_change_is_uploaded_and_retried_until_published():
    ledger = L.Ledger(textures={GUN: synced("p1", "x1")})
    scanned = {GUN: "p2"}
    plan = L.plan_update(ledger, scanned, L.diff(ledger, scanned), {GUN: "x2"}, build="200", version=None)
    assert [u["wiki_file"] for u in plan["uploads"]] == ["ITEM_Pistol_Handgun.png"]
    assert plan["uploads"][0]["category"] == "Assets/2DArt/UI/Items/Item_Icons/Weapons/Guns"
    # Nothing changed in the game since, but the wiki still has the old pixels.
    again = L.plan_update(ledger, scanned, L.diff(ledger, scanned), {}, build="201", version=None)
    assert len(again["uploads"]) == 1


def test_new_texture_is_uploaded_and_removed_goes_to_historical():
    other = "Assets/2DArt/UI/Icons/ICON_New"
    ledger = L.Ledger(textures={GUN: synced("p1", "x1")})
    scanned = {other: "q1"}
    changes = L.diff(ledger, scanned)
    plan = L.plan_update(ledger, scanned, changes, {other: "y1"}, build="200", version="V3.0.27.1")
    assert [r["texture"] for r in plan["new"]] == [other] and plan["review"] == []
    assert [h["texture"] for h in plan["historical"]] == [GUN]
    assert ledger.textures[GUN].status == L.REMOVED and ledger.textures[GUN].removed_in == "V3.0.27.1"
    assert plan["uploads"] == []


def _many_synced(n, folder="Assets/2DArt/UI/Talents/Companion"):
    return {f"{folder}/T_TALENT_{i}": L.TextureRecord(
        pak_sha1=f"p{i}", pixel_sha256=f"x{i}", wiki_file=f"T_TALENT_{i}.png", wiki_pixel_sha256=f"x{i}",
        status=L.SYNCED) for i in range(n)}


def test_mass_removal_is_held_not_marked_historical():
    # Build 27305688: hundreds of textures moved to a pak AssetSync didn't scan.
    textures = _many_synced(L.MAX_REMOVALS + 1)
    ledger = L.Ledger(textures=dict(textures))
    plan = L.plan_update(ledger, {}, L.diff(ledger, {}), {}, build="200", version="V3.0.40.1")
    assert plan["historical"] == []
    assert len(plan["held_removals"]) == L.MAX_REMOVALS + 1
    assert all(r.status == L.SYNCED and r.removed_in is None for r in ledger.textures.values())
    # Back in the next scan, unchanged: nothing to do and nothing was lost.
    scanned = {t: r.pak_sha1 for t, r in textures.items()}
    again = L.plan_update(ledger, scanned, L.diff(ledger, scanned), {}, build="201", version=None)
    assert again["held_removals"] == [] and again["uploads"] == [] and again["unchanged"] == len(textures)


def test_removals_up_to_the_limit_still_go_to_historical():
    ledger = L.Ledger(textures=_many_synced(L.MAX_REMOVALS))
    plan = L.plan_update(ledger, {}, L.diff(ledger, {}), {}, build="200", version=None)
    assert len(plan["historical"]) == L.MAX_REMOVALS and plan["held_removals"] == []


def test_mass_removal_applies_without_a_limit():
    ledger = L.Ledger(textures=_many_synced(L.MAX_REMOVALS + 5))
    plan = L.plan_update(ledger, {}, L.diff(ledger, {}), {}, build="200", version=None, max_removals=None)
    assert len(plan["historical"]) == L.MAX_REMOVALS + 5 and plan["held_removals"] == []
    assert all(r.status == L.REMOVED for r in ledger.textures.values())


def test_accept_removals_lifts_the_limit_for_that_build_once(tmp_path, monkeypatch, capsys):
    from assetsync import cli
    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)
    ledger_dir = cli.TARGETS["live"].ledger(tmp_path)
    L.Ledger(textures=_many_synced(L.MAX_REMOVALS + 3)).save(ledger_dir)
    partials = tmp_path / "partials" / "pak-a"
    partials.mkdir(parents=True)
    (partials / "scan.json").write_text("{}")
    run = ["finalize", "--target", "live", "--partials-dir", str(partials.parent), "--build", "300",
           "--version", "V3.0.40.1"]

    cli.main(run)
    assert all(r.status == L.SYNCED for r in L.Ledger.load(ledger_dir).textures.values())
    report = (cli.TARGETS["live"].queue(tmp_path) / "300" / "REPORT.md").read_text(encoding="utf-8")
    assert "accept-removals --build 300" in report and "`Assets/2DArt/UI/Talents/Companion` | 23" in report

    cli.main(["accept-removals", "--target", "live", "--build", "999"])  # another build: no effect
    cli.main(run)
    assert all(r.status == L.SYNCED for r in L.Ledger.load(ledger_dir).textures.values())

    cli.main(["accept-removals", "--target", "live", "--build", "300"])
    cli.main(run)
    after = L.Ledger.load(ledger_dir)
    assert all(r.status == L.REMOVED for r in after.textures.values())
    assert L.ACCEPT_REMOVALS_KEY not in after.state


def test_ledger_round_trip(tmp_path):
    ledger = L.Ledger(textures={GUN: synced("p1", "x1")}, redirects={"ITEM_A.png": "ITEM_B.png"})
    ledger.save(tmp_path)
    assert L.Ledger.load(tmp_path) == ledger


# --- redirects ---------------------------------------------------------------------------

ITEMABLE = {
    "Defaults": {"DisplayName": "", "Icon": "None"},
    "Rows": [
        {"Name": "Item_Pistol_Handgun",
         "DisplayName": 'NSLOCTEXT("D_Itemable", "Item_Pistol_Handgun-DisplayName", "One-Shot Pistol")',
         "Icon": f"/Game/{GUN}.ITEM_Pistol_Handgun"},
        {"Name": "Item_Crossbow",
         "DisplayName": 'NSLOCTEXT("D_Itemable", "k", "Inaris \\"Rapid\\" Crossbow")',
         "Icon": "/Game/Assets/2DArt/UI/Items/Item_Icons/ITEM_Crossbow.ITEM_Crossbow"},
        {"Name": "Dev", "DisplayName": 'INVTEXT("[DNT] Test Battery")',
         "Icon": "/Game/Assets/2DArt/UI/Items/ITEM_Battery.ITEM_Battery"},
        {"Name": "NoIcon", "DisplayName": 'NSLOCTEXT("D_Itemable", "k", "Nothing")'},
        {"Name": "Same", "DisplayName": 'NSLOCTEXT("D_Itemable", "k", "Fibre")',
         "Icon": "/Game/Assets/2DArt/UI/Items/ITEM_Fibre.ITEM_Fibre"},
        {"Name": "Clash", "DisplayName": 'NSLOCTEXT("D_Itemable", "k", "One-Shot Pistol")',
         "Icon": "/Game/Assets/2DArt/UI/Items/ITEM_Other.ITEM_Other"},
    ],
}


def test_display_name_parsing():
    assert display_name('NSLOCTEXT("a", "b", "Xigo \\"Jack\\" Axe")') == 'Xigo "Jack" Axe'
    assert display_name('INVTEXT("[DNT] Meta Shovel")') is None
    assert icon_texture("/Game/Developers/x/UI/Icons/T.T") is None
    assert icon_texture(f"/Game/{GUN}.ITEM_Pistol_Handgun") == GUN


def test_wanted_redirects_skip_identity_and_report_conflicts():
    found = wanted_redirects(ITEMABLE)
    assert found.wanted == {'ITEM_Inaris "Rapid" Crossbow.png': "ITEM_Crossbow.png"}
    assert found.conflicts == {"ITEM_One-Shot Pistol.png": ["ITEM_Other.png", "ITEM_Pistol_Handgun.png"]}


ACH = "Assets/2DArt/UI/Accolades/Achievements/T_ACH_1_Survival101_Complete"
ACCOLADES = {
    "Defaults": {"DisplayName": "", "Icon": "None", "SteamAchievementId": "None"},
    "Rows": [
        {"Name": "PickupBasicResource",
         "DisplayName": 'NSLOCTEXT("D_Accolades", "k", "Survival 101")',
         "Icon": f"/Game/{ACH}.T_ACH_1_Survival101_Complete",
         "SteamAchievementId": "ACH_PickupBasicResource"},
        {"Name": "ForestScanComplete",
         "DisplayName": 'NSLOCTEXT("D_Accolades", "k", "Forest Scanner")',
         "Icon": "/Game/Assets/2DArt/UI/Accolades/Ribbons/ribbon-forestscanner.ribbon-forestscanner"},
        {"Name": "NotUploaded",
         "DisplayName": 'NSLOCTEXT("D_Accolades", "k", "Brand New")',
         "Icon": "/Game/Assets/2DArt/UI/Accolades/Achievements/T_ACH_New.T_ACH_New",
         "SteamAchievementId": "ACH_New"},
    ],
}


def test_achievement_redirects_only_steam_achievements_with_synced_targets():
    from assetsync.redirects import achievement_redirects

    found = achievement_redirects(ACCOLADES, synced={ACH})
    assert found.wanted == {"ACH_Survival 101.png": "T_ACH_1_Survival101_Complete.png"}
    # The ribbon is not an achievement; the new achievement's icon isn't on the wiki yet.
    assert found.review == {"ACH_Brand New.png": ["T_ACH_New.png"]}


def _loc(text):
    return f'NSLOCTEXT("t", "k", "{text}")'


def _creature_tables():
    ui = "Assets/2DArt/UI"

    def icon(path):
        return f"/Game/{ui}/{path}.{path.rsplit('/', 1)[-1]}"

    heads = {  # trophy row -> (vestige display name, icon)
        "Wolf_Head": ("Wolf Vestige", "Items/ITEM_Wolf_Head"),
        "Alphawolf_Head": ("Black Wolf Vestige", "Items/ITEM_AlphaWolf_Head"),
        "Boar_Head": ("Wild Boar Vestige", "Items/T_ITEM_WildBoar_Head"),
        "Hen_Head": ("Red Chicken Vestige", "Items/T_ITEM_Chicken_Head"),
        "Rooster_Head": ("Rooster Vestige", "Items/T_ITEM_Rooster_Head"),
        "New_Head": ("Newbie Vestige", "Items/T_ITEM_New_Head"),
    }
    bestiary = [  # row, creature name, bestiary image, AI setups (trophy rows)
        ("Forest_Wolf", "Wolf", "T_Bestiary_Wolf", ["Wolf_Head", "Wolf_Head"]),
        ("Alpha_Wolf_Boss", "Black Wolf", "T_Bestiary_AlphaWolf", ["AlphaWolf_Head", "Wolf_Head"]),
        ("Wild_Boar", "Boar", "T_Bestiary_WildBoar", ["Boar_Head"]),
        ("Chicken", "Chicken", "T_Bestiary_Chickens", ["Hen_Head", "Rooster_Head"]),
        ("Bee", "Bee", "T_Bestiary_Bees", []),
        ("Newbie", "Newbie", "T_Bestiary_New", ["New_Head"]),
    ]
    return {
        "Traits/D_Itemable": {"Defaults": {"Icon": "None"}, "Rows": [
            {"Name": f"Item_{row}", "DisplayName": _loc(name), "Icon": icon(path)}
            for row, (name, path) in heads.items()]},
        "Items/D_ItemsStatic": {"Rows": [
            {"Name": row, "Itemable": {"RowName": f"Item_{row}"}} for row in heads]},
        "Items/D_ItemTemplate": {"Rows": [
            {"Name": row, "ItemStaticData": {"RowName": row}} for row in heads]},
        "Items/D_ItemRewards": {"Rows": [
            {"Name": row, "Rewards": [{"Item": {"RowName": row}}]} for row in heads]},
        "Bestiary/D_BestiaryData": {"Defaults": {"Image": "None"}, "Rows": [
            {"Name": row, "CreatureName": _loc(name), "Image": icon(f"FieldGuide/Creatures/{img}")}
            for row, name, img, _ in bestiary]},
        "AI/D_AISetup": {"Rows": [
            {"Name": f"{row}_{i}", "BestiaryGroup": {"RowName": row}, "Trophy": {"RowName": trophy}}
            for row, _, _, trophies in bestiary for i, trophy in enumerate(trophies)]},
    }


def test_creature_redirects_prefer_vestige_then_bestiary_image():
    from assetsync.redirects import creature_redirects

    tables = _creature_tables()
    synced = {
        f"Assets/2DArt/UI/{p}" for p in (
            "Items/ITEM_Wolf_Head", "Items/ITEM_AlphaWolf_Head", "Items/T_ITEM_WildBoar_Head",
            "Items/T_ITEM_Chicken_Head", "Items/T_ITEM_Rooster_Head",
            "FieldGuide/Creatures/T_Bestiary_Wolf", "FieldGuide/Creatures/T_Bestiary_Chickens",
            "FieldGuide/Creatures/T_Bestiary_Bees", "FieldGuide/Creatures/T_Bestiary_New",
        )
    }
    found = creature_redirects(tables, synced)
    assert found.wanted == {
        "CRE_Wolf.png": "ITEM_Wolf_Head.png",                # exact "<name> Vestige"
        "CRE_Black Wolf.png": "ITEM_AlphaWolf_Head.png",     # exact name beats the mixed trophy chain
        "CRE_Boar.png": "T_ITEM_WildBoar_Head.png",          # only vestige the group drops (case-insensitive rows)
        "CRE_Chicken.png": "T_Bestiary_Chickens.png",        # several vestiges: basic redirect...
        "CRE_Bee.png": "T_Bestiary_Bees.png",                # no vestige at all
        "CRE_Newbie.png": "T_Bestiary_New.png",              # vestige not on the wiki yet
    }
    # ...and the ambiguous group goes to review for a Module:Link icon override.
    assert found.review == {"CRE_Chicken.png": ["T_ITEM_Chicken_Head.png", "T_ITEM_Rooster_Head.png"]}


def test_review_is_reported_once_unless_candidates_change():
    from assetsync.redirects import new_reviews

    review = {"ACH_A.png": ["T_A.png"], "CRE_B.png": ["X.png", "Y.png"]}
    reported = {"ACH_A.png": ["T_A.png"], "CRE_B.png": ["X.png"]}
    assert new_reviews(review, reported) == {"CRE_B.png": ["X.png", "Y.png"]}


def test_plan_redirects_keeps_old_names_and_matches_mediawiki_titles():
    known = {"ITEM_One-Shot_Pistol.png": "ITEM_Pistol_Handgun.png", "ITEM_Old Name.png": "ITEM_X.png"}
    wanted = {"ITEM_One-Shot Pistol.png": "ITEM_Pistol_Handgun.png", "ITEM_New Name.png": "ITEM_X.png",
              "ITEM_Moved.png": "ITEM_Y.png"}
    known["ITEM_Moved.png"] = "ITEM_Z.png"
    plan = plan_redirects(known, wanted)
    assert plan["create"] == [{"redirect": "ITEM_New Name.png", "target": "ITEM_X.png"}]
    assert plan["retarget"] == [{"redirect": "ITEM_Moved.png", "target": "ITEM_Y.png", "previous": "ITEM_Z.png"}]


# --- file pages --------------------------------------------------------------------------

def test_file_page_text_and_categories():
    text = new_file_page("Assets/2DArt/UI/Items/Item_Icons/Weapons/Guns")
    assert text == ("== Licensing ==\n{{License|game}}\n\n"
                    "[[Category:Assets/2DArt/UI/Items/Item_Icons/Weapons/Guns]]")
    assert has_category("[[Category:Assets/2DArt/UI/Items/Item Icons/Weapons/Guns]]",
                        "Assets/2DArt/UI/Items/Item_Icons/Weapons/Guns")
    assert ensure_category(text, "Assets/2DArt/UI/Items/Item_Icons/Weapons/Guns") == text
    assert ensure_category("x", "A/B").endswith("[[Category:A/B]]")


def test_mark_historical_once():
    marked = mark_historical("== Licensing ==", "3.0.27.157000")
    assert marked.startswith("{{Historical content|Removed in [[Changelog:V3.0.27.157000]]}}\n")
    assert mark_historical(marked, "V9") == marked


def test_redirect_page_round_trip():
    text = redirect_page("ITEM_Pistol_Handgun.png")
    assert text == "#REDIRECT [[File:ITEM_Pistol_Handgun.png]]\n[[Category:Image Redirects]]"
    assert redirect_target("#REDIRECT [[FILE:ITEM_Pistol_Handgun.png]]") == "ITEM_Pistol_Handgun.png"


def test_redirect_action_never_overrides_editors():
    from assetsync.redirects import DONE, KEEP, WRITE, redirect_action

    item = {"redirect": "ITEM_Hot Coffee.png", "target": "ITEM_Thermos.png"}
    assert redirect_action(False, None, item) == WRITE
    assert redirect_action(True, "ITEM Thermos.png", item) == DONE
    # An editor pointed it at a nicer icon: keep it.
    assert redirect_action(True, "T ITEM DRINK Coffee.png", item) == KEEP
    # A real file (not a redirect) under the display name: keep it.
    assert redirect_action(True, None, item) == KEEP
    # Still where the bot last pointed it, and the game's icon moved: follow the game.
    moved = {**item, "previous": "ITEM_Old_Thermos.png"}
    assert redirect_action(True, "ITEM Old Thermos.png", moved) == WRITE


# --- pipeline (AssetSync #5) ---------------------------------------------------------------

MAT = "Assets/2DArt/UI/Inventory/M_ItemSlot_Settlement"


def test_recooked_ignored_assets_are_not_exported():
    ledger = L.Ledger(textures={GUN: synced("p1", "x1"),
                                MAT: L.TextureRecord(pak_sha1="m1", status=L.IGNORED)})
    scanned = {GUN: "p1", MAT: "m2"}
    changes = L.diff(ledger, scanned)
    assert changes.to_export == [] and changes.ignored == [MAT]
    plan = L.plan_update(ledger, scanned, changes, {}, build="200", version=None)
    assert ledger.textures[MAT].pak_sha1 == "m2" and ledger.textures[MAT].status == L.IGNORED
    assert plan["ignored_recooked"] == 1 and plan["uploads"] == []


def test_new_asset_without_image_is_ignored_not_uploaded():
    ledger = L.Ledger(textures={GUN: synced("p1", "x1")})
    new_icon = "Assets/2DArt/UI/Icons/ICON_New"
    scanned = {GUN: "p1", MAT: "m1", new_icon: "n1"}
    changes = L.diff(ledger, scanned)
    plan = L.plan_update(ledger, scanned, changes, {new_icon: "y1"}, build="200", version=None,
                         not_textures={MAT})
    assert [r["texture"] for r in plan["new"]] == [new_icon]
    assert plan["not_textures"] == [MAT] and ledger.textures[MAT].status == L.IGNORED
    # Next build re-cooks it: still not exported.
    assert L.diff(ledger, {**scanned, MAT: "m2"}).to_export == []


def test_export_tolerates_partial_failure(tmp_path, monkeypatch):
    import subprocess

    import pytest

    from assetsync import export

    out = tmp_path / "export"

    def fake_run(command, code):
        (out / "Icarus" / "Content" / GUN).parent.mkdir(parents=True, exist_ok=True)
        (out / "Icarus" / "Content" / f"{GUN}.png").write_bytes(b"png")
        return subprocess.CompletedProcess(command, code)

    monkeypatch.setattr(export.subprocess, "run", lambda c, check: fake_run(c, 2))
    got = export.export_textures([GUN, MAT], ue4export=tmp_path / "x.exe", paks_dir=tmp_path, out_dir=out)
    assert list(got) == [GUN]

    monkeypatch.setattr(export.subprocess, "run", lambda c, check: fake_run(c, 1))
    with pytest.raises(subprocess.CalledProcessError):
        export.export_textures([GUN], ue4export=tmp_path / "x.exe", paks_dir=tmp_path, out_dir=out)


def test_finalize_reads_per_pak_layout_from_data_pipeline(tmp_path, monkeypatch):
    import json

    from assetsync import cli

    repo = tmp_path / "repo"
    L.Ledger(textures={GUN: synced("p1", "x1"),
                       MAT: L.TextureRecord(pak_sha1="m1", status=L.IGNORED)}).save(repo / "ledger")
    # As staged by Data's prepare_consumer_finalizer_artifacts.py: <artifact_id>/<pak_slug>/...
    partials = tmp_path / "finalizer-artifacts" / "assetsync-partials"
    pak = partials / "pakchunk0_s20-windowsnoeditor-6ecf9af30740"
    (pak / "export" / "Icarus" / "Content" / GUN).parent.mkdir(parents=True)
    (pak / "export" / "Icarus" / "Content" / f"{GUN}.png").write_bytes(b"new png")
    (pak / "scan.json").write_text(json.dumps({GUN: "p2", MAT: "m2"}))
    (pak / "pixels.json").write_text(json.dumps({GUN: "x2"}))
    (pak / "not_textures.json").write_text("[]")
    (partials / "pakchunk0_s21-windowsnoeditor-0000").mkdir()  # a pak with nothing in scope

    monkeypatch.setattr(cli, "REPO_ROOT", repo)
    cli.main(["finalize", "--partials-dir", str(partials), "--build", "200", "--version", "V3.0.27.1"])

    plan = json.loads((repo / "queue" / "200" / "plan.json").read_text(encoding="utf-8"))
    assert [u["texture"] for u in plan["uploads"]] == [GUN]
    assert (repo / "queue" / "200" / plan["uploads"][0]["png"]).read_bytes() == b"new png"
    assert L.Ledger.load(repo / "ledger").textures[MAT].pak_sha1 == "m2"


def test_finalize_without_processor_output_is_a_no_op(tmp_path, monkeypatch, capsys):
    from assetsync import cli

    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)
    (tmp_path / "partials").mkdir()
    cli.main(["finalize", "--partials-dir", str(tmp_path / "partials"), "--build", "200", "--version", "V1"])
    assert "nothing to finalize" in capsys.readouterr().out
    assert not (tmp_path / "queue").exists()

# --- new textures, name clashes, resolve ----------------------------------------------------

FARMER = "Assets/2DArt/UI/Icons/T_Icon_Map_NPC_Farmer"
FARMER_TWIN = "Assets/2DArt/UI/Icons/MapIcons/T_Icon_Map_NPC_Farmer"
NEW = "Assets/2DArt/UI/Talents/Companion/T_TALENT_Gorge"


def pending(pixels="n1"):
    return L.TextureRecord(pak_sha1="q1", pixel_sha256=pixels, status=L.REVIEW, first_seen="100")


def test_title_key_matches_mediawiki():
    assert L.title_key("t_Icon_Map NPC_Farmer.png") == L.title_key("T Icon Map_NPC Farmer.png")
    assert L.title_key("T_ICON_currency_Wolf.png") != L.title_key("T_ICON_CURRENCY_Wolf.png")


def test_pending_new_texture_is_planned_again_without_a_pak_change():
    ledger = L.Ledger(textures={GUN: synced("p1", "x1"), NEW: pending()})
    assert L.pending_export(ledger) == [NEW]
    scanned = {GUN: "p1", NEW: "q1"}
    plan = L.plan_update(ledger, scanned, L.diff(ledger, scanned), {NEW: "n2"}, build="200", version=None)
    assert [n["texture"] for n in plan["new"]] == [NEW] and plan["new"][0]["pixel_sha256"] == "n2"


def test_unpublished_synced_upload_is_exported_again():
    ledger = L.Ledger(textures={GUN: synced("p1", "x2", wiki="x1")})
    assert L.pending_export(ledger) == [GUN]


def test_new_texture_clashing_with_a_synced_name_renames_both():
    ledger = L.Ledger(textures={FARMER: synced("p1", "x1")})
    ledger.textures[FARMER].wiki_file = "T_Icon_Map_NPC_Farmer.png"
    scanned = {FARMER: "p1", FARMER_TWIN: "q1"}
    plan = L.plan_update(ledger, scanned, L.diff(ledger, scanned), {FARMER_TWIN: "y1"}, build="200", version=None)
    assert plan["review"] == []
    assert plan["renames"] == [{"texture": FARMER, "from": "T_Icon_Map_NPC_Farmer.png",
                                "to": "T_Icon_Map_NPC_Farmer (Icons).png", "others": [FARMER_TWIN]}]
    assert [n["wiki_file"] for n in plan["new"]] == ["T_Icon_Map_NPC_Farmer (MapIcons).png"]
    assert ledger.textures[FARMER].wiki_file == "T_Icon_Map_NPC_Farmer.png"  # until publish moves it
    # The names stick: the next run plans nothing new for them.
    ledger.textures[FARMER].wiki_file, ledger.textures[FARMER].rename_to = "T_Icon_Map_NPC_Farmer (Icons).png", None
    again = L.plan_update(ledger, scanned, L.diff(ledger, scanned), {}, build="201", version=None)
    assert again["renames"] == [] and again["review"] == []


def test_disambiguated_names_stay_when_the_clash_goes_away():
    ledger = L.Ledger(textures={FARMER: synced("p1", "x1")})
    ledger.textures[FARMER].wiki_file = "T_Icon_Map_NPC_Farmer (Icons).png"
    plan = L.plan_update(ledger, {FARMER: "p1"}, L.diff(ledger, {FARMER: "p1"}), {}, build="300", version=None)
    assert plan["renames"] == [] and ledger.textures[FARMER].wiki_file == "T_Icon_Map_NPC_Farmer (Icons).png"


def test_removed_texture_does_not_cause_a_rename():
    ledger = L.Ledger(textures={FARMER: synced("p1", "x1"), FARMER_TWIN: synced("q1", "y1")})
    ledger.textures[FARMER].wiki_file = "T_Icon_Map_NPC_Farmer.png"
    ledger.textures[FARMER_TWIN].status = L.REMOVED
    plan = L.plan_update(ledger, {FARMER: "p1"}, L.diff(ledger, {FARMER: "p1"}), {}, build="300", version=None)
    assert plan["renames"] == []


def test_disambiguated_name_widens_when_parents_match():
    a, b = "Assets/2DArt/UI/A/Icons/T_X", "Assets/2DArt/UI/B/Icons/T_X"
    assert L.disambiguated_name(a) == "T_X (Icons).png"
    ledger = L.Ledger()
    plan = L.plan_update(ledger, {a: "p", b: "q"}, L.diff(ledger, {a: "p", b: "q"}), {a: "1", b: "2"},
                         build="1", version=None)
    assert sorted(n["wiki_file"] for n in plan["new"]) == ["T_X (A-Icons).png", "T_X (B-Icons).png"]


def test_two_new_textures_with_one_name_get_folder_names():
    ledger = L.Ledger()
    scanned = {FARMER: "p1", FARMER_TWIN: "q1"}
    plan = L.plan_update(ledger, scanned, L.diff(ledger, scanned), {FARMER: "a", FARMER_TWIN: "b"},
                         build="200", version=None)
    assert plan["review"] == [] and plan["renames"] == []
    assert sorted(n["wiki_file"] for n in plan["new"]) == [
        "T_Icon_Map_NPC_Farmer (Icons).png", "T_Icon_Map_NPC_Farmer (MapIcons).png"]


def test_synced_textures_sharing_a_file_are_split_up():
    ledger = L.Ledger(textures={FARMER: synced("p1", "x2", wiki="x1"), FARMER_TWIN: synced("q1", "y1")})
    for record in ledger.textures.values():
        record.wiki_file = "T_Icon_Map_NPC_Farmer.png"
    scanned = {FARMER: "p1", FARMER_TWIN: "q1"}
    plan = L.plan_update(ledger, scanned, L.diff(ledger, scanned), {}, build="200", version=None)
    # One of them takes the existing file to its new name; the other uploads under its own.
    assert [r["texture"] for r in plan["renames"]] == [FARMER_TWIN]  # its image is the one on the wiki
    assert [u["wiki_file"] for u in plan["uploads"]] == ["T_Icon_Map_NPC_Farmer (Icons).png"]
    assert plan["name_conflicts"] == []


def test_ledger_without_review_reason_loads_and_saves_compactly(tmp_path):
    import json

    (tmp_path / "textures.json").write_text(json.dumps({GUN: {"pak_sha1": "p1", "status": "synced"}}))
    ledger = L.Ledger.load(tmp_path)
    assert ledger.textures[GUN].review_reason is None
    ledger.textures[NEW] = pending()
    ledger.textures[NEW].review_reason = "name clash"
    ledger.save(tmp_path)
    saved = json.loads((tmp_path / "textures.json").read_text(encoding="utf-8"))
    assert "review_reason" not in saved[GUN] and saved[NEW]["review_reason"] == "name clash"


class FakeWiki:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def upload_file(self, name, data, *, ignore_warnings, comment, text):
        self.calls.append((name, ignore_warnings))
        return self.responses.pop(0)

    def page_exists(self, title):
        return True  # the category tree is already there


def new_batch(tmp_path, ledger):
    import json

    batch = tmp_path / "queue" / "200"
    (batch / "png").mkdir(parents=True)
    (batch / "png" / "x.png").write_bytes(b"png")
    plan = {"build": "200", "version": "V1", "uploads": [], "historical": [], "review": [],
            "new": [{"texture": NEW, "wiki_file": "T_TALENT_Gorge.png", "category": "Assets/2DArt/UI/Talents/Companion",
                     "pixel_sha256": "n1", "png": "png/x.png"}]}
    (batch / "plan.json").write_text(json.dumps(plan))
    return batch


def test_publish_uploads_new_texture_when_nothing_is_in_the_way(tmp_path):
    from assetsync import cli

    ledger = L.Ledger(textures={NEW: pending()})
    wiki = FakeWiki({"result": "Success"})
    review = []
    assert cli.publish_batch(new_batch(tmp_path, ledger), ledger, wiki, review) == 0
    assert wiki.calls == [("T_TALENT_Gorge.png", False)]
    record = ledger.textures[NEW]
    assert (record.status, record.wiki_file, record.wiki_pixel_sha256) == (L.SYNCED, "T_TALENT_Gorge.png", "n1")
    assert review == []


def test_publish_parks_new_texture_when_the_wiki_name_is_taken(tmp_path):
    from assetsync import cli

    ledger = L.Ledger(textures={NEW: pending()})
    wiki = FakeWiki({"result": "Warning", "warnings": {"exists": "T_TALENT_Gorge.png"}})
    review = []
    cli.publish_batch(new_batch(tmp_path, ledger), ledger, wiki, review)
    record = ledger.textures[NEW]
    assert record.status == L.REVIEW and "already exists" in record.review_reason
    assert len(wiki.calls) == 1 and "already exists" in review[0]
    assert L.pending_export(ledger) == []  # not retried every week


def test_publish_duplicate_of_a_game_texture_still_uploads(tmp_path):
    from assetsync import cli

    ledger = L.Ledger(textures={NEW: pending(), GUN: synced("p1", "x1")})
    wiki = FakeWiki({"result": "Warning", "warnings": {"duplicate": ["ITEM_Pistol_Handgun.png"]}},
                    {"result": "Success"})
    cli.publish_batch(new_batch(tmp_path, ledger), ledger, wiki, [])
    assert wiki.calls == [("T_TALENT_Gorge.png", False), ("T_TALENT_Gorge.png", True)]
    assert ledger.textures[NEW].status == L.SYNCED


def test_publish_duplicate_of_a_hand_upload_goes_to_review(tmp_path):
    from assetsync import cli

    ledger = L.Ledger(textures={NEW: pending()})
    wiki = FakeWiki({"result": "Warning", "warnings": {"duplicate": ["Gorge_talent.png"]}})
    review = []
    cli.publish_batch(new_batch(tmp_path, ledger), ledger, wiki, review)
    assert ledger.textures[NEW].status == L.REVIEW and "Gorge_talent.png" in review[0]


def test_resolve(tmp_path, monkeypatch):
    import pytest

    from assetsync import cli

    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)
    twin = pending("y1")
    twin.review_reason = "name clash"
    L.Ledger(textures={FARMER: synced("p1", "x1"), FARMER_TWIN: twin, NEW: pending()}).save(tmp_path / "ledger")
    ledger = L.Ledger.load(tmp_path / "ledger")
    ledger.textures[FARMER].wiki_file = "T_Icon_Map_NPC_Farmer.png"
    ledger.save(tmp_path / "ledger")

    with pytest.raises(SystemExit):  # the name belongs to the other texture
        cli.main(["resolve", FARMER_TWIN, "--upload"])
    cli.main(["resolve", FARMER_TWIN, "--upload", "--as", "T_Icon_Map_NPC_Farmer_MapIcons.png"])
    cli.main(["resolve", NEW, "--ignore"])
    ledger = L.Ledger.load(tmp_path / "ledger")
    twin = ledger.textures[FARMER_TWIN]
    assert (twin.status, twin.wiki_file, twin.wiki_pixel_sha256) == (L.SYNCED, "T_Icon_Map_NPC_Farmer_MapIcons.png", None)
    assert FARMER_TWIN in L.pending_export(ledger)  # exported and uploaded on the next run
    assert ledger.textures[NEW].status == L.IGNORED

    monkeypatch.setattr(cli, "current_sha1", lambda target, name: "sha-on-wiki")
    cli.main(["resolve", FARMER_TWIN, "--adopt", "--as", "T_Icon_Map_NPC_Farmer_MapIcons.png"])
    adopted = L.Ledger.load(tmp_path / "ledger").textures[FARMER_TWIN]
    assert (adopted.wiki_pixel_sha256, adopted.wiki_sha1) == ("y1", "sha-on-wiki")

# --- targets (one wiki + ledger + queue each) ------------------------------------------------


def test_finalize_for_test_target_uses_its_own_ledger_and_queue(tmp_path, monkeypatch):
    import json

    from assetsync import cli

    monkeypatch.delenv("ASSETSYNC_TARGET", raising=False)
    live_ledger = L.Ledger(textures={GUN: synced("p1", "x1")})
    live_ledger.save(tmp_path / "ledger")
    before = (tmp_path / "ledger" / "textures.json").read_text(encoding="utf-8")
    partials = tmp_path / "partials"
    (partials / "export" / "Icarus" / "Content" / GUN).parent.mkdir(parents=True)
    (partials / "export" / "Icarus" / "Content" / f"{GUN}.png").write_bytes(b"png")
    (partials / "scan.json").write_text(json.dumps({GUN: "p2"}))
    (partials / "pixels.json").write_text(json.dumps({GUN: "x2"}))

    monkeypatch.setattr(cli, "REPO_ROOT", tmp_path)
    cli.main(["finalize", "--target", "test", "--partials-dir", str(partials), "--build", "300", "--version", "V9"])

    # An empty test ledger sees the texture as new; the live ledger and queue are untouched.
    plan = json.loads((tmp_path / "queue-test" / "300" / "plan.json").read_text(encoding="utf-8"))
    assert [i["texture"] for i in plan["new"]] == [GUN]
    assert GUN in L.Ledger.load(tmp_path / "ledger-test").textures
    assert (tmp_path / "ledger" / "textures.json").read_text(encoding="utf-8") == before
    assert not (tmp_path / "queue").exists()


def test_target_defaults_to_live_and_follows_the_environment(monkeypatch):
    from assetsync import targets

    monkeypatch.delenv("ASSETSYNC_TARGET", raising=False)
    assert targets.default_target_name() == "live"
    monkeypatch.setenv("ASSETSYNC_TARGET", "test")
    assert targets.default_target_name() == "test"
    live, test = targets.TARGETS["live"], targets.TARGETS["test"]
    assert (live.ledger_dir, live.queue_dir, live.http_auth()) == ("ledger", "queue", None)
    assert (test.ledger_dir, test.queue_dir) == ("ledger-test", "queue-test")


def test_test_target_needs_http_auth(monkeypatch):
    import pytest

    from assetsync.targets import TARGETS
    from assetsync.wiki import MediaWikiError

    monkeypatch.setenv("ICARUS_TEST_WIKI_URL", "https://test.example")
    monkeypatch.delenv("ICARUS_TEST_HTTP_USERNAME", raising=False)
    monkeypatch.delenv("ICARUS_TEST_HTTP_PASSWORD", raising=False)
    with pytest.raises(MediaWikiError, match="ICARUS_TEST_HTTP_USERNAME"):
        TARGETS["test"].client(login=False)
    monkeypatch.setenv("ICARUS_TEST_HTTP_USERNAME", "gate")
    monkeypatch.setenv("ICARUS_TEST_HTTP_PASSWORD", "secret")
    assert TARGETS["test"].http_auth() == ("gate", "secret")


def test_http_auth_is_sent_on_every_request():
    import base64
    import io
    from types import MappingProxyType

    from assetsync.wiki import MediaWikiClient

    sent = []

    class Response(io.BytesIO):
        headers = MappingProxyType({"Content-Type": "application/json"})

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

    class Opener:
        def open(self, request, timeout):
            sent.append(request.get_header("Authorization"))
            return Response(b'{"query": {}}')

    client = MediaWikiClient("https://example.test/api.php", user_agent="t", http_auth=("gate", "secret"))
    client.opener = Opener()
    client.request({"action": "query"}, post=False)
    client.request({"action": "query"}, post=True)
    expected = "Basic " + base64.b64encode(b"gate:secret").decode()
    assert sent == [expected, expected]

    anonymous = MediaWikiClient("https://example.test/api.php", user_agent="t")
    anonymous.opener = Opener()
    anonymous.request({"action": "query"}, post=False)
    assert sent[-1] is None


# --- similarity check (targets with similar_db) ------------------------------------------

def test_psnr_identical_noisy_and_different():
    from assetsync.pixels import IDENTICAL_DB, psnr

    base = png([(100, 100, 100, 255)] * 64, size=(8, 8))
    noisy = png([(101, 100, 99, 255)] * 63 + [(104, 100, 100, 255)], size=(8, 8))
    redrawn = png([(200, 30, 30, 255)] * 64, size=(8, 8))
    assert psnr(base, base) == IDENTICAL_DB
    assert psnr(base, noisy) > 40 > psnr(base, redrawn)
    assert psnr(base, png([(100, 100, 100, 255)] * 2)) == 0.0  # size changed


def similarity_batch(tmp_path, items):
    import json

    batch = tmp_path / "queue" / "300"
    (batch / "png").mkdir(parents=True)
    uploads = []
    for texture, data in items:
        name = texture.rsplit("/", 1)[1] + ".png"
        (batch / "png" / name).write_bytes(data)
        uploads.append({"texture": texture, "wiki_file": name, "category": "c", "pixel_sha256": "new-" + name,
                        "png": f"png/{name}"})
    plan = {"build": "300", "version": None, "uploads": uploads, "new": [], "historical": [], "review": []}
    (batch / "plan.json").write_text(json.dumps(plan))
    return batch


class UploadRecorder:
    def __init__(self):
        self.uploaded = []

    def upload_file(self, name, data, **kwargs):
        self.uploaded.append(name)
        return {"result": "Success"}


def test_publish_keeps_wiki_files_that_look_the_same(tmp_path, monkeypatch):
    from assetsync import cli

    old = png([(100, 100, 100, 255)] * 64, size=(8, 8))
    noisy = png([(101, 100, 99, 255)] * 64, size=(8, 8))
    redrawn = png([(200, 30, 30, 255)] * 64, size=(8, 8))
    ledger = L.Ledger(textures={GUN: synced("p2", "new-ITEM_Pistol_Handgun.png", wiki="x1"),
                                FARMER: synced("q2", "new-T_Icon_Map_NPC_Farmer.png", wiki="y1")})
    batch = similarity_batch(tmp_path, [(GUN, noisy), (FARMER, redrawn)])
    downloads = []
    monkeypatch.setattr(cli, "file_info", lambda client, names: {n: {"url": n, "sha1": "s-" + n} for n in names})
    monkeypatch.setattr(cli, "download", lambda client, url, sha1: downloads.append(url) or old)

    # Dry run: nothing changes in the ledger, but the comparison is cached in the batch.
    assert cli.publish_batch(batch, ledger, None, [], reader=object(), similar_db=40.0) == 0
    assert ledger.textures[GUN].wiki_pixel_sha256 == "x1" and len(downloads) == 2

    wiki = UploadRecorder()
    assert cli.publish_batch(batch, ledger, wiki, [], similar_db=40.0) == 0
    assert len(downloads) == 2  # reused from similarity.json
    assert wiki.uploaded == ["T_Icon_Map_NPC_Farmer.png"]
    assert ledger.textures[GUN].wiki_pixel_sha256 == "new-ITEM_Pistol_Handgun.png"  # kept, not retried
    assert L.pending_export(ledger) == []


def test_publish_without_threshold_uploads_every_change(tmp_path, monkeypatch):
    from assetsync import cli

    noisy = png([(101, 100, 99, 255)] * 64, size=(8, 8))
    ledger = L.Ledger(textures={GUN: synced("p2", "x2", wiki="x1")})
    monkeypatch.setattr(cli, "file_info", lambda *a: (_ for _ in ()).throw(AssertionError("no wiki reads")))
    wiki = UploadRecorder()
    cli.publish_batch(similarity_batch(tmp_path, [(GUN, noisy)]), ledger, wiki, [])
    assert wiki.uploaded == ["ITEM_Pistol_Handgun.png"]


def test_moved_texture_keeps_its_wiki_file_and_is_not_marked_historical():
    old, new = "Assets/2DArt/UI/Hud/T_Example_A", "Assets/2DArt/UI/HUD/T_Example_A"
    ledger = L.Ledger(textures={old: synced("p1", "x1")})
    ledger.textures[old].wiki_file = "T_Example_A.png"
    ledger.textures[old].first_seen = "100"
    scanned = {new: "p2"}
    plan = L.plan_update(ledger, scanned, L.diff(ledger, scanned), {new: "x2"}, build="200", version="V2")
    assert plan["historical"] == [] and plan["new"] == [] and plan["review"] == []
    assert plan["moved"] == [{"from": old, "to": new, "wiki_file": "T_Example_A.png"}]
    assert old not in ledger.textures
    record = ledger.textures[new]
    assert (record.status, record.wiki_file, record.first_seen) == (L.SYNCED, "T_Example_A.png", "100")
    assert [u["texture"] for u in plan["uploads"]] == [new]  # pixels changed on the way


def test_removed_texture_without_a_successor_is_still_historical():
    ledger = L.Ledger(textures={GUN: synced("p1", "x1")})
    ledger.textures[GUN].wiki_file = "ITEM_Pistol_Handgun.png"
    other = "Assets/2DArt/UI/Other/T_Something_Else"
    scanned = {other: "q1"}
    plan = L.plan_update(ledger, scanned, L.diff(ledger, scanned), {other: "y1"}, build="200", version="V2")
    assert [h["texture"] for h in plan["historical"]] == [GUN] and plan["moved"] == []


def test_reads_are_paced_and_retried_after_a_rate_limit(monkeypatch):
    from assetsync import wiki

    client = wiki.MediaWikiClient("https://example.invalid/api.php", user_agent="t",
                                  min_read_interval_seconds=0.5, rate_limit_retry_seconds=1)
    sleeps, sent = [], []
    monkeypatch.setattr(wiki.time, "sleep", sleeps.append)
    answers = [wiki.MediaWikiRateLimitError("429", retry_after_seconds=7), {"ok": 1}]

    def fake(request):
        sent.append(request.full_url)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(client, "_request_json", fake)
    assert client.request({"action": "query"}, post=False) == {"ok": 1}
    assert 7 in sleeps  # honoured Retry-After
    assert all("maxlag=5" in url for url in sent) and len(sent) == 2


def test_game_version_from_version_json(tmp_path):
    import json

    from assetsync.cli import game_version

    f = tmp_path / "version.json"
    f.write_text(json.dumps({"Name": "Icarus", "Version": {"Major": 3, "Minor": 0, "Patch": 26,
                                                           "Changelist": 156677, "BuildType": "Shipping"}}))
    assert game_version(f) == "V3.0.26.156677"


# --- categories --------------------------------------------------------------------------

UI = "Assets/2DArt/UI"


def test_folder_renames_include_parent_folders():
    from assetsync.categories import folder_renames

    renames, problems = folder_renames([(f"{UI}/Hud/Sub", f"{UI}/HUD/Sub"), (f"{UI}/Hud", f"{UI}/HUD")])
    assert renames == {f"{UI}/Hud": f"{UI}/HUD", f"{UI}/Hud/Sub": f"{UI}/HUD/Sub"} and problems == []
    renames, problems = folder_renames([(f"{UI}/Old", f"{UI}/A"), (f"{UI}/Old", f"{UI}/B")])
    assert renames == {} and "moved to" in problems[0]


def test_category_rename_moves_the_page_when_everything_moves():
    from assetsync.categories import plan_categories

    wiki = {f"{UI}/Hud": {"File:T Example A.png", "File:T Example B.png"}, UI: set(), "Assets/2DArt": set()}
    moves = [("File:T Example A.png", f"{UI}/Hud", f"{UI}/HUD"),
             ("File:T Example B.png", f"{UI}/Hud", f"{UI}/HUD")]
    plan = plan_categories(set(), moves, lambda c: c in wiki, lambda c: wiki[c])
    assert plan.renames == [(f"{UI}/Hud", f"{UI}/HUD")] and plan.creates == [] and plan.review == []


def test_category_rename_waits_when_other_pages_remain():
    from assetsync.categories import plan_categories

    wiki = {f"{UI}/Hud": {"File:T Example A.png", "File:Hand upload.png"}, UI: set(), "Assets/2DArt": set()}
    moves = [("File:T Example A.png", f"{UI}/Hud", f"{UI}/HUD")]
    plan = plan_categories(set(), moves, lambda c: c in wiki, lambda c: wiki[c])
    assert plan.renames == [] and plan.creates == [f"{UI}/HUD"]
    assert "File:Hand upload.png" in plan.review[0]


def test_new_folder_creates_missing_categories_parents_first():
    from assetsync.categories import CATEGORY_PAGE, plan_categories

    existing = {"Assets/2DArt", UI}
    plan = plan_categories({f"{UI}/New/Deep"}, [], lambda c: c in existing, lambda c: set())
    assert plan.creates == [f"{UI}/New", f"{UI}/New/Deep"]
    assert CATEGORY_PAGE == "[[Category:{{BASEPAGENAME}}|{{SUBPAGENAME}}]]"


def test_category_links_are_case_sensitive_after_the_first_letter():
    from assetsync.filepage import has_category, keep_folder_category

    text = "== Licensing ==\n{{License|game}}\n\n[[Category:Assets/2DArt/UI/Hud|Example]]"
    assert has_category(text, f"{UI}/Hud") and not has_category(text, f"{UI}/HUD")
    assert has_category("[[category:assets/2DArt/UI/Hud]]", f"{UI}/Hud")
    assert keep_folder_category(text, f"{UI}/HUD").endswith("[[Category:Assets/2DArt/UI/HUD|Example]]")


# --- historical files whose image is back ------------------------------------------------

OLD_PATH = "Assets/2DArt/UI/Items/Item_Icons/Ores/T_ITEM_Example_Ore"
NEW_PATH = "Assets/2DArt/UI/Items/Item_Icons/Minerals/T_ITEM_Example_Ore"


def removed_record(texture_file="T_ITEM_Example_Ore.png"):
    record = synced("p0", "old", wiki="old")
    record.status, record.removed_in, record.wiki_file = L.REMOVED, "V3.0.35.159586", texture_file
    return record


def test_new_texture_takes_over_a_historical_file_with_its_name():
    ledger = L.Ledger(textures={OLD_PATH: removed_record()})
    scanned = {NEW_PATH: "p1"}
    plan = L.plan_update(ledger, scanned, L.diff(ledger, scanned), {NEW_PATH: "new"}, build="300", version="V4")
    assert plan["new"] == [] and plan["review"] == []
    assert [u["texture"] for u in plan["uploads"]] == [NEW_PATH]
    assert plan["revived"][0]["previous"] == OLD_PATH and plan["revived"][0]["removed_in"] == "V3.0.35.159586"
    assert plan["revived"][0]["previous_category"].endswith("/Ores")
    record = ledger.textures[NEW_PATH]
    assert (record.status, record.wiki_file) == (L.SYNCED, "T_ITEM_Example_Ore.png")
    assert ledger.textures[OLD_PATH].wiki_file is None and ledger.textures[OLD_PATH].status == L.REMOVED


def test_texture_back_at_the_same_path_is_uploaded_even_with_the_same_pixels():
    ledger = L.Ledger(textures={OLD_PATH: removed_record()})
    scanned = {OLD_PATH: "p2"}
    plan = L.plan_update(ledger, scanned, L.diff(ledger, scanned), {OLD_PATH: "old"}, build="300", version="V4")
    assert [u["texture"] for u in plan["uploads"]] == [OLD_PATH] and plan["revived"][0]["previous"] == OLD_PATH
    assert ledger.textures[OLD_PATH].status == L.SYNCED and ledger.textures[OLD_PATH].removed_in is None


def test_texture_parked_because_the_name_existed_is_revived_too():
    record = pending("new")
    record.review_reason = "`File:T_ITEM_Example_Ore.png` already exists on the wiki"
    ledger = L.Ledger(textures={OLD_PATH: removed_record(), NEW_PATH: record})
    plan = L.plan_update(ledger, {NEW_PATH: "p1"}, L.diff(ledger, {NEW_PATH: "p1"}), {}, build="300", version="V4")
    assert [r["texture"] for r in plan["revived"]] == [NEW_PATH]


def test_revive_file_page_drops_the_notice_and_moves_the_category():
    from assetsync.filepage import revive_file_page

    old = ("{{Historical content|Removed in [[Changelog:V3.0.35.159586]]}}\n== Licensing == \n{{License|game}}\n\n"
           "[[Category:Assets/2DArt/UI/Items/Item_Icons/Ores]]")
    new = revive_file_page(old, "Assets/2DArt/UI/Items/Item_Icons/Ores", "Assets/2DArt/UI/Items/Item_Icons/Minerals")
    assert "Historical" not in new and new.count("{{License|game}}") == 1
    assert new.endswith("[[Category:Assets/2DArt/UI/Items/Item_Icons/Minerals]]") and "Ores" not in new
    bare = revive_file_page("{{Historical content|Removed in [[Changelog:V1]]}}", "A/B", "A/C")
    assert bare.startswith("== Licensing ==\n{{License|game}}") and "[[Category:A/C]]" in bare


def test_publish_reuploads_revived_file_without_the_similarity_check(tmp_path, monkeypatch):
    import json

    from assetsync import cli

    ledger = L.Ledger(textures={OLD_PATH: removed_record()})
    scanned = {NEW_PATH: "p1"}
    plan = L.plan_update(ledger, scanned, L.diff(ledger, scanned), {NEW_PATH: "new"}, build="300", version="V4")
    batch = tmp_path / "queue" / "300"
    (batch / "png").mkdir(parents=True)
    (batch / "png" / "c.png").write_bytes(b"png")
    for item in plan["uploads"]:
        item["png"] = "png/c.png"
    (batch / "plan.json").write_text(json.dumps(plan))
    monkeypatch.setattr(cli, "file_info", lambda *a: (_ for _ in ()).throw(AssertionError("not compared")))

    class Wiki(UploadRecorder):
        text = "{{Historical content|Removed in [[Changelog:V3]]}}\n[[Category:Assets/2DArt/UI/Items/Item_Icons/Ores]]"
        def __init__(self):
            super().__init__()
            self.edits = []

        def page_exists(self, title):
            return True

        def fetch_page(self, title):
            from assetsync.wiki import WikiPage
            return WikiPage(title, True, self.text)

        def edit_page(self, title, text, summary, *, nocreate):
            self.edits.append((title, text))

    wiki, review = Wiki(), []
    assert cli.publish_batch(batch, ledger, wiki, review, similar_db=40.0) == 0
    assert wiki.uploaded == ["T_ITEM_Example_Ore.png"]
    assert "Historical" not in wiki.edits[0][1] and "Minerals" in wiki.edits[0][1]
    assert len(review) == 1 and "removed in V3.0.35.159586" in review[0]


def test_redirects_point_at_the_ledger_file_name():
    from assetsync.redirects import build_redirects

    entries = [("NPC_Fisher", "Chief Fisheries Officer Dunski", FARMER_TWIN)]
    names = {FARMER_TWIN: "T_Icon_Map_NPC_Farmer (MapIcons).png"}
    found = build_redirects("ITEM", entries, synced={FARMER_TWIN}, names=names)
    assert found.wanted == {"ITEM_Chief Fisheries Officer Dunski.png": "T_Icon_Map_NPC_Farmer (MapIcons).png"}
    plan = plan_redirects({"ITEM_Chief Fisheries Officer Dunski.png": "T_Icon_Map_NPC_Farmer.png"}, found.wanted)
    assert plan["retarget"][0]["previous"] == "T_Icon_Map_NPC_Farmer.png"


# --- name clashes: renaming the existing file ---------------------------------------------

def clash_batch(tmp_path):
    import json

    ledger = L.Ledger(textures={FARMER: synced("p1", "x1")},
                      redirects={"ITEM_Cultivation Specialist Henrickson.png": "T_Icon_Map_NPC_Farmer.png"})
    ledger.textures[FARMER].wiki_file = "T_Icon_Map_NPC_Farmer.png"
    scanned = {FARMER: "p1", FARMER_TWIN: "q1"}
    plan = L.plan_update(ledger, scanned, L.diff(ledger, scanned), {FARMER_TWIN: "y1"}, build="200", version="V2")
    batch = tmp_path / "queue" / "200"
    (batch / "png").mkdir(parents=True)
    (batch / "png" / "t.png").write_bytes(b"png")
    for item in plan["new"]:
        item["png"] = "png/t.png"
    (batch / "plan.json").write_text(json.dumps(plan))
    return ledger, batch


SHARED_PAGE = ("== Licensing ==\n{{License|game}}\n\n[[Category:Assets/2DArt/UI/Icons]]\n"
               "[[Category:Assets/2DArt/UI/Icons/MapIcons]]\n[[Category:NPC icons]]")


class RenameWiki:
    def __init__(self):
        self.moves, self.edits, self.uploads = [], [], []
        self.pages = {"File:ITEM Cultivation Specialist Henrickson.png":
                      "#REDIRECT [[File:T_Icon_Map_NPC_Farmer.png]]\n[[Category:Image Redirects]]",
                      "File:T Icon Map NPC Farmer.png": SHARED_PAGE}

    def page_exists(self, title):
        return "(" not in title  # the new names are free; categories exist

    def move_page(self, old, new, reason, *, leave_redirect=True):
        self.moves.append((old, new, leave_redirect))
        self.pages[new.replace("_", " ")] = self.pages.pop(old.replace("_", " "), "")

    def fetch_page(self, title):
        from assetsync.wiki import WikiPage
        title = title.replace("_", " ")  # like MediaWiki
        return WikiPage(title, title in self.pages, self.pages.get(title, ""))

    def edit_page(self, title, text, summary, *, nocreate):
        self.edits.append((title, text))
        self.pages[title.replace("_", " ")] = text

    def upload_file(self, name, data, **kwargs):
        self.uploads.append(name)
        return {"result": "Success"}


def patch_reads(monkeypatch):
    from assetsync import cli

    monkeypatch.setattr(cli, "redirects_to", lambda c, t: ["File:ITEM Cultivation Specialist Henrickson.png"])
    usage = {"File:T_Icon_Map_NPC_Farmer.png": {"Cultivation Specialist Henrickson", "Some Guide"},
             "File:ITEM Cultivation Specialist Henrickson.png": {"Cultivation Specialist Henrickson"}}
    monkeypatch.setattr(cli, "image_usage", lambda c, t: usage.get(t, set()))
    monkeypatch.setattr(cli, "file_info", lambda c, names: {})


def test_publish_dry_run_plans_the_rename_but_changes_nothing(tmp_path, monkeypatch, capsys):
    from assetsync import cli

    patch_reads(monkeypatch)
    ledger, batch = clash_batch(tmp_path)
    review = []
    cli.publish_batch(batch, ledger, None, review, reader=RenameWiki())
    out = capsys.readouterr().out
    assert "[dry run] rename File:T_Icon_Map_NPC_Farmer.png -> File:T_Icon_Map_NPC_Farmer (Icons).png" in out
    assert "re-point File:ITEM Cultivation Specialist Henrickson.png" in out
    assert ledger.textures[FARMER].wiki_file == "T_Icon_Map_NPC_Farmer.png"
    assert any("[[Some Guide]]" in line for line in review)  # links the old name directly


def test_publish_moves_the_file_and_repoints_its_redirects(tmp_path, monkeypatch):
    from assetsync import cli

    patch_reads(monkeypatch)
    ledger, batch = clash_batch(tmp_path)
    wiki, review = RenameWiki(), []
    assert cli.publish_batch(batch, ledger, wiki, review) == 0
    assert wiki.moves == [("File:T_Icon_Map_NPC_Farmer.png", "File:T_Icon_Map_NPC_Farmer (Icons).png", False)]
    assert ("File:ITEM Cultivation Specialist Henrickson.png",
                             "#REDIRECT [[File:T_Icon_Map_NPC_Farmer (Icons).png]]\n[[Category:Image Redirects]]") in wiki.edits
    assert wiki.uploads == ["T_Icon_Map_NPC_Farmer (MapIcons).png"]
    record = ledger.textures[FARMER]
    assert (record.wiki_file, record.rename_to) == ("T_Icon_Map_NPC_Farmer (Icons).png", None)
    assert ledger.redirects["ITEM_Cultivation Specialist Henrickson.png"] == "T_Icon_Map_NPC_Farmer (Icons).png"
    assert any("renamed from" in line for line in review) and any("[[Some Guide]]" in line for line in review)


def test_unfinished_rename_is_planned_again():
    ledger = L.Ledger(textures={FARMER: synced("p1", "x1"), FARMER_TWIN: synced("q1", "y1")})
    ledger.textures[FARMER].wiki_file = "T_Icon_Map_NPC_Farmer.png"
    ledger.textures[FARMER].rename_to = "T_Icon_Map_NPC_Farmer (Icons).png"
    ledger.textures[FARMER_TWIN].wiki_file = "T_Icon_Map_NPC_Farmer (MapIcons).png"
    scanned = {FARMER: "p1", FARMER_TWIN: "q1"}
    plan = L.plan_update(ledger, scanned, L.diff(ledger, scanned), {}, build="201", version=None)
    assert [(r["texture"], r["to"]) for r in plan["renames"]] == [(FARMER, "T_Icon_Map_NPC_Farmer (Icons).png")]


def test_display_name_redirect_ends_on_the_texture_its_item_uses(tmp_path, monkeypatch):
    """The item uses the MapIcons texture, while the shared file held the Icons one: the rename
    re-points the redirect to the moved file, then the redirect plan moves it to the right one."""
    import json

    from assetsync import cli
    from assetsync.redirects import build_redirects

    patch_reads(monkeypatch)
    ledger, batch = clash_batch(tmp_path)
    names = L.wiki_names(ledger)
    assert names[FARMER_TWIN] == "T_Icon_Map_NPC_Farmer (MapIcons).png"
    found = build_redirects("ITEM", [("NPC", "Cultivation Specialist Henrickson", FARMER_TWIN)], names=names)
    (batch / "redirects.json").write_text(json.dumps(plan_redirects(ledger.redirects, found.wanted)))
    wiki = RenameWiki()
    assert cli.publish_batch(batch, ledger, wiki, []) == 0
    page = wiki.pages["File:ITEM Cultivation Specialist Henrickson.png"]
    assert page.startswith("#REDIRECT [[File:T_Icon_Map_NPC_Farmer (MapIcons).png]]")
    assert ledger.redirects["ITEM_Cultivation Specialist Henrickson.png"] == "T_Icon_Map_NPC_Farmer (MapIcons).png"


def test_editor_redirect_to_a_renamed_shared_name_follows_the_game_data(tmp_path, monkeypatch):
    import json

    from assetsync import cli

    patch_reads(monkeypatch)
    ledger, batch = clash_batch(tmp_path)
    ledger.redirects.clear()  # made by an editor, not this tool
    wanted = {"ITEM_Cultivation Specialist Henrickson.png": "T_Icon_Map_NPC_Farmer (MapIcons).png"}
    (batch / "redirects.json").write_text(json.dumps(plan_redirects(ledger.redirects, wanted)))
    wiki = RenameWiki()
    wiki.pages["File:ITEM Unrelated.png"] = "#REDIRECT [[File:Something_Else.png]]"
    assert cli.publish_batch(batch, ledger, wiki, []) == 0
    assert wiki.pages["File:ITEM Cultivation Specialist Henrickson.png"].startswith(
        "#REDIRECT [[File:T_Icon_Map_NPC_Farmer (MapIcons).png]]")
    assert wiki.pages["File:ITEM Unrelated.png"] == "#REDIRECT [[File:Something_Else.png]]"


def test_keep_folder_category_drops_other_asset_folders_only():
    from assetsync.filepage import keep_folder_category

    icons, map_icons = f"{UI}/Icons", f"{UI}/Icons/MapIcons"
    assert keep_folder_category(SHARED_PAGE, icons) == (
        "== Licensing ==\n{{License|game}}\n\n[[Category:Assets/2DArt/UI/Icons]]\n[[Category:NPC icons]]")
    # not in its folder yet: the first other folder becomes it, keeping the sort key
    moved = "x\n[[Category:Assets/2DArt/UI/Hud|Example]]\n[[Category:Assets/2DArt/UI/Icons]]"
    assert keep_folder_category(moved, f"{UI}/HUD") == "x\n[[Category:Assets/2DArt/UI/HUD|Example]]"
    assert keep_folder_category("x", map_icons) == "x\n[[Category:Assets/2DArt/UI/Icons/MapIcons]]"
    done = "x\n[[Category:Assets/2DArt/UI/Icons]]"
    assert keep_folder_category(done, icons) == done


def test_renamed_file_keeps_only_its_own_folder_category(tmp_path, monkeypatch, capsys):
    from assetsync import cli

    patch_reads(monkeypatch)
    ledger, batch = clash_batch(tmp_path)
    cli.publish_batch(batch, ledger, None, [], reader=RenameWiki())
    assert "keep only Category:Assets/2DArt/UI/Icons (drop Category:Assets/2DArt/UI/Icons/MapIcons)" \
        in capsys.readouterr().out
    wiki = RenameWiki()
    assert cli.publish_batch(batch, ledger, wiki, []) == 0
    page = wiki.pages["File:T Icon Map NPC Farmer (Icons).png"]
    assert "Icons/MapIcons" not in page and "[[Category:NPC icons]]" in page


def test_test_wiki_address_and_login_come_from_secrets(monkeypatch):
    import pytest

    from assetsync.targets import TARGETS
    from assetsync.wiki import MediaWikiError

    test, live = TARGETS["test"], TARGETS["live"]
    monkeypatch.delenv("ICARUS_TEST_WIKI_URL", raising=False)
    with pytest.raises(MediaWikiError, match="ICARUS_TEST_WIKI_URL"):
        _ = test.api_url
    monkeypatch.setenv("ICARUS_TEST_WIKI_URL", "https://test.example/")
    assert test.api_url == "https://test.example/api.php"
    monkeypatch.setenv("ICARUS_TEST_WIKI_URL", "https://test.example/w/api.php")
    assert test.api_url == "https://test.example/w/api.php"
    assert test.label == "test" and "example" not in test.label  # never printed
    assert (test.username_env, test.password_env) == (live.username_env, live.password_env)
    assert live.api_url == "https://icarus.wiki.gg/api.php"


def test_download_errors_do_not_name_the_host():
    from assetsync.wikifiles import _shown

    assert _shown("https://secret.example/images/a/ab/T_X%28Y%29.png") == "/images/a/ab/T_X(Y).png"


# --- texture files under display-name redirect titles -------------------------------------

BORER = "Assets/2DArt/UI/Items/Item_Icons/Deployables/ITEM_Ice_Borer"
BORER_REDIRECT = {"ITEM_Ice Borer.png": "T_ITEM_Water_Borer.png"}


def borer_ledger():
    record = synced("p1", "x1")
    record.wiki_file = "ITEM_Ice_Borer.png"
    return L.Ledger(textures={BORER: record},
                    redirects={**BORER_REDIRECT, "ITEM_Water Borer.png": "ITEM_Ice_Borer.png"})


def test_texture_under_a_redirect_title_moves_to_its_folder_name():
    ledger = borer_ledger()
    renames = L.reserve_redirect_titles(ledger, ledger.redirects)
    assert renames == [{"texture": BORER, "from": "ITEM_Ice_Borer.png", "to": "ITEM_Ice_Borer (Deployables).png",
                        "others": [], "redirect": "ITEM_Ice Borer.png", "redirect_to": "T_ITEM_Water_Borer.png"}]
    assert ledger.textures[BORER].rename_to == "ITEM_Ice_Borer (Deployables).png"
    # planned again until it happens, with the same name
    assert L.reserve_redirect_titles(ledger, ledger.redirects)[0]["to"] == "ITEM_Ice_Borer (Deployables).png"
    # the pipeline plans it too
    scanned = {BORER: "p1"}
    plan = L.plan_update(ledger, scanned, L.diff(ledger, scanned), {}, build="300", version=None)
    assert [r["to"] for r in plan["renames"]] == ["ITEM_Ice_Borer (Deployables).png"]


def test_new_texture_named_like_a_redirect_takes_its_folder_name():
    ledger = L.Ledger(redirects=dict(BORER_REDIRECT))
    scanned = {BORER: "p1"}
    plan = L.plan_update(ledger, scanned, L.diff(ledger, scanned), {BORER: "x1"}, build="300", version=None)
    assert plan["new"][0]["wiki_file"] == "ITEM_Ice_Borer (Deployables).png" and not plan["renames"]


def test_a_redirect_to_the_texture_itself_reserves_nothing():
    ledger = borer_ledger()
    assert L.reserve_redirect_titles(ledger, {"ITEM_Ice Borer.png": "ITEM_Ice_Borer.png"}) == []
    assert ledger.textures[BORER].rename_to is None


def test_publish_moves_the_file_off_the_redirect_title_and_restores_the_redirect(tmp_path, monkeypatch, capsys):
    import json

    from assetsync import cli

    ledger = borer_ledger()
    renames = L.reserve_redirect_titles(ledger, ledger.redirects)
    batch = tmp_path / "queue" / "redirects-2026-12-04"
    batch.mkdir(parents=True)
    (batch / "plan.json").write_text(json.dumps({"build": batch.name, "version": None, "uploads": [], "new": [],
                                                 "historical": [], "review": [], "renames": renames}))
    wanted = {**BORER_REDIRECT, "ITEM_Water Borer.png": "ITEM_Ice_Borer (Deployables).png"}
    plan = plan_redirects({"ITEM_Water Borer.png": "ITEM_Ice_Borer.png"}, wanted)
    plan["create"][0]["after_move"] = True
    (batch / "redirects.json").write_text(json.dumps(plan))
    monkeypatch.setattr(cli, "redirects_to", lambda c, t: ["File:ITEM Water Borer.png"])
    monkeypatch.setattr(cli, "image_usage", lambda c, t: set())
    under = "#REDIRECT [[File:T_ITEM_Water_Borer.png]]\n[[Category:Image Redirects]]"

    wiki = RenameWiki()
    wiki.pages = {"File:ITEM Ice Borer.png": under,
                  "File:ITEM Water Borer.png": "#REDIRECT [[File:ITEM_Ice_Borer.png]]\n[[Category:Image Redirects]]"}
    cli.publish_batch(batch, ledger, None, [], reader=wiki)
    out = capsys.readouterr().out
    assert "[dry run] rename File:ITEM_Ice_Borer.png -> File:ITEM_Ice_Borer (Deployables).png" in out
    assert "make it a file page" in out and "then redirect File:ITEM_Ice Borer.png -> File:T_ITEM_Water_Borer.png" in out
    assert wiki.moves == [] and wiki.edits == []

    assert cli.publish_batch(batch, ledger, wiki, []) == 0
    assert wiki.moves == [("File:ITEM_Ice_Borer.png", "File:ITEM_Ice_Borer (Deployables).png", False)]
    assert wiki.pages["File:ITEM Ice Borer (Deployables).png"] == (
        "== Licensing ==\n{{License|game}}\n\n[[Category:Assets/2DArt/UI/Items/Item_Icons/Deployables]]")
    assert wiki.pages["File:ITEM Ice Borer.png"].startswith("#REDIRECT [[File:T_ITEM_Water_Borer.png]]")
    assert wiki.pages["File:ITEM Water Borer.png"].startswith("#REDIRECT [[File:ITEM_Ice_Borer (Deployables).png]]")
    record = ledger.textures[BORER]
    assert (record.wiki_file, record.rename_to) == ("ITEM_Ice_Borer (Deployables).png", None)
    assert ledger.redirects == {"ITEM_Ice Borer.png": "T_ITEM_Water_Borer.png",
                                "ITEM_Water Borer.png": "ITEM_Ice_Borer (Deployables).png"}


def test_redirect_waits_when_the_file_under_it_could_not_move(tmp_path, monkeypatch):
    import json

    from assetsync import cli

    ledger = borer_ledger()
    renames = L.reserve_redirect_titles(ledger, ledger.redirects)
    batch = tmp_path / "queue" / "r"
    batch.mkdir(parents=True)
    (batch / "plan.json").write_text(json.dumps({"build": "r", "version": None, "uploads": [], "new": [],
                                                 "historical": [], "review": [], "renames": renames}))
    plan = plan_redirects({}, dict(BORER_REDIRECT))
    plan["create"][0]["after_move"] = True
    (batch / "redirects.json").write_text(json.dumps(plan))
    monkeypatch.setattr(cli, "redirects_to", lambda c, t: [])
    monkeypatch.setattr(cli, "image_usage", lambda c, t: set())
    wiki = RenameWiki()
    wiki.page_exists = lambda title: True  # the folder name is taken: the move is blocked
    wiki.pages = {"File:ITEM Ice Borer.png": "#REDIRECT [[File:T_ITEM_Water_Borer.png]]"}
    review = []
    cli.publish_batch(batch, ledger, wiki, review)
    assert wiki.moves == [] and wiki.edits == []
    assert ledger.textures[BORER].rename_to  # tried again next run
    assert ledger.redirects["ITEM_Ice Borer.png"] == "T_ITEM_Water_Borer.png"  # unchanged
    assert any("the name is taken" in line for line in review)


def test_revival_edits_the_file_where_a_name_clash_moved_it(tmp_path, monkeypatch):
    """Same batch: the revived file was moved to its folder name first, so the notice is removed
    there, not at the old title."""
    import json

    from assetsync import cli

    ledger = L.Ledger(textures={OLD_PATH: removed_record()})
    scanned = {NEW_PATH: "p1"}
    plan = L.plan_update(ledger, scanned, L.diff(ledger, scanned), {NEW_PATH: "new"}, build="300", version="V4")
    moved = "T_ITEM_Example_Ore (Minerals).png"
    ledger.textures[NEW_PATH].wiki_file = moved  # what the clash rename earlier in the batch did
    batch = tmp_path / "queue" / "300"
    (batch / "png").mkdir(parents=True)
    (batch / "png" / "c.png").write_bytes(b"png")
    for item in plan["uploads"]:
        item["png"], item["wiki_file"] = "png/c.png", moved
    (batch / "plan.json").write_text(json.dumps(plan))
    monkeypatch.setattr(cli, "file_info", lambda *a: {})

    class Wiki(UploadRecorder):
        def __init__(self):
            super().__init__()
            self.edits = []

        def page_exists(self, title):
            return True

        def fetch_page(self, title):
            from assetsync.wiki import WikiPage
            return WikiPage(title, True, "{{Historical content|Removed in [[Changelog:V3]]}}\n[[Category:X]]")

        def edit_page(self, title, text, summary, *, nocreate):
            self.edits.append((title, text))

    wiki = Wiki()
    assert cli.publish_batch(batch, ledger, wiki, [], similar_db=40.0) == 0
    assert [t for t, _ in wiki.edits] == [f"File:{moved}"]
