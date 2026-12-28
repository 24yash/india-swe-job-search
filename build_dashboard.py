"""Build the tracker and excluded jobs as standalone HTML pages.

Usage: python3 build_dashboard.py
Open dashboard.html in a browser. Status and comments are stored in the browser (localStorage),
keyed by job link, so rebuilding after a new crawl keeps them. Use Export/Import in the page to back them up.
"""
import csv
import json
import os
import re
from pathlib import Path

ROOT = Path(__file__).parent
OUT = ROOT / "output"


def write_atomic(path, text):
    """Temp file + rename: a crash or an overlapping crawl never leaves a half-written archive or page."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def latest(prefix):
    files = sorted(p for p in OUT.glob(f"{prefix}-*.csv") if re.fullmatch(rf"{prefix}-\d{{4}}-\d{{2}}-\d{{2}}\.csv", p.name))
    if not files:
        return [], ""
    with files[-1].open(newline="") as handle:
        return list(csv.DictReader(handle)), files[-1].stem[-10:]


def city(loc):
    l = loc.lower()
    for name, keys in (("Remote", ("remote",)), ("Bengaluru", ("bengaluru", "bangalore", "karnataka")),
                       ("Hyderabad", ("hyderabad", "telangana")), ("Pune", ("pune",)),
                       ("NCR", ("gurugram", "gurgaon", "noida", "delhi", "haryana")), ("Chennai", ("chennai", "tamil nadu")),
                       ("Mumbai", ("mumbai", "maharashtra"))):
        if any(k in l for k in keys):
            return name
    return "Other India"


def job(r, kind):
    return {"kind": kind, "url": r["url"], "company": r["company"], "type": r["type"], "title": r["title"],
            "location": r["location"], "city": city(r["location"]), "exp": r["exp_asked"], "expSnippet": r["exp_snippet"],
            "pay": r["pay"], "payConf": r["pay_conf"], "payLpa": float(r["pay_lpa"]) if r.get("pay_lpa") else None, "stack": r["stack"], "gaps": r["gaps"], "score": int(r["score"]),
            "posted": r["posted"], "source": r.get("source", ""), "reqs": int(r.get("reqs") or 1),
            "otherLinks": (r.get("other_links") or "").split(), "breakdown": r.get("breakdown", ""), "isNew": r.get("new") == "NEW",
            "expBand": r.get("exp_band", ""), "sweet": r.get("sweet_spot") == "yes",
            "family": r.get("role_family") or "core", "listed": r.get("listed_open", "")}


def live_postings(jobs):
    return [[j["company"], j["title"], j["location"], j["url"], *j["otherLinks"]]
            for j in jobs if j["inLatest"]]


def render_page(template, title, data):
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    return template.replace("__PAGE_TITLE__", title).replace("/*__DATA__*/null", payload)


def main(*, postings=None, exclude=None):
    import crawl
    from rejected_dashboard import build

    jobs, date = latest("jobs")
    leads, _ = latest("leads-unverified-pay")
    bank, _ = latest("company-bank")
    current = [job(r, "shortlist") for r in jobs] + [job(r, "lead") for r in leads]

    # Every role ever shown stays in the archive, so a role you marked Applied is still on the
    # dashboard after it closes or ages out of the crawl window (shown as "no longer listed").
    archive_file = OUT / "job-archive.json"
    archive = json.loads(archive_file.read_text()) if archive_file.exists() else {}
    for j in archive.values():
        j["inLatest"] = False
    for j in current:
        j |= {"inLatest": True, "firstSeen": archive.get(j["url"], {}).get("firstSeen", date), "lastSeen": date}
        archive[j["url"]] = j
    write_atomic(archive_file, json.dumps(archive, ensure_ascii=False))

    seen_file = OUT / "seen.json"
    seen = json.loads(seen_file.read_text()) if seen_file.exists() else {}
    if isinstance(seen, list):
        seen = dict.fromkeys(seen, "2026-11-05")
    active_urls = {url for j in current for url in [j["url"], *j["otherLinks"]]}
    excluded = build(OUT, date, active_urls, seen, city, postings, exclude)
    counts = {"shortlist": len(jobs), "lead": len(leads), "companies": len(bank),
              "excluded": sum(j["inLatest"] for j in excluded)}
    template = (ROOT / "dashboard_template.html").read_text()
    data = {"generated": date, "counts": counts}
    write_atomic(ROOT / "rejected.html", render_page(template, "Excluded jobs", data | {
        "page": "excluded", "jobs": excluded, "companies": [], "peerLiveJobs": live_postings(current),
        "fitMax": sum(weight for key, weight in crawl.WEIGHTS.items() if key != "pay"),
    }))
    write_atomic(ROOT / "dashboard.html", render_page(template, "Job Search Tracker", data | {
        "jobs": list(archive.values()), "companies": bank, "peerLiveJobs": live_postings(excluded),
    }))
    print(f"dashboard.html: {len(jobs)} shortlist, {len(leads)} leads, {len(archive) - len(current)} archived, "
          f"{len(bank)} companies (crawl {date})")


if __name__ == "__main__":
    import crawl  # run on its own: wait for any crawl that is rebuilding the outputs right now
    with crawl.output_lock():
        main()
