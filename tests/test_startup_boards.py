import html
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
import crawl as c
import refresh_search as search
from portals import ycjobs
import snapshot_check


def page(**data):
    return '<div data-page="' + html.escape(json.dumps({"props": data})) + '"></div>'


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

    def test_restrictions_on_listing_and_detail(self):
        for fields in (dict(visa="US citizen/visa only"), dict(visa=""), dict(location="New York, USA"),
                       dict(type="Internship"), dict(minExperience="6+ years"), dict(isIncomplete=True),
                       dict(salaryRange="₹600K - ₹1.2M INR")):
            self.assertFalse(ycjobs.eligible("acme", dict(self.card, **fields)))
            self.assertFalse(self.fetch(**fields))
        for fields in (dict(companyName="Another"), dict(url="/companies/acme/jobs/different")):
            with self.assertRaises(ValueError):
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
