"""Rob's 2026-11-18 storefront clean-up, checked through the real routes.

- every product can be taken off the store in one step (admin), and the
  storefront reads well with nothing listed;
- the scrolling strip ("Monochrome by design" ...) is gone;
- no "ships in 1-2 business days" promise anywhere;
- the Sale page and every link to it are gone;
- the store phone number is gone;
- purchase buttons are yellow with dark, readable text.
"""
from __future__ import annotations

import re
from pathlib import Path

from app import catalog, db
from tests.test_integration import LiveServerTestCase

ROOT = Path(__file__).resolve().parent.parent
CSS = (ROOT / "app" / "static" / "css" / "site.css").read_text()
SITE_JS = (ROOT / "app" / "static" / "js" / "site.js").read_text()

PUBLIC_PAGES = ("/", "/shop", "/about", "/contact", "/shipping", "/faq",
                "/privacy", "/terms", "/cart")
PHONE_PATTERNS = ("206-6706", "2066706", "(208)", "tel:", "telephone")
SHIPPING_PROMISES = ("1–2 business days", "1-2 business days", "1–2 days",
                     "1–3 day", "1-3 day", "same day", "same business day")


def _contrast(fg: str, bg: str) -> float:
    def luminance(hex_colour: str) -> float:
        channels = [int(hex_colour[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        linear = [c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
                  for c in channels]
        return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]
    a, b = sorted((luminance(fg), luminance(bg)), reverse=True)
    return (a + 0.05) / (b + 0.05)


def _token(name: str) -> str:
    return re.search(rf"--{name}:\s*(#[0-9a-fA-F]{{6}})", CSS).group(1)


class StorefrontContentTests(LiveServerTestCase):
    """Seeded catalogue: what every page says and links to."""

    def _product_path(self) -> str:
        slug = db.scalar("SELECT slug FROM products WHERE status = 'active' "
                         "ORDER BY id LIMIT 1", ())
        return f"/product/{slug}"

    def _pages(self):
        client = self.client()
        for path in (*PUBLIC_PAGES, self._product_path()):
            body = client.get(path)
            self.assertEqual(client.last_status, 200, path)
            yield path, body

    def test_the_scrolling_strip_is_gone(self):
        home = self.client().get("/")
        self.assertNotIn("marquee", home)
        self.assertNotIn("Monochrome by design", home)
        self.assertNotIn("marquee", CSS)

    def test_the_hero_banner_is_untouched(self):
        home = self.client().get("/")
        self.assertIn('class="hero"', home)
        self.assertIn("/static/img/campaign-wide.jpg", home)
        self.assertIn("Built for<br>the work.", home)

    def test_no_page_promises_a_shipping_time(self):
        for path, body in self._pages():
            for promise in SHIPPING_PROMISES:
                with self.subTest(path=path, promise=promise):
                    self.assertNotIn(promise.lower(), body.lower())
        for promise in SHIPPING_PROMISES:
            self.assertNotIn(promise.lower(), SITE_JS.lower())

    def test_no_page_links_to_the_sale_page(self):
        self.assertTrue(catalog.sale_count(), "the seed should include reduced products")
        for path, body in self._pages():
            with self.subTest(path=path):
                self.assertNotIn("on_sale=1", body)
                # A "Sale" badge on a reduced product is a label, not a link.
                self.assertNotRegex(body, r"<a\b[^>]*>\s*(Shop all )?[Ss]ale\s*<")

    def test_no_page_shows_the_phone_number(self):
        for path, body in self._pages():
            for pattern in PHONE_PATTERNS:
                with self.subTest(path=path, pattern=pattern):
                    self.assertNotIn(pattern, body)

    def test_contact_page_still_offers_email(self):
        body = self.client().get("/contact")
        self.assertIn('href="mailto:info@moglifestyle.fit"', body)

    def test_add_to_bag_is_a_yellow_buy_button(self):
        body = self.client().get(self._product_path())
        self.assertRegex(body, r'class="btn btn--buy"[^>]*>\s*Add to bag')

    def test_checkout_and_payment_buttons_are_yellow(self):
        client = self.client()
        variant = db.scalar(
            "SELECT v.id FROM variants v JOIN products p ON p.id = v.product_id "
            "WHERE p.status = 'active' AND v.stock > 0 ORDER BY v.id LIMIT 1", ())
        client.post("/cart/add", {"csrf_token": client.csrf("/cart"),
                                  "variant_id": str(variant), "quantity": "1"})
        cart = client.get("/cart")
        self.assertRegex(cart, r'class="btn btn--buy btn--full" href="/checkout">Checkout<')
        checkout = client.get("/checkout")
        self.assertRegex(checkout,
                         r'class="btn btn--buy btn--full" type="submit">Continue to payment<')

    def test_buy_buttons_are_readable(self):
        ink, buy, hover = _token("buy-ink"), _token("buy"), _token("buy-hover")
        self.assertGreaterEqual(_contrast(ink, buy), 7.0)
        self.assertGreaterEqual(_contrast(ink, hover), 7.0)
        rule = re.search(r"\.btn--buy \{([^}]*)\}", CSS).group(1)
        self.assertIn("--btn-bg: var(--buy)", rule)
        self.assertIn("--btn-fg: var(--buy-ink)", rule)

    def test_buy_colour_is_the_same_on_phones_and_in_dark_mode(self):
        """Only :root defines it, so no breakpoint or theme can drop it."""
        self.assertEqual(len(re.findall(r"(?<![\w-])--buy:\s*#", CSS)), 1)
        for block in re.findall(r"@media[^{]*\{((?:[^{}]*\{[^{}]*\})*)", CSS):
            self.assertNotIn("btn--buy", block)


class ArchiveAllProductsTests(LiveServerTestCase):
    """One flow, in order: the class shares a database."""

    def _sign_in(self):
        admin = self.client()
        admin.post("/login", {
            "csrf_token": admin.csrf("/login"),
            "email": "info@moglifestyle.fit", "password": "mog-admin-2026",
        })
        self.assertEqual(admin.last_status, 200)
        return admin

    def test_archiving_every_product_empties_the_storefront(self):
        listed = db.scalar("SELECT count(*) FROM products WHERE status = 'active'", ())
        self.assertGreater(listed, 0)
        sample = db.scalar("SELECT slug FROM products WHERE status = 'active' LIMIT 1", ())

        # Anonymous visitors cannot do it.
        visitor = self.client()
        visitor.post("/admin/products/archive-all",
                     {"csrf_token": visitor.csrf("/cart")}, follow=False)
        self.assertIn(visitor.last_status, (302, 303))
        self.assertTrue(catalog.has_products())

        admin = self._sign_in()
        page = admin.get("/admin/products")
        self.assertIn('action="/admin/products/archive-all"', page)
        self.assertIn("data-confirm=", page)
        done = admin.post("/admin/products/archive-all",
                          {"csrf_token": admin.csrf("/admin/products")})
        self.assertIn(f"Archived {listed} product(s)", admin.last_headers.get(
            "Set-Cookie", "") + done)

        self.assertFalse(catalog.has_products())
        self.assertEqual(db.scalar(
            "SELECT count(*) FROM products WHERE status = 'archived'", ()), listed)
        self.assertEqual(db.scalar(
            "SELECT count(*) FROM audit_log WHERE action = 'product.archive_all'", ()), 1)
        # Kept for the admin, so any one can be listed again.
        self.assertNotIn('action="/admin/products/archive-all"', done)
        self.assertIn("Archived", done)

        client = self.client()
        home = client.get("/")
        self.assertEqual(client.last_status, 200)
        self.assertNotIn('<article class="card">', home)
        self.assertNotIn('id="men"', home)
        self.assertNotIn("data-nav-trigger", home, "no empty departments in the menu")

        shop = client.get("/shop")
        self.assertEqual(client.last_status, 200)
        self.assertIn("New pieces are on the way", shop)
        self.assertNotIn('<article class="card">', shop)
        self.assertIn("0 products", shop)

        client.get(f"/product/{sample}")
        self.assertEqual(client.last_status, 404)

        sitemap = client.get("/sitemap.xml")
        self.assertNotIn("/product/", sitemap)

        # A second press has nothing left to do.
        admin.post("/admin/products/archive-all",
                   {"csrf_token": admin.csrf("/admin/products")})
        self.assertEqual(db.scalar(
            "SELECT count(*) FROM audit_log WHERE action = 'product.archive_all'", ()), 1)
