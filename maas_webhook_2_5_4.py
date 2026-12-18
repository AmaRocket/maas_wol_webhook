#!/usr/bin/env python3

import argparse
import base64
from collections import deque
from email.utils import parsedate_to_datetime
import http.server
import json
import logging
import os
import re
import select
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
import uuid

import paramiko

GET_REGEX = re.compile(r"^/(?P<MAC>([\da-f]{2}[:-]){5}[\da-f]{2})[/]?$", re.I)
POST_REGEX = re.compile(
    r"^/(?P<MAC>([\da-f]{2}[:-]){5}[\da-f]{2})/\?op=(?P<OP>(start|stop))$", re.I
)

machine_status = {}
broadcast_ip = None
broadcast_port = None
username = None
password = None
token = None

# Cache for the MAAS machine list: fetching all machines takes 4-15 s, so
# the list is fetched once and reused for MACHINE_CACHE_TTL seconds. The TTL
# covers MAAS's periodic power polls (power_type "webhook" calls the status
# path), which would otherwise each pay a full uncached fetch.
MACHINE_CACHE = {"machines": None, "timestamp": 0.0}
MACHINE_CACHE_TTL = 300  # seconds

# Per-client-IP rate limiting: protects the host from request floods (each
# status request runs subprocesses and a ping). Health checks are exempt.
RATE_LIMIT_MAX_REQUESTS = int(os.getenv("RATE_LIMIT_MAX_REQUESTS", "30"))
RATE_LIMIT_WINDOW_SECONDS = float(os.getenv("RATE_LIMIT_WINDOW_SECONDS", "10"))
_rate_limit_buckets = {}
_rate_limit_lock = threading.Lock()

# SSH shutdown path. Host keys are pinned trust-on-first-use: the first
# connection to a host accepts and persists its key, any later mismatch is
# rejected. The separate file avoids touching the host's own known_hosts.
SSH_KNOWN_HOSTS_PATH = "/root/.ssh/known_hosts_wol"
SSH_PIN_DB_PATH = SSH_KNOWN_HOSTS_PATH + ".pins"
SSH_PRIVATE_KEY_PATH = "/root/.ssh/id_ed25519"
SSH_DEDICATED_KEY_PATH = "/root/.ssh/id_ed25519_wol"


def _ssh_private_key_path():
    """Prefer the dedicated forced-command key when it has been provisioned.

    The dedicated key's public half is installed on nodes with
    command="sudo shutdown now" (see curtin_userdata), so it can only ever
    shut a node down. Nodes without it fall back to the host's default key.
    """
    if os.path.exists(SSH_DEDICATED_KEY_PATH):
        return SSH_DEDICATED_KEY_PATH
    return SSH_PRIVATE_KEY_PATH


def _record_pin(hostname, when):
    """Persist when a host key was pinned, as {hostname: epoch seconds}.

    The pin time is what a later rotation decision compares against the
    machine's reinstall history in MAAS.
    """
    pins = {}
    try:
        with open(SSH_PIN_DB_PATH) as f:
            pins = json.load(f)
    except (OSError, ValueError):
        pass
    pins[hostname] = when
    try:
        with open(SSH_PIN_DB_PATH, "w") as f:
            json.dump(pins, f)
    except OSError as e:
        logger.warning("Could not record pin time for %s: %s", hostname, e)


def _pinned_at(hostname):
    """Return when the host key was pinned (epoch seconds), None if unknown."""
    try:
        with open(SSH_PIN_DB_PATH) as f:
            return json.load(f).get(hostname)
    except (OSError, ValueError):
        return None


def _drop_pin(hostname):
    """Remove every entry for hostname from the pinned-hosts file.

    Used to rotate a stale pin so the next connection re-pins via TOFU.
    """
    try:
        with open(SSH_KNOWN_HOSTS_PATH) as f:
            lines = f.readlines()
    except OSError as e:
        logger.error(
            "Could not read %s to rotate key for %s: %s",
            SSH_KNOWN_HOSTS_PATH,
            hostname,
            e,
        )
        return False
    kept = [ln for ln in lines if not (ln.split() and hostname in ln.split()[0])]
    if kept == lines:
        return True
    try:
        with open(SSH_KNOWN_HOSTS_PATH, "w") as f:
            f.writelines(kept)
    except OSError as e:
        logger.error("Could not rotate pinned key for %s: %s", hostname, e)
        return False
    return True


def _maas_oauth_header():
    """Build the OAuth 1.0 PLAINTEXT Authorization header for the MAAS API."""
    key = _read_maas_api_key().split(":")
    return (
        "Authorization: OAuth oauth_version=1.0, "
        "oauth_signature_method=PLAINTEXT, "
        f"oauth_consumer_key={key[0]}, oauth_token={key[1]}, "
        f"oauth_signature=&{key[2]}, oauth_nonce=$(uuid), "
        "oauth_timestamp=$(date +%s)"
    )


def _machine_last_deployed(system_id):
    """Return epoch seconds of the machine's latest DEPLOYING->DEPLOYED
    transition, None when MAAS is unreachable or shows no such event.

    The MAAS event log is what makes a host-key change decidable: a machine
    that was (re)installed after its key was pinned legitimately has a new
    key, while an unexpected key change on a long-running machine may be an
    impostor and must still fail closed.
    """
    if not _read_maas_api_key() or not os.getenv("MAAS_API_URL"):
        return None
    url = f"{os.getenv('MAAS_API_URL')}{system_id}/events/?level=info"
    command = f'curl --header "{_maas_oauth_header()}" "{url}"'
    try:
        result = subprocess.run(
            command, shell=True, capture_output=True, text=True, check=True
        )
        events = json.loads(result.stdout).get("events", [])
    except (subprocess.CalledProcessError, json.JSONDecodeError, ValueError) as e:
        logger.error("Failed to fetch MAAS event log for %s: %s", system_id, e)
        return None
    latest = None
    for event in events:
        description = event.get("description") or ""
        if "deploying" in description.lower() and "deployed" in description.lower():
            try:
                when = parsedate_to_datetime(event.get("created")).timestamp()
            except (TypeError, ValueError):
                continue
            if latest is None or when > latest:
                latest = when
    return latest


class TofuHostKeyPolicy(paramiko.MissingHostKeyPolicy):
    """Accept an unknown host key once, persist it, reject later mismatches.

    Replaces paramiko.AutoAddPolicy(), which re-trusted every connection and
    let any host answering at the target IP receive the shutdown command.
    """

    def __init__(self, known_hosts_path):
        self.known_hosts_path = known_hosts_path

    def missing_host_key(self, client, hostname, key):
        client._host_keys.add(hostname, key.get_name(), key)
        try:
            client._host_keys.save(self.known_hosts_path)
        except OSError as e:
            # Fail closed: never run commands over an unverified connection.
            raise paramiko.SSHException(
                "Could not persist SSH host key for %s: %s" % (hostname, e)
            )
        _record_pin(hostname, time.time())
        logger.warning(
            "Pinned SSH host key for %s (%s) in %s",
            hostname,
            key.get_name(),
            self.known_hosts_path,
        )

# Configure logging
try:
    logging.basicConfig(
        filename="/var/log/maas/wol/wol_service.log",
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
except OSError:
    # Log dir absent (dev/test environments): log to stderr instead.
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
logger = logging.getLogger("HTTPWoL")

def _read_maas_api_key():
    """Read the MAAS API key from the Docker secret file, falling back to env.

    The key must never be logged: it is passed as a Docker secret mounted at
    /run/secrets/maas_api_key (env vars are readable via "docker service
    inspect" by anyone with node access).
    """
    try:
        with open("/run/secrets/maas_api_key") as f:
            key = f.read().strip()
        if key:
            return key
    except OSError:
        pass
    return os.getenv("MAAS_API_KEY")


api_key = _read_maas_api_key()
if not api_key:
    print(
        "MAAS API key is not set (expected /run/secrets/maas_api_key "
        "or MAAS_API_KEY environment variable)"
    )
api_url = os.getenv("MAAS_API_URL")
if not api_url:
    print("MAAS_API_URL environment variable is not set")


class HTTPWoL(http.server.SimpleHTTPRequestHandler):

    def _authenticate(self):
        global username, password, token
        if not username and not password and not token:
            return True
        try:
            cred = self.headers.get("Authorization").split()[1]
        except (IndexError, AttributeError):
            cred = None

        if token and cred == token:
            logger.info("Token authentication successful")
            return True
        elif username or password:
            if base64.b64decode(cred).decode() == f"{username}:{password}":
                logger.info("Username/password authentication successful")
                return True
        logger.warning("Authentication failed")
        self.send_response(http.client.UNAUTHORIZED)
        self.end_headers()
        self.wfile.write(b"Unauthorized!\n")
        return False

    def _rate_limited(self):
        """Return True when this client exceeded its request allowance."""
        client_ip = self.client_address[0]
        now = time.time()
        with _rate_limit_lock:
            timestamps = _rate_limit_buckets.get(client_ip)
            if timestamps is None:
                timestamps = _rate_limit_buckets[client_ip] = deque()
            while timestamps and timestamps[0] <= now - RATE_LIMIT_WINDOW_SECONDS:
                timestamps.popleft()
            if len(timestamps) >= RATE_LIMIT_MAX_REQUESTS:
                logger.warning("Rate limit exceeded for client %s", client_ip)
                return True
            timestamps.append(now)
            # Drop stale clients occasionally so memory stays bounded.
            if len(_rate_limit_buckets) > 1024:
                stale = [
                    ip
                    for ip, ts in _rate_limit_buckets.items()
                    if not ts or ts[-1] <= now - RATE_LIMIT_WINDOW_SECONDS
                ]
                for ip in stale:
                    del _rate_limit_buckets[ip]
        return False

    def _send_429(self):
        self.send_response(http.client.TOO_MANY_REQUESTS)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Retry-After", str(int(RATE_LIMIT_WINDOW_SECONDS)))
        self.end_headers()
        self.wfile.write(b"Rate limit exceeded!\n")

    def _bad_path(self):
        self.send_response(http.client.BAD_REQUEST)
        self.end_headers()
        self.wfile.write(b"Unknown path!\n")
        logger.error(f"Bad path encountered: {self.path}")

    def _get_machines_cached(self):
        """Return the compact MAAS machine list, cached for MACHINE_CACHE_TTL.

        The list is a JSON array of {system_id, ip_address, mac_addresses}
        objects produced by jq. On a failed refresh, a stale cached list is
        served rather than nothing.
        """
        now = time.time()
        if (
            MACHINE_CACHE["machines"] is not None
            and now - MACHINE_CACHE["timestamp"] < MACHINE_CACHE_TTL
        ):
            return MACHINE_CACHE["machines"]
        try:
            API_KEY = _read_maas_api_key().split(":")
            API_URL = os.getenv("MAAS_API_URL")
            curl_command = f"""
            curl --header "Authorization: OAuth oauth_version=1.0, oauth_signature_method=PLAINTEXT, oauth_consumer_key={API_KEY[0]}, oauth_token={API_KEY[1]}, oauth_signature=&{API_KEY[2]}, oauth_nonce=$(uuid), oauth_timestamp=$(date +%s)" {API_URL} | \
            jq -c '[.[] | {{system_id: .system_id, ip_address: .ip_addresses[0], mac_addresses: [.interface_set[].mac_address]}}]'
            """
            result = subprocess.run(
                curl_command, shell=True, capture_output=True, text=True, check=True
            )
            machines = json.loads(result.stdout)
            if not isinstance(machines, list):
                raise ValueError("Expected a list of machines from MAAS")
            MACHINE_CACHE["machines"] = machines
            MACHINE_CACHE["timestamp"] = now
            return machines
        except (subprocess.CalledProcessError, json.JSONDecodeError, ValueError) as e:
            logger.error("Failed to refresh MAAS machine list: %s", e)
            if MACHINE_CACHE["machines"] is not None:
                logger.warning("Serving stale MAAS machine list from cache.")
                return MACHINE_CACHE["machines"]
            return None

    def get_ip_from_api(self, mac_address=None):
        system_id = self.headers.get("System_id")
        if not system_id:
            logger.error("Missing System_id header")
            return None
        if not _read_maas_api_key():
            logger.error("MAAS API key is not set")
            return None
        if not os.getenv("MAAS_API_URL"):
            logger.error("MAAS_API_URL is not set")
            return None

        machines = self._get_machines_cached()
        if not machines:
            return None

        for machine in machines:
            if machine.get("system_id") != system_id:
                continue
            # Verify the machine owns the requested MAC before resolving the
            # IP. This prevents a mismatched System_id header from resolving
            # (and via op=stop, shutting down) the wrong node.
            if mac_address:
                known_macs = [
                    m.lower() for m in machine.get("mac_addresses") or []
                ]
                if mac_address.lower() not in known_macs:
                    logger.error(
                        "MAC %s does not belong to system_id %s; refusing IP lookup.",
                        mac_address,
                        system_id,
                    )
                    return None
            ip_address = machine.get("ip_address")
            logger.info("System ID: %s -- IP: %s", system_id, ip_address)
            if not ip_address:
                logger.warning("No IP address found for the system ID provided.")
                return None
            return ip_address
        logger.warning("System ID %s not found in MAAS machine list", system_id)
        return None

    def _ping(self, ip):
        try:
            # -W 2 caps the wait for offline hosts: without it a powered-off
            # node stalls every status check for ~10 s (slow during release).
            subprocess.check_call(
                ["ping", "-c", "1", "-W", "2", ip], stdout=subprocess.DEVNULL
            )
            return True
        except subprocess.CalledProcessError:
            return False

    def _check_status(self, mac_address):
        try:
            ip_address = self.get_ip_from_api(mac_address)
            logger.info(ip_address)
            if ip_address and self._ping(ip_address):
                # Update status if the machine is reachable
                machine_status[mac_address] = "running"
                return True
            else:
                # Update to "stopped" if unreachable
                machine_status[mac_address] = "stopped"
                return False
        except Exception as e:
            logger.error("Exception in _check_status(): ", e)

    def do_GET(self):
        try:
            if self.path == "/health":
                self._health_check()
                return

            if self._rate_limited():
                self._send_429()
                return

            if not self._authenticate():
                return
            m = GET_REGEX.search(self.path)
            if m:
                global machine_status
                mac_address = m.group("MAC")
                status = machine_status.get(m.group("MAC"), "unknown")
                if self._check_status(mac_address):
                    status = "running"
                    machine_status[mac_address] = "running"
                else:
                    status = "stopped"
                    machine_status[mac_address] = "stopped"
                self.send_response(http.client.OK)
                self.end_headers()
                self.wfile.write(json.dumps({"status": status}).encode() + b"\n")
                logger.info(f"Status check for MAC {m.group('MAC')}: {status}")
            else:
                self._bad_path()
        except Exception as e:
            logger.error(f"Error in do_GET method with MAC: {mac_address}... ")

    def _health_check(self):
        """
        Handles health check requests from HAProxy.
        """
        try:
            self.send_response(http.client.OK)
            self.end_headers()
            self.wfile.write(b"OK\n")
            logger.info("Health check successful")
        except (ConnectionResetError, BrokenPipeError):
            logger.warning("Client disconnected prematurely during health check.")
        except Exception as e:
            self.send_response(503)
            self.end_headers()
            self.wfile.write(f"Error: {e}".encode("utf-8"))
            logger.error(f"Error: {e}")

    def _start(self, mac_address):
        global machine_status, broadcast_ip, broadcast_port
        self._check_status(mac_address)
        packets = bytes.fromhex("F" * 12 + mac_address.replace(mac_address[2], "") * 16)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            sock.connect((broadcast_ip, broadcast_port))
            sock.send(packets)
        self.send_response(http.client.OK)
        self.end_headers()
        self.wfile.write(b"WoL packet sent!\n")
        machine_status[mac_address] = "running"
        logger.info(f"WoL packet sent to MAC {mac_address}")

    def _connect_ssh(self, target_ip, system_id):
        """Open the shutdown SSH connection, rotating a stale pin when MAAS
        can vouch for the key change.

        Machines in this fleet are reimaged constantly and every reinstall
        regenerates the SSH host key, so a pinned key mismatch is expected
        after a redeploy. The pin is rotated only when the MAAS event log
        shows a DEPLOYING->DEPLOYED transition newer than the pin; anything
        else still fails closed.
        """
        ssh_key_path = _ssh_private_key_path()

        def connect():
            ssh = paramiko.SSHClient()
            try:
                ssh.load_host_keys(SSH_KNOWN_HOSTS_PATH)
            except IOError:
                pass  # no known_hosts file yet; first use creates it
            ssh.set_missing_host_key_policy(TofuHostKeyPolicy(SSH_KNOWN_HOSTS_PATH))
            ssh.connect(
                target_ip,
                username="ubuntu",
                key_filename=ssh_key_path,
                timeout=3,
            )
            return ssh

        try:
            return connect()
        except paramiko.SSHException as e:
            if "does not match" not in str(e) or not system_id:
                raise

        pinned_at = _pinned_at(target_ip)
        if pinned_at is None:
            # Pins written before the sidecar existed: fall back to the last
            # modification of the pinned-hosts file as an upper bound.
            try:
                pinned_at = os.path.getmtime(SSH_KNOWN_HOSTS_PATH)
            except OSError:
                pinned_at = None
        last_deployed = _machine_last_deployed(system_id)
        if last_deployed is None or (pinned_at is not None and last_deployed <= pinned_at):
            logger.error(
                "Host key for %s changed and MAAS shows no reinstall after the "
                "key was pinned; refusing to connect.",
                target_ip,
            )
            raise paramiko.SSHException(
                f"Host key for server '{target_ip}' does not match and no "
                "reinstall is recorded in MAAS."
            )

        logger.warning(
            "Rotating pinned host key for %s: MAAS shows a reinstall after the "
            "key was pinned.",
            target_ip,
        )
        if not _drop_pin(target_ip):
            raise paramiko.SSHException(f"Could not rotate pinned key for {target_ip}.")
        return connect()

    def _stop(self, mac_address):
        # Power-off must be idempotent: MAAS release calls this even when the
        # node is already down (a released machine may no longer have an IP
        # in MAAS), and a 500 here fails the whole release.
        if not self._check_status(mac_address):
            logger.info(f"Machine {mac_address} is already stopped.")
            self.send_response(http.client.OK)
            self.send_header("Content-Type", "text/plain")
            self.end_headers()
            self.wfile.write(b"Machine is already stopped!\n")
            return

        target_ip = self.get_ip_from_api(mac_address)
        logger.info(target_ip)
        system_id = self.headers.get("System_id")

        if not target_ip:
            logger.error(f"IP address not found for MAC {mac_address}")
            self.send_response(http.client.INTERNAL_SERVER_ERROR)
            self.end_headers()
            logger.warning(target_ip)
            self.wfile.write(b"Failed to find IP address for the system!\n")
            return

        try:
            # Proceed with sending the shutdown signal.
            ssh = self._connect_ssh(target_ip, system_id)
            ssh.exec_command("sudo shutdown now")
            self.send_response(http.client.OK)
            self.end_headers()
            self.wfile.write(b"System shutdown command sent via SSH!\n")
            logger.info(f"Shutdown command sent via SSH to IP {target_ip}")

            # Verify machine status after sending the command.
            if not self._check_status(mac_address):
                global machine_status
                machine_status[mac_address] = "stopped"
                logger.info(f"Machine {mac_address} status updated to 'stopped'.")

        except paramiko.SSHException as e:
            logger.error(f"SSH error while attempting to shutdown: {e}")
            self.send_response(http.client.INTERNAL_SERVER_ERROR)
            self.end_headers()
            self.wfile.write(b"Failed to shutdown the system via SSH!\n")
        except Exception as e:
            logger.error(f"Unexpected error in _stop: {e}")
            self.send_response(http.client.INTERNAL_SERVER_ERROR)
            self.end_headers()
            self.wfile.write(b"Unexpected error occurred during shutdown process!\n")
        finally:
            if "ssh" in locals():  # Ensure ssh is defined before trying to close it.
                ssh.close()

    def do_POST(self):
        if self._rate_limited():
            self._send_429()
            return
        if not self._authenticate():
            return
        m = POST_REGEX.search(self.path)
        if m:
            op = m.group("OP")
            try:
                if op == "start":
                    self._start(m.group("MAC"))
                elif op == "stop":
                    self._stop(m.group("MAC"))
                logger.info(f"Received {op} operation for MAC {m.group('MAC')}")
            except Exception as e:
                logger.error(
                    f"Error processing {op} operation for MAC {m.group('MAC')}: {e}"
                )
                self.send_response(http.client.INTERNAL_SERVER_ERROR)
                self.end_headers()
                self.wfile.write(b"Error occurred during processing!\n")
        else:
            self._bad_path()


class ReusableTCPServer(socketserver.TCPServer):
    allow_reuse_address = True


def main():
    parser = argparse.ArgumentParser(description="Web server to issue WoL commands")
    parser.add_argument("--broadcast", "-b", default="255.255.255.255", type=str)
    parser.add_argument("--broadcast-port", "-B", default=9, type=int)
    parser.add_argument("--port", "-p", default=8181, type=int)
    parser.add_argument("--username", "-u", type=str)
    parser.add_argument("--password", "-P", type=str)
    parser.add_argument("--token", "-t", type=str)
    args = parser.parse_args()

    global broadcast_ip, broadcast_port, username, password, token
    broadcast_ip = args.broadcast
    broadcast_port = args.broadcast_port
    username = args.username
    password = args.password
    token = args.token

    with ReusableTCPServer(("", args.port), HTTPWoL) as httpd:
        # with socketserver.TCPServer(("", args.port), HTTPWoL) as httpd:
        def shutdown(*args, **kwargs):
            logger.info("Server shutting down")
            httpd.server_close()
            sys.exit(0)

        signal.signal(signal.SIGINT, shutdown)
        logger.info("Starting server")
        httpd.serve_forever()


if __name__ == "__main__":
    main()

