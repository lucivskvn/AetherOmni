from unittest.mock import MagicMock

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
