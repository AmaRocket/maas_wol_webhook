import json
import os
import subprocess
import sys
import unittest
from io import BytesIO
from unittest.mock import MagicMock, mock_open, patch

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from io import BytesIO
from unittest.mock import Mock

from maas_webhook_2_5_4 import (
    GET_REGEX,
    POST_REGEX,
    HTTPWoL,
    MACHINE_CACHE as machine_cache,
    _read_maas_api_key,
    machine_status,
)


class TestReadMaasApiKey(unittest.TestCase):
    def test_key_read_from_docker_secret_file(self):
        with patch("builtins.open", mock_open(read_data="secret-key\n")):
            self.assertEqual(_read_maas_api_key(), "secret-key")

    @patch.dict(os.environ, {"MAAS_API_KEY": "env-key"}, clear=False)
    def test_key_falls_back_to_env_when_no_secret_file(self):
        with patch("builtins.open", side_effect=OSError("missing")):
            self.assertEqual(_read_maas_api_key(), "env-key")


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


class TestGetIpFromApi(unittest.TestCase):
    """get_ip_from_api must verify the MAC and reuse the cached machine list."""

    def setUp(self):
        self.handler = HTTPWoL.__new__(HTTPWoL)
        self.handler.headers = {"System_id": "abc123"}
        self._reset_cache()

    def tearDown(self):
        self._reset_cache()

    @staticmethod
    def _reset_cache():
        machine_cache["machines"] = None
        machine_cache["timestamp"] = 0.0

    @patch.dict(
        os.environ,
        {
            "MAAS_API_KEY": "consumer:token:secret",
            "MAAS_API_URL": "http://maas:5240/MAAS/api/2.0/machines/",
        },
    )
    @patch("maas_webhook_2_5_4.subprocess.run")
    def test_mac_match_returns_ip(self, mock_run):
        machines = [
            {
                "system_id": "abc123",
                "ip_address": "10.0.0.9",
                "mac_addresses": ["2C:44:FD:2A:0E:2A"],
            }
        ]
        mock_run.return_value = MagicMock(stdout=json.dumps(machines))
        # Case-insensitive MAC comparison against the request path value.
        self.assertEqual(
            self.handler.get_ip_from_api("2c:44:fd:2a:0e:2a"), "10.0.0.9"
        )

    @patch.dict(
        os.environ,
        {
            "MAAS_API_KEY": "consumer:token:secret",
            "MAAS_API_URL": "http://maas:5240/MAAS/api/2.0/machines/",
        },
    )
    @patch("maas_webhook_2_5_4.subprocess.run")
    def test_mac_mismatch_returns_none(self, mock_run):
        machines = [
            {
                "system_id": "abc123",
                "ip_address": "10.0.0.9",
                "mac_addresses": ["aa:bb:cc:dd:ee:ff"],
            }
        ]
        mock_run.return_value = MagicMock(stdout=json.dumps(machines))
        self.assertIsNone(self.handler.get_ip_from_api("2c:44:fd:2a:0e:2a"))

    @patch.dict(
        os.environ,
        {
            "MAAS_API_KEY": "consumer:token:secret",
            "MAAS_API_URL": "http://maas:5240/MAAS/api/2.0/machines/",
        },
    )
    @patch("maas_webhook_2_5_4.subprocess.run")
    def test_machine_list_is_cached(self, mock_run):
        machines = [
            {
                "system_id": "abc123",
                "ip_address": "10.0.0.9",
                "mac_addresses": ["2c:44:fd:2a:0e:2a"],
            }
        ]
        mock_run.return_value = MagicMock(stdout=json.dumps(machines))
        self.assertEqual(
            self.handler.get_ip_from_api("2c:44:fd:2a:0e:2a"), "10.0.0.9"
        )
        # Second request within the TTL must reuse the cache: no new fetch.
        self.assertEqual(
            self.handler.get_ip_from_api("2c:44:fd:2a:0e:2a"), "10.0.0.9"
        )
        self.assertEqual(mock_run.call_count, 1)

    @patch.dict(
        os.environ,
        {
            "MAAS_API_KEY": "consumer:token:secret",
            "MAAS_API_URL": "http://maas:5240/MAAS/api/2.0/machines/",
        },
    )
    @patch("maas_webhook_2_5_4.subprocess.run")
    def test_stale_cache_served_on_refresh_failure(self, mock_run):
        machines = [
            {
                "system_id": "abc123",
                "ip_address": "10.0.0.9",
                "mac_addresses": ["2c:44:fd:2a:0e:2a"],
            }
        ]
        mock_run.return_value = MagicMock(stdout=json.dumps(machines))
        self.handler.get_ip_from_api("2c:44:fd:2a:0e:2a")
        # Expire the cache, then make the refresh fail.
        machine_cache["timestamp"] = 0.0
        mock_run.side_effect = subprocess.CalledProcessError(1, "curl")
        self.assertEqual(
            self.handler.get_ip_from_api("2c:44:fd:2a:0e:2a"), "10.0.0.9"
        )

    @patch.dict(
        os.environ,
        {
            "MAAS_API_KEY": "consumer:token:secret",
            "MAAS_API_URL": "http://maas:5240/MAAS/api/2.0/machines/",
        },
    )
    @patch("maas_webhook_2_5_4.subprocess.run")
    def test_unknown_system_id_returns_none(self, mock_run):
        mock_run.return_value = MagicMock(stdout="[]")
        self.assertIsNone(self.handler.get_ip_from_api("2c:44:fd:2a:0e:2a"))

    def test_check_status_and_stop_pass_mac(self):
        # Both call sites must forward the MAC so the cross-check is enforced.
        src = os.path.join(os.path.dirname(__file__), "..", "maas_webhook_2_5_4.py")
        with open(src) as f:
            source = f.read()
        self.assertIn("self.get_ip_from_api(mac_address)", source)


if __name__ == "__main__":
    unittest.main()
