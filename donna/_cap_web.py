"""Quick web search and page fetch for the chat brain (no API keys).

search(): DuckDuckGo's HTML endpoint, parsed; falls back to a one-shot
Claude Code WebSearch call (Max plan) when DDG fails or rate-limits.
fetch(): requests + a small HTML-to-text pass (title, main text, links).
"""

from __future__ import annotations

import html as _html
import re
import urllib.parse

import requests

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/140.0 Safari/537.36")


def _clean(s: str) -> str:
    s = re.sub(r"<[^>]+>", "", s or "")
    return " ".join(_html.unescape(s).split())


def parse_ddg(html: str, limit: int = 8) -> list[dict]:
    out = []
    blocks = re.split(r'<div class="result results_links', html)[1:]
    for b in blocks:
        m = re.search(r'class="result__a"[^>]*href="([^"]+)"[^>]*>(.*?)</a>', b, re.S)
        if not m:
            continue
        url = _html.unescape(m.group(1))
        if "duckduckgo.com/l/?" in url:
            q = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            url = q.get("uddg", [url])[0]
        if url.startswith("//"):
            url = "https:" + url
        if "duckduckgo.com/y.js" in url or "ad_domain" in url:
            continue
        sn = re.search(r'class="result__snippet"[^>]*>(.*?)</(a|div)>', b, re.S)
        out.append({"title": _clean(m.group(2)), "url": url, "snippet": _clean(sn.group(1)) if sn else ""})
        if len(out) >= limit:
            break
    return out


def ddg_search(query: str, limit: int = 8, timeout: float = 15) -> list[dict]:
    r = requests.post("https://html.duckduckgo.com/html/", data={"q": query, "kl": "us-en"},
                      headers={"User-Agent": UA}, timeout=timeout)
    r.raise_for_status()
    return parse_ddg(r.text, limit)


def claude_search(query: str, timeout: float = 120) -> str:
    """Fallback: one Claude Code turn with only WebSearch enabled."""
    import json
    import os
    import subprocess
    from . import claude_auth
    base = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}

    def call(ov):       # the plan, or the API key while the plan's limit is hit
        on_key = ov.get("DONNA_CLAUDE_MODE") == claude_auth.API
        cmd = ["claude", "-p", "--model", "claude-sonnet-5-5", "--allowedTools", "WebSearch",
               "--tools", "WebSearch", "--permission-mode", "dontAsk",
               "--output-format", "json" if on_key else "text", *claude_auth.cli_args(ov),
               f"Web search: {query}\nReply with the top results as lines 'title - url - one-line summary'. No preamble."]
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                           env=claude_auth.apply_env(base, ov))
        if not on_key:
            return p.stdout.strip(), p.stdout.strip(), None, p.stderr if p.returncode else ""
        try:
            r = json.loads(p.stdout or "{}")
        except ValueError:
            r = {}
        text = str(r.get("result") or "").strip()
        return text, text, r.get("total_cost_usd"), text if r.get("is_error") else ""
    try:
        from . import engine
        if engine.current() == engine.CODEX:    # Claude is out: don't wait on a refusal
            return ""
    except Exception:
        pass
    out = claude_auth.run_with_fallback(call, priority=claude_auth.PERSON, source="web search")
    return "" if claude_auth.is_limit(out) else out


def search(query: str, limit: int = 6) -> str:
    try:
        res = ddg_search(query, limit)
    except Exception:
        res = []
    if res:
        return "\n".join(f"{i}. {r['title']} - {r['url']}" + (f"\n   {r['snippet'][:220]}" if r['snippet'] else "")
                         for i, r in enumerate(res, 1))
    try:
        txt = claude_search(query)
        if txt:
            return txt
    except Exception as e:
        return f"Search failed: {e}"
    return "No results."


def html_to_text(html: str, base_url: str = "", max_links: int = 25) -> tuple[str, str, list]:
    title = _clean((re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I) or [None, ""])[1])
    body = re.sub(r"(?is)<(script|style|noscript|svg|nav|footer|header|form|iframe)[^>]*>.*?</\1>", " ", html)
    links = []
    for m in re.finditer(r'(?is)<a[^>]+href=["\']([^"\'#][^"\']*)["\'][^>]*>(.*?)</a>', body):
        t = _clean(m.group(2))
        if t and len(t) > 2:
            links.append((t[:80], urllib.parse.urljoin(base_url, _html.unescape(m.group(1)))))
        if len(links) >= max_links:
            break
    body = re.sub(r"(?i)<br\s*/?>|</(p|div|li|h[1-6]|tr|section|article)>", "\n", body)
    body = re.sub(r"(?i)<li[^>]*>", "\n• ", body)
    text = _html.unescape(re.sub(r"<[^>]+>", " ", body))
    lines = [" ".join(l.split()) for l in text.splitlines()]
    text = "\n".join(l for l in lines if l and l not in ("•", "|", "-"))
    return title, text, links


def fetch(url: str, max_chars: int = 6000, timeout: float = 20) -> str:
    if not re.match(r"^https?://", url):
        url = "https://" + url
    r = requests.get(url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"},
                     timeout=timeout, allow_redirects=True)
    ctype = r.headers.get("content-type", "")
    if "html" not in ctype and "xml" not in ctype:
        body = r.text if "text" in ctype or "json" in ctype else f"[{ctype or 'binary'} content, {len(r.content)} bytes]"
        return f"{r.url} ({r.status_code})\n{body[:max_chars]}"
    title, text, links = html_to_text(r.text, r.url)
    out = f"{title}\n{r.url} ({r.status_code})\n\n{text}"
    if len(out) > max_chars:
        out = out[: max_chars - 1] + "…"
    if links:
        out += "\n\nLinks:\n" + "\n".join(f"- {t}: {u}" for t, u in links[:15])
    return out
