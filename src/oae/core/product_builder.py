"""Non-coder product discovery and build-readiness logic for OAE."""
from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from typing import Any

from oae.core.ai_gateway import AIGatewayUnavailable, generate_engineering_response


@dataclass(frozen=True)
class ProductBrief:
    product_name: str
    problem: str
    users: list[str]
    core_workflows: list[str]
    screens: list[str]
    entities: list[str]
    auth: str
    integrations: list[str]
    payments: bool
    notifications: bool
    deployment: str
    build_ready: bool
    missing: list[str]
    domain: str = "booking"
    tagline: str = ""
    commerce: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

_REQUIRED = ("problem", "users", "core_workflows", "deployment")


# --------------------------------------------------------------------------
# Domain registry: one source of truth for brief inference (here) and the
# hosted app template (prompt_missions). A clinic prompt must produce a
# clinic brief and a clinic app -- never the generic booking scaffold.
# Detection is word-boundary scored on the prompt only, so substrings
# ("workshop" -> shop, "restore" -> store) and brief/workflow text from
# another domain can never hijack the match.
# --------------------------------------------------------------------------


@dataclass(frozen=True)
class DomainSpec:
    key: str
    default_name: str
    tagline: str
    mode: str  # "order" (catalogue + cart) | "booking" (catalogue + form) | "solar"
    keywords: tuple[tuple[str, int], ...]
    users: tuple[str, ...]
    workflows: tuple[str, ...]
    screens: tuple[str, ...]
    entities: tuple[str, ...]
    catalog_title: str
    queue_title: str
    action: str
    items: tuple[tuple[str, int, str], ...]  # (name, price NGN, detail)
    note: str
    record_label: str
    done_label: str
    date_label: str = "Preferred date"
    payments: bool = True
    notifications: bool = True


def _spec(**kwargs: Any) -> DomainSpec:
    return DomainSpec(**kwargs)


DOMAIN_REGISTRY: dict[str, DomainSpec] = {
    spec.key: spec
    for spec in (
        _spec(
            key="clinic", default_name="Clinic Care", mode="booking",
            tagline="Book appointments, see services and prices, and keep "
                    "every patient visit organised in one place.",
            keywords=(("clinic", 4), ("hospital", 4), ("dental", 3), ("dentist", 3),
                      ("medical centre", 4), ("medical center", 4), ("patient", 2),
                      ("doctor", 2), ("antenatal", 3), ("health centre", 3)),
            users=("Patients", "Clinic administrators", "Clinicians", "Front desk staff"),
            workflows=("Book a clinic appointment", "Patient register and visit history",
                       "Appointment reminders", "Admin dashboard: visits and revenue"),
            screens=("Clinic services", "Book appointment", "Patients", "Admin dashboard"),
            entities=("Patient", "Appointment", "Clinician", "Visit", "Invoice"),
            catalog_title="Clinic services", queue_title="Appointments desk",
            action="Book appointment",
            items=(("General consultation", 7500, "See a doctor, same-day slots"),
                   ("Dental check-up", 15000, "Examination, scaling and polish"),
                   ("Laboratory test", 12000, "Blood work with results by phone"),
                   ("Antenatal visit", 10000, "Pregnancy check-up and scan referral")),
            note="Pick a service, choose a date, and we will confirm your visit.",
            record_label="Appointments", done_label="Check in",
            date_label="Appointment date",
        ),
        _spec(
            key="school", default_name="School Office", mode="booking",
            tagline="Enrol students, publish fees, and keep parents, teachers "
                    "and administrators on the same page.",
            keywords=(("school", 4), ("preschool", 4), ("academy", 3), ("classroom", 3),
                      ("student", 2), ("pupil", 2), ("teacher", 2), ("tuition", 2),
                      ("admissions", 1), ("lesson", 1)),
            users=("School administrators", "Teachers", "Parents", "Students"),
            workflows=("Student enrolment and admissions", "Fees and payment tracking",
                       "Attendance and results for parents",
                       "Admin dashboard: enrolment and fees collected"),
            screens=("Programmes & fees", "Enrolment", "Students", "Admin dashboard"),
            entities=("Student", "Teacher", "Class", "Attendance", "Result", "Fee"),
            catalog_title="Programmes & fees", queue_title="Enrolment desk",
            action="Enrol / pay fees",
            items=(("Nursery programme", 85000, "Per term, ages 2-5"),
                   ("Primary programme", 120000, "Per term, Primary 1-6"),
                   ("Secondary programme", 185000, "Per term, JSS1-SS3"),
                   ("Admission form", 10000, "One-off application fee")),
            note="Choose a programme and register; the office confirms every enrolment.",
            record_label="Enrolments", done_label="Confirm enrolment",
            date_label="Preferred start date",
        ),
        _spec(
            key="fashion", default_name="Fashion Store", mode="order",
            tagline="Shop the latest styles, order in minutes, and track "
                    "every sale from the counter to delivery.",
            keywords=(("fashion", 4), ("boutique", 4), ("clothing", 3), ("tailor", 3),
                      ("ankara", 3), ("clothes", 2), ("wears", 2), ("outfit", 2)),
            users=("Shoppers", "Store owner", "Sales staff"),
            workflows=("Browse the fashion collection", "Cart and checkout",
                       "Order fulfilment queue", "Sales dashboard"),
            screens=("Fashion collection", "Cart", "Checkout", "Sales dashboard"),
            entities=("Product", "Cart", "Order", "Customer"),
            catalog_title="Fashion collection", queue_title="Orders desk",
            action="Place order",
            items=(("Ankara dress", 25000, "Made to measure, ready in 5 days"),
                   ("Agbada set", 65000, "Three-piece, premium fabric"),
                   ("Sneakers", 38000, "Sizes 40-46 available"),
                   ("Leather handbag", 22000, "Handmade, tan or black")),
            note="Order today and pick up in store or request delivery.",
            record_label="Orders", done_label="Complete",
        ),
        _spec(
            key="shop", default_name="Commerce Studio", mode="order",
            tagline="Browse products, check out in minutes, and manage "
                    "every order from one dashboard.",
            keywords=(("ecommerce", 4), ("e-commerce", 4), ("online store", 4),
                      ("commerce", 4), ("storefront", 4), ("online shop", 4),
                      ("shop", 3), ("store", 3), ("retail", 3), ("sell", 1)),
            users=("Shoppers", "Store owner", "Sales staff"),
            workflows=("Browse products", "Cart and checkout",
                       "Order management dashboard", "Customer list"),
            screens=("Product catalogue", "Cart", "Checkout", "Dashboard"),
            entities=("Product", "Cart", "Order", "Customer"),
            catalog_title="Product catalogue", queue_title="Orders desk",
            action="Place order",
            items=(("Wireless earbuds", 18500, "Bluetooth 5.3, charging case"),
                   ("Power bank 20000mAh", 16000, "Fast charge, dual output"),
                   ("Smart watch", 32000, "Calls, fitness and sleep tracking"),
                   ("Phone case", 4500, "Shockproof, all major models")),
            note="Add items to your cart and check out; we confirm every order.",
            record_label="Orders", done_label="Complete",
        ),
        _spec(
            key="logistics", default_name="Logistics Desk", mode="booking",
            tagline="Book deliveries, dispatch riders, and track every "
                    "parcel from pickup to drop-off.",
            keywords=(("logistics", 4), ("courier", 4), ("haulage", 4), ("freight", 4),
                      ("dispatch rider", 3), ("shipment", 3), ("shipping", 3),
                      ("delivery", 3), ("parcel", 2), ("dispatch", 2)),
            users=("Customers", "Operations manager", "Dispatch riders", "Drivers"),
            workflows=("Book a delivery or shipment", "Dispatch and rider assignment",
                       "Parcel tracking updates",
                       "Admin dashboard: deliveries and revenue"),
            screens=("Delivery services", "Book delivery", "Tracking", "Admin dashboard"),
            entities=("Shipment", "Parcel", "Rider", "Customer", "Route"),
            catalog_title="Delivery services", queue_title="Dispatch desk",
            action="Book delivery",
            items=(("Same-city delivery", 3500, "Pickup and drop-off today"),
                   ("Express dispatch", 6000, "Priority rider, under 2 hours"),
                   ("Interstate parcel", 12000, "Door to door, 2-3 days"),
                   ("Bulk haulage", 150000, "Truck hire for heavy loads")),
            note="Tell us what is moving and when; dispatch confirms your rider.",
            record_label="Deliveries", done_label="Mark delivered",
            date_label="Pickup date",
        ),
        _spec(
            key="salon", default_name="Salon Studio", mode="booking",
            tagline="Book hair and beauty appointments, see prices upfront, "
                    "and keep the salon chair full.",
            keywords=(("salon", 4), ("barbershop", 4), ("barber", 4), ("hairdresser", 3),
                      ("hairstylist", 3), ("manicure", 3), ("pedicure", 3),
                      ("haircut", 3), ("spa", 3), ("braiding", 2)),
            users=("Clients", "Salon owner", "Stylists"),
            workflows=("Book a salon appointment", "Stylist schedule and reminders",
                       "Client list", "Admin dashboard: bookings and revenue"),
            screens=("Salon services", "Book appointment", "Clients", "Admin dashboard"),
            entities=("Client", "Appointment", "Stylist", "Service"),
            catalog_title="Salon services", queue_title="Appointments desk",
            action="Book appointment",
            items=(("Haircut & styling", 3000, "Cut, wash and finish"),
                   ("Braiding", 15000, "Knotless braids, hair included"),
                   ("Manicure & pedicure", 8000, "Gel polish included"),
                   ("Hair treatment", 12000, "Deep conditioning and steam")),
            note="Pick a service and a time; we will have your chair ready.",
            record_label="Appointments", done_label="Complete",
            date_label="Appointment date",
        ),
        _spec(
            key="gym", default_name="Fitness Club", mode="booking",
            tagline="Join the gym, book training sessions, and track "
                    "memberships without the paperwork.",
            keywords=(("gym", 4), ("fitness", 3), ("personal trainer", 3),
                      ("workout", 2), ("weightlifting", 3), ("exercise class", 2)),
            users=("Members", "Gym owner", "Trainers", "Front desk staff"),
            workflows=("Membership sign-up and renewals", "Book training sessions",
                       "Member list and reminders",
                       "Admin dashboard: members and revenue"),
            screens=("Membership plans", "Join / book", "Members", "Admin dashboard"),
            entities=("Member", "Membership", "Trainer", "Session", "Payment"),
            catalog_title="Membership plans", queue_title="Members desk",
            action="Join / book session",
            items=(("Monthly membership", 15000, "Full gym access, 30 days"),
                   ("Quarterly membership", 40000, "Full access, save ₦5,000"),
                   ("Annual membership", 150000, "Best value, guest passes included"),
                   ("Personal training session", 10000, "One hour with a coach")),
            note="Choose a plan and start date; the front desk activates you.",
            record_label="Memberships", done_label="Activate",
            date_label="Start date",
        ),
        _spec(
            key="pharmacy", default_name="Pharmacy Counter", mode="order",
            tagline="Order medicines and health essentials, upload "
                    "prescriptions, and collect or get delivery.",
            keywords=(("pharmacy", 4), ("pharmacist", 3), ("prescription", 3),
                      ("chemist", 3), ("medicine", 2), ("medication", 2)),
            users=("Customers", "Pharmacist", "Counter staff"),
            workflows=("Browse pharmacy products", "Prescription orders",
                       "Order fulfilment queue", "Sales dashboard"),
            screens=("Pharmacy products", "Cart", "Checkout", "Sales dashboard"),
            entities=("Product", "Prescription", "Order", "Customer"),
            catalog_title="Pharmacy products", queue_title="Orders desk",
            action="Place order",
            items=(("Paracetamol 500mg (100 tabs)", 800, "Pain and fever relief"),
                   ("Vitamin C 1000mg", 2500, "30 effervescent tablets"),
                   ("Blood pressure monitor", 28000, "Automatic arm cuff"),
                   ("First aid kit", 9500, "Home and car essentials")),
            note="Prescription items are confirmed by the pharmacist before dispatch.",
            record_label="Orders", done_label="Complete",
        ),
        _spec(
            key="real_estate", default_name="Property Desk", mode="booking",
            tagline="Browse available properties, book viewings, and keep "
                    "landlords and tenants in one system.",
            keywords=(("real estate", 4), ("realtor", 4), ("estate agent", 3),
                      ("property", 3), ("properties", 3), ("landlord", 2),
                      ("apartment", 2), ("housing", 2), ("rent", 2), ("tenant", 1)),
            users=("Home seekers", "Agents", "Landlords", "Tenants"),
            workflows=("Browse available properties", "Book a property viewing",
                       "Tenant and rent tracking",
                       "Admin dashboard: listings and viewings"),
            screens=("Available properties", "Book viewing", "Tenants", "Admin dashboard"),
            entities=("Property", "Viewing", "Tenant", "Landlord", "Lease"),
            catalog_title="Available properties", queue_title="Viewings desk",
            action="Book a viewing",
            items=(("2-bedroom flat, Lekki", 2500000, "Per year, serviced estate"),
                   ("3-bedroom duplex, Ikeja", 4500000, "Per year, boys quarters"),
                   ("Self-contained, Yaba", 800000, "Per year, close to transport"),
                   ("Office space, Victoria Island", 6000000, "Per year, 120 sqm")),
            note="Pick a property and a viewing date; an agent confirms with you.",
            record_label="Viewings", done_label="Mark viewed",
            date_label="Viewing date",
        ),
        _spec(
            key="farm", default_name="Farm Gate", mode="order",
            tagline="Order fresh produce straight from the farm and track "
                    "every harvest sale in one place.",
            keywords=(("farm", 4), ("farming", 4), ("farmer", 3), ("agriculture", 3),
                      ("poultry", 3), ("livestock", 3), ("agro", 3),
                      ("crops", 2), ("harvest", 2)),
            users=("Buyers", "Farm owner", "Farm workers"),
            workflows=("Browse fresh farm produce", "Cart and checkout",
                       "Harvest order queue", "Sales dashboard"),
            screens=("Fresh farm produce", "Cart", "Checkout", "Sales dashboard"),
            entities=("Produce", "Harvest", "Order", "Customer"),
            catalog_title="Fresh farm produce", queue_title="Orders desk",
            action="Place order",
            items=(("Fresh eggs (crate of 30)", 5500, "Collected this week"),
                   ("Yam tubers (10)", 18000, "Large tubers, dry season harvest"),
                   ("Palm oil 25 litres", 42000, "Pure, unadulterated"),
                   ("Live chicken", 9000, "Broiler, 2kg average")),
            note="Order ahead for pickup at the farm gate or local delivery.",
            record_label="Orders", done_label="Complete",
        ),
        _spec(
            key="church", default_name="Church Office", mode="booking",
            tagline="Register for services and events, give online, and "
                    "keep the congregation connected.",
            keywords=(("church", 4), ("congregation", 3), ("parish", 3),
                      ("pastor", 2), ("worship", 2), ("ministry", 2), ("choir", 2)),
            users=("Congregation members", "Church administrators", "Pastors", "Ushers"),
            workflows=("Service and event registration", "Online giving and tithes",
                       "Member list and follow-up",
                       "Admin dashboard: attendance and giving"),
            screens=("Giving & events", "Register", "Members", "Admin dashboard"),
            entities=("Member", "Event", "Registration", "Giving"),
            catalog_title="Giving & events", queue_title="Registrations desk",
            action="Register / give",
            items=(("Sunday worship service", 0, "Register your attendance"),
                   ("Midweek Bible study", 0, "Wednesday evening, main hall"),
                   ("Thanksgiving offering", 5000, "Suggested amount, give as led"),
                   ("Counselling session", 0, "Private session with a pastor")),
            note="Register for a service or event; the office follows up with you.",
            record_label="Registrations", done_label="Mark attended",
            date_label="Service / event date",
        ),
        _spec(
            key="restaurant", default_name="Restaurant Operations", mode="order",
            tagline="Browse the menu, order in minutes, and send every "
                    "order straight to the kitchen queue.",
            keywords=(("restaurant", 4), ("eatery", 4), ("diner", 3), ("cafe", 3),
                      ("café", 3), ("food order", 3), ("food delivery", 4), ("menu", 2), ("chef", 1)),
            users=("Diners", "Restaurant owner", "Kitchen staff"),
            workflows=("Browse menu and order", "Kitchen order queue", "Sales dashboard"),
            screens=("Menu", "Kitchen queue", "Sales dashboard"),
            entities=("MenuItem", "Order", "Customer"),
            catalog_title="Menu", queue_title="Kitchen queue",
            action="Place order",
            items=(("Jollof rice & chicken", 4500, "Smoky party jollof"),
                   ("Grilled tilapia", 7000, "With plantain and pepper sauce"),
                   ("Beef suya plate", 5500, "Spiced, with onions and cucumber"),
                   ("Chapman", 2000, "Chilled, house mix")),
            note="Orders go straight to the kitchen queue.",
            record_label="Orders", done_label="Complete",
        ),
        _spec(
            key="bakery", default_name="Bakery Orders", mode="order",
            tagline="Order today's bakes ahead and pick up fresh from "
                    "the counter, no queue.",
            keywords=(("bakery", 4), ("cake shop", 4), ("baker", 3), ("pastry", 3),
                      ("pastries", 3), ("bread", 2), ("cakes", 2)),
            users=("Customers", "Bakery owner", "Bakers / counter staff"),
            workflows=("Browse today's bakes and order", "Pickup order queue",
                       "Sales dashboard"),
            screens=("Today's bakes", "Pickup queue", "Dashboard"),
            entities=("BakeItem", "Order", "Customer"),
            catalog_title="Today's bakes", queue_title="Pickup queue",
            action="Order for pickup",
            items=(("Agege bread loaf", 1500, "Baked this morning"),
                   ("Meat pie", 1200, "Flaky, minced beef filling"),
                   ("Chocolate cake slice", 2500, "Rich cocoa sponge"),
                   ("Cinnamon roll", 1800, "Glazed, best warm")),
            note="Order ahead, pick up fresh from the counter.",
            record_label="Orders", done_label="Complete",
        ),
        _spec(
            key="solar", default_name="Solar Booking Studio", mode="solar",
            tagline="Get an instant solar quote in naira and book your "
                    "installation with a trusted local team.",
            keywords=(("solar", 4), ("photovoltaic", 4), ("inverter", 3),
                      ("solar panel", 3)),
            users=("Customers", "Business owner", "Installers / staff"),
            workflows=("Instant solar quote calculator",
                       "Book an installation with date picker",
                       "Customer list with reminder status",
                       "Admin dashboard: revenue and upcoming jobs"),
            screens=("Quote calculator", "Booking", "Customers", "Admin dashboard"),
            entities=("Customer", "Booking", "Quote", "Job", "Reminder"),
            catalog_title="Instant quote calculator", queue_title="Admin dashboard",
            action="Book my installation",
            items=(),
            note="Estimated installed price, confirmed after a site survey.",
            record_label="Bookings", done_label="Remind",
            date_label="Preferred date",
        ),
        _spec(
            key="streaming", default_name="Stream Studio", mode="order",
            tagline="Browse the catalogue, press play, and keep watching "
                    "where you left off — on any screen.",
            keywords=(("video streaming", 5), ("streaming platform", 5),
                      ("streaming", 4), ("video platform", 4), ("netflix", 3),
                      ("movies", 2), ("tv shows", 3), ("watchlist", 2)),
            users=("Viewers", "Content team", "Platform owner"),
            workflows=("Browse catalogue and search", "Video player with resume",
                       "Watchlist and continue watching",
                       "Creator uploads and admin dashboard"),
            screens=("Catalogue", "Player", "Watchlist", "Admin dashboard"),
            entities=("Viewer", "Title", "WatchProgress", "Subscription"),
            catalog_title="Now streaming", queue_title="Watch desk",
            action="Watch now",
            items=(("Lagos Nights — Season 1", 0, "Drama series, 8 episodes"),
                   ("The Last Ferry", 0, "Feature film, 1h 42m"),
                   ("Naija Cooking Masters", 0, "Cooking show, new episode weekly"),
                   ("Premium plan", 3500, "Per month, HD on 4 screens")),
            note="Pick a title and press play; your place is saved automatically.",
            record_label="Watchlist", done_label="Mark watched",
        ),
        _spec(
            key="game", default_name="City Rush", mode="booking",
            tagline="An open-city browser game: take missions, earn cash, "
                    "and climb the leaderboard.",
            keywords=(("gta", 5), ("game", 4), ("gaming", 3),
                      ("open world", 4), ("missions", 2), ("leaderboard", 2)),
            users=("Players", "Game owner"),
            workflows=("Play in the browser, no install", "Missions and rewards",
                       "Cash, garage and upgrades", "Leaderboard"),
            screens=("City map", "Missions", "Garage", "Leaderboard"),
            entities=("Player", "Mission", "Vehicle", "Score"),
            catalog_title="Missions", queue_title="Mission desk",
            action="Start mission",
            items=(("First delivery", 0, "Drop the package across town, beat the clock"),
                   ("Street race — Marina loop", 0, "Three laps, winner takes the cash"),
                   ("Garage upgrade", 0, "Faster car, better handling"),
                   ("Daily challenge", 0, "New every day, double rewards")),
            note="Pick a mission and play right in your browser.",
            record_label="Missions", done_label="Complete mission",
            date_label="Play date", payments=False,
        ),
        _spec(
            key="booking", default_name="Booking Studio", mode="booking",
            tagline="Book a service in minutes and keep every customer "
                    "and reminder organised in one place.",
            keywords=(("booking", 2), ("appointment", 2), ("reservation", 2)),
            users=("Customers", "Business owner", "Staff"),
            workflows=("Book a service with date picker",
                       "Customer list with reminder status",
                       "Admin dashboard: revenue and upcoming jobs"),
            screens=("Book a service", "Customers", "Admin dashboard"),
            entities=("Customer", "Booking", "Job", "Reminder"),
            catalog_title="Book a service", queue_title="Admin dashboard",
            action="Book now",
            items=(("Consultation", 10000, "30 minutes, in person or by phone"),
                   ("Standard service", 25000, "Our most booked option"),
                   ("Premium service", 50000, "Priority scheduling included")),
            note="Pick a service and a date; we confirm every booking.",
            record_label="Bookings", done_label="Remind",
            date_label="Preferred date", payments=False,
        ),
    )
}

# --------------------------------------------------------------------------
# Commerce defaults: inferred, never blocking. A commerce/store/shop/
# ecommerce/restaurant/bakery/fashion (etc.) prompt must not turn into a
# questionnaire about payments, shipping, tax or privacy before anything
# builds. OAE assumes Nigerian defaults, labels them editable, and the
# owner changes them later by prompting a correction ("change Lagos
# shipping fee to ₦3,000", "use Flutterwave", "VAT 10%"). Payment runs in
# provider TEST mode with a placeholder checkout: no live charges, and
# credentials are connected later through secure settings, never chat.
# --------------------------------------------------------------------------

COMMERCE_DOMAINS = frozenset({
    "shop", "fashion", "restaurant", "bakery", "pharmacy", "farm",
})


def is_commerce_domain(domain: str | None) -> bool:
    return str(domain or "") in COMMERCE_DOMAINS


def commerce_defaults(provider: str = "Paystack") -> dict[str, Any]:
    """Deterministic Nigerian commerce defaults (fresh copy per call)."""
    return {
        "inferred": True,
        "blocking": False,
        "editable_via_iterate": True,
        "currency": "NGN",
        "region": "Nigeria",
        "payment": {
            "provider": provider,
            "country": "Nigeria",
            "mode": "test",
            "status": "placeholder_test_checkout",
            "checkout": "test_placeholder",
            "live_charges": False,
            "credentials": "connect_later_securely_never_in_chat",
            "note": (
                f"{provider} Nigeria test mode: checkout is a placeholder, "
                "no live charge is made. Connect live credentials later in "
                "secure settings — never paste keys in chat."
            ),
        },
        "shipping": {
            "editable": True,
            "free_shipping_threshold_ngn": 50000,
            "zones": [
                {"id": "lagos", "label": "Lagos", "eta": "Same/next day",
                 "fee_ngn": 2500},
                {"id": "south_west", "label": "South-West",
                 "eta": "2-4 days", "fee_ngn": 4500},
                {"id": "nationwide", "label": "Nationwide",
                 "eta": "3-7 days", "fee_ngn": 7500},
                {"id": "pickup", "label": "Pickup", "eta": "Ready for pickup",
                 "fee_ngn": 0},
            ],
            "note": "Editable zone rates; pickup is free. Free delivery on "
                    "orders at or above the free-shipping threshold.",
        },
        "tax": {
            "type": "VAT",
            "rate_percent": 7.5,
            "country": "Nigeria",
            "applies_to": "subtotal",
            "editable": True,
            "region_note": (
                "Nigeria VAT 7.5% default applied to the subtotal. Confirm "
                "your registration/status and any region-specific rules "
                "before live trading; prompt a correction to change the rate."
            ),
        },
        "privacy": {
            "frameworks": ["NDPA", "GDPR"],
            "consent": (
                "Explicit consent checkbox at checkout for order fulfilment; "
                "marketing consent is separate and opt-in only."
            ),
            "retention": (
                "Order/customer records kept for fulfilment and accounting, "
                "then deleted or anonymised on the owner's retention schedule."
            ),
            "export_delete": (
                "Owner can export customer/order data and delete a customer's "
                "records on request (NDPA/GDPR access, export and erasure)."
            ),
            "processors": [
                "OAE hosted app (orders/bookings shown only to the owner)",
                f"{provider} (test mode only until live credentials are "
                "connected securely)",
            ],
            "note": "Privacy spec inferred by default; review with counsel "
                    "before live trading.",
        },
        "ui_mockups": [
            {"screen": "Storefront", "shows": "Catalogue, prices in ₦, search/add to cart"},
            {"screen": "Product detail", "shows": "Item, price, delivery estimate"},
            {"screen": "Cart & checkout",
             "shows": "Subtotal, VAT, shipping zone, total, test-mode payment"},
            {"screen": "Orders admin", "shows": "Order queue, revenue, fulfilment status"},
        ],
        "ui_mockups_generated_in_preview": True,
    }


def merge_commerce_config(existing: Any) -> dict[str, Any]:
    """Defaults overlaid with owner edits (provider/fees/VAT/threshold).

    Old missions whose brief predates commerce defaults heal on render:
    missing pieces are inferred, explicit edits always win.
    """
    config = commerce_defaults()
    if not isinstance(existing, dict):
        return config
    for section in ("payment", "tax", "privacy"):
        if isinstance(existing.get(section), dict):
            config[section] = {**config[section], **existing[section]}
    shipping = existing.get("shipping")
    if isinstance(shipping, dict):
        merged = {**config["shipping"], **shipping}
        zones = {zone["id"]: dict(zone) for zone in config["shipping"]["zones"]}
        for zone in shipping.get("zones") or []:
            if isinstance(zone, dict) and zone.get("id") in zones:
                zones[str(zone["id"])].update(zone)
        merged["zones"] = list(zones.values())
        config["shipping"] = merged
    for key in ("currency", "region", "ui_mockups"):
        if existing.get(key):
            config[key] = existing[key]
    # Processor list must name the provider actually configured.
    provider = str(config["payment"].get("provider") or "Paystack")
    processors = config["privacy"].get("processors") or []
    if not any(provider.lower() in str(item).lower() for item in processors):
        config["privacy"]["processors"] = [
            item for item in processors
            if "paystack" not in str(item).lower()
            and "flutterwave" not in str(item).lower()
        ] + [f"{provider} (test mode only until live credentials are "
             "connected securely)"]
    return config


def commerce_summary(config: dict[str, Any]) -> dict[str, Any]:
    """Compact evidence form; the full config lives once in the brief."""
    payment = config.get("payment") or {}
    shipping = config.get("shipping") or {}
    tax = config.get("tax") or {}
    return {
        "inferred": True,
        "blocking": False,
        "currency": config.get("currency", "NGN"),
        "payment_provider": payment.get("provider"),
        "payment_mode": payment.get("mode"),
        "payment_status": payment.get("status"),
        "live_charges": payment.get("live_charges") is True,
        "shipping_zones": [
            {"id": zone.get("id"), "label": zone.get("label"),
             "eta": zone.get("eta"), "fee_ngn": zone.get("fee_ngn")}
            for zone in shipping.get("zones") or []
        ],
        "free_shipping_threshold_ngn": shipping.get("free_shipping_threshold_ngn"),
        "vat_rate_percent": tax.get("rate_percent"),
        "privacy_frameworks": (config.get("privacy") or {}).get("frameworks"),
        "ui_mockups_generated_in_preview": True,
    }


def with_commerce_defaults(brief: dict[str, Any], domain: str) -> dict[str, Any]:
    """Inject commerce defaults into a brief; strip blocking questions."""
    if not is_commerce_domain(domain):
        return brief
    brief = dict(brief)
    brief["commerce"] = merge_commerce_config(brief.get("commerce"))
    brief["payments"] = True
    provider = brief["commerce"]["payment"]["provider"]
    integrations = list(brief.get("integrations") or [])
    label = f"{provider} (Nigeria, test mode)"
    if label not in integrations:
        integrations.append(label)
    brief["integrations"] = integrations
    # Inferred defaults are not missing information: never questionnaire
    # the owner about payments/shipping/tax/privacy before building.
    brief["missing"] = [
        item for item in brief.get("missing") or []
        if not any(word in str(item).lower() for word in (
            "payment", "shipping", "delivery fee", "tax", "vat",
            "privacy", "checkout", "provider",
        ))
    ]
    return brief

# Domains that need an explicit scope decision before autonomous build.
_SCOPE_GATED_DOMAINS = {"school", "clinic"}


def _keyword_pattern(keyword: str) -> re.Pattern[str]:
    # Word boundaries on both ends; allow a simple plural. This is what
    # stops "workshop" matching shop and "restore" matching store.
    return re.compile(r"\b" + re.escape(keyword) + r"(?:e?s)?\b", re.IGNORECASE)


_KEYWORD_PATTERNS: dict[str, tuple[tuple[re.Pattern[str], int], ...]] = {
    spec.key: tuple((_keyword_pattern(word), weight) for word, weight in spec.keywords)
    for spec in DOMAIN_REGISTRY.values()
}


def detect_domain(prompt: str) -> DomainSpec:
    """Score every domain against the prompt; highest score wins.

    Ties break toward the domain mentioned first, then registry order.
    Falls back to the generic booking spec when nothing matches.
    """
    text = prompt or ""
    best: DomainSpec | None = None
    best_rank: tuple[int, int, int] | None = None
    for order, spec in enumerate(DOMAIN_REGISTRY.values()):
        score = 0
        first_pos: int | None = None
        for pattern, weight in _KEYWORD_PATTERNS[spec.key]:
            match = pattern.search(text)
            if match:
                score += weight
                first_pos = match.start() if first_pos is None else min(first_pos, match.start())
        if not score:
            continue
        rank = (score, -(first_pos or 0), -order)
        if best_rank is None or rank > best_rank:
            best, best_rank = spec, rank
    # Generic "shop" must not outvote a specific trade: "online shop for
    # my fashion business" is a fashion store, not electronics commerce.
    if best is not None and best.key == "shop":
        specific = [
            spec for spec in DOMAIN_REGISTRY.values()
            if spec.key not in ("shop", "booking")
            and any(p.search(text) for p, w in _KEYWORD_PATTERNS[spec.key] if w >= 3)
        ]
        if specific:
            return max(specific, key=lambda sp: sum(
                w for pat, w in _KEYWORD_PATTERNS[sp.key] if pat.search(text)))
    return best or DOMAIN_REGISTRY["booking"]


def domain_matched(prompt: str, spec: DomainSpec) -> bool:
    """True when the prompt itself carries a signal for this domain."""
    return any(p.search(prompt or "") for p, _w in _KEYWORD_PATTERNS[spec.key])


_EXPLICIT_NAME_RE = re.compile(
    r"(?<!so-)\b(?:called|named|name\s+it|name\s+is)\s+"
    r"(?:\"([^\"]{2,60})\"|'([^']{2,60})'|(.+))",
    re.IGNORECASE,
)
_NAME_STOP_RE = re.compile(
    r"\s+(?:for|with|that|where|which|to|in|on|at|so)\s+|[.,;:!?()\[\]{}]",
    re.IGNORECASE,
)
_NAME_TRAILING = {"app", "website", "platform", "system", "application", "online"}


def extract_explicit_name(prompt: str) -> str | None:
    """The name the user explicitly gave ("called Glow Clinic"), if any.

    An explicit name always wins over domain defaults and model output.
    """
    match = _EXPLICIT_NAME_RE.search(prompt or "")
    if not match:
        return None
    quoted = match.group(1) or match.group(2)
    if quoted:
        return quoted.strip()[:60] or None
    tail = _NAME_STOP_RE.split(match.group(3).strip(), maxsplit=1)[0]
    words = tail.split()[:6]
    while words and words[-1].lower().strip(".'\"") in _NAME_TRAILING:
        words.pop()
    name = " ".join(words).strip(" .'\"")
    if len(name) < 2:
        return None
    return name.title() if name.islower() else name[:60]

# Word-boundary match: substring checks flagged "company"/"paper" (pay) and
# "coffee"/"feel" (fee) as payment products.
_PAYMENTS_RE = re.compile(
    r"\b(pay|pays|paid|paying|payment|payments|fee|fees|checkout|billing|"
    r"invoice|invoices|subscription|subscriptions)\b"
)


def _mentions_payments(lower: str) -> bool:
    return bool(_PAYMENTS_RE.search(lower))

def _fallback(text: str, language: str = "en") -> ProductBrief:
    lower = text.lower()
    spec = detect_domain(text)
    matched = domain_matched(text, spec)
    explicit_name = extract_explicit_name(text)
    # An explicit name ("called Glow Clinic") always wins; otherwise the
    # domain default names the product, never a generic "New product"
    # for a recognisable domain.
    product_name = explicit_name or spec.default_name
    if not explicit_name and not matched:
        product_name = {
            "it": "Nuovo prodotto", "de": "Neues Produkt", "fr": "Nouveau produit",
            "es": "Producto nuevo", "pt": "Novo produto", "ar": "منتج جديد",
            "yo": "Ọjà tuntun", "ha": "Sabon samfuri", "ig": "Ngwaahịa ọhụrụ",
        }.get(language, "New product")
    detailed = len(text.split()) >= 18
    if matched:
        users = list(spec.users)
        workflows = list(spec.workflows)
        screens = list(spec.screens)
        entities = list(spec.entities)
    else:
        users = ["Product owner"]
        workflows = ["User onboarding", "Core product workflow", "Administration"]
        screens = ["Sign in / onboarding", "Dashboard", "Core workflow", "Settings"]
        entities = ["User", "Organization", "Activity"]
    # Feature clauses after ':' become workflows verbatim, ahead of the
    # domain workflows they refine.
    if ":" in text:
        clauses = [c.strip(" .").split(". ")[0] for c in text.split(":", 1)[1].split(",")]
        clauses = [c[4:].strip() if c.lower().startswith("and ") else c
                   for c in clauses if len(c.split()) >= 2]
        if len(clauses) >= 2:
            clause_workflows = [
                (c[3:] if c.lower().startswith("an ")
                 else c[2:] if c.lower().startswith("a ") else c)
                for c in clauses[:6]
            ]
            clause_workflows = [c[:1].upper() + c[1:] for c in clause_workflows]
            workflows = clause_workflows + [w for w in workflows if w not in clause_workflows]
            workflows = workflows[:8]
            screens = [c[:1].upper() + c[1:] for c in clauses[:6]]
    wants_payments = _mentions_payments(lower)
    if wants_payments and "Payments and transaction tracking" not in workflows:
        workflows.append("Payments and transaction tracking")
    commerce = commerce_defaults() if matched and is_commerce_domain(spec.key) else None
    if commerce:
        # Inferred Nigerian defaults, not a questionnaire: checkout,
        # shipping zones, VAT and privacy are assumed and editable.
        for workflow in (
            "Checkout with Paystack Nigeria test mode (placeholder, no live charge)",
            "Shipping zones: Lagos same/next day, South-West, Nationwide, free pickup",
            "VAT 7.5% (Nigeria) on subtotal, editable rate",
            "NDPA/GDPR consent, retention, export/delete and processor list",
        ):
            if workflow not in workflows:
                workflows.append(workflow)
        workflows = workflows[:10]
        for screen in ("Storefront", "Cart & checkout", "Orders admin"):
            if screen not in screens:
                screens.append(screen)
        for entity in ("Shipment", "TaxRule", "ConsentRecord"):
            if entity not in entities:
                entities.append(entity)
    if commerce:
        missing = []
    elif not detailed:
        missing = ["exact target users", "must-have workflow", "deployment preference"]
    elif spec.key in _SCOPE_GATED_DOMAINS:
        missing = ["exact MVP scope", "deployment preference"]
    else:
        missing = []
    labels = {
        "it": {
            "users": ["Amministratori", "Insegnanti", "Genitori", "Studenti"],
            "workflows": ["Onboarding utenti", "Flusso principale del prodotto", "Amministrazione"],
            "screens": ["Accesso / onboarding", "Dashboard", "Flusso principale", "Impostazioni"],
            "entities": ["Utente", "Organizzazione", "Attività"],
            "auth": "Email/password o SSO dell'organizzazione, da confermare",
            "deployment": "Applicazione web, destinazione da confermare",
            "missing": ["utenti target esatti", "flusso obbligatorio", "preferenza di deployment"],
        },
        "de": {
            "users": ["Administratoren", "Lehrkräfte", "Eltern", "Schüler"],
            "workflows": ["Benutzer-Onboarding", "Kernprozess des Produkts", "Administration"],
            "screens": ["Anmeldung / Onboarding", "Dashboard", "Kernprozess", "Einstellungen"],
            "entities": ["Benutzer", "Organisation", "Aktivität"],
            "auth": "E-Mail/Passwort oder Organisations-SSO, noch zu bestätigen",
            "deployment": "Webanwendung, Zielumgebung noch zu bestätigen",
            "missing": ["genauer Zielnutzerkreis", "verbindlicher Kernprozess", "Deployment-Präferenz"],
        },
        "fr": {
            "users": ["Administrateurs", "Équipe", "Clients", "Utilisateurs"],
            "workflows": ["Inscription", "Parcours principal", "Administration"],
            "screens": ["Connexion / inscription", "Tableau de bord", "Parcours principal", "Paramètres"],
            "entities": ["Utilisateur", "Organisation", "Activité"],
            "auth": "E-mail/mot de passe ou SSO d’organisation, à confirmer",
            "deployment": "Application web, destination à confirmer",
            "missing": ["utilisateurs cibles précis", "parcours essentiel", "préférence de déploiement"],
        },
        "es": {
            "users": ["Administradores", "Equipo", "Clientes", "Usuarios"],
            "workflows": ["Registro de usuarios", "Flujo principal", "Administración"],
            "screens": ["Acceso / registro", "Panel", "Flujo principal", "Configuración"],
            "entities": ["Usuario", "Organización", "Actividad"],
            "auth": "Correo/contraseña o SSO de la organización, por confirmar",
            "deployment": "Aplicación web, destino por confirmar",
            "missing": ["usuarios objetivo exactos", "flujo imprescindible", "preferencia de despliegue"],
        },
        "pt": {
            "users": ["Administradores", "Equipa", "Clientes", "Utilizadores"],
            "workflows": ["Registo de utilizadores", "Fluxo principal", "Administração"],
            "screens": ["Entrada / registo", "Painel", "Fluxo principal", "Definições"],
            "entities": ["Utilizador", "Organização", "Atividade"],
            "auth": "E-mail/palavra-passe ou SSO da organização, por confirmar",
            "deployment": "Aplicação web, destino por confirmar",
            "missing": ["utilizadores-alvo exatos", "fluxo obrigatório", "preferência de implementação"],
        },
        "ar": {
            "users": ["المسؤولون", "الفريق", "العملاء", "المستخدمون"],
            "workflows": ["تسجيل المستخدم", "مسار العمل الأساسي", "الإدارة"],
            "screens": ["تسجيل الدخول", "لوحة التحكم", "مسار العمل", "الإعدادات"],
            "entities": ["المستخدم", "المؤسسة", "النشاط"],
            "auth": "البريد الإلكتروني وكلمة المرور أو دخول المؤسسة الموحد، يحتاج إلى تأكيد",
            "deployment": "تطبيق ويب، وجهة النشر تحتاج إلى تأكيد",
            "missing": ["المستخدمون المستهدفون بدقة", "مسار العمل الأساسي", "تفضيل النشر"],
        },
        "yo": {
            "users": ["Àwọn olùṣàkóso", "Ẹgbẹ́ iṣẹ́", "Oníbàárà", "Àwọn olùlò"],
            "workflows": ["Ìforúkọsílẹ̀ olùlò", "Ìlànà iṣẹ́ pàtàkì", "Ìṣàkóso"],
            "screens": ["Wọlé / forúkọsílẹ̀", "Pánẹ́ẹ̀lì", "Ìlànà iṣẹ́", "Ètò"],
            "entities": ["Olùlò", "Àjọ", "Ìṣe"],
            "auth": "Í-meèlì/ọ̀rọ̀ aṣínà tàbí SSO àjọ, a nílò ìmúdájú",
            "deployment": "Ohun èlò wẹ́ẹ̀bù, ibi fífi sílẹ̀ ṣì nílò ìmúdájú",
            "missing": ["àwọn olùlò tí a fẹ́ dé sí", "ìlànà pàtàkì", "àṣàyàn ibi fífi sílẹ̀"],
        },
        "ha": {
            "users": ["Masu gudanarwa", "Ƙungiya", "Abokan ciniki", "Masu amfani"],
            "workflows": ["Rajistar mai amfani", "Babban tsarin aiki", "Gudanarwa"],
            "screens": ["Shiga / rajista", "Allon bayanai", "Babban aiki", "Saituna"],
            "entities": ["Mai amfani", "Ƙungiya", "Aiki"],
            "auth": "Imel/kalmar sirri ko SSO na ƙungiya, sai an tabbatar",
            "deployment": "Manhajar yanar gizo, sai an tabbatar da inda za a ɗora ta",
            "missing": ["ainihin masu amfani da aka nufa", "babban aikin dole", "zaɓin ɗora manhaja"],
        },
        "ig": {
            "users": ["Ndị nchịkwa", "Otu ọrụ", "Ndị ahịa", "Ndị ọrụ"],
            "workflows": ["Ndebanye aha onye ọrụ", "Usoro ọrụ bụ isi", "Nlekọta"],
            "screens": ["Banye / debanye aha", "Dashboard", "Usoro ọrụ", "Ntọala"],
            "entities": ["Onye ọrụ", "Ụlọ ọrụ", "Omume"],
            "auth": "Email/okwuntughe ma ọ bụ SSO ụlọ ọrụ, a ga-akwado",
            "deployment": "Ngwa weebụ, a ga-akwado ebe a ga-etinye ya",
            "missing": ["ndị ọrụ a chọrọ iru", "usoro ọrụ dị mkpa", "nhọrọ ebe ntinye"],
        },
    }.get(language, {})
    users = list(labels["users"]) if "users" in labels else users
    workflows = list(labels["workflows"]) if "workflows" in labels else workflows
    screens = list(labels["screens"]) if "screens" in labels else screens
    entities = list(labels["entities"]) if "entities" in labels else entities
    auth = str(labels.get("auth", "Email/password or organization SSO, to be confirmed"))
    deployment = str(labels.get("deployment", "Web application, deployment target to be confirmed"))
    missing = list(labels["missing"]) if "missing" in labels else missing
    if commerce:
        missing = []
    return ProductBrief(
        product_name=product_name,
        problem=text.strip(),
        users=users,
        core_workflows=workflows,
        screens=screens,
        entities=list(dict.fromkeys(entities)),
        auth=auth,
        integrations=["Paystack (Nigeria, test mode)"] if commerce else [],
        payments=bool((matched and spec.payments) or _mentions_payments(lower)),
        notifications=bool((matched and spec.notifications) or re.search(
            r"\b(notification|notifications|alert|alerts|sms|reminder|reminders)\b", lower)),
        domain=spec.key,
        tagline=spec.tagline,
        commerce=commerce,
        deployment=deployment,
        build_ready=bool((detailed or commerce) and not missing),
        missing=missing,
    )

def heuristic_product_brief(text: str, language: str = "en") -> dict[str, Any]:
    """Deterministic brief inference; labelled heuristic wherever surfaced."""
    return _fallback(text, language).to_dict()


def build_product_brief(text: str, context: list[dict[str, str]] | None = None, language: str = "en") -> dict[str, Any]:
    prompt = """Return ONLY valid JSON for a software product brief.
Schema:
{"product_name":str,"problem":str,"users":[str],"core_workflows":[str],"screens":[str],"entities":[str],"auth":str,"integrations":[str],"payments":bool,"notifications":bool,"deployment":str,"build_ready":bool,"missing":[str]}
Rules: infer conservatively; missing means information genuinely needed before autonomous implementation. Never claim implementation, testing, deployment, or repository changes. A non-coder should understand the result. Respond entirely in the requested language. Requested language: """ + language + """. Keep technical identifiers and code terms stable where appropriate.
"""
    messages = [{"role":"user","content":text}]
    if context:
        messages = context[-8:] + messages
    try:
        raw = generate_engineering_response(messages=messages, system=prompt, language=language)
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("brief must be an object")
        fallback = _fallback(text, language)
        for key, value in fallback.to_dict().items():
            data.setdefault(key, value)
        data["domain"] = fallback.domain
        data["tagline"] = fallback.tagline
        explicit_name = extract_explicit_name(text)
        if explicit_name:
            data["product_name"] = explicit_name
        elif str(data.get("product_name") or "").strip().lower() in {
            "new product", "new oae product", "product", "",
        }:
            data["product_name"] = fallback.product_name
        return with_commerce_defaults(data, fallback.domain)
    except (AIGatewayUnavailable, ValueError, json.JSONDecodeError):
        return _fallback(text, language).to_dict()
