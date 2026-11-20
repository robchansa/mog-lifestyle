"""The launch line-up: three tees, listed first (Rob, 2026-11-18).

Rob asked for every existing product listing to come down and for these three
tees to go up, shown first and in this order.  Product rows live in each
server's own database, not in git, so this step makes the change wherever the
code runs:

* it runs from `run.py`, so the deploy's `run.py --migrate` applies it to the
  live store, and starting the local server applies it locally;
* it runs once per database: an audit-log marker records that it happened,
  so later edits, renames, price changes or archiving in the admin stick and
  nothing comes back on the next deploy;
* it archives (never deletes) whatever was still listed, so past orders keep
  their products and any one can be listed again from its admin page.

Each step has its own marker, so a step added later still reaches a database
where the earlier ones already ran:

1. MARKER: archive the old listings; add the three tees under Women.
2. MEN_MARKER: add the Gym Tee under Men too, with the men's photos (shown
   in the Men carousel).  A separate listing, so its stock is counted
   separately from the Women's Gym Tee.
3. SIZES_MARKER: sizes are S, M, L and XL only (Rob, 2026-11-18).  Steps 1
   and 2 now create just those; this removes the XXL that earlier versions
   created, unless it is held in someone's checkout.
4. PHOTOS_MARKER: front photos for the women's Gym Tee and the mog street
   tee (Rob, 2026-11-18), added after each one's current photo so the shop
   cards keep their picture.  Steps 1 and 2 now create every photo; this
   adds any missing to listings an earlier version created.  Products with
   more than one photo show them in the sliding photo carousel.

Stock is a placeholder (`STOCK_PER_SIZE`) until real preorder quantities are
set in Admin -> Inventory.
"""
from __future__ import annotations

from typing import Any

from . import catalog, db
from .security import audit

MARKER = "catalog.launch_lineup"
MEN_MARKER = "catalog.launch_lineup.men"
SIZES_MARKER = "catalog.launch_lineup.sizes"
PHOTOS_MARKER = "catalog.launch_lineup.photos"
SIZES = ("S", "M", "L", "XL")
RETIRED_SIZES = ("XXL",)
STOCK_PER_SIZE = 20
# Each department's tee category, as the seed defines it.
WOMEN = {"slug": "womens-oversized-tees", "title": "Oversized T-Shirts",
         "department": "women", "position": 1}
MEN = {"slug": "mens-oversized-tees", "title": "Oversized T-Shirts",
       "department": "men", "position": 1}

_GYM_TEE: dict[str, Any] = {
    "title": "Gym Tee",
    "price_cents": 4498,
    "color": "Slate Blue",
    "subtitle": "Slate blue · back print",
    "description": "Slate blue with the MOG logotype printed big across "
                   "the back in deep plum. Roomy through the body with a "
                   "dropped shoulder, for training days and everything after.",
    "details": "MOG logotype across the back\nSlate blue with plum print\n"
               "Relaxed fit, dropped shoulder\nCrew neck",
}

# Under Women (Rob moved them there), in the order Rob gave.
TEES: tuple[dict[str, Any], ...] = (
    {**_GYM_TEE, "sku": "GYM",
     "images": "/static/img/gym-tee-back.jpg\n/static/img/gym-tee-front.jpg"},
    {
        "title": "moglifestyle tee",
        "sku": "MLT",
        "price_cents": 4877,
        "color": "White",
        "subtitle": "White · chest print",
        "description": "Clean white with the MOG Lifestyle logo printed bold "
                       "across the chest in black.",
        "details": "MOG Lifestyle logo across the chest\nWhite with black print\n"
                   "Relaxed fit, dropped shoulder\nCrew neck",
        "images": "/static/img/moglifestyle-tee-front.jpg",
    },
    {
        "title": "mog street tee",
        "sku": "STR",
        "price_cents": 4792,
        "color": "Black",
        "subtitle": "Black · back print",
        "description": "Black with the MOG logotype and “it’s a "
                       "lifestyle” printed across the back in white. Made "
                       "for the street as much as the gym.",
        "details": "MOG logotype and “it’s a lifestyle” across "
                   "the back\nBlack with white print\nCrew neck",
        "images": "/static/img/mog-street-tee-back.jpg\n"
                  "/static/img/mog-street-tee-front.jpg",
    },
)


def applied() -> bool:
    return bool(db.scalar("SELECT 1 FROM audit_log WHERE action = ? LIMIT 1",
                          (MARKER,), 0))


# Under Men: the same Gym Tee, photographed on a man, front then back.
MENS_TEES: tuple[dict[str, Any], ...] = (
    {**_GYM_TEE, "slug": "mens-gym-tee", "sku": "GYM-MEN",
     "images": "/static/img/gym-tee-men-front.jpg\n"
               "/static/img/gym-tee-men-back.jpg"},
)


def applied(marker: str = MARKER) -> bool:
    return bool(db.scalar("SELECT 1 FROM audit_log WHERE action = ? LIMIT 1",
                          (marker,), 0))


def apply() -> dict[str, list[str]] | None:
    """Apply whichever steps have not run here yet.  None if all have."""
    added: list[str] = []
    archived: list[str] = []
    removed: list[str] = []
    photos: list[str] = []
    with db.tx():        # BEGIN IMMEDIATE: two processes cannot both get here
        if not applied(MARKER):
            archived = catalog.archive_all_products()
            # Featured order is featured DESC, position ASC: positions below
            # the seed's (which start at 0) keep these first even if older
            # products are listed again.
            women = _add(TEES, WOMEN, first_position=-len(TEES))
            added += women
            audit(MARKER, subject=f"{len(women)} added, {len(archived)} archived",
                  detail=(f"added: {', '.join(women)}; "
                          f"archived: {', '.join(archived) or 'none'}")[:2000])
        if not applied(MEN_MARKER):
            men = _add(MENS_TEES, MEN, first_position=0)
            added += men
            audit(MEN_MARKER, subject=f"{len(men)} added",
                  detail=f"added: {', '.join(men)}")
        if not applied(SIZES_MARKER):
            removed = _remove_retired_sizes()
            audit(SIZES_MARKER, subject=f"{len(removed)} sizes removed",
                  detail=f"sizes: {', '.join(SIZES)}; removed: {', '.join(removed) or 'none'}")
        if not applied(PHOTOS_MARKER):
            photos = _add_missing_photos()
            audit(PHOTOS_MARKER, subject=f"{len(photos)} products updated",
                  detail=f"photos added to: {', '.join(photos) or 'none'}")
    if not (added or removed or photos):
        return None
    return {"added": added, "archived": archived, "removed": removed, "photos": photos}


def _add_missing_photos() -> list[str]:
    """Append any photo a launch tee's definition has but its listing lacks.

    Listings are found by SKU, so a rename in the admin doesn't matter; the
    photos already there keep their order (the first is the shop card)."""
    updated: list[str] = []
    for tee in (*TEES, *MENS_TEES):
        skus = [f"MOG-{tee['sku']}-{size}" for size in SIZES]
        marks = ", ".join("?" * len(skus))
        row = db.one(
            f"SELECT p.id, p.slug, p.images FROM products p JOIN variants v "
            f"ON v.product_id = p.id WHERE v.sku IN ({marks}) LIMIT 1", skus)
        if row is None:
            continue
        current = [line.strip() for line in row["images"].splitlines() if line.strip()]
        missing = [src for src in tee["images"].splitlines() if src not in current]
        if missing:
            catalog.update_product(row["id"], images="\n".join(current + missing))
            updated.append(row["slug"])
    return updated


def _remove_retired_sizes() -> list[str]:
    """Delete the launch tees' XXL variants (matched by SKU, so renames don't
    matter).  A variant held by a pending checkout is kept, so nobody's order
    breaks; stock in a cart just drops out of that cart."""
    codes = [tee["sku"] for tee in (*TEES, *MENS_TEES)]
    skus = [f"MOG-{code}-{size}" for code in codes for size in RETIRED_SIZES]
    marks = ", ".join("?" * len(skus))
    rows = db.query(
        f"SELECT id, sku FROM variants WHERE sku IN ({marks}) AND reserved = 0", skus)
    for row in rows:
        db.execute("DELETE FROM variants WHERE id = ?", (row["id"],))
    return [row["sku"] for row in rows]


def _add(tees: tuple[dict[str, Any], ...], collection: dict[str, Any], *,
         first_position: int) -> list[str]:
    collection_id = _collection_id(collection)
    added: list[str] = []
    for position, tee in enumerate(tees, start=first_position):
        slug = catalog.unique_slug(tee.get("slug") or tee["title"])
        product_id = catalog.create_product(
            slug=slug, title=tee["title"], subtitle=tee["subtitle"],
            description=tee["description"], details=tee["details"],
            collection_id=collection_id, price_cents=tee["price_cents"],
            images=tee["images"], featured=1, position=position,
            status="active",
        )
        catalog.upsert_variants(product_id, [
            {"sku": f"MOG-{tee['sku']}-{size}", "size": size,
             "color": tee["color"], "stock": STOCK_PER_SIZE}
            for size in SIZES
        ])
        added.append(slug)
    return added


def _collection_id(collection: dict[str, Any]) -> int:
    row = db.one("SELECT id FROM collections WHERE slug = ?", (collection["slug"],))
    if row:
        return row["id"]
    return db.insert("collections", **collection)
