# Copyright (c) 2026 KORDA Contributors.
#
# This file is part of KORDA.
#
# KORDA is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# KORDA is distributed in the hope that it will be useful,
# but WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
# GNU Affero General Public License for more details.
#
# You should have received a copy of the GNU Affero General Public License
# along with KORDA.  If not, see <https://www.gnu.org/licenses/>.

"""Cache-privacy regression pins: tenant-data GET endpoints must emit the
never_cache directive set so shared/intercepting caches and shared-device
browser history cannot replay authenticated content (consistency with the
dashboard/document-detail standard)."""

from __future__ import annotations

from unittest.mock import patch

from django.contrib.auth.models import User
from django.test import TestCase
from django.test.client import Client
from django.urls import reverse

NEVER_CACHE_DIRECTIVES = ("no-cache", "no-store", "must-revalidate", "private")


def _assert_never_cache(test_case: TestCase, response) -> None:
    cache_control = response.get("Cache-Control", "")
    for directive in NEVER_CACHE_DIRECTIVES:
        test_case.assertIn(directive, cache_control)


class CachePrivacyHeaderTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(username="cachepinuser", password="Password123!")
        self.client: Client = Client()
        self.client.force_login(self.user)

    def test_audit_logs_html_never_cached(self):
        response = self.client.get(reverse("audit_logs"))
        self.assertEqual(response.status_code, 200)
        _assert_never_cache(self, response)

    def test_compile_markdown_json_never_cached(self):
        with (
            patch(
                "extractor.views.view_common.consume_distributed_rate_limit_slot",
                return_value=True,
            ),
            patch("extractor.surreal_db.list_crystals_with_anchors", return_value=[]),
            patch(
                "extractor.documents.markdown_compiler.compile_markdown_bundles",
                return_value=["# Bundle\ncontent"],
            ),
        ):
            response = self.client.get(reverse("compile_markdown"))
        self.assertEqual(response.status_code, 200)
        _assert_never_cache(self, response)

    def test_rag_search_json_never_cached(self):
        with (
            patch(
                "extractor.views.view_common.consume_distributed_rate_limit_slot",
                return_value=True,
            ),
            patch("extractor.views.view_common.is_budget_exceeded", return_value=False),
            patch(
                "extractor.views.view_rag.query_semantic_knowledge_rag",
                return_value={"answer": "ans", "sources": []},
            ),
        ):
            response = self.client.get(reverse("rag_search"), {"q": "hello"}, HTTP_X_REQUESTED_WITH="fetch")
        self.assertEqual(response.status_code, 200)
        _assert_never_cache(self, response)
