"""Technical SEO helpers for canonical URLs, structured data, robots.txt, and sitemap.xml."""

import json
from xml.sax.saxutils import escape as xml_escape

from django.conf import settings
from django.templatetags.static import static
from django.urls import reverse
from django.utils.safestring import SafeString, mark_safe

SITEMAP_ROUTE_NAMES = ("home", "gallery")

BUSINESS_NAME = "INI Services"
BUSINESS_PHONE_DISPLAY = "(703) 582-9734"
BUSINESS_PHONE_E164 = "+17035829734"
BUSINESS_EMAIL = "ini1services@gmail.com"
BUSINESS_CITY = "Gainesville"
BUSINESS_REGION = "VA"
BUSINESS_COUNTRY = "US"

HOME_SERVICE_CATEGORIES = (
    (
        "Interior",
        "Flooring, doors, mirrors, pictures, windows, carpentry, shelving and storage, "
        "furniture assembly, painting, wallpaper, blinds and curtains, and general interior repairs.",
    ),
    (
        "Kitchen",
        "Sinks, garbage disposals, countertops, cabinets, and kitchen appliance installation.",
    ),
    (
        "Bedroom",
        "Closets, shelving, organizers, furniture assembly, and bedroom appliance setup.",
    ),
    (
        "Exterior",
        "Decks, fences and gates, gutters, siding, fascia and soffit, windows, caulking, "
        "brickwork, stone and decorative walkways, cement, exterior painting, powerwashing, and pet doors.",
    ),
    (
        "Plumbing",
        "Fixtures, leaks, water supplies, toilet repair, sinks, and washing machine or dishwasher hookups.",
    ),
    (
        "Bathroom",
        "Tiles, showers, toilets, sinks, towel racks, and grout work.",
    ),
    (
        "Electrical",
        "Video doorbells, light and dimmer switches, ceiling fans, extractor fans, "
        "circuit breakers, and outlets or sockets.",
    ),
)

_JSON_LD_ESCAPES = {
    ord(">"): "\\u003E",
    ord("<"): "\\u003C",
    ord("&"): "\\u0026",
    0x2028: "\\u2028",
    0x2029: "\\u2029",
}


def canonical_url_for(route_name: str) -> str:
    """Return the fixed production canonical URL for a named Django route."""
    origin = settings.CANONICAL_ORIGIN.rstrip("/")
    path = reverse(route_name)
    if not path.startswith("/") or path.startswith("//"):
        raise ValueError(
            f"Expected single leading slash for reversed route {route_name!r}, got {path!r}"
        )
    return f"{origin}{path}"


def canonical_static_url(asset_path: str) -> str:
    """Return the fixed production canonical URL for a static asset."""
    origin = settings.CANONICAL_ORIGIN.rstrip("/")
    path = static(asset_path)
    if not path.startswith("/") or path.startswith("//"):
        raise ValueError(
            f"Expected single leading slash for static asset {asset_path!r}, got {path!r}"
        )
    return f"{origin}{path}"


def build_home_structured_data() -> dict:
    """Build verified Organization and Service JSON-LD graph for the homepage."""
    home_url = canonical_url_for("home")
    organization_id = f"{home_url}#organization"
    service_id = f"{home_url}#handyman-service"
    area_served = [
        {"@type": "AdministrativeArea", "name": "Northern Virginia"},
        {"@type": "City", "name": "Washington, DC"},
    ]

    return {
        "@context": "https://schema.org",
        "@graph": [
            {
                "@type": "Organization",
                "@id": organization_id,
                "name": BUSINESS_NAME,
                "url": home_url,
                "logo": canonical_static_url("img/logo-gray.svg"),
                "telephone": BUSINESS_PHONE_E164,
                "email": BUSINESS_EMAIL,
                "description": (
                    "INI Services is a Gainesville, Virginia based general handyman team "
                    "serving Northern Virginia and Washington, DC with 20+ years of experience "
                    "and 2,000+ completed projects."
                ),
                "address": {
                    "@type": "PostalAddress",
                    "addressLocality": BUSINESS_CITY,
                    "addressRegion": BUSINESS_REGION,
                    "addressCountry": BUSINESS_COUNTRY,
                },
                "areaServed": area_served,
                "contactPoint": {
                    "@type": "ContactPoint",
                    "contactType": "customer service",
                    "telephone": BUSINESS_PHONE_E164,
                    "email": BUSINESS_EMAIL,
                },
            },
            {
                "@type": "Service",
                "@id": service_id,
                "name": "Handyman Services",
                "serviceType": "General handyman services",
                "url": f"{home_url}#services",
                "provider": {"@id": organization_id},
                "description": (
                    "General handyman repairs and home improvements from installing video "
                    "doorbells to building decks across interior, kitchen, bedroom, exterior, "
                    "plumbing, bathroom, and electrical categories, with free quotes."
                ),
                "areaServed": area_served,
                "hasOfferCatalog": {
                    "@type": "OfferCatalog",
                    "name": "Handyman Service Categories",
                    "itemListElement": [
                        {
                            "@type": "Offer",
                            "itemOffered": {
                                "@type": "Service",
                                "name": name,
                                "description": description,
                            },
                        }
                        for name, description in HOME_SERVICE_CATEGORIES
                    ],
                },
            },
        ],
    }


def serialize_json_ld(payload: dict) -> SafeString:
    """Safely serialize a JSON-LD dict for embedding inside a <script> tag."""
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return mark_safe(raw.translate(_JSON_LD_ESCAPES))


def render_home_json_ld() -> SafeString:
    """Return safely serialized JSON-LD for the homepage."""
    return serialize_json_ld(build_home_structured_data())


def get_sitemap_urls() -> tuple[str, ...]:
    """Return the ordered canonical URLs published in /sitemap.xml."""
    return tuple(canonical_url_for(name) for name in SITEMAP_ROUTE_NAMES)


def render_robots_txt() -> str:
    """Render /robots.txt for indexable production or safe non-production."""
    if not settings.ALLOW_INDEXING:
        return "User-agent: *\nDisallow: /\n"
    sitemap_url = canonical_url_for("sitemap")
    return (
        "User-agent: *\n"
        "Disallow: /admin/\n"
        "Allow: /\n"
        f"Sitemap: {sitemap_url}\n"
    )


def render_sitemap_xml() -> str:
    """Render valid sitemaps.org 0.9 XML containing only canonical public URLs."""
    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">',
    ]
    for url in get_sitemap_urls():
        lines.append("  <url>")
        lines.append(f"    <loc>{xml_escape(url)}</loc>")
        lines.append("  </url>")
    lines.append("</urlset>")
    return "\n".join(lines) + "\n"
