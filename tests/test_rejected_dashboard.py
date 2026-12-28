import csv
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
import build_dashboard
import crawl
import rejected_dashboard


class RejectedDashboard(unittest.TestCase):
    def test_current_history_metadata_and_public_filter(self):
        with tempfile.TemporaryDirectory() as directory:
            output = Path(directory)
            day, prior = "2026-12-28", "2026-12-25"
            pay = "https://company.test/jobs/pay"
            years = "https://company.test/jobs/years"
            current = "https://company.test/jobs/current"
            old = "https://company.test/jobs/old"
            posting = crawl.Job("Example", "Backend Engineer", "Pune, India", pay, None,
                                "Build Java and Spring services. Minimum qualifications: 2+ years of experience.")
            for date, rows in [(prior, [(pay, "pay below bar"), (old, "contract/intern/temporary")]),
                               (day, [(pay, "pay below bar"), (years, "4+ yrs asked"), (current, "pay below bar")])]:
                with (output / f"rejected-{date}.csv").open("w", newline="") as handle:
                    writer = csv.writer(handle)
                    writer.writerow(("company", "title", "location", "reason", "url"))
                    writer.writerows(("Example", "Backend Engineer", "Pune, India", reason, url) for url, reason in rows)
            with (output / f"rejected-titles-{day}.csv").open("w", newline="") as handle:
                writer = csv.writer(handle)
                writer.writerow(("company", "title", "location", "url"))
                writer.writerow(("Example", "private marker", "Pune, India", "https://company.test/jobs/hidden"))
                writer.writerow(("Example", "Product Manager", "Pune, India", "https://company.test/jobs/title"))
            rows = rejected_dashboard.build(output, day, {current}, {}, build_dashboard.city,
                                            postings={pay: posting}, exclude=lambda value: "private marker" in value)
            by_url = {row["url"]: row for row in rows}
            self.assertEqual(len(by_url), 4)
            self.assertFalse(by_url[pay]["isNew"])
            self.assertEqual(by_url[pay]["reasonGroup"], "pay")
            self.assertEqual(by_url[pay]["exp"], "2+ yrs")
            self.assertIn("Java", by_url[pay]["stack"])
            self.assertIsNotNone(by_url[pay]["score"])
            self.assertEqual(by_url[years]["exp"], "4+ yrs")
            self.assertIsNone(by_url[years]["score"])
            self.assertFalse(by_url[old]["inLatest"])

    def test_build_offline_from_old_csv_schema(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "output"
            output.mkdir()
            (root / "dashboard_template.html").write_text("<title>__PAGE_TITLE__</title><script>const DATA = /*__DATA__*/null;</script>")
            day = "2026-12-28"
            (output / f"jobs-{day}.csv").touch()
            (output / f"rejected-{day}.csv").write_text(
                'company,title,location,reason,url\nExample,Backend Engineer,Pune,4+ yrs asked,https://company.test/jobs/1\n')
            with patch.multiple(build_dashboard, ROOT=root, OUT=output):
                build_dashboard.main()
            def page(name):
                html = (root / name).read_text()
                return json.JSONDecoder().raw_decode(html.split("const DATA = ", 1)[1])[0]
            self.assertEqual(page("dashboard.html")["counts"]["excluded"], 1)
            self.assertEqual(page("rejected.html")["jobs"][0]["exp"], "4+ yrs")


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]])
