#!/usr/bin/env python3
"""Netryx Security, Performance, and Robustness Regression Suite."""
import base64
import http.client
import json
import os
import shutil
import socket
import stat
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

TEST_DATA_DIR = tempfile.mkdtemp(prefix="netryx_test_suite_")
os.environ["NETRYX_DATA"] = TEST_DATA_DIR
os.environ["NETRYX_USER"] = "admin"
os.environ["NETRYX_PASS"] = "UnitTestPass#2026"
os.environ["NETRYX_NO_BROWSER"] = "1"
os.environ["NETRYX_TRUST_LOCALHOST"] = "0"

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

import netryx
import netryx_mcp


class NetryxSecurityAndRobustnessTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        netryx.set_admin("admin", "UnitTestPass#2026")
        cls.httpd = netryx.BoundedThreadingHTTPServer(("127.0.0.1", 0), netryx.Handler)
        cls.port = cls.httpd.server_address[1]
        cls.server_thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.server_thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        shutil.rmtree(TEST_DATA_DIR, ignore_errors=True)

    def setUp(self):
        with netryx._LOGIN_LOCK:
            netryx._LOGIN_FAILS.clear()
        with netryx.TOTP_LOCK:
            netryx._TOTP_USED_STEPS.clear()
        netryx.set_admin("admin", "UnitTestPass#2026")
        netryx.totp_clear("admin")

    def _request(self, method, path, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        hdrs = dict(headers or {})
        if body is not None and isinstance(body, str):
            body = body.encode("utf-8")
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        return resp.status, resp_headers, data

    def _login_session(self, username="admin", password="UnitTestPass#2026", totp=""):
        payload = json.dumps({"username": username, "password": password, "code": totp})
        status, hdrs, data = self._request(
            "POST",
            "/api/login",
            body=payload,
            headers={
                "Content-Type": "application/json",
                "X-Netryx-Request": "1",
            },
        )
        self.assertEqual(status, 200, f"Login failed: {data}")
        cookie = hdrs.get("set-cookie", "").split(";")[0]
        self.assertTrue(cookie.startswith("ns_session="), f"Unexpected cookie: {cookie}")
        return cookie

    def test_sec01_csrf_and_dns_rebinding_defenses(self):
        cookie = self._login_session()
        # 1. Cross-origin POST with evil Origin must be blocked (403)
        status, _, _ = self._request(
            "POST",
            "/api/credentials",
            body=json.dumps({
                "username": "admin",
                "current_password": "UnitTestPass#2026",
                "password": "HackedPassword!",
            }),
            headers={
                "Cookie": cookie,
                "Content-Type": "application/json",
                "Origin": "https://evil.example",
                "X-Netryx-Request": "1",
            },
        )
        self.assertEqual(status, 403)

        # 2. Cookie-authenticated POST without X-Netryx-Request header must be blocked (403)
        status, _, _ = self._request(
            "POST",
            "/api/tokens",
            body=json.dumps({"action": "create", "name": "csrf-tok"}),
            headers={
                "Cookie": cookie,
                "Content-Type": "application/json",
            },
        )
        self.assertEqual(status, 403)

        # 3. POST with text/plain Content-Type (HTML form CSRF vector) must be rejected (415)
        status, _, _ = self._request(
            "POST",
            "/api/tokens",
            body=json.dumps({"action": "create", "name": "csrf-tok"}),
            headers={
                "Cookie": cookie,
                "Content-Type": "text/plain",
                "X-Netryx-Request": "1",
            },
        )
        self.assertEqual(status, 415)

        # 4. DNS rebinding Host header must be rejected (403)
        status, _, _ = self._request(
            "GET",
            "/api/last",
            headers={
                "Cookie": cookie,
                "Host": "rebind.attacker.example",
            },
        )
        self.assertEqual(status, 403)

    def test_sec02_ssdp_url_and_target_ip_validation(self):
        # SSDP LOCATION URL validation
        self.assertFalse(netryx._is_safe_ssdp_url("file:///etc/passwd", "192.168.1.50"))
        self.assertFalse(netryx._is_safe_ssdp_url("http://169.254.169.254/latest/meta-data/", "192.168.1.50"))
        self.assertFalse(netryx._is_safe_ssdp_url("http://127.0.0.1:8080/desc.xml", "192.168.1.50"))
        self.assertFalse(netryx._is_safe_ssdp_url("http://192.168.1.1:80/desc.xml", "192.168.1.50"))
        self.assertTrue(netryx._is_safe_ssdp_url("http://192.168.1.50:1900/rootDesc.xml", "192.168.1.50"))

        # Target IP validation (blocks loopback, link-local metadata, WAN)
        self.assertFalse(netryx.validate_target_ip("127.0.0.1")[0])
        self.assertFalse(netryx.validate_target_ip("169.254.169.254")[0])
        self.assertFalse(netryx.validate_target_ip("8.8.8.8")[0])
        self.assertTrue(netryx.validate_target_ip("192.168.1.25")[0])
        self.assertTrue(netryx.validate_target_ip("10.0.0.42")[0])

        # API portscan endpoint blocks loopback & metadata targets
        cookie = self._login_session()
        for bad_ip in ("127.0.0.1", "169.254.169.254", "8.8.8.8"):
            status, _, _ = self._request(
                "POST",
                "/api/portscan",
                body=json.dumps({"ip": bad_ip, "ports": "80"}),
                headers={
                    "Cookie": cookie,
                    "Content-Type": "application/json",
                    "X-Netryx-Request": "1",
                },
            )
            self.assertEqual(status, 400, f"Expected 400 for {bad_ip}")

    def test_sec03_hashed_tokens_and_privilege_boundaries(self):
        rec = netryx.create_token("unit-agent", 7)
        raw_token = rec["token"]
        self.assertTrue(raw_token.startswith("nsk_"))

        # Verify disk storage has SHA-256 token_hash and no raw plaintext token
        with open(netryx.TOKENS_FILE, "r", encoding="utf-8") as f:
            on_disk = json.load(f)
        saved = [t for t in on_disk.get("tokens", []) if t["id"] == rec["id"]][0]
        self.assertNotIn("token", saved)
        self.assertIn("token_hash", saved)
        self.assertEqual(len(saved["token_hash"]), 64)
        self.assertNotIn(raw_token, json.dumps(on_disk))

        # Verify token authenticates normal API read endpoints
        status, _, _ = self._request(
            "GET",
            "/api/last",
            headers={"Authorization": f"Bearer {raw_token}"},
        )
        self.assertEqual(status, 200)

        # Verify Bearer token is blocked from admin-only endpoints (/api/tokens, /api/credentials, /api/totp/*)
        status, _, _ = self._request(
            "GET",
            "/api/tokens",
            headers={"Authorization": f"Bearer {raw_token}"},
        )
        self.assertEqual(status, 403)

        status, _, _ = self._request(
            "POST",
            "/api/credentials",
            body=json.dumps({
                "username": "admin",
                "current_password": "UnitTestPass#2026",
                "password": "NewPassword123",
            }),
            headers={
                "Authorization": f"Bearer {raw_token}",
                "Content-Type": "application/json",
            },
        )
        self.assertEqual(status, 403)

        status, _, _ = self._request(
            "POST",
            "/api/totp/begin",
            body="{}",
            headers={
                "Authorization": f"Bearer {raw_token}",
                "Content-Type": "application/json",
            },
        )
        self.assertEqual(status, 403)

    def test_sec03_totp_confirm_requires_password_and_username_rename_migrates_totp(self):
        cookie = self._login_session()
        secret = netryx.totp_secret_new()
        code = netryx.totp_compute(secret, int(netryx.time.time() // netryx.TOTP_PERIOD))

        # Missing current_password must fail with 403
        status, _, _ = self._request(
            "POST",
            "/api/totp/confirm",
            body=json.dumps({"secret": secret, "code": code}),
            headers={
                "Cookie": cookie,
                "Content-Type": "application/json",
                "X-Netryx-Request": "1",
            },
        )
        self.assertEqual(status, 403)

        # Correct current_password enables 2FA
        status, _, _ = self._request(
            "POST",
            "/api/totp/confirm",
            body=json.dumps({
                "secret": secret,
                "code": code,
                "current_password": "UnitTestPass#2026",
            }),
            headers={
                "Cookie": cookie,
                "Content-Type": "application/json",
                "X-Netryx-Request": "1",
            },
        )
        self.assertEqual(status, 200)
        self.assertTrue(netryx.totp_enabled("admin"))

        # Renaming admin username migrates 2FA record instead of silently dropping it
        netryx.set_admin("netadmin", "UnitTestPass#2026")
        self.assertTrue(netryx.totp_enabled("netadmin"))
        netryx.totp_clear("netadmin")
        netryx.set_admin("admin", "UnitTestPass#2026")

    def test_sec04_negative_content_length_and_pre_auth_rejection(self):
        # Unauthenticated request with negative Content-Length is rejected with 401 before body read
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=3)
        raw_req = (
            b"POST /api/scan HTTP/1.1\r\n"
            b"Host: 127.0.0.1\r\n"
            b"X-Netryx-Request: 1\r\n"
            b"Content-Type: application/json\r\n"
            b"Content-Length: -1\r\n"
            b"Connection: close\r\n\r\n"
        )
        sock.sendall(raw_req)
        resp = sock.recv(4096).decode("latin-1", "replace")
        sock.close()
        self.assertIn("401", resp.splitlines()[0])

        # Authenticated request with negative Content-Length returns 400 immediately
        cookie = self._login_session()
        sock = socket.create_connection(("127.0.0.1", self.port), timeout=3)
        raw_req = (
            f"POST /api/scan HTTP/1.1\r\n"
            f"Host: 127.0.0.1\r\n"
            f"Cookie: {cookie}\r\n"
            f"X-Netryx-Request: 1\r\n"
            f"Content-Type: application/json\r\n"
            f"Content-Length: -5\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii")
        sock.sendall(raw_req)
        resp = sock.recv(4096).decode("latin-1", "replace")
        sock.close()
        self.assertIn("400", resp.splitlines()[0])

    def test_sec05_security_headers_and_ui_escaping(self):
        cookie = self._login_session()
        status, hdrs, data = self._request("GET", "/", headers={"Cookie": cookie})
        self.assertEqual(status, 200)
        self.assertIn("content-security-policy", hdrs)
        self.assertEqual(hdrs.get("x-frame-options"), "DENY")
        self.assertEqual(hdrs.get("x-content-type-options"), "nosniff")
        self.assertEqual(hdrs.get("cross-origin-opener-policy"), "same-origin")
        self.assertEqual(hdrs.get("cross-origin-resource-policy"), "same-origin")

        html = data.decode("utf-8", "replace")
        self.assertIn("&#39;", html)
        self.assertIn("&#96;", html)

    def test_sec06_auth_rate_limiting_and_totp_replay(self):
        # TOTP replay protection: same code cannot be used twice in the same 30s window
        secret = netryx.totp_secret_new()
        netryx.totp_set("admin", secret)
        code = netryx.totp_compute(secret, int(netryx.time.time() // netryx.TOTP_PERIOD))
        self.assertTrue(netryx.totp_verify(secret, code))
        self.assertFalse(netryx.totp_verify(secret, code))

        # Basic Auth with password-only must fail when 2FA is active
        b64 = base64.b64encode(b"admin:UnitTestPass#2026").decode("ascii")
        status, _, _ = self._request(
            "GET",
            "/api/last",
            headers={"Authorization": f"Basic {b64}"},
        )
        self.assertEqual(status, 401)
        netryx.totp_clear("admin")

        # Repeated invalid Bearer tokens trigger rate limiting (429)
        statuses = []
        for i in range(10):
            st, _, _ = self._request(
                "GET",
                "/api/last",
                headers={"Authorization": f"Bearer nsk_invalid_attempt_{i}"},
            )
            statuses.append(st)
        self.assertIn(429, statuses)

    def test_vendor_download_requires_https_and_limits_bytes(self):
        self.assertTrue(all(url.startswith("https://") for url in netryx.OUI_URLS))
        with self.assertRaises(ValueError):
            netryx._HttpsRedirect().redirect_request(
                None, None, 302, "", {}, "http://example.org/oui.txt")
        with patch("urllib.request.build_opener") as opener:
            response = opener.return_value.open.return_value.__enter__.return_value
            with patch.object(netryx, "OUI_MAX_BYTES", 1024):
                response.read.return_value = b"x" * 1025
                self.assertFalse(netryx.download_oui()["ok"])
                response.read.assert_called_with(1025)

    def test_sec07_file_permissions(self):
        dir_mode = stat.S_IMODE(os.stat(TEST_DATA_DIR).st_mode)
        self.assertEqual(dir_mode, 0o700)
        for fname in ("auth.json", "tokens.json"):
            fpath = os.path.join(TEST_DATA_DIR, fname)
            if os.path.exists(fpath):
                fmode = stat.S_IMODE(os.stat(fpath).st_mode)
                self.assertEqual(fmode, 0o600, f"{fname} mode was {oct(fmode)}")

    def test_sec08_mcp_framing_and_readonly_mode(self):
        resp = netryx_mcp.dispatch({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "list_devices", "arguments": {}},
        })
        payload = json.loads(resp["result"]["content"][0]["text"])
        self.assertIn("_security_notice", payload)

        # Test read-only mode blocks write tools
        prev_ro = os.environ.get("NETRYX_MCP_READONLY")
        try:
            os.environ["NETRYX_MCP_READONLY"] = "1"
            tools_resp = netryx_mcp.dispatch({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/list",
                "params": {},
            })
            names = {t["name"] for t in tools_resp["result"]["tools"]}
            self.assertNotIn("scan_network", names)

            call_resp = netryx_mcp.dispatch({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "scan_network", "arguments": {}},
            })
            self.assertTrue(call_resp["result"].get("isError"))
        finally:
            if prev_ro is None:
                os.environ.pop("NETRYX_MCP_READONLY", None)
            else:
                os.environ["NETRYX_MCP_READONLY"] = prev_ro

    def test_sec09_csv_formula_neutralization(self):
        csv_text = netryx.devices_to_csv([
            {
                "ip": "192.168.1.99",
                "name": "=CMD|' /C calc'!A0",
                "hostname": "@SUM(1+1)",
                "vendor": "+malicious",
                "os": "-2+3",
            }
        ])
        self.assertIn("'=CMD|' /C calc'!A0", csv_text)
        self.assertIn("'@SUM(1+1)", csv_text)
        self.assertIn("'+malicious", csv_text)
        self.assertIn("'-2+3", csv_text)

    def test_rob01_ber_codec_and_control_char_sanitization(self):
        # Negative BER integer (-1) and truncated TLV
        tlvs = netryx._ber_tlvs(b"\x02\x01\xff")
        self.assertEqual(len(tlvs), 1)
        self.assertEqual(netryx._decode_val(tlvs[0][0], tlvs[0][1]), -1)
        self.assertEqual(netryx._ber_tlvs(b"\x04\x50truncated"), [])

        # Control character and ANSI escape stripping
        cleaned = netryx._clean_net_str("Switch\x00\x1b[31m-Core\r\n\x07")
        self.assertEqual(cleaned, "Switch-Core")


if __name__ == "__main__":
    unittest.main()
