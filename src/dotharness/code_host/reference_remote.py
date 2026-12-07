"""Private to the reference code host: the pure rules that read a git remote URL. No I/O. Only ``reference`` imports this module."""

from urllib.parse import urlparse


def _owner_repo(path: str) -> str | None:
    """Return ``owner/repo`` when ``path`` has exactly two non-empty segments, else ``None``."""
    parts = path.strip("/").removesuffix(".git").split("/")
    if len(parts) == 2 and parts[0] and parts[1]:
        return f"{parts[0]}/{parts[1]}"
    return None


def _is_github_host(host: str | None) -> bool:
    return host is not None and (host == "github.com" or host.endswith(".github.com"))


def _parse_remote_url(remote_url: str) -> str | None:
    """Parse ``owner/repo`` from a git remote URL.

    SSH ``git@host:owner/repo.git`` is accepted for any host. HTTPS and ``ssh://`` URLs are accepted only when the
    parsed host name (userinfo and port excluded) is ``github.com`` or a subdomain of it, so an owner/repo pair is
    never resolved against the wrong host. Both forms require exactly two path segments.
    """
    # The repo name may contain dots (for example org/my.repo), so only a trailing .git suffix is removed.
    if remote_url.startswith("git@"):
        _, sep, path = remote_url.partition(":")
        return _owner_repo(path) if sep else None

    parsed = urlparse(remote_url)
    if parsed.scheme not in {"https", "ssh"} or not _is_github_host(parsed.hostname):
        return None
    return _owner_repo(parsed.path)


def _split_host_and_path(url: str) -> tuple[str, str] | None:
    normalized = url.strip().removesuffix(".git").rstrip("/")
    if normalized.startswith(("https://", "ssh://")):
        authority, sep, path = normalized.split("://", 1)[1].partition("/")
        userinfo, at, hostport = authority.rpartition("@")
        host, colon, port = hostport.rpartition(":")
        if colon and port.isdigit():  # Strip an explicit port: it is not part of the host name.
            authority = f"{userinfo}{at}{host}"
    else:
        authority, sep, path = normalized.partition(":")  # scp-style [user@]host:path
    if not sep or not path:
        return None
    return authority.rpartition("@")[2] or authority, path
