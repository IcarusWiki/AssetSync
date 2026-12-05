"""Wikitext for asset file pages, matching the conventions already used on icarus.wiki.gg."""

from __future__ import annotations

import re

REDIRECT_CATEGORY = "Image Redirects"


def new_file_page(category: str) -> str:
    return f"== Licensing ==\n{{{{License|game}}}}\n\n[[Category:{category}]]"


def _category_pattern(category: str) -> re.Pattern[str]:
    # MediaWiki treats spaces and underscores in titles as the same character, and only the
    # first letter of a title as case-insensitive (Hud and HUD are different categories).
    words = [re.escape(w) for w in re.split(r"[ _]+", category.strip())]
    name = r"[ _]+".join(words)
    if name[:1].isalpha():
        name = f"[{name[0].upper()}{name[0].lower()}]" + name[1:]
    return re.compile(r"\[\[\s*(?i:category)\s*:\s*" + name + r"\s*(\|[^\]]*)?\]\]")


def has_category(text: str, category: str) -> bool:
    return bool(_category_pattern(category).search(text))


def ensure_category(text: str, category: str) -> str:
    if has_category(text, category):
        return text
    return text.rstrip() + f"\n[[Category:{category}]]"


def replace_category(text: str, old: str, new: str) -> str:
    """Move a page from one category to another, keeping its sort key."""
    pattern = _category_pattern(old)
    if pattern.search(text) and not has_category(text, new):
        return pattern.sub(lambda m: f"[[Category:{new}{m.group(1) or ''}]]", text, count=1)
    return ensure_category(pattern.sub("", text).rstrip(), new) if pattern.search(text) else ensure_category(text, new)


ASSET_TREE = "Assets/"
_ANY_CATEGORY = re.compile(r"\[\[\s*(?i:category)\s*:\s*([^\]|]+?)\s*(\|[^\]]*)?\]\]\n?")


def _category_key(name: str) -> str:
    name = " ".join(name.replace("_", " ").split())
    return name[:1].upper() + name[1:]


def folder_categories(text: str, tree: str = ASSET_TREE) -> list[str]:
    """The asset-folder categories (``Assets/...``) a page is in, as written."""
    root = _category_key(tree)
    return [m.group(1) for m in _ANY_CATEGORY.finditer(text) if _category_key(m.group(1)).startswith(root)]


def keep_folder_category(text: str, category: str, tree: str = ASSET_TREE) -> str:
    """File a page under the texture's current folder only (user rule, 2026-12-03).

    Every other asset-folder category is dropped. The current one is added if missing, in the
    place and with the sort key of the first one dropped. Categories outside the asset tree
    (anything an editor added by topic) are left alone."""
    own, root = _category_key(category), _category_key(tree)
    has_own = any(_category_key(c) == own for c in folder_categories(text, tree))
    placed = False

    def swap(m: re.Match[str]) -> str:
        nonlocal placed
        name = _category_key(m.group(1))
        if not name.startswith(root) or name == own:
            return m.group(0)
        if has_own or placed:
            return ""
        placed = True
        return f"[[Category:{category}{m.group(2) or ''}]]" + ("\n" if m.group(0).endswith("\n") else "")

    result = _ANY_CATEGORY.sub(swap, text)
    if result != text:
        result = result.rstrip()
    return ensure_category(result, category)


HISTORICAL = re.compile(r"\{\{\s*Historical[ _]content\b[^}]*\}\}\n?", re.IGNORECASE)
LICENSE = re.compile(r"\{\{\s*License\b", re.IGNORECASE)
LICENSE_SECTION = "== Licensing ==\n{{License|game}}"
NO_LICENSE_CATEGORY = "Files without License template"


def revive_file_page(text: str, old_category: str, new_category: str) -> str:
    """A historical file whose image is back in the game: drop {{Historical content}}, make sure
    the standard license is there, and file it under the texture's current folder only."""
    body = HISTORICAL.sub("", text).strip()
    if not LICENSE.search(body):
        body = LICENSE_SECTION + (f"\n\n{body}" if body else "")
    return keep_folder_category(body, new_category)


def mark_historical(text: str, version: str) -> str:
    """Add {{Historical content}} to the top of a file page, once."""
    if re.search(r"\{\{\s*Historical[ _]content\b", text, re.IGNORECASE):
        return text
    label = version if version.upper().startswith("V") else f"V{version}"
    template = f"{{{{Historical content|Removed in [[Changelog:{label}]]}}}}"
    return f"{template}\n{text.lstrip()}"


def redirect_page(target_file: str) -> str:
    return f"#REDIRECT [[File:{target_file}]]\n[[Category:{REDIRECT_CATEGORY}]]"


def redirect_target(text: str) -> str | None:
    match = re.match(r"\s*#REDIRECT\s*\[\[\s*(?:File|Image)\s*:\s*([^\]|#]+)", text, re.IGNORECASE)
    return match.group(1).strip() if match else None


def retarget_redirect(text: str, new_file: str) -> str:
    """Point an existing file redirect at ``new_file``, keeping everything else (categories)."""
    return re.sub(
        r"^(\s*#REDIRECT\s*\[\[\s*)(?:File|Image)\s*:\s*[^\]|#]+",
        lambda m: f"{m.group(1)}File:{new_file}",
        text,
        count=1,
        flags=re.IGNORECASE,
    )


# --- page repair (user request, 2026-12-05) -------------------------------------------------

def _add_license(text: str) -> str:
    """Add the standard license section after the page body, before its trailing categories."""
    text = _category_pattern(NO_LICENSE_CATEGORY).sub("", text).rstrip()
    lines = text.split("\n") if text else []
    split = len(lines)
    while split and (not lines[split - 1].strip() or _ANY_CATEGORY.fullmatch(lines[split - 1].strip())):
        split -= 1
    body = "\n".join(lines[:split]).rstrip()
    categories = "\n".join(line for line in lines[split:] if line.strip())
    page = f"{body}\n{LICENSE_SECTION}" if body else LICENSE_SECTION
    return f"{page}\n\n{categories}" if categories else page


def repair_file_page(text: str, category: str, *, removed_in: str | None = None) -> tuple[str, list[str]]:
    """The file page as AssetSync's conventions want it, and what changed.

    A current file (``removed_in`` None) has no historical notice; a removed one has one. Both
    have the standard license and sit in their texture's folder category only (its last folder,
    for a removed texture). Everything else on the page (a summary, topic categories, sort
    keys) is kept. A page that is already right comes back unchanged, with no reasons."""
    reasons = []
    if removed_in is None:
        fixed = HISTORICAL.sub("", text)
        if fixed != text:
            reasons.append("historical notice removed")
            text = fixed.strip()
    elif not HISTORICAL.search(text):
        text = mark_historical(text, removed_in)
        reasons.append("historical notice added")
    if not LICENSE.search(text):
        text = _add_license(text)
        reasons.append("license added")
    if not folder_categories(text):
        text = f"{text.rstrip()}\n\n[[Category:{category}]]"  # the standard layout: a blank line before it
        reasons.append("folder category")
    fixed = keep_folder_category(text, category)
    if fixed != text:
        reasons.append("folder category")
        text = fixed
    return text, reasons


def repair_redirect_page(text: str) -> tuple[str, list[str]]:
    """A display-name redirect belongs in Category:Image Redirects; its target is never touched."""
    if has_category(text, REDIRECT_CATEGORY):
        return text, []
    return ensure_category(text, REDIRECT_CATEGORY), ["Image Redirects category"]
