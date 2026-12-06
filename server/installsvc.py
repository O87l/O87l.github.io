#!/usr/bin/env python3
"""OTA install host for the AbdDev website.

Flow: the site uploads a signed IPA here (POST /up). The service then
publishes the IPA + an install manifest into the O87l.github.io repo
(ota/<id>/) using a repo-scoped deploy key, waits until GitHub Pages
serves the manifest, and returns the Pages manifest URL. iOS's install
daemon fetches manifest + IPA from o87l.github.io (the tunnel domains
proved unreachable for the daemon from the user's phone, 2026-12-06).
The legacy /f/<id>.ipa and /m/<id>.plist endpoints remain as a fallback.
Files expire after 24 hours.
"""
import json
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

STORE = "/var/lib/installsvc"
REPO_DIR = os.path.join(STORE, "repo")
REPO_URL = "git@github.com:O87l/O87l.github.io.git"
PAGES_BASE = "https://o87l.github.io"
GIT_ENV = dict(
    os.environ,
    GIT_SSH_COMMAND=(
        "ssh -i /root/.ssh/ghpages_key -o IdentitiesOnly=yes "
        "-o StrictHostKeyChecking=accept-new"
    ),
)
MAX_BODY = 200 * 1024 * 1024
TTL = 24 * 3600

upload_lock = threading.Lock()
publish_lock = threading.Lock()


def public_base(handler):
    try:
        with open(os.path.join(STORE, "public-base.txt")) as f:
            base = f.read().strip()
            if base:
                return base
    except OSError:
        pass
    proto = handler.headers.get("X-Forwarded-Proto", "http")
    host = handler.headers.get("Host", "127.0.0.1:8080")
    return "%s://%s" % (proto, host)


def manifest_xml(base, ident, meta):
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
        '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0"><dict><key>items</key><array><dict>'
        "<key>assets</key><array><dict><key>kind</key>"
        "<string>software-package</string><key>url</key>"
        "<string>%s/f/%s.ipa</string></dict></array>"
        "<key>metadata</key><dict><key>bundle-identifier</key>"
        "<string>%s</string><key>bundle-version</key>"
        "<string>%s</string><key>kind</key><string>software</string>"
        "<key>title</key><string>%s</string></dict>"
        "</dict></array></dict></plist>"
        % (base, ident, meta["bundleId"], meta["version"], meta["title"])
    )


def pages_manifest_xml(ident, meta):
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" '
        '"http://www.apple.com/DTDs/PropertyList-1.0.dtd">\n'
        '<plist version="1.0"><dict><key>items</key><array><dict>'
        "<key>assets</key><array><dict><key>kind</key>"
        "<string>software-package</string><key>url</key>"
        "<string>%s/ota/%s/app.ipa</string></dict></array>"
        "<key>metadata</key><dict><key>bundle-identifier</key>"
        "<string>%s</string><key>bundle-version</key>"
        "<string>%s</string><key>kind</key><string>software</string>"
        "<key>title</key><string>%s</string></dict>"
        "</dict></array></dict></plist>"
        % (PAGES_BASE, ident, meta["bundleId"], meta["version"], meta["title"])
    )


def cleanup_store():
    now = time.time()
    expired = []
    try:
        names = os.listdir(STORE)
    except OSError:
        return expired
    for name in names:
        if not name.endswith(".json"):
            continue
        path = os.path.join(STORE, name)
        try:
            if now - os.path.getmtime(path) > TTL:
                ident = name[:-5]
                expired.append(ident)
                for suffix in (".json", ".ipa"):
                    try:
                        os.unlink(os.path.join(STORE, ident + suffix))
                    except OSError:
                        pass
        except OSError:
            pass
    return expired


def run_git(*args, timeout=300):
    return subprocess.run(
        ["git", "-C", REPO_DIR] + list(args),
        env=GIT_ENV,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        timeout=timeout,
    )


def ensure_repo():
    if not os.path.isdir(os.path.join(REPO_DIR, ".git")):
        shutil.rmtree(REPO_DIR, ignore_errors=True)
        subprocess.run(
            [
                "git", "clone", "--depth", "1", REPO_URL, REPO_DIR,
            ],
            env=GIT_ENV,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            timeout=600,
            check=True,
        )
        run_git("config", "user.name", "installsvc")
        run_git("config", "user.email", "installsvc@localhost")
    else:
        run_git("fetch", "origin", "main", timeout=120)
        run_git("reset", "--hard", "origin/main", timeout=120)


def publish_to_pages(ident, meta, expired):
    """Copy the stored IPA into the site repo, push, wait for Pages."""
    with publish_lock:
        ensure_repo()
        ota_dir = os.path.join(REPO_DIR, "ota", ident)
        os.makedirs(ota_dir, exist_ok=True)
        shutil.copyfile(
            os.path.join(STORE, ident + ".ipa"),
            os.path.join(ota_dir, "app.ipa"),
        )
        with open(os.path.join(ota_dir, "install.plist"), "w") as f:
            f.write(pages_manifest_xml(ident, meta))
        for old in expired:
            shutil.rmtree(
                os.path.join(REPO_DIR, "ota", old), ignore_errors=True
            )
        run_git("add", "-A")
        status = run_git("status", "--porcelain")
        if status.stdout.strip():
            commit = run_git("commit", "-m", "OTA install %s" % ident)
            if commit.returncode != 0:
                raise RuntimeError("git commit failed")
            push = run_git("push", "origin", "main", timeout=600)
            if push.returncode != 0:
                raise RuntimeError(
                    "git push failed: %s" % push.stdout.decode("utf-8", "replace")[-300:]
                )
        url = "%s/ota/%s/install.plist" % (PAGES_BASE, ident)
        deadline = time.time() + 300
        while time.time() < deadline:
            try:
                req = urllib.request.Request(url, method="GET")
                with urllib.request.urlopen(req, timeout=15) as resp:
                    if resp.status == 200:
                        return url
            except Exception:
                pass
            time.sleep(6)
        raise RuntimeError("Pages did not serve the manifest in time")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        try:
            with open("/var/log/installsvc.log", "a") as lf:
                lf.write(
                    "%s %s\n" % (time.strftime("%H:%M:%S"), fmt % args)
                )
        except OSError:
            pass

    def _send(self, code, body, ctype="text/plain; charset=utf-8"):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "POST, GET, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/health":
            self._send(200, "ok")
            return
        m = re.fullmatch(r"/install-redirect/([A-Za-z0-9_-]+)", path)
        if m:
            ident = m.group(1)
            jpath = os.path.join(STORE, ident + ".json")
            if os.path.isfile(jpath):
                plist_url = "%s/m/%s.plist" % (public_base(self), ident)
                target = (
                    "itms-services://?action=download-manifest&url="
                    + urllib.parse.quote(plist_url, safe="")
                )
                self.send_response(302)
                self.send_header("Location", target)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self._send(404, "not found")
            return
        m = re.fullmatch(r"/f/([A-Za-z0-9_-]+)\.ipa", path)
        if m:
            fpath = os.path.join(STORE, m.group(1) + ".ipa")
            if os.path.isfile(fpath):
                size = os.path.getsize(fpath)
                start, end = 0, size - 1
                status = 200
                range_hdr = self.headers.get("Range", "")
                rm = re.fullmatch(r"bytes=(\d*)-(\d*)", range_hdr.strip())
                if rm and (rm.group(1) or rm.group(2)):
                    status = 206
                    if rm.group(1):
                        start = int(rm.group(1))
                    if rm.group(2):
                        end = int(rm.group(2)) if rm.group(1) else size - 1
                        if not rm.group(1):
                            start = max(0, size - int(rm.group(2)))
                    end = min(end, size - 1)
                self.send_response(status)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Accept-Ranges", "bytes")
                if status == 206:
                    self.send_header(
                        "Content-Range",
                        "bytes %d-%d/%d" % (start, end, size),
                    )
                self.send_header("Content-Length", str(end - start + 1))
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                with open(fpath, "rb") as f:
                    f.seek(start)
                    remaining = end - start + 1
                    while remaining > 0:
                        chunk = f.read(min(256 * 1024, remaining))
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        remaining -= len(chunk)
                return
            self._send(404, "not found")
            return
        m = re.fullmatch(r"/m/([A-Za-z0-9_-]+)\.plist", path)
        if m:
            ident = m.group(1)
            jpath = os.path.join(STORE, ident + ".json")
            if os.path.isfile(jpath):
                with open(jpath) as f:
                    meta = json.load(f)
                self._send(
                    200,
                    manifest_xml(public_base(self), ident, meta),
                    "application/x-plist",
                )
                return
            self._send(404, "not found")
            return
        self._send(404, "not found")

    def do_HEAD(self):
        # The install daemon probes the IPA with HEAD before its GET.
        path = self.path.split("?")[0]
        m = re.fullmatch(r"/f/([A-Za-z0-9_-]+)\.ipa", path)
        if m:
            fpath = os.path.join(STORE, m.group(1) + ".ipa")
            if os.path.isfile(fpath):
                self.send_response(200)
                self.send_header("Content-Type", "application/octet-stream")
                self.send_header("Accept-Ranges", "bytes")
                self.send_header(
                    "Content-Length", str(os.path.getsize(fpath))
                )
                self.send_header("Access-Control-Allow-Origin", "*")
                self.end_headers()
                return
        self._send(404, "not found")

    def do_POST(self):
        if self.path.split("?")[0] != "/up":
            self._send(404, "not found")
            return
        ctype = self.headers.get("Content-Type", "")
        m = re.search(r"boundary=([^;]+)", ctype)
        length = int(self.headers.get("Content-Length", "0"))
        if not m or length <= 0 or length > MAX_BODY:
            self._send(400, '{"ok":false,"error":"bad request"}', "application/json")
            return
        boundary = ("--" + m.group(1).strip()).encode()
        tmp = os.path.join(STORE, ".tmp-%d" % int(time.time() * 1000))
        remaining = length
        with open(tmp, "wb") as f:
            while remaining > 0:
                chunk = self.rfile.read(min(256 * 1024, remaining))
                if not chunk:
                    break
                f.write(chunk)
                remaining -= len(chunk)
        try:
            with open(tmp, "rb") as f:
                raw = f.read()
        finally:
            os.unlink(tmp)
        fields = {}
        filedata = None
        for part in raw.split(boundary):
            if b"Content-Disposition:" not in part:
                continue
            head, _, body = part.partition(b"\r\n\r\n")
            if body.endswith(b"\r\n"):
                body = body[:-2]
            nm = re.search(rb'name="([^"]+)"', head)
            if not nm:
                continue
            name = nm.group(1).decode()
            if b"filename=" in head:
                filedata = body
            else:
                fields[name] = body.decode("utf-8", "replace")
        if filedata is None or "bundleId" not in fields:
            self._send(400, '{"ok":false,"error":"missing fields"}', "application/json")
            return
        meta = {
            "bundleId": fields.get("bundleId", "app")[:200],
            "version": fields.get("version", "1.0")[:50],
            "title": fields.get("title", "App")[:100],
        }
        ident = "%d" % int(time.time() * 1000)
        ident = ident + os.urandom(3).hex()
        with upload_lock:
            expired = cleanup_store()
            with open(os.path.join(STORE, ident + ".ipa"), "wb") as f:
                f.write(filedata)
            with open(os.path.join(STORE, ident + ".json"), "w") as f:
                json.dump(meta, f)
        # Respond immediately; the install button navigates to
        # /install-redirect/<id>, which 302-redirects to itms-services
        # (the SwiftSign delivery pattern). Pages publishing is kept
        # available via publish_to_pages() but is no longer on the
        # critical path.
        self._send(
            200,
            json.dumps({"ok": True, "id": ident}),
            "application/json",
        )


if __name__ == "__main__":
    os.makedirs(STORE, exist_ok=True)
    ThreadingHTTPServer(("127.0.0.1", 8080), Handler).serve_forever()
