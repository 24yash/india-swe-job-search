"""Apply queue: experience cut-off, grouping by application system, ordering, ledger, slices.

Usage: python3 tests/test_apply_queue.py <path to the job-search folder>
"""
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
import apply_queue as aq  # noqa: E402

failures = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        failures.append(name)


def job(url, company, band, score, kind="shortlist", latest=True):
    return {"url": url, "company": company, "title": "SE", "expBand": band, "score": score, "kind": kind, "inLatest": latest}


jobs = [job("https://acme.wd5.myworkdayjobs.com/x/1", "Acme", "2 yrs", 90),
        job("https://job-boards.greenhouse.io/beta/jobs/1", "Beta", "0–1 yrs", 70),
        job("https://jobs.lever.co/gamma/1", "Gamma", "2 yrs", 80),
        job("https://careers.delta.com/1", "Delta", "3 yrs", 99),
        job("https://jobs.ashbyhq.com/eps/1", "Epsilon", "not stated", 95),
        job("https://jobs.lever.co/zed-co/1", "Zed", "2 yrs", 85, kind="lead"),
        job("https://jobs.lever.co/old/1", "Old", "2 yrs", 85, latest=False),
        job("https://www.linkedin.com/jobs/view/1/", "Eta", "2 yrs", 99)]

q = aq.build_queue(jobs, max_years=2)
check("3-year, unstated, lead and stale roles are left out", [x["company"] for x in q] == ["Gamma", "Beta", "Acme", "Eta"], [x["company"] for x in q])
check("simple forms come first by score, LinkedIn last", [x["group"] for x in q] == ["simple", "simple", "account_per_company", "linkedin"])
check("--include-unstated and --include-leads add those roles",
      {"Epsilon", "Zed"} <= {x["company"] for x in aq.build_queue(jobs, 2, include_unstated=True, include_leads=True)})
check("a higher cut-off admits 3-year roles", "Delta" in [x["company"] for x in aq.build_queue(jobs, 3)])
check("unknown hosts are company-own sites", aq.group_of("https://careers.delta.com/1") == ("own_site", "careers.delta.com"))
check("band years", (aq.band_years("0–1 yrs"), aq.band_years("3 yrs"), aq.band_years("not stated")) == (1, 3, None))

many = [{"company": c, "url": f"u{n}"} for n, c in enumerate("AAABBCDE")]
slices = aq.split(many, 3)
check("slices keep a company together", all(len({i for i, s in enumerate(slices) if any(x["company"] == c for x in s)}) == 1 for c in "ABCDE"))
check("slices cover every role once", sorted(x["url"] for s in slices for x in s) == sorted(x["url"] for x in many))
check("slices are balanced", sorted(len(s) for s in slices) == [2, 3, 3], [len(s) for s in slices])

hosts = {"https://boards.greenhouse.io/a/1": "simple", "https://jobs.eu.lever.co/a/1": "simple", "https://jobs.ashbyhq.com/a/1": "simple",
         "https://jobs.smartrecruiters.com/A/1": "simple", "https://a.keka.com/careers/1": "user_captcha",
         "https://a.freshteam.com/jobs/1": "user_captcha", "https://www.amazon.jobs/en/jobs/1": "one_account",
         "https://www.google.com/about/careers/applications/jobs/results/1": "one_account", "https://jobs.apple.com/en-in/details/1": "one_account",
         "https://apply.careers.microsoft.com/careers/job/1": "one_account", "https://wd1.myworkdaysite.com/recruiting/a/1": "account_per_company",
         "https://a.fa.us2.oraclecloud.com/hcmUI/1": "account_per_company", "https://a.eightfold.ai/careers/1": "account_per_company",
         # look-alike hosts must not be taken for a known system
         "https://docs.google.com/forms/d/1": "own_site", "https://jobs.clever.com/1": "own_site", "https://careers.pineapple.com/1": "own_site",
         "https://microsoftjobs.example.com/1": "own_site"}
wrong = {u: aq.group_of(u)[0] for u, g in hosts.items() if aq.group_of(u)[0] != g}
check("each host lands in its application-system group", not wrong, wrong)
check("groups are worked in the documented order", aq.ORDER == ["simple", "user_captcha", "one_account", "account_per_company", "own_site", "linkedin"])
q_own = aq.build_queue(jobs + [job("https://careers.delta.com/2", "Delta2", "2 yrs", 10)], 2)
check("company-own sites come before LinkedIn links", [x["group"] for x in q_own][-2:] == ["own_site", "linkedin"])


def exits(argv):
    try:
        aq.main(argv)
        return False
    except SystemExit as e:
        return e.code not in (0, None)


with tempfile.TemporaryDirectory() as tmp:
    aq.OUT = Path(tmp)
    aq.QUEUE, aq.LEDGER = aq.OUT / "apply-queue.json", aq.OUT / "applications.json"
    (aq.OUT / "job-archive.json").write_text(json.dumps({j["url"]: j for j in jobs}))
    aq.main(["build"])
    check("build reads the refresh archive with the default 2-year cut-off", [x["company"] for x in aq.read(aq.QUEUE)] == ["Gamma", "Beta", "Acme", "Eta"])
    aq.main(["build", "--max-years=3", "--include-unstated", "--include-leads"])
    check("build flags widen the queue", {"Delta", "Epsilon", "Zed"} <= {x["company"] for x in aq.read(aq.QUEUE)})
    aq.main(["build", "--include-unstated"])
    names = {x["company"] for x in aq.read(aq.QUEUE)}
    check("each build flag does its own job", "Epsilon" in names and "Zed" not in names, names)
    check("an unknown flag is refused", exits(["build", "--include-lead"]))
    check("mark without arguments is refused", exits(["mark"]))
    check("split 0 is refused", exits(["split", "0"]))
    aq.main(["build"])
    q = aq.read(aq.QUEUE)
    lever = next(x for x in q if x["company"] == "Gamma")
    aq.mark(lever["url"] + "/apply", "filled", "waiting")
    check("a page under the role's link is recorded against the role", aq.read(aq.LEDGER)[0]["url"] == lever["url"] and aq.read(aq.LEDGER)[0]["company"] == "Gamma")
    check("a held role leaves `next` but shows under --held", "Gamma" not in [x["company"] for x in aq.pending()] and [x["company"] for x in aq.pending(held=True)] == ["Gamma"])
    aq.mark(lever["url"], "submitted", "thank you page")
    ledger = aq.read(aq.LEDGER)
    check("marking twice keeps one entry with the latest status", len(ledger) == 1 and ledger[0]["status"] == "submitted")
    check("a submitted role is not held and not pending", not aq.pending(held=True) and [x["company"] for x in aq.pending()] == ["Beta", "Acme", "Eta"])
    check("a URL that is not in the queue is refused", exits(["mark", "https://jobs.lever.co/other/9/apply", "submitted"]) and len(aq.read(aq.LEDGER)) == 1)
    check("an unknown status is refused", exits(["mark", lever["url"], "done"]))
    aq.main(["split", "3"])
    aq.main(["split", "2"])
    check("a smaller split removes the old slice files", sorted(p.name for p in aq.OUT.glob("apply-slice-*.json")) == ["apply-slice-1.json", "apply-slice-2.json"])

sys.exit(1 if failures else 0)
