"""Files they text Donna, handed to Claude as they are.

No parsing here. Each attachment of a chat row is copied into
<workspace>/inbox/ (so later turns and background tasks can open it by path)
and goes into the brain's turn as a native content block:
  images (JPEG/PNG/GIF/WebP)  -> image block
  PDFs                        -> document block
  text-like files (txt, md, csv, json, ics…) -> document block, text source
Only what Claude can't take natively is converted: HEIC/TIFF/BMP photos
become JPEG (macOS `sips`, full size); a photo is shrunk only when it is
over the API's image limits. Anything else (docx, xlsx, zip, video…) is
left to the brain's own tools, via its path. Audio is voice.py's.

The blocks go to the CLI's stdin, never through the SDK's 1 MB stdout
buffer. A "[attached … saved at <path>]" line marks each file in the
text of the message, and that line is what history keeps.
"""
from __future__ import annotations

import base64
import logging
import os
import re
import shutil
import subprocess
import time

log = logging.getLogger("donna.attachments")

WAIT_SECS = 180                  # a file still downloading is waited for
TIMEOUT = 60
IMAGE_MAX_B64 = 5 * 1024 * 1024  # API limit per image (base64)
IMAGE_MAX_PX = 8000              # API limit per side
PDF_MAX_BYTES = 20 * 1024 * 1024  # the whole request is capped at 32 MB
TEXT_MAX_BYTES = 400_000
TOTAL_MAX_BYTES = 24 * 1024 * 1024

_NATIVE_IMAGE = {".jpg": "image/jpeg", ".jpeg": "image/jpeg",
                 ".png": "image/png", ".gif": "image/gif",
                 ".webp": "image/webp"}
_OTHER_IMAGE = {".heic", ".heif", ".tif", ".tiff", ".bmp"}
_TEXT_EXT = {".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".xml",
             ".html", ".htm", ".ics", ".vcf", ".log", ".yaml", ".yml",
             ".toml", ".ini", ".rtf", ".tex", ".py", ".js", ".ts", ".java",
             ".c", ".cpp", ".h", ".sql", ".sh"}
_AUDIO_EXT = {".caf", ".m4a", ".mp3", ".aac", ".wav", ".aiff", ".aif",
              ".amr", ".opus", ".ogg", ".flac", ".3gp"}


def _ext(a: dict) -> str:
    return os.path.splitext(str(a.get("name") or a.get("path") or ""))[1] \
        .lower()


def kind(a: dict) -> str:
    """image | pdf | text | audio | skip | other, by mime/uti/extension."""
    mime = str(a.get("mime") or "").lower()
    uti = str(a.get("uti") or "").lower()
    ext = _ext(a) or os.path.splitext(str(a.get("path") or ""))[1].lower()
    if ext == ".pluginpayloadattachment":        # link/sticker previews
        return "skip"
    if mime.startswith("audio/") or "audio" in uti or ext in _AUDIO_EXT:
        return "audio"
    if mime.startswith("image/") or ext in _NATIVE_IMAGE \
            or ext in _OTHER_IMAGE or uti in ("public.heic", "public.heif"):
        return "image"
    if mime == "application/pdf" or ext == ".pdf":
        return "pdf"
    if mime.startswith("text/") or ext in _TEXT_EXT or \
            mime in ("application/json", "application/xml"):
        return "text"
    return "other"


def files(message: dict) -> list:
    """The attachments of a chat row this module handles (not audio)."""
    return [a for a in message.get("attachments") or []
            if kind(a) not in ("audio", "skip")]


def _ready(path: str) -> bool:
    try:
        return os.path.getsize(path) > 0
    except OSError:
        return False


def waiting(message: dict, now: float = None) -> bool:
    """True while an attachment is still downloading (the row lands in
    chat.db before the file does). Gives up after WAIT_SECS."""
    fs = files(message)
    if not fs or all(_ready(os.path.expanduser(str(a.get("path") or "")))
                     for a in fs):
        return False
    when = float(message.get("when") or 0) or time.time()
    return ((now or time.time()) - when) < WAIT_SECS


# -------------------------------------------------------------- saving
def _sips(*args) -> subprocess.CompletedProcess:
    return subprocess.run([shutil.which("sips") or "/usr/bin/sips", *args],
                          capture_output=True, text=True, timeout=TIMEOUT)


def _pixels(path: str) -> int:
    out = _sips("-g", "pixelWidth", "-g", "pixelHeight", path).stdout
    return max([int(n) for n in re.findall(r"pixel\w+:\s*(\d+)", out)] or [0])


def _fits(path: str) -> bool:
    return (os.path.getsize(path) * 4 + 2) // 3 <= IMAGE_MAX_B64 and \
        _pixels(path) <= IMAGE_MAX_PX


def _photo(src: str, dst_base: str) -> tuple:
    """(path, error): the photo as Claude can take it. Copied as is when it
    already is; HEIC & co. become a full-size JPEG; shrunk only if over the
    API limits."""
    ext = os.path.splitext(src)[1].lower()
    if ext in _NATIVE_IMAGE:
        dst = dst_base + ext
        shutil.copyfile(src, dst)
        if _fits(dst):
            return dst, ""
        src = dst
    dst = dst_base + ".jpg"
    try:
        r = _sips("-s", "format", "jpeg", src, "--out", dst)
        if r.returncode != 0 or not _ready(dst):
            return "", f"couldn't convert it ({r.stderr.strip()[:100]})"
        px = min(_pixels(dst), IMAGE_MAX_PX)
        while not _fits(dst) and px > 400:        # only when truly needed
            _sips("-s", "format", "jpeg", "-Z", str(px), src, "--out", dst)
            px = int(px * 0.8)
    except (OSError, subprocess.SubprocessError) as e:
        return "", f"couldn't convert it ({type(e).__name__})"
    if src != dst and src.startswith(os.path.dirname(dst_base)) \
            and os.path.exists(src):
        os.remove(src)                            # our oversized copy
    return dst, ""


def _safe(name: str) -> str:
    stem, ext = os.path.splitext(os.path.basename(name))
    stem = re.sub(r"[^A-Za-z0-9 _.-]+", "_", stem).strip() or "file"
    return stem[:60], ext.lower()


def save(message: dict, folder: str) -> list:
    """Copy a chat row's files into `folder`. Never raises. One entry each:
    {name, kind, path, error}; path is "" when it couldn't be saved."""
    out = []
    os.makedirs(folder, exist_ok=True)
    for a in files(message):
        src = os.path.expanduser(str(a.get("path") or ""))
        name = str(a.get("name") or os.path.basename(src) or "file")
        k = kind(a)
        stem, ext = _safe(name)
        base = os.path.join(folder, f"{message.get('rowid', 0)}-{stem}")
        entry = {"name": name, "kind": k, "path": "", "error": ""}
        if not _ready(src):
            entry["error"] = "it never finished downloading"
        else:
            try:
                if k == "image":
                    entry["path"], entry["error"] = _photo(src, base)
                else:
                    entry["path"] = base + (ext or os.path.splitext(src)[1])
                    shutil.copyfile(src, entry["path"])
            except OSError as e:
                entry["error"] = f"couldn't copy it ({e.strerror or e})"
        if entry["error"]:
            log.warning("attachment %s not saved: %s", name, entry["error"])
        out.append(entry)
    return out


def describe(saved: list) -> str:
    """The line(s) that stand for the files in the message text."""
    lines = []
    for f in saved:
        what = {"image": "photo", "pdf": "PDF", "text": "text file"} \
            .get(f["kind"], "file")
        if f["error"]:
            lines.append(f"[attached {what} {f['name']} couldn't be opened: "
                         f"{f['error']}]")
        elif f["kind"] == "other":
            lines.append(f"[attached {what} {f['name']}, saved at "
                         f"{f['path']} — not a type Claude reads directly; "
                         f"open it with your tools]")
        else:
            lines.append(f"[attached {what} {f['name']}, saved at {f['path']}]")
    return "\n".join(lines)


# -------------------------------------------------------------- blocks
def _b64(path: str) -> str:
    with open(path, "rb") as fh:
        return base64.b64encode(fh.read()).decode("ascii")


def blocks(saved: list) -> list:
    """Native content blocks for the saved files that Claude takes as is.
    Files over the size limits are left out (their path line remains)."""
    out, total = [], 0
    for f in saved:
        path = f.get("path") or ""
        if f.get("error") or not _ready(path) or f["kind"] not in \
                ("image", "pdf", "text"):
            continue
        size = os.path.getsize(path)
        if total + size > TOTAL_MAX_BYTES:
            continue
        label = {"type": "text", "text": f"Attachment: {f['name']}"}
        if f["kind"] == "image":
            mime = _NATIVE_IMAGE.get(os.path.splitext(path)[1].lower())
            if not mime:
                continue
            out += [label, {"type": "image", "source": {
                "type": "base64", "media_type": mime, "data": _b64(path)}}]
        elif f["kind"] == "pdf":
            if size > PDF_MAX_BYTES:
                continue
            out.append({"type": "document", "title": f["name"], "source": {
                "type": "base64", "media_type": "application/pdf",
                "data": _b64(path)}})
        else:
            if size > TEXT_MAX_BYTES:
                continue
            with open(path, "rb") as fh:
                data = fh.read().decode("utf-8", errors="replace")
            out.append({"type": "document", "title": f["name"], "source": {
                "type": "text", "media_type": "text/plain", "data": data}})
        total += size
    return out
