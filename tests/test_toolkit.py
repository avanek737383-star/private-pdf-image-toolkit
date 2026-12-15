#!/usr/bin/env python3
"""End-to-end tests against a running toolkit server (default :8493).

Generates its own sample files: text PDFs built by hand, images via
ImageMagick (including a real HEIC round-trip), and an OCR image with
known text. Run:  .venv/bin/python tests/test_toolkit.py [base_url]
"""
import io
import json
import subprocess
import sys
import tempfile
import urllib.request
import uuid
import zipfile
from pathlib import Path

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8493"
FAILURES = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (f" — {detail}" if detail else ""))
    if not cond:
        FAILURES.append(name)


def make_pdf(texts):
    """Minimal valid PDF, one text line per page."""
    objs, pages = [], []
    font_id = 3 + 2 * len(texts)
    for i, text in enumerate(texts):
        content = f"BT /F1 24 Tf 72 720 Td ({text}) Tj ET".encode()
        objs.append((3 + 2 * i, b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                                b"/Contents %d 0 R /Resources << /Font << /F1 %d 0 R >> >> >>"
                     % (4 + 2 * i, font_id)))
        objs.append((4 + 2 * i, b"<< /Length %d >>\nstream\n%s\nendstream" % (len(content), content)))
        pages.append(b"%d 0 R" % (3 + 2 * i))
    objs += [(1, b"<< /Type /Catalog /Pages 2 0 R >>"),
             (2, b"<< /Type /Pages /Kids [" + b" ".join(pages) + b"] /Count %d >>" % len(texts)),
             (font_id, b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")]
    out, offsets = bytearray(b"%PDF-1.4\n"), {}
    for num, body in sorted(objs):
        offsets[num] = len(out)
        out += b"%d 0 obj\n%s\nendobj\n" % (num, body)
    xref = len(out)
    n = font_id + 1
    out += b"xref\n0 %d\n0000000000 65535 f \n" % n
    for i in range(1, n):
        out += b"%010d 00000 n \n" % offsets[i]
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF" % (n, xref)
    return bytes(out)


def post(fields, files):
    boundary = uuid.uuid4().hex
    body = bytearray()
    for k, v in fields.items():
        body += f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode()
    for name, data in files:
        body += (f'--{boundary}\r\nContent-Disposition: form-data; name="files"; '
                 f'filename="{name}"\r\nContent-Type: application/octet-stream\r\n\r\n').encode()
        body += data + b"\r\n"
    body += f"--{boundary}--\r\n".encode()
    req = urllib.request.Request(BASE + "/api/process", data=bytes(body), method="POST",
                                 headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.status, dict(r.headers), r.read()
    except urllib.error.HTTPError as e:
        return e.code, dict(e.headers), e.read()


def pdf_pages(data):
    from pypdf import PdfReader
    return len(PdfReader(io.BytesIO(data)).pages)


def main():
    with urllib.request.urlopen(BASE + "/health", timeout=10) as r:
        health = json.loads(r.read())
    check("health", health["ok"] and all(health["tools"].values()), str(health))

    a, b = make_pdf(["Alpha one", "Alpha two"]), make_pdf(["Beta one"])
    s, h, out = post({"tool": "pdf-merge"}, [("a.pdf", a), ("b.pdf", b)])
    check("pdf merge", s == 200 and pdf_pages(out) == 3, h.get("X-Toolkit-Note", out[:80]))

    s, h, out = post({"tool": "pdf-extract", "pages": "2-3"}, [("m.pdf", post({"tool": "pdf-merge"}, [("a.pdf", a), ("b.pdf", b)])[2])])
    check("pdf extract 2-3", s == 200 and pdf_pages(out) == 2, h.get("X-Toolkit-Note", ""))

    s, h, out = post({"tool": "pdf-extract", "pages": "9"}, [("a.pdf", a)])
    check("pdf extract out-of-range errors", s == 400 and b"outside" in out, out[:100].decode("utf8", "replace"))

    s, h, out = post({"tool": "pdf-split"}, [("a.pdf", a)])
    names = zipfile.ZipFile(io.BytesIO(out)).namelist() if s == 200 else []
    check("pdf split zip", s == 200 and len(names) == 2, str(names))

    s, h, out = post({"tool": "pdf-rotate", "pages": "1", "angle": "90"}, [("a.pdf", a)])
    from pypdf import PdfReader
    rots = [p.rotation for p in PdfReader(io.BytesIO(out)).pages] if s == 200 else []
    check("pdf rotate p1 90", s == 200 and rots == [90, 0], str(rots))

    for mode in ("lossless", "strong"):
        s, h, out = post({"tool": "pdf-compress", "mode": mode}, [("a.pdf", a)])
        check(f"pdf compress {mode}", s == 200 and out[:4] == b"%PDF" and pdf_pages(out) == 2,
              h.get("X-Toolkit-Note", out[:80].decode("utf8", "replace")))

    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        subprocess.run(["magick", "-size", "800x600", "gradient:blue-white",
                        "-set", "comment", "secret-location", str(td / "in.png")], check=True)
        png = (td / "in.png").read_bytes()
        subprocess.run(["magick", str(td / "in.png"), f"HEIC:{td/'in.heic'}"], check=True)
        heic = (td / "in.heic").read_bytes()
        subprocess.run(["magick", "-size", "900x300", "xc:white",
                        "-font", "/usr/share/fonts/dejavu/DejaVuSans.ttf", "-pointsize", "64",
                        "-fill", "black", "-gravity", "center",
                        "-annotate", "0", "Hello Toolkit OCR", str(td / "ocr.png")], check=True)
        ocr_png = (td / "ocr.png").read_bytes()

    s, h, out = post({"tool": "image", "format": "jpg", "max_dim": "200", "quality": "80", "strip": "1"},
                     [("photo.png", png)])
    ident = subprocess.run(["magick", "identify", "-format", "%m %w %h %c", "-"],
                           input=out, capture_output=True).stdout.decode() if s == 200 else ""
    check("image png->jpg resize+strip", s == 200 and ident.startswith("JPEG 200 150") and "secret" not in ident,
          f"{ident} | {h.get('X-Toolkit-Note','')}")

    s, h, out = post({"tool": "image", "format": "jpg", "strip": "1"}, [("IMG_0001.HEIC", heic)])
    check("image HEIC->jpg", s == 200 and out[:2] == b"\xff\xd8", h.get("X-Toolkit-Note", out[:80].decode("utf8", "replace")))

    s, h, out = post({"tool": "image", "format": "webp", "strip": "1"},
                     [("one.png", png), ("two.png", png)])
    names = zipfile.ZipFile(io.BytesIO(out)).namelist() if s == 200 else []
    check("image batch zip webp", s == 200 and names == ["one.webp", "two.webp"], str(names))

    s, h, out = post({"tool": "ocr"}, [("ocr.png", ocr_png)])
    text = json.loads(out).get("text", "") if s == 200 else out.decode("utf8", "replace")
    check("ocr image", s == 200 and "Hello" in text and "Toolkit" in text, repr(text[:80]))

    s, h, out = post({"tool": "ocr"}, [("a.pdf", a)])
    text = json.loads(out).get("text", "") if s == 200 else out.decode("utf8", "replace")
    check("ocr pdf", s == 200 and "Alpha" in text, repr(text[:80]))

    s, h, out = post({"tool": "pdf-merge"}, [("not.pdf", b"hello")])
    check("reject non-pdf", s == 400, out[:100].decode("utf8", "replace"))

    print(f"\n{'ALL PASS' if not FAILURES else 'FAILURES: ' + ', '.join(FAILURES)}")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
