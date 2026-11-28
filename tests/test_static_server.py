"""machine/services/static_server.py — the static file server a service
machine can run instead of Node. Run: python -m pytest tests/test_static_server.py
Covers: path resolution (prefix, index, redirects, and every way out of the
root that must be a 404), MIME types and cache headers, and a live server on
a loopback port: GET, HEAD, 304 on a matching ETag, 405 for other methods.
"""
import http.client
import os
import sys
import tempfile
import threading

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "machine", "services"))
import static_server  # noqa: E402


def _site():
    base = os.path.realpath(tempfile.mkdtemp())
    root = os.path.join(base, "app")
    os.makedirs(os.path.join(root, "assets"))
    os.makedirs(os.path.join(root, "empty"))
    open(os.path.join(root, "index.html"), "w").write("<h1>ESCO</h1>")
    open(os.path.join(root, "assets", "app.js"), "w").write("console.log(1)")
    open(os.path.join(root, "assets", "a b.css"), "w").write("body{}")
    open(os.path.join(root, ".env"), "w").write("SECRET=1")
    open(os.path.join(base, "outside.txt"), "w").write("not served")
    return base, root


def test_prefix_forms():
    assert static_server.normal_prefix("/esco/") == "/esco/"
    assert static_server.normal_prefix("esco") == "/esco/"
    assert static_server.normal_prefix("/") == "/" and static_server.normal_prefix("") == "/"


def test_resolve_serves_only_what_is_under_the_root():
    base, root = _site()
    r = lambda target: static_server.resolve(root, "/esco/", target)  # noqa: E731
    assert r("/esco/") == (200, os.path.join(root, "index.html"))
    assert r("/esco/index.html?v=3#top") == (200, os.path.join(root, "index.html"))
    assert r("/esco/assets/app.js") == (200, os.path.join(root, "assets", "app.js"))
    assert r("/esco/assets/a%20b.css") == (200, os.path.join(root, "assets", "a b.css"))
    assert r("/esco") == (301, "/esco/")
    assert r("/esco/assets") == (301, "/esco/assets/")
    for target in (
        "/", "/other/index.html", "/escort/x",          # outside the prefix
        "/esco/assets/",                                # a directory with no index: no listing
        "/esco/empty/",
        "/esco/missing.js",
        "/esco/index.html/",                            # a file is not a directory
        "/esco/../outside.txt", "/esco/assets/../../outside.txt",
        "/esco/%2e%2e/outside.txt", "/esco/..%2foutside.txt", "/esco/%2e%2e%2foutside.txt",
        "/esco/..\\outside.txt", "/esco/assets\\app.js",
        "/esco/.env", "/esco/./index.html",
        "/esco/index.html%00.js", "/esco/%ff",
        "esco/index.html", "http://x/esco/",
    ):
        assert r(target) == (404, None), target


def test_resolve_refuses_a_symlink_that_leaves_the_root():
    base, root = _site()
    try:
        os.symlink(os.path.join(base, "outside.txt"), os.path.join(root, "leak.txt"))
        os.symlink(base, os.path.join(root, "up"))
    except (OSError, NotImplementedError):
        return  # no symlink privilege on this box
    assert static_server.resolve(root, "/", "/leak.txt") == (404, None)
    assert static_server.resolve(root, "/", "/up/outside.txt") == (404, None)


def test_types_and_cache_headers():
    assert static_server.content_type("x/app.JS") == "text/javascript; charset=utf-8"
    assert static_server.content_type("a.css") == "text/css; charset=utf-8"
    assert static_server.content_type("a.wasm") == "application/wasm"
    assert static_server.content_type("a.svg") == "image/svg+xml"
    assert static_server.content_type("a.woff2") == "font/woff2"
    assert static_server.content_type("a.unknown") == "application/octet-stream"
    assert static_server.cache_control("index.html") == "no-cache"
    assert static_server.cache_control("assets/app.js") == "public, max-age=3600"


def test_live_server():
    base, root = _site()
    server = static_server.make_server(root, "/esco", "127.0.0.1", 0)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        def ask(method, path, headers=None):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            c.request(method, path, headers=headers or {})
            r = c.getresponse()
            body = r.read()
            c.close()
            return r, body

        r, body = ask("GET", "/esco/")
        assert r.status == 200 and body == b"<h1>ESCO</h1>"
        assert r.getheader("Content-Type") == "text/html; charset=utf-8"
        assert r.getheader("Cache-Control") == "no-cache"
        assert r.getheader("X-Content-Type-Options") == "nosniff"
        assert "Python" not in (r.getheader("Server") or "")

        r, body = ask("GET", "/esco/assets/app.js")
        assert r.status == 200 and body == b"console.log(1)"
        assert r.getheader("Content-Type") == "text/javascript; charset=utf-8"
        assert r.getheader("Cache-Control") == "public, max-age=3600"
        etag = r.getheader("ETag")
        assert etag and r.getheader("Last-Modified")

        r, body = ask("GET", "/esco/assets/app.js", {"If-None-Match": etag})
        assert r.status == 304 and body == b""

        r, body = ask("HEAD", "/esco/assets/app.js")
        assert r.status == 200 and body == b"" and r.getheader("Content-Length") == "14"

        r, body = ask("GET", "/esco")
        assert r.status == 301 and r.getheader("Location") == "/esco/"

        for path in ("/esco/assets/", "/esco/.env", "/esco/../outside.txt", "/"):
            r, body = ask("GET", path)
            assert r.status == 404 and b"outside" not in body and b"SECRET" not in body, path

        for method in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS"):
            r, body = ask(method, "/esco/index.html")
            assert r.status == 405 and r.getheader("Allow") == "GET, HEAD", method
    finally:
        server.shutdown()
        server.server_close()
