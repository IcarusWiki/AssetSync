# AssetSync

Keeps the game images on [icarus.wiki.gg](https://icarus.wiki.gg) in step with Icarus. It covers every
texture under `Assets/2DArt/UI`, which the wiki files under
[Category:Assets/2DArt/UI](https://icarus.wiki.gg/wiki/Category:Assets/2DArt/UI).

## How it works

```
IcarusWiki/Data  (weekly Steam poll)
  ├─ pakchunk0_s20 processor ── assetsync processor
  │     per-file SHA1s from the pak headers → only changed textures are decoded (Ue4Export)
  ├─ assetsync finalizer ── assetsync finalize → commits ledger/ + queue/<build>/ here
  └─ "icarus-updated" dispatch ── redirects.yml → queue/redirects-<date>/
AssetSync
  └─ publish.yml: dry run in the job summary → reviewer approves "wiki-live" → bot edits the wiki
```

- **The ledger** (`ledger/textures.json`) holds, for each texture, its pak fingerprint and a hash of its
  visible pixels, plus the pixel hash of what the wiki currently has. Colour under fully transparent pixels is
  ignored, because exporters disagree about it.
- **Re-cooked but identical** textures (new pak bytes, same pixels) are recorded and not uploaded.
- **Changed** textures are uploaded over `File:<TextureName>.png`. MediaWiki keeps the old version in the file history.
- **New** textures are uploaded as `File:<TextureName>.png`, but only when nothing is in the way. The upload
  runs with MediaWiki's warnings on. A texture goes to the review issue instead when:
  - another texture already has, or wants, the same file name (e.g. `Icons/T_Icon_Map_NPC_Farmer` and
    `Icons/MapIcons/T_Icon_Map_NPC_Farmer`);
  - the file already exists on the wiki (e.g. an editor uploaded it by hand);
  - a file of that name was deleted before;
  - the same image is on the wiki under a name that isn't a game texture.

  An identical image under another *texture's* name doesn't block the upload, since every texture gets its own file.
  The dry run shows which new files already exist on the wiki. A texture waiting for its upload is exported again on
  every run until the upload lands.
- **Review** decisions: `python -m assetsync resolve <texture> --upload [--as NAME.png] | --adopt | --ignore`, then
  commit `ledger/`.
  - `--upload` overwrites, or uploads under the `--as` name.
  - `--adopt` takes the existing wiki file as this texture.
  - `--ignore` never uploads it.
- **Removed** textures get `{{Historical content|Removed in [[Changelog:V…]]}}`. Files are never deleted.
- **Display-name redirects** `File:<PREFIX>_<DisplayName>.png` → `File:<TextureName>.png`:
  - `ITEM_` for every `D_Itemable` row (keeps `{{Item icon}}` working);
  - `ACH_` for every Steam achievement in `D_Accolades`, e.g. `ACH_Survival 101.png` → `T_ACH_1_Survival101_Complete.png`.
    Ribbons and medals are excluded.
  - `CRE_` for every bestiary creature (`Module:Link icon`): its vestige (the `<Name> Vestige` item, or the one
    trophy its creatures drop), else the bestiary image. A group whose creatures drop several vestiges (Chicken,
    Dog, …) gets the bestiary image plus a review entry, so the module can be given an override.

  Renamed items get a new redirect, and the old one is kept. An existing page set up differently by an editor is never
  overwritten. An `ACH_`/`CRE_` redirect whose texture isn't on the wiki yet goes to the review issue instead
  (`ledger/redirect_review.json` remembers what was already reported).

New file pages use `== Licensing ==`, `{{License|game}}` and `[[Category:Assets/2DArt/UI/<folder>]]`.

## Setup (repo admins)

- Org secrets: `WIKIGG_BOT_USERNAME`, `WIKIGG_BOT_APP_PASSWORD` (a `Special:BotPasswords` login for the bot account,
  with grants for high-volume editing, editing, creating pages, and uploading/replacing files).
- Environment `wiki-live` with required reviewers.
- In IcarusWiki/Data: a processor for `pakchunk0_s20`, an `assetsync` consumer finalizer, and `AssetSync` in the
  consumer dispatch list.

## Local use

```powershell
python -m venv .venv; .\.venv\Scripts\pip install -e ".[dev]"
.\.venv\Scripts\python -m pytest
.\.venv\Scripts\python -m assetsync scan "D:\...\Icarus\Content\Paks\pakchunk0_s20-WindowsNoEditor.pak" --out s20.json
.\.venv\Scripts\python -m assetsync publish            # dry run of whatever is queued
```

### Targets

Each wiki has its own ledger and queue, because the wiki-side state (what each file shows, which redirects
exist) belongs to one wiki. Pick one with `--target` on any command, or set `ASSETSYNC_TARGET`.

| Target | Wiki | Folders | Login |
|---|---|---|---|
| `live` (default, CI) | icarus.wiki.gg | `ledger/`, `queue/` | `WIKIGG_USERNAME`, `WIKIGG_APP_PASSWORD` |
| `test` | the secret `ICARUS_TEST_WIKI_URL` | `ledger-test/`, `queue-test/` | the same account as live, plus the HTTP gate `ICARUS_TEST_HTTP_USERNAME`/`_PASSWORD` |

The test wiki's address is kept out of the code and the logs: it is only read from
`ICARUS_TEST_WIKI_URL` (the site's base URL or its `api.php`). It can't be read anonymously,
so its dry runs log in too.

A target can set `similar_db` (targets.py). Before re-uploading a changed texture, publish
then compares it with the wiki's current file and keeps that file when the two look the
same (PSNR at or above the threshold). The comparison is cached per batch in
`similarity.json`. `test` uses 40 dB: re-encoding noise is invisible (40–60 dB) while redrawn
art lands below ~38 dB. `live` uploads every pixel change.

### What publish keeps in step

- **Moves.** A texture that moved to another folder keeps its wiki file; the file page is
  filed under the new folder's category only. Other `Assets/...` folder categories on the
  page are dropped; categories outside that tree are left alone.
- **Categories.** A new folder gets its category page, `[[Category:{{BASEPAGENAME}}|{{SUBPAGENAME}}]]`,
  which files it under its parent, sorted by its own name. A renamed folder (inferred from
  moved textures, e.g. `Hud` -> `HUD`) has its category page moved without a redirect,
  but only if everything in it is moving too; otherwise it goes to review.
- **Removals.** A texture gone from the game gets `{{Historical content|Removed in [[Changelog:V...]]}}`.
  The version is the build's own (`--version-file` / `ICARUS_VERSION_FILE`, else `--version`,
  else the latest changelog page), even if that changelog page doesn't exist yet.
- **Revivals.** A texture whose wiki name belongs to a historical file is uploaded over it
  without review: the notice is removed, the standard license added, the category set. It is
  listed in the review checklist afterwards.
- **Name clashes.** Textures that share a name in different folders each get
  `<name> (<parent folder>).png` (more folders, joined by `-`, if the parents match too). A
  file already on the wiki under the shared name is moved to its new name without a
  redirect, every redirect to it is re-pointed, and pages that link it directly are listed
  for review. Names stay once given.
- **Rate limits.** Reads and downloads are paced (0.5 s), writes too (2 s); every API call
  sends `maxlag`, and HTTP 429 / `ratelimited` / `maxlag` answers are retried after the
  server's `Retry-After`.
