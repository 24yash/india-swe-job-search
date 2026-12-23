import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
import crawl as c
import pay_checks as pay
import refresh_search as search


class SalaryReview(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)
        for key, value in (("TODAY", "2026-12-23"), ("OUT", self.path), ("PAY_CHECKS", {})):
            setting = patch.object(c, key, value)
            setting.start()
            self.addCleanup(setting.stop)
        self.job = c.Job("Acme", "Backend Engineer", "Bengaluru, India", "https://example.org/job",
                         None, "Develop Java backend applications with SQL and Python.")
        self.company = dict(name="Acme", type="Product", pay="unclear", pay_note="", quality=8)
        self.row = dict(company=self.job.company, title=self.job.title, location=self.job.location,
                        kind="posted", checked=c.TODAY, currency="INR", low=2000000, high=3000000,
                        note="Annual base", source=self.job.url)
        self.data = {"listings": {self.job.url: self.row}}

    def score(self):
        with patch.object(c, "REVIEW_PAY", self.data):
            return c.evaluate(self.job, self.company, 30)[0]

    def test_review_identity_and_expiry(self):
        self.assertEqual(self.score()["pay_conf"], "Posted")
        for key, wrong in (("company", "Acme AI"), ("title", "Other"), ("location", "London"),
                           ("checked", "2025-12-23"), ("checked", "2026-12-24"), ("currency", "AUD"),
                           ("low", 4000000), ("high", None), ("source", ""), ("kind", "guess")):
            with patch.dict(self.row, {key: wrong}):
                self.assertEqual(self.score()["pay_conf"], "Unverified", key)
        self.job.url += "2"
        self.assertEqual(self.score()["pay_conf"], "Unverified")

    def test_public_examples_and_private_overrides_are_scoped_by_listing(self):
        with patch.object(c, "PUBLIC_PAY", self.data):
            self.data = {"listings": {"https://example.org/other": dict(self.row, high=5000000)}}
            self.assertEqual(self.score()["pay_lpa"], 20)
            self.data["listings"][self.job.url] = dict(self.row, low=2200000)
            self.assertEqual(self.score()["pay_lpa"], 22)

    def test_threshold_and_precedence(self):
        self.row.update(low=1700000)
        self.assertEqual(self.score()["pay_conf"], "Overlap")
        self.row.update(kind="benchmark")
        self.assertEqual(self.score()["pay_conf"], "Unverified")
        self.row.update(low=2100000)
        self.assertEqual(self.score()["pay_conf"], "Likely")
        self.job.pay_posted = "₹10–15 LPA"
        self.assertIsNone(self.score())
        self.job.pay_posted = ""
        self.row.update(kind="posted", low=1200000, high=1500000)
        self.assertIsNone(self.score())
        self.job.pay_posted = "₹23–24 LPA"
        self.assertEqual(self.score()["pay_lpa"], 23)
        self.company["pay"] = "below"
        self.assertIsNone(self.score())

    def test_fx_requires_recent_dated_rate(self):
        self.row.update(currency="USD", low=24000, high=24000)
        self.assertEqual(self.score()["pay_conf"], "Unverified")
        self.data["usd_inr"] = dict(rate=92.6505, date="2026-12-22", source="https://example.org/fx")
        self.assertAlmostEqual(self.score()["pay_lpa"], 22.23612)
        self.data["usd_inr"]["date"] = "2026-12-15"
        self.assertEqual(self.score()["pay_conf"], "Unverified")

    def test_lever_range(self):
        data = dict(currency="INR", interval="per-year-salary", min=1700000, max=3200000)
        post = dict(text="Software Engineer", hostedUrl=self.job.url, salaryRange=data)
        with patch.object(c, "get", return_value=[post]):
            job, = c.lever(dict(name="Acme", slug="acme"))
        self.assertEqual(c.posted_pay(job.pay_posted), (32, 17))
        for change in (dict(currency="USD"), dict(interval="per-hour"), dict(max=100), dict(min=None)):
            self.assertFalse(pay.lever_salary({**data, **change}))

    def test_linkedin_header_cache_and_units(self):
        annual = "Base pay range ₹4,000,000.00/yr - ₹6,000,000.00/yr"
        self.assertEqual(pay.linkedin_salary("Base pay range ₹1,50,000/mo – ₹2,00,000/mo"), "₹18–24 LPA")
        for bad in (annual.replace("Base pay", "Bonus"), annual.replace("yr", "mo", 1),
                    annual.replace("₹", "$"), annual.replace("4,000,000", "8,000,000")):
            self.assertFalse(pay.linkedin_salary(bad))
        card = ("1", self.job.title, "Acme", self.job.location, c.TODAY, "")
        response = Mock(ok=True, text=annual + '<div class="show-more-less-html__markup">Build software.</div>')
        with patch.object(c, "linkedin_cards", return_value=[card]), patch.object(c, "LI_DETAILS", {}), \
                patch.object(c, "li_get", return_value=response) as fetch:
            for _ in range(2):
                job, = c.linkedin_search({"boards": {"titles": {}}}, {}, 1, None, set())
                self.assertEqual(c.posted_pay(job.text, True), (60, 40))
            fetch.assert_called_once()

    def test_salary_header_preserves_repost_matching(self):
        self.job.text = "Backend team building Java services in India. " * 32
        fingerprint = c.description_key(self.job)
        self.job.meta["source"] = "LinkedIn (aggregator)"
        self.job.text = 'Base pay range: ₹30–40 LPA\n\nshow-more-less-html__markup relative"> ' + self.job.text
        self.assertTrue(fingerprint)
        self.assertEqual(c.description_key(self.job), fingerprint)
        self.job.text = "Different role " + self.job.text
        self.assertNotEqual(c.description_key(self.job), fingerprint)

    def test_cached_relative_link_uses_its_own_https_page(self):
        page = "https://careers.example.org/jobs/123"
        job = c.Job("Acme", "Engineer", "India", "/jobs/123", None, "", meta={"page": page})
        self.assertEqual(job.url, page)
        other = c.Job("Acme", "Engineer", "India", "//other.example.org/jobs/123", None, "", meta={"page": page})
        self.assertNotEqual(other.url, page)

    def test_ambiguous_level_does_not_match_salary(self):
        for title in ("Software Engineer I/II", "SDE II–III", "SWE 1 to 2", "Software Engineer 2.5 years"):
            self.assertIsNone(pay.level(title), title)
        self.assertEqual(pay.level("SDE II - Mobile"), 2)

    def test_remote_monthly(self):
        sample = dict(companyName="Acme", title="Backend Engineer", guid="https://himalayas.app/1",
                      applicationLink=self.job.url, pubDate=1797723838, expiryDate=1800278227,
                      employmentType="Full Time", locationRestrictions=["India"], currency="INR",
                      minSalary=150000, maxSalary=200000, salaryPeriod="monthly")
        with patch.object(c.SESSION, "get", return_value=Mock(json=lambda: {"jobs": [sample]})), \
                patch.object(search, "wait_online"), patch.object(search.time, "sleep"):
            search.remote_openings(self.path, False)
        row, = search.csv_rows(self.path / "remote-india.csv")
        self.assertEqual((row["pay"], row["salary"]), ("Overlap", "₹18–24 LPA"))

    def test_both_plans_and_priority_queue(self):
        lead = dict(company="Acme", title="Software Engineer II", url=self.job.url, posted=c.TODAY,
                    location="India", new="NEW")
        leads = [dict(lead, company=f"Other {i}", new="", url=f"https://example.org/{i}") for i in range(23)]
        leads.extend([lead, dict(lead, url="https://example.org/second")])
        for deep in (False, True):
            with patch.object(search, "recent_leads", return_value=leads), patch.object(search, "wait_online"), \
                    patch.object(pay, "check", return_value={}) as check:
                search.salaries(self.path / str(deep), deep)
            names = check.call_args.args[1]
            self.assertEqual((names[0], len(names)), ("Acme", 24 if deep else 18))
            queue = search.csv_rows(self.path / f"pay-priority-{c.TODAY}.csv")
            self.assertEqual((queue[0]["company"], queue[0]["new"], len(queue)), ("Acme", "2", 24))


if __name__ == "__main__":
    unittest.main(argv=sys.argv[:1], verbosity=2)
