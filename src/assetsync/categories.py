"""Keep the Assets/... category tree in step with the game's folders.

Every asset folder has a category (``category_for``). Category pages use
``[[Category:{{BASEPAGENAME}}|{{SUBPAGENAME}}]]`` (subpages are on for the Category
namespace), which files each one under its parent folder, sorted by its own name, and keeps
doing so after a rename.

- A folder that appears gets its category, plus any missing parent categories.
- A folder that is renamed (inferred from moved textures, e.g. Hud -> HUD) has its
  category page moved without leaving a redirect, but only if everything in the old
  category is moving with it. Otherwise the new category is created and a human decides.
- A moved texture's file page swaps the old category for the new one.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from .ledger import title_key

CATEGORY_PAGE = "[[Category:{{BASEPAGENAME}}|{{SUBPAGENAME}}]]"
# Categories this shallow are never created: the tree's root ("Assets") is maintained by hand.
MIN_CREATE_DEPTH = 2


def key(category: str) -> str:
    """How MediaWiki names the category page (underscores are spaces, first letter capitalised)."""
    return title_key(category)


def ancestors(category: str) -> list[str]:
    """Parent categories, nearest first, down to MIN_CREATE_DEPTH parts."""
    parts = category.split("/")
    return ["/".join(parts[:k]) for k in range(len(parts) - 1, MIN_CREATE_DEPTH - 1, -1)]


def folder_renames(moves: Iterable[tuple[str, str]]) -> tuple[dict[str, str], list[str]]:
    """Infer renamed folders from (old category, new category) pairs of moved textures.

    Moving A/Hud/Sub/x to A/HUD/Sub/x renames A/Hud/Sub and A/Hud. Returns
    ({old: new}, problems); an old folder whose files went to several places is a problem,
    not a rename.
    """
    seen: dict[str, set[str]] = {}
    for old, new in moves:
        if key(old) == key(new):
            continue
        o, n = old.split("/"), new.split("/")
        seen.setdefault(old, set()).add(new)
        for k in range(1, min(len(o), len(n))):
            if o[-k:] != n[-k:] or key("/".join(o[:-k])) == key("/".join(n[:-k])):
                break
            seen.setdefault("/".join(o[:-k]), set()).add("/".join(n[:-k]))
    renames, problems = {}, []
    for old, news in sorted(seen.items()):
        if len({key(n) for n in news}) == 1:
            renames[old] = next(iter(news))
        else:
            problems.append(f"Category:{old}: its files moved to " + ", ".join(f"Category:{n}" for n in sorted(news)))
    return renames, problems


@dataclass
class CategoryPlan:
    renames: list[tuple[str, str]] = field(default_factory=list)  # (old, new), parents first
    creates: list[str] = field(default_factory=list)              # parents first
    review: list[str] = field(default_factory=list)


def plan_categories(
    needed: Iterable[str],
    moves: list[tuple[str, str, str]],
    exists: Callable[[str], bool],
    members: Callable[[str], set[str]],
) -> CategoryPlan:
    """``needed``: categories that files will be in. ``moves``: (file title, old category,
    new category). ``exists``/``members`` answer from the wiki, by category name; member
    titles are as MediaWiki reports them ("File:T X.png", "Category:...")."""
    plan = CategoryPlan()
    candidates, plan.review = folder_renames((old, new) for _, old, new in moves)
    moving_files = {title for title, old, new in moves if key(old) != key(new)}
    renamed: dict[str, str] = {}  # key(new) -> old, for renames that go ahead
    for old, new in sorted(candidates.items(), key=lambda item: item[0].count("/")):
        if not exists(old):
            continue  # nothing to move; the new category is created below if needed
        if exists(new):
            plan.review.append(f"Category:{old} -> Category:{new}: both exist; merge them by hand")
            continue
        moving = moving_files | {f"Category:{key(c)}" for c in candidates}
        staying = sorted(members(old) - moving)
        if staying:
            plan.review.append(
                f"Category:{old} -> Category:{new}: not renamed, still holds " + ", ".join(staying[:5])
                + (f" and {len(staying) - 5} more" if len(staying) > 5 else "")
            )
            continue
        plan.renames.append((old, new))
        renamed[key(new)] = old

    wanted: dict[str, str] = {}
    for category in [*needed, *(new for _, _, new in moves)]:
        for c in [category, *ancestors(category)]:
            wanted.setdefault(key(c), c)
    for k, category in sorted(wanted.items(), key=lambda item: item[0].count("/")):
        if category.count("/") + 1 >= MIN_CREATE_DEPTH and k not in renamed and not exists(category):
            plan.creates.append(category)
    return plan
