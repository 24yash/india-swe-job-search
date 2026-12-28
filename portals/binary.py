"""Binary public company boards and their public JobPosting detail pages."""
import json
import re
import time

import requests

from portals import next_flight
from portals.sitemap import Robots


HOST = "https://binary.so"
IDENTIFIER = re.compile(r"[a-zA-Z0-9]{1,32}")


def page(h, robots, url):
    if not robots.can_fetch(url):
        raise ValueError("Binary robots policy")
    r = h.SESSION.get(url, timeout=20, allow_redirects=False)
    r.raise_for_status()
    if r.status_code != 200:
        raise ValueError(f"Unexpected Binary response {r.status_code}")
    return r.text


def detail(body, job_id):
    stream = next_flight.payload(body)
    marker = re.search(r'\{"id":' + json.dumps(job_id) + r',"name":', stream)
    if not marker:
        raise ValueError("Binary posting details are missing")
    job, _ = json.JSONDecoder().raw_decode(stream, marker.start())
    return job, stream


def fetch(c, h):
    robots = Robots.load(h.SESSION.get, HOST, h.UA["User-Agent"])
    board = page(h, robots, f"{HOST}/{c['slug']}")
    cards = next_flight.objects(next_flight.payload(board), "forms")
    failed = []
    seen = set()
    for card in cards:
        job_id, title = card["identifier"], card["title"].strip()
        if not IDENTIFIER.fullmatch(job_id):
            raise ValueError("Binary posting has an invalid identifier")
        locs = [loc for loc in card.get("locations") or [] if h.in_india(loc)]
        if job_id in seen or not locs or not h.title_ok(title):
            continue
        seen.add(job_id)
        url = f"{HOST}/{job_id}"
        posted = h.parse_ts(card.get("createdTime"))
        description, meta = "", {}
        try:
            time.sleep(1)
            job, stream = detail(page(h, robots, url), job_id)
            if job["pageHandle"] != c["slug"] or h.title_key(job["name"]) != h.title_key(title):
                raise ValueError("Binary posting does not match its company board")
            if job["status"] != "PUBLISHED" or job.get("showOnPublicPage") is not True:
                continue
            if job.get("locations"):
                locs = [loc for loc in job["locations"] if h.in_india(loc)]
            if not locs:
                continue
            expires = h.parse_ts(job.get("closingDate"))
            if expires and expires <= h.NOW:
                continue
            posted = h.parse_ts(job.get("publishedTimestamp")) or posted
            description = h.strip_html(next_flight.text_value(job.get("description") or "", stream))
            if not description:
                raise ValueError("Binary posting has no description")
        except (requests.RequestException, ValueError, TypeError, AttributeError, KeyError) as exc:
            if h.posting_gone(exc):
                continue
            h.detail_failed(failed, "Binary", exc)
            meta["detail"] = "unread"
        yield h.Job(c["name"], title, " / ".join(locs), url, posted, description,
                    remote=any("remote" in loc.casefold() for loc in locs), meta=meta)
    h.raise_if_failed(failed)
