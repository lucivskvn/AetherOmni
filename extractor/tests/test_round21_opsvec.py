"""Round-21 OPS/VEC regression pins.

OPS-F2: the reaper consults the per-pass queue snapshot instead of serial
per-row probes, with direct-probe fallback for post-snapshot arrivals.
VEC-F2: memory writes reject wrong-dimensional embeddings at the boundary.
OPS-F5: restore blob-stat failures surface as CommandError guidance.
"""

from unittest import mock

from django.test import SimpleTestCase


class Round21ReaperSnapshotPin(SimpleTestCase):
    def test_snapshot_membership_skips_direct_probe(self):
        """A task present in the pass snapshot answers queued with zero API calls."""
        from extractor.tasks.tasks_maintenance import _reap_has_live_queued_delivery

        doc = {"status": "PENDING", "cloud_task_name": "projects/p/tasks/t-1", "doc_uuid": "d-1"}
        with mock.patch("extractor.tasks.cloud_tasks.document_task_still_queued") as probe:
            result = _reap_has_live_queued_delivery(doc, "PENDING", False, frozenset({"projects/p/tasks/t-1"}))
        self.assertTrue(result)
        probe.assert_not_called()

    def test_snapshot_miss_falls_back_to_direct_probe(self):
        """Just-enqueued tasks created after the listing must probe — never misread as lost."""
        from extractor.tasks.tasks_maintenance import _reap_has_live_queued_delivery

        doc = {"status": "PENDING", "cloud_task_name": "projects/p/tasks/t-new", "doc_uuid": "d-1"}
        with mock.patch("extractor.tasks.cloud_tasks.document_task_still_queued", return_value=True) as probe:
            result = _reap_has_live_queued_delivery(doc, "PENDING", False, frozenset({"projects/p/tasks/t-other"}))
        self.assertTrue(result)
        probe.assert_called_once_with("projects/p/tasks/t-new")

    def test_none_snapshot_probes_everything(self):
        """A failed listing degrades to the pre-snapshot per-row behavior."""
        from extractor.tasks.tasks_maintenance import _reap_has_live_queued_delivery

        doc = {"status": "PENDING", "cloud_task_name": "projects/p/tasks/t-1", "doc_uuid": "d-1"}
        with mock.patch("extractor.tasks.cloud_tasks.document_task_still_queued", return_value=True) as probe:
            result = _reap_has_live_queued_delivery(doc, "PENDING", False, None)
        self.assertTrue(result)
        probe.assert_called_once()


class Round21MemoryDimensionPin(SimpleTestCase):
    def test_wrong_dimension_rejected_at_boundary(self):
        from extractor.surreal.surreal_memory import add_user_memory

        with self.assertRaises(ValueError):
            add_user_memory("u1", "prefers terse answers", [0.1] * 100)

    def test_non_list_rejected_at_boundary(self):
        from extractor.surreal.surreal_memory import add_user_memory

        with self.assertRaises(ValueError):
            add_user_memory("u1", "prefers terse answers", "not-a-vector")
