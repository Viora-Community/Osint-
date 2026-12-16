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
from urllib.parse import urlsplit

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
