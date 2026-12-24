"""Exercise the discovery-to-dashboard path without contacting job boards."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
import crawl as c
import refresh_search as search
import pay_checks


class DiscoveryYield(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.path = Path(root.name)
        for name, value in (("OUT", self.path), ("TODAY", "2026-12-22")):
            setting = patch.object(c, name, value)
            setting.start()
            self.addCleanup(setting.stop)
        self.sample = dict(companyName="Acme", title="Backend Engineer", guid="https://himalayas.app/acme",
                           applicationLink="https://himalayas.app/acme?utm_source=api", pubDate=1797723838,
                           expiryDate=1800278227, employmentType="Full Time", locationRestrictions=["India"],
                           description="<p>2+ years of experience developing Java backend APIs.</p>",
                           currency="INR", salaryPeriod="annual", minSalary=2000000, maxSalary=3000000)

    def fetch(self, *jobs):
        with patch.object(c.SESSION, "get", return_value=Mock(json=lambda: {"jobs": jobs})) as fetch, \
                patch.object(search, "wait_online"), patch.object(search.time, "sleep"):
            search.remote_openings(self.path, True)
            queries = [call.kwargs["params"]["q"] for call in fetch.call_args_list]
            self.assertEqual(queries, [q for q in search.REMOTE_NORMAL + search.REMOTE_DEEP for _ in range(2)])
            self.assertTrue({"junior developer", "associate software engineer"} <= set(search.REMOTE_NORMAL))
            self.assertIn("Java", search.REMOTE_DEEP)
        return list(c.remote_jobs([], 30))

    def test_remote_description_pay_and_duplicates(self):
        job, = self.fetch(self.sample)
        self.assertEqual(job.url, self.sample["applicationLink"])
        self.assertEqual(job.meta["source"], "Himalayas")
        company = dict(name="Acme", quality=8, pay="unclear", pay_note="", type="Remote")
        row, why = c.evaluate(job, company, 30)
        self.assertIsNotNone(row, why)
        self.assertEqual((row["pay_conf"], row["pay_lpa"]), ("Posted", 20))
        self.assertNotIn("backend APIs", (self.path / "remote-india.csv").read_text())
        self.assertFalse(list(c.remote_jobs([({}, [job], None)], 30)))
        with patch.object(c, "TODAY", "2026-12-23"):
            self.assertFalse(list(c.remote_jobs([], 30)))

    def test_remote_restrictions(self):
        cases = [dict(description=""), dict(locationRestrictions=["France"]), dict(expiryDate=1797723838),
                 dict(title="Backend Engineer (China)"), dict(maxSalary=1800000, minSalary=1200000)]
        self.assertFalse(self.fetch(*(dict(self.sample, guid=f"https://himalayas.app/{i}", **case)
                                     for i, case in enumerate(cases))))

    def test_disclosed_pay_still_requires_a_matching_experience_level(self):
        job, = self.fetch(dict(self.sample, description="Minimum 7 years of experience building Java applications."))
        row, why = c.evaluate(job, dict(name="Acme"), 30)
        self.assertIsNone(row)
        self.assertIn("yrs asked", why)

    def test_deep_adds_untagged_and_remote_queries(self):
        with patch.object(c, "DEEP", True), patch.object(c, "linkedin_search", return_value=[]) as fetch:
            list(c.linkedin({}))
        queries = [call.args[1] for call in fetch.call_args_list]
        self.assertTrue(any(q.get("f_WT") == "2" and "f_E" not in q for q in queries))
        self.assertTrue(any(q["keywords"] == "founding engineer" and "f_E" not in q for q in queries))
        self.assertTrue(all("f_TPR" in q for q in queries))

    def test_workable_portal_identity(self):
        link, = search.linked_refs(["https://apply.workable.com/acme/j/42/"])
        self.assertEqual(link, search.board_id(dict(ats="portal", portal="workable", slug="Acme")))
        self.assertFalse(search.identity("Acme", *link, "Another company", True))
        self.assertTrue(search.identity("Acme", *link, "Acme", True))

    def test_level_cannot_come_from_years(self):
        self.assertIsNone(pay_checks.level("Software Engineer 2-4 years"))
        self.assertIsNone(pay_checks.level("Software Engineer 2+ yrs"))
        self.assertEqual(pay_checks.level("Backend Engineer (SDE II)"), 2)
        self.assertIsNone(pay_checks.level("Senior Engineer (SDE II)"))


if __name__ == "__main__":
    unittest.main(argv=sys.argv[:1], verbosity=2)
