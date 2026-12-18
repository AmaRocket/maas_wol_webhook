import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from email.utils import parsedate_to_datetime
from collections import deque
from io import BytesIO
from unittest.mock import MagicMock, mock_open, patch

import paramiko

sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from io import BytesIO
from unittest.mock import Mock

import maas_webhook_2_5_4
from maas_webhook_2_5_4 import (
    GET_REGEX,
    POST_REGEX,
    HTTPWoL,
    MACHINE_CACHE as machine_cache,
    TofuHostKeyPolicy,
    _drop_pin,
    _machine_last_deployed,
    _pinned_at,
    _rate_limit_buckets,
    _read_maas_api_key,
    _record_pin,
    _ssh_private_key_path,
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
    @patch.dict(os.environ, {"MAAS_API_KEY": os.getenv("MAAS_API_KEY", "")})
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


class TestTofuHostKeyPolicy(unittest.TestCase):
    """Unknown host keys are pinned once; save failures fail closed."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.kh_path = os.path.join(self.tmp, "known_hosts_wol")
        self._orig_pin_db = maas_webhook_2_5_4.SSH_PIN_DB_PATH
        maas_webhook_2_5_4.SSH_PIN_DB_PATH = self.kh_path + ".pins"

    def tearDown(self):
        maas_webhook_2_5_4.SSH_PIN_DB_PATH = self._orig_pin_db
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def _client_with_keys():
        client = MagicMock()
        client._host_keys = paramiko.HostKeys()
        return client

    def test_unknown_key_saved_and_persisted(self):
        client = self._client_with_keys()
        TofuHostKeyPolicy(self.kh_path).missing_host_key(
            client, "10.0.0.9", paramiko.RSAKey.generate(2048)
        )
        self.assertIsNotNone(client._host_keys.lookup("10.0.0.9"))
        # The key survives a reload: this is what pins future connections.
        reloaded = paramiko.HostKeys()
        reloaded.load(self.kh_path)
        self.assertIsNotNone(reloaded.lookup("10.0.0.9"))

    def test_save_failure_fails_closed(self):
        client = self._client_with_keys()
        with patch("builtins.open", side_effect=OSError("read-only")):
            with self.assertRaises(paramiko.SSHException):
                TofuHostKeyPolicy(self.kh_path).missing_host_key(
                    client, "10.0.0.9", paramiko.RSAKey.generate(2048)
                )

    def test_stop_uses_tofu_policy(self):
        # The shutdown path must not fall back to AutoAddPolicy.
        src = os.path.join(os.path.dirname(__file__), "..", "maas_webhook_2_5_4.py")
        with open(src) as f:
            source = f.read()
        self.assertIn("TofuHostKeyPolicy", source)
        self.assertNotIn("set_missing_host_key_policy(paramiko.AutoAddPolicy())", source)
        # The private key file must be referenced, not the .pub file.
        self.assertIn('ssh_key_path = _ssh_private_key_path()', source)
        self.assertIn('id_ed25519"', source)
        self.assertNotIn("id_ed25519.pub", source)


class TestSshPrivateKeySelection(unittest.TestCase):
    def test_dedicated_key_preferred_when_present(self):
        with patch("maas_webhook_2_5_4.os.path.exists", return_value=True):
            self.assertEqual(
                _ssh_private_key_path(), "/root/.ssh/id_ed25519_wol"
            )

    def test_fallback_to_default_key(self):
        with patch("maas_webhook_2_5_4.os.path.exists", return_value=False):
            self.assertEqual(
                _ssh_private_key_path(), "/root/.ssh/id_ed25519"
            )


class TestStopIdempotent(unittest.TestCase):
    """Power-off must succeed when the node is already down: MAAS release
    calls op=stop on machines that may no longer have an IP in MAAS."""

    def _handler(self, check_result):
        handler = HTTPWoL.__new__(HTTPWoL)
        handler.headers = {"System_id": "abc123"}
        handler._check_status = MagicMock(return_value=check_result)
        handler.get_ip_from_api = MagicMock(return_value=None)
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()
        handler.wfile = BytesIO()
        return handler

    def test_stop_unreachable_node_returns_200(self):
        handler = self._handler(check_result=False)
        handler._stop("2c:44:fd:2a:0e:2a")
        self.assertEqual(handler.send_response.call_args[0][0], 200)
        self.assertIn(b"already stopped", handler.wfile.getvalue())
        # No IP resolution must happen once the node is known to be down.
        handler.get_ip_from_api.assert_not_called()

    def test_stop_reachable_node_proceeds(self):
        handler = self._handler(check_result=True)
        handler.get_ip_from_api = MagicMock(return_value="10.0.0.9")
        # Make ssh.connect raise so we stop right after IP resolution.
        with patch("maas_webhook_2_5_4.paramiko.SSHClient") as client_cls:
            client_cls.return_value.connect = MagicMock(
                side_effect=paramiko.SSHException("stop")
            )
            handler._stop("2c:44:fd:2a:0e:2a")
        # The flow proceeded past the already-stopped early return.
        handler.get_ip_from_api.assert_called_once_with("2c:44:fd:2a:0e:2a")
        self.assertEqual(handler.send_response.call_args[0][0], 500)


class TestRateLimiting(unittest.TestCase):
    def setUp(self):
        _rate_limit_buckets.clear()

    def tearDown(self):
        _rate_limit_buckets.clear()

    def _handler(self, ip="10.9.9.9"):
        handler = HTTPWoL.__new__(HTTPWoL)
        handler.client_address = (ip, 12345)
        return handler

    @patch("maas_webhook_2_5_4.RATE_LIMIT_MAX_REQUESTS", 2)
    @patch("maas_webhook_2_5_4.RATE_LIMIT_WINDOW_SECONDS", 10)
    def test_limit_exceeded_after_max_requests(self):
        handler = self._handler()
        self.assertFalse(handler._rate_limited())
        self.assertFalse(handler._rate_limited())
        self.assertTrue(handler._rate_limited())

    @patch("maas_webhook_2_5_4.RATE_LIMIT_MAX_REQUESTS", 2)
    @patch("maas_webhook_2_5_4.RATE_LIMIT_WINDOW_SECONDS", 10)
    def test_clients_are_independent(self):
        flooded = self._handler("10.9.9.1")
        fresh = self._handler("10.9.9.2")
        for _ in range(3):
            flooded._rate_limited()
        self.assertTrue(flooded._rate_limited())
        self.assertFalse(fresh._rate_limited())

    @patch("maas_webhook_2_5_4.RATE_LIMIT_MAX_REQUESTS", 2)
    @patch("maas_webhook_2_5_4.RATE_LIMIT_WINDOW_SECONDS", 10)
    def test_window_expiry_allows_again(self):
        handler = self._handler()
        for _ in range(2):
            handler._rate_limited()
        self.assertTrue(handler._rate_limited())
        # Age out the bucket: the client is allowed again.
        _rate_limit_buckets["10.9.9.9"] = deque([time.time() - 100])
        self.assertFalse(handler._rate_limited())

    def test_health_check_exempt_from_rate_limit(self):
        handler = self._handler("127.0.0.1")
        handler.path = "/health"
        handler.headers = {}
        handler.wfile = BytesIO()
        handler.send_response = MagicMock()
        handler.send_header = MagicMock()
        handler.end_headers = MagicMock()
        # Fill the bucket for this IP: /health must still be served.
        for _ in range(5):
            handler._rate_limited()
        handler.do_GET()
        self.assertIn(b"OK", handler.wfile.getvalue())


class TestHostKeyRotation(unittest.TestCase):
    """A pinned key mismatch is rotated only when MAAS independently shows
    the machine was reinstalled after the pin; anything else fails closed."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.kh_path = os.path.join(self.tmp, "known_hosts_wol")
        self.pins_path = self.kh_path + ".pins"
        self.handler = HTTPWoL.__new__(HTTPWoL)
        self.handler.headers = {"System_id": "abc123"}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _pinned_client(self):
        client = MagicMock()
        client.connect = MagicMock(
            side_effect=paramiko.SSHException(
                "Host key for server '10.0.0.9' does not match: got 'A', expected 'B'"
            )
        )
        return client

    def test_rotation_when_maas_shows_reinstall_after_pin(self):
        with open(self.kh_path, "w") as f:
            f.write("10.0.0.9 ssh-ed25519 stale\n")
        with patch(
            "maas_webhook_2_5_4._pinned_at", return_value=1000.0
        ), patch(
            "maas_webhook_2_5_4._machine_last_deployed", return_value=2000.0
        ), patch(
            "maas_webhook_2_5_4.SSH_KNOWN_HOSTS_PATH", self.kh_path
        ), patch(
            "maas_webhook_2_5_4.paramiko.SSHClient"
        ) as client_cls:
            # First connect raises the mismatch, the post-rotation retry wins.
            fresh = MagicMock()
            fresh.connect = MagicMock()
            client_cls.side_effect = [self._pinned_client(), fresh]
            handler = self.handler
            result = handler._connect_ssh("10.0.0.9", "abc123")
        self.assertIs(result, fresh)
        # The stale entry was removed so TOFU re-pins the new key.
        with open(self.kh_path) as f:
            self.assertEqual(f.read(), "")
        self.assertEqual(client_cls.call_count, 2)

    def test_no_rotation_without_maas_reinstall_evidence(self):
        with open(self.kh_path, "w") as f:
            f.write("10.0.0.9 ssh-ed25519 stale\n")
        with patch(
            "maas_webhook_2_5_4._pinned_at", return_value=1000.0
        ), patch(
            "maas_webhook_2_5_4._machine_last_deployed", return_value=None
        ), patch(
            "maas_webhook_2_5_4.paramiko.SSHClient"
        ) as client_cls:
            client_cls.side_effect = [self._pinned_client()]
            with self.assertRaises(paramiko.SSHException):
                self.handler._connect_ssh("10.0.0.9", "abc123")
        # The stale pin stays: the mismatch is not explained by MAAS.
        with open(self.kh_path) as f:
            self.assertIn("10.0.0.9", f.read())

    def test_no_rotation_when_reinstall_older_than_pin(self):
        with patch(
            "maas_webhook_2_5_4._pinned_at", return_value=2000.0
        ), patch(
            "maas_webhook_2_5_4._machine_last_deployed", return_value=1000.0
        ), patch(
            "maas_webhook_2_5_4.paramiko.SSHClient"
        ) as client_cls:
            client_cls.side_effect = [self._pinned_client()]
            with self.assertRaises(paramiko.SSHException):
                self.handler._connect_ssh("10.0.0.9", "abc123")
        self.assertEqual(client_cls.call_count, 1)

    def test_unrelated_ssh_error_propagates(self):
        with patch(
            "maas_webhook_2_5_4.paramiko.SSHClient"
        ) as client_cls:
            failing = MagicMock()
            failing.connect = MagicMock(
                side_effect=paramiko.SSHException("Authentication failed")
            )
            client_cls.side_effect = [failing]
            with self.assertRaises(paramiko.SSHException):
                self.handler._connect_ssh("10.0.0.9", "abc123")

    def test_drop_pin_keeps_other_hosts(self):
        with open(self.kh_path, "w") as f:
            f.write(
                "10.0.0.9 ssh-ed25519 stale\n"
                "[10.0.0.9]:22 ssh-ed25519 stale2\n"
                "10.0.0.10 ssh-ed25519 keep\n"
            )
        with patch("maas_webhook_2_5_4.SSH_KNOWN_HOSTS_PATH", self.kh_path):
            self.assertTrue(_drop_pin("10.0.0.9"))
        with open(self.kh_path) as f:
            remaining = f.read()
        self.assertNotIn("10.0.0.9", remaining)
        self.assertIn("10.0.0.10", remaining)

    def test_record_and_read_pin_roundtrip(self):
        with patch("maas_webhook_2_5_4.SSH_PIN_DB_PATH", self.pins_path):
            _record_pin("10.0.0.9", 1234.5)
            self.assertEqual(_pinned_at("10.0.0.9"), 1234.5)
            _record_pin("10.0.0.10", 5678.0)
            self.assertEqual(_pinned_at("10.0.0.9"), 1234.5)
            self.assertEqual(_pinned_at("10.0.0.10"), 5678.0)

    def test_machine_last_deployed_parses_events(self):
        events = {
            "events": [
                {
                    "created": "Wed, 17 Dec 2025 14:00:00 -0000",
                    "description": "Node status transitioned from DEPLOYING to DEPLOYED",
                },
                {
                    "created": "Wed, 16 Dec 2025 14:00:00 -0000",
                    "description": "Node status transitioned from DEPLOYED to RELEASING",
                },
            ]
        }
        with patch.dict(
            os.environ, {"MAAS_API_URL": "http://maas/MAAS/api/2.0/machines/"}
        ), patch(
            "maas_webhook_2_5_4._read_maas_api_key", return_value="a:b:c"
        ), patch(
            "maas_webhook_2_5_4.subprocess.run"
        ) as run:
            run.return_value = MagicMock(stdout=json.dumps(events))
            when = _machine_last_deployed("abc123")
        expected = parsedate_to_datetime(
            "Wed, 17 Dec 2025 14:00:00 -0000"
        ).timestamp()
        self.assertEqual(when, expected)
        self.assertIn("abc123/events/", run.call_args[0][0])

    def test_machine_last_deployed_none_on_maas_failure(self):
        with patch.dict(
            os.environ, {"MAAS_API_URL": "http://maas/MAAS/api/2.0/machines/"}
        ), patch(
            "maas_webhook_2_5_4._read_maas_api_key", return_value="a:b:c"
        ), patch(
            "maas_webhook_2_5_4.subprocess.run",
            side_effect=subprocess.CalledProcessError(1, "curl"),
        ):
            self.assertIsNone(_machine_last_deployed("abc123"))


if __name__ == "__main__":
    unittest.main()
