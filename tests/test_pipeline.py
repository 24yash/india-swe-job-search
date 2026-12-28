"""Tests for the local crawler changes. Runs against fixtures in a temp folder; never touches real data.

Usage: python3 test_changes.py <path to job-search folder>
"""
import csv
import json
import shutil
import sys
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path

SRC = Path(sys.argv[1]).resolve()
sys.path.insert(0, str(SRC))
import requests  # noqa: E402

import build_dashboard  # noqa: E402
import crawl  # noqa: E402
import discover_ats  # noqa: E402
import report  # noqa: E402

failures = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        failures.append(name)


# ---------------------------------------------------------------- title_key / on_own_board
check("title_key normalises punctuation/case", crawl.title_key("Software Engineer - II (Backend)") == "software engineer ii backend")
boards = {"amazon": {"software development engineer ii"}, "arc": {"software engineer"}, "acme": {"backend engineer"}}
check("exact company + title -> duplicate", crawl.on_own_board(boards, "Amazon", title="Software Development Engineer II"))
check("alias by prefix -> duplicate", crawl.on_own_board(boards, "Amazon Web Services (AWS)", title="Software Development Engineer II"))
check("same company, different title -> kept", not crawl.on_own_board(boards, "Amazon", title="Software Development Engineer I"))
check("short board names never prefix-match (Arc vs Arcesium)", not crawl.on_own_board(boards, "Arcesium", title="Software Engineer"))
check("short prefix doesn't merge different companies (CRED vs Credgenics)", not crawl.same_or_alias(crawl.norm("Credgenics"), crawl.norm("CRED")))
check("real aliases still merge (AWS -> Amazon, DeepMind -> Google)", crawl.same_or_alias(crawl.norm("Amazon Web Services (AWS)"), "amazon") and crawl.same_or_alias(crawl.norm("Google DeepMind"), "google"))
for a, b in (("Optiv", "Optiver"), ("Intuitive", "Intuit"), ("Informatica", "Infor"), ("DigitalOcean", "digit"),
             ("Simple Logic IT Private Limited", "Simpl"), ("Simplilearn", "Simpl"), ("Trellix", "Trell"), ("AgileEngine", "Agile Solutions")):
    check(f"a prefix that splits a word is another company ({a} vs {b})",
          not crawl.same_or_alias(crawl.norm(a), crawl.norm(b)) and not crawl.same_or_alias(crawl.norm(b), crawl.norm(a)))
for a, b in (("Amazon Music", "Amazon"), ("Tesco Bengaluru", "Tesco"), ("Societe Generale Global Solution Centre", "Societe Generale"),
             ("JPMorgan Chase & Co.", "JPMorganChase"), ("Disney+ Hotstar", "Disney"), ("Walmart Global Tech India", "Walmart")):
    check(f"leading words still merge ({a} -> {b})", crawl.same_or_alias(crawl.norm(a), crawl.norm(b)))
check("any of several names may match", crawl.on_own_board(boards, "Unknown Co", "ACME", title="Backend Engineer"))

# ---------------------------------------------------------------- greenhouse: list then detail, failures skipped
gh_list = {"jobs": [
    {"id": 1, "title": "Software Engineer II", "location": {"name": "Bengaluru, India"}, "absolute_url": "u1", "first_published": "2026-11-01T00:00:00Z"},
    {"id": 2, "title": "Senior Software Engineer", "location": {"name": "Bengaluru, India"}, "absolute_url": "u2"},
    {"id": 3, "title": "Software Engineer", "location": {"name": "San Francisco"}, "absolute_url": "u3"},
    {"id": 4, "title": "Backend Engineer", "location": {"name": "Pune, India"}, "absolute_url": "u4"},
    {"id": 5, "title": "Software Engineer", "location": {"name": "Hyderabad"}, "absolute_url": "u5"},
]}
calls = []


def fake_get(url, **kw):
    calls.append(url)
    if url.endswith("/jobs"):
        return gh_list
    if url.endswith("/4"):
        gone = requests.Response()
        gone.status_code = 404
        raise requests.HTTPError("404 closed", response=gone)
    return {"content": "&lt;p&gt;2+ years of experience in Java&lt;/p&gt;"}


orig_get = crawl.get
crawl.get = fake_get
try:
    jobs = list(crawl.greenhouse({"name": "Acme", "slug": "acme"}))
except Exception as e:  # noqa: BLE001
    jobs = []
    check("greenhouse does not crash on a failed detail", False, repr(e))
crawl.get = orig_get
check("greenhouse keeps only India + fitting titles", [j.url for j in jobs] == ["u1", "u5"], [j.url for j in jobs])
check("greenhouse skips a failed detail without aborting", "u5" in [j.url for j in jobs])
check("greenhouse fetches descriptions only for matches", len([c for c in calls if not c.endswith("/jobs")]) == 3, calls)
check("greenhouse description parsed", bool(jobs) and "2+ years" in jobs[0].text)
check("greenhouse posted date from list", bool(jobs) and jobs[0].posted and jobs[0].posted.year == 2026)


def throttled_get(url, **kw):  # a detail call that fails for another reason (dropped connection, 5xx): the posting is open
    if url.endswith("/5"):
        raise requests.ConnectionError("reset")
    return fake_get(url, **kw)


crawl.get, got, gerr = throttled_get, [], None
try:  # read the way crawl() does: keep what was yielded before the reader raised
    for j in crawl.greenhouse({"name": "Acme", "slug": "acme"}):
        got.append(j)
except Exception as e:  # noqa: BLE001
    gerr = e
crawl.get = orig_get
check("greenhouse: a failed (non-404) detail keeps the posting from the list", [j.url for j in got] == ["u1", "u5"] and got[1].meta.get("detail") == "unread", [j.url for j in got])
check("greenhouse: a failed detail marks the read as failed (so the last good read is carried)", "detail call failed" in str(gerr), repr(gerr))

# ---------------------------------------------------------------- workday: parallel details, order kept, failures skipped
TEAMS = "ABCDEFGH"
posts = [{"title": f"Software Engineer - Team {TEAMS[i]}", "externalPath": f"/job/{i}", "locationsText": "Bangalore, India", "postedOn": "Posted 2 Days Ago"} for i in range(8)]
posts.append({"title": "Software Engineer X", "externalPath": "/job/x", "locationsText": "Austin, TX"})


def wd_post(url, body, **kw):
    return {"jobPostings": posts if body["offset"] == 0 else [], "total": len(posts)}


def wd_get(url, **kw):
    if url.endswith("/job/3"):
        raise requests.ConnectionError("reset")
    i = url.rsplit("/", 1)[1]
    return {"jobPostingInfo": {"title": f"Software Engineer - Team {TEAMS[int(i)]}", "location": "Bangalore", "jobDescription": "1+ years"}}


orig_post = crawl.post
crawl.post, crawl.get = wd_post, wd_get
check("workday fixture titles all pass the title filter", all(crawl.title_ok(p["title"]) for p in posts[:8]))
wjobs, werr = [], None
try:  # crawl() keeps what a reader yielded before it raised: read the same way
    for wj in crawl.workday({"name": "Acme", "tenant": "acme", "wd": "wd1", "site": "ext"}):
        wjobs.append(wj)
except Exception as e:  # noqa: BLE001
    werr = e
crawl.post, crawl.get = orig_post, orig_get
titles = [j.title for j in wjobs]
check("workday: a failed detail call marks the read as failed (not a clean, emptier board)", "detail call failed" in str(werr), repr(werr))
check("workday: failed detail kept from the list data, rest read", len(wjobs) == 8 and next(j for j in wjobs if j.title.endswith("Team D")).text == "", titles)
check("workday: foreign single-location roles not fetched", "Software Engineer X" not in titles)
check("workday: order preserved", titles == [f"Software Engineer - Team {TEAMS[i]}" for i in range(8)], titles)

# ---------------------------------------------------------------- discover_ats helpers
check("same_company: empty after suffix strip -> needs review", discover_ats.same_company("Labs Inc", "Labs") is None)
check("same_company: true match", discover_ats.same_company("Squarepoint Capital", "Squarepoint Capital") is True)
check("same_company: different company rejected", discover_ats.same_company("Plum", "Applied Intuition") is False)
check("same_company: no board name -> needs review", discover_ats.same_company("Ema", None) is None)
check("slug variants", "urbancompany" in discover_ats.slug_variants("Urban Company") and "urban-company" in discover_ats.slug_variants("Urban Company"))
check("only platforms crawl.py can read are marked addable", discover_ats.CRAWLED <= set(crawl.FETCHERS) and "workable" not in discover_ats.CRAWLED)

# ---------------------------------------------------------------- concurrency: readers vs atomic table swaps
holder = {"titles": {f"co{i}": {"software engineer"} for i in range(300)}}
errors = []
stop = threading.Event()


def reader():
    try:
        while not stop.is_set():
            crawl.on_own_board(holder["titles"], "co150", title="Software Engineer")
    except Exception as e:  # noqa: BLE001
        errors.append(repr(e))


def writer():
    for i in range(2000):
        holder["titles"] = {f"co{k}": {"software engineer"} for k in range(300)}  # what evaluate_all does
    stop.set()


threads = [threading.Thread(target=reader) for _ in range(3)] + [threading.Thread(target=writer)]
[t.start() for t in threads]
[t.join() for t in threads]
check("no race between LinkedIn readers and table swaps", not errors, errors[:1])

# ---------------------------------------------------------------- evaluate_all: dedupe with fresh board titles (isolated folder)
tmp = Path(tempfile.mkdtemp())
(tmp / "output").mkdir()
shutil.copy(SRC / "dashboard_template.html", tmp / "dashboard_template.html")
crawl.OUT, crawl.RAW = tmp / "output", tmp / "output" / "raw"
report.OUT = tmp / "output"
build_dashboard.ROOT, build_dashboard.OUT = tmp, tmp / "output"
crawl.TIERS = {"known": [{"name": "Acme", "type": "Product", "quality": 12, "pay": "likely", "pay_note": "Levels.fyi India SE1 25 LPA"},
                         {"name": "Amazon", "type": "Big tech", "quality": 14, "pay": "likely", "pay_note": "Levels.fyi India L4 29.7 LPA"}],
               "services_and_staffing": ["Staffing Co"]}
now = datetime.now(timezone.utc)
mk = lambda co, t, u: crawl.Job(co, t, "Bengaluru, India", u, now, "2+ years of experience in Java, Spring, Kubernetes")  # noqa: E731
companies = [{"name": "Acme", "ats": "greenhouse", "slug": "acme", "type": "Product", "quality": 12, "pay": "likely",
              "pay_note": "Levels.fyi India SE1 25 LPA"},
             {"name": "Amazon", "ats": "amazon", "type": "Big tech", "quality": 14, "pay": "likely", "pay_note": "Levels.fyi India L4 29.7 LPA"},
             {"name": "LinkedIn search", "ats": "linkedin", "type": "aggregator", "quality": 0, "pay": "unclear", "pay_note": ""}]
crawl.save_raw("Acme", [mk("Acme", "Software Engineer II", "acme-board-1")])
crawl.save_raw("Amazon", [mk("Amazon", "Software Development Engineer II", "amzn-1")])
# stale context: built before the boards had these titles (the bug being fixed)
ctx = {"companies": companies, "direct": {"acme", "amazon"}, "boards": {"titles": {}}, "sweep": [],
       "lookup": {crawl.norm(c["name"]): c for c in crawl.TIERS["known"] + companies}, "sweep_state": {}, "max_age": 30}
crawl.save_raw("LinkedIn search", [
    mk("Acme", "Software Engineer II", "li-dup"),                                   # on Acme's board -> drop
    mk("Acme", "Backend Engineer", "li-keep"),                                      # not on board -> keep
    mk("Amazon Web Services (AWS)", "Software Development Engineer II", "li-alias"),  # alias dup -> drop
    mk("Staffing Co", "Software Engineer II", "li-staff"),                          # excluded firm -> drop
])
build_dashboard.main = lambda **kwargs: None  # page building is covered in the end-to-end test
crawl.evaluate_all(ctx, quiet=True)
rows = list(csv.DictReader(open(tmp / "output" / f"jobs-{crawl.TODAY}.csv"))) + \
       list(csv.DictReader(open(tmp / "output" / f"leads-unverified-pay-{crawl.TODAY}.csv")))
urls = {r["url"] for r in rows} | {u for r in rows for u in (r.get("other_links") or "").split()}  # grouped duplicates too
check("evaluate: stale context refreshed from today's boards", "li-dup" not in urls, sorted(urls))
check("evaluate: LinkedIn role missing from the board is kept", "li-keep" in urls, sorted(urls))
check("evaluate: alias duplicate dropped", "li-alias" not in urls, sorted(urls))
check("evaluate: staffing firm dropped", "li-staff" not in urls)
check("evaluate: board roles present", {"acme-board-1", "amzn-1"} <= urls, sorted(urls))
check("evaluate: shared holder updated for LinkedIn readers", "acme" in ctx["boards"]["titles"])

# ---------------------------------------------------------------- evaluate_all: grouping, fullest copy, aliases, NEW (30 Nov 2026 review)
long = lambda words, yrs: (f"{yrs}+ years of experience in Java, Spring, Kubernetes. " + words + " ") + "We build payment services in Java. " * 30  # noqa: E731
mkt = lambda co, t, u, text: crawl.Job(co, t, "Bengaluru, India", u, now, text, meta={"source": "LinkedIn (aggregator)"} if u.startswith("li-") else {})  # noqa: E731
crawl.TIERS = {"known": [{"name": "Acme", "type": "Product", "quality": 12, "pay": "likely", "pay_note": "Levels.fyi India SE1 25 LPA"},
                         {"name": "Acme Renamed", "type": "Product", "quality": 12, "pay": "likely", "pay_note": "x", "alias_of": "Acme"},
                         {"name": "Other Co", "type": "Product", "quality": 12, "pay": "likely", "pay_note": "Levels.fyi India SE1 25 LPA"}],
               "services_and_staffing": []}
companies = [companies[0],
             {"name": "LinkedIn search", "ats": "linkedin", "type": "aggregator", "quality": 0, "pay": "unclear", "pay_note": ""},
             {"name": "LinkedIn company sweep", "ats": "linkedin", "type": "aggregator", "quality": 0, "pay": "unclear", "pay_note": ""}]
crawl.save_raw("Acme", [mkt("Acme", "Software Engineer", "g-1", long("Team Alpha.", 1)),      # same title and place, three different jobs …
                        mkt("Acme", "Software Engineer", "g-2", long("Team Beta.", 2)),
                        mkt("Acme", "Software Engineer", "g-3", long("Team Beta.", 2)),       # … and one true repost of g-2
                        mkt("Acme", "Platform Developer", "g-4", long("Team Gamma.", 1))])
crawl.save_raw("LinkedIn search", [mkt("ACME", "Backend Engineer", "li-case", long("Team Delta.", 1)),            # spelling variant of Acme
                                   mkt("Other Co", "Software Engineer", "li-both", ""),                           # no description in this file …
                                   mkt("Acme Renamed", "Platform Developer", "li-renamed", long("Team Gamma, reworded.", 1)),  # on Acme's board under its other name
                                   mkt("Other Co", "Platform Developer", "li-same-jd", long("Team Gamma.", 1))])  # g-4's description under another company name
crawl.save_raw("LinkedIn company sweep", [mkt("Other Co", "Software Engineer", "li-both", long("Team Omega.", 7))])  # … and 7+ years in this one
ctx = {"companies": companies, "direct": {"acme"}, "boards": {"titles": {}}, "sweep": [],
       "lookup": {crawl.norm(c["name"]): c for c in crawl.TIERS["known"] + companies}, "sweep_state": {}, "max_age": 30}
(tmp / "output" / "seen.json").write_text(json.dumps({"old-url": "2026-01-01", "g-3": "2026-01-01"}))  # g-3 was shown in an earlier run
crawl.evaluate_all(ctx, quiet=True)
rows = list(csv.DictReader(open(tmp / "output" / f"jobs-{crawl.TODAY}.csv")))
by = {r["url"]: r for r in rows}
rejected = {r["url"]: r["reason"] for r in csv.DictReader(open(tmp / "output" / f"rejected-{crawl.TODAY}.csv"))}
check("grouping: same title and place but different descriptions stay separate rows", "g-1" in by and ("g-2" in by or "g-3" in by), sorted(by))
head = by.get("g-2") or by.get("g-3") or {}
check("grouping: an identical description merges as one row with 2 reqs", head.get("reqs") == "2" and {head.get("url"), head.get("other_links", "").strip()} == {"g-2", "g-3"}, head)
check("NEW: a row whose other link was seen in an earlier run is not new; a first-time row is", head.get("new") == "" and by["g-1"]["new"] == "NEW", (head.get("new"), by["g-1"]["new"]))
check("grouping: the same description under another company name is one row", "li-same-jd" in by["g-4"]["other_links"] and "li-same-jd" not in by, by["g-4"])
check("duplicates: the fuller copy of a LinkedIn posting is judged, whichever file comes first", rejected.get("li-both", "").startswith("7+ yrs"), rejected)
check("names: a spelling variant shows under the bank's name", by.get("li-case", {}).get("company") == "Acme", by.get("li-case"))
check("aliases: a posting under an employer's other name is a duplicate of its board's", "li-renamed" not in by and "li-renamed" not in rejected, sorted(by))

# Remote eligibility is checked before evaluation and again when displaying the location.
remote_jd = "Company background. " * 30 + "Candidates must be based in India."
for loc, text, expected in [
    ("Remote", remote_jd, True),
    ("Remote - APAC", "This role is remote within India.", True),
    ("Worldwide", "Our team has offices in India.", False),
    ("Remote", "Work with engineers based in India.", False),
    ("Remote - US", remote_jd, False),
    ("Remote (APAC)", remote_jd, True),
    ("Remote except India", remote_jd, False),
    ("Remote, India", "We cannot hire in India.", False),
    ("Remote, India", "Applicants outside India cannot apply.", True),
    ("Remote", "This role is remote in India. We cannot hire in India.", False),
    ("Remote", "Candidates must be based in India or the US. This role is not available in India.", False),
    ("Remote", "Candidates must be based in Indiana.", False),
    ("Remote", "Fully remote, anywhere in the world.", False),
]:
    role = crawl.Job("Acme", "Software Engineer", loc, "test", now, text, remote=True)
    check(f"remote eligibility {loc} / {text[-46:]}", crawl.location_mode(role, companies[0])[0] == expected)
foreign = crawl.Job("Acme", "Backend Engineer", "Remote - US", "us-only", now, remote_jd, remote=True)
eligible = crawl.Job("Acme", "Software Engineer", "Remote", "jd-india", now, remote_jd, remote=True)
crawl.save_raw("Acme", [foreign])
check("a foreign-only board stays eligible for the LinkedIn sweep", not crawl.board_returns_postings("Acme"))
crawl.save_raw("Acme", [foreign, eligible])
check("a board with a confirmed remote India role has coverage", crawl.board_returns_postings("Acme"))
crawl.save_raw("LinkedIn search", [mkt("Acme", "Backend Engineer", "li-india", long("Team India.", 1))])
crawl.save_raw("LinkedIn company sweep", [])
crawl.evaluate_all(ctx, quiet=True)
rows = {r["url"]: r for r in csv.DictReader(open(tmp / "output" / f"jobs-{crawl.TODAY}.csv"))}
check("remote: explicit India requirement survives the full pipeline", rows.get("jd-india", {}).get("location") == "Remote (India)", sorted(rows))
check("remote: US board title does not hide an India posting", "us-only" not in rows and "li-india" in rows, sorted(rows))

ashby_job = dict(title="Software Engineer", location="Bengaluru", jobUrl="u", isRemote=True)
for kind, expected in [("Hybrid", "Bengaluru, hybrid"), ("OnSite", "Bengaluru, on-site"),
                       ("Remote", "Bengaluru, remote"), (None, "Bengaluru, remote")]:
    crawl.get = lambda url: {"jobs": [dict(ashby_job, workplaceType=kind)]}
    role = next(crawl.ashby({"slug": "acme", "name": "Acme"}))
    check(f"Ashby workplace type {kind} takes priority over isRemote", crawl.location_mode(role, companies[0])[1] == expected)
india = {"location": "Office", "address": {"postalAddress": {"addressCountry": "IN", "addressLocality": "Pune"}}}
crawl.get = lambda url: {"jobs": [dict(ashby_job, location="New York", workplaceType="Hybrid", secondaryLocations=[india])]}
role = next(crawl.ashby({"slug": "acme", "name": "Acme"}))
check("Ashby: structured secondary India location wins over a foreign primary", crawl.location_mode(role, companies[0]) == (True, "Pune, India (hybrid)"), role.location)
crawl.get = lambda url: [dict(text="Software Engineer", hostedUrl="u", categories={"location": "Bangalore"}, workplaceType="hybrid")]
role = next(crawl.lever({"slug": "acme", "name": "Acme"}))
check("Lever preserves hybrid without relying on description keywords", crawl.location_mode(role, companies[0]) == (True, "Bengaluru, hybrid"))
crawl.get = orig_get

# ---------------------------------------------------------------- LinkedIn sweep: unreadable boards every run
import argparse  # noqa: E402
(tmp / "companies.json").write_text(json.dumps({"companies": [{"name": "LinkedIn sweep", "ats": "linkedin", "mode": "sweep"}]}))
real_root, real_profile = crawl.ROOT, crawl.PROFILE
crawl.ROOT = tmp
crawl.PROFILE = json.loads(json.dumps(real_profile))
crawl.PROFILE["linkedin"]["company_sweep"]["companies_per_run"] = 2
crawl.TIERS = {"known": [{"name": f"Co{i}", "quality": 14, "pay": "likely"} for i in range(5)] +
                        [{"name": "Walled", "quality": 10, "pay": "likely", "linkedin_every_run": True},
                         {"name": "Lowq", "quality": 5, "pay": "unclear", "linkedin_every_run": True},
                         {"name": "Payslow", "quality": 12, "pay": "below", "linkedin_every_run": True}], "services_and_staffing": []}
(tmp / "output" / "sweep-state.json").write_text(json.dumps({"walled": "2026-11-10"}))  # searched recently: would rotate to the back
sw = crawl.build_context(argparse.Namespace(max_age=30))["sweep"]
check("sweep: companies whose board no script can read are searched every run, on top of the rotating budget",
      set(sw[:2]) == {"Walled", "Lowq"} and len(sw) == 4, sw)
check("sweep: the every-run flag works below the quality bar, but not for a company that pays below the bar",
      "Lowq" in sw and "Payslow" not in sw, sw)

# Discovery reuses archived dashboard results. It must not change pay evidence or increase the search budget.
settings = crawl.PROFILE["linkedin"]["company_sweep"]
settings.update(companies_per_run=4, deep_companies_per_run=8, discovery_percent=25)
archive = tmp / "output" / "job-archive.json"
state = tmp / "output" / "sweep-state.json"
args = argparse.Namespace(max_age=30)
base = crawl.build_context(args)["sweep"]
check("empty discovery pool keeps the existing rotation", len(base) == 6 and set(base[:2]) == {"Lowq", "Walled"})

def candidate(name, seen=crawl.TODAY, **fields):
    return dict(company=name, lastSeen=seen, source="LinkedIn (aggregator)", kind="lead",
                title="Backend Engineer", score=45) | fields

data = [candidate("Sprout"), candidate("Sprout Inc.", title="Software Engineer"), candidate("Nova Works"),
        candidate("Old Co", crawl.days_ago(31)), candidate("Recruitment Agency"),
        candidate("Walled Cloud"), candidate("Payslow India"), candidate("Co1"),
        candidate("Foreign", source="company careers/ATS"), candidate("Foo", title="QA Manager"),
        candidate("TalentSearch", score=90), candidate("Hire Agency"), candidate("Bad\nName"), candidate("<html>"), candidate("https://example.org"),
        candidate("Already", kind="shortlist"), candidate("Future", crawl.days_ago(-1))]
archive.write_text(json.dumps({f"https://www.linkedin.com/jobs/view/{i}/": j for i, j in enumerate(data)}))
state.write_text(json.dumps({"walled": "2026-11-10", "already": crawl.TODAY}))
ctx = crawl.build_context(args)
check("one reserved slot prioritizes repeat signals and preserves pinned searches",
      set(ctx["sweep"]) == set(base[:-1]) | {"Sprout"}, ctx["sweep"])
check("discovery never invents a tier or pay record", "sprout" not in ctx["lookup"])
crawl.write_bank(ctx["companies"], {}, ctx["direct"], ctx["sweep"])
with open(tmp / "output" / f"company-bank-{crawl.TODAY}.csv") as f:
    bank = {r["company"]: r for r in csv.DictReader(f)}
check("scheduled employers stay visible when quiet", bank["Sprout"]["covered_by"] == "LinkedIn company sweep"
      and bank["Sprout"]["pay"] == "unclear")
crawl.DEEP = True
deep = crawl.build_context(args)["sweep"]
check("deep mode rotates more names and excludes duplicates, old leads, staffing, malformed names and aliases",
      set(deep) - set(base) - {"Co4"} == {"Sprout", "Nova Works"} and len(deep) == 9, deep)
crawl.DEEP = False
state.write_text(json.dumps({"walled": "2026-11-10", "already": crawl.TODAY, "sprout": crawl.TODAY}))
sw = crawl.build_context(args)["sweep"]
check("resume skips discoveries already searched today", "Nova Works" in sw and "Sprout" not in sw, sw)
settings["discovery_percent"] = 0
check("discovery can be disabled", crawl.build_context(args)["sweep"] == base)
settings["discovery_percent"] = 100
check("unused slots flow back to the regular rotation", len(crawl.build_context(args)["sweep"]) == len(base))
check("only eligible discoveries enter the sweep",
      set(crawl.build_context(args)["sweep"]) - set(base) == {"Nova Works"}, crawl.build_context(args)["sweep"])

crawl.ROOT, crawl.PROFILE = real_root, real_profile
shutil.rmtree(tmp)

print(f"\n{'ALL PASSED' if not failures else str(len(failures)) + ' FAILED: ' + ', '.join(failures)}")
sys.exit(1 if failures else 0)
