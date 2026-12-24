"""Offline tests for ``sms_tool.providers.mailbox_gmail``.

SMTP/IMAP/OAuth calls are replaced by fakes; socket-level SOCKS5/HTTP CONNECT
parsers run against scripted in-memory sockets (no network).
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from sms_tool.providers import mailbox_gmail as mg
from sms_tool.mailbox.types import MailboxAccount


def test_auth_mode_and_credentials_rules() -> None:
    assert mg.mailbox_auth_mode(MailboxAccount(email="a@gmail.com", auth_mode="app_password")) == "app_password"
    assert mg.mailbox_auth_mode(MailboxAccount(email="a@gmail.com", password="pw")) == "app_password"
    assert mg.mailbox_auth_mode(MailboxAccount(email="a@gmail.com", access_token="at")) == "oauth_refresh"
    assert (
        mg.mailbox_auth_mode(MailboxAccount(email="a@gmail.com", refresh_token="rt", token="cid", client_secret="cs"))
        == "oauth_refresh"
    )
    assert mg.mailbox_auth_mode(MailboxAccount(email="a@gmail.com")) == ""

    assert mg.mailbox_has_credentials(MailboxAccount(email="a@outlook.com", password="pw")) is False
    assert mg.mailbox_has_credentials(MailboxAccount(email="a@gmail.com", password="abcd efgh ijkl mnop")) is True
    assert mg.mailbox_has_credentials(MailboxAccount(email="a@gmail.com", access_token="at")) is True
    assert (
        mg.mailbox_has_credentials(
            MailboxAccount(email="a@gmail.com", token="cid", client_secret="cs", refresh_token="rt")
        )
        is True
    )
    assert mg.mailbox_has_credentials(MailboxAccount(email="a@gmail.com", token="cid", client_secret="cs")) is False


def test_refresh_gmail_access_token(monkeypatch) -> None:
    def fake_post(url, data: dict, **kw):
        assert data["grant_type"] == "refresh_token" and data["client_id"] == "cid"
        return SimpleNamespace(
            status_code=200, text="", json=lambda: {"access_token": "new-at", "refresh_token": "new-rt"}
        )

    monkeypatch.setattr(mg.curl_requests, "post", fake_post)
    rotated = []
    monkeypatch.setattr(mg.ports, "apply_rotation", lambda mb, previous, current: rotated.append((previous, current)))
    mbox = MailboxAccount(email="a@gmail.com", token="cid", client_secret="cs", refresh_token="old-rt")
    assert mg.refresh_gmail_access_token(mbox, {}, proxy="http://p:1") == "new-at"
    assert mbox.access_token == "new-at" and rotated == [("old-rt", "new-rt")]

    with pytest.raises(RuntimeError, match="requires client_id"):
        mg.refresh_gmail_access_token(MailboxAccount(email="a@gmail.com"), {})

    monkeypatch.setattr(
        mg.curl_requests,
        "post",
        lambda *a, **k: SimpleNamespace(status_code=400, text="bad", json=lambda: (_ for _ in ()).throw(ValueError())),
    )
    with pytest.raises(RuntimeError, match="refresh failed"):
        mg.refresh_gmail_access_token(mbox, {})

    monkeypatch.setattr(
        mg.curl_requests, "post", lambda *a, **k: SimpleNamespace(status_code=200, text="", json=lambda: {})
    )
    with pytest.raises(RuntimeError, match="empty access token"):
        mg.refresh_gmail_access_token(mbox, {})


class _FakeSMTP:
    def __init__(self, *args, **kwargs) -> None:
        self.actions: list = []
        self.auth_code = 235

    def ehlo(self):
        self.actions.append("ehlo")

    def starttls(self, **kw):
        self.actions.append("starttls")

    def docmd(self, cmd, arg):
        self.actions.append(("docmd", cmd))
        return self.auth_code, b"resp"

    def login(self, email, password):
        self.actions.append(("login", email))

    def send_message(self, msg):
        self.sent = msg

    def quit(self):
        self.actions.append("quit")


def test_send_gmail_message_paths(monkeypatch) -> None:
    servers: list[_FakeSMTP] = []

    def make_ssl(*a, **k):
        s = _FakeSMTP()
        servers.append(s)
        return s

    monkeypatch.setattr(mg.smtplib, "SMTP_SSL", make_ssl)
    monkeypatch.setattr(mg.smtplib, "SMTP", make_ssl)

    # app password + ssl + html body
    mbox = MailboxAccount(email="from@gmail.com", password="abcd efgh ijkl mnop", sender_name="Alice")
    res = mg.send_gmail_message(mbox, "a@x.com, b@x.com", "Hi", text_body="hello", html_body="<b>hi</b>")
    assert res["ok"] is True and res["to"] == ["a@x.com", "b@x.com"]
    assert ("login", "from@gmail.com") in servers[-1].actions and servers[-1].actions[-1] == "quit"

    # oauth refresh via docmd, non-ssl STARTTLS
    mbox2 = MailboxAccount(email="o@gmail.com", access_token="tok")
    servers.clear()
    res2 = mg.send_gmail_message(mbox2, ["x@y.com"], "", cfg={"smtp_use_ssl": False})
    assert res2["ok"] is True and res2["auth_mode"] == "oauth_refresh" and res2["subject"] == "Gmail test"
    assert "starttls" in servers[-1].actions

    # oauth docmd failure
    bad_server = _FakeSMTP()
    bad_server.auth_code = 535
    monkeypatch.setattr(mg.smtplib, "SMTP_SSL", lambda *a, **k: bad_server)
    with pytest.raises(RuntimeError, match="oauth auth failed"):
        mg.send_gmail_message(mbox2, "x@y.com", "s")

    # no recipients
    with pytest.raises(RuntimeError, match="at least one recipient"):
        mg.send_gmail_message(mbox2, " , ", "subject")


class _FakeSock:
    def __init__(self, chunks: list[bytes]) -> None:
        self.chunks = list(chunks)
        self.sent = b""
        self.closed = False

    def recv(self, n: int) -> bytes:
        return self.chunks.pop(0) if self.chunks else b""

    def sendall(self, data: bytes) -> None:
        self.sent += data

    def close(self) -> None:
        self.closed = True


def test_socket_recv_and_request_builders() -> None:
    assert mg._recv_exact(_FakeSock([b"ab", b"cd"]), 4) == b"abcd"
    with pytest.raises(RuntimeError, match="closed unexpectedly"):
        mg._recv_exact(_FakeSock([b"ab"]), 4)
    assert (
        mg._recv_until(_FakeSock([b"HTTP/1.1 ", b"200 OK\r\n\r\nextra"]), b"\r\n\r\n")
        == b"HTTP/1.1 200 OK\r\n\r\nextra"
    )
    with pytest.raises(RuntimeError, match="too large"):
        mg._recv_until(_FakeSock([b"123456"]), b"zzz", limit=3)

    # socks5 domain request
    req = mg._socks5_connect_request("example.com", 443, remote_dns=True)
    assert req.startswith(b"\x05\x01\x00\x03") and len(req) == 7 + len("example.com")
    with pytest.raises(RuntimeError, match="too long"):
        mg._socks5_connect_request(("a" * 50 + ".") * 6 + "com", 443, remote_dns=True)
    # socks5 local IPv4 request
    ipv4 = mg._socks5_connect_request("127.0.0.1", 80, remote_dns=False)
    assert ipv4 == b"\x05\x01\x00\x01\x7f\x00\x00\x01\x00\x50"


def test_socks5_socket_handshake_variants(monkeypatch) -> None:
    # no-auth, IPv4 reply
    sock = _FakeSock([b"\x05\x00", b"\x05\x00\x00\x01", b"\x7f\x00\x00\x01", b"\x00\x50"])
    monkeypatch.setattr(mg, "_create_tcp_socket", lambda *a, **k: sock)
    out = mg._create_socks5_socket("127.0.0.1", 443, {"host": "p", "port": 1080}, remote_dns=False)
    assert out is sock and sock.sent.startswith(b"\x05\x01\x00")

    # user/pass auth, domain reply
    domain_len = len("b.example")
    sock2 = _FakeSock([b"\x05\x02", b"\x01\x00", b"\x05\x00\x00\x03", bytes([domain_len]), b"b.example", b"\x01\xbb"])
    monkeypatch.setattr(mg, "_create_tcp_socket", lambda *a, **k: sock2)
    assert (
        mg._create_socks5_socket("a.example", 443, {"host": "p", "port": 1080, "username": "u", "password": "pw"})
        is sock2
    )

    # auth failure closes socket
    bad = _FakeSock([b"\x05\x02", b"\x01\x01"])
    monkeypatch.setattr(mg, "_create_tcp_socket", lambda *a, **k: bad)
    with pytest.raises(RuntimeError, match="username/password auth failed"):
        mg._create_socks5_socket("a.example", 443, {"host": "p", "port": 1080, "username": "u", "password": "bad"})
    assert bad.closed is True

    # method 0xFF -> no acceptable method
    no_method = _FakeSock([b"\x05\xff"])
    monkeypatch.setattr(mg, "_create_tcp_socket", lambda *a, **k: no_method)
    with pytest.raises(RuntimeError, match="no acceptable auth method"):
        mg._create_socks5_socket("a.example", 443, {"host": "p", "port": 1080})

    # invalid ATYP in reply
    bad_atyp = _FakeSock([b"\x05\x00", b"\x05\x00\x00\x09"])
    monkeypatch.setattr(mg, "_create_tcp_socket", lambda *a, **k: bad_atyp)
    with pytest.raises(RuntimeError, match="invalid address type"):
        mg._create_socks5_socket("a.example", 443, {"host": "p", "port": 1080})


def test_http_connect_socket_and_proxy_parse(monkeypatch) -> None:
    sock = _FakeSock([b"HTTP/1.1 200 Connection established\r\n\r\n"])
    monkeypatch.setattr(mg, "_create_tcp_socket", lambda *a, **k: sock)
    proxy = mg._parse_proxy_url("socks5://u:p@127.0.0.1")
    assert proxy["port"] == 1080 and proxy["scheme"] == "socks5" and proxy["username"] == "u"

    http_proxy = mg._parse_proxy_url("http://user:pw@proxy.local")
    http_proxy["host"] = "proxy.local"
    http_proxy["port"] = 8080
    assert mg._create_http_connect_socket("chatgpt.com", 443, http_proxy) is sock
    assert b"Proxy-Authorization: Basic " in sock.sent

    bad = _FakeSock([b"HTTP/1.1 407 Proxy Auth Required\r\n\r\n"])
    monkeypatch.setattr(mg, "_create_tcp_socket", lambda *a, **k: bad)
    with pytest.raises(RuntimeError, match="CONNECT failed"):
        mg._create_http_connect_socket("chatgpt.com", 443, http_proxy)
    assert bad.closed is True

    with pytest.raises(RuntimeError, match="empty"):
        mg._parse_proxy_url("")
    with pytest.raises(RuntimeError, match="invalid"):
        mg._parse_proxy_url("http://")


def test_text_and_bool_normalizers(monkeypatch) -> None:
    monkeypatch.setattr(mg, "_NATIVE_HTML_TO_TEXT", None)
    assert mg._html_to_text("<style>x{}</style><p>Hello&nbsp;world</p>") == "Hello world"
    assert mg._normalize_app_password("abcd efgh ijkl mnop") == "abcdefghijklmnop"
    assert mg._normalize_app_password("short") == "short"
    assert mg._normalize_recipients("a@x.com, b@x.com; a@x.com\n") == ["a@x.com", "b@x.com"]
    assert mg._normalize_recipients(["a@x.com", "A@x.com"]) == ["a@x.com"]
    assert mg._as_bool(None, True) is True
    assert mg._as_bool("yes", False) is True
    assert mg._as_bool("no", True) is False
    assert mg._as_bool(True, False) is True


def test_xoauth2_and_imap_client(monkeypatch) -> None:
    assert mg._xoauth2_string("a@gmail.com", "tok") == b"user=a@gmail.com\x01auth=Bearer tok\x01\x01"
    sentinel = object()
    monkeypatch.setattr(mg.imaplib, "IMAP4_SSL", lambda *a, **k: sentinel)
    assert mg._imap_ssl_client("imap.gmail.com") is sentinel
    fake_proxy_client = object()
    monkeypatch.setattr(mg, "_ProxiedIMAP4_SSL", lambda *a, **k: fake_proxy_client)
    assert mg._imap_ssl_client("imap.gmail.com", proxy="http://p:8080") is fake_proxy_client


def test_gmail_imap_auth_xoauth2(monkeypatch) -> None:
    class FakeIMAP:
        def __init__(self, codes):
            self.codes = list(codes)

        def authenticate(self, mechanism, callback):
            result = self.codes.pop(0)
            if isinstance(result, Exception):
                raise result
            return result, b""

    import imaplib

    mbox = MailboxAccount(email="a@gmail.com", access_token="good")
    mg._gmail_imap_auth_xoauth2(FakeIMAP(["OK"]), mbox, lambda scope: "fresh")
    assert mbox.access_token == "good"

    # first fails with IMAP4.error -> refetch token -> second OK
    mbox2 = MailboxAccount(email="a@gmail.com", access_token="stale")
    mg._gmail_imap_auth_xoauth2(FakeIMAP([imaplib.IMAP4.error("bad"), "OK"]), mbox2, lambda scope: "fresh-tok")
    assert mbox2.access_token == "fresh-tok"

    with pytest.raises(RuntimeError, match="XOAUTH2 failed"):
        mg._gmail_imap_auth_xoauth2(FakeIMAP(["NO", "NO"]), mbox2, lambda scope: "t")


def test_fetch_gmail_imap_messages_with_fake_client(monkeypatch) -> None:
    raw_email = b"From: noreply@openai.com\r\nSubject: Test\r\n\r\nBody"
    shaped = {"id": "msg-1", "message_id": "msg-1"}
    monkeypatch.setattr(mg, "imap_message_to_graph_shape", lambda folder, num, data: dict(shaped))

    class FakeMail:
        def __init__(self) -> None:
            self.logged_out = False

        def login(self, email, pw):
            self.creds = (email, pw)

        def select(self, folder, readonly=True):
            return "OK", [b"1"]

        def search(self, *a):
            return "OK", [b"1 2"]

        def fetch(self, num, spec):
            return "OK", [(b"1 (RFC822)", raw_email)]

        def logout(self):
            self.logged_out = True

    client = FakeMail()
    monkeypatch.setattr(mg, "_imap_ssl_client", lambda *a, **k: client)
    monkeypatch.setattr(mg, "discover_imap_folders", lambda mail, folders: ["INBOX"])

    mbox = MailboxAccount(email="a@gmail.com", password="abcd efgh ijkl mnop")
    msgs = mg.fetch_gmail_imap_messages(mbox, folders=["INBOX"], limit=5)
    assert len(msgs) == 1 and client.logged_out is True

    # dedup when two folders return the same message_id
    monkeypatch.setattr(mg, "discover_imap_folders", lambda mail, folders: ["INBOX", "Spam"])
    msgs2 = mg.fetch_gmail_imap_messages(mbox, folders=["INBOX"], limit=5)
    assert len(msgs2) == 1

    # oauth mode without token_fetcher raises (logout still runs)
    with pytest.raises(RuntimeError, match="token_fetcher"):
        mg.fetch_gmail_imap_messages(MailboxAccount(email="a@gmail.com", access_token="tok"))
    assert client.logged_out is True
