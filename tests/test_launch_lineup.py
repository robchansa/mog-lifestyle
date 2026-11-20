"""The launch line-up (Rob, 2026-11-18): Gym Tee, moglifestyle tee and
mog street tee, listed first in that order under Women; the Gym Tee again
under Men with the men's photos, shown in a rotating carousel; no wholesale
mentions.
"""
from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

from app import catalog, db, launch_lineup
from tests.support import StoreTestCase
from tests.test_deploy import TMP_DIR, subprocess_env
from tests.test_integration import LiveServerTestCase

ROOT = Path(__file__).resolve().parent.parent
IMG = ROOT / "app" / "static" / "img"
sys.path.insert(0, str(ROOT / "tools"))

EXPECTED = [("gym-tee", "Gym Tee", "$44.98"),
            ("moglifestyle-tee", "moglifestyle tee", "$48.77"),
            ("mog-street-tee", "mog street tee", "$47.92")]
MENS = ("mens-gym-tee", "Gym Tee", "$44.98")
ALL_SLUGS = [slug for slug, _, _ in EXPECTED] + [MENS[0]]
ALL_TITLES = [title for _, title, _ in EXPECTED] + [MENS[1]]


def _card_titles(markup: str) -> list[str]:
    return re.findall(r'<h\d class="card__title">([^<]*)</h\d>', markup)


class LineupDataTests(StoreTestCase):
    seed_catalogue = True

    def test_it_swaps_the_old_listings_for_the_three_tees(self):
        before = db.scalar("SELECT count(*) FROM products WHERE status = 'active'", ())
        result = launch_lineup.apply()
        self.assertEqual(result["added"], ALL_SLUGS)
        self.assertEqual(len(result["archived"]), before)
        rows, total = catalog.search(catalog.Filters())
        self.assertEqual(total, 4)
        self.assertEqual([r["slug"] for r in rows], ALL_SLUGS)
        self.assertEqual([r["price_cents"] for r in rows], [4498, 4877, 4792, 4498])

    def test_the_men_step_reaches_a_database_where_the_first_already_ran(self):
        """The local database got step one before step two existed."""
        launch_lineup.apply()
        mens = catalog.get_product("mens-gym-tee")
        with db.tx():
            db.execute("DELETE FROM variants WHERE product_id = ?", (mens["id"],))
            db.execute("DELETE FROM products WHERE id = ?", (mens["id"],))
            db.execute("DELETE FROM audit_log WHERE action = ?", (launch_lineup.MEN_MARKER,))
        result = launch_lineup.apply()
        self.assertEqual(result, {"added": ["mens-gym-tee"], "archived": [], "removed": [],
                                  "photos": []})
        self.assertEqual([r["slug"] for r in catalog.search(catalog.Filters())[0]], ALL_SLUGS)
        self.assertIsNone(launch_lineup.apply())

    def test_the_men_gym_tee_has_the_men_photos(self):
        from pngkit import jpeg_size
        launch_lineup.apply()
        product = catalog.get_product("mens-gym-tee")
        self.assertEqual((product["department"], product["collection_slug"]),
                         ("men", "mens-oversized-tees"))
        self.assertEqual((product["title"], product["price_cents"]), ("Gym Tee", 4498))
        images = catalog.image_list(product)
        self.assertEqual(images, ["/static/img/gym-tee-men-front.jpg",
                                  "/static/img/gym-tee-men-back.jpg"])
        for image in images:
            path = ROOT / "app" / image.lstrip("/")
            self.assertEqual(jpeg_size(path.read_bytes()), (1000, 1250))
            self.assertLess(path.stat().st_size, 400_000)
        skus = [v["sku"] for v in catalog.variants_for(product["id"])]
        self.assertEqual(skus, [f"MOG-GYM-MEN-{s}" for s in launch_lineup.SIZES])

    def test_it_runs_once_so_admin_edits_stick(self):
        launch_lineup.apply()
        gym = catalog.get_product("gym-tee")
        catalog.update_product(gym["id"], title="Gym Tee Renamed", slug="gym-tee-renamed")
        catalog.update_product(catalog.get_product("mog-street-tee")["id"], status="archived")
        self.assertIsNone(launch_lineup.apply())
        self.assertIsNone(catalog.get_product("gym-tee", include_drafts=True))
        self.assertIsNone(catalog.get_product("mog-street-tee"))
        self.assertEqual(db.scalar(
            "SELECT count(*) FROM audit_log WHERE action = ?", (launch_lineup.MARKER,)), 1)

    def test_they_stay_first_if_older_products_are_listed_again(self):
        launch_lineup.apply()
        with db.tx():
            db.execute("UPDATE products SET status = 'active'")
        rows, _ = catalog.search(catalog.Filters())
        self.assertEqual([r["slug"] for r in rows[:3]], [slug for slug, _, _ in EXPECTED])

    def test_they_are_listed_under_women(self):
        launch_lineup.apply()
        for slug, _, _ in EXPECTED:
            product = catalog.get_product(slug)
            with self.subTest(slug=slug):
                self.assertEqual(product["department"], "women")
                self.assertEqual(product["collection_slug"], "womens-oversized-tees")
        women = [r["slug"] for r in catalog.for_department("women", 4)]
        self.assertEqual(women, [slug for slug, _, _ in EXPECTED])

    def test_sizes_are_s_m_l_xl_only(self):
        launch_lineup.apply()
        self.assertEqual(launch_lineup.SIZES, ("S", "M", "L", "XL"))
        for slug in ALL_SLUGS:
            variants = catalog.variants_for(catalog.get_product(slug)["id"])
            with self.subTest(slug=slug):
                self.assertEqual([v["size"] for v in variants], ["S", "M", "L", "XL"])

    def test_the_sizes_step_removes_xxl_made_by_the_earlier_version(self):
        launch_lineup.apply()
        codes = [t["sku"] for t in (*launch_lineup.TEES, *launch_lineup.MENS_TEES)]
        with db.tx():
            for code in codes:
                product_id = db.scalar("SELECT product_id FROM variants WHERE sku = ?",
                                       (f"MOG-{code}-S",))
                db.insert("variants", product_id=product_id, sku=f"MOG-{code}-XXL",
                          size="XXL", color="Black", stock=20, position=4)
            # One XXL is held by a checkout in progress: it must survive.
            db.execute("UPDATE variants SET reserved = 1 WHERE sku = 'MOG-STR-XXL'")
            db.execute("DELETE FROM audit_log WHERE action = ?", (launch_lineup.SIZES_MARKER,))
        result = launch_lineup.apply()
        self.assertEqual(result["added"], [])
        self.assertEqual(sorted(result["removed"]),
                         sorted(f"MOG-{c}-XXL" for c in codes if c != "STR"))
        self.assertEqual(db.scalar("SELECT count(*) FROM variants WHERE size = 'XXL' "
                                   "AND sku LIKE 'MOG-%' AND reserved = 0 "
                                   "AND sku IN ('MOG-GYM-XXL','MOG-MLT-XXL','MOG-GYM-MEN-XXL')", ()), 0)
        self.assertIsNotNone(db.one("SELECT id FROM variants WHERE sku = 'MOG-STR-XXL'"))
        self.assertIsNone(launch_lineup.apply())

    def test_women_gym_tee_and_street_tee_have_front_photos(self):
        from pngkit import jpeg_size
        launch_lineup.apply()
        expected = {
            "gym-tee": ["/static/img/gym-tee-back.jpg", "/static/img/gym-tee-front.jpg"],
            "moglifestyle-tee": ["/static/img/moglifestyle-tee-front.jpg"],
            "mog-street-tee": ["/static/img/mog-street-tee-back.jpg",
                               "/static/img/mog-street-tee-front.jpg"],
        }
        for slug, images in expected.items():
            with self.subTest(slug=slug):
                self.assertEqual(catalog.image_list(catalog.get_product(slug)), images)
                for image in images:
                    path = ROOT / "app" / image.lstrip("/")
                    self.assertEqual(jpeg_size(path.read_bytes()), (1000, 1250))
                    self.assertLess(path.stat().st_size, 400_000)

    def test_the_photos_step_reaches_listings_made_by_the_earlier_version(self):
        launch_lineup.apply()
        gym = catalog.get_product("gym-tee")
        street = catalog.get_product("mog-street-tee")
        catalog.update_product(gym["id"], images="/static/img/gym-tee-back.jpg")
        # Renamed in the admin since: found by SKU, not slug.
        catalog.update_product(street["id"], images="/static/img/mog-street-tee-back.jpg",
                               slug="street-tee-renamed")
        with db.tx():
            db.execute("DELETE FROM audit_log WHERE action = ?", (launch_lineup.PHOTOS_MARKER,))
        result = launch_lineup.apply()
        self.assertEqual(result["photos"], ["gym-tee", "street-tee-renamed"])
        self.assertEqual(catalog.image_list(catalog.get_product("gym-tee")),
                         ["/static/img/gym-tee-back.jpg", "/static/img/gym-tee-front.jpg"])
        self.assertEqual(catalog.image_list(catalog.get_product("street-tee-renamed")),
                         ["/static/img/mog-street-tee-back.jpg",
                          "/static/img/mog-street-tee-front.jpg"])
        self.assertIsNone(launch_lineup.apply())

    def test_photo_views_come_from_the_file_name(self):
        view = catalog.photo_view
        self.assertEqual(view("/static/img/gym-tee-front.jpg", 1), "front")
        self.assertEqual(view("/static/img/gym-tee-back.jpg", 0), "back")
        self.assertEqual(view("/static/img/gym-tee-men-back.jpg", 1), "back")
        self.assertEqual(view("/static/img/frontline.jpg", 0), "", "whole words only")
        self.assertEqual(view("/media/tee-0.svg", 0), "")
        self.assertEqual(view("/media/tee-3.svg", 1), "back")
        self.assertEqual(view("/media/tee-3.svg", 5), "detail")

    def test_every_size_can_be_ordered(self):
        launch_lineup.apply()
        for slug, _, _ in EXPECTED:
            variants = catalog.variants_for(catalog.get_product(slug)["id"])
            with self.subTest(slug=slug):
                self.assertEqual([v["size"] for v in variants], list(launch_lineup.SIZES))
                self.assertTrue(all(v["available"] > 0 for v in variants))

    def test_each_tee_has_its_own_photo(self):
        from pngkit import jpeg_size
        launch_lineup.apply()
        images = []
        for slug, _, _ in EXPECTED:
            image = catalog.primary_image(catalog.get_product(slug))
            images.append(image)
            path = ROOT / "app" / image.lstrip("/")
            with self.subTest(slug=slug):
                self.assertTrue(path.exists(), image)
                self.assertEqual(jpeg_size(path.read_bytes()), (1000, 1250))
                self.assertLess(path.stat().st_size, 400_000)
        self.assertEqual(len(set(images)), 3)


class EmptyDatabaseTests(StoreTestCase):
    def test_a_fresh_database_gets_the_category_too(self):
        result = launch_lineup.apply()
        self.assertEqual(result, {"added": ALL_SLUGS, "archived": [], "removed": [],
                                  "photos": []})
        product = catalog.get_product("gym-tee")
        self.assertEqual(product["collection_slug"], "womens-oversized-tees")
        self.assertEqual(product["department"], "women")


class LineupCommandLineTests(StoreTestCase):
    def test_the_deploy_migrate_step_applies_it_once(self):
        database = TMP_DIR / "lineup.sqlite3"
        database.unlink(missing_ok=True)

        def migrate() -> subprocess.CompletedProcess:
            return subprocess.run(
                [sys.executable, str(ROOT / "run.py"), "--migrate"], cwd=ROOT,
                env=subprocess_env(MOG_DB=str(database)),
                capture_output=True, text=True, timeout=60, stdin=subprocess.DEVNULL)

        first = migrate()
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertIn("launch line-up: added gym-tee, moglifestyle-tee, mog-street-tee",
                      first.stdout)
        second = migrate()
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertNotIn("launch line-up", second.stdout)


class LineupStorefrontTests(LiveServerTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        super().setUpClass()
        launch_lineup.apply()

    def test_the_shop_lists_them_first_in_order(self):
        body = self.client().get("/shop")
        self.assertEqual(_card_titles(body), ALL_TITLES)
        for _, _, price in EXPECTED:
            self.assertIn(price, body)

    def test_the_homepage_shows_them_in_the_women_section(self):
        home = self.client().get("/")
        self.assertEqual(_card_titles(home), [title for _, title, _ in EXPECTED])
        women = home[home.index('id="women"'):]
        women = women[:women.index("</section>")]
        self.assertEqual(_card_titles(women), [title for _, title, _ in EXPECTED])
        self.assertNotIn("data-carousel", women)
        self.assertNotIn('id="general"', home)

    def test_the_women_pages_list_them(self):
        client = self.client()
        for path in ("/shop?department=women", "/shop?collection=womens-oversized-tees"):
            body = client.get(path)
            with self.subTest(path=path):
                self.assertEqual(_card_titles(body), [title for _, title, _ in EXPECTED])
        self.assertEqual(_card_titles(client.get("/shop?department=men")), ["Gym Tee"])
        self.assertEqual(_card_titles(client.get("/shop?department=general")), [])

    def test_the_menu_offers_men_and_women(self):
        home = self.client().get("/")
        header = home[home.index("<header"):home.index("</header>")]
        for department, collection in (("men", "mens-oversized-tees"),
                                       ("women", "womens-oversized-tees")):
            self.assertIn(f'href="/shop?department={department}" data-nav-trigger', header)
            self.assertIn(f'href="/shop?collection={collection}"', header)
        self.assertNotIn('href="/shop?department=general" data-nav-trigger', header)

    # -- the Men carousel ------------------------------------------------

    def _men_section(self) -> str:
        home = self.client().get("/")
        section = home[home.index('id="men"'):]
        return section[:section.index("</section>")]

    def test_men_is_a_carousel_one_slide_per_photo(self):
        men = self._men_section()
        self.assertIn('aria-roledescription="carousel"', men)
        self.assertNotIn('<article class="card">', men)
        slides = re.findall(r'<li class="carousel__slide".*?</li>', men, re.S)
        self.assertEqual(len(slides), 2)
        for slide, view in zip(slides, ("front", "back")):
            with self.subTest(view=view):
                self.assertIn(f'src="/static/img/gym-tee-men-{view}.jpg"', slide)
                self.assertIn(f'alt="Gym Tee, {view} view"', slide)
                self.assertIn('<h3 class="carousel__name"><a href="/product/mens-gym-tee">'
                              'Gym Tee</a></h3>', slide)
                self.assertIn("$44.98", slide)
                self.assertIn('href="/product/mens-gym-tee"', slide)
        self.assertIn('aria-label="1 of 2: Gym Tee, front view"', slides[0])

    def test_men_carousel_has_manual_controls(self):
        men = self._men_section()
        self.assertIn("data-carousel-controls hidden", men,
                      "controls need JavaScript, so it reveals them")
        for hook in ("data-carousel-prev", "data-carousel-next", "data-carousel-pause"):
            self.assertIn(hook, men)
        self.assertEqual(men.count("data-carousel-dot="), 2)
        self.assertIn('aria-label="Previous slide"', men)
        self.assertIn('aria-label="Next slide"', men)
        self.assertIn('aria-label="Pause slideshow"', men)

    # -- Add to bag on product previews (Rob, 2026-11-19) -------------------

    def _cards(self, markup: str) -> list[str]:
        return re.findall(r'<article class="card">.*?</article>', markup, re.S)

    def _assert_quick_add(self, block: str, title: str):
        form = re.search(r'<form class="quick-add".*?</form>', block, re.S)
        self.assertIsNotNone(form, f"no Add to bag for {title}")
        form = form.group(0)
        self.assertIn('action="/cart/add"', form)
        self.assertIn("data-add-to-cart", form)
        self.assertIn('name="csrf_token"', form)
        self.assertIn('name="quantity" value="1"', form)
        self.assertEqual(re.findall(r'<span class="size-option__label">(\w+)', form),
                         ["S", "M", "L", "XL"])
        self.assertEqual(form.count(" required"), 4)
        self.assertNotIn("checked", form, "no size is chosen for the shopper")
        self.assertIn(f'aria-label="Add {title} to bag">Add to bag</button>', form)
        self.assertIn('class="btn btn--buy btn--small btn--full"', form)

    def test_shop_previews_have_add_to_bag(self):
        cards = self._cards(self.client().get("/shop"))
        self.assertEqual(len(cards), 4)
        for card, title in zip(cards, ALL_TITLES):
            with self.subTest(title=title):
                self._assert_quick_add(card, title)
                self.assertNotIn("<form", card[:card.index("</a>")],
                                 "the form sits outside the card's link")

    def test_homepage_previews_have_add_to_bag(self):
        home = self.client().get("/")
        women = home[home.index('id="women"'):]
        women = women[:women.index("</section>")]
        for card, (_, title, _) in zip(self._cards(women), EXPECTED):
            with self.subTest(title=title):
                self._assert_quick_add(card, title)
        slides = re.findall(r'<li class="carousel__slide".*?</li>', self._men_section(), re.S)
        for slide in slides:
            self._assert_quick_add(slide, "Gym Tee")

    def test_the_product_page_keeps_its_own_add_to_bag(self):
        body = self.client().get("/product/gym-tee")
        self.assertIn("data-variant-form", body)
        self.assertRegex(body, r'class="btn btn--buy"[^>]*>\s*Add to bag')

    def test_a_preview_adds_the_chosen_size_to_the_bag(self):
        client = self.client()
        card = self._cards(client.get("/shop"))[1]             # moglifestyle tee
        token = re.search(r'name="csrf_token" value="([^"]+)"', card).group(1)
        values = re.findall(r'name="variant_id" value="(\d+)"', card)
        medium = db.one("SELECT id FROM variants WHERE sku = 'MOG-MLT-M'")["id"]
        self.assertIn(str(medium), values)
        data = client.post_json("/cart/add", {"csrf_token": token,
                                              "variant_id": str(medium), "quantity": "1"})
        self.assertTrue(data["ok"], data)
        self.assertEqual(data["cart_count"], 1)
        bag = client.get("/cart")
        self.assertIn("moglifestyle tee", bag)
        self.assertIn("MOG-MLT-M", bag)

    def test_bag_and_order_pictures_use_the_product_photo(self):
        """The launch tees have photos but no generated-art seed; the bag
        used to build "/media/.svg" from the empty seed -- a broken image."""
        client = self.client()
        variant = db.one("SELECT id FROM variants WHERE sku = 'MOG-STR-L'")["id"]
        client.post("/cart/add", {"csrf_token": client.csrf("/cart"),
                                  "variant_id": str(variant), "quantity": "1"})
        bag = client.get("/cart")
        self.assertIn('src="/static/img/mog-street-tee-back.jpg"', bag)
        self.assertNotIn("/media/.svg", bag)
        self.assertEqual(catalog.thumbnail("mens-gym-tee", ""),
                         "/static/img/gym-tee-men-front.jpg")
        self.assertTrue(catalog.thumbnail("no-longer-exists", "tee-2")
                        .startswith("/media/tee-2.svg"))
        self.assertTrue(catalog.thumbnail("no-longer-exists", "")
                        .startswith("/media/tee-0.svg"))

    def test_a_sold_out_preview_says_so(self):
        with db.tx():
            db.execute("UPDATE variants SET stock = 0 WHERE sku LIKE 'MOG-STR-%'")
        try:
            card = self._cards(self.client().get("/shop"))[2]
            self.assertIn("mog street tee", card)
            self.assertIn('type="button" disabled>Sold out</button>', card)
            self.assertNotIn("<form", card)
        finally:
            with db.tx():
                db.execute("UPDATE variants SET stock = 20 WHERE sku LIKE 'MOG-STR-%'")

    def test_the_women_description_is_rob_s_text(self):
        text = ("Oversized cotton, cropped cuts, and training kit built to be "
                "trained in and styled.")
        client = self.client()
        home = client.get("/")
        women = home[home.index('id="women"'):]
        self.assertIn(f'<p class="lede">{text}</p>', women[:women.index("</section>")])
        self.assertIn(f'<p class="lede">{text}</p>', client.get("/shop?department=women"))

    def test_the_men_page_opens_with_the_carousel(self):
        client = self.client()
        page = client.get("/shop?department=men")
        self.assertIn('class="shop__feature"', page)
        self.assertEqual(page.count("data-carousel-slide"), 2)
        self.assertNotIn("data-carousel", client.get("/shop?department=men&size=M"))
        self.assertNotIn("data-carousel", client.get("/shop?department=women"))
        self.assertNotIn("data-carousel", client.get("/shop"))

    # -- product page: size picker and photos -------------------------------

    def test_the_size_picker_offers_s_m_l_xl(self):
        body = self.client().get("/product/mens-gym-tee")
        picker = body[body.index('<fieldset class="size-picker">'):]
        picker = picker[:picker.index("</fieldset>")]
        self.assertEqual(re.findall(r'data-size="([^"]+)"', picker), ["S", "M", "L", "XL"])
        self.assertEqual(picker.count('class="size-option"'), 4)
        self.assertIn("--size-count:4", picker)
        self.assertRegex(picker, r'data-size="S"\s+checked')
        self.assertRegex(picker, r'data-size-chosen>S</span>')
        self.assertNotIn("swatch", body[body.index('class="pdp"'):body.index("accordion")],
                         "the charts' .swatch rule shrank the old size buttons")

    def test_a_sold_out_size_is_disabled_and_says_so(self):
        variant = db.one("SELECT id FROM variants WHERE sku = 'MOG-GYM-MEN-M'")
        with db.tx():
            db.execute("UPDATE variants SET stock = 0 WHERE id = ?", (variant["id"],))
        try:
            body = self.client().get("/product/mens-gym-tee")
            option = re.search(r'<label class="size-option">\s*<input[^>]*value="%d"[^>]*>.*?</label>'
                               % variant["id"], body, re.S).group(0)
            self.assertIn("disabled", option)
            self.assertIn("(sold out)", option)
        finally:
            with db.tx():
                db.execute("UPDATE variants SET stock = 20 WHERE id = ?", (variant["id"],))

    def test_men_product_photos_slide_one_at_a_time(self):
        body = self.client().get("/product/mens-gym-tee")
        gallery = body[body.index('class="pdp__gallery"'):body.index('class="pdp__info"')]
        self.assertIn("data-carousel-manual", gallery, "photos never move by themselves")
        self.assertEqual(gallery.count("data-carousel-slide"), 2)
        self.assertIn('src="/static/img/gym-tee-men-front.jpg"', gallery)
        self.assertIn('src="/static/img/gym-tee-men-back.jpg"', gallery)
        self.assertIn('alt="Gym Tee — back view"', gallery)
        self.assertRegex(gallery, r'data-carousel-prev data-carousel-ui hidden')
        self.assertRegex(gallery, r'data-carousel-next data-carousel-ui hidden')
        self.assertIn('aria-label="Previous photo"', gallery)
        self.assertIn('aria-label="Next photo"', gallery)
        self.assertEqual(gallery.count("data-carousel-dot="), 2)
        self.assertNotIn("data-carousel-pause", gallery)

    def test_a_single_photo_is_just_the_photo(self):
        body = self.client().get("/product/moglifestyle-tee")
        gallery = body[body.index('class="pdp__gallery"'):body.index('class="pdp__info"')]
        self.assertNotIn("data-carousel", gallery)
        self.assertIn('class="pdp__figure"', gallery)
        self.assertIn('src="/static/img/moglifestyle-tee-front.jpg"', gallery)

    def test_women_gym_tee_and_street_tee_photos_slide(self):
        client = self.client()
        for slug, title, back, front in (
                ("gym-tee", "Gym Tee", "gym-tee-back", "gym-tee-front"),
                ("mog-street-tee", "mog street tee", "mog-street-tee-back",
                 "mog-street-tee-front")):
            body = client.get(f"/product/{slug}")
            gallery = body[body.index('class="pdp__gallery"'):body.index('class="pdp__info"')]
            with self.subTest(slug=slug):
                self.assertIn("data-carousel-manual", gallery)
                self.assertEqual(gallery.count("data-carousel-slide"), 2)
                self.assertLess(gallery.index(f"/static/img/{back}.jpg"),
                                gallery.index(f"/static/img/{front}.jpg"),
                                "the current photo stays first")
                self.assertIn(f'alt="{title} — back view"', gallery)
                self.assertIn(f'alt="{title} — front view"', gallery)
                self.assertIn('aria-label="Next photo"', gallery)
                self.assertNotIn("data-carousel-pause", gallery)

    def test_shop_cards_keep_their_photo(self):
        shop = self.client().get("/shop")
        cards = re.findall(r'<article class="card">.*?</article>', shop, re.S)
        firsts = [re.search(r'<img src="([^"]+)"', card).group(1) for card in cards]
        self.assertEqual(firsts[:3], ["/static/img/gym-tee-back.jpg",
                                      "/static/img/moglifestyle-tee-front.jpg",
                                      "/static/img/mog-street-tee-back.jpg"])

    def test_the_men_product_page_sells_it(self):
        client = self.client()
        body = client.get("/product/mens-gym-tee")
        self.assertEqual(client.last_status, 200)
        self.assertIn("/static/img/gym-tee-men-front.jpg", body)
        self.assertIn("/static/img/gym-tee-men-back.jpg", body)
        self.assertRegex(body, r'class="btn btn--buy"[^>]*>\s*Add to bag')

    def test_each_product_page_sells_it(self):
        client = self.client()
        for slug, title, price in EXPECTED:
            body = client.get(f"/product/{slug}")
            with self.subTest(slug=slug):
                self.assertEqual(client.last_status, 200)
                self.assertIn(title, body)
                self.assertIn(price, body)
                self.assertRegex(body, r'class="btn btn--buy"[^>]*>\s*Add to bag')

    def test_no_page_mentions_wholesale(self):
        client = self.client()
        for path in ("/", "/shop", "/about", "/contact", "/shipping", "/faq",
                     "/privacy", "/terms", "/cart", "/product/gym-tee"):
            body = client.get(path)
            with self.subTest(path=path):
                self.assertNotRegex(body.lower(), r"whole\s*-?\s*sale")

    def test_no_source_or_doc_mentions_wholesale(self):
        for folder in ("app", "docs"):
            for path in (ROOT / folder).rglob("*"):
                if path.suffix in {".py", ".js", ".css", ".html", ".md", ".sql"}:
                    with self.subTest(path=str(path.relative_to(ROOT))):
                        self.assertNotRegex(path.read_text().lower(), r"whole\s*-?\s*sale")


class CarouselComponentTests(StoreTestCase):
    seed_catalogue = True

    def test_a_single_slide_has_no_controls(self):
        from app.ui import product_carousel
        product = db.one("SELECT * FROM products WHERE images = '' LIMIT 1")
        markup = product_carousel([catalog.get_product(product["slug"])], label="Test")
        self.assertEqual(markup.count("data-carousel-slide"), 1)
        self.assertNotIn("data-carousel-controls", markup)

    def test_nothing_to_show_renders_nothing(self):
        from app.ui import product_carousel
        self.assertEqual(product_carousel([], label="Test"), "")

    def test_names_are_escaped(self):
        from app.ui import product_carousel
        product_id = catalog.create_product(title='<b>"Tee"</b>', price_cents=100,
                                            images="/static/img/a.jpg\n/static/img/b.jpg")
        markup = product_carousel([catalog.get_product_by_id(product_id)], label="<x>")
        self.assertNotIn("<b>", markup)
        self.assertIn("&lt;b&gt;&quot;Tee&quot;&lt;/b&gt;", markup)
        self.assertIn('aria-label="&lt;x&gt;"', markup)


class CarouselScriptTests(StoreTestCase):
    """site.js behaviour that the browser check relies on."""

    JS = (ROOT / "app" / "static" / "js" / "site.js").read_text()
    CSS = (ROOT / "app" / "static" / "css" / "site.css").read_text()

    def test_autoplay_respects_reduced_motion_and_can_be_paused(self):
        block = self.JS[self.JS.index("[data-carousel]"):]
        self.assertIn("var userPaused = manual || reduceMotion;", block)
        self.assertIn("document.hidden", block)
        self.assertIn('"Play slideshow"', block)
        self.assertIn("mouseenter", block)
        self.assertIn("focusin", block)

    def test_manual_carousels_never_autoplay(self):
        block = self.JS[self.JS.index("[data-carousel]"):]
        self.assertIn('var manual = root.hasAttribute("data-carousel-manual");', block)
        self.assertIn("var userPaused = manual || reduceMotion;", block)
        self.assertIn("userPaused = manual || paused;", block)
        self.assertIn("[data-carousel-ui]", block)

    def test_the_size_picker_is_evenly_spaced_with_a_filled_choice(self):
        rule = self.CSS[self.CSS.index(".size-picker__options {"):][:200]
        self.assertIn("repeat(var(--size-count, 4), minmax(0, 1fr))", rule)
        checked = self.CSS[self.CSS.index(".size-option input:checked + .size-option__label {"):][:200]
        self.assertIn("background: var(--ink)", checked)
        self.assertIn("color: var(--paper)", checked)
        self.assertNotIn(".swatch input", self.CSS)
        script = self.JS[self.JS.index("data-variant-form"):]
        self.assertIn("chosenEl.textContent = checked.dataset.size", script)

    def test_quick_add_script(self):
        block = self.JS[self.JS.index("[data-carousel]"):]
        self.assertIn('e.target.closest("input, select, textarea")', block,
                      "arrow keys in a size choice must not change slides")
        self.assertIn('setCustomValidity("Choose a size first.")', self.JS)
        self.assertIn(".card .quick-add { margin-top: auto;", self.CSS)

    def test_one_slide_fills_the_frame(self):
        self.assertIn("flex: 0 0 100%", self.CSS[self.CSS.index(".carousel__slide {"):][:120])
        self.assertIn("scroll-snap-type: x mandatory", self.CSS)


class AboutPageTests(LiveServerTestCase):
    """Rob's About text (2026-11-19), word for word."""

    PARAGRAPHS = [
        "MOG Lifestyle started with a simple idea: what you wear to train should "
        "fit the rest of your day.",
        "We blend the performance of gym apparel with the comfort of everyday wear. "
        "Black and white. Understated branding. Quality fabrics. Pieces you can "
        "train in, unwind in, and reach for daily.",
        "What we make",
        "Heavyweight jersey that holds its shape. Four-way stretch that moves with "
        "you. Hardware that stands up to daily use.",
        "Who it’s for",
        "MOG Lifestyle represents people with a strong mindset who make discipline "
        "a lifestyle.",
        "People who show up, put in the work, and understand that progress comes "
        "from consistency. Whether you’re heading into an early workout or taking a "
        "day to recover, we make clothing that fits the way you live.",
        "How we work",
        "Small drops. Honest stock counts. Care in every detail.",
        "We put our budget into the fabric, fit, and construction of pieces you’ll "
        "wear on repeat. If it says three left, there are three left. We would "
        "rather sell out than oversell.",
    ]

    def test_the_text_is_rob_s_in_order(self):
        body = self.client().get("/about")
        main = body[body.index("<main"):body.index("</main>")]
        text = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", main))
        position = 0
        for paragraph in self.PARAGRAPHS:
            with self.subTest(paragraph=paragraph[:40]):
                found = text.find(paragraph, position)
                self.assertGreaterEqual(found, 0, paragraph)
                position = found + len(paragraph)
        for old in ("treat training as a standard", "kept the branding to a whisper",
                    "sixteen to eighty-five", "full training block"):
            self.assertNotIn(old, text)

    def test_the_photo_is_the_duo_shot(self):
        from pngkit import jpeg_size
        client = self.client()
        body = client.get("/about")
        media = body[body.index('class="editorial__media"'):]
        media = media[:media.index("</div>")]
        self.assertIn('src="/static/img/about-duo.jpg"', media)
        self.assertIn('alt="Two people in MOG Lifestyle tees, one black, one white"', media)
        path = ROOT / "app" / "static" / "img" / "about-duo.jpg"
        self.assertEqual(jpeg_size(path.read_bytes()), (1000, 1250), "the frame is 4:5")
        self.assertLess(path.stat().st_size, 400_000)
        client.get("/static/img/about-duo.jpg")
        self.assertEqual(client.last_status, 200)
        # The old picture is still the phone hero on the homepage.
        self.assertIn('srcset="/static/img/campaign-tall.jpg"', client.get("/"))

    def test_headings_and_description(self):
        body = self.client().get("/about")
        for heading in ("What we make", "Who it’s for", "How we work"):
            self.assertIn(f"<h2>{heading}</h2>", body)
        self.assertIn('<meta name="description" content="MOG Lifestyle started with a '
                      'simple idea: what you wear to train should fit the rest of your '
                      'day.">', body)
