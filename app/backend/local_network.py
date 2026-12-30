"""Session-only HTTPS reader. Never expose the archive's write-capable server."""
import hashlib
import html
import http.client
import ipaddress
import re
import secrets
import socket
import ssl
import subprocess
import tempfile
import threading
import time
from http.cookies import CookieError, SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

LOCAL = "127.0.0.1"
PORT = 8768
READ = {"/", "/workspace", "/workspaces", "/saved-analysis", "/saved-pdf-card",
        "/video-output", "/audio-output", "/document-sections"}
TOKEN = re.compile(rb'name="archive_token" value="([\w-]+)"')
NOTICE = """<p><strong>Read-only preview.</strong> One paired browser can search the entire
active archive and read cards, analyses, paths and workspace notes. Anyone using that
browser can copy what they see. Editing, opening originals, processing and settings stay on the Mac.</p>
<p>Use a trusted private network only. Keep FART open and the Mac awake. Guest isolation,
a VPN or a firewall may block access. The address can change. Sharing expires after 8 hours
and ends when you switch archives or quit. Stopping cannot recall pages already viewed.</p>
<p>HTTPS uses a temporary self-signed certificate. Compare the SHA-256 fingerprint here
with the certificate in the tablet browser before proceeding. If it differs or you
cannot check it, stop. Never forward this port to the internet.</p>"""
STYLE = """body{font:17px/1.5 system-ui;color:#153a3a;background:#eff4f2;margin:0}
main{max-width:40rem;margin:6vh auto;background:white;border-radius:16px;padding:clamp(18px,5vw,42px)}
h1,h2{line-height:1.2}button,input{font:inherit;border:1px solid #427575;border-radius:7px;padding:.7em}
button{background:#165653;color:white;cursor:pointer}code{overflow-wrap:anywhere}
input{max-width:90%;margin:.5em 0}small{letter-spacing:.1em}a{color:#175c58}"""
READER = """<style>
form[method=post]:not(#archive-selection-form),form[action="/edit-card"],
.archive-selection,.archive-bulk-controls,input[type=checkbox],a[href^="/settings"],
a[href^="/inbox"],a[href^="/models"],a[href^="/processing"],a[href^="/edit-"],
a[href^="/frame-gallery"],a[href^="/delete-"],a[href^="/remove-"],a[href^="/workspace-export"]{display:none!important}
#lan{padding:10px 16px;background:#164e4d;color:white;font:16px/1.4 system-ui}
#lan a{color:white} @media(max-width:900px){.archive-layout{display:block!important}
.archive-results{max-height:34vh;overflow:auto}input,select,button{font-size:16px!important}}
</style></head>"""
BANNER = """<div id="lan">F.A.R.T. · Read only &nbsp; <a href="/">Search</a> ·
<a href="/workspaces">Workspaces</a> · <a href="/_leave">Disconnect</a>
<br>Use the Mac for changes, processing and opening originals.</div>"""


def network():
    # UDP route selection sends no packet. Never fall back to a wildcard bind.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.connect(("192.0.2.1", 9))
        ip = sock.getsockname()[0]
    info = subprocess.check_output(["/sbin/ifconfig"], text=True, timeout=4)
    match = re.search(r"\binet " + re.escape(ip) + r" netmask (0x[0-9a-fA-F]+)", info)
    if not match or not any(ipaddress.ip_address(ip) in ipaddress.ip_network(cidr)
                            for cidr in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")):
        raise ValueError("Connect to a private IPv4 network and try again.")
    subnet = ipaddress.ip_network((ip, str(ipaddress.IPv4Address(int(match[1], 16)))), strict=False)
    if subnet.prefixlen < 8:
        raise ValueError("Unusable network mask.")
    return ip, subnet


def certificate(ip):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    with tempfile.TemporaryDirectory() as folder:
        key, cert = (Path(folder) / name for name in ("key.pem", "cert.pem"))
        subprocess.run(["/usr/bin/openssl", "req", "-new", "-x509", "-newkey", "rsa:2048",
                        "-nodes", "-sha256", "-days", "1", "-subj", "/CN=FART Reader",
                        "-addext", "subjectAltName=IP:" + ip, "-addext", "basicConstraints=CA:FALSE",
                        "-keyout", key, "-out", cert], check=True, timeout=15, capture_output=True)
        ctx.load_cert_chain(cert, key)
        fingerprint = hashlib.sha256(ssl.PEM_cert_to_DER_cert(cert.read_text())).digest()
        return ctx, fingerprint.hex(":").upper()


def fetch(port, path):
    conn = http.client.HTTPConnection(LOCAL, port, timeout=20)
    try:
        conn.request("GET", path)
        response = conn.getresponse()
        if response.status != 200 or response.headers.get_content_type() != "text/html":
            raise ValueError("Page unavailable")
        return response.read()
    finally:
        conn.close()


def archive_token(page):
    match = TOKEN.search(page)
    if not match or b'class="archive-results"' not in page:
        raise ValueError("Open an archive in FART on the Mac first.")
    return match[1]


def document(content):
    return ('<!doctype html><meta charset="utf-8"><meta name="viewport" '
            'content="width=device-width, initial-scale=1"><title>F.A.R.T. · Local access</title>'
            f'<style>{STYLE}</style><main><small>F.A.R.T. / LOCAL NETWORK</small>{content}</main>').encode()


class Page(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # Never record searches or pairing credentials.

    def reply(self, data, status=200, cookie=None, redirect=None):
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; "
                         "img-src 'self' data:; form-action 'self'; base-uri 'none'; frame-ancestors 'none'")
        if cookie:
            self.send_header("Set-Cookie", cookie)
        if redirect:
            self.send_header("Location", redirect)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def fields(self):
        try:
            n = int(self.headers.get("Content-Length", "-1"))
            if 0 < n <= 512 and not self.headers.get("Transfer-Encoding") and (
                    self.headers.get_content_type() == "application/x-www-form-urlencoded"):
                return parse_qs(self.rfile.read(n).decode("ascii"))
        except ValueError:
            pass
        return {}


class Reader(Page):
    def valid(self):
        return (self.headers.get_all("Host") == [self.server.address]
                and self.server.live and time.monotonic() < self.server.deadline)

    def authenticated(self):
        session = self.server.session
        cookies = SimpleCookie()
        try:
            cookies.load(self.headers.get("Cookie", ""))
            return bool(session and "__Host-reader" in cookies and
                        secrets.compare_digest(cookies["__Host-reader"].value, session))
        except (TypeError, CookieError):
            return False

    def login(self, error=""):
        if not self.server.code or time.monotonic() >= self.server.pair_until:
            return self.reply(document("<h1>Pairing closed</h1>Start a new session on the Mac."), 403)
        self.reply(document(f"""<h1>Read the archive</h1>{error}
        <p>Verify the certificate fingerprint on your Mac first. This browser will have
        read-only access to the entire active archive. Use a private device.</p>
        <form method="post" action="/_pair"><label>One-time code from Mac<br>
        <input name="code" inputmode="numeric" pattern="[0-9]{{8}}" maxlength="8"
        autocomplete="off" required></label> <button>Connect</button></form>"""), 401)

    def do_POST(self):
        s = self.server
        if not self.valid() or self.headers.get("Origin") != "https://" + s.address:
            return self.send_error(403)
        data = self.fields()
        if self.path != "/_pair":
            return self.reply(document("Read only. Use the Mac to make changes."), 403)
        code = data.get("code", [""])[0]
        with s.guard:
            if (not s.code or time.monotonic() >= s.pair_until or
                    not secrets.compare_digest(code.encode(), s.code.encode())):
                s.attempts += 1
                if s.attempts >= 5:
                    s.code = None
                failed = True
            else:
                failed = False
                s.code = None
                s.session = secrets.token_urlsafe(32)
                s.peer = self.client_address[0]
                cookie = "__Host-reader=" + s.session + "; Path=/; Secure; HttpOnly; SameSite=Strict"
        if failed:
            return self.login("<p>Incorrect code. Check the Mac.</p>")
        self.reply(b"", 303, cookie, "/")

    def do_GET(self):
        s = self.server
        if not self.valid():
            return self.send_error(403)
        if not self.authenticated():
            return self.login()
        path = self.path.partition("?")[0]
        if path == "/_leave":
            with s.guard:
                s.session = s.peer = None
            return self.reply(document("Disconnected. Start a new session on the Mac to reconnect."),
                              cookie="__Host-reader=; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age=0")
        if path not in READ or any(ord(c) < 33 for c in self.path):
            return self.reply(document('Available on the Mac only. <a href="/">Back to search</a>'), 403)
        try:
            # Only search pages always carry an archive token. Guard other reads
            # on both sides so an archive switch cannot expose the new archive.
            if path != "/" and archive_token(fetch(s.port, "/")) != s.token:
                raise ValueError()
            page = fetch(s.port, self.path)
            if archive_token(page if path == "/" else fetch(s.port, "/")) != s.token:
                raise ValueError()
            if any(token != s.token for token in TOKEN.findall(page)) or b'class="settings"' in page:
                raise ValueError()
        except (ValueError, OSError, http.client.HTTPException):
            return self.reply(document('Archive or page unavailable. Check FART on the Mac.'), 409)
        if not self.valid() or not self.authenticated():
            return self.send_error(403)
        page = re.sub(rb"<script\b[^>]*>.*?</script>", b"", page, flags=re.S | re.I)
        page = page.replace(s.token, b"").replace(b"</head>", READER.encode(), 1)
        page = re.sub(rb"<body[^>]*>", lambda m: m[0] + BANNER.encode(), page, count=1)
        self.reply(page)


class SecureServer(ThreadingHTTPServer):
    daemon_threads = True

    def verify_request(self, request, addr):
        return ipaddress.ip_address(addr[0]) in self.subnet

    def finish_request(self, request, addr):
        request.settimeout(12)
        try:
            with self.context.wrap_socket(request, server_side=True) as tls:
                super().finish_request(tls, addr)
        except OSError:
            pass


class Sharing:
    def __init__(self):
        self.lock = threading.RLock()
        self.listener = None

    def start(self, port, token, bind=PORT):
        with self.lock:
            if self.listener:
                raise ValueError("Stop the existing session first.")
            ip, subnet = network()
            ctx, fingerprint = certificate(ip)
            s = SecureServer((ip, bind), Reader)
            s.context, s.fingerprint, s.subnet = ctx, fingerprint, subnet
            s.port, s.token = port, token
            s.address = f"{ip}:{s.server_port}"
            s.guard = threading.Lock()
            s.code = f"{secrets.randbelow(10**8):08d}"
            s.attempts = 0
            s.session = s.peer = None
            s.live = True
            s.deadline = time.monotonic() + 8 * 3600
            s.pair_until = time.monotonic() + 600
            self.listener = s
            threading.Thread(target=s.serve_forever, daemon=True).start()
            threading.Thread(target=self.watch, args=(s,), daemon=True).start()

    def watch(self, s):
        while s.live:
            time.sleep(30)
            if not s.live:
                return
            try:
                if time.monotonic() < s.deadline and (s.peer or
                        (s.code and time.monotonic() < s.pair_until)) and (
                        archive_token(fetch(s.port, "/")) == s.token):
                    continue
            except (ValueError, OSError, http.client.HTTPException):
                pass
            with self.lock:
                if self.listener is s:
                    self.stop()
            return

    def stop(self):
        with self.lock:
            s, self.listener = self.listener, None
            if s:
                s.live = False
                s.code = s.session = None
                s.shutdown()
                s.server_close()

    def panel(self, action="/settings/network", hidden=""):
        with self.lock:
            s = self.listener
            if s:
                info = (f"Connected browser · {s.peer}" if s.peer else
                        f"One-time code <strong>{s.code}</strong> · valid for 10 minutes from start"
                        if s.code and time.monotonic() < s.pair_until else "Pairing closed")
                detail = (f'<p>Open <strong>https://{s.address}</strong> on your tablet.</p>'
                          f'<p>{info}</p><details><summary>Certificate SHA-256</summary>'
                          f'<code style="overflow-wrap:anywhere">{s.fingerprint}</code></details>'
                          '<p>Refresh this page to check the connection. Stop and restart to pair again.</p>')
            else:
                detail = "<p>Off · Only this Mac can access the archive.</p>"
            return f"""<section class="panel"><h2>Local network access</h2>{detail}
            {NOTICE}<form method="post" action="{action}">{hidden}
            <button name="sharing" value="{'off' if s else 'on'}">
            {'Stop sharing' if s else 'Allow local network access'}</button></form></section>"""


sharing = Sharing()


# Standalone settings for testing against an already installed, unmodified beta.
class Control(Page):
    def do_GET(self):
        if self.headers.get("Host") != self.server.address or self.path != "/":
            return self.send_error(403)
        hidden = f'<input type="hidden" name="csrf" value="{self.server.csrf}">'
        self.reply(document('<p>Beta companion · Keep this process running. Close it with Control-C to end sharing.</p>' + sharing.panel("/", hidden)))

    def do_POST(self):
        if (self.path != "/" or self.headers.get("Host") != self.server.address
                or self.headers.get("Origin") != "http://" + self.server.address):
            return self.send_error(403)
        data = self.fields()
        if data.get("csrf") != [self.server.csrf]:
            return self.send_error(403)
        try:
            if data.get("sharing") == ["on"]:
                sharing.start(8766, archive_token(fetch(8766, "/")))
            elif data.get("sharing") == ["off"]:
                sharing.stop()
            else:
                return self.send_error(400)
        except (ValueError, OSError, subprocess.SubprocessError, http.client.HTTPException) as exc:
            return self.reply(document(f"Cannot share. {html.escape(str(exc))}"), 409)
        self.reply(b"", 303, redirect="/")


if __name__ == "__main__":
    with ThreadingHTTPServer((LOCAL, 8767), Control) as control:
        control.csrf = secrets.token_urlsafe(32)
        control.address = f"{LOCAL}:8767"
        print(f"Mac settings at http://{control.address}/ · Control-C to quit", flush=True)
        try:
            control.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            sharing.stop()
