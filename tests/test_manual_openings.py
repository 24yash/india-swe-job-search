"""Offline regression checks for manually reviewed Indian openings."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
import crawl as c


class ManualOpenings(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        for key, value in (("ROOT", Path(d.name) / "public"), ("OUT", Path(d.name)), ("TODAY", "2026-12-23"), ("PAY_CHECKS", {})):
            setting = patch.object(c, key, value)
            setting.start()
            self.addCleanup(setting.stop)
        self.row = dict(company="Acme", title="Software Engineer", employment="Full Time",
                        checked=c.TODAY, age_at_check=4, summary="2+ years building Java services and backend APIs.",
                        url="https://wellfound.com/jobs/101-software-engineer", location="Bengaluru, India",
                        mode="onsite", low_lpa=22, high_lpa=26)
        self.company = dict(name="Acme", type="Product", quality=8, pay="unclear", pay_note="Check")

    def read(self, *rows, loaded=()):
        (c.OUT / "manual-openings.json").write_text(json.dumps(rows))
        return list(c.manual_jobs(loaded, 30))

    def test_reviewed_seed_and_local_updates_share_one_listing(self):
        c.ROOT.mkdir()
        (c.ROOT / "manual-openings.json").write_text(json.dumps([self.row]))
        job, = c.manual_jobs([], 30)
        self.assertIn("22", job.pay_posted)
        updated, = self.read(dict(self.row, low_lpa=24))
        self.assertIn("24", updated.pay_posted)
        with patch.object(c, "TODAY", "2027-01-07"):
            self.assertFalse(list(c.manual_jobs([], 30)))

    def test_manual_pay_and_ordinary_filters(self):
        job, = self.read(self.row)
        self.assertEqual(job.posted.date().isoformat(), "2026-12-19")
        row, _ = c.evaluate(job, self.company, 30)
        self.assertEqual((row["pay_conf"], row["pay_lpa"]), ("Posted", 22))
        for changes in [dict(low_lpa=12, high_lpa=18), dict(summary="Minimum 7 years of software development experience")]:
            job, = self.read(dict(self.row, **changes))
            self.assertIsNone(c.evaluate(job, self.company, 30)[0])

    def test_expiry_and_validation(self):
        for changes in [dict(age_at_check=31), dict(checked="2026-12-09"), dict(checked="2026-12-24"),
                        dict(location="Toronto, Canada"), dict(employment="Contract"), dict(summary=""),
                        dict(url="https://wellfound.com.example.org/jobs/100-x")]:
            self.assertFalse(self.read(dict(self.row, **changes)))
        with patch.object(c, "TODAY", "2027-01-05"):
            job, = self.read(self.row)
            self.assertEqual(job.posted.date().isoformat(), "2026-12-19")

    def test_duplicate_and_live_board_precedence(self):
        job, = self.read(self.row, self.row)
        self.assertFalse(self.read(self.row, loaded=[({}, [job], None)]))

    def test_early_career_review_does_not_waive_other_filters(self):
        title = "Software Engineer (Early Careers)"
        url = "https://example.org/jobs/1"
        entry = dict(company="Acme", title=title, location="India", checked=c.TODAY, professional_entry=True)
        job = c.Job("Acme", title, "India", url, None, "1–2 years of professional backend software experience.")
        self.assertFalse(c.title_ok(title))
        with patch.object(c, "PUBLIC_PAY", {"listings": {url: entry}}):
            self.assertEqual(c.reviewed_title("Acme", title, "India", url), "Software Engineer")
        with patch.object(c, "REVIEW_PAY", {"listings": {url: entry}}):
            self.assertTrue(c.evaluate(job, self.company, 30)[0])
            self.assertEqual(c.reviewed_title("Other", title, "India", url), title)
            self.assertEqual(c.reviewed_title("Acme", title, "India", url+"2"), title)
            job.text = "Campus hiring for new graduates only."
            self.assertIsNone(c.evaluate(job, self.company, 30)[0])
            entry["checked"] = "2026-10-01"
            self.assertEqual(c.reviewed_title("Acme", title, "India", url), title)


if __name__ == "__main__":
    unittest.main(argv=sys.argv[:1], verbosity=2)
