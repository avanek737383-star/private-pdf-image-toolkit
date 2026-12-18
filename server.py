#!/usr/bin/env python3
"""Private PDF & Image Toolkit — local-only processing on the NUC.

Everything runs on this machine: pypdf for PDF surgery, ImageMagick for
images, poppler (pdftoppm) + tesseract for OCR. Uploads live in a temp
directory for the duration of one request and are deleted before the
response finishes. Nothing is sent to any third party.
"""
import io
import json
from urllib.parse import urlparse
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from pypdf import PdfReader, PdfWriter

HOST = "127.0.0.1"
PORT = 8493
ROOT = Path(__file__).resolve().parent
VERSION = (ROOT / "VERSION").read_text().strip() if (ROOT / "VERSION").exists() else "1.0.0"

MAX_TOTAL_BYTES = 50 * 1024 * 1024      # 50 MB per request
MAX_FILES = 20
MAX_PDF_PAGES = 200
MAX_OCR_PDF_PAGES = 20
SUBPROCESS_TIMEOUT = 120                # seconds per external tool call

IMAGE_EXTS = {".heic", ".heif", ".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff", ".avif"}
OUT_FORMATS = {"jpg": ("JPEG", "image/jpeg"), "png": ("PNG", "image/png"),
               "webp": ("WEBP", "image/webp"), "heic": ("HEIC", "image/heic")}


class ToolError(Exception):
    pass


# ---------------------------------------------------------------- helpers
def run(cmd, timeout=SUBPROCESS_TIMEOUT):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ToolError(f"{cmd[0]} timed out after {timeout}s — try a smaller file.")
    if p.returncode != 0:
        detail = (p.stderr or p.stdout or "").strip().splitlines()
        raise ToolError(f"{cmd[0]} failed: {detail[-1] if detail else 'unknown error'}")
    return p


def safe_stem(name):
    stem = Path(name or "file").stem
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._") or "file"
    return stem[:60]


def parse_pages(spec, total):
    """'1-3,5,8-' -> sorted unique 0-based indexes. Empty spec = all pages."""
    spec = (spec or "").strip()
    if not spec:
        return list(range(total))
    pages = set()
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        m = re.fullmatch(r"(\d+)?\s*-\s*(\d+)?", part)
        if m:
            lo = int(m.group(1)) if m.group(1) else 1
            hi = int(m.group(2)) if m.group(2) else total
        elif part.isdigit():
            lo = hi = int(part)
        else:
            raise ToolError(f"Page range '{part}' isn't valid. Use forms like 1-3, 5, 8-")
        if lo < 1 or hi > total or lo > hi:
            raise ToolError(f"Pages {lo}-{hi} are outside this PDF (it has {total} page{'s' if total != 1 else ''}).")
        pages.update(range(lo - 1, hi))
    if not pages:
        raise ToolError("No pages selected.")
    return sorted(pages)


def read_pdf(data, name):
    if not data[:5].startswith(b"%PDF"):
        raise ToolError(f"'{name}' doesn't look like a PDF file.")
    try:
        reader = PdfReader(io.BytesIO(data))
        n = len(reader.pages)
    except Exception:
        raise ToolError(f"'{name}' could not be read as a PDF (corrupt or encrypted?).")
    if reader.is_encrypted:
        raise ToolError(f"'{name}' is password-protected; unlock it first.")
    if n == 0:
        raise ToolError(f"'{name}' has no pages.")
    if n > MAX_PDF_PAGES:
        raise ToolError(f"'{name}' has {n} pages; the limit is {MAX_PDF_PAGES}.")
    return reader


def writer_bytes(writer):
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def human(n):
    for unit in ("B", "KB", "MB"):
        if n < 1024 or unit == "MB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024


# ---------------------------------------------------------------- PDF tools
def pdf_merge(files):
    if len(files) < 2:
        raise ToolError("Pick at least two PDFs to merge.")
    writer = PdfWriter()
    total = 0
    for name, data in files:
        reader = read_pdf(data, name)
        for page in reader.pages:
            writer.add_page(page)
            total += 1
    if total > MAX_PDF_PAGES:
        raise ToolError(f"Merged PDF would have {total} pages; the limit is {MAX_PDF_PAGES}.")
    return writer_bytes(writer), "merged.pdf", f"Merged {len(files)} PDFs into {total} pages."


def pdf_extract(files, spec):
    name, data = files[0]
    reader = read_pdf(data, name)
    pages = parse_pages(spec, len(reader.pages))
    writer = PdfWriter()
    for i in pages:
        writer.add_page(reader.pages[i])
    return (writer_bytes(writer), f"{safe_stem(name)}-pages.pdf",
            f"Extracted {len(pages)} of {len(reader.pages)} pages.")


def pdf_split(files):
    name, data = files[0]
    reader = read_pdf(data, name)
    if len(reader.pages) < 2:
        raise ToolError("That PDF has only one page — nothing to split.")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for i, page in enumerate(reader.pages, 1):
            w = PdfWriter()
            w.add_page(page)
            z.writestr(f"{safe_stem(name)}-page-{i:03d}.pdf", writer_bytes(w))
    return (buf.getvalue(), f"{safe_stem(name)}-split.zip",
            f"Split into {len(reader.pages)} single-page PDFs (zipped).")


def pdf_rotate(files, spec, angle):
    if angle not in (90, 180, 270):
        raise ToolError("Rotation must be 90, 180, or 270 degrees.")
    name, data = files[0]
    reader = read_pdf(data, name)
    pages = set(parse_pages(spec, len(reader.pages)))
    writer = PdfWriter()
    for i, page in enumerate(reader.pages):
        if i in pages:
            page.rotate(angle)
        writer.add_page(page)
    return (writer_bytes(writer), f"{safe_stem(name)}-rotated.pdf",
            f"Rotated {len(pages)} page{'s' if len(pages) != 1 else ''} by {angle}°.")


def pdf_compress(files, mode):
    name, data = files[0]
    reader = read_pdf(data, name)
    before = len(data)
    if mode == "strong":
        out = _compress_rasterize(name, data, len(reader.pages))
        note = "Strong mode: pages re-rendered as images - text is no longer selectable."
    else:
        writer = PdfWriter()
        for page in reader.pages:
            writer.add_page(page)
        for page in writer.pages:   # must belong to the writer first (pypdf 7)
            page.compress_content_streams()
        writer.compress_identical_objects(remove_duplicates=True, remove_unreferenced=True)
        out = writer_bytes(writer)
        note = "Lossless recompression; text and quality unchanged."
    if len(out) >= before:
        return data, f"{safe_stem(name)}.pdf", (
            f"Already as small as this method gets ({human(before)}); "
            f"returned the original unchanged. {note}")
    pct = round(100 * (1 - len(out) / before))
    return out, f"{safe_stem(name)}-compressed.pdf", (
        f"{human(before)} → {human(len(out))} ({pct}% smaller). {note}")


def _compress_rasterize(name, data, npages):
    with tempfile.TemporaryDirectory(prefix="toolkit-") as td:
        src = Path(td) / "in.pdf"
        src.write_bytes(data)
        run(["pdftoppm", "-jpeg", "-r", "130", "-jpegopt", "quality=72",
             str(src), str(Path(td) / "pg")])
        imgs = sorted(Path(td).glob("pg-*.jpg"))
        if not imgs:
            raise ToolError("Could not render that PDF's pages.")
        out = Path(td) / "out.pdf"
        # ImageMagick writes image PDFs directly (no Ghostscript needed).
        run(["magick"] + [str(i) for i in imgs] + [str(out)])
        return out.read_bytes()


# ---------------------------------------------------------------- image tool
def image_process(files, fmt, max_dim, quality, strip):
    if fmt not in OUT_FORMATS:
        raise ToolError("Output format must be JPG, PNG, WebP, or HEIC.")
    magick_fmt, _ = OUT_FORMATS[fmt]
    results = []
    with tempfile.TemporaryDirectory(prefix="toolkit-") as td:
        for idx, (name, data) in enumerate(files):
            ext = Path(name).suffix.lower()
            if ext not in IMAGE_EXTS:
                raise ToolError(f"'{name}': unsupported image type '{ext or '?'}'. "
                                "Supported: HEIC, PNG, JPG, WebP, GIF, BMP, TIFF, AVIF.")
            src = Path(td) / f"in{idx}{ext}"
            src.write_bytes(data)
            # Validate + get dimensions; [0] takes first frame of animations.
            ident = run(["magick", "identify", "-format", "%m %w %h", f"{src}[0]"]).stdout.split()
            if len(ident) != 3:
                raise ToolError(f"'{name}' could not be read as an image.")
            cmd = ["magick", f"{src}[0]", "-auto-orient"]
            if strip:
                cmd.append("-strip")          # drops EXIF/GPS/comments
            if max_dim:
                cmd += ["-resize", f"{max_dim}x{max_dim}>"]   # shrink only
            if fmt == "jpg":
                cmd += ["-background", "white", "-alpha", "remove", "-alpha", "off"]
            if fmt in ("jpg", "webp", "heic"):
                cmd += ["-quality", str(quality)]
            dst = Path(td) / f"out{idx}.{fmt}"
            cmd.append(f"{magick_fmt}:{dst}")
            run(cmd)
            results.append((f"{safe_stem(name)}.{fmt}", dst.read_bytes(),
                            f"{ident[1]}×{ident[2]} {ident[0]}"))
    notes = "; ".join(f"{n} ({d}, {human(len(b))})" for n, b, d in results)
    extra = " EXIF/metadata stripped." if strip else ""
    if len(results) == 1:
        return results[0][1], results[0][0], f"Converted: {notes}.{extra}"
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for fname, blob, _ in results:
            z.writestr(fname, blob)
    return buf.getvalue(), "images.zip", f"Converted {len(results)} images: {notes}.{extra}"


# ---------------------------------------------------------------- OCR
def ocr(files):
    name, data = files[0]
    ext = Path(name).suffix.lower()
    texts = []
    with tempfile.TemporaryDirectory(prefix="toolkit-") as td:
        td = Path(td)
        if ext == ".pdf" or data[:5].startswith(b"%PDF"):
            reader = read_pdf(data, name)
            if len(reader.pages) > MAX_OCR_PDF_PAGES:
                raise ToolError(f"OCR is limited to {MAX_OCR_PDF_PAGES} PDF pages "
                                f"(this one has {len(reader.pages)}). Extract a range first.")
            src = td / "in.pdf"
            src.write_bytes(data)
            run(["pdftoppm", "-png", "-r", "300", str(src), str(td / "pg")])
            imgs = sorted(td.glob("pg-*.png"))
            if not imgs:
                raise ToolError("Could not render that PDF's pages for OCR.")
            for i, img in enumerate(imgs, 1):
                text = run(["tesseract", str(img), "stdout", "--psm", "3"]).stdout.strip()
                texts.append(f"--- page {i} ---\n{text}" if len(imgs) > 1 else text)
        elif ext in IMAGE_EXTS:
            src = td / f"in{ext}"
            src.write_bytes(data)
            # Normalize (HEIC etc.) to PNG first so tesseract can read it.
            png = td / "in.png"
            run(["magick", f"{src}[0]", "-auto-orient", "-strip", f"PNG:{png}"])
            texts.append(run(["tesseract", str(png), "stdout", "--psm", "3"]).stdout.strip())
        else:
            raise ToolError("OCR takes a PDF or an image (HEIC/PNG/JPG/WebP…).")
    text = "\n\n".join(texts).strip()
    if not text:
        raise ToolError("OCR found no readable text. English print works best; "
                        "handwriting and low-contrast scans usually fail.")
    return text


# ---------------------------------------------------------------- HTTP layer
def parse_multipart(body, content_type):
    m = re.search(r"boundary=(.+)", content_type or "")
    if not m:
        raise ToolError("Malformed upload (no boundary).")
    boundary = m.group(1).strip().strip('"').encode()
    fields, files = {}, []
    for chunk in body.split(b"--" + boundary):
        if b"\r\n\r\n" not in chunk:
            continue
        head, payload = chunk.split(b"\r\n\r\n", 1)
        if payload.endswith(b"\r\n"):
            payload = payload[:-2]
        disp = head.decode("utf-8", "replace")
        name_m = re.search(r'name="([^"]+)"', disp)
        if not name_m:
            continue
        file_m = re.search(r'filename="([^"]*)"', disp)
        if file_m and file_m.group(1):
            files.append((Path(file_m.group(1)).name, payload))
        elif not file_m:
            fields[name_m.group(1)] = payload.decode("utf-8", "replace")
    return fields, files


def process(fields, files):
    tool = fields.get("tool", "")
    if not files:
        raise ToolError("Choose at least one file first.")
    if len(files) > MAX_FILES:
        raise ToolError(f"At most {MAX_FILES} files per request.")
    if tool == "pdf-merge":
        return pdf_merge(files)
    if tool in ("pdf-extract", "pdf-split", "pdf-rotate", "pdf-compress", "ocr") and len(files) > 1:
        raise ToolError("That tool takes one file at a time.")
    if tool == "pdf-extract":
        return pdf_extract(files, fields.get("pages", ""))
    if tool == "pdf-split":
        return pdf_split(files)
    if tool == "pdf-rotate":
        return pdf_rotate(files, fields.get("pages", ""), int(fields.get("angle", "90")))
    if tool == "pdf-compress":
        return pdf_compress(files, fields.get("mode", "lossless"))
    if tool == "image":
        max_dim = fields.get("max_dim", "").strip()
        quality = fields.get("quality", "85").strip()
        return image_process(
            files, fields.get("format", "jpg").lower(),
            int(max_dim) if max_dim.isdigit() and int(max_dim) > 0 else None,
            min(100, max(10, int(quality) if quality.isdigit() else 85)),
            fields.get("strip", "1") == "1")
    raise ToolError(f"Unknown tool '{tool}'.")


class Handler(BaseHTTPRequestHandler):
    server_version = f"PDFImageToolkit/{VERSION}"

    def log_message(self, fmt, *args):   # keep logs free of filenames
        print(f"{self.address_string()} {fmt % args}", flush=True)

    def _send(self, code, body, ctype, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, obj):
        self._send(code, json.dumps(obj).encode(), "application/json")

    def do_GET(self):
        if urlparse(self.path).path in ("/", "/index.html"):
            page = (ROOT / "index.html").read_bytes()
            self._send(200, page, "text/html; charset=utf-8")
        elif urlparse(self.path).path == "/health":
            self._json(200, {"ok": True, "version": VERSION,
                             "tools": {t: bool(shutil.which(t)) for t in
                                       ("magick", "tesseract", "pdftoppm")}})
        elif urlparse(self.path).path == "/version.json":
            self._json(200, {"name": "Private PDF & Image Toolkit", "version": VERSION})
        else:
            self._json(404, {"error": "Not found."})

    def do_POST(self):
        if urlparse(self.path).path != "/api/process":
            return self._json(404, {"error": "Not found."})
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return self._json(400, {"error": "Empty upload."})
        if length > MAX_TOTAL_BYTES + 1024 * 1024:
            return self._json(413, {"error": f"Upload too large — limit is {human(MAX_TOTAL_BYTES)} per request."})
        body = self.rfile.read(length)
        try:
            fields, files = parse_multipart(body, self.headers.get("Content-Type"))
            total = sum(len(d) for _, d in files)
            if total > MAX_TOTAL_BYTES:
                raise ToolError(f"Files total {human(total)}; limit is {human(MAX_TOTAL_BYTES)} per request.")
            if fields.get("tool") == "ocr":
                if len(files) > 1:
                    raise ToolError("OCR takes one file at a time.")
                text = ocr(files)
                return self._json(200, {"text": text,
                                        "filename": f"{safe_stem(files[0][0])}-ocr.txt",
                                        "note": f"OCR complete: {len(text)} characters (English, tesseract on this NUC)."})
            blob, filename, note = process(fields, files)
        except ToolError as e:
            return self._json(400, {"error": str(e)})
        except Exception as e:                      # never leak a stack trace
            print(f"internal error: {type(e).__name__}: {e}", flush=True)
            return self._json(500, {"error": "Something went wrong processing that file. "
                                             "It may be corrupt or in an unsupported variant."})
        ctype = ("application/pdf" if filename.endswith(".pdf") else
                 "application/zip" if filename.endswith(".zip") else
                 OUT_FORMATS.get(filename.rsplit(".", 1)[-1], (None, "application/octet-stream"))[1])
        self._send(200, blob, ctype, {
            "Content-Disposition": f'attachment; filename="{filename}"',
            "X-Toolkit-Note": note.encode("latin-1", "replace").decode("latin-1"),
            "X-Toolkit-Filename": filename,
        })


if __name__ == "__main__":
    print(f"Private PDF & Image Toolkit v{VERSION} on http://{HOST}:{PORT}", flush=True)
    ThreadingHTTPServer((HOST, PORT), Handler).serve_forever()
