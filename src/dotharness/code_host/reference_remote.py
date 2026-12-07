"""Private to the reference code host: the pure rules that read a git remote URL. No I/O. Only ``reference`` imports this module."""

import re
from urllib.parse import urlparse


def _parse_remote_url(remote_url: str) -> str | None:
    """Parse ``owner/repo`` from a git remote URL.

    SSH ``git@host:owner/repo.git`` is accepted for any host. HTTPS is accepted only when the host part contains
    ``github``, so an owner/repo pair is never resolved against the wrong host.
    """
    # The repo name may contain dots (for example org/my.repo), so only a trailing .git suffix is removed.
    if remote_url.startswith("git@"):
        match = re.search(r":([^/]+)/(.+?)(?:\.git)?$", remote_url)
        if match:
            return f"{match.group(1)}/{match.group(2)}"
        return None

    parsed = urlparse(remote_url)
    if "github" not in parsed.netloc:
        return None
    path = parsed.path.strip("/").removesuffix(".git")
    parts = path.split("/")
    if len(parts) == 2 and parts[0] and parts[1]:
        return f"{parts[0]}/{parts[1]}"
    return None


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
