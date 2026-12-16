"""Checks about domains and websites. They report on infrastructure, not on people: registration contacts
are never returned."""
from __future__ import annotations

import http.client
import ipaddress
import re
import socket
import ssl
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Optional
from urllib.parse import quote, urljoin, urlsplit

import requests

DOH = "https://cloudflare-dns.com/dns-query"
RDAP = "https://rdap.org/domain/"
HOST_RE = re.compile(r"(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+([a-z]{2,63}|xn--[a-z0-9-]{2,59})")
RECORD_CODES = {"A": 1, "AAAA": 28, "MX": 15, "NS": 2, "TXT": 16}
SECURITY_HEADERS = {
    "Strict-Transport-Security": "Tells browsers to always use HTTPS.",
    "Content-Security-Policy": "Limits what scripts can run on the page.",
    "X-Content-Type-Options": "Stops browsers guessing file types.",
    "X-Frame-Options": "Stops other sites framing this one.",
    "Referrer-Policy": "Controls what address is shared with other sites.",
}


class ToolError(Exception):
    pass


def clean_host(value: str) -> str:
    """'https://Example.com/path' -> 'example.com'. Rejects addresses, ports, logins and local names."""
    text = value.strip().lower()
    try:
        parts = urlsplit(text if "://" in text else "//" + text)
        host, port = (parts.hostname or "").rstrip("."), parts.port
    except ValueError:
        host, port = "", None
    if port or "@" in text or not HOST_RE.fullmatch(host):
        raise ToolError("Enter a domain name such as example.com.")
    return host


def dns_records(name: str, kind: str) -> Optional[list[str]]:
    """None means the lookup failed, which is different from having no records."""
    try:
        reply = requests.get(DOH, params={"name": name, "type": kind}, headers={"Accept": "application/dns-json"}, timeout=8)
        reply.raise_for_status()
        answers = reply.json().get("Answer", [])
    except (requests.RequestException, ValueError):
        return None
    values = [str(a.get("data", "")) for a in answers if a.get("type") == RECORD_CODES[kind]]
    if kind == "TXT":
        values = [v.replace('" "', "").strip('"') for v in values]
    return [v[:500] for v in values][:30]


def registration(domain: str) -> Optional[dict]:
    try:
        reply = requests.get(RDAP + domain, timeout=10, headers={"Accept": "application/rdap+json"})
        if reply.status_code != 200:
            return None
        data = reply.json()
        registrar = ""
        for entity in data.get("entities", []):
            if "registrar" in entity.get("roles", []):  # the company only; other contacts are people
                for field in entity.get("vcardArray", [None, []])[1]:
                    if field[0] == "fn":
                        registrar = str(field[3])[:120]
        events = {e.get("eventAction"): str(e.get("eventDate", ""))[:10] for e in data.get("events", [])}
        return {"registrar": registrar, "created": events.get("registration", ""),
                "expires": events.get("expiration", ""), "status": [str(s)[:60] for s in data.get("status", [])][:8]}
    except (requests.RequestException, ValueError, TypeError, IndexError, AttributeError):
        return None


def domain_report(value: str) -> dict:
    host = clean_host(value)
    with ThreadPoolExecutor(max_workers=7) as pool:
        records = {kind: pool.submit(dns_records, host, kind) for kind in RECORD_CODES}
        dmarc = pool.submit(dns_records, "_dmarc." + host, "TXT")
        whois = pool.submit(registration, host)
        records = {kind: job.result() for kind, job in records.items()}
        dmarc, whois = dmarc.result(), whois.result()

    def has(values: Optional[list[str]], prefix: str) -> Optional[bool]:
        return None if values is None else any(v.lower().startswith(prefix) for v in values)

    return {"domain": host, "records": records, "registration": whois,
            "email_protection": {"spf": has(records["TXT"], "v=spf1"), "dmarc": has(dmarc, "v=dmarc1")}}


def public_address(host: str, port: int) -> str:
    """One address for the host, only if every address it has is on the public internet."""
    try:
        found = [info[4][0] for info in socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)]
    except OSError:
        raise ToolError("That domain has no address.") from None
    for address in found:
        ip = ipaddress.ip_address(address.split("%")[0])
        if not ip.is_global or ip.is_multicast:
            raise ToolError("Only public websites can be checked.")
    return sorted(found, key=lambda a: ":" in a)[0]  # IPv4 first


class _Pinned(http.client.HTTPSConnection):
    """Connects to the address that was checked, so a second DNS answer cannot redirect the request inward."""

    def __init__(self, host: str, address: str) -> None:
        super().__init__(host, 443, timeout=8, context=ssl.create_default_context())
        self.address = address

    def connect(self) -> None:
        raw = socket.create_connection((self.address, self.port), self.timeout)
        self.sock = self._context.wrap_socket(raw, server_hostname=self.host)


def website_report(value: str) -> dict:
    host = clean_host(value)
    connection = _Pinned(host, public_address(host, 443))
    try:
        connection.request("GET", "/", headers={"User-Agent": "Sherlock-Web site check"})
        certificate = connection.sock.getpeercert()
        reply = connection.getresponse()
        headers = {k.lower(): v for k, v in reply.getheaders()}
    except ssl.SSLCertVerificationError as error:
        return {"host": host, "https": False, "problem": f"The certificate is not trusted: {error.verify_message}."}
    except (OSError, http.client.HTTPException):
        return {"host": host, "https": False, "problem": "No secure (HTTPS) connection could be made."}
    finally:
        connection.close()
    issuer = dict(pair for group in certificate.get("issuer", ()) for pair in group)
    expires = ssl.cert_time_to_seconds(certificate["notAfter"])
    return {
        "host": host, "https": True, "status": reply.status,
        "redirects_to": headers.get("location", "")[:300],
        "certificate": {"issuer": issuer.get("organizationName", ""), "days_left": int((expires - time.time()) // 86400)},
        "headers": [{"name": name, "present": name.lower() in headers, "why": why} for name, why in SECURITY_HEADERS.items()],
    }


class _PinnedPlain(http.client.HTTPConnection):
    """The plain-HTTP form of _Pinned."""

    def __init__(self, host: str, address: str) -> None:
        super().__init__(host, 80, timeout=8)
        self.address = address

    def connect(self) -> None:
        self.sock = socket.create_connection((self.address, self.port), self.timeout)


def trace_link(value: str) -> dict:
    """Follows a link one redirect at a time, checking every hop before it is contacted."""
    url = value.strip()
    if "://" not in url:
        url = "https://" + url
    hops: list[dict] = []
    for _ in range(8):
        try:
            parts = urlsplit(url)
            port = parts.port
        except ValueError:
            raise ToolError("Enter a web link such as https://example.com/page.") from None
        default = {"http": 80, "https": 443}.get(parts.scheme)
        if not default or port not in (None, default) or "@" in parts.netloc:
            raise ToolError("Only ordinary http and https links can be traced.")
        host = clean_host(parts.hostname or "")
        address = public_address(host, default)
        kind = _Pinned if parts.scheme == "https" else _PinnedPlain
        connection = kind(host, address)
        path = quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~")
        if parts.query:
            path += "?" + quote(parts.query, safe="/%:@!$&'()*+,;=-._~?")
        try:
            connection.request("GET", path, headers={"User-Agent": "Sherlock-Web link check"})
            reply = connection.getresponse()
            status, location = reply.status, reply.getheader("location", "")
        except (OSError, http.client.HTTPException):
            hops.append({"url": url[:500], "status": None})
            return {"hops": hops, "complete": False}
        finally:
            connection.close()
        hops.append({"url": url[:500], "status": status})
        if status not in (301, 302, 303, 307, 308) or not location:
            return {"hops": hops, "complete": True}
        url = urljoin(url, location)[:2000]
    return {"hops": hops, "complete": False}


def network_report(value: str) -> dict:
    """Which network an address belongs to. Contact entries are never returned."""
    text = value.strip()
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        address = ipaddress.ip_address(public_address(clean_host(text), 443))
    if not address.is_global or address.is_multicast:
        raise ToolError("Enter a public IP address or a domain name.")
    try:
        reply = requests.get(f"https://rdap.org/ip/{address}", timeout=10, headers={"Accept": "application/rdap+json"})
        data = reply.json() if reply.status_code == 200 else None
    except (requests.RequestException, ValueError):
        data = None
    if not isinstance(data, dict):
        return {"address": str(address), "network": None}
    keys = {"name": "name", "country": "country", "start": "startAddress", "end": "endAddress", "type": "type"}
    return {"address": str(address), "network": {k: str(data.get(v, ""))[:120] for k, v in keys.items()}}


def archive_report(value: str) -> dict:
    """The oldest and newest Internet Archive copies of a site's front page."""
    host = clean_host(value)

    def closest(timestamp: str) -> Optional[dict]:
        reply = requests.get("https://archive.org/wayback/available",
                             params={"url": host, "timestamp": timestamp}, timeout=10)
        reply.raise_for_status()
        found = reply.json().get("archived_snapshots", {}).get("closest")
        if not found:
            return None
        stamp = str(found.get("timestamp", ""))
        link = str(found.get("url", "")).replace("http://", "https://", 1)
        if not link.startswith("https://web.archive.org/"):
            return None
        return {"date": f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}", "url": link[:500]}

    try:
        oldest, newest = closest("19960101"), closest("99991231")
    except (requests.RequestException, ValueError, AttributeError):
        raise ToolError("The web archive didn't answer. Try again shortly.") from None
    return {"domain": host, "oldest": oldest, "newest": newest}
