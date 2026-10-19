"""Manually authorize a Kite session and save only its API key and access token.

Run from data-lake/: uv run python examples/kite_login.py --credentials /private/path/kite.json
Register http://127.0.0.1:8765/kite/callback as the app redirect URL.
The API secret is prompted privately and is never written to disk. This is a one-shot
local callback, not a login scheduler or a trading server.
"""

from __future__ import annotations

import argparse
import getpass
import hashlib
import json
import os
import secrets
import tempfile
from http.client import HTTPException
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--credentials", type=Path, required=True)
    args = parser.parse_args()
    path = args.credentials.expanduser().resolve()
    existing = json.loads(path.read_text()) if path.exists() else {}
    api_key = existing.get("api_key") or input("Kite API key: ").strip()
    api_secret = getpass.getpass("Kite API secret (not saved): ").strip()
    if not api_key or not api_secret:
        raise SystemExit("API key and secret are required")
    state = secrets.token_urlsafe(32)
    result = {}

    class Callback(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass  # Request URLs contain the one-time login token.

        def do_GET(self):
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            if url.path != "/kite/callback" or not secrets.compare_digest(
                query.get("state", [""])[0], state
            ):
                self.send_error(400, "Invalid login callback")
                return
            token = query.get("request_token", [""])[0]
            if not token:
                self.send_error(400, "Kite login did not return a request token")
                return
            checksum = hashlib.sha256((api_key + token + api_secret).encode()).hexdigest()
            request = Request(
                "https://api.kite.trade/session/token",
                data=urlencode(
                    {
                        "api_key": api_key,
                        "request_token": token,
                        "checksum": checksum,
                    }
                ).encode(),
                headers={"X-Kite-Version": "3"},
            )
            try:
                with build_opener(NoRedirect()).open(request, timeout=30) as response:
                    payload = json.load(response)
                if payload["status"] != "success" or not payload["data"]["access_token"]:
                    raise ValueError
                result["access_token"] = payload["data"]["access_token"]
            except (HTTPError, URLError, OSError, HTTPException, ValueError, KeyError, TypeError):
                self.send_error(502, "Kite token exchange failed; restart the login helper")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.end_headers()
            self.wfile.write(b"Kite login succeeded. You may close this tab.")

    # Bind before displaying the URL, so a callback cannot arrive before the listener exists.
    with HTTPServer(("127.0.0.1", 8765), Callback) as server:
        server.timeout = 300
        login = "https://kite.zerodha.com/connect/login?" + urlencode(
            {
                "v": "3",
                "api_key": api_key,
                "redirect_params": urlencode({"state": state}),
            }
        )
        print("Open this URL in your browser and authorize your own app:", flush=True)
        print(login, flush=True)
        server.handle_request()
    if not result:
        raise SystemExit("No successful Kite login received. Run the helper again.")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump({"api_key": api_key, "access_token": result["access_token"]}, stream)
        os.replace(temporary, path)  # mkstemp uses mode 0600 on Linux.
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    print("Session saved. Set DSC_KITE_CREDENTIALS to the credentials file path.")


if __name__ == "__main__":
    main()
