#!/usr/bin/env python3
"""throughput_test.py: how fast does a file download through a proxy?

  serve   serve one fixed-size file of random bytes (optionally over TLS and
          optionally capped at a rate), so every run downloads the same thing
  run     download that file (or any URL) several times directly and through
          each proxy, on a fresh connection each time, and report MB/s per
          round plus median, mean, spread and slowest/fastest per proxy

Standard library only, Python 3.8+. MIT licensed, maintained by Proxy302.
"""
import argparse
import base64
import http.client
import ipaddress
import os
import socket
import ssl
import statistics
import struct
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit

VERSION = "1.0"
CHUNK = 64 * 1024


# ---------------------------------------------------------------- serve

class FileHandler(BaseHTTPRequestHandler):
    server_version = "throughput-test/" + VERSION
    sys_version = ""
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        data = self.server.payload
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        rate = self.server.rate  # bytes per second, 0 = unlimited
        start = time.perf_counter()
        sent = 0
        view = memoryview(data)
        try:
            while sent < len(data):
                n = min(CHUNK, len(data) - sent)
                self.wfile.write(view[sent:sent + n])
                sent += n
                if rate:
                    ahead = sent / rate - (time.perf_counter() - start)
                    if ahead > 0:
                        time.sleep(ahead)
        except (BrokenPipeError, ConnectionResetError):
            pass
        self.close_connection = True

    def log_message(self, fmt, *args):
        if not self.server.quiet:
            sys.stderr.write("%s  %s\n" % (self.client_address[0], fmt % args))


def cmd_serve(a):
    httpd = ThreadingHTTPServer((a.bind, a.port), FileHandler)
    httpd.payload = os.urandom(int(a.size_mb * 1_000_000))
    httpd.rate = int(a.limit_mbps * 1_000_000) if a.limit_mbps else 0
    httpd.quiet = a.quiet
    scheme = "http"
    if a.cert:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(a.cert, a.key)
        httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
        scheme = "https"
    cap = ("capped at %g MB/s" % a.limit_mbps) if a.limit_mbps else "no rate cap"
    print("serving %g MB of random bytes on %s://%s:%d/ (any path), %s"
          % (a.size_mb, scheme, a.bind, a.port, cap), flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


# ---------------------------------------------------------------- run

class ProxyError(Exception):
    pass


def parse_proxy(text):
    if text == "direct":
        return None
    if "://" not in text:
        parts = text.split(":")
        if len(parts) == 2:
            text = "http://%s:%s" % tuple(parts)
        elif len(parts) == 4:
            text = "http://%s:%s@%s:%s" % (parts[2], parts[3], parts[0], parts[1])
        else:
            raise SystemExit("cannot read proxy %r" % text)
    u = urlsplit(text)
    if u.scheme not in ("http", "socks5", "socks5h"):
        raise SystemExit("unsupported proxy scheme %r (use http, socks5 or socks5h)" % u.scheme)
    if not u.hostname or not u.port:
        raise SystemExit("proxy %r needs a host and a port" % text)
    user = unquote(u.username) if u.username else None
    return {
        "scheme": u.scheme, "host": u.hostname, "port": u.port,
        "user": user, "password": unquote(u.password) if u.password else "",
        "label": "%s://%s%s:%d" % (u.scheme, (user + ":****@") if user else "", u.hostname, u.port),
    }


def recv_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ProxyError("proxy closed the connection during the handshake")
        buf += chunk
    return buf


def basic(p):
    raw = ("%s:%s" % (p["user"], p["password"])).encode()
    return "Basic " + base64.b64encode(raw).decode()


def socks5_tunnel(sock, p, host, port):
    methods = [0x00, 0x02] if p["user"] else [0x00]
    sock.sendall(bytes([5, len(methods)] + methods))
    _, method = recv_exact(sock, 2)
    if method == 0x02:
        u, w = p["user"].encode(), p["password"].encode()
        sock.sendall(bytes([1, len(u)]) + u + bytes([len(w)]) + w)
        if recv_exact(sock, 2)[1] != 0:
            raise ProxyError("SOCKS5 login refused")
    elif method != 0x00:
        raise ProxyError("SOCKS5 proxy offered no usable login method")
    if p["scheme"] == "socks5h":
        h = host.encode()
        addr = bytes([3, len(h)]) + h
    else:
        ip = ipaddress.ip_address(socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)[0][4][0])
        addr = (b"\x01" if ip.version == 4 else b"\x04") + ip.packed
    sock.sendall(b"\x05\x01\x00" + addr + struct.pack(">H", port))
    rep = recv_exact(sock, 4)
    if rep[1] != 0:
        raise ProxyError("SOCKS5 connect failed, reply 0x%02x" % rep[1])
    skip = {1: 4, 4: 16}.get(rep[3])
    if skip is None:
        skip = recv_exact(sock, 1)[0]
    recv_exact(sock, skip + 2)


def http_connect(sock, p, host, port):
    req = "CONNECT %s:%d HTTP/1.1\r\nHost: %s:%d\r\n" % (host, port, host, port)
    if p["user"]:
        req += "Proxy-Authorization: %s\r\n" % basic(p)
    sock.sendall((req + "\r\n").encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = sock.recv(4096)
        if not chunk:
            raise ProxyError("proxy closed the connection after CONNECT")
        buf += chunk
    status = buf.split(b"\r\n", 1)[0].decode("latin-1")
    if " 200" not in status:
        raise ProxyError("CONNECT refused: %s" % status)


def one_download(url, p, ctx, timeout):
    """Return dict with connect, first_byte, body seconds, bytes, expected bytes, status."""
    u = urlsplit(url)
    https = u.scheme == "https"
    host = u.hostname
    port = u.port or (443 if https else 80)
    path = (u.path or "/") + ("?" + u.query if u.query else "")
    host_header = host if u.port is None else "%s:%d" % (host, port)

    t0 = time.perf_counter()
    first = p or {"host": host, "port": port}
    sock = socket.create_connection((first["host"], first["port"]), timeout=timeout)
    absolute = False
    try:
        if p and p["scheme"] == "http":
            if https:
                http_connect(sock, p, host, port)
            else:
                absolute = True
        elif p:
            socks5_tunnel(sock, p, host, port)
        if https:
            sock = ctx.wrap_socket(sock, server_hostname=host)
        t_conn = time.perf_counter()

        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        conn.sock = sock
        conn.putrequest("GET", url if absolute else path, skip_host=True, skip_accept_encoding=True)
        conn.putheader("Host", host_header)
        conn.putheader("User-Agent", "throughput-test/" + VERSION)
        conn.putheader("Accept-Encoding", "identity")
        conn.putheader("Connection", "close")
        if absolute and p["user"]:
            conn.putheader("Proxy-Authorization", basic(p))
        conn.endheaders()
        resp = conn.getresponse()
        t_head = time.perf_counter()
        expected = resp.getheader("Content-Length")
        got = 0
        try:
            while True:
                chunk = resp.read(CHUNK)
                if not chunk:
                    break
                got += len(chunk)
        except http.client.IncompleteRead as e:
            got += len(e.partial)
        t_end = time.perf_counter()
        return {
            "status": resp.status,
            "connect": t_conn - t0,
            "first_byte": t_head - t0,
            "body": t_end - t_head,
            "total": t_end - t0,
            "bytes": got,
            "expected": int(expected) if expected and expected.isdigit() else None,
        }
    finally:
        sock.close()


def fmt_mb(n):
    return "%.1f" % (n / 1_000_000)


def cmd_run(a):
    ctx = ssl.create_default_context(cafile=a.cafile)
    if a.insecure:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE

    paths = [parse_proxy(t) for t in a.proxies]
    labels = [p["label"] if p else "direct" for p in paths]
    w = max(len(l) for l in labels)
    print("url     %s" % a.url)
    print("rounds  %d per path, one fresh connection each, paths taken in turn\n" % a.rounds)
    print("%-5s %-*s %8s %8s %8s %9s %8s  %s" % ("round", w, "via", "MB", "connect", "1st byte", "body s", "MB/s", "status"))

    results = {l: [] for l in labels}
    failures = {l: 0 for l in labels}
    for r in range(1, a.rounds + 1):
        for p, label in zip(paths, labels):
            try:
                d = one_download(a.url, p, ctx, a.timeout)
            except (OSError, ProxyError, http.client.HTTPException) as e:
                failures[label] += 1
                print("%-5d %-*s  error: %s" % (r, w, label, e))
                continue
            short = d["expected"] is not None and d["bytes"] < d["expected"]
            mbps = d["bytes"] / 1_000_000 / d["body"] if d["body"] > 0 else 0.0
            note = "%d" % d["status"]
            if short:
                note += "  INCOMPLETE: %s of %s MB" % (fmt_mb(d["bytes"]), fmt_mb(d["expected"]))
            if d["status"] != 200 or short:
                failures[label] += 1
            else:
                results[label].append(mbps)
            if d["status"] != 200:
                note += "  (not counted)"
            speed = "%8.2f" % mbps if d["status"] == 200 else "%8s" % "-"
            print("%-5d %-*s %8s %7.0fms %7.0fms %9.2f %s  %s" % (
                r, w, label, fmt_mb(d["bytes"]), d["connect"] * 1000, d["first_byte"] * 1000,
                d["body"], speed, note))
        if a.pause and r < a.rounds:
            time.sleep(a.pause)

    print("\nMB/s over complete downloads (MB = 1,000,000 bytes; x8 for Mbit/s)")
    print("%-*s %4s %8s %8s %8s %8s %8s %7s" % (w, "via", "ok", "median", "mean", "stdev", "min", "max", "spread"))
    medians = {}
    for label in labels:
        v = results[label]
        if not v:
            print("%-*s %4s  no complete download" % (w, label, "0/%d" % a.rounds))
            continue
        mean = statistics.mean(v)
        sd = statistics.stdev(v) if len(v) > 1 else 0.0
        med = statistics.median(v)
        medians[label] = med
        print("%-*s %4s %8.2f %8.2f %8.2f %8.2f %8.2f %6.1f%%" % (
            w, label, "%d/%d" % (len(v), a.rounds), med, mean, sd, min(v), max(v), 100 * sd / mean if mean else 0))

    if "direct" in medians:
        base = medians["direct"]
        for label, med in medians.items():
            if label != "direct" and base:
                print("%s: %.0f%% of the direct median" % (label, 100 * med / base))
    print("\nspread = standard deviation / mean. Under about 10% the path is steady; well above it, "
          "run more rounds at different times before judging.")
    return 1 if any(failures.values()) else 0


def main():
    ap = argparse.ArgumentParser(description="Measure download throughput through proxies.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("serve", help="serve a fixed-size test file")
    s.add_argument("--bind", default="0.0.0.0", help="address to listen on (default 0.0.0.0)")
    s.add_argument("--port", type=int, default=8000, help="port (default 8000)")
    s.add_argument("--size-mb", type=float, default=20, help="file size in MB (default 20)")
    s.add_argument("--limit-mbps", type=float, default=0, help="cap each download at this many MB/s, to imitate a slower link")
    s.add_argument("--cert", help="PEM certificate, to serve HTTPS")
    s.add_argument("--key", help="PEM private key that goes with --cert")
    s.add_argument("--quiet", action="store_true", help="no request log")

    r = sub.add_parser("run", help="download through each proxy and report MB/s")
    r.add_argument("proxies", nargs="+", metavar="PROXY",
                   help="'direct', http://USER:PASS@HOST:PORT, socks5h://USER:PASS@HOST:PORT or HOST:PORT:USER:PASS")
    r.add_argument("--url", required=True, help="file to download (http:// or https://)")
    r.add_argument("--rounds", type=int, default=5, help="downloads per path (default 5)")
    r.add_argument("--pause", type=float, default=0, help="seconds to wait between rounds")
    r.add_argument("--timeout", type=float, default=30, help="socket timeout in seconds (default 30)")
    r.add_argument("--cafile", help="trust this CA or self-signed certificate")
    r.add_argument("--insecure", action="store_true", help="skip certificate checks")

    a = ap.parse_args()
    if a.cmd == "serve":
        if bool(a.cert) != bool(a.key):
            ap.error("--cert and --key go together")
        cmd_serve(a)
        return 0
    if a.rounds < 1:
        ap.error("--rounds must be at least 1")
    return cmd_run(a)


if __name__ == "__main__":
    sys.exit(main())
