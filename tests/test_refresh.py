"""Offline checks for the private refresh runner. No GitHub or job-site traffic."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch, Mock

sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
import crawl as c
import pay_checks as pay
import refresh_runner as runner
import refresh_search as search
import refresh_publish as publisher


class RefreshTests(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.d = Path(root.name)
        for obj, key, val in ((c, "OUT", self.d), (c, "RAW", self.d / "raw"),
                              (c, "LI_DETAILS_FILE", self.d / "details.json"),
                              (c, "LIVENESS_FILE", self.d / "live.json"), (c, "LI_SEEN", set()),
                              (c, "TODAY", "2026-12-22"), (c, "DEEP", False)):
            item = patch.object(obj, key, val)
            item.start()
            self.addCleanup(item.stop)

    def test_modes(self):
        normal = runner.tasks(False, True)
        deep = runner.tasks(True, True)
        self.assertEqual(deep[:len(normal)], normal)
        self.assertEqual([x for x in deep if x.startswith("publish-")],
                         ["publish-boards", "publish-normal", "publish-deep"])
        self.assertTrue(all(x in normal for x in ("boards", "tests", "linkedin", "discovery", "pay-normal")))
        self.assertFalse(any(x.startswith("publish") for x in runner.tasks(True, False)))

    def test_salary_boundaries(self):
        raw = ("**Scope:** Software Engineer roles at Acme in India  \n**Currency:** INR (₹)\n"
               "Last Updated: December 21, 2026\n### Levels Breakdown\n"
               "| Level | Average First-Year Total Compensation |\n|---|---|\n"
               "| SDE II | ₹25,00,000 |\n| L4 | ₹65,00,000 |\n| Senior SDE II | ₹50,00,000 |\n")
        evidence = pay.levels_page(raw, "Acme", c.TODAY)
        self.assertEqual(len(evidence), 1)
        for invalid in [raw.replace("India", "USA"), raw.replace("INR", "USD"), raw.replace("Acme", "Acme Group"),
                        raw.replace("2026", "2022")]:
            self.assertFalse(pay.levels_page(invalid, "Acme", c.TODAY))
        cache = {"acme": {"evidence": [dict(evidence[0], url="https://example.org")]}}
        def match(title):
            return pay.match(cache, "Acme", title, 20, c.TODAY)
        self.assertTrue(match("Software Engineer II, Backend"))
        for title in ["SDE I", "SDE III", "Software Engineer", "Senior Software Engineer II", "SDE 12"]:
            self.assertIsNone(match(title))
        cache["acme"]["evidence"].append(dict(evidence[0], lpa=19))
        self.assertIsNone(match("SDE 2"))

    def test_weekday(self):
        page = ('<title>Acme Salary in India 2026</title><script>{"dateModified":"2026-12-22"}</script>'
                '<h2>Acme Software Engineer II salary</h2> Median ₹25 LPA · most earn ₹21–29 LPA · 8 salaries '
                'Newest Software Engineer II salaries at Acme Experience Fixed salary')
        self.assertEqual(pay.weekday_page(page, "Acme", c.TODAY)[0]["lpa"], 21)
        self.assertEqual(pay.weekday_page(page.replace("8 salaries", "2 salaries"), "Acme", c.TODAY), [])

    def test_salary_cannot_override_posted(self):
        row = dict(level=2, basis="test", lpa=30, url="https://example.org", asof=c.TODAY)
        job = c.Job("Acme", "Software Engineer II", "Bengaluru", "https://example.org", None,
                    "2 years of software engineering experience building backend applications in Java. " * 5)
        company = dict(name="Acme", pay="unclear", pay_note="", quality=10, type="Product")
        with patch.object(c, "PAY_CHECKS", {"acme": {"evidence": [row]}}):
            result, reason = c.evaluate(job, company, 30)
            self.assertIsNotNone(result, reason)
            self.assertEqual(result["pay_conf"], "Likely")
            job.pay_posted = "₹12L – ₹18L"
            self.assertIsNone(c.evaluate(job, company, 30)[0])

    def test_pagination(self):
        def post(*a, **kwargs):
            page = kwargs["json"]["page"]
            return Mock(status_code=200, json=lambda: {"results": {"count": 2, "jobs": [
                {"url": f"https://example.org/{page}", "title": "Backend Engineer", "locations": ["Bengaluru"],
                 "organization": {"name": f"Nectar {page}"}}]}})
        with patch.object(c.SESSION, "post", side_effect=post) as net, patch.object(search, "wait_online"), patch.object(search.time, "sleep"):
            self.assertEqual(len(search.portfolio(self.d, True)), 2)
            self.assertEqual(net.call_count, 20)
            search.portfolio(self.d, True)
            self.assertEqual(net.call_count, 20)
        self.assertEqual(len(search.csv_rows(self.d / "portfolio-openings.csv")), 2)

    def test_board_verification(self):
        self.assertFalse(search.identity("Apple", "lever", "apple", None, False))
        self.assertFalse(search.identity("Acme", "greenhouse", "acme", "Acme Bank", True))
        self.assertTrue(search.identity("Acme", "ashby", "acme", None, True))
        self.assertTrue(search.identity("Acme", "greenhouse", "acme", "Acme", False))
        self.assertFalse(list(search.linked_refs(["https://example.com/jobs.ashbyhq.com/other"])))

    def test_resume_query(self):
        path = self.d / "roles.json"
        company = dict(name="LinkedIn search", ats="linkedin", query_progress={"done": 0}, progress_path=path)
        context = {"max_age": 30, "sweep_state": {}}
        seen = []
        def fetch(source, params, *args):
            seen.append(params["keywords"])
            if seen == ["one", "two"]:
                raise c.requests.Timeout("interrupted")
            yield c.Job("Acme", "Software Engineer", "India", f"https://example.org/{len(seen)}",
                        c.NOW, "title")
        with patch.dict(c.PROFILE["linkedin"], queries=["one", "two"], liveness_checks_per_run=0), \
                patch.object(c, "linkedin_search", side_effect=fetch):
            self.assertTrue(c.crawl(company, context)[1])
            company["query_progress"] = json.loads(path.read_text())
            self.assertEqual(company["query_progress"]["done"], 1)
            self.assertIsNone(c.crawl(company, context)[1])
        self.assertEqual(seen, ["one", "two", "two", *c.JUNIOR_QUERIES])
        self.assertEqual(len(c.load_raw(company["name"])[0]), 2 + len(c.JUNIOR_QUERIES))

    def test_remote_expiry_pay_and_attribution(self):
        sample = dict(companyName="Acme", title="Backend Engineer", guid="https://himalayas.app/1",
                      applicationLink="https://himalayas.app/1?utm_source=api", pubDate=1797723838, expiryDate=1800278227,
                      employmentType="Full Time", locationRestrictions=["India"], currency="INR",
                      minSalary=1800000, maxSalary=2500000, salaryPeriod="annual")
        jobs = [sample, dict(sample, guid="https://himalayas.app/2", locationRestrictions=["USA"]),
                dict(sample, guid="https://himalayas.app/3", expiryDate=1700000000),
                dict(sample, guid="https://himalayas.app/4", maxSalary=1900000)]
        with patch.object(c.SESSION, "get", return_value=Mock(json=lambda: {"jobs": jobs})), \
                patch.object(search, "wait_online"), patch.object(search.time, "sleep"):
            search.remote_openings(self.d, False)
        rows = search.csv_rows(self.d / "remote-india.csv")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["pay"], "Overlap")
        self.assertEqual(rows[0]["source"], sample["guid"])
        self.assertEqual(rows[0]["url"], sample["applicationLink"])
        self.assertEqual(rows[0]["posted"], "2026-12-19")

    def test_deep_retries_partial_and_leaves_denials_alone(self):
        sources = [{"name": n, "ats": "ashby"} for n in ("Ok", "Blocked", "Missing", "Rate", "Partial")]
        search.save(c.OUT / "board-health.json", {"Blocked": "HTTP 403", "Missing": "HTTP 404",
                                                  "Rate": "HTTP 429", "Partial": "DetailsUnread"})
        with patch.object(c, "build_context", return_value={"companies": sources}), patch.object(search, "wait_online"), \
                patch.object(c, "crawl", side_effect=lambda x,ctx: (x["name"], None)) as mock:
            search.boards(self.d, True)
            search.boards(self.d, True)
            self.assertEqual(sorted(call.args[0]["name"] for call in mock.call_args_list), ["Partial", "Rate"])
        self.assertEqual(c.retry_delay(Mock(headers={"Retry-After": "72"}), 0), 72)

    def test_publication_denies_other_owners(self):
        with patch.object(publisher, "gh", return_value={
            "state": "open", "user": {"login": "elsewhere"}, "head": {"repo": {"full_name": "sample/repo"}}
        }):
            with self.assertRaises(RuntimeError):
                publisher.pull({}, "sample/repo", 3)
        with patch.object(publisher, "git", return_value="https://example.com/sample/repo.git"), \
                patch.object(publisher, "gh") as api:
            with self.assertRaises(RuntimeError):
                publisher.authenticate()
            api.assert_not_called()

    def test_only_counts_are_eligible_for_publication(self):
        for invalid in [{"boards": {"name": "secret"}}, {"other": {"count": 1}},
                        {"normal": {"jobs": [{"url": "secret"}]}}]:
            with self.assertRaises(RuntimeError):
                publisher.visible_counts(invalid)
        self.assertEqual(json.loads(publisher.visible_counts({"boards": {"count": 2}})),
                         {"boards": {"count": 2}})

    def test_publication_targets_one_existing_pr_and_is_idempotent(self):
        state = dict(id="2026-12-22-123456", date=c.TODAY, branch="feat/example", head="before",
                     pr_number=9, repo="sample/repo")
        commits = []
        def api(env, *args, payload=None):
            head = "after" if commits else "before"
            if args[1] == "graphql":
                item = payload["variables"]["input"]
                self.assertEqual(item["expectedHeadOid"], "before")
                self.assertEqual(item["branch"]["branchName"], "feat/example")
                changes = item["fileChanges"]["additions"]
                self.assertEqual([x["path"] for x in changes], ["output/refresh-metrics/2026-12-22-123456.json"])
                commits.append(item)
                return {"data": {"createCommitOnBranch": {"commit": {"oid": "after"}}}}
            if args[1].endswith("pulls/9"):
                return {"state": "open", "user": {"login": "sample"}, "head": {"repo": {"full_name": "sample/repo"},
                        "ref": "feat/example", "sha": head}, "base": {"ref": "main"}, "html_url": "https://example.org/9"}
            if "/git/ref/" in args[1]:
                return {"object": {"sha": head}}
            self.fail(args)
        with patch.object(publisher, "gh", side_effect=api), patch.object(publisher, "authenticate", return_value=("sample/repo", {})), \
                patch.object(publisher, "report", return_value={"shortlist": 22}):
            publisher.publish(state, lambda: None, "boards")
            publisher.publish(state, lambda: None, "boards")
        self.assertEqual(len(commits), 1)
        self.assertEqual(state["head"], "after")

    def test_aggregate_separates_promotions_from_review_candidates(self):
        import refresh_results
        (self.d / "normal").mkdir()
        search.save(self.d / "normal" / "boards.json", {"one": "read", "two": "failure"})
        (self.d / "before-boards.csv").write_text("url\nA\nB\n")
        (self.d / f"jobs-{c.TODAY}.csv").write_text("url\nA\nC\n")
        (self.d / "remote-india.csv").write_text("pay\nPosted\nUnverified\n")
        summary = refresh_results.report(self.d, "boards", c.TODAY)
        self.assertEqual(summary["boards_attempted"], 2)
        self.assertEqual(summary["boards_with_errors"], 1)
        self.assertEqual(summary["pay_promotions"], 1)
        self.assertEqual(summary["shortlist"], 2)
        self.assertEqual(summary["remote_for_review"], 2)
        self.assertEqual(summary["remote_posted_above_floor"], 1)

    def test_resume_stage(self):
        lock = (self.d / ".lock").open("w")
        self.addCleanup(lock.close)
        state = dict(id="x", date=c.TODAY, deep=False, publish=False, log=str(self.d / "log"),
                     complete=["tests", "boards", "discovery", "score-boards", "pay-boards", "rebuild-boards"])
        for prefix in ("jobs", "leads-unverified-pay"):
            (self.d / f"{prefix}-{c.TODAY}.csv").write_text("company,url\none,https://example.org/job\n")
        with patch.object(runner, "OUT", self.d), patch.object(runner, "STATE", self.d/"state"), \
                patch.object(runner, "snapshot"), patch.object(runner.shutil, "which", return_value=None), \
                patch.object(runner, "execute") as execute, patch.object(publisher, "publish") as push:
            runner.worker(state, lock)
            self.assertEqual(execute.call_args_list[0].args[0][3], "linkedin")
            self.assertEqual(state["status"], "done")
            push.assert_not_called()


if __name__ == "__main__":
    unittest.main(argv=sys.argv[:1], verbosity=2)
