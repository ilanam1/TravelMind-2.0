"""Separate, bounded observations of review-approved public source URLs."""

from dataclasses import dataclass
from datetime import date, datetime, timezone
from hashlib import sha256
from html.parser import HTMLParser
import http.client
import ipaddress
import socket
import ssl
from time import monotonic
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .providers import Unavailable, Unsafe, digest

MAX_BYTES = 256 * 1024


def public_url(url):
    try:
        p=urlsplit(url)
        if (len(url)<=2048 and p.scheme=="https" and p.hostname and p.port in (None,443)
            and not (p.username or p.password or p.fragment or p.query)
            and "." in p.hostname and not p.hostname.endswith((".local",".localhost",".internal",".test"))
            and p.hostname.isascii() and not any(ch.isspace() or ord(ch)<32 or ch=="\\" for ch in url)):
            try:
                ipaddress.ip_address(p.hostname)
            except ValueError:
                if p.netloc in (p.hostname,f"{p.hostname}:443"):
                    return p
    except (TypeError,ValueError):
        pass
    raise Unavailable("source_url_not_admitted")


@dataclass(frozen=True)
class Authority:
    """Owner-reviewed source binding, independent of provider annotations."""
    url: str
    publisher: str | None
    destination_ids: tuple[tuple[str,str],...]
    entities: tuple[str,...]
    topics: frozenset[str]
    basis: str
    timezone: str | None = None


@dataclass(frozen=True)
class CurrentWindow:
    day: date
    timezone: str

    def validate(self, now):
        if (now.tzinfo is None or not isinstance(self.day,date) or
                now.astimezone(ZoneInfo(self.timezone)).date()!=self.day):
            # E.2 supports current-day verification. Future schedules need a separate trusted window policy.
            raise Unavailable("current_window_not_confirmed")


@dataclass(frozen=True)
class Observation:
    id: str
    url: str
    publisher: str | None
    fetched_utc: str
    excerpt: str
    excerpt_sha256: str
    document_sha256: str
    provider_response_id: str
    provider_response_sha256: str
    authority: Authority
    ordinal: int

    def identity(self):
        a=self.authority
        return digest((self.url,self.fetched_utc,self.excerpt,self.document_sha256,self.provider_response_id,
                       self.provider_response_sha256,a.destination_ids,a.entities,sorted(a.topics),a.basis,
                       a.publisher,a.timezone,self.ordinal))


class PublicHTTPS:
    """TLS-verified HTTPS to operator-pinned public IPs, with no DNS lookups or redirects."""
    def __init__(self, public_addresses):
        self.addresses=dict(public_addresses)

    def __call__(self,url):
        part=public_url(url)
        try:
            address=ipaddress.ip_address(self.addresses[part.hostname])
        except (KeyError,ValueError):
            raise Unavailable("no_pinned_public_address") from None
        if (not address.is_global or address.is_multicast or address.is_reserved or
                (address.version==6 and (address.ipv4_mapped or address.sixtofour or address.teredo))):
            raise Unsafe("unsafe_source_network_address")
        session=http.client.HTTPSConnection(part.hostname,timeout=5,context=ssl.create_default_context())
        # HTTPSConnection still verifies the DNS hostname in TLS and uses that hostname for Host/SNI.
        session._create_connection=lambda _,timeout,source_address: socket.create_connection(
            (str(address),443),timeout,source_address)
        deadline=monotonic()+12
        try:
            session.request("GET",part.path or "/",headers={"Accept":"text/html, text/plain",
                            "Accept-Encoding":"identity","User-Agent":"TravelMind source validation"})
            reply=session.getresponse()
            if reply.status!=200 or reply.headers.get("Content-Encoding","identity").lower()!="identity":
                raise Unavailable("source_unavailable_or_redirect")
            mime=reply.headers.get_content_type()
            if mime not in {"text/plain","text/html"} or reply.headers.get_content_charset() not in (None,"utf-8"):
                raise Unavailable("unsupported_source_content")
            raw=bytearray()
            while len(raw)<=MAX_BYTES:
                if monotonic()>=deadline:
                    raise Unavailable("source_timeout")
                piece=reply.read1(min(8192,MAX_BYTES+1-len(raw)))
                if not piece:
                    return mime,bytes(raw)
                raw.extend(piece)
            raise Unavailable("source_byte_limit")
        except (OSError,http.client.HTTPException):
            raise Unavailable("source_transport_unavailable") from None
        finally:
            session.close()


class VisibleText(HTMLParser):
    """Extract exact decoded text-node characters in bounded visible blocks."""
    blocks={"p","li","h1","h2","h3","h4","tr","br","div","article","section","header","footer","main","table"}
    suppressed={"script","style","template","noscript","iframe","object","svg","head"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts=[]
        self.ignored=[]

    def handle_starttag(self,tag,attrs):
        if tag in self.suppressed:
            self.ignored.append(tag)
        elif not self.ignored and tag in self.blocks:
            self.parts.append("\n")

    def handle_endtag(self,tag):
        if self.ignored:
            if tag==self.ignored[-1]:
                self.ignored.pop()
        elif tag in self.blocks:
            self.parts.append("\n")

    def handle_data(self,data):
        if not self.ignored:
            self.parts.append(data)


class Observer:
    def __init__(self,budget, authorities=(), fetch=None, *, now=lambda:datetime.now(timezone.utc)):
        self.budget,self.fetch,self.now=budget,fetch,now
        self.authorities={a.url:a for a in authorities}
        if len(self.authorities)!=len(authorities) or len(authorities)>16:
            raise Unsafe("duplicate_source_policy")
        for a in authorities:
            public_url(a.url)
            if not a.basis.strip():
                raise Unsafe("missing_source_authority_basis")

    def policy(self,plan):
        entities={e.casefold() for e in plan.entities}
        targets=set(plan.query.destination_ids)
        return {u:a for u,a in self.authorities.items()
                if set(a.destination_ids)==targets and {e.casefold() for e in a.entities}==entities}

    def observe(self,result,policy):
        if self.fetch is None:
            raise Unavailable("source_observation_disabled")
        observed=[]
        for hit in [h for h in result.hits if h.url in policy][:2]:
            if policy[hit.url]!=self.authorities.get(hit.url):
                raise Unsafe("source_policy_mismatch")
            public_url(hit.url)
            receipt=self.budget.reserve("observation",observations=1)
            try:
                mime,raw=self.fetch(hit.url)
                if not isinstance(raw,bytes) or len(raw)>MAX_BYTES or mime not in {"text/plain","text/html"}:
                    raise Unavailable("unusable_source_response")
                try:
                    text=raw.decode("utf-8","strict")
                except UnicodeDecodeError:
                    raise Unavailable("source_decode_failed") from None
                if mime=="text/html":
                    parser=VisibleText()
                    parser.feed(text)
                    parser.close()
                    text="".join(parser.parts)
                a=policy[hit.url]
                timestamp=self.now()
                if timestamp.tzinfo is None:
                    raise Unsafe("source_clock_missing_timezone")
                stamp=timestamp.astimezone(timezone.utc).isoformat()
                body_hash=sha256(raw).hexdigest()
                # Store only bounded excerpts, with their exact decoded characters and hashes.
                for i,excerpt in enumerate([q for q in text.splitlines() if q.strip()][:8]):
                    excerpt=excerpt[:400]
                    fields=(hit.url, stamp, excerpt, body_hash, result.response_id, result.response_sha256,
                            a.destination_ids,a.entities,sorted(a.topics),a.basis,a.publisher,a.timezone,i)
                    observed.append(Observation(digest(fields),hit.url,a.publisher,stamp,excerpt,
                        sha256(excerpt.encode()).hexdigest(),body_hash,result.response_id,result.response_sha256,a,i))
                receipt.update(status="observed",document_sha256=body_hash)
            except Unavailable:
                receipt["status"]="observation_unavailable"
        return tuple(observed)
