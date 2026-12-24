"""Run python3 discover_yc.py [--limit 20] to review new employers in YC's India directory.

Reads at most --limit company pages, prioritizing unseen and then least recently checked
companies. Re-run for the next batch. output/yc-openings.csv is a title-level review list.
Check visa, description and freshness before applying. This does not modify the dashboard or tiers.
"""
import argparse
import html
import json
import re
import time

import crawl
from portals.sitemap import Robots

HOST = "https://www.ycombinator.com"
DIRECTORY = "/companies/location/india"
COLUMNS = ("company", "batch", "title", "location", "experience", "pay", "salary",
           "eligibility", "visa", "age_at_check", "checked", "url")
JOB_FIELDS = ("type", "role", "title", "url", "location", "minExperience", "salaryRange", "visa", "createdAt")
INR_RANGE = re.compile(r"₹(\d+(?:\.\d+)?)([KM])\s*[-–]\s*₹(\d+(?:\.\d+)?)([KM]) INR")


def props(page):
    match = re.search(r'\bdata-page="([^"]+)"', page)
    if not match:
        raise ValueError("Missing YC page data")
    value = json.loads(html.unescape(match[1]))
    if not isinstance(value, dict) or not isinstance(value.get("props"), dict):
        raise ValueError("Unexpected YC page data")
    return value["props"]


def startups(fetch, known):
    number = 1
    while True:
        data = props(fetch(DIRECTORY if number == 1 else f"{DIRECTORY}?page={number}"))
        if (data["locationSlug"] != "india" or data["currentPage"] != number
                or not number <= data["totalPages"] <= 50 or not data["companies"]):
            raise ValueError(f"Unexpected YC directory page {number}")
        for company in data["companies"]:
            name, slug = company["name"], company["slug"]
            if company["ycdc_status"] != "Active" or not re.fullmatch("[a-z0-9-]+", slug):
                continue
            key = crawl.norm(name)
            if key and not crawl.is_excluded_company(name) and not any(crawl.same_or_alias(key, k) for k in known):
                yield slug, name, company["batch_name"]
        if number == data["totalPages"]:
            break
        number += 1


def minimum_years(job):
    match = re.match(r"\d+", (job.get("minExperience") or "").strip())
    return int(match[0]) if match else None


def screen(slug, job):
    if job["type"] != "Full-time" or job["role"] != "eng" or not crawl.title_ok(job["title"]):
        return None
    if not re.fullmatch(rf"/companies/{re.escape(slug)}/jobs/[\w-]+", job["url"]):
        return None
    loc = job["location"]
    if not crawl.in_india(loc) and not re.search(r"(?:^| / )(?:IN|Remote \(IN\))(?: / |$)", loc):
        return None
    experience = job.get("minExperience") or ""
    years = minimum_years(job)
    if years is not None and years > crawl.PROFILE["max_min_years"]:
        return None
    salary = job.get("salaryRange") or ""
    pay = "Unverified"
    match = INR_RANGE.fullmatch(salary)
    if match:
        scale = {"K": 0.01, "M": 10}
        low = float(match[1]) * scale[match[2]]
        high = float(match[3]) * scale[match[4]]
        if 0 < low <= high:
            if high < crawl.PROFILE["min_pay_lpa"]:
                return None
            pay = "Overlap" if low < crawl.PROFILE["min_pay_lpa"] else "Posted"
    visa = job.get("visa") or ""
    eligibility = "Check US authorization" if visa == "US citizen/visa only" else "Review description"
    return dict(title=job["title"], location=loc, experience=experience, pay=pay, salary=salary,
                eligibility=eligibility, visa=visa, age_at_check=job.get("createdAt", ""), url=HOST + job["url"])


def csv_value(value):
    text = str(value or "")
    return "'" + text if text.lstrip().startswith(("=", "+", "-", "@")) else text


def discover(fetch, out, known, limit, checkpoint=False):
    cache = out / "yc-discovery.json"
    previous = json.loads(cache.read_text()) if cache.exists() else {}
    companies = {}
    for slug, name, batch in startups(fetch, known):
        old = previous.get(slug, {})
        companies[slug] = dict(company=name, batch=batch, checked=old.get("checked", ""), jobs=old.get("jobs", []))

    def priority(slug):
        item = companies[slug]
        year = re.search(r"\d{4}$", item["batch"] or "")
        return item["checked"], -int(year[0]) if year else 0, slug

    pending = [s for s in sorted(companies, key=priority) if companies[s]["checked"] != crawl.TODAY]
    for slug in pending[:limit]:
        data = props(fetch(f"/companies/{slug}/jobs"))
        if data["company"]["slug"] != slug or not isinstance(data["jobPostings"], list):
            raise ValueError(f"Unexpected hiring page for {slug}")
        # Cache only the fields needed to reapply the current profile on the next run.
        jobs = []
        for job in data["jobPostings"]:
            if not all(isinstance(job.get(k), str) and job[k] for k in ("title", "url", "type")):
                raise ValueError(f"Malformed job for {slug}")
            jobs.append({k: job.get(k) or "" for k in JOB_FIELDS})
        companies[slug].update(checked=crawl.TODAY, jobs=jobs)
        if checkpoint:
            crawl.write_atomic(cache, json.dumps(companies, ensure_ascii=False))
            print(f"YC {slug} • {len(jobs)} postings", flush=True)

    rows = {}
    cutoff = crawl.days_ago(crawl.PROFILE["max_age_days"])
    for slug, company in companies.items():
        if not cutoff <= company["checked"] <= crawl.TODAY:
            continue
        for job in company["jobs"]:
            result = screen(slug, job)
            if result:
                row = {k: company[k] for k in ("company", "batch", "checked")} | result
                rows[result["url"]] = {k: csv_value(v) for k, v in row.items()}
    out.mkdir(exist_ok=True, parents=True)
    crawl.write_atomic(cache, json.dumps(companies, ensure_ascii=False, indent=1))
    crawl.write_atomic(out / "yc-openings.csv", crawl.csv_text(COLUMNS, rows.values()))
    print(f"{len(companies)} employers, {len(pending[:limit])} checked this run, {len(rows)} roles for review")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--limit", type=int, default=20, help="maximum company pages per run")
    args = parser.parse_args()
    if args.limit < 1:
        parser.error("--limit must be positive")
    robots = Robots.load(crawl.SESSION.get, HOST, crawl.UA["User-Agent"])

    def fetch(path):
        url = HOST + path
        if not robots.can_fetch(url):
            raise ValueError(f"Disallowed by robots.txt: {path}")
        time.sleep(1.5)
        response = crawl.SESSION.get(url, timeout=20, allow_redirects=False)
        response.raise_for_status()
        if response.status_code != 200:
            raise ValueError(f"Unexpected HTTP {response.status_code} for {path}")
        return response.text

    boards = crawl.company_sources()
    known = {crawl.norm(c["name"]) for c in boards + crawl.TIERS["known"]}
    discover(fetch, crawl.OUT, known, args.limit)


if __name__ == "__main__":
    main()
