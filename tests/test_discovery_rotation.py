"""Offline regression checks for the discovery queues."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
import crawl as c
import refresh_search as s


class RotationTests(unittest.TestCase):
    def test_broken_feed_precedes_a_full_portfolio(self):
        with tempfile.TemporaryDirectory() as temp, patch.object(c, "OUT", Path(temp)), \
                patch.object(s, "bank", return_value={}), \
                patch.object(c, "load_raw", return_value=([], {"note": "HTTPError: 404 Client Error"})):
            names = s.candidates({f"Portfolio{i}": set() for i in range(30)}, [{"name": "MissingFeed"}])
        self.assertIn("MissingFeed", names[:18])

    def test_normal_fills_slots_evenly_after_screening(self):
        groups = {"portfolio": ["Existing", "Existing India", "Low", "Readable", "Already"] +
                   [f"Portfolio{i}" for i in range(12)], "startup": ["Nectar", "Orchid"],
                  "remote": ["Lynx", "Meadow"], "fallback": ["Foxglove", "Bluebell"]}
        with patch.object(c, "board_returns_postings", side_effect=lambda n: n == "Readable"):
            names = s.extra_companies(groups, ["Existing"], {"low"}, {"already": c.TODAY}, False)
        self.assertEqual(set(names), {"Portfolio0", "Portfolio1", "Nectar", "Orchid", "Lynx", "Meadow",
                                      "Foxglove", "Bluebell"})

    def test_empty_group_lends_slots_and_deep_keeps_remaining_names(self):
        groups = {"portfolio": [], "startup": [f"Nectar{i}" for i in range(12)], "fallback": ["Nectar0"]}
        with patch.object(c, "board_returns_postings", return_value=False):
            self.assertEqual(len(s.extra_companies(groups, [], set(), {}, False)), 8)
            self.assertEqual(len(s.extra_companies(groups, [], set(), {}, True)), 12)

    def test_rotation_prioritizes_unsearched_then_oldest(self):
        state = {"iris": "2026-11-19", "daisy": "2026-11-01"}
        with patch.object(c, "board_returns_postings", return_value=False):
            self.assertEqual(s.extra_companies({"remote": ["Iris", "Daisy", "Thyme"]}, [], set(), state, False),
                             ["Thyme", "Daisy", "Iris"])

    def test_resume_reuses_saved_order_without_replanning(self):
        source = {"ats": "linkedin", "sweep_companies": ["New"], "skip_companies": set()}
        with tempfile.TemporaryDirectory() as temp, patch.object(c, "build_context", return_value={"companies": [source]}), \
                patch.object(s, "extra_companies") as replan, patch.object(s, "wait_online"), \
                patch.object(c, "crawl", return_value=([], None)):
            folder = Path(temp)
            s.save(folder / "sweep.json", {"done": 1, "companies": ["First", "Next"]})
            s.linkedin(folder, False)
        replan.assert_not_called()
        self.assertEqual(source["sweep_companies"], ["First", "Next"])
        self.assertEqual(source["query_progress"]["done"], 1)

    def test_resume_keeps_earlier_flat_queue(self):
        with patch.object(c, "board_returns_postings", return_value=False):
            self.assertEqual(s.extra_companies(["Mango", "Mango", "Orchid"], [], set(), {}, False),
                             ["Mango", "Orchid"])


if __name__ == "__main__":
    unittest.main(argv=sys.argv[:1], verbosity=2)
