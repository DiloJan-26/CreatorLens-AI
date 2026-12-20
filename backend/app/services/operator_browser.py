"""Private Google sign-in through Supabase with a one-use loopback callback."""

import base64
from hashlib import sha256
from hmac import compare_digest
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import re
from secrets import token_urlsafe
from time import monotonic
from urllib.parse import parse_qs, urlencode, urlsplit
import webbrowser

import httpx
import jwt

from app.core.config import validate_verification_configuration
from app.services.operator_access import OperatorDenied


LOOPBACK_HOST = "127.0.0.1"
LOOPBACK_PORT = 8765
CALLBACK_PATH = "/operator/callback"
CALLBACK_SECONDS = 180
COOKIE = "creatorlens_operator"


class _LoopbackServer(HTTPServer):
    allow_reuse_address = False

    def __init__(self, authorize_url, *, port=LOOPBACK_PORT):
        self.authorize_url = authorize_url
        self.start_path = "/operator/start/" + token_urlsafe(32)
        self.nonce = token_urlsafe(32)
        self.started = self.finished = False
        self.code = None
        self.deadline = monotonic() + CALLBACK_SECONDS
        super().__init__((LOOPBACK_HOST, port), _Callback)

    def get_request(self):
        sock, address = super().get_request()
        sock.settimeout(max(0.01, min(2.0, self.deadline - monotonic())))
        return sock, address

    def handle_error(self, request, client_address):
        # Request paths and browser errors can contain an authorization code.
        pass


class _Callback(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_error(self, code, message=None, explain=None):
        self._reply(code, b"Invalid operator sign-in request.")

    def _reply(self, status, body=b"", **headers):
        self.send_response(status)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; frame-ancestors 'none'")
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for name, value in headers.items():
            self.send_header(name.replace("_", "-"), value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        server = self.server
        if (self.client_address[0] != LOOPBACK_HOST
                or self.headers.get_all("Host") != [f"{LOOPBACK_HOST}:{server.server_port}"]
                or monotonic() >= server.deadline or server.finished):
            return self.send_error(400)
        cookie_attrs = f"Path={CALLBACK_PATH}; HttpOnly; SameSite=Lax"
        if not server.started and self.path == server.start_path:
            server.started = True
            return self._reply(302, Location=server.authorize_url,
                               Set_Cookie=f"{COOKIE}={server.nonce}; {cookie_attrs}; Max-Age={CALLBACK_SECONDS}")

        path, _, query = self.path.partition("?")
        if path != CALLBACK_PATH or not server.started:
            return self.send_error(404)
        try:
            cookies = SimpleCookie(self.headers.get("Cookie", ""))
            nonce = cookies[COOKIE].value
            params = parse_qs(query, keep_blank_values=True, max_num_fields=10)
        except (CookieError, KeyError, ValueError):
            return self.send_error(400)
        if not nonce.isascii() or not compare_digest(nonce, server.nonce):
            return self.send_error(400)

        clear_cookie = f"{COOKIE}=; {cookie_attrs}; Max-Age=0"
        codes = params.get("code", [])
        if not params or "error" in params or "error_code" in params:
            server.finished = True
            return self._reply(400, b"Sign-in did not complete. Return to PowerShell.", Set_Cookie=clear_cookie)
        if params.keys() - {"code", "sb_flow_id"} or len(codes) != 1 or not re.fullmatch(r"[A-Za-z0-9_-]{1,512}", codes[0]):
            return self.send_error(400)
        server.code, server.finished = codes[0], True
        self._reply(200, b"Sign-in response received. Return to PowerShell to continue.", Set_Cookie=clear_cookie)


def _public_key(value):
    # The project publishable key or legacy anon key is sufficient for this grant.
    if len(value) <= 4096 and re.fullmatch(r"sb_publishable_[A-Za-z0-9_-]+", value):
        return value
    if len(value) <= 4096 and re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", value):
        try:
            if jwt.decode(value, options={"verify_signature": False}).get("role") == "anon":
                return value
        except jwt.PyJWTError:
            pass
    raise OperatorDenied("OPERATOR_PUBLISHABLE_KEY_REQUIRED")


def _await_code(authorize_url):
    try:
        server = _LoopbackServer(authorize_url)
    except OSError:
        raise OperatorDenied("OPERATOR_CALLBACK_BIND_FAILED") from None
    with server:
        print("Complete Google sign-in in your browser to continue.", flush=True)
        try:
            opened = webbrowser.open(f"http://{LOOPBACK_HOST}:{LOOPBACK_PORT}{server.start_path}")
        except (OSError, webbrowser.Error):
            opened = False
        if not opened:
            raise OperatorDenied("OPERATOR_BROWSER_OPEN_FAILED")
        while not server.finished and (remaining := server.deadline - monotonic()) > 0:
            server.timeout = remaining
            server.handle_request()
        if not server.finished:
            raise OperatorDenied("OPERATOR_CALLBACK_TIMEOUT")
        if server.code is None:
            raise OperatorDenied("OPERATOR_SIGN_IN_CANCELLED")
        return server.code


def sign_in(settings, publishable_key):
    try:
        validate_verification_configuration(settings)
    except ValueError:
        raise OperatorDenied("OPERATOR_AUTH_CONFIGURATION_REQUIRED") from None
    if not settings.sqlalchemy_database_url():
        raise OperatorDenied("OPERATOR_DATABASE_REQUIRED")
    key = _public_key(publishable_key)
    auth = f"https://{urlsplit(settings.supabase_url).hostname}/auth/v1"
    verifier = token_urlsafe(32)
    challenge = base64.urlsafe_b64encode(sha256(verifier.encode()).digest()).decode().rstrip("=")
    redirect = f"http://{LOOPBACK_HOST}:{LOOPBACK_PORT}{CALLBACK_PATH}"
    query = urlencode({"provider": "google", "redirect_to": redirect, "code_challenge": challenge,
                       "code_challenge_method": "s256", "prompt": "select_account"})
    code = _await_code(f"{auth}/authorize?{query}")
    try:
        with httpx.Client(timeout=10, follow_redirects=False, trust_env=False) as client:
            with client.stream("POST", f"{auth}/token", params={"grant_type": "pkce"},
                               headers={"apikey": key}, json={"auth_code": code, "code_verifier": verifier}) as response:
                response.raise_for_status()
                body = bytearray()
                for chunk in response.iter_bytes():
                    body.extend(chunk)
                    if len(body) > 65536:
                        raise ValueError("Response too large")
                token = json.loads(body)["access_token"]
        if not isinstance(token, str) or not 0 < len(token) <= 16384:
            raise ValueError("Invalid session response")
        return token
    except (httpx.HTTPError, ValueError, TypeError, KeyError):
        raise OperatorDenied("OPERATOR_CODE_EXCHANGE_FAILED") from None
