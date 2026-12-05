#!/usr/bin/env python3
"""Tiny OTA install host: receives a signed IPA, serves it + a manifest.plist.
Stdlib only. Files auto-expire after 24h. Binds localhost; a tunnel fronts it.
"""
import json
import os
import re
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

STORE = "/var/lib/installsvc"
os.makedirs(STORE, exist_ok=True)
TTL = 24 * 3600
UPLOAD_LOCK = threading.Lock()


def cleanup():
    now = time.time()
    try:
        for name in os.listdir(STORE):
            p = os.path.join(STORE, name)
            if os.path.isfile(p) and now - os.path.getmtime(p) > TTL:
                os.unlink(p)
    except OSError:
        pass


def esc(s):
    return (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def public_base(handler):
    proto = handler.headers.get("X-Forwarded-Proto") or "https"
    host = handler.headers.get("Host") or ""
    return proto + "://" + host


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, body, ctype="application/json"):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        if body:
            self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/health"):
            return self._send(200, "ok", "text/plain")
        m = re.fullmatch(r"/f/([A-Za-z0-9_-]+)\.ipa", path)
        if m:
            p = os.path.join(STORE, m.group(1) + ".ipa")
            if not os.path.isfile(p):
                return self._send(404, "not found", "text/plain")
            size = os.path.getsize(p)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.end_headers()
            with open(p, "rb") as fh:
                while True:
                    chunk = fh.read(262144)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
            return
        m = re.fullmatch(r"/m/([A-Za-z0-9_-]+)\.plist", path)
        if m:
            meta_p = os.path.join(STORE, m.group(1) + ".json")
            if not os.path.isfile(meta_p):
                return self._send(404, "not found", "text/plain")
            with open(meta_p, encoding="utf-8") as fh:
                meta = json.load(fh)
            ipa_url = public_base(self) + "/f/" + m.group(1) + ".ipa"
            manifest = (
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
                '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
                '<plist version="1.0"><dict><key>items</key><array><dict>'
                "<key>assets</key><array><dict><key>kind</key>"
                "<string>software-package</string><key>url</key><string>"
                + esc(ipa_url)
                + "</string></dict></array>"
                "<key>metadata</key><dict><key>bundle-identifier</key><string>"
                + esc(meta.get("bundleId", ""))
                + "</string><key>bundle-version</key><string>"
                + esc(meta.get("version", "1.0"))
                + "</string><key>kind</key><string>software</string>"
                "<key>title</key><string>"
                + esc(meta.get("title", "App"))
                + "</string></dict></dict></array></dict></plist>"
            )
            return self._send(200, manifest, "application/xml")
        return self._send(404, "not found", "text/plain")

    def do_POST(self):
        if urlparse(self.path).path != "/up":
            return self._send(404, '{"ok":false}')
        ctype = self.headers.get("Content-Type", "")
        m = re.search(r"boundary=([^;]+)", ctype)
        length = int(self.headers.get("Content-Length") or 0)
        if not m or length <= 0 or length > 200 * 1024 * 1024:
            return self._send(400, '{"ok":false,"error":"bad request"}')
        boundary = m.group(1).strip().strip('"').encode()
        with UPLOAD_LOCK:
            cleanup()
            tmp = os.path.join(STORE, "tmp-" + secrets.token_hex(6) + ".bin")
            head = b""
            remaining = length
            with open(tmp, "wb") as fh:
                while remaining > 0:
                    chunk = self.rfile.read(min(262144, remaining))
                    if not chunk:
                        break
                    if len(head) < 16384:
                        head += chunk[: 16384 - len(head)]
                    fh.write(chunk)
                    remaining -= len(chunk)
            try:
                fields = {}
                for fm in re.finditer(
                    rb'name="([A-Za-z]+)"\r\n\r\n([^\r\n]{0,200})', head
                ):
                    fields[fm.group(1).decode()] = fm.group(2).decode(
                        "utf-8", "replace"
                    )
                with open(tmp, "rb") as fh:
                    data = fh.read()
                marker = b'name="file"'
                idx = data.find(marker)
                if idx < 0:
                    raise ValueError("no file field")
                start = data.find(b"\r\n\r\n", idx) + 4
                tail = b"\r\n--" + boundary
                end = data.rfind(tail)
                if end < start:
                    raise ValueError("bad multipart end")
                fid = secrets.token_urlsafe(9)
                with open(os.path.join(STORE, fid + ".ipa"), "wb") as fh:
                    fh.write(data[start:end])
                meta = {
                    "bundleId": fields.get("bundleId", ""),
                    "version": fields.get("version", "1.0"),
                    "title": fields.get("title", "App"),
                }
                with open(
                    os.path.join(STORE, fid + ".json"), "w", encoding="utf-8"
                ) as fh:
                    json.dump(meta, fh)
                return self._send(200, json.dumps({"ok": True, "id": fid}))
            except Exception as exc:  # noqa: BLE001
                return self._send(
                    500, json.dumps({"ok": False, "error": str(exc)[:100]})
                )
            finally:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 8080), H).serve_forever()
