"""Runtime configuration.

Everything is environment driven with safe local defaults, so `python3 run.py`
works on a clean machine and the exact same code runs in production once the
environment is populated.
"""
from __future__ import annotations

import os
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timezone, tzinfo
from functools import lru_cache
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
STATIC_DIR = Path(__file__).resolve().parent / "static"


def _bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


# =========================================================================
#  PREORDER OPENING — date, time and time zone, in ONE setting.
#
#  Format:  "YYYY-MM-DD HH:MM Area/City"   (24-hour clock, IANA time zone)
#  Example: "2026-11-20 10:00 America/Boise"  = 10:00am Mountain Time
#
#  CONFIRMED LAUNCH (moved 2026-11-05): Friday 20 November 2026, 10:00am Mountain
#  Time.  Until then the public sees only the countdown page; the full site
#  opens by itself at that moment.
#
#  To move it, put MOG_PREORDER_OPENS_AT=... in the server's mog.env
#  (preferred; no code change) or change the value below.  A time in the
#  past opens the site immediately.
# =========================================================================
PREORDER_OPENS_AT = "2026-11-20 10:00 America/Boise"


@lru_cache(maxsize=8)
def _load_zone(name: str) -> tzinfo | None:
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:                                          # noqa: BLE001
        return None              # unknown name, or no tz database installed


@dataclass
class Config:
    # -- core ------------------------------------------------------------
    env: str = field(default_factory=lambda: os.environ.get("MOG_ENV", "development"))
    host: str = field(default_factory=lambda: os.environ.get("MOG_HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: _int("MOG_PORT", 8000))
    base_url: str = field(default_factory=lambda: os.environ.get("MOG_BASE_URL", ""))
    database: Path = field(
        default_factory=lambda: Path(os.environ.get("MOG_DB", DATA_DIR / "mog.sqlite3"))
    )

    # -- security --------------------------------------------------------
    secret_key: str = field(
        default_factory=lambda: os.environ.get("MOG_SECRET_KEY", "")
    )
    session_days: int = field(default_factory=lambda: _int("MOG_SESSION_DAYS", 30))
    secure_cookies: bool = field(
        default_factory=lambda: _bool("MOG_SECURE_COOKIES", False)
    )
    force_https: bool = field(default_factory=lambda: _bool("MOG_FORCE_HTTPS", False))
    # Staff and admin sessions end this many hours after sign-in, however
    # active they are.  The console shows revenue and customer records, so a
    # forgotten tab on a shared machine should not stay signed in for a month.
    admin_session_hours: int = field(
        default_factory=lambda: _int("MOG_ADMIN_SESSION_HOURS", 12)
    )

    # -- storefront ------------------------------------------------------
    store_name: str = "MOG Lifestyle"
    store_email: str = field(
        default_factory=lambda: os.environ.get("MOG_STORE_EMAIL", "info@moglifestyle.fit")
    )
    store_address: str = field(
        default_factory=lambda: os.environ.get(
            "MOG_BUSINESS_ADDRESS", "[Business address to be configured before launch]"
        )
    )
    currency: str = "usd"
    currency_symbol: str = "$"
    # US-only launch per the brief; flat rate with a free-shipping threshold.
    shipping_flat_cents: int = field(default_factory=lambda: _int("MOG_SHIPPING_CENTS", 800))
    free_shipping_threshold_cents: int = field(
        default_factory=lambda: _int("MOG_FREE_SHIPPING_CENTS", 15000)
    )
    # Sales tax (docs/SALES_TAX.md).  "off": no tax is added -- Rob's choice
    # (2026-11-20) until MOG Lifestyle holds an Idaho seller's permit and Stripe
    # Tax is set up.  "stripe": Stripe Tax calculates it from the customer's
    # full shipping address; if it can't, checkout stops instead of charging
    # zero.  Any other value is a misconfiguration and also stops checkout.
    # (MOG_TAX_BPS, the old flat rate, is retired: one rate can't follow
    # county, city and district taxes.)
    sales_tax: str = field(
        default_factory=lambda: os.environ.get("MOG_SALES_TAX", "off").strip().lower()
    )
    # Reports group sales into the store's own days, not UTC ones.  The default
    # is the store's home time zone (Idaho, Mountain Time).
    timezone: str = field(
        default_factory=lambda: os.environ.get("MOG_TIMEZONE", "America/Boise")
    )

    # -- preorder launch -------------------------------------------------
    # When the countdown ends and the site opens.  See PREORDER_OPENS_AT at
    # the top of this file for the format and how to change it.
    preorder_opens_at: str = field(
        default_factory=lambda: os.environ.get(
            "MOG_PREORDER_OPENS_AT", PREORDER_OPENS_AT
        ).strip()
    )
    # Where "Shop the preorder" points once the countdown ends.  Empty means
    # no preorder page exists yet, so no shopping button is shown.  Accepts a
    # path on this site ("/shop?collection=preorder") or an https:// URL.
    preorder_url: str = field(
        default_factory=lambda: os.environ.get("MOG_PREORDER_URL", "").strip()
    )
    # "demo": the homepage Notify Me and Create account forms validate input
    #         and confirm, but save nothing and send nothing.
    # "live": they use the store's real newsletter list and account system.
    # Defaults to live in production and demo everywhere else.
    preorder_forms: str = field(
        default_factory=lambda: os.environ.get("MOG_PREORDER_FORMS", "").strip().lower()
    )

    # -- payments --------------------------------------------------------
    stripe_secret_key: str = field(
        default_factory=lambda: os.environ.get("STRIPE_SECRET_KEY", "")
    )
    stripe_webhook_secret: str = field(
        default_factory=lambda: os.environ.get("STRIPE_WEBHOOK_SECRET", "")
    )

    # -- email -----------------------------------------------------------
    smtp_host: str = field(default_factory=lambda: os.environ.get("SMTP_HOST", ""))
    smtp_port: int = field(default_factory=lambda: _int("SMTP_PORT", 587))
    smtp_user: str = field(default_factory=lambda: os.environ.get("SMTP_USER", ""))
    smtp_password: str = field(default_factory=lambda: os.environ.get("SMTP_PASSWORD", ""))
    smtp_starttls: bool = field(default_factory=lambda: _bool("SMTP_STARTTLS", True))
    mail_from: str = field(
        default_factory=lambda: os.environ.get("MAIL_FROM", "MOG Lifestyle <info@moglifestyle.fit>")
    )

    # -- social ----------------------------------------------------------
    # Only Instagram is confirmed by the client.  The others stay empty until
    # they are, so the storefront never links to an account that may not exist.
    instagram: str = field(
        default_factory=lambda: os.environ.get("MOG_INSTAGRAM", "mog.lifestyle")
    )
    tiktok: str = field(default_factory=lambda: os.environ.get("MOG_TIKTOK", ""))
    youtube: str = field(default_factory=lambda: os.environ.get("MOG_YOUTUBE", ""))

    def __post_init__(self) -> None:
        if not self.secret_key:
            if self.is_production:
                raise RuntimeError(
                    "MOG_SECRET_KEY must be set in production. "
                    "Generate one with: python3 -c 'import secrets;print(secrets.token_hex(32))'"
                )
            # Development: persist a key so sessions survive a restart.
            keyfile = DATA_DIR / ".secret_key"
            keyfile.parent.mkdir(parents=True, exist_ok=True)
            if not keyfile.exists():
                keyfile.write_text(secrets.token_hex(32))
                keyfile.chmod(0o600)
            self.secret_key = keyfile.read_text().strip()
        if not self.base_url:
            self.base_url = f"http://{self.host}:{self.port}"
        self.base_url = self.base_url.rstrip("/")
        self.database = Path(self.database)
        self.database.parent.mkdir(parents=True, exist_ok=True)
        if self.preorder_forms not in {"demo", "live"}:
            self.preorder_forms = "live" if self.is_production else "demo"

    # -- derived ---------------------------------------------------------

    @property
    def is_production(self) -> bool:
        return self.env == "production"

    @property
    def payments_live(self) -> bool:
        """True when real Stripe credentials are configured."""
        return bool(self.stripe_secret_key)

    @property
    def email_live(self) -> bool:
        return bool(self.smtp_host)

    @property
    def zone(self) -> tzinfo:
        """The store's timezone, falling back to UTC if it cannot be loaded."""
        return _load_zone(self.timezone) or timezone.utc

    @property
    def zone_is_valid(self) -> bool:
        return _load_zone(self.timezone) is not None

    def local_now(self) -> datetime:
        return datetime.now(timezone.utc).astimezone(self.zone)

    def url(self, path: str = "/") -> str:
        return f"{self.base_url}{path if path.startswith('/') else '/' + path}"

    @property
    def social_links(self) -> list[tuple[str, str, str]]:
        """(icon, url, label) for every social profile that is configured.

        Handles are stored bare; the platform prefix lives here so the footer
        and the structured data can never disagree about a URL.
        """
        profiles = [
            ("instagram", "Instagram",
             f"https://www.instagram.com/{self.instagram.lstrip('@')}/"),
            ("tiktok", "TikTok", f"https://www.tiktok.com/@{self.tiktok.lstrip('@')}"),
            ("youtube", "YouTube", f"https://www.youtube.com/@{self.youtube.lstrip('@')}"),
        ]
        handles = {"instagram": self.instagram, "tiktok": self.tiktok,
                   "youtube": self.youtube}
        return [
            (icon, url, label)
            for icon, label, url in profiles
            if handles[icon].strip()
        ]


config = Config()
