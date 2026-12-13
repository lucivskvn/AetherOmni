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
