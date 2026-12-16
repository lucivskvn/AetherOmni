"""Direct unit tests for extractor.gcp.gcs bucket resolution."""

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


class _MetadataLikeCreds:
    """Stand-in for Cloud Run metadata credentials: token-bearing, no private-key signer."""

    valid = True
    token = "ambient-token"
    service_account_email = "runtime@proj.iam.gserviceaccount.com"

    def refresh(self, request):
        return None


class GenerateSignedUrlImpersonationTests(SimpleTestCase):
    def _client_with_metadata_creds(self):
        mock_client = MagicMock()
        mock_client._credentials = _MetadataLikeCreds()
        mock_blob = mock_client.bucket.return_value.blob.return_value
        mock_blob.generate_signed_url.return_value = "https://storage.googleapis.com/signed"
        return mock_client, mock_blob

    def test_impersonated_token_is_preferred_for_signing(self):
        mock_client, mock_blob = self._client_with_metadata_creds()
        impersonated = MagicMock()
        impersonated.token = "impersonated-token"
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
