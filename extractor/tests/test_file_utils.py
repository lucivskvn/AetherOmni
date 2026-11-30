import os
import tempfile
from unittest.mock import MagicMock, patch

from django.test import TestCase

from extractor import file_utils


class FileUtilsTestCase(TestCase):
    """Direct unit tests for file_utils.py functions."""

    def test_get_client_ip_with_x_forwarded_for(self):
        request = MagicMock()
        request.META = {"HTTP_X_FORWARDED_FOR": "192.168.1.1"}
        self.assertEqual(file_utils.get_client_ip(request), "192.168.1.1")

    def test_get_client_ip_with_x_forwarded_for_multiple(self):
        request = MagicMock()
        request.META = {"HTTP_X_FORWARDED_FOR": "203.0.113.5, 10.0.0.1, 127.0.0.1"}
        self.assertEqual(file_utils.get_client_ip(request), "203.0.113.5")

    def test_get_client_ip_with_remote_addr(self):
        request = MagicMock()
        request.META = {"REMOTE_ADDR": "10.0.0.1"}
        self.assertEqual(file_utils.get_client_ip(request), "10.0.0.1")

    def test_get_client_ip_none(self):
        request = MagicMock()
        request.META = {}
        self.assertEqual(file_utils.get_client_ip(request), "127.0.0.1")

    def test_cleanup_stale_temp_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            # Create a mock temporary file
            stale_file = os.path.join(tmp_dir, "korda_test_stale.tmp")
            with open(stale_file, "w") as f:
                f.write("test")
            # Run cleanup with max_age_seconds=-1 to force removal
            removed = file_utils.cleanup_stale_temp_artifacts(temp_dir=tmp_dir, max_age_seconds=-1)
            self.assertEqual(removed, 1)
            self.assertFalse(os.path.exists(stale_file))

    @patch("extractor.llm_gateway.generate_multimodal_vision_ocr")
    def test_extract_pdf_diagrams_with_vision(self, mock_ocr):
        mock_ocr.return_value = "### Diagram Nodes: A -> B"
        res = file_utils.extract_pdf_diagrams_with_vision("/nonexistent/file.pdf")
        self.assertIsInstance(res, str)
