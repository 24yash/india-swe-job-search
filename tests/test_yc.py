"""Offline YC discovery checks. Run python3 tests/test_yc.py ."""
import csv
import html
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
import discover_yc as yc


def page(**props):
    return '<div data-page="' + html.escape(json.dumps({"props": props})) + '"></div>'


def company(slug, **fields):
    return dict(name=slug.title(), slug=slug, batch_name="w2026", ycdc_status="Active") | fields


def directory(number, *entries):
    return page(currentPage=number, totalPages=2, locationSlug="india", companies=entries)


def job(slug="nectar", **fields):
    return dict(title="Backend Engineer", type="Full-time", role="eng", location="IN / Remote (IN)",
                minExperience="2+ years", salaryRange="₹1.5M - ₹3M INR", visa="US citizen/visa only",
                createdAt="2 months", url=f"/companies/{slug}/jobs/x1-engineer") | fields


class TestDiscovery(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.out = Path(folder.name)
        self.pages = {
            "/companies/location/india": directory(1, company("nectar"), company("acme"), company("agency", name="ABC Staffing")),
            "/companies/location/india?page=2": directory(2, company("nectar"), company("old", ycdc_status="Acquired"),
                                                        company("orchid", batch_name="s2023"), company("../invalid")),
            "/companies/nectar/jobs": page(company=company("nectar"), jobPostings=[job(), job()]),
            "/companies/orchid/jobs": page(company=company("orchid"), jobPostings=[]),
        }

    def run_discovery(self):
        yc.discover(self.pages.__getitem__, self.out, {"acme"}, 1)
        with (self.out / "yc-openings.csv").open() as f:
            return list(csv.DictReader(f))

    def test_discovery(self):
        rows = self.run_discovery()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["company"], "Nectar")
        self.assertEqual(rows[0]["pay"], "Overlap")
        self.assertIn("US citizen", rows[0]["visa"])
        self.assertEqual(rows[0]["url"], "https://www.ycombinator.com/companies/nectar/jobs/x1-engineer")
        self.assertEqual(rows, self.run_discovery())
        state = json.loads((self.out / "yc-discovery.json").read_text())
        self.assertEqual(set(state), {"nectar", "orchid"})
        self.assertTrue(all(c["checked"] for c in state.values()))

    def test_scope(self):
        for fields in (dict(role="sales"), dict(type="Internship"), dict(location="Remote (US)"),
                       dict(location="Indianapolis, IN"), dict(title="Senior Software Engineer"),
                       dict(minExperience="4+ years"), dict(salaryRange="₹500K - ₹1.5M INR"),
                       dict(url="https://example.org/jobs/1"), dict(url="/companies/other/jobs/x1-engineer")):
            with self.subTest(fields=fields):
                self.assertIsNone(yc.screen("nectar", job(**fields)))
        for loc in ("IN", "Bengaluru", "Remote (IN)", "Pune, MH, IN"):
            self.assertEqual(yc.screen("nectar", job(location=loc, salaryRange=""))["pay"], "Unverified")
        self.assertEqual(yc.screen("nectar", job(salaryRange="₹2M - ₹5M INR"))["pay"], "Posted")
        self.assertEqual(yc.screen("nectar", job(salaryRange="$50K - $90K"))["pay"], "Unverified")

    def test_recheck_and_expiry(self):
        self.run_discovery()
        self.run_discovery()
        cache = self.out / "yc-discovery.json"
        data = json.loads(cache.read_text())
        data["orchid"]["checked"] = yc.crawl.days_ago(50)
        data["nectar"]["checked"] = yc.crawl.days_ago(45)
        cache.write_text(json.dumps(data))
        self.assertEqual(self.run_discovery(), [])
        self.pages["/companies/nectar/jobs"] = page(company=company("nectar"), jobPostings=[])
        self.assertEqual(self.run_discovery(), [])
        self.assertEqual(json.loads(cache.read_text())["nectar"]["jobs"], [])

    def test_remote_flags_and_csv(self):
        self.pages["/companies/nectar/jobs"] = page(company=company("nectar"), jobPostings=[
            job(title="=Backend Engineer", salaryRange="₹1..5M - ₹3M INR")])
        row = self.run_discovery()[0]
        self.assertTrue(row["title"].startswith("'="))
        self.assertEqual(row["pay"], "Unverified")
        self.assertEqual(row["eligibility"], "Check US authorization")

    def test_partial_read_preserves_last_results(self):
        self.run_discovery()
        before = {p: p.read_bytes() for p in self.out.iterdir()}
        for broken in ("<html>error</html>", page(company=company("wrong"), jobPostings=[]),
                       page(company=company("orchid"), jobPostings=[{"role": "eng"}])):
            self.pages["/companies/orchid/jobs"] = broken
            with self.assertRaises(ValueError):
                self.run_discovery()
            self.assertEqual(before, {p: p.read_bytes() for p in self.out.iterdir()})
        self.pages["/companies/location/india?page=2"] = self.pages["/companies/location/india"]
        with self.assertRaises(ValueError):
            self.run_discovery()


if __name__ == "__main__":
    unittest.main(argv=sys.argv[:1], verbosity=2)
