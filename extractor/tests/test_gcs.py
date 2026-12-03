"""Direct unit tests for extractor.gcs bucket resolution."""

from unittest.mock import MagicMock, patch

from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, override_settings

from extractor import gcs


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
