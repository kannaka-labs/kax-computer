#!/usr/local/bin/python3
"""Static files over HTTP for a KAX service machine. Standard library only.

Serves one directory under one URL prefix and nothing else:

  STATIC_ROOT    directory to serve (default: app, relative to the working
                 directory, which in a service machine is the data disk)
  STATIC_PREFIX  URL prefix the files live under (default: /)
  PORT, HOST     where to listen (default: 8080 on 0.0.0.0)

GET and HEAD only. No directory listing: a directory answers with its
index.html or 404. No path may leave the root: `..` segments, dot-files,
backslashes and symlinks that resolve outside the root are all 404. HTML is
always revalidated (an update shows at once); everything else may be cached
for an hour and carries an ETag, so a repeat fetch is a 304. No Range
support: a file is sent whole.
"""
import email.utils
import os
import sys
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# Explicit, because a slim image has no /etc/mime.types and a browser will
# not run a script or a stylesheet that arrives as text/plain.
TYPES = {
    ".html": "text/html; charset=utf-8", ".htm": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8", ".mjs": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8", ".json": "application/json",
    ".map": "application/json", ".txt": "text/plain; charset=utf-8",
    ".xml": "application/xml", ".svg": "image/svg+xml", ".png": "image/png",
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
    ".webp": "image/webp", ".avif": "image/avif", ".ico": "image/x-icon",
    ".woff": "font/woff", ".woff2": "font/woff2", ".ttf": "font/ttf", ".otf": "font/otf",
    ".wasm": "application/wasm", ".pdf": "application/pdf",
    ".mp3": "audio/mpeg", ".ogg": "audio/ogg", ".wav": "audio/wav",
    ".mp4": "video/mp4", ".webm": "video/webm",
    ".glb": "model/gltf-binary", ".gltf": "model/gltf+json",
    ".webmanifest": "application/manifest+json",
}
INDEX = "index.html"


def normal_prefix(prefix):
    """"/esco", "esco/" and "/esco/" all mean "/esco/"; "" means "/"."""
    p = "/" + (prefix or "").strip().strip("/")
    return p if p == "/" else p + "/"


def content_type(path):
    return TYPES.get(os.path.splitext(path)[1].lower(), "application/octet-stream")


def cache_control(path):
    if path.lower().endswith((".html", ".htm")):
        return "no-cache"
    return "public, max-age=3600"


def resolve(root, prefix, target):
    """Map a request target to (status, value): (200, file path),
    (301, location) or (404, None). `root` must be a real path already."""
    prefix = normal_prefix(prefix)
    raw = target.split("?", 1)[0].split("#", 1)[0]
    try:
        path = urllib.parse.unquote(raw, errors="strict")
    except UnicodeDecodeError:
        return 404, None
    if not path.startswith("/") or "\0" in path or "\\" in path:
        return 404, None
    if path + "/" == prefix:
        return 301, prefix
    if not path.startswith(prefix):
        return 404, None
    rel = path[len(prefix):]
    parts = [p for p in rel.split("/") if p]
    if any(p.startswith(".") for p in parts):
        return 404, None  # covers "." and ".." as well as dot-files
    full = os.path.join(root, *parts) if parts else root
    try:
        real = os.path.realpath(full)
    except (OSError, ValueError):
        return 404, None
    if real != root and not real.startswith(root + os.sep):
        return 404, None  # a symlink that leaves the root
    if os.path.isdir(real):
        if not path.endswith("/"):
            return 301, urllib.parse.quote(path) + "/"
        real = os.path.join(real, INDEX)
    elif path.endswith("/"):
        return 404, None
    if not os.path.isfile(real):
        return 404, None
    return 200, real


class Handler(BaseHTTPRequestHandler):
    server_version = "kax-static"
    sys_version = ""
    protocol_version = "HTTP/1.1"
    timeout = 30  # a client that stops sending cannot hold a thread for ever
    root = "."
    prefix = "/"

    def do_GET(self):
        self.answer(body=True)

    def do_HEAD(self):
        self.answer(body=False)

    def refuse(self):
        self.plain(HTTPStatus.METHOD_NOT_ALLOWED, {"Allow": "GET, HEAD"})

    do_POST = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_TRACE = do_CONNECT = refuse

    def plain(self, status, headers=None, body=True):
        text = f"{status.value} {status.phrase}\n".encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(text)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(text)

    def answer(self, body):
        status, value = resolve(self.root, self.prefix, self.path)
        if status == 301:
            return self.plain(HTTPStatus.MOVED_PERMANENTLY, {"Location": value})
        if status != 200:
            return self.plain(HTTPStatus.NOT_FOUND)
        try:
            f = open(value, "rb")
        except OSError:
            return self.plain(HTTPStatus.NOT_FOUND)
        with f:
            st = os.fstat(f.fileno())
            etag = f'"{int(st.st_mtime):x}-{st.st_size:x}"'
            common = {"ETag": etag, "Cache-Control": cache_control(value),
                      "Last-Modified": email.utils.formatdate(st.st_mtime, usegmt=True),
                      "X-Content-Type-Options": "nosniff"}
            if self.headers.get("If-None-Match") == etag:
                self.send_response(HTTPStatus.NOT_MODIFIED)
                for k, v in common.items():
                    self.send_header(k, v)
                self.end_headers()
                return
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type(value))
            self.send_header("Content-Length", str(st.st_size))
            for k, v in common.items():
                self.send_header(k, v)
            self.end_headers()
            if body:
                left = st.st_size
                while left > 0:
                    chunk = f.read(min(65536, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)

    def log_message(self, fmt, *args):
        print(f"{self.address_string()} {fmt % args}", flush=True)


def make_server(root, prefix, host, port):
    handler = type("BoundHandler", (Handler,), {
        "root": os.path.realpath(root), "prefix": normal_prefix(prefix)})
    server = ThreadingHTTPServer((host, port), handler)
    server.daemon_threads = True
    return server


def main():
    root = os.environ.get("STATIC_ROOT", "app")
    prefix = os.environ.get("STATIC_PREFIX", "/")
    host = os.environ.get("HOST", "0.0.0.0")
    port = int(os.environ.get("PORT", "8080"))
    if not os.path.isdir(root):
        sys.exit(f"static_server: STATIC_ROOT {root!r} is not a directory")
    server = make_server(root, prefix, host, port)
    print(f"static_server: {os.path.realpath(root)} at {normal_prefix(prefix)} on {host}:{port}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
