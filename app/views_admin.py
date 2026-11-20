"""The operations console.

The client answered "No — HesMartech can manage updates" on the CMS question,
so this is the surface the operator uses: orders, fulfilment, catalogue,
inventory, customers, promotions, messages and an audit trail.
"""
from __future__ import annotations

import csv
import io
import re
import urllib.parse
from datetime import datetime, timedelta, timezone
from typing import Any

from . import accounts, catalog, db, discounts, mailer, orders, sales_tax, stripe_api
from .config import config
from .security import audit, slugify
from .ui import (
    E, admin_layout, badge, button, csrf_input, field, money, table,
)
from .web import (
    HttpError, Redirect, Request, Response, Router, html_response, redirect,
    Response as Resp,
)

router = Router()


# ------------------------------------------------------------------ access

def _sign_in_url(request: Request) -> str:
    # Only a GET can be replayed after signing in; a POST lands on the console.
    target = request.url_for_self() if request.method in ("GET", "HEAD") else "/admin"
    return "/login?" + urllib.parse.urlencode({"next": target})


def require_staff(request: Request):
    """Staff or admin, signed in within the last `admin_session_hours`.

    Anonymous visitors are sent to sign in and brought back afterwards;
    signed-in customers get a 403.
    """
    user = request.user
    if user is None:
        raise Redirect(_sign_in_url(request))
    if user["role"] not in ("staff", "admin"):
        raise HttpError(403, "Staff access only.")
    _enforce_session_age(request, user)
    return user


def require_admin(request: Request):
    """Administrators only: revenue and customer analytics are not staff tools."""
    user = require_staff(request)
    if user["role"] != "admin":
        raise HttpError(403, "This page is limited to administrators.")
    return user


def _enforce_session_age(request: Request, user: Any) -> None:
    """End a privileged session a fixed time after sign-in, however busy.

    Customer sessions last `session_days`; a console session showing revenue
    and customer records should not.  Fails closed: a session whose start time
    cannot be read is treated as expired.
    """
    hours = config.admin_session_hours
    session = request.session
    if hours <= 0 or session is None:
        return
    try:
        started = datetime.strptime(session["created_at"][:19], "%Y-%m-%d %H:%M:%S")
        age = datetime.now(timezone.utc) - started.replace(tzinfo=timezone.utc)
        fresh = age <= timedelta(hours=hours)
    except (KeyError, IndexError, TypeError, ValueError):
        fresh = False
    if fresh:
        return
    accounts.destroy_session(session["id"])
    audit("auth.session_expired", actor=user["email"],
          detail=f"console session older than {hours}h", ip=request.remote_addr)
    raise Redirect(
        _sign_in_url(request),
        flash=f"For security, console sessions end {hours} hours after signing in. "
              f"Please sign in again.",
        tone="error",
    )


_FORMULA_START = ("=", "+", "-", "@", "\t", "\r")
_PLAIN_NUMBER = re.compile(r"-?\d+(\.\d+)?")


def csv_safe(value: Any) -> Any:
    """Defuse spreadsheet formulas in exported text (CSV injection).

    A customer can type `=HYPERLINK(...)` into a name or address field; Excel
    and Sheets would execute it when an operator opens the export.  Prefixing
    a quote makes it inert text.  Plain numbers, negative ones included, are
    left alone so they stay numbers.
    """
    if isinstance(value, str) and value.startswith(_FORMULA_START) \
            and not _PLAIN_NUMBER.fullmatch(value):
        return "'" + value
    return value


def _actor(request: Request) -> str:
    return request.user["email"] if request.user else "anonymous"


# ---------------------------------------------------------------- overview

@router.get("/admin")
def dashboard(request: Request) -> Response:
    require_staff(request)
    stats = orders.metrics(30)
    series = orders.revenue_series(14)
    peak = max((cents for _, cents in series), default=0) or 1
    bars = "".join(
        f'<span style="height:{max(2, round(100 * cents / peak))}%" '
        f'title="{E(day)}: {money(cents)}"></span>'
        for day, cents in series
    )
    sellers = orders.best_sellers(5)
    pending_orders = orders.recent(8, status="paid")
    low = catalog.low_stock()[:8]

    stat_cards = "".join(
        f'<div class="stat"><span class="stat__label">{E(label)}</span>'
        f'<span class="stat__value">{E(value)}</span>'
        f'<span class="stat__note">{E(note)}</span></div>'
        for label, value, note in [
            ("Revenue", money(stats["revenue_cents"]), "last 30 days"),
            ("Orders", stats["orders"], "last 30 days"),
            ("Average order", money(stats["aov_cents"]), "last 30 days"),
            ("To ship", stats["awaiting_fulfilment"], "paid, not yet shipped"),
            ("Customers", stats["customers"], f"{stats['subscribers']} subscribers"),
            ("Low stock", stats["low_stock"], "variants at or below threshold"),
        ]
    )

    seller_rows = [
        [f'<a href="/product/{E(s["slug"])}">{E(s["title"])}</a>',
         f'<span class="num">{s["units"]}</span>',
         f'<span class="num">{money(s["cents"])}</span>']
        for s in sellers
    ]
    ship_rows = [
        [f'<a href="/admin/orders/{o["id"]}">{E(o["number"])}</a>',
         E(o["ship_name"]), f'<span class="num">{money(o["total_cents"])}</span>',
         E(o["created_at"][:16])]
        for o in pending_orders
    ]
    low_rows = [
        [E(v["title"]), E(v["sku"]),
         f'<span class="num">{v["available"]}</span>']
        for v in low
    ]

    alerts = []
    if stats["pending"]:
        alerts.append(
            f'{stats["pending"]} pending order(s) still holding stock — these '
            f'auto-release after {orders.RESERVATION_MINUTES} minutes.'
        )
    if stats["unread_messages"]:
        alerts.append(f'{stats["unread_messages"]} unread customer message(s).')
    if not config.payments_live:
        alerts.append("Stripe is in demo mode — set STRIPE_SECRET_KEY to take real payments.")
    if not config.email_live:
        alerts.append("Email is in console mode — set SMTP_HOST to deliver mail.")
    alert_html = "".join(f"<li>{E(a)}</li>" for a in alerts)
    analytics_link = (
        '<a class="btn btn--quiet btn--small" href="/admin/analytics">Full analytics</a>'
        if request.user["role"] == "admin" else ""
    )

    content = f"""
<div class="stat-row">{stat_cards}</div>

{f'<div class="panel"><div class="panel__head"><h2>Needs attention</h2></div>'
 f'<div class="panel__body"><ul class="prose">{alert_html}</ul></div></div>' if alerts else ''}

<div class="panel">
  <div class="panel__head">
    <h2>Revenue · last 14 days</h2>
    <span class="cluster"><span class="muted">{money(sum(c for _, c in series))} total</span>
      {analytics_link}</span>
  </div>
  <div class="panel__body"><div class="sparkline">{bars}</div></div>
</div>

<div class="split">
  <div class="panel">
    <div class="panel__head"><h2>Awaiting fulfilment</h2>
      <a class="btn btn--quiet btn--small" href="/admin/orders?status=paid">All</a></div>
    {table(["Order", "Customer", "Total", "Placed"], ship_rows,
           empty="Nothing waiting to ship.")}
  </div>
  <div class="panel">
    <div class="panel__head"><h2>Best sellers</h2></div>
    {table(["Product", "Units", "Revenue"], seller_rows,
           empty="No sales yet.")}
  </div>
</div>

<div class="panel">
  <div class="panel__head"><h2>Low stock</h2>
    <a class="btn btn--quiet btn--small" href="/admin/inventory">Manage inventory</a></div>
  {table(["Product", "SKU", "Available"], low_rows, empty="Everything is well stocked.")}
</div>
"""
    return html_response(admin_layout(request, content, title="Overview", active="/admin"))


# ------------------------------------------------------------------ orders

@router.get("/admin/orders")
def admin_orders(request: Request) -> Response:
    require_staff(request)
    status = request.get("status")
    search = request.get("q")
    rows = orders.recent(200, status=status, search=search)

    status_links = "".join(
        f'<a class="chip{" is-active" if status == value else ""}" '
        f'href="/admin/orders{"?status=" + value if value else ""}">{E(label)}</a>'
        for value, label in [("", "All"), ("pending", "Pending"), ("paid", "Paid"),
                             ("fulfilled", "Shipped"), ("cancelled", "Cancelled"),
                             ("refunded", "Refunded")]
    )
    order_rows = [
        [f'<a href="/admin/orders/{o["id"]}">{E(o["number"])}</a>',
         E(o["created_at"][:16]),
         f'{E(o["ship_name"])}<br><span class="muted">{E(o["email"])}</span>',
         badge(orders.STATUS_LABELS[o["status"]], o["status"]),
         f'<span class="num">{o["item_count"]}</span>',
         f'<span class="num">{money(o["total_cents"])}</span>']
        for o in rows
    ]
    content = f"""
<form class="filter-bar" method="get" action="/admin/orders">
  {status_links}
  <input name="q" value="{E(search)}" placeholder="Order, name or email">
  <button class="btn btn--small btn--ghost" type="submit">Search</button>
  <a class="btn btn--small btn--quiet" href="/admin/orders/export{'?status=' + E(status) if status else ''}">
    Export CSV</a>
</form>
<div class="panel">
  {table(["Order", "Placed", "Customer", "Status", "Items", "Total"], order_rows,
         empty="No orders match that filter.")}
</div>
"""
    return html_response(admin_layout(request, content, title="Orders",
                                      active="/admin/orders"))


@router.get("/admin/orders/export")
def admin_orders_export(request: Request) -> Response:
    require_staff(request)
    rows = orders.recent(5000, status=request.get("status"))
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow([
        "number", "created_at", "status", "email", "name", "city", "state",
        "postal", "items", "subtotal", "discount", "shipping", "tax", "total",
        "discount_code", "carrier", "tracking",
    ])
    for o in rows:
        writer.writerow([csv_safe(cell) for cell in [
            o["number"], o["created_at"], o["status"], o["email"], o["ship_name"],
            o["ship_city"], o["ship_region"], o["ship_postal"], o["item_count"],
            f"{o['subtotal_cents'] / 100:.2f}", f"{o['discount_cents'] / 100:.2f}",
            f"{o['shipping_cents'] / 100:.2f}", f"{o['tax_cents'] / 100:.2f}",
            f"{o['total_cents'] / 100:.2f}", o["discount_code"],
            o["tracking_carrier"], o["tracking_number"],
        ]])
    audit("orders.export", actor=_actor(request), detail=f"{len(rows)} rows")
    return Resp(
        buffer.getvalue(), content_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="mog-orders.csv"'},
    )


@router.get("/admin/orders/<int:order_id>")
def admin_order_detail(request: Request, order_id: int) -> Response:
    require_staff(request)
    order = orders.get(order_id)
    if order is None:
        raise HttpError(404, "Order not found.")
    items = orders.items_for(order_id)

    item_rows = [
        [f'<a href="/product/{E(i["slug"])}">{E(i["title"])}</a>'
         f'<br><span class="muted">{E(i["variant_label"])}</span>',
         E(i["sku"]), f'<span class="num">{i["quantity"]}</span>',
         f'<span class="num">{money(i["unit_cents"])}</span>',
         f'<span class="num">{money(i["unit_cents"] * i["quantity"])}</span>']
        for i in items
    ]

    actions = ""
    if order["status"] == "paid":
        actions = f"""
<form method="post" action="/admin/orders/{order_id}/fulfil" class="admin-form">
  {csrf_input(request)}
  {field("carrier", "Carrier", value=order["tracking_carrier"] or "USPS",
         options=[(c, c) for c in ["USPS", "UPS", "FedEx", "DHL", "Other"]])}
  {field("tracking", "Tracking number", value=order["tracking_number"])}
  <div class="field field--wide">
    {button("Mark shipped & email customer", type_="submit", variant="solid")}
  </div>
</form>
"""
    elif order["status"] == "pending":
        actions = f"""
<form method="post" action="/admin/orders/{order_id}/cancel"
      data-confirm="Cancel this order and release its stock?">
  {csrf_input(request)}
  {button("Cancel order", type_="submit", variant="ghost")}
</form>
"""

    refund_form = ""
    if order["status"] in ("paid", "fulfilled"):
        refund_form = f"""
<form method="post" action="/admin/orders/{order_id}/refund"
      data-confirm="Refund {money(order['total_cents'])} and restock these items?">
  {csrf_input(request)}
  {button("Refund order", type_="submit", variant="ghost")}
</form>
"""

    content = f"""
<div class="split">
  <div class="panel">
    <div class="panel__head">
      <h2>{E(order['number'])}</h2>
      {badge(orders.STATUS_LABELS[order['status']], order['status'])}
    </div>
    {table(["Item", "SKU", "Qty", "Unit", "Total"], item_rows)}
    <div class="panel__body">
      <div class="summary__row"><span>Subtotal</span>
        <span>{money(order['subtotal_cents'])}</span></div>
      {f'''<div class="summary__row"><span>Discount {E(order['discount_code'])}</span>
           <span>-{money(order['discount_cents'])}</span></div>''' if order['discount_cents'] else ''}
      <div class="summary__row"><span>Shipping</span>
        <span>{money(order['shipping_cents'])}</span></div>
      <div class="summary__row"><span>Sales tax
          {badge(sales_tax.STATUS_LABELS.get(order['tax_status'], order['tax_status']),
                 "low" if order['tax_status'] == "review" else "muted")}</span>
        <span>{money(order['tax_cents'])}</span></div>
      {"".join(f'''<div class="summary__row summary__row--muted"><span>{E(line.label)}</span>
           <span>{money(line.amount_cents)}</span></div>''' for line in sales_tax.breakdown(order))}
      <div class="summary__row summary__total"><span>Total</span>
        <span>{money(order['total_cents'])}</span></div>
    </div>
  </div>

  <div>
    <div class="panel" style="margin-bottom:1.5rem">
      <div class="panel__head"><h2>Customer</h2></div>
      <div class="panel__body">
        <p><strong>{E(order['ship_name'])}</strong><br>
          <a href="mailto:{E(order['email'])}">{E(order['email'])}</a><br>
          {E(order['ship_phone'] or '—')}</p>
        <p style="margin-top:1rem">{E(order['ship_line1'])}
          {(' ' + E(order['ship_line2'])) if order['ship_line2'] else ''}<br>
          {E(order['ship_city'])}, {E(order['ship_region'])} {E(order['ship_postal'])}<br>
          {E(order['ship_country'])}</p>
        {f'<p class="form-note" style="margin-top:1rem">{E(order["notes"])}</p>' if order["notes"] else ''}
      </div>
    </div>

    <div class="panel" style="margin-bottom:1.5rem">
      <div class="panel__head"><h2>Fulfilment</h2></div>
      <div class="panel__body">
        {actions or '<p class="muted">No actions available for this status.</p>'}
        {f'<p class="muted" style="margin-top:1rem">Shipped {E(order["fulfilled_at"] or "")} · {E(order["tracking_carrier"])} {E(order["tracking_number"])}</p>' if order["status"] == "fulfilled" else ''}
      </div>
    </div>

    <div class="panel">
      <div class="panel__head"><h2>Payment</h2></div>
      <div class="panel__body">
        <p class="muted">Reference<br><code>{E(order['payment_ref'] or '—')}</code></p>
        <p class="muted" style="margin-top:.6rem">Intent<br>
          <code>{E(order['payment_intent'] or '—')}</code></p>
        <div style="margin-top:1rem">{refund_form}</div>
      </div>
    </div>
  </div>
</div>
<p style="margin-top:1rem">
  <button class="btn btn--quiet btn--small" type="button" data-print>Print packing slip</button>
</p>
"""
    return html_response(admin_layout(
        request, content, title=f"Order {order['number']}", active="/admin/orders"
    ))


@router.post("/admin/orders/<int:order_id>/fulfil")
def admin_order_fulfil(request: Request, order_id: int) -> Response:
    require_staff(request)
    order = orders.get(order_id)
    if order is None:
        raise HttpError(404, "Order not found.")
    try:
        orders.fulfil(order, carrier=request.get("carrier"),
                      tracking=request.get("tracking"), actor=_actor(request))
    except orders.CheckoutError as exc:
        return redirect(f"/admin/orders/{order_id}", flash=str(exc), tone="error")
    return redirect(f"/admin/orders/{order_id}",
                    flash="Marked shipped — customer notified.")


@router.post("/admin/orders/<int:order_id>/cancel")
def admin_order_cancel(request: Request, order_id: int) -> Response:
    require_staff(request)
    order = orders.get(order_id)
    if order is None:
        raise HttpError(404, "Order not found.")
    orders.cancel(order, reason="[cancelled by staff]", actor=_actor(request))
    return redirect(f"/admin/orders/{order_id}", flash="Order cancelled, stock released.")


@router.post("/admin/orders/<int:order_id>/refund")
def admin_order_refund(request: Request, order_id: int) -> Response:
    require_staff(request)
    order = orders.get(order_id)
    if order is None:
        raise HttpError(404, "Order not found.")
    try:
        orders.refund(order, actor=_actor(request))
    except orders.CheckoutError as exc:
        return redirect(f"/admin/orders/{order_id}", flash=str(exc), tone="error")
    return redirect(f"/admin/orders/{order_id}", flash="Refunded and restocked.")


# ---------------------------------------------------------------- products

def _price_value(cents: int | None) -> str:
    return "" if cents is None else f"{cents // 100}.{cents % 100:02d}"


def _read_prices(request: Request) -> dict[str, Any]:
    def cents(name: str, label: str, optional: bool = False) -> int | None:
        value = request.get(name)
        if optional and not value:
            return None
        if not re.fullmatch(r"[0-9]{1,6}(?:\.[0-9]{1,2})?", value):
            raise ValueError(f"{label} must be a dollar amount from 0 to 999999.99, with at most two decimal places.")
        whole, _, fraction = value.partition(".")
        return int(whole) * 100 + int(fraction.ljust(2, "0"))

    price = cents("price", "Price")
    compare = cents("compare_price", "Compare-at price", optional=True)
    if compare is not None and compare <= price:
        raise ValueError("Compare-at price must be higher than the selling price, or left blank.")
    return {"price_cents": price, "compare_cents": compare}


def _quick_price_form(request: Request, product: Any) -> str:
    product_id = product["id"]
    return f"""
<form class="product-pricing" method="post" action="/admin/products/{product_id}/price"
      aria-label="Pricing for {E(product['title'])}">
  {csrf_input(request)}
  <label for="price-{product_id}">Price (USD)</label>
  <input id="price-{product_id}" name="price" type="number" min="0" max="999999.99"
         step="0.01" required value="{_price_value(product['price_cents'])}">
  <label for="compare-price-{product_id}">Compare-at (USD, optional)</label>
  <input id="compare-price-{product_id}" name="compare_price" type="number"
         min="0" max="999999.99" step="0.01" value="{_price_value(product['compare_cents'])}">
  <button class="btn btn--small btn--solid" type="submit">Save price</button>
</form>
"""


@router.get("/admin/products")
def admin_products(request: Request) -> Response:
    require_staff(request)
    filters = catalog.Filters.from_request(request)
    rows, total = catalog.search(filters, page_size=200, include_drafts=True)
    product_rows = [
        [f'<a href="/admin/products/{p["id"]}">{E(p["title"])}</a>'
         f'<br><span class="muted">{E(p["slug"])}</span>',
         E(p["collection_title"] or "—"),
         badge(p["status"].title(), "paid" if p["status"] == "active" else "muted"),
         _quick_price_form(request, p),
         f'<span class="num">{p["stock"]}</span>',
         f'<div class="product-actions"><a class="btn btn--ghost btn--small" href="/admin/products/{p["id"]}">Edit details</a>'
         f'<a class="btn btn--quiet btn--small" href="/product/{E(p["slug"])}">View</a></div>']
        for p in rows
    ]
    listed = catalog.has_products()
    archive_all = f"""
<form method="post" action="/admin/products/archive-all"
      data-confirm="Take every product off the store? Each one is kept here as Archived and can be listed again by setting it back to Active.">
  {csrf_input(request)}
  <button class="btn btn--small btn--ghost" type="submit">Archive all products</button>
</form>""" if listed else ""
    content = f"""
<form class="filter-bar" method="get" action="/admin/products">
  <input name="q" value="{E(filters.q)}" placeholder="Search products">
  <button class="btn btn--small btn--ghost" type="submit">Search</button>
</form>
<p class="muted">Enter prices in US dollars, for example 29.99. A higher compare-at
price shows a sale; leave it blank to remove the sale. Use Edit details to update the product.</p>
<div class="panel">
  <div class="panel__head"><h2>{total} product(s)</h2>
    <div class="cluster">{archive_all}
    <a class="btn btn--small btn--solid" href="/admin/products/new">New product</a></div></div>
  {table(["Product", "Collection", "Status", "Price", "Stock", ""], product_rows,
         empty="No products yet.")}
</div>
"""
    return html_response(admin_layout(request, content, title="Products",
                                      active="/admin/products"))


def _product_form(request: Request, product: Any = None,
                  error: str = "") -> Response:
    collections = catalog.list_collections()
    is_new = product is None
    variants = catalog.variants_for(product["id"]) if product else []
    variant_text = "\n".join(
        f"{v['sku']} | {v['size']} | {v['color']} | {v['stock']}" for v in variants
    )
    if request.method == "POST":
        variant_text = request.get_raw("variants")
    from .art import SHAPES, VARIATIONS
    seeds = [f"{shape}-{i}" for shape in SHAPES for i in range(len(VARIATIONS))]

    def value(key: str, fallback: Any = "") -> Any:
        if request.method == "POST":
            return request.get_raw(key, str(fallback))
        if product is not None:
            try:
                return product[key]
            except (KeyError, IndexError):
                return fallback
        return fallback

    previews = catalog.image_list(product) if product is not None else []
    photo_preview = ""
    if previews:
        thumbs = "".join(
            f'<img src="{E(src)}" alt="" width="80" height="100" loading="lazy" '
            f'style="width:80px;height:100px;object-fit:cover;'
            f'border:1px solid var(--hairline)">'
            for src in previews
        )
        photo_preview = (
            f'<div class="field field--wide"><label>Current images</label>'
            f'<div class="cluster">{thumbs}</div></div>'
        )

    content = f"""
<form method="post" action="{'/admin/products/new' if is_new else f'/admin/products/{product["id"]}'}">
  {csrf_input(request)}
  {f'<div class="form-error">{E(error)}</div>' if error else ''}
  <div class="panel">
    <div class="panel__head"><h2>Details</h2></div>
    <div class="panel__body admin-form">
      <div class="field--wide">
        {field("title", "Title", required=True, value=value("title"))}
      </div>
      <div class="field--wide">
        {field("subtitle", "Subtitle", value=value("subtitle"),
               hint="The short line under the product name.")}
      </div>
      <div class="field--wide">
        {field("description", "Description", rows=4, value=value("description"))}
      </div>
      <div class="field--wide">
        {field("details", "Details", rows=5, value=value("details"),
               hint="One bullet per line.")}
      </div>
      <div class="field--wide">
        {field("images", "Photography", rows=3, value=value("images"),
               hint="One image path per line, e.g. /static/img/mog-tee-front.jpg "
                    "— the first is the card image. Leave blank to use the "
                    "fallback artwork. Build new files with "
                    "tools/build_assets.py.")}
      </div>
      {photo_preview}
      {field("price", "Price (USD)", type_="number",
             value=request.get("price") if request.method == "POST" else _price_value(product["price_cents"] if product else 0),
             required=True, min="0", max="999999.99", step="0.01",
             hint="Enter dollars, for example 29.99.")}
      {field("compare_price", "Compare-at price (USD)", type_="number",
             value=request.get("compare_price") if request.method == "POST" else _price_value(product["compare_cents"] if product else None),
             min="0", max="999999.99", step="0.01",
             hint="Set higher than the selling price to show a sale. Leave blank to remove it.")}
      {field("collection_id", "Collection", value=str(value("collection_id") or ""),
             options=[("", "None")] + [(str(c["id"]), c["title"]) for c in collections])}
      {field("status", "Status", value=value("status", "active"),
             options=[("active", "Active"), ("draft", "Draft"), ("archived", "Archived")])}
      {field("tax_code", "Sales tax category", value=value("tax_code", sales_tax.CLOTHING),
             options=list(sales_tax.TAX_CODES),
             hint="Tells Stripe Tax how this product is taxed in each state "
                  "(e.g. states with clothing exemptions). Clothing for apparel.")}
      {field("art_seed", "Fallback artwork", value=value("art_seed", "tee-0"),
             options=[(s, s) for s in seeds],
             hint="Used only when no photography is set below.")}
      {field("position", "Sort position", type_="number",
             value=str(value("position", 0)))}
      <label class="cluster" style="font-size:.8rem;color:var(--muted)">
        <input type="checkbox" name="featured" value="1"
               {'checked' if value("featured") else ''} style="width:auto;margin:0">
        <span>Feature on the homepage</span>
      </label>
    </div>
  </div>

  <div class="panel" style="margin-top:1.5rem">
    <div class="panel__head"><h2>Variants</h2></div>
    <div class="panel__body">
      {field("variants", "One per line: SKU | size | colour | stock", rows=8,
             value=variant_text,
             hint="Existing SKUs keep their reservations; removed SKUs are deleted "
                  "only when nothing is reserved against them.")}
    </div>
  </div>

  <p style="margin-top:1.5rem" class="cluster">
    {button("Save product", type_="submit", variant="solid")}
    <a class="btn btn--quiet" href="/admin/products">Cancel</a>
  </p>
</form>
"""
    return html_response(admin_layout(
        request, content,
        title="New product" if is_new else f"Edit · {product['title']}",
        active="/admin/products",
    ))


@router.get("/admin/products/new")
def admin_product_new(request: Request) -> Response:
    require_staff(request)
    return _product_form(request)


@router.get("/admin/products/<int:product_id>")
def admin_product_edit(request: Request, product_id: int) -> Response:
    require_staff(request)
    product = catalog.get_product_by_id(product_id)
    if product is None:
        raise HttpError(404, "Product not found.")
    return _product_form(request, product)


def _read_product_fields(request: Request) -> dict[str, Any]:
    prices = _read_prices(request)
    collection = request.get("collection_id")
    return {
        "title": request.get("title")[:160],
        "subtitle": request.get("subtitle")[:160],
        "description": request.get("description")[:4000],
        "details": request.get("details")[:2000],
        **prices,
        "collection_id": int(collection) if collection.isdigit() else None,
        "status": request.get("status", "active"),
        "tax_code": (request.get("tax_code")
                     if request.get("tax_code") in dict(sales_tax.TAX_CODES)
                     else sales_tax.CLOTHING),
        "art_seed": request.get("art_seed", "tee-0"),
        "images": "\n".join(
            line.strip() for line in request.get_raw("images").splitlines()
            if line.strip()
        )[:2000],
        "position": request.get_int("position"),
        "featured": 1 if request.checked("featured") else 0,
    }


def _parse_variants(raw: str) -> list[dict[str, Any]]:
    parsed: list[dict[str, Any]] = []
    for line in raw.splitlines():
        if not line.strip():
            continue
        parts = [p.strip() for p in line.split("|")]
        parts += [""] * (4 - len(parts))
        sku, size, color, stock = parts[:4]
        if not sku:
            continue
        parsed.append({
            "sku": sku[:60], "size": size.upper()[:8], "color": color[:40],
            "stock": int(stock) if stock.isdigit() else 0,
        })
    return parsed


@router.post("/admin/products/new")
def admin_product_create(request: Request) -> Response:
    require_staff(request)
    try:
        fields = _read_product_fields(request)
    except ValueError as exc:
        return _product_form(request, None, str(exc))
    if not fields["title"]:
        return _product_form(request, None, "A title is required.")
    fields["slug"] = catalog.unique_slug(fields["title"])
    product_id = catalog.create_product(**fields)
    catalog.upsert_variants(product_id, _parse_variants(request.get_raw("variants")))
    audit("product.create", actor=_actor(request), subject=fields["slug"])
    return redirect(f"/admin/products/{product_id}", flash="Product created.")


@router.post("/admin/products/<int:product_id>")
def admin_product_update(request: Request, product_id: int) -> Response:
    require_staff(request)
    product = catalog.get_product_by_id(product_id)
    if product is None:
        raise HttpError(404, "Product not found.")
    try:
        fields = _read_product_fields(request)
    except ValueError as exc:
        return _product_form(request, product, str(exc))
    if not fields["title"]:
        return _product_form(request, product, "A title is required.")
    fields["slug"] = catalog.unique_slug(fields["title"], exclude_id=product_id)
    catalog.update_product(product_id, **fields)
    catalog.upsert_variants(product_id, _parse_variants(request.get_raw("variants")))
    audit("product.update", actor=_actor(request), subject=fields["slug"])
    return redirect(f"/admin/products/{product_id}", flash="Product saved.")


@router.post("/admin/products/archive-all")
def admin_products_archive_all(request: Request) -> Response:
    """Take the whole catalogue off the storefront in one step."""
    require_staff(request)
    slugs = catalog.archive_all_products()
    if not slugs:
        return redirect("/admin/products", flash="No listed products to archive.",
                        tone="info")
    audit("product.archive_all", actor=_actor(request), subject=f"{len(slugs)} products",
          detail=", ".join(slugs)[:2000])
    return redirect("/admin/products",
                    flash=f"Archived {len(slugs)} product(s). They no longer appear on the store.")


@router.post("/admin/products/<int:product_id>/price")
def admin_product_price(request: Request, product_id: int) -> Response:
    require_staff(request)
    product = catalog.get_product_by_id(product_id)
    if product is None:
        raise HttpError(404, "Product not found.")
    try:
        prices = _read_prices(request)
    except ValueError as exc:
        return redirect("/admin/products", flash=str(exc), tone="error")
    catalog.update_product(product_id, **prices)
    audit("product.price", actor=_actor(request), subject=product["slug"],
          detail=f"price_cents: {product['price_cents']} -> {prices['price_cents']}; "
                 f"compare_cents: {product['compare_cents']} -> {prices['compare_cents']}")
    return redirect("/admin/products", flash=f"Price saved for {product['title']}.")


# --------------------------------------------------------------- inventory

@router.get("/admin/inventory")
def admin_inventory(request: Request) -> Response:
    require_staff(request)
    rows = db.query(
        "SELECT v.*, p.title, p.slug, p.status, "
        "       MAX(v.stock - v.reserved, 0) AS available "
        "FROM variants v JOIN products p ON p.id = v.product_id "
        "ORDER BY available ASC, p.title, v.position"
    )
    body_rows = []
    for v in rows:
        tone = "muted" if v["available"] > v["low_stock_at"] else "low"
        body_rows.append([
            f'<a href="/admin/products/{v["product_id"]}">{E(v["title"])}</a>',
            E(v["sku"]),
            E(f'{v["size"]} {v["color"]}'.strip() or "—"),
            f'<span class="num">{v["stock"]}</span>',
            f'<span class="num">{v["reserved"]}</span>',
            badge(str(v["available"]), tone),
            f"""<form method="post" action="/admin/inventory" class="cluster">
                {csrf_input(request)}
                <input type="hidden" name="variant_id" value="{v['id']}">
                <input type="number" name="stock" value="{v['stock']}" min="0"
                       style="width:5rem;padding:.35rem .5rem;border:1px solid var(--hairline)"
                       aria-label="Stock for {E(v['sku'])}">
                <button class="btn btn--quiet btn--small" type="submit">Set</button>
            </form>""",
        ])
    content = f"""
<div class="filter-bar">
  <input data-table-filter="#inventory-table" placeholder="Filter by product or SKU">
</div>
<div class="panel" id="inventory-table">
  <div class="panel__head"><h2>All variants</h2>
    <span class="muted">Available = stock − reserved</span></div>
  {table(["Product", "SKU", "Variant", "Stock", "Reserved", "Available", ""],
         body_rows, empty="No variants yet.")}
</div>
"""
    return html_response(admin_layout(request, content, title="Inventory",
                                      active="/admin/inventory"))


@router.post("/admin/inventory")
def admin_inventory_update(request: Request) -> Response:
    require_staff(request)
    variant_id = request.get_int("variant_id")
    stock = max(0, request.get_int("stock"))
    with db.tx():
        db.update("variants", "id = ?", (variant_id,), stock=stock)
    audit("inventory.set", actor=_actor(request), subject=str(variant_id),
          detail=f"stock={stock}")
    return redirect("/admin/inventory", flash="Stock updated.")


# --------------------------------------------------------------- customers

@router.get("/admin/customers")
def admin_customers(request: Request) -> Response:
    user = require_staff(request)
    is_admin = user["role"] == "admin"
    search = request.get("q")
    where, params = "1 = 1", []
    if search:
        where = "(u.email LIKE ? OR u.name LIKE ?)"
        params = [f"%{search}%", f"%{search}%"]
    rows = db.query(
        f"SELECT u.*, "
        f"  (SELECT count(*) FROM orders o WHERE o.user_id = u.id "
        f"   AND o.status IN ('paid','fulfilled')) AS order_count, "
        f"  (SELECT COALESCE(SUM(total_cents), 0) FROM orders o WHERE o.user_id = u.id "
        f"   AND o.status IN ('paid','fulfilled')) AS spend "
        f"FROM users u WHERE {where} ORDER BY spend DESC, u.id DESC LIMIT 300",
        params,
    )
    customer_rows = [
        [f'{E(u["name"] or "—")}<br><span class="muted">{E(u["email"])}</span>',
         badge(u["role"].title(), "paid" if u["role"] != "customer" else "muted"),
         f'<span class="num">{u["order_count"]}</span>',
         f'<span class="num">{money(u["spend"])}</span>',
         "Yes" if u["marketing_opt_in"] else "—",
         E(u["created_at"][:10]),
         f'<a href="/admin/customers/{u["id"]}/tax-exemption">'
         f'{"On file" if sales_tax.exemption_for(u) else "Add"}</a>'
         if is_admin else ("On file" if sales_tax.exemption_for(u) else "—")]
        for u in rows
    ]
    content = f"""
<form class="filter-bar" method="get" action="/admin/customers">
  <input name="q" value="{E(search)}" placeholder="Search name or email">
  <button class="btn btn--small btn--ghost" type="submit">Search</button>
</form>
<div class="panel">
  <div class="panel__head"><h2>{len(rows)} customer(s)</h2></div>
  {table(["Customer", "Role", "Orders", "Lifetime", "Marketing", "Joined",
          "Tax exemption"],
         customer_rows, empty="No customers yet.")}
</div>
{_mailing_list_panel()}
"""
    return html_response(admin_layout(request, content, title="Customers",
                                      active="/admin/customers"))


# -------------------------------------------------------- tax exemptions

@router.get("/admin/customers/<int:user_id>/tax-exemption")
def admin_tax_exemption(request: Request, user_id: int, error: str = "") -> Response:
    """Record a customer's sales tax exemption certificate (admins only).

    Applied at checkout only when that customer is signed in and the
    certificate hasn't expired; Stripe Tax then treats them as exempt.
    """
    require_admin(request)
    customer = db.one("SELECT * FROM users WHERE id = ?", (user_id,))
    if customer is None:
        raise HttpError(404, "Customer not found.")
    current = sales_tax.exemption_for(customer)
    content = f"""
<div class="panel" style="max-width:40rem">
  <div class="panel__head"><h2>Tax exemption · {E(customer['email'])}</h2></div>
  <div class="panel__body">
    <p class="muted">Only record an exemption from a completed certificate the
      customer gave you (Idaho: Form ST-101, Sales Tax Resale or Exemption
      Certificate). Keep the certificate on file. While it is valid and the
      customer is signed in, Stripe Tax charges them no sales tax.</p>
    {f'<div class="form-error">{E(error)}</div>' if error else ''}
    {f'<p>{badge("On file", "paid")}</p>' if current else ''}
    <form method="post" action="/admin/customers/{user_id}/tax-exemption" class="stack">
      {csrf_input(request)}
      {field("certificate", "Certificate number or reference",
             value=customer["tax_exempt_certificate"],
             hint="Leave blank and save to remove the exemption.")}
      {field("state", "Issuing state (two letters)", value=customer["tax_exempt_state"])}
      {field("until", "Valid until (optional)", type_="date",
             value=customer["tax_exempt_until"] or "")}
      <button class="btn btn--small btn--solid" type="submit">Save exemption</button>
    </form>
  </div>
</div>
"""
    return html_response(admin_layout(request, content, title="Tax exemption",
                                      active="/admin/customers"))


@router.post("/admin/customers/<int:user_id>/tax-exemption")
def admin_tax_exemption_save(request: Request, user_id: int) -> Response:
    require_admin(request)
    customer = db.one("SELECT * FROM users WHERE id = ?", (user_id,))
    if customer is None:
        raise HttpError(404, "Customer not found.")
    certificate = request.get("certificate")[:80].strip()
    state = request.get("state")[:2].strip().upper()
    until = request.get("until")[:10].strip()
    if certificate and not re.fullmatch(r"[A-Z]{2}", state):
        return admin_tax_exemption(request, user_id,
                                   error="Enter the two-letter state that issued it.")
    if until:
        try:
            datetime.strptime(until, "%Y-%m-%d")
        except ValueError:
            return admin_tax_exemption(request, user_id, error="Enter a valid date.")
    with db.tx():
        db.update("users", "id = ?", (user_id,),
                  tax_exempt_certificate=certificate,
                  tax_exempt_state=state if certificate else "",
                  tax_exempt_until=(until or None) if certificate else None)
    audit("tax.exemption", actor=_actor(request), subject=customer["email"],
          detail=f"{state} {certificate} until {until or 'no expiry'}" if certificate
                 else "removed")
    return redirect("/admin/customers",
                    flash="Exemption saved." if certificate else "Exemption removed.")


# --------------------------------------------------------------- sales tax

@router.get("/admin/sales-tax")
def admin_sales_tax(request: Request, results: list | None = None) -> Response:
    """Where tax stands, what Stripe is set up to collect, and the evidence."""
    require_admin(request)
    mode = sales_tax.status_text()
    live = config.payments_live

    stripe_panel = '<p class="muted">Stripe isn\'t connected here (demo mode), so ' \
                   'its tax settings can\'t be read.</p>'
    if live:
        try:
            settings = stripe_api.tax_settings()
            head = ((settings.get("head_office") or {}).get("address") or {})
            stripe_panel = (
                f'<p>Stripe Tax status: {badge(str(settings.get("status", "unknown")), "paid" if settings.get("status") == "active" else "low")}</p>'
                f'<p class="muted">Head office (ship-from): '
                f'{E(", ".join(x for x in (head.get("line1"), head.get("city"), head.get("state"), head.get("postal_code")) if x) or "not set")}</p>')
        except stripe_api.StripeError as exc:
            stripe_panel = f'<p class="form-error">Couldn\'t read Stripe Tax settings: {E(exc)}</p>'
        try:
            registrations = stripe_api.tax_registrations().get("data") or []
            where = [
                f'{E(r.get("country", ""))} {E(((r.get("country_options") or {}).get("us") or {}).get("state", ""))}'
                f' · {E(r.get("status", ""))}'
                for r in registrations
            ]
            stripe_panel += ("<p>Registrations: " + (", ".join(where) or
                             "<strong>none</strong> — Stripe collects nothing until "
                             "you add one") + "</p>")
        except stripe_api.StripeError as exc:
            stripe_panel += f'<p class="form-error">Couldn\'t read registrations: {E(exc)}</p>'

    review = sales_tax.needs_review()
    review_rows = [[f'<a href="/admin/orders/{o["id"]}">{E(o["number"])}</a>',
                    money(o["tax_cents"]), E(o["created_at"][:16])] for o in review]

    result_rows = []
    for label, expect, outcome in results or []:
        if outcome.get("ok"):
            detail = "; ".join(
                f'{E(r["state"])} {E(r["type"])} {E(r["rate"])}% {money(r["amount"])} ({E(r["reason"])})'
                for r in outcome["rows"]) or "no breakdown"
            got = f'{money(outcome["tax_cents"])} — {detail}'
        else:
            got = f'<span class="form-error">{E(outcome.get("error", "failed"))}</span>'
        result_rows.append([E(label), E(expect), got])

    sources = [[E(src["topic"]), E(src["fact"]) +
                (f'<br><strong>Flag:</strong> {E(src["flag"])}' if src["flag"] else ""),
                f'<a href="{E(src["url"])}" rel="noopener" target="_blank">{E(src["url"].split("/")[2])}</a>',
                E(src["page_updated"] or "—"), E(src["verified"])]
               for src in sales_tax.SOURCES]

    content = f"""
<div class="panel">
  <div class="panel__head"><h2>Collection</h2></div>
  <div class="panel__body">
    <p>Mode: {badge(mode, "paid" if mode == "stripe" else "muted")}</p>
    <p class="muted">Set with <code>MOG_SALES_TAX</code> in the server's settings
      file: <code>off</code> adds no tax; <code>stripe</code> has Stripe Tax
      calculate it from each customer's shipping address and stops checkout if
      it can't. Turn it on only after you hold an Idaho seller's permit and have
      added the Idaho registration in Stripe (docs/SALES_TAX.md).</p>
    {stripe_panel}
  </div>
</div>

<div class="panel">
  <div class="panel__head"><h2>Check addresses</h2></div>
  <div class="panel__body">
    <p class="muted">Asks Stripe Tax what it would charge on a $44.98 tee with $8
      shipping at representative addresses, compared with what the official
      sources lead us to expect. No payment is made. Run it in Stripe test mode
      before switching collection on, and again after any registration change.</p>
    <form method="post" action="/admin/sales-tax/check">
      {csrf_input(request)}
      <button class="btn btn--small btn--solid" type="submit"
              {'disabled' if not live else ''}>Run the address checks</button>
      {'' if live else '<span class="muted"> Needs Stripe keys.</span>'}
    </form>
    {table(["Address", "Expected (sources)", "Stripe Tax returned"], result_rows,
           empty="Not run yet.") if results is not None else ''}
  </div>
</div>

<div class="panel">
  <div class="panel__head"><h2>Orders needing review ({len(review)})</h2></div>
  {table(["Order", "Tax charged", "Placed"], review_rows,
         empty="None. Orders land here if Stripe's tax calculation was incomplete.")}
</div>

<div class="panel">
  <div class="panel__head"><h2>Sources</h2></div>
  <p class="muted" style="padding:0 1.2rem">Every rule this setup relies on, where
    it was read and when. Re-check yearly and whenever Idaho or Stripe changes
    something. Flags mark what the official pages didn't settle.</p>
  {table(["Topic", "What it says", "Source", "Page updated", "Verified"], sources)}
</div>
"""
    return html_response(admin_layout(request, content, title="Sales tax",
                                      active="/admin/sales-tax"))


@router.post("/admin/sales-tax/check")
def admin_sales_tax_check(request: Request) -> Response:
    require_admin(request)
    if not config.payments_live:
        return redirect("/admin/sales-tax", flash="Needs Stripe keys.", tone="error")
    results = [(c.label, c.expect, sales_tax.preview(c.address))
               for c in sales_tax.REPRESENTATIVE_ADDRESSES]
    audit("tax.check", actor=_actor(request),
          detail=", ".join(f"{label}: {r.get('tax_cents', 'error')}"
                           for label, _, r in results))
    return admin_sales_tax(request, results)


# ------------------------------------------------------------ mailing list
# Everyone who opted in to marketing email lives in the `newsletter` table,
# tagged with where they signed up.  Staff export it here to send a drop or
# the "preorders are open" announcement from their email service.

SUBSCRIBER_SOURCES = {
    "preorder": "Preorder “Notify Me” (homepage)",
    "footer": "Footer “Join”",
    "signup": "Opted in at account sign-up",
    "account-settings": "Opted in from account settings",
}


def _source_label(source: str) -> str:
    return SUBSCRIBER_SOURCES.get(source, source or "Unknown")


def _mailing_list_panel() -> str:
    counts = db.query(
        "SELECT source, count(*) AS n FROM newsletter "
        "WHERE unsubscribed_at IS NULL GROUP BY source ORDER BY n DESC, source"
    )
    total = sum(r["n"] for r in counts)
    unsubscribed = db.scalar(
        "SELECT count(*) FROM newsletter WHERE unsubscribed_at IS NOT NULL", (), 0)
    source_rows = [
        [E(_source_label(r["source"])), f'<span class="num">{r["n"]}</span>',
         f'<a class="btn btn--small btn--quiet" '
         f'href="/admin/subscribers/export?source={E(urllib.parse.quote(r["source"]))}">'
         f'Export CSV<span class="visually-hidden"> of '
         f'{E(_source_label(r["source"]))} subscribers</span></a>']
        for r in counts
    ]
    export_all = (
        '<a class="btn btn--small btn--ghost" href="/admin/subscribers/export">'
        'Export all subscribers (CSV)</a>' if total else ""
    )
    return f"""
<div class="panel" style="margin-top:2rem" id="mailing-list">
  <div class="panel__head"><h2>Mailing list — {total} active subscriber(s)</h2>
    {export_all}</div>
  {table(["Signed up via", "Active", ""], source_rows, numeric=(1,))
   if source_rows else ""}
  <div class="panel__body">
    {"" if source_rows else '<p class="muted">No one has joined the mailing list yet.</p>'}
    <p class="panel__note">Exports include active subscribers
      only{f"; {unsubscribed} unsubscribed address(es) are left out" if unsubscribed else ""}.
      Every export is recorded in Activity.</p>
  </div>
</div>
"""


@router.get("/admin/subscribers/export")
def admin_subscribers_export(request: Request) -> Response:
    require_staff(request)
    source = request.get("source")
    where, params = "unsubscribed_at IS NULL", []
    if source:
        where += " AND source = ?"
        params.append(source)
    rows = db.query(
        f"SELECT email, source, created_at, consent_at FROM newsletter "
        f"WHERE {where} ORDER BY created_at, id",
        params,
    )
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["email", "source", "signed_up_via", "first_joined_at",
                     "consent_at"])
    for r in rows:
        writer.writerow([csv_safe(cell) for cell in [
            r["email"], r["source"], _source_label(r["source"]),
            r["created_at"], r["consent_at"] or "",
        ]])
    audit("subscribers.export", actor=_actor(request),
          detail=f"{len(rows)} rows" + (f", source={source}" if source else ""))
    suffix = f"-{slugify(source)}" if source else ""
    return Resp(
        buffer.getvalue(), content_type="text/csv; charset=utf-8",
        headers={"Content-Disposition":
                 f'attachment; filename="mog-subscribers{suffix}.csv"'},
    )


# --------------------------------------------------------------- discounts

@router.get("/admin/discounts")
def admin_discounts(request: Request, error: str = "") -> Response:
    require_staff(request)
    rows = discounts.list_all()
    discount_rows = [
        [f'<strong>{E(d["code"].upper())}</strong>',
         E(discounts.describe(d)),
         money(d["min_spend_cents"]) if d["min_spend_cents"] else "—",
         f'<span class="num">{d["uses"]}{" / " + str(d["max_uses"]) if d["max_uses"] else ""}</span>',
         badge("Active", "paid") if d["active"] else badge("Off", "muted"),
         f"""<form method="post" action="/admin/discounts/toggle">
             {csrf_input(request)}
             <input type="hidden" name="discount_id" value="{d['id']}">
             <button class="btn btn--quiet btn--small" type="submit">
               {'Disable' if d['active'] else 'Enable'}</button></form>"""]
        for d in rows
    ]
    content = f"""
<div class="split">
  <div class="panel">
    <div class="panel__head"><h2>Codes</h2></div>
    {table(["Code", "Reward", "Min spend", "Uses", "Status", ""], discount_rows,
           empty="No promotion codes yet.")}
  </div>
  <div class="panel">
    <div class="panel__head"><h2>Create a code</h2></div>
    <div class="panel__body">
      <form method="post" action="/admin/discounts">
        {csrf_input(request)}
        {f'<div class="form-error">{E(error)}</div>' if error else ''}
        {field("code", "Code", required=True, placeholder="WELCOME10")}
        {field("kind", "Reward", options=[("percent", "Percent off"),
                                          ("fixed", "Fixed amount off"),
                                          ("free_shipping", "Free shipping")])}
        {field("value", "Value", type_="number", value="10",
               hint="Percent points, or cents for a fixed amount.")}
        {field("min_spend_cents", "Minimum spend (cents)", type_="number", value="0")}
        {field("max_uses", "Maximum uses", type_="number",
               hint="Leave blank for unlimited.")}
        {button("Create code", type_="submit", variant="solid")}
      </form>
    </div>
  </div>
</div>
"""
    return html_response(admin_layout(request, content, title="Discounts",
                                      active="/admin/discounts"))


@router.post("/admin/discounts")
def admin_discount_create(request: Request) -> Response:
    require_staff(request)
    code = slugify(request.get("code"), fallback="").upper()
    if not code:
        return admin_discounts(request, "Enter a code.")
    if discounts.find(code):
        return admin_discounts(request, "That code already exists.")
    max_uses = request.get("max_uses")
    with db.tx():
        db.insert(
            "discounts", code=code, kind=request.get("kind", "percent"),
            value=max(0, request.get_int("value")),
            min_spend_cents=max(0, request.get_int("min_spend_cents")),
            max_uses=int(max_uses) if max_uses.isdigit() else None,
        )
    audit("discount.create", actor=_actor(request), subject=code)
    return redirect("/admin/discounts", flash=f"Code {code} created.")


@router.post("/admin/discounts/toggle")
def admin_discount_toggle(request: Request) -> Response:
    require_staff(request)
    with db.tx():
        db.execute("UPDATE discounts SET active = 1 - active WHERE id = ?",
                   (request.get_int("discount_id"),))
    return redirect("/admin/discounts", flash="Code updated.")


# ---------------------------------------------------------------- messages

@router.get("/admin/messages")
def admin_messages(request: Request) -> Response:
    require_staff(request)
    rows = db.query("SELECT * FROM messages ORDER BY handled, id DESC LIMIT 200")
    blocks = "".join(
        f"""
<div class="panel" style="margin-bottom:1rem">
  <div class="panel__head">
    <div><strong>{E(m['name'])}</strong>
      <span class="muted"> · <a href="mailto:{E(m['email'])}">{E(m['email'])}</a>
      · {E(m['created_at'][:16])}</span></div>
    <div class="cluster">
      {badge("Handled", "muted") if m["handled"] else badge("New", "paid")}
      <form method="post" action="/admin/messages/toggle">
        {csrf_input(request)}
        <input type="hidden" name="message_id" value="{m['id']}">
        <button class="btn btn--quiet btn--small" type="submit">
          {'Reopen' if m['handled'] else 'Mark handled'}</button>
      </form>
    </div>
  </div>
  <div class="panel__body">
    {f'<p class="eyebrow">{E(m["subject"])}</p>' if m["subject"] else ''}
    <p style="white-space:pre-wrap">{E(m['body'])}</p>
  </div>
</div>
"""
        for m in rows
    ) or '<p class="muted">No messages yet.</p>'
    return html_response(admin_layout(request, blocks, title="Messages",
                                      active="/admin/messages"))


@router.post("/admin/messages/toggle")
def admin_message_toggle(request: Request) -> Response:
    require_staff(request)
    with db.tx():
        db.execute("UPDATE messages SET handled = 1 - handled WHERE id = ?",
                   (request.get_int("message_id"),))
    return redirect("/admin/messages")


# ------------------------------------------------------------------- email

@router.get("/admin/email")
def admin_email(request: Request) -> Response:
    require_staff(request)
    rows = db.query("SELECT * FROM email_outbox ORDER BY id DESC LIMIT 200")
    email_rows = [
        [E(m["created_at"][:16]), E(m["to_address"]), E(m["subject"]),
         E(m["template"] or "—"),
         badge(m["status"].title(),
               {"sent": "paid", "queued": "pending", "failed": "cancelled"}[m["status"]]),
         E(m["error"][:60] or "")]
        for m in rows
    ]
    queued = sum(1 for m in rows if m["status"] != "sent")
    content = f"""
<div class="panel">
  <div class="panel__head">
    <h2>Outbox</h2>
    <div class="cluster">
      <span class="muted">Transport: {'SMTP ' + E(config.smtp_host) if config.email_live else 'console (development)'}</span>
      <form method="post" action="/admin/email/flush">
        {csrf_input(request)}
        <button class="btn btn--small btn--ghost" type="submit">
          Retry queued ({queued})</button>
      </form>
    </div>
  </div>
  {table(["When", "To", "Subject", "Template", "Status", "Error"], email_rows,
         empty="No email sent yet.")}
</div>
"""
    return html_response(admin_layout(request, content, title="Email log",
                                      active="/admin/email"))


@router.post("/admin/email/flush")
def admin_email_flush(request: Request) -> Response:
    require_staff(request)
    with db.tx():
        db.execute("UPDATE email_outbox SET status = 'queued' WHERE status = 'failed'")
    sent = mailer.flush(limit=100)
    return redirect("/admin/email", flash=f"Delivered {sent} message(s).")


# ----------------------------------------------------------------- traffic

@router.get("/admin/traffic")
def admin_traffic(request: Request) -> Response:
    """Traffic now lives inside Analytics; keep old bookmarks working."""
    days = request.get_int("days", 30)
    preset = {7: "7d", 90: "90d"}.get(days, "30d")
    return redirect(f"/admin/analytics?range={preset}#traffic", status=301)


# ---------------------------------------------------------------- activity

@router.get("/admin/activity")
def admin_activity(request: Request) -> Response:
    require_staff(request)
    rows = db.query("SELECT * FROM audit_log ORDER BY id DESC LIMIT 300")
    activity_rows = [
        [E(a["created_at"][:19]), E(a["actor"]),
         f'<code>{E(a["action"])}</code>', E(a["subject"]), E(a["detail"]), E(a["ip"])]
        for a in rows
    ]
    content = f"""
<div class="filter-bar">
  <input data-table-filter="#activity-table" placeholder="Filter activity">
</div>
<div class="panel" id="activity-table">
  <div class="panel__head"><h2>Audit trail</h2>
    <span class="muted">Newest first · last 300 events</span></div>
  {table(["When", "Actor", "Action", "Subject", "Detail", "IP"], activity_rows,
         empty="Nothing recorded yet.")}
</div>
"""
    return html_response(admin_layout(request, content, title="Activity",
                                      active="/admin/activity"))
