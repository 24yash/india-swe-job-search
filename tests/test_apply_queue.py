"""Apply queue: experience cut-off, grouping by application system, ordering, ledger, slices.

Usage: python3 tests/test_apply_queue.py <path to the job-search folder>
"""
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

with tempfile.TemporaryDirectory() as tmp:
    aq.OUT = Path(tmp)
    aq.QUEUE, aq.LEDGER = aq.OUT / "apply-queue.json", aq.OUT / "applications.json"
    aq.write(aq.QUEUE, q)
    aq.mark(q[0]["url"], "filled", "waiting")
    aq.mark(q[0]["url"], "submitted", "thank you page")
    ledger = aq.read(aq.LEDGER)
    check("marking twice keeps one entry with the latest status", len(ledger) == 1 and ledger[0]["status"] == "submitted" and ledger[0]["company"] == "Gamma")
    check("pending skips roles in the ledger", [x["company"] for x in aq.pending()] == ["Beta", "Acme", "Eta"])
    try:
        aq.mark(q[1]["url"], "done")
        check("an unknown status is refused", False)
    except SystemExit:
        check("an unknown status is refused", True)

sys.exit(1 if failures else 0)
