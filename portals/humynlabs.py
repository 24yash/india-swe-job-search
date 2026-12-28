"""Read the public openings and descriptions embedded in Humyn Labs' careers page."""
import re
from urllib.parse import urlencode, urlsplit

from portals import cards, next_flight
from portals.sitemap import Robots


JOB_ID = re.compile(r'job_[0-9a-f]+')


def openings(body):
    stream = next_flight.payload(body)
    return next_flight.objects(stream, "initialJobs"), stream


def fetch(c, h):
    url = c["url"]
    parts = urlsplit(url)
    host = f"{parts.scheme}://{parts.netloc}"
    if not Robots.load(h.SESSION.get, host, h.UA["User-Agent"]).can_fetch(url):
        raise ValueError("Humyn Labs robots policy")
    page = cards.page_text(h, url)
    jobs, flight = openings(page)
    visible = {n.attrs["data-job-id"] for n in cards.select(cards.parse(page), "li[data-job-id]")}
    public = [job for job in jobs if job.get("status") == "open" and job.get("listing") == "public"]
    if len(public) != len(visible) or {job.get("id") for job in public} != visible:
        raise ValueError("Humyn Labs rendered job list did not match the embedded openings")
    failed = []
    for job in public:
        title, loc, job_id = job["title"], job["location"], job["id"]
        if not JOB_ID.fullmatch(job_id):
            raise ValueError("Humyn Labs posting has an invalid identifier")
        if not h.title_ok(title) or not h.in_india(loc):
            continue
        meta = {"employmentType": job.get("workType", "")}
        try:
            body = next_flight.text_value(job.get("description") or "", flight).strip()
            if not body:
                raise ValueError("Humyn Labs posting has no description")
        except ValueError as exc:
            h.detail_failed(failed, "Humyn Labs", exc)
            body = ""
            meta["detail"] = "unread"
        yield h.Job(c["name"], title, loc, f"{url}?{urlencode({'role': job_id})}",
                    h.parse_ts(job.get("publishedAt")), body,
                    remote=job.get("locationType", "").casefold() == "remote", meta=meta)
    h.raise_if_failed(failed)
