from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from scripts.ops.migrate_surreal_namespace import _RECORD_ID_VALUE, SurrealNamespaceMigrator


class MigrateSurrealNamespaceTestCase(SimpleTestCase):
    """Unit tests verifying SurrealDB namespace migration logic and record reconciliation."""

    def setUp(self):
        self.migrator = SurrealNamespaceMigrator(
            surreal_url="http://localhost:8001",
            user="root",
            password="root",
            db_name="extractor",
            source_ns="aetheromni",
            target_ns="korda",
        )

    @patch("scripts.ops.migrate_surreal_namespace.httpx.Client")
    def test_count_records(self, mock_client_cls):
        mock_client = MagicMock()
        mock_client.__enter__.return_value = mock_client
        mock_resp = MagicMock()
        mock_resp.json.return_value = [{"result": [{"count": 42}], "status": "OK"}]
        mock_resp.raise_for_status.return_value = None
        mock_client.post.return_value = mock_resp
        mock_client_cls.return_value = mock_client

        count = self.migrator.count_records("aetheromni", "documents")
        self.assertEqual(count, 42)

    @patch.object(SurrealNamespaceMigrator, "count_records")
    @patch.object(SurrealNamespaceMigrator, "_execute_sql")
    def test_migrate_table_data(self, mock_exec, mock_count):
        # 10 records in source, 10 in destination after migration
        mock_count.side_effect = [2, 2]
        mock_exec.return_value = [
            {
                "result": [
                    {"id": "documents:doc1", "title": "Doc 1"},
                    {"id": "documents:doc2", "title": "Doc 2"},
                ],
                "status": "OK",
            }
        ]

        migrated = self.migrator.migrate_table_data("documents", batch_size=10, dry_run=False)
        self.assertEqual(migrated, 2)
        self.assertTrue(mock_exec.called)

    @patch.object(SurrealNamespaceMigrator, "count_records")
    def test_dry_run_does_not_execute_writes(self, mock_count):
        mock_count.return_value = 5
        migrated = self.migrator.migrate_table_data("chunks", dry_run=True)
        self.assertEqual(migrated, 5)

    def test_build_batch_statements_preserves_record_id_and_datetime_type(self):
        statements = self.migrator._build_batch_statements(
            "documents",
            [{"id": "documents:doc1", "title": "Doc 1", "created_at": "2026-01-02T03:04:05Z"}],
        )

        self.assertEqual(len(statements), 1)
        self.assertTrue(statements[0].startswith("UPSERT documents:doc1 MERGE {"))
        self.assertIn('title: "Doc 1"', statements[0])
        self.assertIn('created_at: type::datetime("2026-01-02T03:04:05Z")', statements[0])
        self.assertNotIn("id:", statements[0])

    def test_build_batch_statements_creates_record_without_id(self):
        statements = self.migrator._build_batch_statements("documents", [{"title": "untracked"}])

        self.assertEqual(statements, ['CREATE documents CONTENT {title: "untracked"};'])

    def test_build_batch_statements_relation_uses_idempotent_relate(self):
        statements = self.migrator._build_batch_statements(
            "anchored_in",
            [
                {
                    "id": "anchored_in:edge1",
                    "in": "anchor:a1",
                    "out": "source:s1",
                    "extracted_at": "2026-01-02T03:04:05Z",
                }
            ],
        )

        self.assertEqual(len(statements), 1)
        self.assertIn("SELECT VALUE id FROM anchored_in", statements[0])
        self.assertIn("WHERE `in` = anchor:a1 AND `out` = source:s1", statements[0])
        self.assertIn("RELATE anchor:a1->anchored_in->source:s1", statements[0])
        self.assertIn('extracted_at: type::datetime("2026-01-02T03:04:05Z")', statements[0])
        self.assertNotIn('"in"', statements[0])

    def test_record_id_validation_remains_ascii_while_using_concise_classes(self):
        self.assertIsNotNone(_RECORD_ID_VALUE.fullmatch("documents:doc-1_2"))
        self.assertIsNotNone(_RECORD_ID_VALUE.fullmatch("attempt:`7:sess:item`"))
        self.assertIsNotNone(_RECORD_ID_VALUE.fullmatch("anchor:`u1:doc:v1:0`"))
        self.assertIsNone(_RECORD_ID_VALUE.fullmatch("documents:café"))
        self.assertIsNone(_RECORD_ID_VALUE.fullmatch("attempt:`7:sess:item`;DELETE"))
        self.assertIsNone(_RECORD_ID_VALUE.fullmatch("attempt:`7 sess`"))

    def test_build_batch_statements_rejects_unsafe_ids(self):
        with self.assertRaises(ValueError):
            self.migrator._build_batch_statements("documents", [{"id": "documents:bad;DELETE"}])
        with self.assertRaises(ValueError):
            self.migrator._build_batch_statements("anchored_in", [{"in": "anchor:a1;DELETE", "out": "source:s1"}])
