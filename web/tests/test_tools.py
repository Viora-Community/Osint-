import pytest
from fastapi.testclient import TestClient

from web import tools
from web.app import create_app
from web.config import Settings


@pytest.mark.parametrize("value", ["localhost", "127.0.0.1", "[::1]", "10.0.0.5", "a.com:8080", "me@example.com", ""])
def test_addresses_ports_and_emails_are_refused(value):
    with pytest.raises(tools.ToolError):
        tools.clean_host(value)


def test_a_full_link_is_reduced_to_its_domain():
    assert tools.clean_host(" https://Example.COM/a?b=1 ") == "example.com"


@pytest.mark.parametrize("address", ["127.0.0.1", "10.1.2.3", "169.254.169.254", "192.168.0.1", "::1", "::ffff:10.0.0.1"])
def test_a_domain_pointing_inside_the_network_is_never_contacted(monkeypatch, address):
    monkeypatch.setattr(tools.socket, "getaddrinfo", lambda *a, **k: [(0, 0, 0, "", ("93.184.216.34", 443)), (0, 0, 0, "", (address, 443))])
    with pytest.raises(tools.ToolError):
        tools.website_report("sneaky.example.com")


def test_domain_report_leaves_out_people(monkeypatch):
    monkeypatch.setattr(tools, "dns_records", lambda name, kind: ["v=DMARC1; p=none"] if name.startswith("_dmarc") else (["v=spf1 -all"] if kind == "TXT" else []))

    class Reply:
        status_code = 200

        def json(self):
            card = lambda name: ["vcard", [["fn", {}, "text", name]]]
            return {"events": [{"eventAction": "registration", "eventDate": "2001-02-03T00:00:00Z"}],
                    "entities": [{"roles": ["registrar"], "vcardArray": card("Some Registrar")},
                                 {"roles": ["registrant"], "vcardArray": card("A Private Person")}]}

    monkeypatch.setattr(tools.requests, "get", lambda *a, **k: Reply())
    report = tools.domain_report("example.com")
    assert report["registration"]["registrar"] == "Some Registrar" and report["registration"]["created"] == "2001-02-03"
    assert report["email_protection"] == {"spf": True, "dmarc": True}
    assert "A Private Person" not in str(report)


def test_the_page_and_api_are_served():
    client = TestClient(create_app(Settings()))
    page = client.get("/tools")
    assert page.status_code == 200 and "api.pwnedpasswords.com" in page.headers["content-security-policy"]
    assert client.post("/api/tools/website", json={"domain": "localhost"}).status_code == 422


@pytest.mark.parametrize("value", ["ftp://example.com", "https://example.com:8443/", "https://me@example.com/", "http://127.0.0.1/", "http://localhost/"])
def test_unsafe_links_are_not_traced(value):
    with pytest.raises(tools.ToolError):
        tools.trace_link(value)


def test_a_redirect_into_the_network_is_never_followed(monkeypatch):
    class Reply:
        status = 302

        def getheader(self, name, default=""):
            return "http://inside.example.com/admin"

    contacted = []
    monkeypatch.setattr(tools.socket, "getaddrinfo", lambda host, *a, **k: [(0, 0, 0, "", ("10.0.0.1" if host.startswith("inside") else "93.184.216.34", 443))])
    monkeypatch.setattr(tools._Pinned, "request", lambda self, *a, **k: contacted.append(self.host))
    monkeypatch.setattr(tools._Pinned, "getresponse", lambda self: Reply())
    with pytest.raises(tools.ToolError):
        tools.trace_link("https://outside.example.com/x")
    assert contacted == ["outside.example.com"]


@pytest.mark.parametrize("value", ["127.0.0.1", "10.0.0.1", "::1", "224.0.0.1"])
def test_private_addresses_are_not_looked_up(value):
    with pytest.raises(tools.ToolError):
        tools.network_report(value)


def test_network_report_leaves_out_contacts(monkeypatch):
    class Reply:
        status_code = 200

        def json(self):
            return {"name": "EXAMPLE-NET", "country": "US", "entities": [{"handle": "A Private Person"}]}

    monkeypatch.setattr(tools.requests, "get", lambda *a, **k: Reply())
    report = tools.network_report("93.184.216.34")
    assert report["network"]["name"] == "EXAMPLE-NET" and "A Private Person" not in str(report)
