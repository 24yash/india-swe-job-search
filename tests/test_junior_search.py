import sys
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
import crawl as c


class JuniorSearch(unittest.TestCase):
    def queries(self, deep, **source):
        with patch.object(c, "DEEP", deep), patch.object(c, "linkedin_search", return_value=[]) as fetch:
            list(c.linkedin(source))
        return [call.args[1] for call in fetch.call_args_list]

    def test_national_search_in_both_modes(self):
        for deep in (True, False):
            queries = self.queries(deep)
            for title in ("SDE I", "junior backend engineer", "associate software engineer",
                          "software engineer 1 year", "software engineer 2 years"):
                self.assertIn(dict(keywords=title, location="India",
                                   f_TPR=f"r{c.PROFILE['max_age_days'] * 86400}"), queries)
            self.assertEqual(len(queries), len({tuple(sorted(q.items())) for q in queries}))

    def test_deep_city_and_remote_searches(self):
        queries = self.queries(True)
        for city in c.PROFILE["linkedin"]["deep"]["cities"]:
            self.assertTrue(any(q["location"] == city and q["keywords"] == "junior backend engineer"
                                and "f_E" not in q for q in queries))
        self.assertTrue(any(q.get("f_WT") == "2" and q["keywords"] == "SDE I" for q in queries))
        self.assertEqual([q["keywords"] for q in self.queries(True, sweep_companies=["Acme"])], ["Acme"])


if __name__ == "__main__":
    unittest.main(argv=sys.argv[:1], verbosity=2)
