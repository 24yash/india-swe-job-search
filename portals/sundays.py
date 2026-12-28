"""Read the public 30 Sundays listing and its public job descriptions."""
import re
from urllib.parse import urlsplit

import requests

from portals import cards
from portals.sitemap import Robots


HOST = "https://careers.30sundays.in"
SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


def fetch(company, h):
    robots = Robots.load(h.SESSION.get, HOST, h.UA["User-Agent"])
    url = f"{HOST}/"
    if not robots.can_fetch(url):
        raise ValueError("30 Sundays robots policy")
    cfg = {"card": "div.card", "title": "h2", "location": "div.flex-wrap",
           "location_re": r"·\s*([^·]+?)\s*·", "link": "a[href^=/apply/]"}
    entries = cards.cards(cfg, h, url, cards.page_text(h, url))
    failed, seen = [], set()
    for title, loc, _, link in entries:
        if not h.title_ok(title) or not h.in_india(loc):
            continue
        path = urlsplit(link)
        slug = path.path.removeprefix("/apply/")
        if path.netloc != "careers.30sundays.in" or not SLUG.fullmatch(slug):
            raise ValueError("30 Sundays listing returned an invalid role URL")
        if link in seen:
            continue
        seen.add(link)
        desc, posted, meta = "", None, {}
        try:
            api = f"{HOST}/api/apply/{slug}"
            if not robots.can_fetch(api):
                raise ValueError("30 Sundays detail page blocked by robots policy")
            role = h.get(api, allow_redirects=False)
            if role["slug"] != slug or h.title_key(role["title"]) != h.title_key(title):
                raise ValueError("30 Sundays posting does not match its listing")
            if role["status"] != "ACTIVE":
                continue
            loc = role["location"]
            if not h.in_india(loc):
                continue
            # The API's requirements field is the screening rubric, not the candidate-facing description.
            desc = h.strip_html(role.get("description") or "").strip()
            if not desc:
                raise ValueError("30 Sundays posting has no description")
            posted = h.parse_ts(role.get("publishedAt"))
            meta["employmentType"] = role.get("employmentType") or ""
        except (requests.RequestException, ValueError, TypeError, AttributeError, KeyError) as exc:
            if h.posting_gone(exc):
                continue
            h.detail_failed(failed, "30 Sundays", exc)
            meta["detail"] = "unread"
        yield h.Job(company["name"], title, loc, link, posted, desc,
                    remote="remote" in loc.casefold(), meta=meta)
    h.raise_if_failed(failed)
