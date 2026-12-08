"""Requests the dashboard must refuse: other web pages reaching it through the browser (DNS rebinding,
cross-site form posts), and network clients when no password is set yet."""
import pytest
from fastapi.testclient import TestClient

from headstart import security
from headstart.web.app import make_app


@pytest.mark.parametrize("value,expected", [
    ("127.0.0.1:8765", ("127.0.0.1", "8765")),
    ("LOCALHOST:8765", ("localhost", "8765")),
    ("localhost.", ("localhost", "")),
    ("[::1]:8765", ("::1", "8765")),
    ("[::1]", ("::1", "")),
    ("::1", ("", "")),                       # bare IPv6 is not a valid Host header
    ("[::1", ("", "")),
    ("[::1]x", ("", "")),
    ("evil.com/x", ("", "")),
    ("user@127.0.0.1", ("", "")),
    ("", ("", "")),
    (None, ("", "")),
])
def test_split_host(value, expected):
    assert security.split_host(value) == expected


@pytest.mark.parametrize("host,ok", [
    ("127.0.0.1:8765", True), ("localhost:8765", True), ("[::1]:8765", True), ("192.168.1.20:8765", True),
    ("100.101.102.103:8765", True),
    ("attacker.example:8765", False),         # a rebinding domain pointed at 127.0.0.1
    ("localhost.attacker.example", False),
    ("127.0.0.1.nip.io:8765", False),
    ("127.0.0.1:abc", False),
    ("", False), (None, False),
])
def test_host_allowed(host, ok):
    assert security.host_allowed(host) is ok


def test_public_url_host_and_extra_names_are_allowed():
    assert security.host_allowed("mini.tail1234.ts.net:8765", "https://mini.tail1234.ts.net:8765")
    assert security.host_allowed("Box.Local", "", ["box.local"])
    assert not security.host_allowed("other.tail1234.ts.net", "https://mini.tail1234.ts.net:8765")


@pytest.mark.parametrize("method,origin,referer,host,ok", [
    ("GET", "https://evil.example", None, "127.0.0.1:8765", True),              # reads are not blocked here
    ("POST", "http://127.0.0.1:8765", None, "127.0.0.1:8765", True),
    ("POST", None, "http://127.0.0.1:8765/job/1", "127.0.0.1:8765", True),
    ("POST", None, None, "127.0.0.1:8765", True),                              # curl, scripts
    ("POST", "https://evil.example", None, "127.0.0.1:8765", False),
    ("POST", "http://localhost:3000", None, "localhost:8765", False),           # same site, other port
    ("POST", "http://127.0.0.1:8765", None, "localhost:8765", False),           # different host name
    ("POST", "null", None, "127.0.0.1:8765", False),
    ("DELETE", None, "https://evil.example/page", "127.0.0.1:8765", False),
    ("POST", "http://127.0.0.1", None, "127.0.0.1:80", True),                  # default port written out
    ("POST", "file:///C:/x.html", None, "127.0.0.1:8765", False),
    ("PUT", "http://192.168.1.20:8765", None, "192.168.1.20:8765", True),
    ("POST", "http://127.0.0.1:8765", None, "", False),
])
def test_origin_allowed(method, origin, referer, host, ok):
    assert security.origin_allowed(method, origin, referer, host) is ok


@pytest.mark.parametrize("ip,ok", [("127.0.0.1", True), ("127.8.9.10", True), ("::1", True), ("::ffff:127.0.0.1", True),
                                   ("testclient", True), ("192.168.1.5", False), ("10.0.0.2", False), ("", False),
                                   (None, False), ("garbage", False)])
def test_is_loopback(ip, ok):
    assert security.is_loopback(ip) is ok


@pytest.fixture()
def signed_in(cfg):
    cfg["dashboard"]["password"] = "correct horse"
    c = TestClient(make_app(cfg), follow_redirects=False, client=("127.0.0.1", 50000))
    assert c.post("/login", data={"password": "correct horse", "next": "/"}).status_code == 303
    return c


def test_rebinding_host_is_refused_even_with_a_valid_session(signed_in):
    r = signed_in.get("/", headers={"host": "attacker.example:8765"})
    assert r.status_code == 403 and r.json()["error"] == "unknown host name"
    assert signed_in.get("/health", headers={"host": "attacker.example:8765"}).status_code == 403


def test_cross_site_post_is_refused_even_with_a_valid_session(signed_in):
    r = signed_in.post("/logout", headers={"origin": "https://evil.example"})
    assert r.status_code == 403
    r = signed_in.post("/login", data={"password": "x"}, headers={"origin": "http://localhost:3000"})
    assert r.status_code == 403
    # The same request from the dashboard's own pages goes through to the normal handler.
    r = signed_in.post("/login", data={"password": "wrong", "next": "/"}, headers={"origin": "http://testserver"})
    assert r.status_code == 401


def test_without_a_password_only_this_computer_is_let_in(cfg):
    cfg["dashboard"]["password"] = ""
    here = TestClient(make_app(cfg), follow_redirects=False, client=("127.0.0.1", 50000))
    assert here.get("/settings").status_code == 200
    cfg["dashboard"]["host"] = "0.0.0.0"                       # even bound to the network: no password, no remote
    lan = TestClient(make_app(cfg), follow_redirects=False, client=("192.168.1.50", 50000))
    assert lan.get("/settings").status_code == 403
    assert lan.post("/settings", data={}).status_code == 403


@pytest.mark.parametrize("target,ok", [
    ("/", True), ("/job/12?tab=packet#notes", True), ("/setup", True),
    ("//evil.example", False), ("/\\evil.example", False), ("/\\/evil.example", False),
    ("https://evil.example", False), ("javascript:alert(1)", False), ("", False), (None, False),
    ("/ok\r\nSet-Cookie: x=1", False), ("/tab\there", False),
])
def test_local_path(target, ok):
    assert security.local_path(target) is ok


def test_sign_in_never_redirects_off_the_dashboard(cfg):
    cfg["dashboard"]["password"] = "pw"
    c = TestClient(make_app(cfg), follow_redirects=False)
    r = c.post("/login", data={"password": "pw", "next": "/\\evil.example"})
    assert r.status_code == 303 and r.headers["location"] == "/today"


def test_entry_link_goes_where_asked_but_only_on_this_dashboard(cfg):
    from headstart import onboarding as ob
    cfg["dashboard"]["password"] = "pw"
    c = TestClient(make_app(cfg), follow_redirects=False, client=("127.0.0.1", 5000))
    assert c.get(f"/setup/enter?key={ob.new_entry_key()}&next=/pipeline").headers["location"] == "/pipeline"
    assert c.get(f"/setup/enter?key={ob.new_entry_key()}&next=//evil.example").headers["location"] == "/setup"
    used = ob.new_entry_key()
    c.get(f"/setup/enter?key={used}&next=/")
    assert c.get(f"/setup/enter?key={used}&next=/").headers["location"].startswith("/login"), "single use"
