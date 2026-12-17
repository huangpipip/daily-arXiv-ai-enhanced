from datetime import date
from unittest import TestCase
from unittest.mock import Mock

from daily_arxiv.daily_arxiv.recover import Archive, reconcile


class RecoveryTests(TestCase):
    def setUp(self):
        self.archive = Mock()
        self.archive.records.side_effect = lambda ids: [{"id": i} for i in sorted(ids)]
        self.days = {date(2026, 12, 2): {"published", "missing"},
                     date(2026, 12, 3): {"from-rss"}, date(2026, 12, 4): set()}

    def test_gap_quiet_day_and_idempotent_retry(self):
        self.archive.listing.return_value = self.days
        rss = [{"id": "from-rss"}]
        records, checkpoint = reconcile(self.archive, ["cs.AI"], {"cs.AI": "2026-12-02"},
                                        {"published"}, rss)
        self.assertEqual(records, rss + [{"id": "missing"}])
        self.assertEqual(checkpoint, {"cs.AI": "2026-12-04"})
        self.assertEqual(reconcile(self.archive, ["cs.AI"], checkpoint,
                                   {"published", "missing", "from-rss"}, []), ([], checkpoint))

    def test_outage_longer_than_recent_list(self):
        def listing(category, period):
            if period == "recent":
                return self.days
            return {None: {"old", period}}
        self.archive.listing.side_effect = listing
        records, _ = reconcile(self.archive, ["cs.AI"], {"cs.AI": "2026-10-20"}, {"old"}, [])
        self.assertIn({"id": "2026-11"}, records)
        self.assertNotIn({"id": "old"}, records)

    def test_failure_preserves_all_saved_dates(self):
        checkpoint = {"cs.AI": "2026-12-02", "cs.LG": "2026-12-03"}
        self.archive.listing.side_effect = [self.days, ValueError("partial page")]
        with self.assertRaises(ValueError):
            reconcile(self.archive, list(checkpoint), checkpoint, set(), [])
        self.assertEqual(checkpoint["cs.AI"], "2026-12-02")
        self.archive.records.assert_not_called()

    def test_listing_with_explicit_quiet_day(self):
        page = b"""<div class="paging">Total of 1 entry</div>
        <dl id="articles"><h3>Thu, 17 Dec 2026 (showing 1 of 1 entry )</h3>
        <dt><a title="Abstract" href="/abs/2612.12345">paper</a></dt>
        <dd><span class="primary-subject">Physics (cond-mat.other)</span></dd></dl>
        <dl id="articles"><h3>Wed, 16 Dec 2026</h3>
        <p>No updates for this time period.</p></dl>"""
        archive = Archive()
        archive.get = Mock(return_value=page)
        self.assertEqual(archive.listing("cond-mat.other", "recent"), {
            date(2026, 12, 17): {"2612.12345"}, date(2026, 12, 16): set()})
        archive.get.return_value = page.replace(b"No updates for this time period.", b"")
        with self.assertRaisesRegex(ValueError, "Missing announcement count"):
            archive.listing("cond-mat.other", "recent")

    def test_listing_rejects_partial_or_repeated_page(self):
        page = b"""<div class="paging">Total of 2 entries</div>
        <dl id="articles"><h3>Wed, 2 Dec 2026 (showing 1 of 2 entries )</h3>
        <dt><a title="Abstract" href="/abs/2612.01188">paper</a></dt>
        <dd><span class="primary-subject">Physics (cond-mat.mes-hall)</span></dd></dl>"""
        archive = Archive()
        archive.get = Mock(return_value=page)
        with self.assertRaisesRegex(ValueError, "Duplicate"):
            archive.listing("cond-mat.mes-hall", "recent")
