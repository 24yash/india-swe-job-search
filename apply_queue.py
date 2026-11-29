"""Queue and ledger for the /apply skill (see .claude/skills/apply/SKILL.md).

  python3 apply_queue.py build [--max-years 2] [--include-unstated] [--include-leads]
      Read the roles of the latest refresh (output/job-archive.json) and write output/apply-queue.json,
      easiest application system first, then by score.
  python3 apply_queue.py next [N] [--held]
      Print the next N (default 5) queued roles still to do. --held lists the roles waiting on the user instead.
  python3 apply_queue.py mark <url> <status> [note]
      Record a role in output/applications.json. Status: filled, submitted, needs_user, closed, skipped.
      The URL may be the queued link or a page under it (…/apply); anything else is refused.
  python3 apply_queue.py split <N>
      Write output/apply-slice-<i>.json for N parallel agents; one company's roles stay in one slice.

The queue, ledger and slices are private and git-ignored.
"""
import argparse
import datetime
import fcntl
import json
import os
import re
import sys
from pathlib import Path
from urllib.parse import urlparse

HERE = Path(__file__).parent
OUT = HERE / "output"
QUEUE, LEDGER = OUT / "apply-queue.json", OUT / "applications.json"
STATUSES = ("filled", "submitted", "needs_user", "closed", "skipped")

# How much of the application an agent can do alone, easiest first. A host matches a domain when it is
# that domain or a subdomain of it, so pineapple.com is not apple.com.
GROUPS = [
    ("simple", ["greenhouse.io", "lever.co", "ashbyhq.com", "smartrecruiters.com", "workable.com", "zohorecruit.com",
                "zohorecruit.in", "kula.ai", "recruitee.com", "bamboohr.com"]),                 # one page, no login
    ("user_captcha", ["keka.com", "freshteam.com"]),                                           # no login, but a CAPTCHA
    ("one_account", ["amazon.jobs", "jobs.apple.com", "www.google.com", "careers.google.com",
                     "careers.microsoft.com"]),                                               # one sign-in, many roles
    ("account_per_company", ["myworkdayjobs.com", "myworkdaysite.com", "oraclecloud.com", "eightfold.ai", "icims.com",
                             "successfactors.com", "hr.cloud.sap", "csod.com", "taleo.net"]),
    ("linkedin", ["linkedin.com"]),                                                            # follow through to the company's form
]
ORDER = ["simple", "user_captcha", "one_account", "account_per_company", "own_site", "linkedin"]


def group_of(url):
    host = urlparse(url).netloc.lower()
    for group, domains in GROUPS:
        for d in domains:
            if host == d or host.endswith("." + d):
                return group, d
    return "own_site", host


def band_years(band):
    """'0–1 yrs' -> 1, '2 yrs' -> 2, 'not stated' -> None."""
    nums = re.findall(r"\d+", band or "")
    return int(nums[-1]) if nums else None


def build_queue(jobs, max_years=2, include_unstated=False, include_leads=False):
    queue = []
    for j in jobs:
        if not j.get("inLatest") or (j.get("kind") != "shortlist" and not include_leads):
            continue
        years = band_years(j.get("expBand"))
        if (years is None and not include_unstated) or (years is not None and years > max_years):
            continue
        group, system = group_of(j["url"])
        queue.append({"url": j["url"], "company": j["company"], "title": j["title"], "city": j.get("city", ""),
                      "exp": j.get("exp", ""), "score": j.get("score", 0), "group": group, "system": system,
                      "otherLinks": j.get("otherLinks", [])})
    queue.sort(key=lambda q: (ORDER.index(q["group"]), -q["score"]))
    return queue


def split(items, n):
    """N slices of near-equal size, keeping each company's roles together (some companies cap applications)."""
    slices, by_company = [[] for _ in range(n)], {}
    for q in items:
        by_company.setdefault(q["company"], []).append(q)
    for roles in sorted(by_company.values(), key=len, reverse=True):
        min(slices, key=len).extend(roles)
    return slices


def read(path):
    return json.loads(path.read_text()) if path.exists() else []


def write(path, data):
    tmp = path.with_name("." + path.name + ".tmp")   # a crash mid-write must not lose the ledger
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False))
    os.replace(tmp, path)


def pending(held=False):
    status = {e["url"]: e["status"] for e in read(LEDGER)}
    if held:
        return [q for q in read(QUEUE) if status.get(q["url"]) in ("filled", "needs_user")]
    return [q for q in read(QUEUE) if status.get(q["url"]) not in STATUSES]


def queued_role(url, queue):
    """The queued role this URL belongs to: the link itself or a page under it (…/apply, …/application)."""
    clean = url.split("?")[0].rstrip("/")
    matches = [q for q in queue if q["url"] == url or clean == q["url"].split("?")[0].rstrip("/")
               or clean.startswith(q["url"].split("?")[0].rstrip("/") + "/")]
    return max(matches, key=lambda q: len(q["url"])) if matches else None


def mark(url, status, note=""):
    if status not in STATUSES:
        sys.exit(f"status must be one of {', '.join(STATUSES)}")
    OUT.mkdir(exist_ok=True)
    with open(OUT / ".applications.lock", "w") as lock:   # parallel agents share the ledger
        fcntl.flock(lock, fcntl.LOCK_EX)
        job = queued_role(url, read(QUEUE))
        if not job:
            sys.exit(f"not in the queue: {url}\nUse the role's link exactly as `next` printed it.")
        ledger = [e for e in read(LEDGER) if e["url"] != job["url"]]
        ledger.append({"url": job["url"], "company": job["company"], "title": job["title"], "status": status,
                       "date": datetime.date.today().isoformat(), "note": note})
        write(LEDGER, ledger)
    return job


def latest_jobs():
    archive = OUT / "job-archive.json"
    if not archive.exists():
        sys.exit("output/job-archive.json not found: run ./refresh.sh first")
    data = json.loads(archive.read_text())
    return list(data.values()) if isinstance(data, dict) else data


def main(argv):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", allow_abbrev=False)
    b.add_argument("--max-years", type=int, default=2)
    b.add_argument("--include-unstated", action="store_true")
    b.add_argument("--include-leads", action="store_true")
    n = sub.add_parser("next", allow_abbrev=False)
    n.add_argument("count", type=int, nargs="?", default=5)
    n.add_argument("--held", action="store_true")
    m = sub.add_parser("mark")
    m.add_argument("url")
    m.add_argument("status", choices=STATUSES)
    m.add_argument("note", nargs="*")
    s = sub.add_parser("split")
    s.add_argument("slices", type=int, choices=range(1, 9))
    args = ap.parse_args(argv)

    if args.cmd == "build":
        queue = build_queue(latest_jobs(), args.max_years, args.include_unstated, args.include_leads)
        OUT.mkdir(exist_ok=True)
        write(QUEUE, queue)
        counts = {g: sum(q["group"] == g for q in queue) for g in ORDER}
        print(f"{len(queue)} roles queued:", ", ".join(f"{g} {c}" for g, c in counts.items()))
    elif args.cmd == "mark":
        job = mark(args.url, args.status, " ".join(args.note))
        print(f"{args.status}: {job['company']} | {job['title']}")
    elif args.cmd == "split":
        for old in OUT.glob("apply-slice-*.json"):   # a smaller split must not leave old slices behind
            old.unlink()
        for i, part in enumerate(split(pending(), args.slices), 1):
            write(OUT / f"apply-slice-{i}.json", part)
            print(f"slice {i}: {len(part)} roles")
    else:
        for q in pending(args.held)[:args.count]:
            print(q["group"], q["system"], q["score"], q["company"], "|", q["title"], "|", q["url"])


if __name__ == "__main__":
    main(sys.argv[1:])
