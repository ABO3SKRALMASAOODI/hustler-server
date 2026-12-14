"""A loopback proxy that pins every connection to the address it checked.

net_fetch checks an address and then proves it on the live socket. yt-dlp and
Chromium do their own DNS and their own connecting, so a check made before
they start says nothing about where they end up: on 13 Dec 2026 a host that
alternated between a public address and 169.254.169.254 passed
net_fetch.check_url and yt-dlp then tried the internal one (ticket #3088).

Both are pointed here instead. A name is resolved ONCE, every answer must be
public (net_fetch.resolve_public), and the connection goes to exactly that
answer, so there is no second lookup to rebind. It covers redirects,
subresources, websockets and the ffmpeg yt-dlp spawns, because all of them
reach the network through the proxy they were given.

CONNECT is tunnelled untouched (TLS stays end to end). Plain HTTP is sent on
with one request per connection. It listens on 127.0.0.1 only.
"""

import select
import socket
import socketserver
import threading
from urllib.parse import urlsplit

import net_fetch

_HEAD_MAX = 256 * 1024
_IDLE_S = 120.0
_lock = threading.Lock()
_server = None


def _dial(host, port):
    """A socket to `host` on an address that was checked, or raise."""
    literal = net_fetch._parse_ip(host)
    if literal is not None:
        if not net_fetch._ip_is_public(literal):
            raise net_fetch.PolicyError(
                "refusing a URL that points inside our network")
        addresses = [str(literal)]
    else:
        # IPv4 first: one dead IPv6 route must not cost every connection its
        # whole connect timeout.
        addresses = sorted(net_fetch.resolve_public(host),
                           key=lambda a: ":" in a)
    last = None
    for address in addresses:
        try:
            return socket.create_connection(
                (address, port), timeout=net_fetch.CONNECT_TIMEOUT_S)
        except OSError as exc:
            last = exc
    raise net_fetch.FetchError(f"could not reach {host} "
                               f"({type(last).__name__})")


def _relay(a, b):
    """Copy both ways until both sides are done or nothing moves."""
    for s in (a, b):
        s.settimeout(_IDLE_S)
    peer, reading = {a: b, b: a}, {a, b}
    while reading:
        ready, _, _ = select.select(list(reading), [], [], _IDLE_S)
        if not ready:
            return
        for s in ready:
            data = s.recv(1 << 16)
            if data:
                peer[s].sendall(data)
                continue
            reading.discard(s)
            try:
                peer[s].shutdown(socket.SHUT_WR)
            except OSError:
                return


class _Handler(socketserver.BaseRequestHandler):
    def _answer(self, code, reason):
        self.request.sendall(
            f"HTTP/1.1 {code} {reason}\r\nContent-Length: 0\r\n"
            "Connection: close\r\n\r\n".encode("latin-1"))

    def _head(self):
        buf = b""
        while b"\r\n\r\n" not in buf:
            if len(buf) > _HEAD_MAX:
                return None, b""
            chunk = self.request.recv(1 << 16)
            if not chunk:
                return None, b""
            buf += chunk
        head, rest = buf.split(b"\r\n\r\n", 1)
        return head.decode("latin-1"), rest

    def handle(self):
        upstream = None
        try:
            self.request.settimeout(_IDLE_S)
            head, rest = self._head()
            if not head:
                return
            lines = head.split("\r\n")
            parts = lines[0].split(" ")
            if len(parts) != 3:
                return self._answer(400, "Bad Request")
            method, target, version = parts
            tunnel = method.upper() == "CONNECT"
            url = urlsplit(f"//{target}" if tunnel else target)
            try:
                host, port = url.hostname, url.port or (443 if tunnel else 80)
            except ValueError:
                host = None
            if not host or not (tunnel or url.scheme == "http"):
                return self._answer(400, "Bad Request")
            try:
                upstream = _dial(host, port)
            except net_fetch.PolicyError:
                return self._answer(403, "Address inside our network refused")
            except net_fetch.FetchError:
                return self._answer(502, "Host unreachable")
            if tunnel:
                self.request.sendall(
                    b"HTTP/1.1 200 Connection established\r\n\r\n")
            else:
                path = (url.path or "/") + (f"?{url.query}" if url.query
                                            else "")
                upgrade = any(h.lower().startswith("upgrade:")
                              for h in lines[1:])
                keep = [h for h in lines[1:] if h.split(":", 1)[0].lower()
                        not in ({"proxy-connection", "proxy-authorization"}
                                | (set() if upgrade else
                                   {"connection", "keep-alive"}))]
                if not upgrade:
                    keep.append("Connection: close")
                upstream.sendall("\r\n".join(
                    [f"{method} {path} {version}"] + keep + ["", ""]
                ).encode("latin-1"))
            if rest:
                upstream.sendall(rest)
            _relay(self.request, upstream)
        except OSError:
            pass        # either side hung up: nothing left to tell it
        finally:
            if upstream is not None:
                upstream.close()


class _Server(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 128

    def handle_error(self, request, client_address):
        pass


def url():
    """http://127.0.0.1:<port> of this process's guard, started on first use."""
    global _server
    with _lock:
        if _server is None:
            server = _Server(("127.0.0.1", 0), _Handler)
            threading.Thread(target=server.serve_forever, daemon=True,
                             name="egress-guard").start()
            _server = server
        return f"http://127.0.0.1:{_server.server_address[1]}"
