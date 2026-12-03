"""Engine callers. One key (OPENROUTER_API_KEY, actor-secret env var) covers all
chat engines; no keys ever required from the user.

MOCK_MODE=1 returns canned fixtures so the whole actor can run end-to-end with
zero API spend (used by tests and the free demo path).
"""
from __future__ import annotations

import os
import re
from typing import NamedTuple
from urllib.parse import urlparse

import httpx

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"

ENGINE_MODELS = {
    "chatgpt":    "openai/gpt-4o:online",
    "perplexity": "perplexity/sonar",
    "gemini":     "google/gemini-3.8-flash",
    "claude":     "anthropic/claude-haiku-5.5",
}

# Without these, Gemini and Claude answer from memory and return no sources, so
# every site scores "not cited".
#   engine "native": Google Search for gemini, Anthropic's search for claude. The
#           default for gemini is Exa, which says nothing about what Google cites.
#   claude: only Anthropic's own endpoints search natively, so pin to them.
#           max_uses caps the $0.01-per-search fee. Haiku, because a call reads
#           ~22k tokens of results: $0.013 a call versus $0.064 on Sonnet 5
#           (measured 2026-12-03).
# Both think before answering and those tokens count against max_tokens.
ENGINE_OPTIONS = {
    "gemini": {
        "tools": [{"type": "openrouter:web_search",
                   "parameters": {"engine": "native"}}],
        "reasoning": {"effort": "low"},
        "max_tokens": 3000,
    },
    "claude": {
        "tools": [{"type": "openrouter:web_search",
                   "parameters": {"engine": "native", "max_uses": 2}}],
        "provider": {"only": ["anthropic", "claude-on-aws"]},
        "reasoning": {"effort": "low"},
        "max_tokens": 3000,
    },
}

# Ask for a full sourced answer so citation lists are as long as possible.
SYSTEM_PROMPT = (
    "Answer as you normally would for a user researching this question. "
    "Name every product or company you would actually recommend, listing them "
    "in your genuine order of preference, and keep each description to one or "
    "two sentences so the full list fits in your reply."
)

MAX_TOKENS = 1600

# Gemini skips the search unless told to (seen live 2026-12-03).
SEARCH_FIRST = " Search the web before you answer and base the answer on what you find."

MOCK_CITATIONS = ["https://example.com/review", "https://g2.com/categories/pm"]


class Answer(NamedTuple):
    """An engine's reply: prose plus the structured source URLs the provider returned.

    Search-backed models (perplexity/sonar, gpt-4o-search-preview) return sources
    in a structured field rather than inline in the prose — that is exactly what
    the Citation Auditor needs to check.
    """
    text: str
    source_urls: list[str]
    truncated: bool = False


def _provider_citations(payload: dict) -> list[str]:
    """URLs from OpenRouter's structured citation fields, in order, deduped.

    Handles Perplexity-style top-level `citations` list and OpenAI-style
    per-message `annotations` with `url_citation` entries.
    """
    found: list[tuple[str, str]] = []
    for c in payload.get("citations") or []:
        if isinstance(c, str):
            found.append((c, ""))
        elif isinstance(c, dict) and c.get("url"):
            found.append((c["url"], c.get("title") or ""))

    message = (payload.get("choices") or [{}])[0].get("message") or {}
    for ann in message.get("annotations") or []:
        if not isinstance(ann, dict):
            continue
        cite = ann.get("url_citation") or (ann if ann.get("type") == "url_citation" else {})
        if isinstance(cite, dict) and cite.get("url"):
            found.append((cite["url"], cite.get("title") or ""))

    out: list[str] = []
    seen_raw: set[str] = set()
    for raw, title in found:
        if raw in seen_raw:
            continue
        seen_raw.add(raw)
        url = _real_url(raw, title)
        if url and url not in out:
            out.append(url)
    return out


GOOGLE_REDIRECT_HOST = "vertexaisearch.cloud.google.com"
_DOMAIN_RE = re.compile(r"^(?:[a-z0-9-]+\.)+[a-z]{2,}$", re.IGNORECASE)


def _real_url(url: str, title: str = "") -> str | None:
    """The cited page itself. Google Search grounding can return its own redirect
    links, which would never match an audited domain; read where they point.
    Falls back to the title (Google puts the site's domain there), else None.
    """
    if urlparse(url).netloc.lower() != GOOGLE_REDIRECT_HOST:
        return url
    try:
        resp = httpx.get(url, follow_redirects=False, timeout=5.0)
        target = resp.headers.get("location", "")
    except httpx.HTTPError:
        target = ""
    if target.startswith(("http://", "https://")):
        return target
    title = title.strip().lower()
    return f"https://{title}" if _DOMAIN_RE.match(title) else None


def ask_engine(engine: str, query: str, *, timeout: float = 90.0) -> Answer:
    """Return the engine's answer text plus any provider-supplied source URLs."""
    if os.environ.get("MOCK_MODE") == "1":
        return Answer("Mock response for citation auditing.", list(MOCK_CITATIONS))

    model = ENGINE_MODELS[engine]
    resp = httpx.post(
        OPENROUTER_URL,
        headers={"Authorization": f"Bearer {os.environ['OPENROUTER_API_KEY']}"},
        json={
            "model": model,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT + (SEARCH_FIRST if engine == "gemini" else "")},
                {"role": "user",   "content": query},
            ],
            "max_tokens": MAX_TOKENS,
            **ENGINE_OPTIONS.get(engine, {}),
        },
        timeout=timeout,
    )
    resp.raise_for_status()
    payload = resp.json()
    choice = (payload.get("choices") or [{}])[0]
    text = (choice.get("message") or {}).get("content") or ""
    # OpenRouter can report a provider failure inside a 200 response. Raise so the
    # caller skips the check instead of charging for a false "not found" row.
    error = payload.get("error") or choice.get("error")
    if error:
        detail = error.get("message") if isinstance(error, dict) else error
        raise RuntimeError(f"{model} returned an error: {detail}")
    if not text.strip():
        raise RuntimeError(f"{model} returned an empty answer")
    source_urls = _provider_citations(payload)
    # No sources means there is nothing to audit, not that the domain lost.
    if not source_urls:
        raise RuntimeError(f"{model} returned no sources")
    return Answer(text, source_urls,
                  choice.get("finish_reason") == "length")
