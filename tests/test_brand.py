"""Brand kit: limits, type sniffing, SVG sanitising, colour validation, reset."""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from support_desk.config import load_settings
from support_desk.web.app import create_app
from support_desk.web.brand import BrandError, clean_colors, sanitize_svg, sniff

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
EVIL_SVG = b"""<?xml version="1.0"?>
<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink"
     viewBox="0 0 10 10" onload="alert(1)">
  <script>alert(2)</script>
  <foreignObject><div xmlns="http://www.w3.org/1999/xhtml">x</div></foreignObject>
  <a href="javascript:alert(3)"><rect width="10" height="10" onclick="alert(4)" fill="url(https://evil.example/x)"/></a>
  <image xlink:href="https://evil.example/track.png" width="1" height="1"/>
  <image href="data:image/png;base64,AAAA" width="1" height="1"/>
  <use href="#ok"/>
  <style>@import url(https://evil.example/a.css); rect{fill:url(http://evil.example/p)}</style>
  <circle id="ok" r="2" style="fill:#fff;background:url(https://evil.example/b)"/>
</svg>"""


@pytest.fixture
def client(tmp_path):
    settings = load_settings(
        {
            "SUPPORT_DESK_MODE": "demo",
            "DATABASE_URL": "sqlite://",
            "SUPPORT_DESK_BRAND_DIR": str(tmp_path / "brand"),
        }
    )
    c = TestClient(create_app(settings))
    c.post("/login", data={"username": "admin", "password": "admin"})
    return c


def test_sniff_by_content():
    assert sniff(PNG) == "png"
    assert sniff(b"\xff\xd8\xff\xe0" + b"0" * 20) == "jpeg"
    assert sniff(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "webp"
    assert sniff(b'<?xml version="1.0"?><!-- c --><svg xmlns="http://www.w3.org/2000/svg"/>') == "svg"
    assert sniff(b"GIF89a....") is None
    assert sniff(b"<html><script>1</script></html>") is None


def test_svg_sanitiser_removes_active_content():
    out = sanitize_svg(EVIL_SVG).decode()
    for bad in ("script", "foreignObject", "onload", "onclick", "javascript:", "evil.example", "data:", "@import"):
        assert bad not in out, bad
    # <style> and style attributes are gone; a plain style property is kept as an attribute.
    assert "<style" not in out and "style=" not in out
    assert 'href="#ok"' in out and "<circle" in out and 'fill="#fff"' in out


def test_svg_with_doctype_or_entities_is_refused():
    with pytest.raises(BrandError):
        sanitize_svg(b'<!DOCTYPE svg [<!ENTITY a "x">]><svg xmlns="http://www.w3.org/2000/svg">&a;</svg>')
    with pytest.raises(BrandError):
        sanitize_svg(b"<html/>")


def test_colour_validation():
    assert clean_colors('{"accent": "#ABCDEF", "nav": "#123"}') == {"accent": "#abcdef", "nav": "#123"}
    for bad in ('{"accent": "red"}', '{"accent": "#12345"}', '{"Bad Key": "#fff"}', "[1]", "nope",
                '{"accent": "#fff;background:url(x)"}'):
        with pytest.raises(BrandError):
            clean_colors(bad)


def test_default_brand_is_served(client):
    b = client.get("/api/brand").json()
    assert b["source"] == "default" and b["product_name"] == "Support Desk"
    assert b["colors"]["accent"].startswith("#")
    r = client.get(b["logo_url"])
    assert r.status_code == 200 and r.headers["content-type"].startswith("image/svg+xml")
    assert r.headers["x-content-type-options"] == "nosniff"


def test_upload_png_and_colours_then_reset(client):
    r = client.post(
        "/api/brand",
        data={"product_name": "Help Centre", "colors": json.dumps({"accent": "#112233"})},
        files={"logo": ("logo.txt", PNG, "text/plain")},  # extension and type are ignored
    )
    assert r.status_code == 200, r.text
    b = r.json()
    assert b["source"] == "uploaded" and b["product_name"] == "Help Centre"
    assert b["colors"]["accent"] == "#112233" and "nav" in b["colors"]  # merged over the default
    logo = client.get(b["logo_url"])
    assert logo.headers["content-type"] == "image/png" and logo.content == PNG

    r = client.delete("/api/brand")
    assert r.json()["source"] == "default"
    assert client.get("/api/brand").json()["product_name"] == "Support Desk"


def test_upload_svg_is_sanitised(client):
    r = client.post("/api/brand", files={"logo": ("x.svg", EVIL_SVG, "image/svg+xml")})
    assert r.status_code == 200
    body = client.get(r.json()["logo_url"]).text
    assert "script" not in body and "onload" not in body


def test_upload_limits_and_rejections(client):
    big = PNG + b"\x00" * (512 * 1024)
    assert client.post("/api/brand", files={"logo": ("a.png", big, "image/png")}).status_code == 413
    r = client.post("/api/brand", files={"logo": ("a.png", b"GIF89a fake", "image/png")})
    assert r.status_code == 400 and "PNG, JPEG, WebP or SVG" in r.json()["error"]
    r = client.post("/api/brand", data={"colors": '{"accent": "blue"}'})
    assert r.status_code == 400
    r = client.post("/api/brand", data={"product_name": "<b>x</b>"})
    assert r.status_code == 400
    assert client.get("/api/brand").json()["source"] == "default"


def test_brand_changes_need_session(tmp_path):
    settings = load_settings(
        {"SUPPORT_DESK_MODE": "demo", "DATABASE_URL": "sqlite://", "SUPPORT_DESK_BRAND_DIR": str(tmp_path)}
    )
    c = TestClient(create_app(settings))
    assert c.get("/api/brand").status_code == 200  # public, for the login screen
    assert c.post("/api/brand", data={"product_name": "x"}).status_code == 401
    assert c.delete("/api/brand").status_code == 401
