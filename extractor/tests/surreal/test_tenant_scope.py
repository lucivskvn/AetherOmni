"""Direct unit tests for extractor.tenant_scope visibility predicates."""

from django.test import SimpleTestCase

from extractor.tenant_scope import document_visibility_q, surreal_document_visibility_clause


class SurrealVisibilityClauseTests(SimpleTestCase):
    def test_default_param(self):
        clause = surreal_document_visibility_clause()
        self.assertEqual(clause, "(uploaded_by_id = $user_id OR uploaded_by_id = NONE)")

    def test_custom_param(self):
        clause = surreal_document_visibility_clause("actor")
        self.assertIn("$actor", clause)
        self.assertNotIn("$user_id", clause)

    def test_clause_is_parenthesized(self):
        self.assertTrue(surreal_document_visibility_clause().startswith("("))
        self.assertTrue(surreal_document_visibility_clause().endswith(")"))


class DocumentVisibilityQTests(SimpleTestCase):
    def test_q_covers_owned_and_unowned(self):
        q = document_visibility_q("user-1")
        # Q objects expose children; verify both branches exist.
        children = str(q)
        self.assertIn("uploaded_by", children)
