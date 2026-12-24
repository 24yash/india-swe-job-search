import html
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import requests

sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
import crawl as c
import refresh_search as search
from portals import ycjobs
import snapshot_check


def page(**data):
    return '<div data-page="' + html.escape(json.dumps({"props": data})) + '"></div>'


def http_error(status):
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(response=response)


class StartupBoards(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        for attr, value in (("OUT", self.root), ("RAW", self.root / "raw"), ("TODAY", "2026-12-24")):
            setting = patch.object(c, attr, value)
            setting.start()
            self.addCleanup(setting.stop)
        self.company = dict(name="Acme", slug="acme", quality=8, pay="unclear", type="YC startup", pay_note="")
        self.card = dict(title="Backend Engineer", url="/companies/acme/jobs/123-backend", type="Full-time",
                         role="eng", location="IN / Remote (IN)", visa="US citizenship/visa not required",
                         salaryRange="₹2M - ₹3.5M INR", minExperience="1+ years")
        self.job = dict(self.card, companyName="Acme", description="Build Java services, software and backend APIs.")
        self.metadata = '<script type="application/ld+json">{"@type":"JobPosting","datePosted":"2026-12-05"}</script>'

    def fetch(self, **changes):
        board = page(company=dict(slug="acme"), jobPostings=[self.card])
        detail = page(job=dict(self.job, **changes)) + self.metadata
        with patch.object(ycjobs, "page", side_effect=[board, detail]):
            return list(ycjobs.fetch(self.company, c))

    def test_job_details_pay_and_date(self):
        job, = self.fetch()
        row, reason = c.evaluate(job, self.company, 30)
        self.assertIsNotNone(row, reason)
        self.assertEqual((row["posted"], row["pay_conf"], row["pay_lpa"], row["exp_asked"]),
                         ("2026-12-05", "Posted", 20, "1+ yrs"))
        job, = self.fetch(description="5+ years of software development experience building Java services.")
        self.assertIsNone(c.evaluate(job, self.company, 30)[0])
        self.assertEqual(c.typical_experience("10 year vintage SaaS company. 3 to 5 years of experience")[0], 3)

    def test_structured_requirement_is_a_floor_for_skill_specific_years(self):
        for card, detail in (("3+ years", "3+ years"), ("3+ years", ""), ("1+ year", "3+ years")):
            with self.subTest(card=card, detail=detail):
                self.card["minExperience"] = card
                job, = self.fetch(minExperience=detail,
                                  description="1+ years of experience with Java. Build backend software APIs.")
                c.save_raw("Acme", [job])
                cached, = c.load_raw("Acme")[0]
                row, reason = c.evaluate(cached, self.company, 30)
                self.assertIsNotNone(row, reason)
                self.assertEqual((row["exp_asked"], row["sweet_spot"]), ("3+ yrs", ""))
                self.assertIn("3+", row["exp_snippet"])
                with patch.dict(c.PROFILE, max_min_years=2):
                    self.assertIsNone(c.evaluate(cached, self.company, 30)[0])

    def two_roles(self, failure):
        other = dict(self.card, title="Software Engineer", url="/companies/acme/jobs/124-software")
        board = page(company=dict(slug="acme"), jobPostings=[self.card, other])
        detail = page(job=dict(self.job, **other)) + self.metadata
        return patch.object(ycjobs, "page", side_effect=[board, failure, detail])

    def test_partial_details_keep_later_jobs_and_restore_cached_details(self):
        cached, = self.fetch()
        for failure in (http_error(503), requests.Timeout(), "unparseable", page(job=self.job)):
            with self.subTest(failure=type(failure).__name__), self.two_roles(failure):
                jobs = []
                with self.assertRaises(c.DetailsUnread):
                    jobs.extend(ycjobs.fetch(self.company, c))
                first, second = jobs
                self.assertEqual(first.meta["detail"], "unread")
                self.assertIsNone(c.evaluate(first, self.company, 30)[0])
                self.assertEqual(second.title, "Software Engineer")
                self.assertTrue(second.text)
                self.assertEqual(c.fill_unread(jobs, [cached]), [cached, second])

    def test_unread_card_does_not_suppress_alternatives_or_lower_the_current_minimum(self):
        cached, = self.fetch()
        self.card["minExperience"] = "3+ years"
        jobs = []
        with self.two_roles(requests.Timeout()), self.assertRaises(c.DetailsUnread):
            jobs.extend(ycjobs.fetch(self.company, c))
        c.save_raw("Acme", jobs[:1], "DetailsUnread")
        self.assertFalse(c.board_returns_postings("Acme"))
        self.assertFalse(c.board_titles_now([dict(self.company, ats="portal")])["acme"])
        restored, = c.fill_unread(jobs[:1], [cached])
        self.assertEqual(c.evaluate(restored, self.company, 30)[0]["exp_asked"], "3+ yrs")

    def test_closed_details_are_skipped_and_access_blocks_stop_requests(self):
        for status in (404, 410):
            with self.two_roles(http_error(status)):
                job, = ycjobs.fetch(self.company, c)
                self.assertEqual(job.title, "Software Engineer")
        for status in (403, 429):
            with self.two_roles(http_error(status)) as read, self.assertRaises(requests.HTTPError):
                list(ycjobs.fetch(self.company, c))
            self.assertEqual(read.call_count, 2)

    def test_partial_new_board_is_registered_with_successful_details(self):
        search.save(self.root / "yc-discovery.json", {"acme": dict(checked=c.TODAY, company="Acme", jobs=[self.card])})
        with self.two_roles(http_error(503)):
            search.register_yc_boards()
        self.assertIn("Acme", search.read(self.root / "verified-boards.json", {}))
        jobs, state = c.load_raw("Acme")
        self.assertIn("DetailsUnread", state["note"])
        self.assertEqual([j.title for j in jobs if j.text], ["Software Engineer"])

    def test_restrictions_on_listing_and_detail(self):
        for fields in (dict(visa="US citizen/visa only"), dict(visa=""), dict(location="New York, USA"),
                       dict(type="Internship"), dict(minExperience="6+ years"), dict(isIncomplete=True),
                       dict(salaryRange="₹600K - ₹1.2M INR")):
            self.assertFalse(ycjobs.eligible("acme", dict(self.card, **fields)))
            self.assertFalse(self.fetch(**fields))
        for fields in (dict(companyName="Another"), dict(url="/companies/acme/jobs/different")):
            with self.assertRaises(c.DetailsUnread):
                self.fetch(**fields)
        self.metadata = self.metadata.replace("2026-12-05", "2030-12-01")
        self.assertFalse(self.fetch())

    def test_discovered_board_is_persisted_and_reused(self):
        job, = self.fetch()
        search.save(self.root / "yc-discovery.json", {"acme": dict(checked=c.TODAY, company="Acme", jobs=[self.card])})
        with patch.object(ycjobs, "fetch", return_value=[job]) as reader:
            search.register_yc_boards()
            search.register_yc_boards()
        reader.assert_called_once()
        self.assertEqual([s["portal"] for s in c.company_sources() if s["name"] == "Acme"], ["ycjobs"])
        self.assertEqual(c.load_raw("Acme")[0][0].url, job.url)

    def test_normal_boards_include_registry_and_deep_retries_only_failures(self):
        registered = dict(name="Acme", ats="portal", portal="ycjobs", slug="acme")
        search.save(self.root / "verified-boards.json", {"Acme": registered})
        sources = [s for s in c.company_sources() if s["name"] == "Acme"]
        self.assertEqual(sources, [registered])
        search.save(self.root / "board-health.json", {"Acme": "Timeout"})
        other = dict(registered, name="Other", slug="other")
        with patch.object(search, "wait_online"), patch.object(c, "build_context", return_value={
                "companies": [registered, other]}), patch.object(c, "crawl", side_effect=lambda r, ctx: (r["name"], None)):
            search.boards(self.root / "normal", False)
            search.boards(self.root / "deep", True)
        self.assertEqual(set(search.read(self.root / "normal/boards.json", {})), {"Acme", "Other"})
        self.assertEqual(set(search.read(self.root / "deep/boards.json", {})), {"Acme"})

    def test_export_detects_disappearing_or_reclassified_rows(self):
        staged = self.root / "staged"
        staged.mkdir()
        cols = ("url", "company", "title", "pay_conf", "pay", "source")
        job = dict(url="https://example.org/job", company="Acme", title="Engineer",
                   pay_conf="Posted", pay="20 LPA", source="Himalayas")
        for folder in (self.root, staged):
            for kind in ("jobs", "leads-unverified-pay"):
                (folder / f"{kind}-{c.TODAY}.csv").write_text(c.csv_text(cols, [job] if kind == "jobs" else []))
        snapshot_check.verify(self.root, staged, c.TODAY)
        for rows in ([], [dict(job, url="https://example.org/job2")], [dict(job, pay_conf="Likely")], [job, job]):
            (staged / f"jobs-{c.TODAY}.csv").write_text(c.csv_text(cols, rows))
            with self.assertRaises(ValueError):
                snapshot_check.verify(self.root, staged, c.TODAY)


if __name__ == "__main__":
    unittest.main(argv=sys.argv[:1], verbosity=2)
