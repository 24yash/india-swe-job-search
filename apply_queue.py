"""Queue and ledger for the /apply skill (see .claude/skills/apply/SKILL.md).

  python3 apply_queue.py build [--max-years 2] [--include-unstated] [--include-leads]
      Read the roles in dashboard.html and write output/apply-queue.json, easiest application system first, then by score.
  python3 apply_queue.py next [N]
      Print the next N (default 5) queued roles that are not in the ledger yet.
  python3 apply_queue.py mark <url> <status> [note]
      Record a role in output/applications.json. Status: filled, submitted, needs_user, closed, skipped.
  python3 apply_queue.py split <N>
      Write output/apply-slice-<i>.json for N parallel agents; one company's roles stay in one slice.

Both output files are private and git-ignored.
"""
import datetime
import fcntl
import json
import re
import sys
from pathlib import Path
from urllib.parse import urlparse

HERE = Path(__file__).parent
OUT = HERE / "output"
QUEUE, LEDGER = OUT / "apply-queue.json", OUT / "applications.json"
STATUSES = ("filled", "submitted", "needs_user", "closed", "skipped")

# How much of the application an agent can do alone, easiest first. Matched against the apply link's host.
GROUPS = [
    ("simple", ["greenhouse", "lever.co", "ashbyhq", "smartrecruiters", "workable", "zohorecruit", "kula.ai", "recruitee",
                "bamboohr"]),                                                            # one page, no login
    ("user_captcha", ["keka", "freshteam"]),                                             # no login, but the user must pass a CAPTCHA
    ("one_account", ["amazon.jobs", "apple.com", "google.com", "microsoft"]),            # one sign-in covers every role
    ("account_per_company", ["myworkdayjobs", "oraclecloud", "eightfold", "icims", "successfactors", "csod.com", "taleo"]),
    ("linkedin", ["linkedin"]),                                                          # follow through to the company's form
]
ORDER = ["simple", "user_captcha", "one_account", "account_per_company", "own_site", "linkedin"]


def group_of(url):
    host = urlparse(url).netloc.lower()
    for group, keys in GROUPS:
        for k in keys:
            if k in host:
                return group, k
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
        if years is None and not include_unstated or years is not None and years > max_years:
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
    for roles in by_company.values():
        min(slices, key=len).extend(roles)
    return slices


def read(path):
    return json.loads(path.read_text()) if path.exists() else []


def write(path, data):
    path.write_text(json.dumps(data, indent=1, ensure_ascii=False))


def pending():
    done = {e["url"] for e in read(LEDGER)}
    return [q for q in read(QUEUE) if q["url"] not in done]


def mark(url, status, note=""):
    if status not in STATUSES:
        sys.exit(f"status must be one of {', '.join(STATUSES)}")
    with open(OUT / ".applications.lock", "w") as lock:   # parallel agents share the ledger
        fcntl.flock(lock, fcntl.LOCK_EX)
        job = next((q for q in read(QUEUE) if q["url"] == url), {})
        ledger = [e for e in read(LEDGER) if e["url"] != url]
        ledger.append({"url": url, "company": job.get("company"), "title": job.get("title"), "status": status,
                       "date": datetime.date.today().isoformat(), "note": note})
        write(LEDGER, ledger)


def main(argv):
    cmd = argv[0] if argv else "next"
    if cmd == "build":
        html = (HERE / "dashboard.html").read_text()
        data = json.loads(re.search(r"const DATA\s*=\s*(\{.*?\});\s*\n", html, re.S).group(1))
        max_years = int(argv[argv.index("--max-years") + 1]) if "--max-years" in argv else 2
        queue = build_queue(data["jobs"], max_years, "--include-unstated" in argv, "--include-leads" in argv)
        write(QUEUE, queue)
        counts = {g: sum(q["group"] == g for q in queue) for g in ORDER}
        print(f"{len(queue)} roles queued:", ", ".join(f"{g} {n}" for g, n in counts.items()))
    elif cmd == "mark":
        mark(argv[1], argv[2], " ".join(argv[3:]))
    elif cmd == "split":
        for i, s in enumerate(split(pending(), int(argv[1])), 1):
            write(OUT / f"apply-slice-{i}.json", s)
            print(f"slice {i}: {len(s)} roles")
    elif cmd == "next":
        for q in pending()[:int(argv[1]) if len(argv) > 1 else 5]:
            print(q["group"], q["system"], q["score"], q["company"], "|", q["title"], "|", q["url"])
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main(sys.argv[1:])
