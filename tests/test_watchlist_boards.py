import json
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(sys.argv[1]).resolve()))
import crawl as h
from portals import binary, cards, humynlabs, next_flight


def flight(data):
    return f"<script>self.__next_f.push({json.dumps([1, data])})</script>"


class WatchlistBoards(unittest.TestCase):
    def setUp(self):
        self.binary = dict(name="Oolka", slug="oolka")
        self.card = dict(identifier="abc12", title="Software Engineer", locations=["Bengaluru"],
                         createdTime="2026-12-01")
        self.detail = dict(id="abc12", name=self.card["title"], pageHandle="oolka", status="PUBLISHED",
                           showOnPublicPage=True, locations=["Bengaluru"], description="<p>Build Java APIs.</p>",
                           publishedTimestamp="2026-12-10")
        self.board = flight(json.dumps({"forms": [self.card]}))

    def binary_jobs(self, detail):
        with patch.object(binary.Robots, "load"), patch.object(binary.time, "sleep"), \
             patch.object(binary, "page", side_effect=[self.board, flight(json.dumps(detail, separators=(",", ":")))]):
            return list(binary.fetch(self.binary, h))

    def test_binary_reads_public_details_and_keeps_the_posting_date(self):
        job, = self.binary_jobs(self.detail)
        self.assertEqual(job.location, "Bengaluru")
        self.assertEqual(job.posted.date().isoformat(), "2026-12-10")
        self.assertIn("Build Java APIs.", job.text)
        self.assertEqual(job.url, "https://binary.so/abc12")

    def test_binary_never_yields_a_closed_or_overseas_job(self):
        self.assertEqual(self.binary_jobs(dict(self.detail, status="CLOSED")), [])
        self.assertEqual(self.binary_jobs(dict(self.detail, locations=["London"])), [])

    def test_binary_mismatch_keeps_only_an_unread_stub(self):
        with patch.object(binary.Robots, "load"), patch.object(binary.time, "sleep"), \
             patch.object(binary, "page", side_effect=[
                 self.board, flight(json.dumps(dict(self.detail, pageHandle="different"), separators=(",", ":")))
             ]):
            jobs = []
            with self.assertRaises(h.DetailsUnread):
                jobs.extend(binary.fetch(self.binary, h))
        self.assertEqual(jobs[0].meta["detail"], "unread")
        self.assertFalse(jobs[0].text)

    def test_humyn_uses_job_ids_and_requires_the_public_list(self):
        cfg = dict(name="Humyn Labs", url="https://humynlabs.ai/careers")
        public = dict(id="job_ab01", title="Software Engineer", location="Bengaluru",
                      status="open", listing="public", description="$a")
        hidden = dict(public, id="job_ab02", listing="private")
        text = "Build APIs · Bengaluru"
        data = json.dumps({"initialJobs": [public, hidden]}) + "\na:T" + format(len(text.encode()), "x") + "," + text
        with patch.object(humynlabs.Robots, "load"), patch.object(humynlabs.cards, "page_text",
                return_value='<li data-job-id="job_ab01"></li>' + flight(data)):
            job, = humynlabs.fetch(cfg, h)
        self.assertEqual(job.text, text)
        self.assertEqual(job.url, cfg["url"] + "?role=job_ab01")
        with patch.object(humynlabs.Robots, "load"), patch.object(humynlabs.cards, "page_text",
                return_value=flight(data)):
            with self.assertRaisesRegex(ValueError, "did not match"):
                list(humynlabs.fetch(cfg, h))

    def test_careers_cards_preserve_a_detail_posting_date(self):
        cfg = dict(name="LightMetrics", url="https://example.com/careers", card=".role", title="h3",
                   location=".loc", link="a", fetch_detail="main", detail_date="time", delay=0)
        index = '<div class="role"><h3>Software Engineer</h3><span class="loc">Bangalore, India</span><a href="/job">Apply</a></div>'
        detail = '<main><time datetime="2026-09-16">September 16</time>Build APIs.</main>'
        with patch.object(cards, "page_text", side_effect=[index, detail]):
            job, = cards.fetch(cfg, h)
        self.assertEqual(job.posted.date().isoformat(), "2026-09-16")

        with patch.object(cards, "page_text", side_effect=[index, "<main>temporarily missing</main>"]):
            jobs = []
            with self.assertRaises(h.DetailsUnread):
                jobs.extend(cards.fetch(cfg, h))
        self.assertEqual(jobs[0].meta["detail"], "unread")

    def test_changed_or_truncated_payload_does_not_read_as_empty(self):
        with self.assertRaisesRegex(ValueError, "Missing forms"):
            next_flight.objects("", "forms")
        with self.assertRaisesRegex(ValueError, "truncated"):
            next_flight.text_value("$f", "f:T20,short")


if __name__ == "__main__":
    unittest.main(argv=[sys.argv[0]])
