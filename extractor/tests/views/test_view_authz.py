"""Direct tests for extractor.views.view_authz authorization predicates."""

from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, TestCase

from extractor.views import view_authz


def _request(*, is_staff=False, is_superuser=False, is_authenticated=True, user_id=7, session=None):
    user = SimpleNamespace()
    user.is_staff = is_staff
    user.is_superuser = is_superuser
    user.is_authenticated = is_authenticated
    user.id = user_id
    user.pk = user_id
    return SimpleNamespace(user=user, session=session or {})


class GetRequestActorIdTests(SimpleTestCase):
    @patch("extractor.views.view_authz.is_offline", return_value=True)
    def test_offline_returns_django_pk(self, _mock):
        self.assertEqual(view_authz.get_request_actor_id(_request(user_id=7)), "7")

    @patch("extractor.views.view_authz.is_offline", return_value=False)
    def test_online_prefers_supabase_subject(self, _mock):
        req = _request(session={"supabase_user_id": "sb-uuid-1"})
        self.assertEqual(view_authz.get_request_actor_id(req), "sb-uuid-1")

    @patch("extractor.views.view_authz.is_offline", return_value=False)
    def test_online_missing_subject_fails_closed(self, _mock):
        req = _request(session={})
        self.assertEqual(view_authz.get_request_actor_id(req), "")

    def test_unauthenticated_returns_empty(self):
        req = _request(is_authenticated=False)
        self.assertEqual(view_authz.get_request_actor_id(req), "")


class IsDocOwnerOrStaffTests(SimpleTestCase):
    @patch("extractor.views.view_authz.get_request_actor_id", return_value="sb-1")
    def test_staff_always_passes(self, _mock_actor):
        self.assertTrue(view_authz.request_is_doc_owner_or_staff(_request(is_staff=True), {}))
        self.assertTrue(view_authz.request_is_doc_owner_or_staff(_request(is_superuser=True), {}))

    @patch("extractor.views.view_authz.get_request_actor_id", return_value="sb-1")
    def test_owner_match_on_actor_id(self, _mock_actor):
        doc = {"uploaded_by_id": "sb-1"}
        self.assertTrue(view_authz.request_is_doc_owner_or_staff(_request(), doc))

    @patch("extractor.views.view_authz.get_request_actor_id", return_value="sb-1")
    def test_owner_match_on_django_pk_fallback(self, _mock_actor):
        # Offline mode stores the Django pk as uploaded_by_id.
        doc = {"uploaded_by_id": "7"}
        self.assertTrue(view_authz.request_is_doc_owner_or_staff(_request(user_id=7), doc))

    @patch("extractor.views.view_authz.is_offline", return_value=False)
    @patch("extractor.views.view_authz.get_request_actor_id", return_value="sb-1")
    def test_online_numeric_django_pk_owner_does_not_match(self, _mock_actor, _mock_offline):
        doc = {"uploaded_by_id": "7"}
        self.assertFalse(view_authz.request_is_doc_owner_or_staff(_request(user_id=7), doc))

    @patch("extractor.views.view_authz.is_offline", return_value=False)
    @patch("extractor.views.view_authz.get_request_actor_id", return_value="sb-1")
    def test_online_wrapped_user_object_does_not_override_subject_mismatch(self, _mock_actor, _mock_offline):
        user = SimpleNamespace(is_staff=False, is_superuser=False, is_authenticated=True, id=7, pk=7)
        doc = SimpleNamespace(uploaded_by_id="7", uploaded_by=user)
        req = _request(user_id=7)
        req.user = user
        self.assertFalse(view_authz.request_is_doc_owner_or_staff(req, doc))

    @patch("extractor.views.view_authz.get_request_actor_id", return_value="sb-1")
    def test_other_tenant_denied(self, _mock_actor):
        doc = {"uploaded_by_id": "sb-other"}
        self.assertFalse(view_authz.request_is_doc_owner_or_staff(_request(), doc))

    @patch("extractor.views.view_authz.get_request_actor_id", return_value="sb-1")
    def test_wrapped_doc_uploaded_by_user_object(self, _mock_actor):
        user = SimpleNamespace(is_staff=False, is_superuser=False, is_authenticated=True, id=7, pk=7)
        doc = SimpleNamespace(uploaded_by_id="sb-other", uploaded_by=user)
        # uploaded_by_id doesn't match, but uploaded_by == request.user does.
        req = _request(user_id=99)
        req.user = user
        self.assertTrue(view_authz.request_is_doc_owner_or_staff(req, doc))

    @patch("extractor.views.view_authz.get_request_actor_id", return_value="sb-1")
    def test_wrapped_doc_no_match_denied(self, _mock_actor):
        doc = SimpleNamespace(uploaded_by_id="sb-other", uploaded_by=SimpleNamespace(id=1))
        self.assertFalse(view_authz.request_is_doc_owner_or_staff(_request(user_id=7), doc))

    @patch("extractor.views.view_authz.get_request_actor_id", return_value="sb-1")
    def test_unowned_doc_denied_without_flag(self, _mock_actor):
        self.assertFalse(view_authz.request_is_doc_owner_or_staff(_request(), {}))


class GetAuthorizedWrappedDocTests(SimpleTestCase):
    @patch("extractor.views.view_authz.wrap_surreal_doc", side_effect=lambda d, m: d)
    @patch("extractor.views.view_authz.build_users_map", return_value={})
    @patch("extractor.surreal_db.get_document")
    def test_missing_doc_returns_unauthorized(self, mock_get, _mock_map, _mock_wrap):
        mock_get.return_value = None
        raw, doc, auth, users = view_authz.get_authorized_wrapped_doc(_request(), "d1")
        self.assertEqual((raw, doc, auth, users), (None, None, False, {}))

    @patch("extractor.views.view_authz.request_is_doc_owner_or_staff", return_value=True)
    @patch("extractor.views.view_authz.wrap_surreal_doc", side_effect=lambda d, m: {"wrapped": d})
    @patch("extractor.views.view_authz.build_users_map", return_value={"u": 1})
    @patch("extractor.surreal_db.get_document")
    def test_owner_gets_wrapped_doc(self, mock_get, mock_map, _mock_wrap, _mock_authz):
        raw = {"id": "documents:1", "uploaded_by_id": "sb-1"}
        mock_get.return_value = raw
        req = _request()
        out_raw, out_doc, auth, users = view_authz.get_authorized_wrapped_doc(req, "d1")
        self.assertIs(out_raw, raw)
        self.assertEqual(out_doc, {"wrapped": raw})
        self.assertTrue(auth)
        self.assertEqual(users, {"u": 1})
        # users_map built with owner id + request user fallback.
        mock_map.assert_called_once_with(["sb-1"], fallback_user=req.user)

    @patch("extractor.views.view_authz.request_is_doc_owner_or_staff", return_value=False)
    @patch("extractor.views.view_authz.wrap_surreal_doc", side_effect=lambda d, m: d)
    @patch("extractor.views.view_authz.build_users_map", return_value={})
    @patch("extractor.surreal_db.get_document")
    def test_allow_public_grants_only_flagged_corpus(self, mock_get, _mock_map, _mock_wrap, _mock_authz):
        # Public = is_public flag recorded. A doc owned by another tenant must
        # NOT enter the shared corpus without the flag, and an ownerless doc
        # without is_public is private — ownerless alone never widens access.
        req = _request()
        mock_get.return_value = {"id": "documents:2", "is_public": True}
        _, _, auth, _ = view_authz.get_authorized_wrapped_doc(req, "d2", allow_public=True)
        self.assertTrue(auth)

        mock_get.return_value = {"id": "documents:3", "uploaded_by_id": "sb-other", "is_public": True}
        _, _, auth, _ = view_authz.get_authorized_wrapped_doc(req, "d3", allow_public=True)
        self.assertTrue(auth)

        mock_get.return_value = {"id": "documents:4", "uploaded_by_id": "sb-other"}
        _, _, auth, _ = view_authz.get_authorized_wrapped_doc(req, "d4", allow_public=True)
        self.assertFalse(auth)

        mock_get.return_value = {"id": "documents:5"}  # ownerless but not public
        _, _, auth, _ = view_authz.get_authorized_wrapped_doc(req, "d5", allow_public=True)
        self.assertFalse(auth)


class AuthorizedWrappedDocTest(TestCase):
    """allow_public must key off the recorded is_public flag, not user resolution."""

    def _check(self, uploaded_by_id, is_public=False, allow_public=True):
        from types import SimpleNamespace
        from unittest.mock import patch

        from extractor.views import view_common

        request = SimpleNamespace(user=SimpleNamespace(is_authenticated=True, is_staff=False, is_superuser=False, id=1))
        raw = {"doc_uuid": "doc-1", "uploaded_by_id": uploaded_by_id, "is_public": is_public, "title": "Secret"}
        with patch("extractor.surreal_db.get_document", return_value=raw):
            return view_common.get_authorized_wrapped_doc(request, "doc-1", allow_public=allow_public)

    def test_other_tenants_doc_is_not_treated_as_public(self):
        """Regression: an owner id that cannot resolve to a Django user must NOT
        count as 'public' — otherwise allow_public exposes it to everyone."""
        _raw, _doc, is_authorized, _ = self._check("other-tenant-uuid")
        self.assertFalse(is_authorized)

    def test_genuinely_public_doc_still_viewable(self):
        _raw, _doc, is_authorized, _ = self._check(None, is_public=True)
        self.assertTrue(is_authorized)

    def test_unowned_private_doc_denied(self):
        _raw, _doc, is_authorized, _ = self._check(None, is_public=False)
        self.assertFalse(is_authorized)

    def test_owner_doc_viewable(self):
        # Offline actor id is str(user.id) == "1"
        _raw, _doc, is_authorized, _ = self._check("1")
        self.assertTrue(is_authorized)
