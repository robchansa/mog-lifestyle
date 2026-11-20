"""Sales tax through Stripe Tax (app/sales_tax.py), end to end.

Stripe is replaced by a fake that records every request and answers with
the response shapes documented in Stripe's API reference (see
sales_tax.SOURCES).  The amounts are representative, not real rates: real
rates come from Stripe Tax and are checked in Stripe test mode with the
admin address checker before collection is switched on.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import time
from datetime import date

from app import db, sales_tax, stripe_api
from app.config import config
from tests.support import StoreTestCase
from tests.test_integration import LiveServerTestCase

PRODUCT = "mog-oversized-tee"          # seed: $68.00, clothing

IDAHO = {"name": "Robert Chansa", "line1": "700 W Jefferson St", "line2": "",
         "city": "Boise", "region": "ID", "postal": "83702",
         "phone": "2082066706", "notes": ""}
UTAH = dict(IDAHO, line1="350 N State St", city="Salt Lake City", region="UT",
            postal="84103")


def rate(jurisdiction: str, level: str, pct: float, state: str = "ID",
         name: str = "Sales Tax") -> dict:
    return {"object": "tax_rate", "display_name": name, "jurisdiction": jurisdiction,
            "jurisdiction_level": level, "percentage": pct, "state": state,
            "tax_type": "sales_tax"}


class FakeStripe:
    """Stands in for stripe_api._request."""

    def __init__(self):
        self.calls: list[tuple[str, str, dict]] = []
        self.session_error: stripe_api.StripeError | None = None
        self.session: dict = {}
        self.calculation: dict = {}

    def __call__(self, method, path, data=None, *, idempotency_key=""):
        self.calls.append((method, path, dict(data or {})))
        if path == "/customers":
            return {"id": "cus_test_1"}
        if path == "/coupons":
            return {"id": "co_test_1"}
        if path == "/checkout/sessions" and method == "POST":
            if self.session_error:
                raise self.session_error
            return {"id": "cs_test_1", "url": "https://checkout.stripe.com/c/pay/cs_test_1"}
        if path.startswith("/checkout/sessions/"):
            return self.session
        if path == "/tax/calculations":
            return self.calculation
        if path == "/tax/settings":
            return {"status": "active", "head_office": {"address": {
                "line1": "1 Training Way", "city": "Boise", "state": "ID",
                "postal_code": "83702", "country": "US"}}}
        if path == "/tax/registrations":
            return {"data": [{"country": "US", "status": "active",
                              "country_options": {"us": {"state": "ID"}}}]}
        raise AssertionError(f"unexpected Stripe call {method} {path}")

    def posted(self, path: str) -> list[dict]:
        return [data for method, path_, data in self.calls
                if method == "POST" and path_ == path]

    def paid_session(self, *, subtotal: int, shipping: int, taxes: list[dict],
                     status: str = "complete", discount: int = 0) -> None:
        tax = sum(t["amount"] for t in taxes)
        self.session = {
            "id": "cs_test_1", "payment_status": "paid", "payment_intent": "pi_test_1",
            "client_reference_id": "",
            "automatic_tax": {"enabled": True, "status": status},
            "amount_total": subtotal - discount + shipping + tax,
            "total_details": {"amount_tax": tax, "amount_discount": discount,
                              "amount_shipping": shipping,
                              "breakdown": {"taxes": taxes, "discounts": []}},
        }


class TaxCheckoutTestCase(LiveServerTestCase):
    mode = "stripe"

    def setUp(self):
        self.fake = FakeStripe()
        self._saved = (stripe_api._request, config.stripe_secret_key,
                       config.sales_tax, config.stripe_webhook_secret)
        stripe_api._request = self.fake
        config.stripe_secret_key = "sk_test_not_a_real_key"
        config.stripe_webhook_secret = "whsec_test_only"
        config.sales_tax = self.mode
        # The class shares one store; keep the test product in stock.
        with db.tx():
            db.execute("UPDATE variants SET stock = 500, reserved = 0 WHERE product_id = "
                       "(SELECT id FROM products WHERE slug = ?)", (PRODUCT,))

    def tearDown(self):
        (stripe_api._request, config.stripe_secret_key,
         config.sales_tax, config.stripe_webhook_secret) = self._saved

    # -- helpers ---------------------------------------------------------

    def fill_bag(self, client, quantity: int = 1) -> None:
        page = client.get(f"/product/{PRODUCT}")
        variant = re.search(r'name="variant_id" value="(\d+)"', page).group(1)
        token = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        result = client.post_json("/cart/add", {"variant_id": variant,
                                                "quantity": str(quantity),
                                                "csrf_token": token})
        self.assertTrue(result["ok"], result)

    def submit(self, client, address=IDAHO, email="buyer@example.com") -> str:
        token = client.csrf("/checkout")
        return client.post("/checkout", {"csrf_token": token, "email": email,
                                         **address}, follow=False)

    def latest_order(self):
        return db.one("SELECT * FROM orders ORDER BY id DESC LIMIT 1")


class StripeTaxCheckoutTests(TaxCheckoutTestCase):
    def test_the_bag_and_checkout_never_show_a_guessed_tax(self):
        client = self.client()
        self.fill_bag(client)
        for path in ("/cart", "/checkout"):
            page = client.get(path)
            with self.subTest(path=path):
                self.assertIn("<span>Sales tax</span><span>Added at payment</span>", page)
                self.assertIn("Total before tax", page)
                self.assertIn("shown as its own line before you pay", page)

    def test_idaho_order_is_taxed_by_address_and_shown_everywhere(self):
        client = self.client()
        self.fill_bag(client)
        self.submit(client)
        self.assertEqual(client.last_status, 303)
        self.assertTrue(client.last_headers["Location"].startswith("https://checkout.stripe.com/"))

        # The Stripe Customer carries the full validated address, not just a ZIP.
        customer = self.fake.posted("/customers")[-1]
        self.assertEqual(customer["address"], {
            "line1": "700 W Jefferson St", "line2": None, "city": "Boise",
            "state": "ID", "postal_code": "83702", "country": "US"})
        self.assertEqual(customer["shipping"]["address"], customer["address"])
        self.assertEqual(customer["tax_exempt"], "none")

        session = self.fake.posted("/checkout/sessions")[-1]
        self.assertEqual(session["automatic_tax"], {"enabled": True})
        self.assertEqual(session["customer"], "cus_test_1")
        self.assertNotIn("customer_email", session)
        item = session["line_items"][0]["price_data"]
        self.assertEqual(item["tax_behavior"], "exclusive")
        self.assertEqual(item["product_data"]["tax_code"], sales_tax.CLOTHING)
        shipping = session["shipping_options"][0]["shipping_rate_data"]
        self.assertEqual((shipping["tax_behavior"], shipping["tax_code"]),
                         ("exclusive", sales_tax.SHIPPING))

        order = self.latest_order()
        self.assertEqual(order["tax_status"], "pending")

        # Stripe charged 6% Idaho tax on the tee (shipping separately stated).
        self.fake.paid_session(subtotal=6800, shipping=800, taxes=[
            {"amount": 408, "taxable_amount": 6800, "taxability_reason": "standard_rated",
             "rate": rate("IDAHO", "state", 6.0)}])
        page = client.get(f"/checkout/complete?order={order['number']}")
        self.assertIn("Thank you", page)
        self.assertIn("<span>Sales tax</span><span>$4.08</span>", page)
        self.assertIn("Idaho Sales Tax (6%)", page)
        self.assertIn("<span>Paid</span><span>$80.08</span>", page)

        order = self.latest_order()
        self.assertEqual((order["status"], order["tax_status"], order["tax_cents"],
                          order["total_cents"]), ("paid", "calculated", 408, 8008))
        get = [p for m, p, d in self.fake.calls if m == "GET"][-1]
        self.assertTrue(get.startswith("/checkout/sessions/cs_test_1"))
        self.assertIn({"expand": ["total_details.breakdown"]},
                      [d for m, p, d in self.fake.calls if m == "GET"])

        receipt = db.one("SELECT body_text FROM email_outbox WHERE template = "
                         "'order_confirmation' ORDER BY id DESC LIMIT 1")["body_text"]
        self.assertIn("Sales tax: $4.08", receipt)
        self.assertIn("Idaho Sales Tax (6%): $4.08", receipt)
        self.assertIn("Total: $80.08", receipt)

    def test_state_county_city_and_district_lines_are_kept(self):
        client = self.client()
        self.fill_bag(client)
        self.submit(client, dict(IDAHO, line1="191 5th St W", city="Ketchum", postal="83340"))
        order = self.latest_order()
        self.fake.paid_session(subtotal=6800, shipping=800, taxes=[
            {"amount": 408, "taxable_amount": 6800, "taxability_reason": "standard_rated",
             "rate": rate("IDAHO", "state", 6.0)},
            {"amount": 204, "taxable_amount": 6800, "taxability_reason": "standard_rated",
             "rate": rate("KETCHUM", "city", 3.0, name="Local Option Tax")},
            {"amount": 34, "taxable_amount": 6800, "taxability_reason": "standard_rated",
             "rate": rate("SAMPLE DISTRICT", "district", 0.5)}])
        page = client.get(f"/checkout/complete?order={order['number']}")
        self.assertIn("Idaho Sales Tax (6%)", page)
        self.assertIn("Ketchum Local Option Tax (3%)", page)
        self.assertIn("Sample District Sales Tax (0.5%)", page)
        self.assertIn("<span>Sales tax</span><span>$6.46</span>", page)
        order = self.latest_order()
        self.assertEqual((order["tax_cents"], order["tax_status"]), (646, "calculated"))
        levels = [line["level"] for line in json.loads(order["tax_detail"])]
        self.assertEqual(levels, ["state", "city", "district"])

    def test_a_state_without_registration_is_recorded_as_zero_not_collecting(self):
        client = self.client()
        self.fill_bag(client)
        self.submit(client, UTAH)
        order = self.latest_order()
        self.fake.paid_session(subtotal=6800, shipping=800, taxes=[
            {"amount": 0, "taxable_amount": 0, "taxability_reason": "not_collecting",
             "rate": rate("UTAH", "state", 4.85, state="UT")}])
        page = client.get(f"/checkout/complete?order={order['number']}")
        self.assertIn("<span>Sales tax</span><span>$0.00</span>", page)
        self.assertNotIn("Utah Sales Tax", page, "a $0 line isn't listed")
        order = self.latest_order()
        self.assertEqual((order["tax_cents"], order["tax_status"]), (0, "calculated"))
        self.assertEqual(json.loads(order["tax_detail"])[0]["reason"], "not_collecting")

    def test_discount_and_free_shipping_are_left_to_stripe_tax(self):
        client = self.client()
        self.fill_bag(client, quantity=3)               # $204: free shipping
        client.post("/cart/discount", {"code": "WELCOME10", "csrf_token": client.csrf()})
        self.submit(client)
        session = self.fake.posted("/checkout/sessions")[-1]
        self.assertEqual(session["automatic_tax"], {"enabled": True})
        self.assertEqual(session["discounts"], [{"coupon": "co_test_1"}])
        self.assertNotIn("shipping_options", session, "free shipping: nothing to tax")

    def test_an_address_stripe_cannot_locate_stops_checkout(self):
        client = self.client()
        self.fill_bag(client)
        self.fake.session_error = stripe_api.StripeError(
            "The customer address is missing or not valid for tax purposes.",
            code="customer_tax_location_invalid", status=400)
        page = self.submit(client)
        self.assertEqual(client.last_status, 200, "no redirect to payment")
        self.assertIn("couldn&#x27;t calculate sales tax for this address", page)
        order = self.latest_order()
        self.assertEqual(order["status"], "cancelled", "stock is released")
        self.assertEqual(db.scalar("SELECT count(*) FROM audit_log WHERE action = "
                                   "'tax.address_rejected'", ()), 1)

    def test_stripe_being_unreachable_never_falls_back_to_zero(self):
        client = self.client()
        self.fill_bag(client)
        self.fake.session_error = stripe_api.StripeError("Could not reach Stripe")
        page = self.submit(client)
        self.assertEqual(client.last_status, 200)
        self.assertIn("couldn&#x27;t calculate sales tax just now", page)
        self.assertIn("nothing was charged", page)
        self.assertEqual(self.latest_order()["status"], "cancelled")

    def test_an_incomplete_calculation_flags_the_order(self):
        client = self.client()
        self.fill_bag(client)
        self.submit(client)
        order = self.latest_order()
        self.fake.paid_session(subtotal=6800, shipping=800, taxes=[], status="failed")
        client.get(f"/checkout/complete?order={order['number']}")
        order = self.latest_order()
        self.assertEqual((order["status"], order["tax_status"]), ("paid", "review"))
        self.assertIn(order["number"], [o["number"] for o in sales_tax.needs_review()])

    def test_the_webhook_records_tax_before_the_receipt(self):
        client = self.client()
        self.fill_bag(client)
        self.submit(client)
        order = self.latest_order()
        self.fake.paid_session(subtotal=6800, shipping=800, taxes=[
            {"amount": 408, "taxable_amount": 6800, "taxability_reason": "standard_rated",
             "rate": rate("IDAHO", "state", 6.0)}])
        event = {"id": "evt_test_tax_1", "type": "checkout.session.completed",
                 "data": {"object": {"id": "cs_test_1", "payment_status": "paid",
                                     "payment_intent": "pi_test_1",
                                     "client_reference_id": order["number"],
                                     "automatic_tax": {"enabled": True,
                                                       "status": "complete"},
                                     "total_details": {"amount_tax": 408}}}}
        body = json.dumps(event)
        stamp = int(time.time())
        signature = hmac.new(b"whsec_test_only", f"{stamp}.{body}".encode(),
                             hashlib.sha256).hexdigest()
        client.request("POST", "/webhooks/stripe", body=body, headers={
            "Content-Type": "application/json",
            "Stripe-Signature": f"t={stamp},v1={signature}"})
        self.assertEqual(client.last_status, 200)
        order = self.latest_order()
        self.assertEqual((order["status"], order["tax_status"], order["tax_cents"]),
                         ("paid", "calculated", 408))
        receipt = db.one("SELECT body_text FROM email_outbox WHERE template = "
                         "'order_confirmation' ORDER BY id DESC LIMIT 1")["body_text"]
        self.assertIn("Idaho Sales Tax (6%): $4.08", receipt)


class ExemptCustomerTests(TaxCheckoutTestCase):
    def _sign_in_with(self, until: str | None):
        from app.security import hash_password
        with db.tx():
            db.execute("DELETE FROM users WHERE email = 'exempt@example.com'")
            db.insert("users", email="exempt@example.com",
                      password_hash=hash_password("a long test passphrase"),
                      name="Exempt Buyer", tax_exempt_certificate="ST101-0042",
                      tax_exempt_state="ID", tax_exempt_until=until)
        client = self.client()
        client.post("/login", {"csrf_token": client.csrf("/login"),
                               "email": "exempt@example.com",
                               "password": "a long test passphrase"})
        return client

    def test_a_valid_certificate_makes_the_customer_exempt(self):
        client = self._sign_in_with("2099-12-31")
        self.fill_bag(client)
        self.submit(client, email="exempt@example.com")
        customer = self.fake.posted("/customers")[-1]
        self.assertEqual(customer["tax_exempt"], "exempt")
        self.assertEqual(customer["metadata"]["exemption_certificate"], "ST101-0042")

    def test_an_expired_certificate_is_ignored(self):
        client = self._sign_in_with("2020-01-01")
        self.fill_bag(client)
        self.submit(client, email="exempt@example.com")
        self.assertEqual(self.fake.posted("/customers")[-1]["tax_exempt"], "none")


class TaxOffTests(TaxCheckoutTestCase):
    """Rob's choice until registered: sell as today, no tax added."""
    mode = "off"

    def test_checkout_works_as_before_without_tax(self):
        client = self.client()
        self.fill_bag(client)
        checkout = client.get("/checkout")
        self.assertNotIn("Sales tax", checkout)
        self.assertIn("<span>Total</span>", checkout)
        self.submit(client)
        self.assertEqual(client.last_status, 303)
        self.assertEqual(self.fake.posted("/customers"), [])
        session = self.fake.posted("/checkout/sessions")[-1]
        self.assertEqual(session["automatic_tax"], {"enabled": False})
        self.assertIn("customer_email", session)
        sent = dict(stripe_api.encode_form(session))          # what goes on the wire
        self.assertFalse([key for key in sent if "tax_code" in key or "tax_behavior" in key])
        order = self.latest_order()
        self.fake.session = {"id": "cs_test_1", "payment_status": "paid",
                             "payment_intent": "pi_test_1", "amount_total": 7600,
                             "automatic_tax": {"enabled": False, "status": None},
                             "total_details": {"amount_tax": 0}}
        page = client.get(f"/checkout/complete?order={order['number']}")
        self.assertNotIn("Sales tax", page)
        self.assertEqual(self.latest_order()["tax_status"], "not_collected")


class FailClosedTests(TaxCheckoutTestCase):
    def test_tax_on_without_live_payments_stops_before_any_order(self):
        config.stripe_secret_key = ""                       # demo mode
        client = self.client()
        self.fill_bag(client)
        before = db.scalar("SELECT count(*) FROM orders", ())
        page = self.submit(client)
        self.assertEqual(client.last_status, 200)
        self.assertIn("checkout is paused", page)
        self.assertEqual(db.scalar("SELECT count(*) FROM orders", ()), before)

    def test_a_mistyped_setting_pauses_checkout(self):
        config.sales_tax = "yes"
        client = self.client()
        self.fill_bag(client)
        page = self.submit(client)
        self.assertIn("Checkout is paused while sales tax is set up", page)
        health = json.loads(client.get("/healthz"))
        self.assertEqual(health["sales_tax"], "misconfigured (yes)")


class AdminSalesTaxTests(TaxCheckoutTestCase):
    def _admin(self):
        client = self.client()
        client.post("/login", {"csrf_token": client.csrf("/login"),
                               "email": "info@moglifestyle.fit",
                               "password": "mog-admin-2026"})
        return client

    def test_the_page_shows_status_registrations_and_sources(self):
        page = self._admin().get("/admin/sales-tax")
        self.assertIn(">stripe<", page)
        self.assertIn(">active<", page)
        self.assertIn("US ID · active", page)
        for source in sales_tax.SOURCES:
            self.assertIn(source["url"].split("/")[2], page)
        self.assertIn("Resort-city taxes", page)

    def test_the_address_checker_compares_stripe_with_the_sources(self):
        self.fake.calculation = {
            "id": "taxcalc_test", "amount_total": 5568, "tax_amount_exclusive": 270,
            "tax_breakdown": [{"amount": 270, "taxable_amount": 4498,
                               "taxability_reason": "standard_rated",
                               "tax_rate_details": {"percentage_decimal": "6.0",
                                                    "state": "ID",
                                                    "tax_type": "sales_tax"}}]}
        client = self._admin()
        page = client.post("/admin/sales-tax/check",
                           {"csrf_token": client.csrf("/admin/sales-tax")})
        self.assertIn("Boise, ID (state rate)", page)
        self.assertIn("Idaho 6% once registered", page)
        self.assertIn("$2.70 — ID sales_tax 6.0% $2.70 (standard_rated)", page)
        calcs = self.fake.posted("/tax/calculations")
        self.assertEqual(len(calcs), len(sales_tax.REPRESENTATIVE_ADDRESSES))
        self.assertEqual(calcs[0]["customer_details"]["address"]["line1"], "700 W Jefferson St")
        self.assertEqual(calcs[0]["shipping_cost"]["tax_code"], sales_tax.SHIPPING)

    def test_staff_cannot_open_it(self):
        from app.security import hash_password
        with db.tx():
            db.execute("DELETE FROM users WHERE email = 'staff@example.com'")
            db.insert("users", email="staff@example.com", role="staff",
                      password_hash=hash_password("a long staff passphrase"))
        client = self.client()
        client.post("/login", {"csrf_token": client.csrf("/login"),
                               "email": "staff@example.com",
                               "password": "a long staff passphrase"})
        client.get("/admin/sales-tax")
        self.assertEqual(client.last_status, 403)

    def test_recording_and_removing_an_exemption(self):
        client = self._admin()
        user_id = db.scalar("SELECT id FROM users WHERE email = 'info@moglifestyle.fit'", ())
        path = f"/admin/customers/{user_id}/tax-exemption"
        client.post(path, {"csrf_token": client.csrf(path), "certificate": "ST101-9",
                           "state": "id", "until": "2030-01-31"})
        row = db.one("SELECT * FROM users WHERE id = ?", (user_id,))
        self.assertEqual((row["tax_exempt_certificate"], row["tax_exempt_state"],
                          row["tax_exempt_until"]), ("ST101-9", "ID", "2030-01-31"))
        page = client.post(path, {"csrf_token": client.csrf(path), "certificate": "X",
                                  "state": "", "until": ""})
        self.assertIn("two-letter state", page)
        client.post(path, {"csrf_token": client.csrf(path), "certificate": "",
                           "state": "", "until": ""})
        row = db.one("SELECT * FROM users WHERE id = ?", (user_id,))
        self.assertEqual((row["tax_exempt_certificate"], row["tax_exempt_until"]), ("", None))

    def test_products_carry_a_tax_category(self):
        client = self._admin()
        product = db.one("SELECT * FROM products WHERE slug = ?", (PRODUCT,))
        self.assertEqual(product["tax_code"], sales_tax.CLOTHING)
        page = client.get(f"/admin/products/{product['id']}")
        self.assertIn('name="tax_code"', page)
        self.assertIn("Clothing and footwear", page)


class SalesTaxUnitTests(StoreTestCase):
    def test_exemption_needs_a_certificate_and_a_current_date(self):
        row = {"tax_exempt_certificate": "A1", "tax_exempt_state": "ID",
               "tax_exempt_until": "2026-12-31"}

        class Row(dict):
            def keys(self):
                return super().keys()

        self.assertIsNotNone(sales_tax.exemption_for(Row(row), today=date(2026, 12, 31)))
        self.assertIsNone(sales_tax.exemption_for(Row(row), today=date(2027, 1, 1)))
        self.assertIsNone(sales_tax.exemption_for(Row(row, tax_exempt_certificate="  ")))
        self.assertIsNone(sales_tax.exemption_for(Row(row, tax_exempt_until="soon")))
        self.assertIsNotNone(sales_tax.exemption_for(Row(row, tax_exempt_until=None)))
        self.assertIsNone(sales_tax.exemption_for(None))

    def test_a_breakdown_that_does_not_add_up_is_flagged(self):
        product = self.make_product(price_cents=5000, stock=5)
        from app import orders
        from tests.test_orders import SHIPPING
        order = orders.create_from_cart(self.make_cart((product["variant_id"], 1)),
                                        email="a@b.co", user_id=None, shipping=SHIPPING)
        original = config.sales_tax
        config.sales_tax = "stripe"
        try:
            sales_tax.record_from_session(order, {
                "automatic_tax": {"enabled": True, "status": "complete"},
                "amount_total": 5800 + 400,
                "total_details": {"amount_tax": 400, "breakdown": {"taxes": [
                    {"amount": 300, "rate": rate("IDAHO", "state", 6.0)}]}}})
        finally:
            config.sales_tax = original
        row = db.one("SELECT * FROM orders WHERE id = ?", (order["id"],))
        self.assertEqual((row["tax_status"], row["tax_cents"]), ("review", 400))

    def test_status_text(self):
        original = (config.sales_tax, config.stripe_secret_key)
        try:
            config.sales_tax, config.stripe_secret_key = "off", ""
            self.assertEqual(sales_tax.status_text(), "off")
            config.sales_tax = "stripe"
            self.assertEqual(sales_tax.status_text(), "stripe (blocked: payments not live)")
            config.stripe_secret_key = "sk_test_x"
            self.assertEqual(sales_tax.status_text(), "stripe")
        finally:
            config.sales_tax, config.stripe_secret_key = original

    def test_every_source_is_linked_dated_and_official_where_it_can_be(self):
        for source in sales_tax.SOURCES:
            with self.subTest(topic=source["topic"]):
                self.assertTrue(source["url"].startswith("https://"))
                self.assertRegex(source["verified"], r"^\d{4}-\d{2}-\d{2}$")
                if not source["topic"].startswith("Stripe"):
                    host = source["url"].split("/")[2]
                    self.assertTrue(host.endswith("idaho.gov"), host)

    def test_tax_codes_are_stripe_s(self):
        self.assertEqual(sales_tax.CLOTHING, "txcd_30011000")
        self.assertEqual(sales_tax.SHIPPING, "txcd_92010001")
        self.assertEqual(sales_tax.GENERAL_GOODS, "txcd_99999999")
