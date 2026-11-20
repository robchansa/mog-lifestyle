# Sales tax

**Status (2026-11-20): built, switched off.** `MOG_SALES_TAX=off`. MOG Lifestyle
is based in Idaho and has no seller's permit yet, so nothing may be collected;
at Rob's request checkout keeps selling without tax until the steps below are
done. Tax on sales made meanwhile is owed by the business, not the customer.

The calculation is done by **Stripe Tax**, which already sits inside the Stripe
checkout the store uses. No rates are typed into this code — a typed rate can't
follow county, city and district changes, and guessing is what this must never
do.

---

## What you need to do, in order

1. **Get an Idaho seller's permit.** Register the business with the State of
   Idaho, then apply for the permit with the Idaho State Tax Commission
   ([Who needs a seller's permit](https://tax.idaho.gov/taxes/sales-use/permits/who-needs-a-sellers-permit/)).
   Almost every Idaho seller needs one, and starting without applying can be
   fined. The small-seller exemption only covers Idaho-resident individuals
   with $5,000 or less in yearly sales and no business entity
   ([small seller](https://tax.idaho.gov/smallseller)).
2. **Send me (or keep ready):** the business's legal name and entity type, the
   Idaho address you ship from, the permit number and its effective date, and
   any other state where you've registered. I'll update the records here.
3. **In the Stripe Dashboard → Tax** (your login; I can't do this for you):
   - Activate Stripe Tax.
   - Head office: the Idaho address you ship from.
   - Preset product tax code: **Clothing and footwear** (`txcd_30011000`).
     Shipping tax code: **Shipping** (`txcd_92010001`). Prices: tax-exclusive.
   - Registrations → add **United States → Idaho** with the permit's start
     date. Stripe collects nowhere without a registration.
   - Opt in to **threshold monitoring**, so Stripe warns you as sales into
     another state approach that state's registration threshold.
   - Check the price: Stripe lists 0.5% per transaction for Checkout ("no-code")
     and $0.50 per transaction for API integrations. Ask Stripe which applies to
     this setup (it uses Checkout plus the Tax API for the admin checker).
4. **Test before switching on** (Stripe test mode): with test keys and
   `MOG_SALES_TAX=stripe` on a local copy, open **Admin → Sales tax → Run the
   address checks** and compare each result with the "Expected" column, then
   place a test order with Stripe's test card and check the confirmation page
   and receipt email.
5. **Switch on:** add `MOG_SALES_TAX=stripe` to `~/mog-data/mog.env` on the
   server and restart the app (cPanel → Setup Python App → Restart).
   `/healthz` then reports `"sales_tax": "stripe"`.
6. **Keep it current:** Stripe updates rates and rules. Review Admin → Sales
   tax → *Orders needing review* weekly, re-check the source register below at
   least yearly, and register in another state when monitoring says you must.
   Filing and paying Idaho returns stays with you unless you buy a filing
   service — confirm with Stripe what your plan includes.

---

## How it works

| Step | What happens |
|---|---|
| Bag and checkout page | When on, a **Sales tax — Added at payment** line and "Total before tax". No estimate is shown: the amount needs the full address. |
| Continue to payment | The validated shipping address (street, city, state, ZIP — never state or ZIP alone) goes to Stripe on a Customer record; each product carries its tax code, shipping the Shipping code; prices are tax-exclusive. |
| Stripe's payment page | Stripe Tax applies state, county, city and district rules, product taxability, discounts, shipping rules and any exemption, and shows **sales tax as its own line before the customer pays**. |
| After payment | The tax Stripe charged, with each jurisdiction's line, is saved on the order **before** the receipt is emailed, and shown on the confirmation page, the receipt and the admin order page. |
| Exemptions | Admin → Customers → *Tax exemption*: record a certificate (Idaho Form ST-101), state and expiry. Applies only when that customer is signed in and the certificate is current. |
| Product taxability | Admin → Products → *Sales tax category* (Clothing and footwear by default). |

**It never charges zero by mistake.** With tax on, checkout stops with a clear
message — and no order or payment is made — if Stripe can't locate the address,
can't be reached, payments aren't live, or the setting is mistyped. If a paid
order comes back without a complete calculation, it is flagged under *Orders
needing review* and in the activity log.

A state where you aren't registered comes back as **$0, reason
`not_collecting`**: that is correct, not a failure.

## Tested scenarios

Automated in `tests/test_sales_tax.py` with Stripe's documented response
shapes (fake amounts; real amounts come from Stripe test mode, step 4):

- Idaho address: full address sent, 6% on the tee, shipping not taxed, tax on
  the confirmation, receipt and order record.
- Resort city with state + city + district lines kept separately.
- Unregistered state (Utah): $0 recorded with reason `not_collecting`.
- Discount code and free shipping handed to Stripe Tax.
- Address Stripe can't locate → checkout stops, stock released.
- Stripe unreachable → checkout stops, nothing charged.
- Incomplete calculation after payment → order flagged for review.
- Webhook path records tax before the receipt.
- Exempt customer (valid certificate) → exempt; expired certificate → taxed.
- Tax on without live payments, or a mistyped setting → checkout paused.
- Tax off → checkout exactly as before.

## Flags — what the official sources did not settle

- **Clothing:** Idaho's exemption list has no clothing entry, so clothing
  appears taxable at 6% — but no page says so outright.
- **Resort-city taxes** (Ketchum, Sun Valley, McCall, Sandpoint and 19 more):
  Idaho's page lists the cities but no rates, and some cities limit the tax to
  lodging, liquor and restaurant food. Whether a city's tax applies to clothing
  shipped in from elsewhere isn't settled by Idaho Code Title 50. Check with the
  address checker in test mode, and with the cities if in doubt.
- **Stripe pricing** for this setup (above).
- Two Stripe reference pages (tax calculation line items, registrations list)
  wouldn't load, so the admin checker and registrations panel read those fields
  defensively; checkout itself relies only on confirmed fields.

## Source register

Verified 2026-11-20. The same list is shown in Admin → Sales tax
(`app/sales_tax.py`, `SOURCES`) — update both together.

| Topic | What it says | Source | Page updated |
|---|---|---|---|
| Idaho rate | 6% (use tax 6%) | [tax.idaho.gov basics](https://tax.idaho.gov/taxes/sales-use/online-guide/) | 2026-04-01 |
| Shipping | Separately stated delivery to the buyer isn't taxable | same | 2026-04-01 |
| Seller's permit | Almost every Idaho seller needs one | [who needs a permit](https://tax.idaho.gov/taxes/sales-use/permits/who-needs-a-sellers-permit/) | 2026-10-05 |
| Small seller | Idaho residents, ≤ $5,000/yr, no entity | [small seller](https://tax.idaho.gov/smallseller) | 2026-07-01 |
| Other states | Remote sellers into Idaho: over $100,000/yr; other states set their own | [online sellers](https://tax.idaho.gov/taxes/sales-use/guides-for-certain-groups/online-sellers/online-guide/) | 2024-06-07 |
| Clothing | No clothing exemption listed (flag) | [list of exemptions](https://tax.idaho.gov/taxes/sales-use/exemptions/types-of-exemptions/) | 2025-08-26 |
| Resort cities | 23 cities; no rates listed (flag) | [city sales taxes](https://tax.idaho.gov/taxes/sales-use/sales-tax/local-sales-tax/city-sales-tax/) | 2026-10-15 |
| Resort-city law | Tax base follows the state act (flag on sourcing) | [Idaho Code 50-1046](https://legislature.idaho.gov/statutesrules/idstat/Title50/T50CH10/SECT50-1046) | — |
| Certificates | Exempt buyers give Form ST-101 | [list of exemptions](https://tax.idaho.gov/taxes/sales-use/exemptions/types-of-exemptions/) | 2025-08-26 |
| Stripe: registrations | No registration → zero tax | [docs.stripe.com/tax/set-up](https://docs.stripe.com/tax/set-up) | — |
| Stripe: Checkout | Taxes the Customer's saved shipping address | [docs.stripe.com/tax/checkout/page](https://docs.stripe.com/tax/checkout/page) | — |
| Stripe: session | `automatic_tax.status`; `total_details.breakdown.taxes` | [API: Checkout Session](https://docs.stripe.com/api/checkout/sessions/object) | — |
| Stripe: codes | Clothing `txcd_30011000`, Shipping `txcd_92010001` | [docs.stripe.com/tax/tax-codes](https://docs.stripe.com/tax/tax-codes) | — |
| Stripe: exemption | Customer `tax_exempt`: none / exempt / reverse | [API: Customers](https://docs.stripe.com/api/customers/create) | — |
| Stripe: monitoring | Flags approaching thresholds | [docs.stripe.com/tax/monitoring](https://docs.stripe.com/tax/monitoring) | — |
| Stripe: pricing | 0.5% Checkout / $0.50 API (flag) | [stripe.com/tax/pricing](https://stripe.com/tax/pricing) | — |
