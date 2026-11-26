"""TailFocus: Freedom.to-style blocking for a Tailscale network.

A small DNS server (stdlib only) that the tailnet uses as its global nameserver.
Domains in active blocklists resolve to 0.0.0.0, everything else is forwarded upstream.
A web UI (tailnet only) manages blocklists, focus sessions, recurring schedules and locked mode.
"""

from __future__ import annotations

import json
import os
import socket
import socketserver
import struct
import threading
import time
import uuid
from datetime import datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

BIND_IP = os.environ.get("BIND_IP", "0.0.0.0")
DNS_PORT = int(os.environ.get("DNS_PORT", "53"))
WEB_PORT = int(os.environ.get("WEB_PORT", "8053"))
UPSTREAMS = [u.strip() for u in os.environ.get("UPSTREAMS", "1.1.1.1,9.9.9.9").split(",") if u.strip()]
DATA_FILE = Path(os.environ.get("DATA_FILE", "/data/state.json"))
TZ = ZoneInfo(os.environ.get("TZ_NAME", "Europe/Rome"))
# Seed devices (tailnet IP -> name) used on first run. Only devices picked in a block are filtered.
DEFAULT_DEVICES = json.loads(os.environ.get("DEVICES", "{}"))
BLOCK_TTL = 10  # seconds: blocked answers expire fast so unblocking is quick
MAX_TTL = 60  # clamp forwarded TTLs so a new session takes effect within a minute
# Apple: answering NXDOMAIN for these disables iCloud Private Relay, which would bypass DNS.
PRIVATE_RELAY = {"mask.icloud.com", "mask-h2.icloud.com"}

STATIC_DIR = Path(__file__).parent / "static"

DEFAULT_LISTS = {
    "social": {
        "name": "Social media",
        "domains": [
            "instagram.com", "cdninstagram.com", "facebook.com", "fbcdn.net", "fb.com",
            "messenger.com", "threads.net", "threads.com", "tiktok.com", "tiktokv.com",
            "tiktokcdn.com", "tiktokcdn-eu.com", "byteoversea.com", "ibytedtos.com",
            "x.com", "twitter.com", "twimg.com", "t.co", "reddit.com", "redd.it",
            "redditmedia.com", "redditstatic.com", "snapchat.com", "sc-cdn.net",
            "linkedin.com", "licdn.com", "pinterest.com", "pinimg.com", "bsky.app",
        ],
    },
    "video": {
        "name": "Video & streaming",
        "domains": [
            "youtube.com", "youtu.be", "ytimg.com", "googlevideo.com",
            "youtubei.googleapis.com", "youtube-nocookie.com", "netflix.com",
            "nflxvideo.net", "nflximg.net", "nflxext.com", "primevideo.com",
            "disneyplus.com", "disney-plus.net", "dssott.com", "twitch.tv",
            "ttvnw.net", "jtvnw.net", "raiplay.it", "mediasetinfinity.it",
            "dazn.com", "nowtv.it", "vimeo.com",
        ],
    },
    "news": {
        "name": "News",
        "domains": [
            "repubblica.it", "corriere.it", "ansa.it", "ilpost.it", "ilsole24ore.com",
            "lastampa.it", "fanpage.it", "news.google.com", "bbc.com", "bbc.co.uk",
            "cnn.com", "nytimes.com", "theguardian.com", "news.ycombinator.com",
        ],
    },
    "shopping": {
        "name": "Shopping",
        "domains": [
            "amazon.it", "amazon.com", "ebay.it", "ebay.com", "zalando.it",
            "temu.com", "shein.com", "aliexpress.com", "vinted.it", "subito.it",
        ],
    },
}


class LockedError(Exception):
    """Raised when a change would weaken an active locked block."""


# ---------------------------------------------------------------- state


class Store:
    """JSON-backed state: lists, one-off sessions, recurring schedules."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.lock = threading.RLock()
        if path.exists():
            self.data = json.loads(path.read_text())
        else:
            self.data = {"lists": DEFAULT_LISTS, "sessions": [], "schedules": []}
        if "devices" not in self.data:
            self.data["devices"] = dict(DEFAULT_DEVICES)
            for block in self.data["sessions"] + self.data["schedules"]:
                block.setdefault("devices", list(DEFAULT_DEVICES)[:1])
        self._save()
        self._blocked: dict[str, frozenset[str]] = {}
        self._blocked_at = 0.0

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=2))
        tmp.replace(self.path)
        self._blocked_at = 0.0  # invalidate cache

    # -- what is active now

    def _schedule_window(self, sch: dict, now: datetime) -> datetime | None:
        """Return the end time if the schedule is active at `now`, else None."""
        if not sch.get("enabled", True):
            return None
        sh, sm = map(int, sch["start"].split(":"))
        eh, em = map(int, sch["end"].split(":"))
        for back in (0, 1):  # today's window, or yesterday's overnight window
            day = (now - timedelta(days=back)).date()
            if day.weekday() not in sch["days"]:
                continue
            start = datetime(day.year, day.month, day.day, sh, sm, tzinfo=TZ)
            end = datetime(day.year, day.month, day.day, eh, em, tzinfo=TZ)
            if end <= start:
                end += timedelta(days=1)
            if start <= now < end:
                return end
        return None

    def active_blocks(self) -> list[dict]:
        """All blocks active right now: {kind, id, name, lists, locked, until}."""
        now = datetime.now(TZ)
        out = []
        with self.lock:
            for s in self.data["sessions"]:
                until = datetime.fromisoformat(s["until"])
                if until > now:
                    out.append({"kind": "session", "id": s["id"], "name": "Focus session",
                                "lists": s["lists"], "devices": s["devices"],
                                "locked": s["locked"], "until": s["until"]})
            for sch in self.data["schedules"]:
                end = self._schedule_window(sch, now)
                if end:
                    out.append({"kind": "schedule", "id": sch["id"], "name": sch["name"],
                                "lists": sch["lists"], "devices": sch["devices"],
                                "locked": sch["locked"],
                                "until": end.isoformat()})
        return out

    def locked_now(self) -> bool:
        return any(b["locked"] for b in self.active_blocks())

    def blocked_domains(self, client_ip: str) -> frozenset[str]:
        """Domains blocked right now for this device (recomputed every 5s)."""
        with self.lock:
            if time.time() - self._blocked_at >= 5:
                per_device: dict[str, set[str]] = {}
                for b in self.active_blocks():
                    domains = {d for lid in b["lists"]
                               for d in self.data["lists"].get(lid, {}).get("domains", [])}
                    for ip in b["devices"]:
                        per_device.setdefault(ip, set()).update(domains)
                self._blocked = {ip: frozenset(d) for ip, d in per_device.items()}
                self._blocked_at = time.time()
            return self._blocked.get(client_ip, frozenset())

    # -- mutations

    def _guard(self) -> None:
        if self.locked_now():
            raise LockedError("A locked block is active. You can only add more blocking until it ends.")

    def save_list(self, list_id: str | None, name: str, domains: list[str]) -> str:
        with self.lock:
            clean = sorted({normalize(d) for d in domains if normalize(d)})
            if list_id and list_id in self.data["lists"]:
                if self.locked_now():
                    old = set(self.data["lists"][list_id]["domains"])
                    if not old.issubset(clean):
                        raise LockedError("Locked: you can add domains but not remove them right now.")
            list_id = list_id or uuid.uuid4().hex[:8]
            self.data["lists"][list_id] = {"name": name.strip() or "Untitled", "domains": clean}
            self._save()
            return list_id

    def delete_list(self, list_id: str) -> None:
        with self.lock:
            self._guard()
            self.data["lists"].pop(list_id, None)
            self._save()

    def save_device(self, ip: str, name: str) -> None:
        with self.lock:
            socket.inet_aton(ip)  # raises OSError on a bad IP
            self.data["devices"][ip] = name.strip() or ip
            self._save()

    def delete_device(self, ip: str) -> None:
        with self.lock:
            self._guard()
            self.data["devices"].pop(ip, None)
            self._save()

    def start_session(self, lists: list[str], devices: list[str], minutes: int, locked: bool) -> dict:
        with self.lock:
            until = datetime.now(TZ) + timedelta(minutes=max(1, min(minutes, 24 * 60)))
            s = {"id": uuid.uuid4().hex[:8], "lists": self._valid(lists),
                 "devices": self._valid_devices(devices), "locked": bool(locked), "until": until.isoformat()}
            # drop expired sessions while we are here
            now = datetime.now(TZ)
            self.data["sessions"] = [x for x in self.data["sessions"]
                                     if datetime.fromisoformat(x["until"]) > now] + [s]
            self._save()
            return s

    def stop_session(self, session_id: str) -> None:
        with self.lock:
            self._guard()
            self.data["sessions"] = [s for s in self.data["sessions"] if s["id"] != session_id]
            self._save()

    def save_schedule(self, body: dict) -> str:
        with self.lock:
            sch_id = body.get("id")
            if sch_id:
                self._guard()
            for key in ("start", "end"):
                h, m = map(int, body[key].split(":"))
                assert 0 <= h < 24 and 0 <= m < 60
            sch = {"id": sch_id or uuid.uuid4().hex[:8], "name": body.get("name") or "Schedule",
                   "days": sorted({int(d) for d in body["days"] if 0 <= int(d) <= 6}),
                   "start": body["start"], "end": body["end"],
                   "lists": self._valid(body.get("lists", [])),
                   "devices": self._valid_devices(body.get("devices", [])),
                   "locked": bool(body.get("locked")), "enabled": bool(body.get("enabled", True))}
            self.data["schedules"] = [s for s in self.data["schedules"] if s["id"] != sch["id"]] + [sch]
            self._save()
            return sch["id"]

    def delete_schedule(self, sch_id: str) -> None:
        with self.lock:
            self._guard()
            self.data["schedules"] = [s for s in self.data["schedules"] if s["id"] != sch_id]
            self._save()

    def _valid(self, lists: list[str]) -> list[str]:
        return [lid for lid in lists if lid in self.data["lists"]]

    def _valid_devices(self, devices: list[str]) -> list[str]:
        valid = [ip for ip in devices if ip in self.data["devices"]]
        if not valid:
            raise ValueError("pick at least one device")
        return valid

    def snapshot(self) -> dict:
        with self.lock:
            return {**self.data, "active": self.active_blocks(), "locked": self.locked_now(),
                    "now": datetime.now(TZ).isoformat()}


def normalize(domain: str) -> str:
    d = domain.strip().lower()
    for prefix in ("https://", "http://"):
        if d.startswith(prefix):
            d = d[len(prefix):]
    d = d.split("/")[0].split(":")[0].strip(".")
    if d.startswith("www."):
        d = d[4:]
    return d


def is_blocked(name: str, blocked: frozenset[str]) -> bool:
    """Suffix match: blocking example.com also blocks a.b.example.com."""
    labels = name.split(".")
    return any(".".join(labels[i:]) in blocked for i in range(len(labels)))


# ---------------------------------------------------------------- DNS


def read_name(msg: bytes, off: int) -> tuple[str, int]:
    """Decode a (possibly compressed) DNS name; return (name, offset after it)."""
    labels, end, jumps = [], None, 0
    while True:
        length = msg[off]
        if length & 0xC0 == 0xC0:
            if end is None:
                end = off + 2
            off = ((length & 0x3F) << 8) | msg[off + 1]
            jumps += 1
            if jumps > 20:
                raise ValueError("pointer loop")
            continue
        off += 1
        if length == 0:
            break
        labels.append(msg[off:off + length].decode("ascii", "replace"))
        off += length
    return ".".join(labels).lower(), (end if end is not None else off)


def parse_question(msg: bytes) -> tuple[str, int, int]:
    """Return (qname, qtype, end offset of the question)."""
    name, off = read_name(msg, 12)
    qtype = struct.unpack("!H", msg[off:off + 2])[0]
    return name, qtype, off + 4


def blocked_reply(query: bytes, qtype: int, q_end: int, nxdomain: bool = False) -> bytes:
    """Answer A with 0.0.0.0, AAAA with ::, anything else with no data."""
    qid, flags = struct.unpack("!HH", query[:4])
    rd = flags & 0x0100
    rcode = 3 if nxdomain else 0
    answer = b""
    if not nxdomain and qtype in (1, 28):
        rdata = b"\x00" * (4 if qtype == 1 else 16)
        answer = b"\xc0\x0c" + struct.pack("!HHIH", qtype, 1, BLOCK_TTL, len(rdata)) + rdata
    header = struct.pack("!HHHHHH", qid, 0x8000 | rd | 0x0080 | rcode, 1, 1 if answer else 0, 0, 0)
    return header + query[12:q_end] + answer


def clamp_ttls(resp: bytes) -> bytes:
    """Cap every record TTL at MAX_TTL. Returns the original on any parse problem."""
    try:
        buf = bytearray(resp)
        qd, an, ns, ar = struct.unpack("!HHHH", resp[4:12])
        off = 12
        for _ in range(qd):
            _, off = read_name(resp, off)
            off += 4
        for _ in range(an + ns + ar):
            _, off = read_name(resp, off)
            rtype, _, ttl, rdlen = struct.unpack("!HHIH", resp[off:off + 10])
            if rtype != 41 and ttl > MAX_TTL:  # 41 = OPT, its TTL field is flags
                struct.pack_into("!I", buf, off + 4, MAX_TTL)
            off += 10 + rdlen
        return bytes(buf)
    except Exception:
        return resp


def forward_udp(query: bytes) -> bytes | None:
    for upstream in UPSTREAMS:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(2.5)
            try:
                s.sendto(query, (upstream, 53))
                resp, _ = s.recvfrom(65535)
                return resp
            except OSError:
                continue
    return None


def forward_tcp(query: bytes) -> bytes | None:
    for upstream in UPSTREAMS:
        try:
            with socket.create_connection((upstream, 53), timeout=3) as s:
                s.sendall(struct.pack("!H", len(query)) + query)
                n = struct.unpack("!H", recv_exact(s, 2))[0]
                return recv_exact(s, n)
        except OSError:
            continue
    return None


def recv_exact(s: socket.socket, n: int) -> bytes:
    data = b""
    while len(data) < n:
        chunk = s.recv(n - len(data))
        if not chunk:
            raise OSError("closed")
        data += chunk
    return data


def resolve(query: bytes, client_ip: str, via_tcp: bool) -> bytes | None:
    try:
        name, qtype, q_end = parse_question(query)
    except Exception:
        return None
    if is_blocked(name, frozenset(PRIVATE_RELAY)):
        return blocked_reply(query, qtype, q_end, nxdomain=True)
    if is_blocked(name, STORE.blocked_domains(client_ip)):
        return blocked_reply(query, qtype, q_end)
    resp = forward_tcp(query) if via_tcp else forward_udp(query)
    return clamp_ttls(resp) if resp else None


class UDPHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        query, sock = self.request
        resp = resolve(query, self.client_address[0], via_tcp=False)
        if resp:
            sock.sendto(resp, self.client_address)


class TCPHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        self.request.settimeout(10)
        try:
            while True:
                n = struct.unpack("!H", recv_exact(self.request, 2))[0]
                resp = resolve(recv_exact(self.request, n), self.client_address[0], via_tcp=True)
                if not resp:
                    return
                self.request.sendall(struct.pack("!H", len(resp)) + resp)
        except OSError:
            return


class ThreadingUDP(socketserver.ThreadingUDPServer):
    daemon_threads = True
    allow_reuse_address = True


class ThreadingTCP(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True


# ---------------------------------------------------------------- web


class Web(BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:  # keep logs quiet
        pass

    def _json(self, code: int, body: object) -> None:
        raw = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self) -> None:
        if self.path == "/api/state":
            return self._json(200, STORE.snapshot())
        files = {"/": ("index.html", "text/html"), "/manifest.json": ("manifest.json", "application/json"),
                 "/apple-touch-icon.png": ("apple-touch-icon.png", "image/png"),
                 "/icon-192.png": ("icon-192.png", "image/png"), "/icon-512.png": ("icon-512.png", "image/png")}
        if self.path in files:
            fname, ctype = files[self.path]
            raw = (STATIC_DIR / fname).read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype if ctype.startswith("image/") else f"{ctype}; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)
            return
        self._json(404, {"error": "not found"})

    def do_POST(self) -> None:
        try:
            b = self._body()
            if self.path == "/api/lists":
                return self._json(200, {"id": STORE.save_list(b.get("id"), b.get("name", ""), b.get("domains", []))})
            if self.path == "/api/sessions":
                lists = b.get("lists") or list(STORE.data["lists"])
                devices = b.get("devices") or list(STORE.data["devices"])[:1]
                return self._json(200, STORE.start_session(lists, devices, int(b.get("minutes", 60)),
                                                           bool(b.get("locked"))))
            if self.path == "/api/devices":
                STORE.save_device(b["ip"], b.get("name", ""))
                return self._json(200, {"ok": True})
            if self.path == "/api/schedules":
                return self._json(200, {"id": STORE.save_schedule(b)})
            self._json(404, {"error": "not found"})
        except LockedError as e:
            self._json(423, {"error": str(e)})
        except (KeyError, ValueError, AssertionError, TypeError, OSError) as e:
            self._json(400, {"error": f"bad request: {e}"})

    def do_DELETE(self) -> None:
        try:
            parts = self.path.strip("/").split("/")
            if len(parts) != 3 or parts[0] != "api":
                return self._json(404, {"error": "not found"})
            {"lists": STORE.delete_list, "sessions": STORE.stop_session,
             "schedules": STORE.delete_schedule, "devices": STORE.delete_device}[parts[1]](parts[2])
            self._json(200, {"ok": True})
        except LockedError as e:
            self._json(423, {"error": str(e)})
        except KeyError:
            self._json(404, {"error": "not found"})


STORE = Store(DATA_FILE)


def main() -> None:
    servers = [
        ThreadingUDP((BIND_IP, DNS_PORT), UDPHandler),
        ThreadingTCP((BIND_IP, DNS_PORT), TCPHandler),
        ThreadingHTTPServer((BIND_IP, WEB_PORT), Web),
    ]
    for srv in servers:
        threading.Thread(target=srv.serve_forever, daemon=True).start()
    print(f"TailFocus: DNS on {BIND_IP}:{DNS_PORT}, UI on http://{BIND_IP}:{WEB_PORT}", flush=True)
    threading.Event().wait()


if __name__ == "__main__":
    main()
