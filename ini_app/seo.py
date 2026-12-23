"""Technical SEO helpers for canonical URLs, robots.txt, and sitemap.xml."""

from xml.sax.saxutils import escape as xml_escape

from django.conf import settings
from django.urls import reverse

SITEMAP_ROUTE_NAMES = ("home", "gallery")


def canonical_url_for(route_name: str) -> str:
    """Return the fixed production canonical URL for a named Django route."""
    origin = settings.CANONICAL_ORIGIN.rstrip("/")
    path = reverse(route_name)
    if not path.startswith("/") or path.startswith("//"):
        raise ValueError(
            f"Expected single leading slash for reversed route {route_name!r}, got {path!r}"
        )
    return f"{origin}{path}"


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
