"""Markdown -> HTML -> PDF, using headless Google Chrome (own user-data-dir).

No new Python dependencies: a small Markdown converter (headings, lists,
tables, code, links, emphasis) plus Chrome's --print-to-pdf. Uses the
`markdown` package instead when it happens to be installed.
"""

from __future__ import annotations

import html
import os
import re
import shutil
import subprocess
import tempfile

_CHROME_CANDIDATES = (
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
    "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
)

_CSS = """
body{font:15px/1.55 -apple-system,Helvetica,Arial,sans-serif;max-width:760px;margin:36px auto;color:#1d1d1f;padding:0 16px}
h1{font-size:26px;border-bottom:2px solid #ddd;padding-bottom:6px}h2{font-size:20px;margin-top:28px}h3{font-size:16px}
code{background:#f3f3f3;padding:1px 4px;border-radius:3px;font-size:13px}pre{background:#f6f6f6;padding:10px;overflow:auto}
table{border-collapse:collapse;margin:12px 0}td,th{border:1px solid #ccc;padding:5px 8px;text-align:left;vertical-align:top}
blockquote{border-left:3px solid #ccc;margin-left:0;padding-left:12px;color:#555}a{color:#0a58ca}
"""


def chrome_binary() -> str | None:
    for c in _CHROME_CANDIDATES:
        if os.path.exists(c):
            return c
    return shutil.which("google-chrome") or shutil.which("chromium")


def _inline(t: str) -> str:
    t = html.escape(t, quote=False)
    t = re.sub(r"`([^`]+)`", r"<code>\1</code>", t)
    t = re.sub(r"!\[([^\]]*)\]\(([^)\s]+)\)", r'<img alt="\1" src="\2" style="max-width:100%">', t)
    t = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", r'<a href="\2">\1</a>', t)
    t = re.sub(r"(?<![\"'>=])(https?://[^\s<)]+)", r'<a href="\1">\1</a>', t)
    t = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", t)
    t = re.sub(r"(?<![*\w])\*([^*\n]+)\*(?![*\w])", r"<em>\1</em>", t)
    return t


def md_to_html(md: str, title: str = "") -> str:
    try:
        import markdown  # type: ignore
        body = markdown.markdown(md, extensions=["tables", "fenced_code"])
    except Exception:
        body = _simple_md(md)
    return (f"<!doctype html><html><head><meta charset='utf-8'><title>{html.escape(title)}</title>"
            f"<style>{_CSS}</style></head><body>{body}</body></html>")


def _simple_md(md: str) -> str:
    out, lines, i = [], md.splitlines(), 0
    list_stack: list[str] = []

    def close_lists():
        while list_stack:
            out.append(f"</{list_stack.pop()}>")

    while i < len(lines):
        line = lines[i]
        if line.strip().startswith("```"):
            close_lists()
            j = i + 1
            buf = []
            while j < len(lines) and not lines[j].strip().startswith("```"):
                buf.append(lines[j])
                j += 1
            out.append("<pre><code>" + html.escape("\n".join(buf)) + "</code></pre>")
            i = j + 1
            continue
        if "|" in line and i + 1 < len(lines) and re.match(r"^\s*\|?\s*:?-{2,}", lines[i + 1]):
            close_lists()
            def cells(s):
                return [c.strip() for c in s.strip().strip("|").split("|")]
            rows = ["<tr>" + "".join(f"<th>{_inline(c)}</th>" for c in cells(line)) + "</tr>"]
            i += 2
            while i < len(lines) and "|" in lines[i] and lines[i].strip():
                rows.append("<tr>" + "".join(f"<td>{_inline(c)}</td>" for c in cells(lines[i])) + "</tr>")
                i += 1
            out.append("<table>" + "".join(rows) + "</table>")
            continue
        m = re.match(r"^(#{1,6})\s+(.*)", line)
        if m:
            close_lists()
            n = len(m.group(1))
            out.append(f"<h{n}>{_inline(m.group(2))}</h{n}>")
        elif re.match(r"^\s*([-*+]|\d+[.)])\s+", line):
            tag = "ol" if re.match(r"^\s*\d", line) else "ul"
            if not list_stack or list_stack[-1] != tag:
                close_lists()
                out.append(f"<{tag}>")
                list_stack.append(tag)
            out.append("<li>" + _inline(re.sub(r"^\s*([-*+]|\d+[.)])\s+", "", line)) + "</li>")
        elif line.startswith(">"):
            close_lists()
            out.append("<blockquote>" + _inline(line.lstrip("> ")) + "</blockquote>")
        elif re.match(r"^\s*(---|\*\*\*)\s*$", line):
            close_lists()
            out.append("<hr>")
        elif line.strip():
            close_lists()
            out.append("<p>" + _inline(line) + "</p>")
        else:
            close_lists()
        i += 1
    close_lists()
    return "\n".join(out)


def html_to_pdf(html_path: str, pdf_path: str, timeout: float = 90) -> str:
    """Headless Chrome through Playwright (reliable); the bare Chrome CLI's
    --print-to-pdf (which can hang) only as a fallback."""
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            kw = {"headless": True}
            if os.path.exists("/Applications/Google Chrome.app"):
                kw["channel"] = "chrome"
            b = p.chromium.launch(**kw)
            try:
                page = b.new_page()
                page.goto("file://" + os.path.abspath(html_path), timeout=timeout * 1000)
                page.pdf(path=pdf_path, format="Letter", print_background=True,
                         margin={"top": "0.6in", "bottom": "0.6in", "left": "0.6in", "right": "0.6in"})
            finally:
                b.close()
        if os.path.exists(pdf_path) and os.path.getsize(pdf_path) > 0:
            return pdf_path
    except Exception:
        pass
    return _cli_pdf(html_path, pdf_path, timeout)


def _cli_pdf(html_path: str, pdf_path: str, timeout: float = 90) -> str:
    chrome = chrome_binary()
    if not chrome:
        raise RuntimeError("No Chrome/Chromium found for PDF rendering")
    with tempfile.TemporaryDirectory(prefix="donna-pdf-") as prof:
        cmd = [chrome, "--headless=new", "--disable-gpu", "--no-first-run",
               "--no-default-browser-check", f"--user-data-dir={prof}",
               "--no-pdf-header-footer", f"--print-to-pdf={pdf_path}",
               "file://" + os.path.abspath(html_path)]
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=timeout, check=False)
    if not os.path.exists(pdf_path) or os.path.getsize(pdf_path) == 0:
        raise RuntimeError("Chrome did not produce a PDF")
    return pdf_path


def markdown_file_to_pdf(md_path: str, pdf_path: str | None = None) -> str:
    with open(md_path, encoding="utf-8") as f:
        md = f.read()
    base = os.path.splitext(md_path)[0]
    html_path = base + ".html"
    pdf_path = pdf_path or base + ".pdf"
    title = next((l.lstrip("# ").strip() for l in md.splitlines() if l.startswith("#")), "")
    with open(html_path, "w", encoding="utf-8") as f:
        f.write(md_to_html(md, title))
    return html_to_pdf(html_path, pdf_path)
