"""YC company job boards. Use the role page for actual requirements and posting date."""
from functools import lru_cache
import re
import threading
import time

import requests

import discover_yc as yc
from portals.sitemap import Robots, job_postings

_lock = threading.Lock()


@lru_cache(maxsize=1)
def rules(h):
    return Robots.load(h.SESSION.get, yc.HOST, h.UA["User-Agent"])


def page(h, url):
    with _lock:
        if not rules(h).can_fetch(url):
            raise ValueError("YC robots policy")
        time.sleep(1.5)
        response = h.SESSION.get(url, timeout=20, allow_redirects=False)
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError(f"Unexpected YC response {response.status_code}")
        return response.text


def eligible(slug, job):
    return (job.get("visa") == "US citizenship/visa not required"
            and not job.get("isIncomplete") and yc.screen(slug, job))


def _job(c, h, card, job, posted, description):
    location = job["location"]
    if not h.in_india(location):
        location = "Remote, India" if "Remote (IN)" in location else "India"
    salary = job.get("salaryRange") or ""
    meta = {"source": "Y Combinator"}
    limits = [yc.minimum_years(record) for record in (card, job)]
    minimum = max((years for years in limits if years is not None), default=None)
    if minimum is not None:
        meta["min_years"] = minimum
    if not description:
        meta["detail"] = "unread"
    return h.Job(c["name"], job["title"], location, yc.HOST + card["url"], posted, description,
                 remote="Remote (IN)" in job["location"],
                 pay_posted=salary if yc.INR_RANGE.fullmatch(salary) else "", meta=meta)


def _detail(c, h, card, url):
    html = page(h, url)
    job = yc.props(html)["job"]
    if job["url"] != card["url"] or h.norm(job["companyName"]) != h.norm(c["name"]):
        raise ValueError("YC job mismatch")
    if not eligible(c["slug"], job):
        return None
    description = (job.get("description") or "").strip()
    postings = job_postings(html)
    if not description or len(postings) != 1:
        raise ValueError("Missing YC description or posting metadata")
    posted = h.parse_ts(postings[0].get("datePosted"))
    end = h.parse_ts(postings[0].get("validThrough"))
    if not posted or posted.date().isoformat() > h.TODAY or (end and end <= h.NOW):
        return None
    return _job(c, h, card, job, posted, description)


def fetch(c, h):
    slug = c["slug"]
    if not re.fullmatch("[a-z0-9-]+", slug):
        raise ValueError("Invalid YC slug")
    board = yc.props(page(h, f"{yc.HOST}/companies/{slug}/jobs"))
    if board["company"]["slug"] != slug or not isinstance(board["jobPostings"], list):
        raise ValueError("YC board mismatch")
    failed = []
    for card in board["jobPostings"]:
        row = eligible(slug, card)
        if not row:
            continue
        try:
            job = _detail(c, h, card, row["url"])
        except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as exc:
            if h.posting_gone(exc):
                continue
            if getattr(getattr(exc, "response", None), "status_code", None) in (403, 429):
                raise
            h.detail_failed(failed, "YC", exc)
            job = _job(c, h, card, card, None, "")
        if job is not None:
            yield job
    h.raise_if_failed(failed)
