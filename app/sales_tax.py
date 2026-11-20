"""Sales tax, calculated by Stripe Tax from the customer's full address.

How it works (docs/SALES_TAX.md has the setup and the evidence):

* MOG_SALES_TAX=off (the default) adds no tax.  That is Rob's decision of
  2026-11-20: MOG Lifestyle has no seller's permit yet, so nothing may be
  collected; checkout keeps selling as before.
* MOG_SALES_TAX=stripe hands the calculation to Stripe Tax.  At payment a
  Stripe Customer is created with the validated shipping address (street,
  city, state, ZIP -- never the state or ZIP alone), each product's tax code
  and the Shipping tax code; Stripe applies state, county, city and district
  rules, discounts and exemptions, and shows the tax as its own line before
  the customer pays.  The amount actually charged is read back from Stripe
  and stored on the order, the confirmation page and the receipt.
* Nothing here guesses.  If tax is switched on but can't be calculated --
  Stripe unreachable, address not locatable, payments not live, a mistyped
  setting -- checkout stops with a clear message instead of charging zero.
  If Stripe reports anything but a complete calculation for a paid order,
  the order is flagged for review in the admin.
* Stripe only collects where the account has a registration (Dashboard >
  Tax > Registrations); elsewhere it returns zero with the reason
  "not_collecting".  Registering is Rob's step, not code.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date
from typing import Any, Mapping

from . import db, stripe_api
from .config import config
from .security import audit

MODES = ("off", "stripe")

# Stripe product tax codes (https://docs.stripe.com/tax/tax-codes, verified
# 2026-11-20).  Treat them as exact strings.
CLOTHING = "txcd_30011000"            # Clothing and footwear
GENERAL_GOODS = "txcd_99999999"       # General - tangible goods
SHIPPING = "txcd_92010001"            # Shipping
TAX_CODES = (
    (CLOTHING, "Clothing and footwear"),
    (GENERAL_GOODS, "General tangible goods"),
)

# Stripe error codes meaning "this address can't be used for tax"
# (https://docs.stripe.com/error-codes, verified 2026-11-20).
LOCATION_ERRORS = frozenset({
    "customer_tax_location_invalid", "shipping_address_invalid",
    "invalid_tax_location", "taxes_calculation_failed",
})

ADDRESS_MESSAGE = ("We couldn't calculate sales tax for this address. Check the "
                   "street address, city, state and ZIP code, then try again.")


class TaxUnavailable(Exception):
    """Sales tax is on but can't be calculated; checkout must not proceed."""


# ------------------------------------------------------------------- mode

def mode() -> str:
    return config.sales_tax


def enabled() -> bool:
    """True whenever tax must be calculated -- including a mistyped setting,
    which then stops checkout rather than quietly charging nothing."""
    return mode() != "off"


def ready_for_checkout() -> None:
    """Raise TaxUnavailable unless a payment can carry a real calculation."""
    if not enabled():
        return
    if mode() not in MODES:
        audit("tax.misconfigured", detail=f"MOG_SALES_TAX={mode()!r}")
        raise TaxUnavailable("Checkout is paused while sales tax is set up. "
                             "Please try again shortly.")
    if not config.payments_live:
        raise TaxUnavailable("Sales tax can't be calculated without live Stripe "
                             "payments, so checkout is paused.")


def status_text() -> str:
    """One line for the admin and /healthz."""
    if mode() == "off":
        return "off"
    if mode() not in MODES:
        return f"misconfigured ({mode()})"
    return "stripe" if config.payments_live else "stripe (blocked: payments not live)"


# ------------------------------------------------------------- exemptions

def exemption_for(user: Mapping[str, Any] | None, *, today: date | None = None
                  ) -> dict[str, str] | None:
    """The customer's exemption certificate, if one is on file and current.

    Recorded by staff in Admin > Customers from a certificate the customer
    provided (Idaho: Form ST-101).  Only applies to a signed-in customer.
    """
    if not user:
        return None
    keys = user.keys() if hasattr(user, "keys") else []
    certificate = (user["tax_exempt_certificate"] if "tax_exempt_certificate" in keys else "") or ""
    if not certificate.strip():
        return None
    until = (user["tax_exempt_until"] if "tax_exempt_until" in keys else None) or ""
    if until:
        try:
            if date.fromisoformat(until) < (today or date.today()):
                return None
        except ValueError:
            return None                      # unreadable expiry: not trusted
    return {"certificate": certificate.strip(),
            "state": (user["tax_exempt_state"] or "").strip(),
            "until": until}


# ---------------------------------------------------------------- payment

def stripe_customer(email: str, address: Mapping[str, str],
                    user: Mapping[str, Any] | None) -> dict[str, Any]:
    """The Stripe Customer that carries the tax location into Checkout.

    Checkout taxes an existing Customer's saved shipping address
    (https://docs.stripe.com/tax/checkout/page); the billing address is set
    to the same validated address so tax never falls back to a guess.
    """
    location = {
        "line1": address.get("line1", ""),
        "line2": address.get("line2", "") or None,
        "city": address.get("city", ""),
        "state": address.get("region", ""),
        "postal_code": address.get("postal", ""),
        "country": (address.get("country") or "US").upper(),
    }
    exemption = exemption_for(user)
    customer: dict[str, Any] = {
        "email": email,
        "name": address.get("name", "") or None,
        "address": location,
        "shipping": {"name": address.get("name", "") or email, "address": location,
                     "phone": address.get("phone", "") or None},
        "tax_exempt": "exempt" if exemption else "none",
        "metadata": {"source": "mog-checkout"},
    }
    if exemption:
        customer["metadata"].update(
            exemption_certificate=exemption["certificate"],
            exemption_state=exemption["state"])
    return customer


def mark_order(order_id: int, status: str) -> None:
    with db.tx():
        db.update("orders", "id = ?", (order_id,), tax_status=status)


def record_from_session(order: Mapping[str, Any], session: Mapping[str, Any]) -> None:
    """Store the tax Stripe actually charged, before the receipt goes out.

    `session` should be retrieved with the tax breakdown expanded.  Anything
    short of a complete calculation flags the order for review -- the
    customer has paid what Stripe showed them, so it is recorded as is.
    """
    if session.get("demo"):
        mark_order(order["id"], "not_collected" if not enabled() else "review")
        return
    automatic = session.get("automatic_tax") or {}
    if not automatic.get("enabled"):
        mark_order(order["id"], "review" if enabled() else "not_collected")
        if enabled():
            audit("tax.review", subject=order["number"],
                  detail="paid without automatic tax")
        return

    totals = session.get("total_details") or {}
    amount_tax = int(totals.get("amount_tax") or 0)
    taxes = ((totals.get("breakdown") or {}).get("taxes")) or []
    lines = []
    for entry in taxes:
        rate = entry.get("rate") or {}
        lines.append({
            "name": rate.get("display_name") or "Sales tax",
            "jurisdiction": rate.get("jurisdiction") or "",
            "level": rate.get("jurisdiction_level") or "",
            "state": rate.get("state") or "",
            "percentage": rate.get("percentage"),
            "amount": int(entry.get("amount") or 0),
            "taxable": entry.get("taxable_amount"),
            "reason": entry.get("taxability_reason") or "",
        })

    problems = []
    if automatic.get("status") != "complete":
        problems.append(f"automatic tax status {automatic.get('status')!r}")
    if not taxes:
        problems.append("no tax breakdown returned")
    elif sum(line["amount"] for line in lines) != amount_tax:
        problems.append("breakdown doesn't add up to the tax charged")
    total = session.get("amount_total")
    if not isinstance(total, int):
        problems.append("no total from Stripe")
        total = order["total_cents"] + amount_tax

    status = "review" if problems else "calculated"
    with db.tx():
        db.update("orders", "id = ?", (order["id"],),
                  tax_cents=amount_tax, total_cents=total,
                  tax_status=status, tax_detail=json.dumps(lines))
    if problems:
        audit("tax.review", subject=order["number"], detail="; ".join(problems))


# ---------------------------------------------------------------- display

@dataclass
class TaxLine:
    label: str
    amount_cents: int


def breakdown(order: Mapping[str, Any]) -> list[TaxLine]:
    """Jurisdiction lines for the confirmation, receipt and admin."""
    try:
        lines = json.loads(order["tax_detail"] or "[]")
    except (KeyError, IndexError, TypeError, ValueError):
        return []
    out = []
    for line in lines:
        if not line.get("amount"):
            continue
        place = (line.get("jurisdiction") or line.get("state") or "").strip()
        place = place.title() if place.isupper() else place
        pct = line.get("percentage")
        rate = f" ({_percent(pct)})" if pct not in (None, "") else ""
        label = " ".join(x for x in (place, line.get("name") or "Sales tax") if x)
        out.append(TaxLine(f"{label}{rate}", int(line["amount"])))
    return out


def _percent(value: Any) -> str:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return str(value)
    text = f"{number:.4f}".rstrip("0").rstrip(".")
    return f"{text}%"


STATUS_LABELS = {
    "": "Before sales tax",
    "not_collected": "Not collected",
    "pending": "Awaiting payment",
    "calculated": "Calculated by Stripe Tax",
    "review": "Needs review",
}


def needs_review() -> list[Any]:
    return db.query(
        "SELECT * FROM orders WHERE tax_status = 'review' "
        "ORDER BY created_at DESC LIMIT 50")


# ------------------------------------------------- admin address checker

@dataclass
class Check:
    label: str
    address: dict[str, str]
    expect: str                    # what the verified sources say to expect


# Public buildings, one per kind of case.  Expectations come from the
# sources below; "verify" marks what no official page settled.
REPRESENTATIVE_ADDRESSES = (
    Check("Boise, ID (state rate)",
          {"line1": "700 W Jefferson St", "city": "Boise", "state": "ID",
           "postal_code": "83702", "country": "US"},
          "Idaho 6% once registered in Idaho; $0 (not collecting) before."),
    Check("Ketchum, ID (resort city)",
          {"line1": "191 5th St W", "city": "Ketchum", "state": "ID",
           "postal_code": "83340", "country": "US"},
          "Idaho 6%, plus any resort-city tax Stripe applies -- verify: "
          "Idaho's page lists no rates."),
    Check("Sandpoint, ID (resort city)",
          {"line1": "1123 Lake St", "city": "Sandpoint", "state": "ID",
           "postal_code": "83864", "country": "US"},
          "Idaho 6%, plus any resort-city tax Stripe applies -- verify."),
    Check("Salt Lake City, UT (not registered)",
          {"line1": "350 N State St", "city": "Salt Lake City", "state": "UT",
           "postal_code": "84103", "country": "US"},
          "$0, reason not_collecting -- no Utah registration."),
    Check("Seattle, WA (not registered)",
          {"line1": "600 4th Ave", "city": "Seattle", "state": "WA",
           "postal_code": "98104", "country": "US"},
          "$0, reason not_collecting -- no Washington registration."),
)


def preview(address: Mapping[str, str], *, amount_cents: int = 4498,
            shipping_cents: int = 800, tax_code: str = CLOTHING) -> dict[str, Any]:
    """Ask Stripe Tax what it would charge at an address (no payment).

    Uses the standalone Tax Calculations API.  Field names below the top
    level are read defensively: Stripe's reference for them could not be
    loaded when this was written (see docs/SALES_TAX.md).
    """
    payload = {
        "currency": config.currency,
        "line_items": [{"amount": amount_cents, "reference": "preview",
                        "tax_code": tax_code, "tax_behavior": "exclusive"}],
        "shipping_cost": {"amount": shipping_cents, "tax_code": SHIPPING},
        "customer_details": {"address": dict(address), "address_source": "shipping"},
    }
    try:
        result = stripe_api.calculate_tax(payload)
    except stripe_api.StripeError as exc:
        return {"ok": False, "error": str(exc), "code": exc.code}
    rows = []
    for entry in result.get("tax_breakdown") or []:
        details = entry.get("tax_rate_details") or {}
        rows.append({
            "amount": int(entry.get("amount") or 0),
            "reason": entry.get("taxability_reason") or "",
            "rate": details.get("percentage_decimal") or "",
            "state": details.get("state") or "",
            "type": details.get("tax_type") or details.get("display_name") or "",
            "taxable": entry.get("taxable_amount"),
        })
    return {"ok": True, "tax_cents": int(result.get("tax_amount_exclusive") or 0),
            "total_cents": result.get("amount_total"), "rows": rows,
            "id": result.get("id", "")}


# ------------------------------------------------------- source register

VERIFIED = "2026-11-20"

# Every rule this component relies on, where it was read, and when.  Shown in
# Admin > Sales tax; re-check each item at least yearly and whenever Idaho or
# Stripe publishes a change.  "flag" marks what the sources did not settle.
SOURCES: tuple[dict[str, str], ...] = (
    {"topic": "Idaho state rate",
     "fact": "Idaho's sales tax rate is 6% (use tax also 6%).",
     "url": "https://tax.idaho.gov/taxes/sales-use/online-guide/",
     "page_updated": "2026-04-01", "verified": VERIFIED, "flag": ""},
    {"topic": "Shipping charges",
     "fact": "Shipping and handling for delivery directly to the buyer is not part "
             "of the taxable price when separately stated.",
     "url": "https://tax.idaho.gov/taxes/sales-use/online-guide/",
     "page_updated": "2026-04-01", "verified": VERIFIED, "flag": ""},
    {"topic": "Seller's permit",
     "fact": "Almost every Idaho seller needs a seller's permit; starting without "
             "applying can be fined. Idaho-based sellers collect on sales to "
             "Idaho buyers.",
     "url": "https://tax.idaho.gov/taxes/sales-use/permits/who-needs-a-sellers-permit/",
     "page_updated": "2026-10-05", "verified": VERIFIED, "flag": ""},
    {"topic": "Small seller exemption",
     "fact": "Only Idaho-resident individuals/sole proprietors with $5,000 or less "
             "gross sales a year, no business entity, no permanent place of "
             "business. A growing online store is unlikely to qualify.",
     "url": "https://tax.idaho.gov/smallseller",
     "page_updated": "2026-07-01", "verified": VERIFIED, "flag": ""},
    {"topic": "Other states",
     "fact": "Sellers without a physical presence in Idaho must collect once Idaho "
             "sales exceed $100,000 a year; other states set their own "
             "thresholds (Stripe Tax monitoring tracks them).",
     "url": "https://tax.idaho.gov/taxes/sales-use/guides-for-certain-groups/online-sellers/online-guide/",
     "page_updated": "2024-06-07", "verified": VERIFIED, "flag": ""},
    {"topic": "Clothing",
     "fact": "Idaho's list of exemptions has no clothing or sales-tax-holiday "
             "entry, so clothing appears taxable at 6%.",
     "url": "https://tax.idaho.gov/taxes/sales-use/exemptions/types-of-exemptions/",
     "page_updated": "2025-08-26", "verified": VERIFIED,
     "flag": "Inference: no page states outright that clothing is taxable."},
    {"topic": "Resort-city taxes",
     "fact": "23 resort cities (e.g. Ketchum, Sun Valley, McCall, Sandpoint) may "
             "add a local sales tax; some limit it to lodging, liquor by the drink "
             "and restaurant food. The page lists no rates.",
     "url": "https://tax.idaho.gov/taxes/sales-use/sales-tax/local-sales-tax/city-sales-tax/",
     "page_updated": "2026-10-15", "verified": VERIFIED,
     "flag": "Rates, and whether they apply to clothing shipped in from outside "
             "the city, are not stated. Check with Stripe's address checker and "
             "each city."},
    {"topic": "Resort-city tax law",
     "fact": "A resort city's sales tax covers part or all of the sales taxable "
             "under the state sales tax act (Idaho Code 50-1046).",
     "url": "https://legislature.idaho.gov/statutesrules/idstat/Title50/T50CH10/SECT50-1046",
     "page_updated": "", "verified": VERIFIED,
     "flag": "Sourcing for delivered goods is not settled by Title 50."},
    {"topic": "Exemption certificates",
     "fact": "Exempt buyers (e.g. resellers) give the seller a completed Form "
             "ST-101, Sales Tax Resale or Exemption Certificate.",
     "url": "https://tax.idaho.gov/taxes/sales-use/exemptions/types-of-exemptions/",
     "page_updated": "2025-08-26", "verified": VERIFIED, "flag": ""},
    {"topic": "Stripe Tax: registrations",
     "fact": "Register with the tax authority first; Stripe Tax calculates zero "
             "where the account has no registration.",
     "url": "https://docs.stripe.com/tax/set-up",
     "page_updated": "", "verified": VERIFIED, "flag": ""},
    {"topic": "Stripe Tax: Checkout",
     "fact": "Checkout taxes an existing Customer's saved shipping address; the "
             "tax charged is total_details.amount_tax.",
     "url": "https://docs.stripe.com/tax/checkout/page",
     "page_updated": "", "verified": VERIFIED, "flag": ""},
    {"topic": "Stripe Tax: session fields",
     "fact": "automatic_tax.status is complete, failed or requires_location_inputs; "
             "total_details.breakdown.taxes lists each jurisdiction's rate.",
     "url": "https://docs.stripe.com/api/checkout/sessions/object",
     "page_updated": "", "verified": VERIFIED, "flag": ""},
    {"topic": "Stripe Tax: tax codes",
     "fact": "Clothing and footwear txcd_30011000; Shipping txcd_92010001; "
             "General tangible goods txcd_99999999.",
     "url": "https://docs.stripe.com/tax/tax-codes",
     "page_updated": "", "verified": VERIFIED, "flag": ""},
    {"topic": "Stripe Tax: exemptions",
     "fact": "A Customer's tax_exempt is none, exempt or reverse.",
     "url": "https://docs.stripe.com/api/customers/create",
     "page_updated": "", "verified": VERIFIED, "flag": ""},
    {"topic": "Stripe Tax: monitoring",
     "fact": "Threshold monitoring flags states where sales approach a "
             "registration threshold; confirming the obligation is up to you.",
     "url": "https://docs.stripe.com/tax/monitoring",
     "page_updated": "", "verified": VERIFIED, "flag": ""},
    {"topic": "Stripe Tax: pricing",
     "fact": "Pay as you go: 0.5% per transaction where registered for no-code "
             "integrations (Checkout); $0.50 per transaction for API integrations.",
     "url": "https://stripe.com/tax/pricing",
     "page_updated": "", "verified": VERIFIED,
     "flag": "Confirm with Stripe which price applies to this Checkout setup."},
)
