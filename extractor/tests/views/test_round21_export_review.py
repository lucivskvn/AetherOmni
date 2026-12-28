"""Round-21 #635 review-response regression pins.

Thread 2: the refund targets the backend the reservation actually landed in.
Thread 3: the refund lapses once the window elapsed — deleting then would
kill a replacement request's fresh window.
Thread 1: the preview scans the capped headroom beyond the first `limit`
chunks, so front-matter-thin documents do not falsely fail no-pairs.
"""

import time
from unittest import mock

from django.test import SimpleTestCase

from extractor.views.view_exports import _ExportReservation, _refund_export_rate_limit


class Round21RefundBackendPin(SimpleTestCase):
    def test_surreal_reservation_refunds_surreal_not_cache(self):
        reservation = _ExportReservation("surreal", "u-key", "ip-key", time.monotonic())
        with (
            mock.patch("extractor.surreal.surreal_rate_limit.release_rate_limit_window") as rel,
            mock.patch("django.core.cache.cache.delete") as cdel,
        ):
            _refund_export_rate_limit(None, reservation)
        self.assertEqual(rel.call_count, 2)
        cdel.assert_not_called()

    def test_cache_reservation_refunds_cache_not_surreal(self):
        reservation = _ExportReservation("cache", "u-key", "ip-key", time.monotonic())
        with (
            mock.patch("extractor.surreal.surreal_rate_limit.release_rate_limit_window") as rel,
            mock.patch("django.core.cache.cache.delete") as cdel,
        ):
            _refund_export_rate_limit(None, reservation)
        rel.assert_not_called()
        self.assertEqual(cdel.call_count, 2)

    def test_elapsed_window_lapses_refund(self):
        """A refund arriving past expiry must not touch either backend — the
        keys may now hold a replacement request's fresh window."""
        stale = time.monotonic() - 61
        reservation = _ExportReservation("cache", "u-key", "ip-key", stale)
        with (
            mock.patch("extractor.surreal.surreal_rate_limit.release_rate_limit_window") as rel,
            mock.patch("django.core.cache.cache.delete") as cdel,
        ):
            _refund_export_rate_limit(None, reservation)
        rel.assert_not_called()
        cdel.assert_not_called()

    def test_unexpired_window_still_refunds(self):
        fresh = time.monotonic() - 30
        reservation = _ExportReservation("cache", "u-key", "ip-key", fresh)
        with mock.patch("django.core.cache.cache.delete") as cdel:
            _refund_export_rate_limit(None, reservation)
        self.assertEqual(cdel.call_count, 2)


class Round21PreviewHeadroomPin(SimpleTestCase):
    def test_preview_scans_beyond_limit_chunks_within_cap(self):
        """Front-matter chunks too thin to pair must not mask substantive
        chunks sitting just beyond the first `limit` rows."""
        from extractor.documents.export_generators import _collect_pairs_for_document

        thin = {"content": "x", "chunk_index": 0}
        substantive = {"content": "word " * 200, "chunk_index": 1}
        doc = mock.Mock()
        doc.title = "T"
        doc.author = "A"
        doc.language = "en"
        chunks = [thin] * 30 + [substantive] * 10
        with mock.patch("extractor.documents.export_generators._get_doc_chunks", return_value=chunks):
            pairs = _collect_pairs_for_document(doc, limit=25, current_count=0, read_cap=100)
        # Pre-fix the scan stopped at chunk 25 — all thin, zero pairs. The
        # headroom scan reaches the substantive rows.
        self.assertGreater(len(pairs), 0)
