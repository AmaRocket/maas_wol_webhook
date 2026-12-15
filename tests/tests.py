import json
import os
import subprocess
import sys
import unittest
from io import BytesIO
from unittest.mock import MagicMock, patch

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from io import BytesIO
from unittest.mock import Mock

from maas_webhook_2_5_4 import GET_REGEX, POST_REGEX, HTTPWoL, machine_status


class TestHTTPWoL(unittest.TestCase):
    @patch.dict(os.environ, {"MAAS_API_KEY": os.getenv("MAAS_API_KEY")})
    def setUp(self):
        self.handler = HTTPWoL
        self.handler.username = None
        self.handler.password = None
        self.handler.token = None

    def mock_request(self, path, method="GET", headers=None):
        headers = headers or {}
        request = MagicMock()
        request.path = path
        request.command = method
        request.headers = headers
        request.wfile = BytesIO()
        return request

    @patch("maas_webhook_2_5_4.os.getenv")
    def test_authentication_with_token(self, mock_getenv):
        mock_server = Mock()
        mock_request = Mock()
        mock_request.makefile = Mock(return_value=BytesIO(b"GET /path HTTP/1.1\r\n"))

        handler = self.handler(mock_request, ("127.0.0.1", 12345), mock_server)

        handler.headers = {"Authorization": "Bearer valid_token"}
        handler.wfile = BytesIO()

        handler.token = "valid_token"

        authenticated = handler._authenticate()
        self.assertTrue(authenticated, "Authentication with a valid token should pass")

    def test_regex_get(self):
        match = GET_REGEX.match("/2c:44:fd:2a:0e:2a/")
        self.assertIsNotNone(match, "GET regex should match valid MAC path")
        self.assertEqual(match.group("MAC"), "2c:44:fd:2a:0e:2a")

    def test_regex_post_start(self):
        match = POST_REGEX.match("/2c:44:fd:2a:0e:2a/?op=start")
        self.assertIsNotNone(match, "POST regex should match valid MAC and start op")
        self.assertEqual(match.group("MAC"), "2c:44:fd:2a:0e:2a")
        self.assertEqual(match.group("OP"), "start")

    def test_regex_post_stop(self):
        match = POST_REGEX.match("/2c:44:fd:2a:0e:2a/?op=stop")
        self.assertIsNotNone(match, "POST regex should match valid MAC and stop op")
        self.assertEqual(match.group("MAC"), "2c:44:fd:2a:0e:2a")
        self.assertEqual(match.group("OP"), "stop")


class TestMacSystemIdCrossCheck(unittest.TestCase):
    """get_ip_from_api must only resolve IPs for machines that own the MAC."""

    def _handler(self):
        handler = HTTPWoL.__new__(HTTPWoL)
        handler.headers = {"System_id": "abc123"}
        return handler

    @patch.dict(
        os.environ,
        {
            "MAAS_API_KEY": "consumer:token:secret",
            "MAAS_API_URL": "http://maas:5240/MAAS/api/2.0/machines/",
        },
    )
    @patch("maas_webhook_2_5_4.subprocess.run")
    def test_mac_mismatch_yields_no_ip(self, mock_run):
        # jq returns nothing when the MAC does not belong to the system_id.
        mock_run.return_value = MagicMock(stdout="")
        handler = self._handler()
        ip = handler.get_ip_from_api("2c:44:fd:2a:0e:2a")
        self.assertIsNone(ip)
        # The jq filter must contain the MAC cross-check select clause.
        command = mock_run.call_args[0][0]
        self.assertIn("ascii_downcase", command)
        self.assertIn("2c:44:fd:2a:0e:2a", command)

    @patch.dict(
        os.environ,
        {
            "MAAS_API_KEY": "consumer:token:secret",
            "MAAS_API_URL": "http://maas:5240/MAAS/api/2.0/machines/",
        },
    )
    @patch("maas_webhook_2_5_4.subprocess.run")
    def test_mac_match_returns_ip(self, mock_run):
        mock_run.return_value = MagicMock(stdout="10.0.0.9\n")
        handler = self._handler()
        ip = handler.get_ip_from_api("2c:44:fd:2a:0e:2a")
        self.assertEqual(ip, "10.0.0.9")

    @patch.dict(
        os.environ,
        {
            "MAAS_API_KEY": "consumer:token:secret",
            "MAAS_API_URL": "http://maas:5240/MAAS/api/2.0/machines/",
        },
    )
    @patch("maas_webhook_2_5_4.subprocess.run")
    def test_missing_mac_skips_cross_check(self, mock_run):
        # Without a MAC argument the filter must not be added (legacy behavior).
        mock_run.return_value = MagicMock(stdout="10.0.0.9\n")
        handler = self._handler()
        ip = handler.get_ip_from_api()
        self.assertEqual(ip, "10.0.0.9")
        command = mock_run.call_args[0][0]
        self.assertNotIn("ascii_downcase", command)

    def test_check_status_and_stop_pass_mac(self):
        # Both call sites must forward the MAC so the cross-check is enforced.
        src = os.path.join(os.path.dirname(__file__), "..", "maas_webhook_2_5_4.py")
        with open(src) as f:
            source = f.read()
        self.assertIn("self.get_ip_from_api(mac_address)", source)


if __name__ == "__main__":
    unittest.main()
