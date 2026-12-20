"""Brand kit: name, colours and logo (spec section 10).

The default kit lives in brand/default/. An uploaded kit is stored in
SUPPORT_DESK_BRAND_DIR and overrides it. Logos are checked by content (PNG,
JPEG, WebP or SVG, at most 512 KB) and SVG files are sanitised: no scripts,
event attributes, <style> elements, style attributes (plain presentation
properties are kept as attributes) or references outside the file.
"""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response

MAX_LOGO_BYTES = 512 * 1024
HEX = re.compile(r"^#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6})$")
COLOR_KEY = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
MAX_NAME = 60
EXTENSIONS = {"png": "image/png", "jpeg": "image/jpeg", "webp": "image/webp", "svg": "image/svg+xml"}

SVG_NS = "http://www.w3.org/2000/svg"
XLINK_NS = "http://www.w3.org/1999/xlink"
ET.register_namespace("", SVG_NS)
ET.register_namespace("xlink", XLINK_NS)

FORBIDDEN_TAGS = {
    "script", "style", "foreignobject", "iframe", "embed", "object", "audio", "video",
    "handler", "listener", "animate", "set", "animatemotion", "animatetransform",
}
NEUTRAL = {"product_name": "Support Desk", "company_name": "", "colors": {}, "logo": None}


class BrandError(ValueError):
    pass


# ---------------------------------------------------------------- validation


def sniff(data: bytes) -> str | None:
    """Return png, jpeg, webp or svg from the file content, or None."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None
    head = re.sub(r"^\s*(<\?xml[^>]*\?>\s*)?(<!--.*?-->\s*)*", "", text, flags=re.S)
    if re.match(r"<svg[\s>]", head):
        return "svg"
    return None


def _local(name: str) -> str:
    return name.rsplit("}", 1)[-1].lower()


_URL = re.compile(r"url\(\s*(['\"]?)(.*?)\1\s*\)", re.I | re.S)
_CSS_ESCAPE = re.compile(r"\\(?:([0-9a-fA-F]{1,6})[ \t\n\r\f]?|(\r\n|[\n\r\f])|(.))", re.S)
_CSS_COMMENT = re.compile(r"/\*.*?(?:\*/|$)", re.S)
# Things that load or run something, checked after CSS escapes are decoded.
_ACTIVE_CSS = re.compile(r"@import|image-set\s*\(|expression\s*\(|javascript:|vbscript:|data:", re.I)

# Style declarations kept as presentation attributes when their value is plain.
PRESENTATION = {
    "fill", "fill-opacity", "fill-rule", "stroke", "stroke-width", "stroke-opacity", "stroke-linecap",
    "stroke-linejoin", "stroke-miterlimit", "stroke-dasharray", "stroke-dashoffset", "opacity", "color",
    "display", "visibility", "clip-rule", "stop-color", "stop-opacity", "font-family", "font-size",
    "font-weight", "font-style", "text-anchor", "dominant-baseline", "letter-spacing",
}
_PLAIN_VALUE = re.compile(r"^[#\w\s.,%'\"+-]*$|^(?:rgba?|hsla?)\([\d\s.,%+-]*\)$|^url\(\s*#[\w.-]+\s*\)$")


def css_unescape(value: str) -> str:
    """Decode CSS escapes (such as \\75 for u) and drop comments, as a CSS parser would."""

    def one(m: re.Match) -> str:
        if m.group(1):
            code = int(m.group(1), 16)
            return chr(code) if 0 < code <= 0x10FFFF and not 0xD800 <= code <= 0xDFFF else "\ufffd"
        if m.group(2):
            return ""  # an escaped newline continues the line
        return m.group(3)

    return _CSS_COMMENT.sub("", _CSS_ESCAPE.sub(one, value))


def _bad_value(value: str) -> bool:
    """True when an attribute value could load or run something.

    Any url() must be a same-document #fragment reference, checked after CSS
    escapes are decoded.
    """
    decoded = css_unescape(value)
    v = re.sub(r"[\s\x00-\x1f]", "", decoded).lower()
    if v.startswith(("javascript:", "data:", "vbscript:")) or _ACTIVE_CSS.search(v):
        return True
    if "url(" in v:
        found = list(_URL.finditer(decoded))
        if v.count("url(") != len(found):
            return True  # an url( that does not parse plainly
        for m in found:
            if not m.group(2).strip().startswith("#"):
                return True
    return False


def _style_to_attributes(style: str) -> dict[str, str]:
    """Plain presentation properties from a style attribute; everything else is dropped."""
    out = {}
    for decl in css_unescape(style).split(";"):
        name, sep, value = decl.partition(":")
        name, value = name.strip().lower(), value.strip()
        if not sep or name not in PRESENTATION or not value or "!" in value:
            continue
        if _PLAIN_VALUE.match(value) and not _bad_value(value):
            out[name] = value
    return out


def sanitize_svg(data: bytes) -> bytes:
    """Remove scripts, foreignObject, event attributes, styles and every external reference.

    <style> elements are dropped. A style attribute is dropped too; its plain
    presentation properties (fill, stroke, opacity and the like) are kept as
    attributes, so logos exported with inline styles still render.
    """
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise BrandError("The SVG file must be UTF-8 text.") from exc
    if re.search(r"<!DOCTYPE|<!ENTITY", text, re.I):
        raise BrandError("SVG files with a DOCTYPE or entities are not accepted.")
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise BrandError("The SVG file could not be read.") from exc
    if _local(root.tag) != "svg":
        raise BrandError("The file is not an SVG image.")

    def clean(el: ET.Element) -> None:
        for child in list(el):
            if not isinstance(child.tag, str) or _local(child.tag) in FORBIDDEN_TAGS:
                el.remove(child)
                continue
            clean(child)
        style = None
        for attr in list(el.attrib):
            name = _local(attr)
            value = el.attrib[attr]
            if name.startswith("on"):
                del el.attrib[attr]
            elif name in ("href", "src", "action", "formaction"):
                if not value.strip().startswith("#"):
                    del el.attrib[attr]
            elif name == "style":
                style = value
                del el.attrib[attr]
            elif _bad_value(value):
                del el.attrib[attr]
        if style:
            el.attrib.update(_style_to_attributes(style))  # a style declaration wins over the attribute

    clean(root)
    return ET.tostring(root, encoding="utf-8", xml_declaration=False)


def clean_name(value: str | None, field: str) -> str | None:
    if value is None:
        return None
    value = value.strip()
    if len(value) > MAX_NAME:
        raise BrandError(f"{field} must be at most {MAX_NAME} characters.")
    if re.search(r"[\x00-\x1f<>]", value):
        raise BrandError(f"{field} contains characters that are not allowed.")
    return value


def clean_colors(raw: str | dict | None) -> dict[str, str]:
    if raw in (None, ""):
        return {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise BrandError("colors must be a JSON object of name to hex colour.") from exc
    if not isinstance(raw, dict):
        raise BrandError("colors must be a JSON object of name to hex colour.")
    out = {}
    for key, value in raw.items():
        if not isinstance(key, str) or not COLOR_KEY.match(key):
            raise BrandError(f"Invalid colour name: {key!r}")
        if not isinstance(value, str) or not HEX.match(value.strip()):
            raise BrandError(f"Colour {key} must be a hex value such as #1a2b3c.")
        out[key] = value.strip().lower()
    return out


# ------------------------------------------------------------------- storage


class BrandStore:
    def __init__(self, default_dir: Path, upload_dir: Path):
        self.default_dir = Path(default_dir)
        self.upload_dir = Path(upload_dir)

    def _read(self, folder: Path) -> dict | None:
        p = folder / "brand.json"
        if not p.is_file():
            return None
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None

    def default(self) -> dict:
        return {**NEUTRAL, **(self._read(self.default_dir) or {})}

    def current(self) -> tuple[dict, str]:
        uploaded = self._read(self.upload_dir)
        if uploaded is not None:
            base = self.default()
            merged = {**base, **uploaded, "colors": {**base.get("colors", {}), **uploaded.get("colors", {})}}
            return merged, "uploaded"
        return self.default(), "default"

    def logo_path(self) -> Path | None:
        kit, source = self.current()
        name = kit.get("logo")
        if not name or "/" in name or "\\" in name:
            return None
        if source == "uploaded" and (self.upload_dir / name).is_file():
            return self.upload_dir / name
        p = self.default_dir / name
        return p if p.is_file() else None

    def public(self) -> dict:
        kit, source = self.current()
        logo = self.logo_path()
        return {
            "product_name": kit.get("product_name") or NEUTRAL["product_name"],
            "company_name": kit.get("company_name") or "",
            "colors": kit.get("colors") or {},
            "logo_url": f"/brand/logo?v={int(logo.stat().st_mtime)}" if logo else None,
            "source": source,
        }

    def save(
        self,
        product_name: str | None,
        company_name: str | None,
        colors: dict[str, str],
        logo: bytes | None,
    ) -> dict:
        current, source = self.current()
        uploaded = (self._read(self.upload_dir) or {}) if source == "uploaded" else {}
        kit = {
            "product_name": product_name if product_name is not None else current.get("product_name"),
            "company_name": company_name if company_name is not None else current.get("company_name"),
            "colors": {**uploaded.get("colors", {}), **colors},
            "logo": uploaded.get("logo"),
        }
        self.upload_dir.mkdir(parents=True, exist_ok=True)
        if logo is not None:
            kind = sniff(logo)
            if kind is None:
                raise BrandError("The logo must be a PNG, JPEG, WebP or SVG image.")
            if kind == "svg":
                logo = sanitize_svg(logo)
            for old in self.upload_dir.glob("logo.*"):
                old.unlink()
            name = f"logo.{'jpg' if kind == 'jpeg' else kind}"
            (self.upload_dir / name).write_bytes(logo)
            kit["logo"] = name
        if not kit["logo"]:
            del kit["logo"]  # keep the default logo
        tmp = self.upload_dir / "brand.json.tmp"
        tmp.write_text(json.dumps(kit, indent=2), encoding="utf-8")
        tmp.replace(self.upload_dir / "brand.json")
        return self.public()

    def reset(self) -> dict:
        if self.upload_dir.is_dir():
            for p in self.upload_dir.iterdir():
                if p.is_file() and (p.name.startswith("logo.") or p.name.startswith("brand.json")):
                    p.unlink()
        return self.public()


def content_type(path: Path) -> str:
    kind = sniff(path.read_bytes()[:4096]) or ""
    if not kind and path.suffix.lower() == ".svg":
        kind = "svg"
    return EXTENSIONS.get(kind, "application/octet-stream")


# -------------------------------------------------------------------- routes


def router(require_session, require_admin, same_origin) -> APIRouter:
    r = APIRouter()

    def brands(request: Request) -> BrandStore:
        return request.app.state.brand

    @r.get("/api/brand")
    def get_brand(request: Request):
        return brands(request).public()

    @r.get("/brand/logo")
    def get_logo(request: Request):
        path = brands(request).logo_path()
        if path is None:
            return Response(status_code=404)
        return FileResponse(
            path,
            media_type=content_type(path),
            headers={
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox",
                "Cache-Control": "no-cache",
            },
        )

    @r.post("/api/brand", dependencies=[Depends(require_admin), Depends(same_origin)])
    async def post_brand(
        request: Request,
        product_name: str | None = Form(None),
        company_name: str | None = Form(None),
        colors: str | None = Form(None),
        logo: UploadFile | None = File(None),
    ):
        try:
            data = None
            if logo is not None and logo.filename:
                data = await logo.read(MAX_LOGO_BYTES + 1)
                if len(data) > MAX_LOGO_BYTES:
                    return JSONResponse({"error": "The logo must be at most 512 KB."}, status_code=413)
                if not data:
                    data = None
            return brands(request).save(
                clean_name(product_name, "Product name"),
                clean_name(company_name, "Company name"),
                clean_colors(colors),
                data,
            )
        except BrandError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    @r.delete("/api/brand", dependencies=[Depends(require_admin), Depends(same_origin)])
    def delete_brand(request: Request):
        return brands(request).reset()

    return r
