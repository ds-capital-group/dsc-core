"""Exercise the manual login callback and credential output without an external service."""

import hashlib
import importlib.util
import io
import json
import os
import stat
import sys

import pytest


def load_helper():
    from pathlib import Path

    spec = importlib.util.spec_from_file_location(
        "kite_login_example", Path(__file__).parents[1] / "examples/kite_login.py"
    )
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    return helper


@pytest.mark.parametrize("valid", [True, False])
def test_callback_verifies_state_and_saves_only_key_and_session(
    tmp_path, monkeypatch, capsys, valid
):
    helper = load_helper()
    path = tmp_path / "credentials.json"
    monkeypatch.setattr(sys, "argv", ["kite_login.py", "--credentials", str(path)])
    monkeypatch.setattr("builtins.input", lambda *args: "key")
    monkeypatch.setattr(helper.getpass, "getpass", lambda *args: "app-secret")
    monkeypatch.setattr(helper.secrets, "token_urlsafe", lambda *args: "expected-state")
    requests = []

    class Response(io.BytesIO):
        pass

    class Opener:
        def open(self, request, timeout):
            requests.append(request)
            return Response(
                json.dumps(
                    {"status": "success", "data": {"access_token": "session-token"}}
                ).encode()
            )

    monkeypatch.setattr(helper, "build_opener", lambda *args: Opener())

    class Server:
        def __init__(self, address, handler):
            assert address == ("127.0.0.1", 8765)
            self.handler = handler

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def handle_request(self):
            callback = self.handler.__new__(self.handler)
            state = "expected-state" if valid else "wrong-state"
            callback.path = "/kite/callback?state=" + state + "&request_token=request-token"
            callback.wfile = io.BytesIO()
            callback.send_response = lambda *args: None
            callback.send_header = lambda *args: None
            callback.end_headers = lambda: None
            callback.send_error = lambda *args: None
            callback.do_GET()

    monkeypatch.setattr(helper, "HTTPServer", Server)
    if not valid:
        with pytest.raises(SystemExit, match="No successful"):
            helper.main()
        assert requests == []
        assert not path.exists()
        return
    helper.main()
    assert json.loads(path.read_text()) == {"api_key": "key", "access_token": "session-token"}
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
    output = capsys.readouterr().out
    assert "app-secret" not in output and "session-token" not in output
    from urllib.parse import parse_qs

    params = parse_qs(requests[0].data.decode())
    assert params["checksum"] == [hashlib.sha256(b"keyrequest-tokenapp-secret").hexdigest()]
    assert requests[0].full_url == "https://api.kite.trade/session/token"
