"""Build rejected dashboard rows from audited CSVs and available posting data."""

import csv
import json
import re
from urllib.parse import urlsplit


AUDIT_NAME = re.compile(r"rejected(?:-titles)?-(\d{4}-\d{2}-\d{2})\.csv")
REASON_LABELS = {
    "pay": "Pay below floor",
    "experience": "Experience or seniority",
    "title": "Title or role fit",
    "other": "Other exclusion",
}


def reason_group(reason):
    if reason.startswith(("pay below bar", "posted pay")):
        return "pay"
    if re.match(r"\d+\+ yrs asked|title level", reason):
        return "experience"
    if reason.startswith(("title", "read by hand")) or "development track" in reason:
        return "title"
    return "other"


def audit_rows(output, date):
    for path in sorted(output.glob("rejected-*.csv"), key=lambda path: path.stem[-10:]):
        match = AUDIT_NAME.fullmatch(path.name)
        if not match or match[1] > date:
            continue
        with path.open(newline="") as handle:
            for row in csv.DictReader(handle):
                try:
                    url = urlsplit(row["url"])
                except ValueError:
                    continue
                if url.scheme in ("http", "https") and url.netloc:
                    yield match[1], row


def posting_rows(output, urls):
    import crawl

    postings = {}
    for path in (output / "raw").glob("*.json"):
        payload = json.loads(path.read_text())
        for entry in payload.get("jobs", []):
            url = entry["url"]
            if url in urls and (url not in postings or len(entry.get("text") or "") > len(postings[url].text or "")):
                postings[url] = crawl.Job(**(entry | {"posted": crawl.parse_ts(entry["posted"])}))
    return postings


def dashboard_row(row, posting, company, city):
    import crawl

    url = row["url"]
    reason = row.get("reason") or "Title or role family outside the profile"
    group = reason_group(reason)
    text = (posting.text or "") if posting else ""
    meta = posting.meta if posting else {}
    source = meta.get("source") or urlsplit(url).netloc
    posted = posting.posted if posting else None
    asked, snippet = crawl.experience_requirements(posting)[1:] if posting else (None, "")
    if match := re.match(r"(\d+)\+ yrs asked", reason):
        minimum = int(match[1])
        if asked is None or minimum > asked:
            asked = minimum

    stack, hits, gaps = crawl.stack_score(text)
    parts = {}
    if posting and group in ("pay", "experience"):
        parts = crawl.score_parts(
            stack, crawl.level_score(row["title"], asked), 0, company.get("quality", 8),
            crawl.fresh_score(posted, own_link="linkedin" not in source.lower()),
        )
        parts.pop("pay")

    pay_conf, pay, pay_display = "Unverified", "No posted pay captured", ""
    pay_high, pay_low = (crawl.posted_pay(posting.pay_posted) if posting and posting.pay_posted
                         else crawl.posted_pay(text, free_text=True))
    if pay_high is not None:
        pay_conf = "Posted"
        pay_display = f"{pay_low:g}–{pay_high:g}" if pay_low else f"≥{pay_high:g}"
        pay = f"{pay_display} LPA (employer listing)"
    elif match := re.fullmatch(r"posted pay (\d+) LPA below bar", reason):
        pay_conf, pay, pay_high = "Posted", reason, float(match[1])
        pay_display = f"≤{match[1]}"
    elif group == "pay":
        pay_conf, pay = "Benchmark", reason
    elif company.get("pay_note"):
        pay_conf, pay = "Benchmark", company["pay_note"]

    employer = row["company"]
    if "<" in employer or len(employer) > 120:
        employer = "Company name unavailable"
    location = row["location"]
    return {
        "kind": "excluded", "url": url, "company": employer, "title": row["title"],
        "type": company.get("type", ""), "location": location, "city": city(location),
        "exp": "not stated" if asked is None else f"{asked}+ yrs", "expSnippet": snippet,
        "pay": pay, "payConf": pay_conf, "payLpa": pay_low or pay_high, "payDisplay": pay_display,
        "stack": ", ".join(hits), "gaps": ", ".join(gaps), "source": source,
        "score": round(sum(parts.values())) if parts else None,
        "breakdown": ", ".join(f"{key} {value:.0f}/{crawl.WEIGHTS[key]}" for key, value in parts.items()),
        "posted": posted.date().isoformat() if posted else "unknown",
        "listed": meta.get("liveness", ""), "otherLinks": [], "reqs": 1,
        "sweet": asked is not None and asked <= 1 and group == "pay" and not crawl.stretch_title(row["title"]),
        "reason": reason, "reasonGroup": group, "reasonLabel": REASON_LABELS[group],
    }


def build(output, date, active_urls, first_seen, city, postings=None, exclude=None):
    import crawl

    latest, first = {}, {}
    for day, row in audit_rows(output, date):
        url = row["url"]
        if url in active_urls or (exclude and any(exclude(value) for value in row.values())):
            continue
        cache_day = first_seen.get(url, day)
        first.setdefault(url, min(day, cache_day))
        latest[url] = (day, row)

    if postings is None:
        postings = posting_rows(output, {url for url, (day, _) in latest.items() if day == date})
    companies = {crawl.norm(entry["name"]): entry for entry in crawl.TIERS["known"]}
    result = []
    for url, (day, row) in latest.items():
        company = companies.get(crawl.norm(row["company"]), {})
        j = dashboard_row(row, postings.get(url), company, city)
        if exclude and any(exclude(value) for value in j.values() if isinstance(value, str)):
            continue
        result.append(j | {
            "inLatest": day == date, "isNew": first[url] == date, "lastSeen": day,
        })
    return result
