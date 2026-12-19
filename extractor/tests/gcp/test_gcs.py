"""Direct unit tests for extractor.gcp.gcs bucket resolution."""

from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock, patch

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, override_settings

from extractor.gcp import gcs


class GenerateSignedUrlTests(SimpleTestCase):
    def test_generation_is_included_in_signed_url_request(self):
        mock_client = MagicMock()
        mock_blob = mock_client.bucket.return_value.blob.return_value
        mock_blob.generate_signed_url.return_value = "https://storage.googleapis.com/signed"
        with patch.object(gcs, "get_storage_client", return_value=mock_client):
            result = gcs.generate_v4_signed_url("gs://bucket/path/object.pdf", generation=12345)
        self.assertEqual(result, "https://storage.googleapis.com/signed")
        kwargs = mock_blob.generate_signed_url.call_args.kwargs
        self.assertEqual(kwargs["generation"], "12345")
        self.assertEqual(kwargs["version"], "v4")
        self.assertEqual(kwargs["method"], "GET")


class GenerateSignedUrlStrictTests(SimpleTestCase):
    """strict=True must classify failures by type so consumers can choose
    retry semantics deliberately instead of looping a generic RuntimeError."""

    def test_malformed_uri_raises_value_error(self):
        with self.assertRaises(ValueError):
            gcs.generate_v4_signed_url("not-a-gs-uri", strict=True)
        with self.assertRaises(ValueError):
            gcs.generate_v4_signed_url("gs://bucketonly", strict=True)

    def test_malformed_uri_returns_none_without_strict(self):
        self.assertIsNone(gcs.generate_v4_signed_url("not-a-gs-uri"))
        self.assertIsNone(gcs.generate_v4_signed_url("gs://bucketonly"))

    def test_forbidden_raises_signing_configuration_error(self):
        from google.api_core.exceptions import Forbidden

        mock_client = MagicMock()
        mock_blob = mock_client.bucket.return_value.blob.return_value
        mock_blob.generate_signed_url.side_effect = Forbidden("signBlob denied")
        with (
            patch.object(gcs, "get_storage_client", return_value=mock_client),
            self.assertRaises(gcs.SigningConfigurationError),
        ):
            gcs.generate_v4_signed_url("gs://bucket/path/object.pdf", generation=1, strict=True)

    def test_transient_raises_signing_unavailable_error(self):
        mock_client = MagicMock()
        mock_blob = mock_client.bucket.return_value.blob.return_value
        mock_blob.generate_signed_url.side_effect = ConnectionError("network unreachable")
        with (
            patch.object(gcs, "get_storage_client", return_value=mock_client),
            self.assertRaises(gcs.SigningUnavailableError),
        ):
            gcs.generate_v4_signed_url("gs://bucket/path/object.pdf", generation=1, strict=True)

    def test_non_strict_still_returns_none_on_failure(self):
        mock_client = MagicMock()
        mock_blob = mock_client.bucket.return_value.blob.return_value
        mock_blob.generate_signed_url.side_effect = ConnectionError("network unreachable")
        with patch.object(gcs, "get_storage_client", return_value=mock_client):
            self.assertIsNone(gcs.generate_v4_signed_url("gs://bucket/path/object.pdf", generation=1))


class _MetadataLikeCreds:
    """Stand-in for Cloud Run metadata credentials: token-bearing, no private-key signer."""

    valid = True
    token = "ambient-token"
    service_account_email = "runtime@proj.iam.gserviceaccount.com"

    def refresh(self, request):
        return None


class _FakeImpersonatedCreds:
    """Behavioral stand-in for impersonated credentials.

    Mirrors the real lifecycle: constructed token-less and invalid, refresh()
    mints a one-hour token. This shape is what makes the cache regression pin
    decisive — uncached signing refreshes on every single call.
    """

    def __init__(self, token=None):
        self._minted_token = token or "impersonated-token"
        self.token = None
        self.valid = False
        self.expiry = None
        self.refresh_count = 0

    def refresh(self, request):
        self.refresh_count += 1
        self.token = self._minted_token
        self.valid = True
        self.expiry = datetime.now(UTC) + timedelta(seconds=3600)


class GenerateSignedUrlImpersonationTests(SimpleTestCase):
    def setUp(self):
        # The impersonation cache is module-global; leftover entries would leak
        # tokens across tests and defeat per-test patching.
        gcs._IMPERSONATED_CACHE.clear()

    def tearDown(self):
        gcs._IMPERSONATED_CACHE.clear()

    def _client_with_metadata_creds(self):
        mock_client = MagicMock()
        mock_client._credentials = _MetadataLikeCreds()
        mock_blob = mock_client.bucket.return_value.blob.return_value
        mock_blob.generate_signed_url.return_value = "https://storage.googleapis.com/signed"
        return mock_client, mock_blob

    def test_impersonated_token_is_preferred_for_signing(self):
        mock_client, mock_blob = self._client_with_metadata_creds()
        impersonated = _FakeImpersonatedCreds()
        with (
            patch.object(gcs, "get_storage_client", return_value=mock_client),
            patch("google.auth.impersonated_credentials.Credentials", return_value=impersonated) as mock_imp_cls,
        ):
            result = gcs.generate_v4_signed_url("gs://bucket/path/object.pdf", generation=1)
        kwargs = mock_blob.generate_signed_url.call_args.kwargs
        self.assertEqual(kwargs["access_token"], "impersonated-token")
        self.assertEqual(kwargs["service_account_email"], "runtime@proj.iam.gserviceaccount.com")
        mock_imp_cls.assert_called_once()
        imp_kwargs = mock_imp_cls.call_args.kwargs
        self.assertEqual(imp_kwargs["target_principal"], "runtime@proj.iam.gserviceaccount.com")
        self.assertIn("cloud-platform", imp_kwargs["target_scopes"][0])
        self.assertEqual(result, "https://storage.googleapis.com/signed")

    def test_fallback_to_ambient_token_when_impersonation_fails(self):
        mock_client, mock_blob = self._client_with_metadata_creds()
        with (
            patch.object(gcs, "get_storage_client", return_value=mock_client),
            patch("google.auth.impersonated_credentials.Credentials", side_effect=Exception("no token creator")),
        ):
            result = gcs.generate_v4_signed_url("gs://bucket/path/object.pdf", generation=1)
        kwargs = mock_blob.generate_signed_url.call_args.kwargs
        # The ambient-token fallback must survive impersonation failure so
        # environments where self-impersonation is authorized degrade nowhere.
        self.assertEqual(kwargs["access_token"], "ambient-token")
        self.assertEqual(result, "https://storage.googleapis.com/signed")

    def test_second_signing_reuses_cached_token_without_refresh(self):
        """Per-call generateAccessToken minting amplified one quiz grading into
        dozens of blocking IAM round-trips; the cache must serve repeat signs."""
        mock_client, _mock_blob = self._client_with_metadata_creds()
        impersonated = _FakeImpersonatedCreds()
        with (
            patch.object(gcs, "get_storage_client", return_value=mock_client),
            patch("google.auth.impersonated_credentials.Credentials", return_value=impersonated) as mock_imp_cls,
        ):
            gcs.generate_v4_signed_url("gs://bucket/path/a.pdf", generation=1)
            gcs.generate_v4_signed_url("gs://bucket/path/b.pdf", generation=2)
        self.assertEqual(mock_imp_cls.call_count, 1)
        # Exactly one mint across both signings — the uncached implementation
        # refreshed per call, so two signs meant two IAM round-trips.
        self.assertEqual(impersonated.refresh_count, 1)

    def test_expired_cached_token_is_refreshed(self):
        mock_client, _mock_blob = self._client_with_metadata_creds()
        impersonated = _FakeImpersonatedCreds(token="fresh-token")
        with (
            patch.object(gcs, "get_storage_client", return_value=mock_client),
            patch("google.auth.impersonated_credentials.Credentials", return_value=impersonated),
        ):
            gcs.generate_v4_signed_url("gs://bucket/path/a.pdf", generation=1)
            # Force the cached credential inside the safety margin: the next
            # signing must re-mint rather than hand signBlob a dying token.
            impersonated.expiry = datetime.now(UTC) + timedelta(seconds=60)
            gcs.generate_v4_signed_url("gs://bucket/path/b.pdf", generation=2)
        self.assertEqual(impersonated.refresh_count, 2)


class GetGcsBucketTests(SimpleTestCase):
    @override_settings(GS_BUCKET_NAME=None)
    def test_missing_bucket_raises(self):
        with self.assertRaises(ImproperlyConfigured):
            gcs.get_gcs_bucket()

    @override_settings(GS_BUCKET_NAME="")
    def test_empty_bucket_raises(self):
        with self.assertRaises(ImproperlyConfigured):
            gcs.get_gcs_bucket()

    @override_settings(GS_BUCKET_NAME="test-bucket")
    def test_returns_named_bucket(self):
        mock_client = MagicMock()
        mock_bucket = MagicMock()
        mock_client.bucket.return_value = mock_bucket
        with patch("google.cloud.storage.Client", return_value=mock_client):
            result = gcs.get_gcs_bucket()
        mock_client.bucket.assert_called_once_with("test-bucket")
        self.assertIs(result, mock_bucket)
