"""Resolve and fetch documentation: external rule issue URLs and vibe-types knowledge files (git/working tree/HTTP)."""

import asyncio
import ipaddress
import logging
import os
import re
import socket
from pathlib import Path
from urllib.parse import urlparse

import httpx

from dotharness.lock import acquire_lock, working_dir_lock_key
from dotharness.subprocess_runner import RunResult, run

logger = logging.getLogger(__name__)

_URL_PATTERN = re.compile(r"https?://\S+")
_TRAILING_PUNCTUATION = frozenset(".,);:'\"")
_MAX_DOC_BYTES = 50_000
_MAX_REDIRECTS = 5

_LOOPBACK_HOSTNAMES = frozenset({"localhost", "localhost.localdomain"})


def _is_blocked_address(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True for any non-public address (private, loopback, link-local, reserved, ...)."""
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return (
        addr.is_private
        or addr.is_loopback
        or addr.is_link_local
        or addr.is_reserved
        or addr.is_unspecified
        or addr.is_multicast
        or not addr.is_global
    )


def _is_safe_url(url: str) -> bool:
    """Return False unless every address the URL's host resolves to is public.

    The host is resolved via the OS resolver (so non-dotted IP spellings and DNS names pointing
    at private ranges are caught). Unresolvable hosts fail closed.
    """
    try:
        host = urlparse(url).hostname or ""
    except ValueError:
        return False
    if not host or host.lower().rstrip(".") in _LOOPBACK_HOSTNAMES:
        return False
    try:
        infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except (OSError, UnicodeError):
        return False
    if not infos:
        return False
    try:
        return not any(_is_blocked_address(ipaddress.ip_address(str(info[4][0]).split("%")[0])) for info in infos)
    except ValueError:
        return False


_BLOB_PREFIX = "https://github.com/jpablo/vibe-types/blob/main/"
_RAW_PREFIXES = (
    "https://raw.githubusercontent.com/jpablo/vibe-types/refs/heads/main/",
    "https://raw.githubusercontent.com/jpablo/vibe-types/main/",
)
# The single shared pattern for SHA-pinned vibe-types raw URLs (used by vibe_heal, address_comments, focused_review).
_SHA_PINNED_RAW_RE = re.compile(r"^https://raw\.githubusercontent\.com/jpablo/vibe-types/([0-9a-fA-F]{7,40})/(.+)$")


def parse_pinned_vibe_types_url(url: str) -> tuple[str, str] | None:
    """Return (sha, path) for a SHA-pinned vibe-types raw URL, or None if url is not one."""
    m = _SHA_PINNED_RAW_RE.match(url)
    return (m.group(1), m.group(2)) if m else None


_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,40}$")
_TIMEOUT_GIT_SHOW = 30


def _extract_rel_path(url: str) -> str | None:
    """Strip a vibe-types GitHub main-branch prefix from url, returning the relative path portion or None."""
    if url.startswith(_BLOB_PREFIX):
        return url[len(_BLOB_PREFIX) :]
    for prefix in _RAW_PREFIXES:
        if url.startswith(prefix):
            return url[len(prefix) :]
    return None


def _clean_rel_path(rel: str) -> str | None:
    """Strip ?query and #fragment from rel; return None for empty, absolute or '..' paths."""
    rel = rel.split("?")[0].split("#")[0]
    if not rel:
        return None
    rel_path = Path(rel)
    if rel_path.is_absolute() or ".." in rel_path.parts or "\x00" in rel:
        return None
    return rel


def default_vibe_types_checkout() -> Path | None:
    """Return <repo>/vendor/vibe-types, found by walking up from this file to the first dir containing .git."""
    for parent in Path(__file__).resolve().parents:
        if (parent / ".git").exists():
            return (parent / "vendor" / "vibe-types").resolve()
    return None


def _resolve_candidate(rel_path: Path, repo_path: Path | None = None) -> Path | None:
    """Resolve rel_path against the vibe-types checkout, or None if not safe."""
    root = repo_path.resolve() if repo_path is not None else default_vibe_types_checkout()
    if root is None:
        return None
    candidate = (root / rel_path).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        return None
    return candidate


def _vibe_types_local_path(url: str, repo_path: Path | None = None) -> Path | None:
    """Map a vibe-types main-branch GitHub URL to its local checkout path, or None if not such a URL."""
    rel = _extract_rel_path(url)
    if rel is None:
        return None
    clean = _clean_rel_path(rel)
    if clean is None:
        return None
    return _resolve_candidate(Path(clean), repo_path)


def extract_urls(text: str) -> list[str]:
    """Extract all HTTP/HTTPS URLs from a string, stripping trailing punctuation."""
    return [url.rstrip("".join(_TRAILING_PUNCTUATION)) for url in _URL_PATTERN.findall(text)]


async def _stream_capped(url: str, client: httpx.AsyncClient) -> str | None:
    """Fetch up to _MAX_DOC_BYTES from url, following redirects manually and re-validating each hop.

    The client must be created with follow_redirects=False so every Location is SSRF-checked.
    """
    current = url
    try:
        for _ in range(_MAX_REDIRECTS + 1):
            if not _is_safe_url(current):
                logger.debug("Blocked SSRF-risk URL: %s", current)
                return None
            logger.debug("Fetching external rule doc from %s", current)
            async with client.stream("GET", current) as response:
                if response.is_redirect:
                    location = response.headers.get("location")
                    if not location:
                        return None
                    current = str(httpx.URL(current).join(location))
                    continue
                response.raise_for_status()
                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes():
                    chunks.append(chunk)
                    total += len(chunk)
                    if total >= _MAX_DOC_BYTES:
                        break
                return b"".join(chunks)[:_MAX_DOC_BYTES].decode("utf-8", errors="replace")
        logger.debug("Too many redirects fetching %s", url)
    except Exception as e:
        logger.debug("Failed to fetch %s: %s", current, e)
    return None


async def _http_fetch(url: str) -> str | None:
    """Fetch url over HTTP (blob URLs converted to raw), SSRF-guarded and size-capped; None on any failure."""
    fetch_url = url
    if fetch_url.startswith(_BLOB_PREFIX):
        fetch_url = _RAW_PREFIXES[0] + fetch_url[len(_BLOB_PREFIX) :]

    if not _is_safe_url(fetch_url):
        logger.debug("Blocked SSRF-risk URL: %s", fetch_url)
        return None

    async with httpx.AsyncClient(timeout=30.0, follow_redirects=False) as client:
        return await _stream_capped(fetch_url, client)


def _read_working_tree(url: str, repo_path: Path | None) -> str | None:
    """Read a main-branch vibe-types URL from the checkout's working tree, or None."""
    local = _vibe_types_local_path(url, repo_path)
    if local is None:
        return None
    if not local.exists():
        logger.debug("Local vibe-types path not found: %s (submodule not initialized?)", local)
        return None
    logger.debug("Reading vibe-types doc locally from %s", local)
    try:
        return local.read_bytes()[:_MAX_DOC_BYTES].decode("utf-8", errors="replace")
    except OSError as e:
        logger.debug("Failed to read local vibe-types file %s: %s", local, e)
        return None


def _git_checkout_root(repo_path: Path | None) -> Path | None:
    """Return the checkout root only if it is itself a git checkout (has its own .git), else None.

    The .git check keeps an uninitialised (empty) submodule directory from making git operate on the parent repo.
    """
    root = repo_path.resolve() if repo_path is not None else default_vibe_types_checkout()
    if root is None or not (root / ".git").exists():
        return None
    return root


async def _acquire_cancel_safe(lock) -> None:
    """Enter lock in a worker thread; if cancelled mid-wait, release it once the thread acquires it."""
    task = asyncio.ensure_future(asyncio.to_thread(lock.__enter__))
    try:
        await asyncio.shield(task)
    except asyncio.CancelledError:

        def _release(t: asyncio.Future) -> None:
            if not t.cancelled() and t.exception() is None:
                lock.__exit__(None, None, None)

        task.add_done_callback(_release)
        raise


_TIMEOUT_GIT_FETCH = 60


async def _git(args: list[str], root: Path, env: dict, timeout: int) -> RunResult:
    return await run(["git", *args], cwd=str(root), env=env, timeout=timeout)


async def _git_show_attempts(
    root: Path, rel_path: str, attempts: list[tuple[str | None, str]], env: dict | None
) -> str | None:
    """Under the shared vibe-types lock, try each (fetch_ref, show_ref) pair with git fetch/show in root."""
    git_env = env if env is not None else {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    lock = acquire_lock(working_dir_lock_key("vibe-types", root), blocking=True)
    # Block in a worker thread so the event loop stays free for same-loop holders to release.
    acquired = False
    try:
        await _acquire_cancel_safe(lock)
        acquired = True
        for fetch_ref, show_ref in attempts:
            if fetch_ref:
                await _git(["fetch", "origin", fetch_ref], root, git_env, _TIMEOUT_GIT_FETCH)
            result = await _git(["show", f"{show_ref}:{rel_path}"], root, git_env, _TIMEOUT_GIT_SHOW)
            if result.returncode == 0 and not result.timed_out:
                return result.stdout.encode()[:_MAX_DOC_BYTES].decode("utf-8", errors="replace")
    except Exception as e:
        logger.debug("git access to vibe-types checkout %s failed: %s", root, e)
    finally:
        if acquired:
            lock.__exit__(None, None, None)
    return None


async def _git_show_checked(
    repo_path: Path | None, rel: str, sha: str | None, attempts_kind: str, env: dict | None
) -> str | None:
    """Validate rel (and sha, when given) then run the named git attempts; None when invalid or unavailable."""
    clean = _clean_rel_path(rel)
    if clean is None or not clean.endswith(".md"):
        return None
    if sha is not None and not _SHA_RE.match(sha):
        return None
    root = _git_checkout_root(repo_path)
    if root is None:
        return None
    if attempts_kind == "pinned" and sha is not None:
        attempts: list[tuple[str | None, str]] = [(None, sha), (sha, sha)]
    else:
        attempts = [(None, "origin/main")]
    return await _git_show_attempts(root, clean, attempts, env)


async def _fetch_main_form(url: str, repo_path: Path | None, env: dict | None) -> str | None:
    """Resolve a main-branch URL: working-tree read, then git show origin/main, then HTTP."""
    rel = _extract_rel_path(url)
    if rel is not None and _clean_rel_path(rel) is None:
        return None
    content = await asyncio.to_thread(_read_working_tree, url, repo_path)
    if content is not None:
        return content
    if rel is not None:
        content = await _git_show_checked(repo_path, rel, None, "main", env)
        if content is not None:
            return content
    return await _http_fetch(url)


async def _fetch_vibe_types_url(url: str, repo_path: Path | None = None, env: dict | None = None) -> str | None:
    """Resolve one vibe-types URL per the G3 order (pinned: git show, fetch+show, HTTP, then main form)."""
    pinned = parse_pinned_vibe_types_url(url)
    if pinned is None:
        return await _fetch_main_form(url, repo_path, env)
    sha, rel = pinned
    if _clean_rel_path(rel) is None:
        return None
    content = await _git_show_checked(repo_path, rel, sha, "pinned", env)
    if content is None:
        content = await _http_fetch(url)
    if content is None:
        content = await _fetch_main_form(_RAW_PREFIXES[1] + rel, repo_path, env)
    return content


async def _fetch_one(url: str) -> str | None:
    """Fetch a single URL: vibe-types URLs via the local-first resolver, anything else over HTTP."""
    if is_vibe_types_doc_url(url):
        return await _fetch_vibe_types_url(url)
    return await _http_fetch(url)


async def fetch_url_content(url: str) -> str | None:
    """Fetch the text content of a URL, returning None on any error or SSRF-blocked host.

    SHA-pinned vibe-types raw URLs try the local checkout (git) first, then HTTP, then the "main" form.
    """
    return await _fetch_one(url)


async def resolve_vibe_types_doc(text: str, *, repo_path: Path | None = None, env: dict | None = None) -> str | None:
    """Return the content of the first vibe-types knowledge-file URL in text, or None.

    repo_path=None means the default checkout <repo>/vendor/vibe-types. Never raises; failures are
    logged at debug level and the caller logs the warning.
    """
    urls = list(dict.fromkeys(u for u in extract_urls(text) if is_vibe_types_doc_url(u)))
    if not urls:
        return None
    try:
        return await _fetch_vibe_types_url(urls[0], repo_path, env)
    except Exception as e:
        logger.debug("Failed to resolve vibe-types doc %s: %s", urls[0], e)
        return None


async def _fetch_docs_for_urls(urls: list[str]) -> list[str]:
    """Fetch each url's content, collecting non-None results in order."""
    docs = []
    for url in urls:
        content = await fetch_url_content(url)
        if content is not None:
            docs.append(content)
    return docs


async def fetch_external_rule_docs(message: str, *, exclude_vibe_types: bool = False) -> list[str]:
    """Extract URLs from an issue message and return fetched content for each.

    When exclude_vibe_types is True, vibe-types knowledge-file URLs are skipped, since the
    caller already fetched them separately via fetch_vibe_types_knowledge_docs.
    """
    urls = extract_urls(message)
    if exclude_vibe_types:
        urls = [u for u in urls if not is_vibe_types_doc_url(u)]
    return await _fetch_docs_for_urls(urls)


def is_vibe_types_doc_url(url: str) -> bool:
    """Return True if url points at a vibe-types knowledge file (blob/main/SHA-pinned raw form)."""
    return _extract_rel_path(url) is not None or parse_pinned_vibe_types_url(url) is not None


async def fetch_vibe_types_knowledge_docs(message: str) -> list[str]:
    """Extract vibe-types knowledge-file URLs from an issue message and return fetched content for each."""
    urls = list(dict.fromkeys(u for u in extract_urls(message) if is_vibe_types_doc_url(u)))
    return await _fetch_docs_for_urls(urls)
