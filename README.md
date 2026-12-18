# Private PDF & Image Toolkit

A private, mobile-first web toolkit (v2.0.1; v2.0.0 redesign: hero header clear of the Service Launcher overlay, tool-picker tiles, tap/drag dropzones with removable/reorderable file lists and a 50 MB meter, segmented controls, sticky action bar with live summary, progress + elapsed time, download-again result card) that runs entirely on Andrew's
NUC and is reachable only over the tailnet. It replaces the sketchy
"upload your document to some website" converters: files are processed
locally and deleted as soon as the result is ready.

- **URL:** https://nucwol3-ssd.taile72a68.ts.net:8493/ (tailnet only, via Tailscale Serve)
- **Version:** see `VERSION` (also served at `/version.json`)
- **Stack:** Python 3 stdlib HTTP server + [pypdf](https://pypdf.readthedocs.io)
  (in `.venv`), ImageMagick 7 (HEIC/WebP delegates), poppler (`pdftoppm`),
  tesseract 5 (English). No web framework, no database, no accounts.

## Features

**PDF** (limit 50 MB/request, 200 pages)
- Merge 2+ PDFs
- Extract a page range (`1-3, 5, 8-`)
- Split into single-page PDFs (zip)
- Rotate selected pages 90/180/270°
- Compress: *lossless* (content-stream recompression + duplicate-object
  removal; text/quality untouched, returns the original if it can't shrink)
  or *strong* (pages re-rendered at 130 DPI as JPEGs — much smaller for
  scans, but text is no longer selectable; the UI says so plainly)

**Images** (limit 50 MB/request, 20 files; batch results come back as a zip)
- Convert between HEIC / PNG / JPG / WebP (also reads GIF, BMP, TIFF, AVIF)
- Resize to a max width/height (shrink only)
- Quality control for JPG/WebP/HEIC
- Strip EXIF/GPS/metadata (on by default; auto-orients first so photos
  don't end up sideways)

**OCR**
- Image or PDF → text, using local tesseract, **English only** (that's the
  only language pack installed on the NUC — stated in the UI, not faked)
- PDFs rendered at 300 DPI, up to 20 pages; result shown in-page with
  copy / download-.txt

## Privacy model

Uploads are written to a per-request temp directory on the NUC, processed,
and deleted before the response completes. Results stream straight back to
the browser. Nothing is stored, logged (filenames included), or sent to any
third party. The server binds `127.0.0.1:8493`; Tailscale Serve exposes it
as HTTPS on the tailnet only.

## Run / deploy

```sh
cd ~/private-pdf-image-toolkit
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
.venv/bin/python server.py            # http://127.0.0.1:8493
tailscale serve --bg --https=8493 http://127.0.0.1:8493
```

Persistent service (OpenRC, Alpine): `private-pdf-image-toolkit.initd` in
this repo is installed to `/etc/init.d/private-pdf-image-toolkit` and enabled
in the default runlevel (`rc-update add private-pdf-image-toolkit default`).
It respawns on crash via supervise-daemon.

**Offline / restart instructions:**
`sudo rc-service private-pdf-image-toolkit restart` (or `stop` / `start` /
`status`). If the tailnet URL stops answering but the service is up, re-run
the `tailscale serve` command above. Logs: `server.log`, `server-error.log`
in this directory.

## Tests

```sh
.venv/bin/python tests/test_toolkit.py            # against :8493
```

Generates its own sample PDFs/images (including a real HEIC file and an OCR
image with known text) and exercises every tool end-to-end over HTTP,
including error cases.

## Honest limitations

- OCR is English-only and print-oriented; handwriting will mostly fail.
- Lossless PDF compression only helps when streams/objects are actually
  compressible — already-optimized PDFs come back unchanged (with a note).
- Password-protected PDFs are rejected; unlock them first.
- Animated images convert using their first frame only.

- v2.0.1 (Dec 15, 2026): page is its own momentum scroll container (`overflow-y:auto` + `-webkit-overflow-scrolling:touch` + `overscroll-behavior:contain`), so it scrolls inside the Service Launcher's fixed viewer frame on iOS (same fix as Subscription Tracker v1.0.1).

- v2.0.2 (Dec 17, 2026): routes on parsed path, ignoring query strings; the launcher cache-buster ?_fresh=<ts> 404d the page (fleet sweep).
