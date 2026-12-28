"""Direct unit tests for extractor.surreal.surreal_tenant_scope visibility predicates."""

from django.test import SimpleTestCase

from extractor.surreal.surreal_tenant_scope import (
    anonymous_document_visibility_q,
    document_visibility_q,
    surreal_document_visibility_clause,
    surreal_public_clause,
)


class SurrealVisibilityClauseTests(SimpleTestCase):
    def test_default_param(self):
        clause = surreal_document_visibility_clause()
        self.assertEqual(clause, "((uploaded_by_id = $user_id AND $user_id != '') OR is_public = true)")

    def test_custom_param(self):
        clause = surreal_document_visibility_clause("actor")
        self.assertIn("$actor", clause)
        self.assertNotIn("$user_id", clause)

    def test_clause_is_parenthesized(self):
        self.assertTrue(surreal_document_visibility_clause().startswith("("))
        self.assertTrue(surreal_document_visibility_clause().endswith(")"))


class SurrealPublicClauseTests(SimpleTestCase):
    def test_public_clause_is_is_public_only(self):
        self.assertEqual(surreal_public_clause(), "is_public = true")


class DocumentVisibilityQTests(SimpleTestCase):
    def test_q_covers_owned_and_public(self):
        q = document_visibility_q("user-1")
        # Q objects expose children; verify both branches exist.
        children = str(q)
        self.assertIn("uploaded_by", children)
        self.assertIn("is_public", children)

    def test_anonymous_q_is_public_only(self):
        children = str(anonymous_document_visibility_q())
        self.assertIn("is_public", children)
        self.assertNotIn("uploaded_by", children)
