"""Tests for external_docs URL extraction and fetching."""

import os
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest
import respx

from dotharness.subprocess_runner import RunResult
from dotharness.vibe_heal.ai_tools.external_docs import (
    _MAX_DOC_BYTES,
    _is_safe_url,
    _vibe_types_local_path,
    extract_urls,
    fetch_external_rule_docs,
    fetch_url_content,
    fetch_vibe_types_knowledge_docs,
    is_vibe_types_doc_url,
    resolve_vibe_types_doc,
)


@pytest.fixture(autouse=True)
def _fake_public_dns():
    """Resolve non-literal hostnames to a public address so tests don't need network DNS."""
    import socket

    real = socket.getaddrinfo

    def fake(host, *args, **kwargs):
        return real(host, *args, **kwargs) if _is_literal(host) else [(2, 1, 6, "", ("93.184.216.34", 0))]

    def _is_literal(host: str) -> bool:
        import ipaddress

        try:
            ipaddress.ip_address(host)
        except ValueError:
            return host.isdigit() or host.startswith("0x") or host in {"localhost"}
        return True

    with patch("socket.getaddrinfo", fake):
        yield


class TestIsSafeUrl:
    def test_localhost_blocked(self) -> None:
        assert not _is_safe_url("http://localhost/evil")

    def test_loopback_ip_blocked(self) -> None:
        assert not _is_safe_url("http://127.0.0.1/evil")

    def test_ipv6_loopback_blocked(self) -> None:
        assert not _is_safe_url("http://[::1]/evil")

    def test_private_class_a_blocked(self) -> None:
        assert not _is_safe_url("http://10.0.0.1/evil")

    def test_private_class_b_blocked(self) -> None:
        assert not _is_safe_url("http://172.16.0.1/evil")

    def test_private_class_c_blocked(self) -> None:
        assert not _is_safe_url("http://192.168.1.1/evil")

    def test_other_loopback_blocked(self) -> None:
        assert not _is_safe_url("http://127.0.0.2/")

    def test_ipv4_mapped_loopback_blocked(self) -> None:
        assert not _is_safe_url("http://[::ffff:127.0.0.1]/")

    def test_ipv4_mapped_private_blocked(self) -> None:
        assert not _is_safe_url("http://[::ffff:10.0.0.1]/")

    def test_unspecified_and_cgnat_blocked(self) -> None:
        assert not _is_safe_url("http://0.0.0.0/")
        assert not _is_safe_url("http://100.64.0.1/")

    @pytest.mark.parametrize(
        "url",
        [
            "http://169.254.169.254/latest/meta-data/",
            "http://[fe80::1]/",
            "http://[fd00::1]/",
        ],
    )
    def test_link_local_and_unique_local_blocked(self, url: str) -> None:
        assert not _is_safe_url(url)

    def test_decimal_ip_blocked(self) -> None:
        assert not _is_safe_url("http://2130706433/")

    def test_dns_name_resolving_to_private_blocked(self) -> None:
        with patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", 0))]):
            assert not _is_safe_url("http://127.0.0.1.nip.io/")

    def test_unresolvable_host_blocked(self) -> None:
        with patch("socket.getaddrinfo", side_effect=OSError):
            assert not _is_safe_url("http://nonexistent.invalid/")

    def test_public_hostname_allowed(self) -> None:
        assert _is_safe_url("https://next.sonarqube.com/sonarqube/coding_rules")

    def test_public_ip_allowed(self) -> None:
        assert _is_safe_url("https://1.1.1.1/doc")


class TestExtractUrls:
    def test_single_url(self) -> None:
        urls = extract_urls("See https://example.com/rule for details.")
        assert urls == ["https://example.com/rule"]

    def test_multiple_urls(self) -> None:
        urls = extract_urls("See https://example.com/a and https://example.com/b.")
        assert urls == ["https://example.com/a", "https://example.com/b"]

    def test_no_urls(self) -> None:
        assert extract_urls("No links here at all.") == []

    def test_http_and_https(self) -> None:
        urls = extract_urls("http://old.example.com and https://new.example.com")
        assert len(urls) == 2

    def test_empty_string(self) -> None:
        assert extract_urls("") == []


class TestVibeTypesLocalPath:
    def test_raw_refs_heads_url(self) -> None:
        url = "https://raw.githubusercontent.com/jpablo/vibe-types/refs/heads/main/plugin/skills/typescript/catalog/T01-algebraic-data-types.md"
        result = _vibe_types_local_path(url)
        assert result is not None
        assert result.as_posix().endswith(
            "vendor/vibe-types/plugin/skills/typescript/catalog/T01-algebraic-data-types.md"
        )

    def test_raw_main_url(self) -> None:
        url = "https://raw.githubusercontent.com/jpablo/vibe-types/main/plugin/skills/typescript/catalog/T01-algebraic-data-types.md"
        result = _vibe_types_local_path(url)
        assert result is not None
        assert str(result).endswith("plugin/skills/typescript/catalog/T01-algebraic-data-types.md")

    def test_blob_url(self) -> None:
        url = "https://github.com/jpablo/vibe-types/blob/main/plugin/skills/typescript/catalog/T01-algebraic-data-types.md"
        result = _vibe_types_local_path(url)
        assert result is not None
        assert str(result).endswith("plugin/skills/typescript/catalog/T01-algebraic-data-types.md")

    def test_non_vibe_types_url_returns_none(self) -> None:
        assert _vibe_types_local_path("https://example.com/doc.md") is None

    def test_other_github_repo_returns_none(self) -> None:
        assert _vibe_types_local_path("https://github.com/someother/repo/blob/main/file.md") is None

    def test_path_traversal_returns_none(self) -> None:
        url = "https://raw.githubusercontent.com/jpablo/vibe-types/refs/heads/main/../../etc/passwd"
        assert _vibe_types_local_path(url) is None

    def test_url_with_query_string_strips_query(self) -> None:
        url = "https://raw.githubusercontent.com/jpablo/vibe-types/refs/heads/main/plugin/file.md?token=secret"
        result = _vibe_types_local_path(url)
        assert result is not None
        assert result.as_posix().endswith("vendor/vibe-types/plugin/file.md")


class TestFetchUrlContent:
    @pytest.mark.asyncio
    @respx.mock
    async def test_successful_fetch(self) -> None:
        respx.get("https://example.com/doc.md").mock(return_value=httpx.Response(200, text="# Rule\nDo not do X."))
        content = await fetch_url_content("https://example.com/doc.md")
        assert content == "# Rule\nDo not do X."

    @pytest.mark.asyncio
    @respx.mock
    async def test_404_returns_none(self) -> None:
        respx.get("https://example.com/missing.md").mock(return_value=httpx.Response(404))
        content = await fetch_url_content("https://example.com/missing.md")
        assert content is None

    @pytest.mark.asyncio
    @respx.mock
    async def test_network_error_returns_none(self) -> None:
        respx.get("https://example.com/error.md").mock(side_effect=httpx.ConnectError("refused"))
        content = await fetch_url_content("https://example.com/error.md")
        assert content is None

    @pytest.mark.asyncio
    @respx.mock
    async def test_redirect_to_internal_address_blocked(self) -> None:
        respx.get("https://attacker.example/r").mock(
            return_value=httpx.Response(302, headers={"Location": "http://169.254.169.254/latest/meta-data/"})
        )
        internal = respx.get("http://169.254.169.254/latest/meta-data/").mock(
            return_value=httpx.Response(200, text="secret")
        )
        content = await fetch_url_content("https://attacker.example/r")
        assert content is None
        assert not internal.called

    @pytest.mark.asyncio
    @respx.mock
    async def test_safe_redirect_followed(self) -> None:
        respx.get("https://example.com/a").mock(return_value=httpx.Response(302, headers={"Location": "/b"}))
        respx.get("https://example.com/b").mock(return_value=httpx.Response(200, text="ok"))
        assert await fetch_url_content("https://example.com/a") == "ok"

    @pytest.mark.asyncio
    @respx.mock
    async def test_redirect_loop_returns_none(self) -> None:
        respx.get("https://example.com/loop").mock(return_value=httpx.Response(302, headers={"Location": "/loop"}))
        assert await fetch_url_content("https://example.com/loop") is None

    @pytest.mark.asyncio
    @respx.mock
    async def test_ssrf_localhost_returns_none(self) -> None:
        route = respx.route().mock(return_value=httpx.Response(200, text="secret"))
        content = await fetch_url_content("http://localhost/secret")
        assert content is None
        assert not route.called

    @pytest.mark.asyncio
    @respx.mock
    async def test_ssrf_private_ip_returns_none(self) -> None:
        route = respx.route().mock(return_value=httpx.Response(200, text="secret"))
        content = await fetch_url_content("http://192.168.1.1/secret")
        assert content is None
        assert not route.called

    @pytest.mark.asyncio
    @respx.mock
    async def test_large_response_is_truncated(self) -> None:
        large_content = "x" * (_MAX_DOC_BYTES + 1000)
        respx.get("https://example.com/large.md").mock(return_value=httpx.Response(200, text=large_content))
        content = await fetch_url_content("https://example.com/large.md")
        assert content is not None
        assert len(content.encode("utf-8")) <= _MAX_DOC_BYTES

    @pytest.mark.asyncio
    async def test_vibe_types_url_reads_locally_when_file_exists(self, tmp_path: Path) -> None:
        local_file = tmp_path / "T01.md"
        local_file.write_text("# T01 local content")

        url = "https://raw.githubusercontent.com/jpablo/vibe-types/refs/heads/main/plugin/skills/typescript/catalog/T01-algebraic-data-types.md"
        with patch("dotharness.vibe_heal.ai_tools.external_docs._vibe_types_local_path", return_value=local_file):
            content = await fetch_url_content(url)

        assert content == "# T01 local content"

    @pytest.mark.asyncio
    @respx.mock
    async def test_local_read_oserror_falls_back_to_http(self) -> None:
        raw_url = "https://raw.githubusercontent.com/jpablo/vibe-types/refs/heads/main/plugin/file.md"
        respx.get(raw_url).mock(return_value=httpx.Response(200, text="# http content"))

        mock_path = MagicMock(spec=Path)
        mock_path.exists.return_value = True
        mock_path.read_bytes.side_effect = OSError("permission denied")

        with patch("dotharness.vibe_heal.ai_tools.external_docs._vibe_types_local_path", return_value=mock_path):
            content = await fetch_url_content(raw_url)

        assert content == "# http content"

    @pytest.mark.asyncio
    @respx.mock
    async def test_blob_url_converts_to_raw_when_local_path_is_none(self) -> None:
        raw_url = "https://raw.githubusercontent.com/jpablo/vibe-types/refs/heads/main/plugin/file.md"
        respx.get(raw_url).mock(return_value=httpx.Response(200, text="# raw content"))

        blob_url = "https://github.com/jpablo/vibe-types/blob/main/plugin/file.md"
        with patch("dotharness.vibe_heal.ai_tools.external_docs._vibe_types_local_path", return_value=None):
            content = await fetch_url_content(blob_url)

        assert content == "# raw content"

    @pytest.mark.asyncio
    @respx.mock
    async def test_blob_url_falls_back_to_raw_when_no_submodule(self) -> None:
        raw_url = "https://raw.githubusercontent.com/jpablo/vibe-types/refs/heads/main/plugin/skills/typescript/catalog/T01-algebraic-data-types.md"
        respx.get(raw_url).mock(return_value=httpx.Response(200, text="# fallback content"))

        blob_url = "https://github.com/jpablo/vibe-types/blob/main/plugin/skills/typescript/catalog/T01-algebraic-data-types.md"
        with (
            patch(
                "dotharness.vibe_heal.ai_tools.external_docs._vibe_types_local_path",
                return_value=Path("/nonexistent/path/T01.md"),
            ),
            patch(_DEFAULT_CHECKOUT, return_value=None),
        ):
            content = await fetch_url_content(blob_url)

        assert content == "# fallback content"

    @pytest.mark.asyncio
    async def test_local_read_respects_max_doc_bytes(self, tmp_path: Path) -> None:
        large_file = tmp_path / "large.md"
        large_file.write_bytes(b"x" * (_MAX_DOC_BYTES + 1000))

        with patch("dotharness.vibe_heal.ai_tools.external_docs._vibe_types_local_path", return_value=large_file):
            content = await fetch_url_content(
                "https://raw.githubusercontent.com/jpablo/vibe-types/refs/heads/main/large.md"
            )

        assert content is not None
        assert len(content.encode("utf-8")) <= _MAX_DOC_BYTES

    @pytest.mark.asyncio
    @respx.mock
    async def test_sha_pinned_url_fetches_directly_without_fallback(self) -> None:
        sha_url = f"https://raw.githubusercontent.com/jpablo/vibe-types/{_SHA}/T01.md"
        respx.get(sha_url).mock(return_value=httpx.Response(200, text="# T01 pinned content"))
        with patch(_DEFAULT_CHECKOUT, return_value=None):
            content = await fetch_url_content(sha_url)
        assert content == "# T01 pinned content"

    @pytest.mark.asyncio
    @respx.mock
    async def test_sha_pinned_url_falls_back_to_main_on_404(self) -> None:
        sha_url = f"https://raw.githubusercontent.com/jpablo/vibe-types/{_SHA}/T01.md"
        main_url = "https://raw.githubusercontent.com/jpablo/vibe-types/main/T01.md"
        respx.get(sha_url).mock(return_value=httpx.Response(404))
        respx.get(main_url).mock(return_value=httpx.Response(200, text="# T01 main content"))
        with patch(_DEFAULT_CHECKOUT, return_value=None):
            content = await fetch_url_content(sha_url)
        assert content == "# T01 main content"

    @pytest.mark.asyncio
    @respx.mock
    async def test_sha_pinned_url_falls_back_to_main_on_network_error(self) -> None:
        sha_url = f"https://raw.githubusercontent.com/jpablo/vibe-types/{_SHA}/T01.md"
        main_url = "https://raw.githubusercontent.com/jpablo/vibe-types/main/T01.md"
        respx.get(sha_url).mock(side_effect=httpx.ConnectError("refused"))
        respx.get(main_url).mock(return_value=httpx.Response(200, text="# T01 main content"))
        with patch(_DEFAULT_CHECKOUT, return_value=None):
            content = await fetch_url_content(sha_url)
        assert content == "# T01 main content"

    @pytest.mark.asyncio
    @respx.mock
    async def test_sha_pinned_and_main_both_fail_returns_none(self) -> None:
        sha_url = f"https://raw.githubusercontent.com/jpablo/vibe-types/{_SHA}/T01.md"
        main_url = "https://raw.githubusercontent.com/jpablo/vibe-types/main/T01.md"
        respx.get(sha_url).mock(return_value=httpx.Response(404))
        respx.get(main_url).mock(return_value=httpx.Response(404))
        with patch(_DEFAULT_CHECKOUT, return_value=None):
            content = await fetch_url_content(sha_url)
        assert content is None

    @pytest.mark.asyncio
    @respx.mock
    async def test_sha_pinned_url_reads_local_main_working_tree_after_http_fails(self, tmp_path: Path) -> None:
        sha_url = f"https://raw.githubusercontent.com/jpablo/vibe-types/{_SHA}/T01.md"
        respx.get(sha_url).mock(return_value=httpx.Response(404))
        local_file = tmp_path / "T01.md"
        local_file.write_text("# T01 local content")

        def fake_local_path(url: str, repo_path: Path | None = None) -> Path | None:
            if url == "https://raw.githubusercontent.com/jpablo/vibe-types/main/T01.md":
                return local_file
            return None

        with (
            patch(_DEFAULT_CHECKOUT, return_value=None),
            patch("dotharness.vibe_heal.ai_tools.external_docs._vibe_types_local_path", side_effect=fake_local_path),
        ):
            content = await fetch_url_content(sha_url)

        assert content == "# T01 local content"


_SHA = "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2"
_DEFAULT_CHECKOUT = "dotharness.vibe_heal.ai_tools.external_docs.default_vibe_types_checkout"


def _git(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout.strip()  # noqa: S607


def _make_checkout(tmp_path: Path) -> tuple[Path, str]:
    """A real git repo with doc.md committed; returns (path, commit sha). Working tree is then changed."""
    repo = tmp_path / "vibe-types"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    (repo / "doc.md").write_text("# pinned content")
    _git(repo, "add", "doc.md")
    _git(repo, "commit", "-q", "-m", "one")
    sha = _git(repo, "rev-parse", "HEAD")
    (repo / "doc.md").write_text("# working tree content")
    return repo, sha


def _raw(sha: str, path: str = "doc.md") -> str:
    return f"https://raw.githubusercontent.com/jpablo/vibe-types/{sha}/{path}"


@pytest.fixture(autouse=True)
def _isolated_locks(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("dotharness.lock.XDG_RUNTIME", tmp_path_factory.mktemp("xdg"))


class TestResolveVibeTypesDoc:
    @pytest.mark.asyncio
    @respx.mock
    async def test_pinned_sha_uses_git_show_without_network(self, tmp_path: Path) -> None:
        repo, sha = _make_checkout(tmp_path)
        route = respx.get(_raw(sha)).mock(return_value=httpx.Response(200, text="# http"))
        content = await resolve_vibe_types_doc(f"See {_raw(sha)} here", repo_path=repo)
        assert content == "# pinned content"
        assert not route.called

    @pytest.mark.asyncio
    async def test_first_vibe_types_url_only(self, tmp_path: Path) -> None:
        repo, sha = _make_checkout(tmp_path)
        text = f"x https://example.com/a.md {_raw(sha)} {_raw(sha, 'other.md')} {_raw(sha)}"
        assert await resolve_vibe_types_doc(text, repo_path=repo) == "# pinned content"

    @pytest.mark.asyncio
    async def test_no_vibe_types_url_returns_none(self, tmp_path: Path) -> None:
        assert await resolve_vibe_types_doc("see https://example.com/a.md", repo_path=tmp_path) is None
        assert await resolve_vibe_types_doc("nothing", repo_path=tmp_path) is None

    @pytest.mark.asyncio
    async def test_pinned_sha_fetches_then_shows_when_missing_locally(self, tmp_path: Path) -> None:
        upstream, sha = _make_checkout(tmp_path)
        clone = tmp_path / "clone"
        _git(tmp_path, "init", "-q", "-b", "main", str(clone))
        _git(clone, "remote", "add", "origin", str(upstream))
        _git(upstream, "config", "uploadpack.allowAnySHA1InWant", "true")
        content = await resolve_vibe_types_doc(_raw(sha), repo_path=clone)
        assert content == "# pinned content"

    @pytest.mark.asyncio
    @respx.mock
    async def test_order_git_then_fetch_then_http_then_main(self, tmp_path: Path) -> None:
        repo, _ = _make_checkout(tmp_path)
        (repo / "doc.md").unlink()  # no working-tree file, so the origin/main git show is reached
        missing = "b" * 40
        calls: list[list[str]] = []

        async def fake_run_cmd(cmd, *, cwd=None, env=None, timeout=0, **_):
            calls.append(list(cmd))
            return RunResult(returncode=1, stdout="", stderr="")

        route = respx.get(_raw(missing)).mock(return_value=httpx.Response(404))
        with patch("dotharness.vibe_heal.ai_tools.external_docs.run", fake_run_cmd):
            content = await resolve_vibe_types_doc(_raw(missing), repo_path=repo)
        # git show sha, git fetch sha, git show sha, HTTP, working tree (main), git show origin/main
        assert [c[1] for c in calls] == ["show", "fetch", "show", "show"]
        assert calls[0][2] == f"{missing}:doc.md"
        assert calls[1][-1] == missing
        assert calls[3][2] == "origin/main:doc.md"
        assert route.called
        assert content is None

    @pytest.mark.asyncio
    @respx.mock
    async def test_pinned_http_before_main_fallback(self, tmp_path: Path) -> None:
        missing = "b" * 40
        respx.get(_raw(missing)).mock(return_value=httpx.Response(200, text="# http pinned"))
        content = await resolve_vibe_types_doc(_raw(missing), repo_path=tmp_path / "nope")
        assert content == "# http pinned"

    @pytest.mark.asyncio
    async def test_main_url_prefers_working_tree(self, tmp_path: Path) -> None:
        repo, _ = _make_checkout(tmp_path)
        url = "https://raw.githubusercontent.com/jpablo/vibe-types/main/doc.md"
        assert await resolve_vibe_types_doc(url, repo_path=repo) == "# working tree content"

    @pytest.mark.asyncio
    async def test_main_url_falls_back_to_git_show_origin_main(self, tmp_path: Path) -> None:
        repo, _ = _make_checkout(tmp_path)
        _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
        (repo / "doc.md").unlink()
        url = "https://github.com/jpablo/vibe-types/blob/main/doc.md"
        assert await resolve_vibe_types_doc(url, repo_path=repo) == "# pinned content"

    @pytest.mark.asyncio
    @respx.mock
    async def test_main_url_falls_back_to_http_with_raw_conversion(self, tmp_path: Path) -> None:
        raw = "https://raw.githubusercontent.com/jpablo/vibe-types/refs/heads/main/doc.md"
        respx.get(raw).mock(return_value=httpx.Response(200, text="# http main"))
        url = "https://github.com/jpablo/vibe-types/blob/main/doc.md"
        assert await resolve_vibe_types_doc(url, repo_path=tmp_path / "nope") == "# http main"

    @pytest.mark.asyncio
    @respx.mock
    async def test_missing_everything_returns_none(self, tmp_path: Path) -> None:
        repo, _ = _make_checkout(tmp_path)
        missing = "c" * 40
        respx.get(_raw(missing, "nofile.md")).mock(return_value=httpx.Response(404))
        respx.get("https://raw.githubusercontent.com/jpablo/vibe-types/main/nofile.md").mock(
            return_value=httpx.Response(404)
        )
        assert await resolve_vibe_types_doc(_raw(missing, "nofile.md"), repo_path=repo) is None

    @pytest.mark.asyncio
    @respx.mock
    async def test_empty_submodule_dir_does_not_run_git(self, tmp_path: Path) -> None:
        empty = tmp_path / "empty"
        empty.mkdir()
        respx.get(_raw(_SHA)).mock(return_value=httpx.Response(404))
        respx.get("https://raw.githubusercontent.com/jpablo/vibe-types/main/doc.md").mock(
            return_value=httpx.Response(404)
        )
        with patch("dotharness.vibe_heal.ai_tools.external_docs.run") as run_cmd:
            assert await resolve_vibe_types_doc(_raw(_SHA), repo_path=empty) is None
        run_cmd.assert_not_called()

    @pytest.mark.asyncio
    @respx.mock
    @pytest.mark.parametrize("path", ["../secret.md", "a/../../secret.md", "/etc/passwd"])
    async def test_traversal_rejected_without_any_read(self, tmp_path: Path, path: str) -> None:
        repo, sha = _make_checkout(tmp_path)
        (tmp_path / "secret.md").write_text("secret")
        route = respx.route().mock(return_value=httpx.Response(200, text="net"))
        with patch("dotharness.vibe_heal.ai_tools.external_docs.run") as run_cmd:
            content = await resolve_vibe_types_doc(_raw(sha, path), repo_path=repo)
        assert content is None
        assert not route.called
        run_cmd.assert_not_called()

    @pytest.mark.asyncio
    async def test_non_md_path_not_passed_to_git(self, tmp_path: Path) -> None:
        repo, sha = _make_checkout(tmp_path)
        with patch("dotharness.vibe_heal.ai_tools.external_docs.run") as run_cmd, respx.mock:
            respx.route().mock(return_value=httpx.Response(404))
            assert await resolve_vibe_types_doc(_raw(sha, "doc.txt"), repo_path=repo) is None
        run_cmd.assert_not_called()

    @pytest.mark.asyncio
    async def test_working_tree_read_is_capped(self, tmp_path: Path) -> None:
        repo, _ = _make_checkout(tmp_path)
        (repo / "doc.md").write_bytes(b"x" * (_MAX_DOC_BYTES + 5000))
        url = "https://raw.githubusercontent.com/jpablo/vibe-types/main/doc.md"
        content = await resolve_vibe_types_doc(url, repo_path=repo)
        assert content is not None
        assert len(content.encode()) == _MAX_DOC_BYTES

    @pytest.mark.asyncio
    async def test_git_show_output_is_capped(self, tmp_path: Path) -> None:
        repo, _ = _make_checkout(tmp_path)
        (repo / "doc.md").write_bytes(b"y" * (_MAX_DOC_BYTES + 5000))
        _git(repo, "add", "doc.md")
        _git(repo, "commit", "-q", "-m", "big")
        sha = _git(repo, "rev-parse", "HEAD")
        content = await resolve_vibe_types_doc(_raw(sha), repo_path=repo)
        assert content is not None
        assert len(content.encode()) == _MAX_DOC_BYTES

    @pytest.mark.asyncio
    async def test_git_failure_never_raises(self, tmp_path: Path) -> None:
        repo, sha = _make_checkout(tmp_path)
        with patch("dotharness.vibe_heal.ai_tools.external_docs.run", side_effect=OSError("boom")), respx.mock:
            respx.route().mock(return_value=httpx.Response(404))
            # git and HTTP fail; only the main-form working-tree read can still succeed
            assert await resolve_vibe_types_doc(_raw(sha), repo_path=repo) == "# working tree content"
            (repo / "doc.md").unlink()
            assert await resolve_vibe_types_doc(_raw(sha), repo_path=repo) is None

    @pytest.mark.asyncio
    async def testdefault_vibe_types_checkout_used_when_repo_path_none(self, tmp_path: Path) -> None:
        repo, sha = _make_checkout(tmp_path)
        with patch(_DEFAULT_CHECKOUT, return_value=repo):
            assert await resolve_vibe_types_doc(_raw(sha)) == "# pinned content"


class TestFetchExternalRuleDocs:
    @pytest.mark.asyncio
    @respx.mock
    async def test_fetches_url_in_message(self) -> None:
        respx.get("https://example.com/rule.md").mock(return_value=httpx.Response(200, text="# Rule doc"))
        docs = await fetch_external_rule_docs("Fix this. See https://example.com/rule.md")
        assert docs == ["# Rule doc"]

    @pytest.mark.asyncio
    @respx.mock
    async def test_skips_failed_url(self) -> None:
        respx.get("https://example.com/ok.md").mock(return_value=httpx.Response(200, text="good"))
        respx.get("https://example.com/bad.md").mock(return_value=httpx.Response(500))
        docs = await fetch_external_rule_docs("See https://example.com/ok.md and https://example.com/bad.md")
        assert docs == ["good"]

    @pytest.mark.asyncio
    async def test_no_urls_returns_empty(self) -> None:
        docs = await fetch_external_rule_docs("No links in this message.")
        assert docs == []

    @pytest.mark.asyncio
    async def test_ssrf_url_in_message_is_skipped(self) -> None:
        docs = await fetch_external_rule_docs("See http://192.168.1.1/rule for details.")
        assert docs == []

    @pytest.mark.asyncio
    async def test_vibe_types_url_in_message_reads_locally(self, tmp_path: Path) -> None:
        local_file = tmp_path / "T01.md"
        local_file.write_text("# local doc content")

        url = "https://raw.githubusercontent.com/jpablo/vibe-types/refs/heads/main/plugin/T01.md"
        with patch("dotharness.vibe_heal.ai_tools.external_docs._vibe_types_local_path", return_value=local_file):
            docs = await fetch_external_rule_docs(f"See {url} for details.")

        assert docs == ["# local doc content"]


class TestIsVibeTypesDocUrl:
    def test_main_raw_form(self) -> None:
        assert is_vibe_types_doc_url("https://raw.githubusercontent.com/jpablo/vibe-types/main/T01.md")

    def test_refs_heads_main_raw_form(self) -> None:
        assert is_vibe_types_doc_url("https://raw.githubusercontent.com/jpablo/vibe-types/refs/heads/main/T01.md")

    def test_blob_form(self) -> None:
        assert is_vibe_types_doc_url("https://github.com/jpablo/vibe-types/blob/main/T01.md")

    def test_sha_pinned_form(self) -> None:
        assert is_vibe_types_doc_url(
            "https://raw.githubusercontent.com/jpablo/vibe-types/a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2/T01.md"
        )

    def test_unrelated_url_is_false(self) -> None:
        assert not is_vibe_types_doc_url("https://example.com/rule.md")


class TestFetchVibeTypesKnowledgeDocs:
    @pytest.mark.asyncio
    @respx.mock
    async def test_fetches_only_vibe_types_url_from_mixed_message(self) -> None:
        respx.get("https://raw.githubusercontent.com/jpablo/vibe-types/main/T01.md").mock(
            return_value=httpx.Response(200, text="# T01 knowledge")
        )
        message = (
            "See https://example.com/unrelated.md and "
            "https://raw.githubusercontent.com/jpablo/vibe-types/main/T01.md for guidance."
        )
        docs = await fetch_vibe_types_knowledge_docs(message)
        assert docs == ["# T01 knowledge"]

    @pytest.mark.asyncio
    async def test_no_vibe_types_url_returns_empty_list(self) -> None:
        docs = await fetch_vibe_types_knowledge_docs("Fix this. See https://example.com/rule.md")
        assert docs == []

    @pytest.mark.asyncio
    @respx.mock
    async def test_skips_url_that_fails_to_fetch(self) -> None:
        respx.get("https://raw.githubusercontent.com/jpablo/vibe-types/main/missing.md").mock(
            return_value=httpx.Response(404)
        )
        docs = await fetch_vibe_types_knowledge_docs(
            "See https://raw.githubusercontent.com/jpablo/vibe-types/main/missing.md"
        )
        assert docs == []

    @pytest.mark.asyncio
    @respx.mock
    async def test_duplicate_url_is_fetched_once(self) -> None:
        route = respx.get("https://raw.githubusercontent.com/jpablo/vibe-types/main/T01.md").mock(
            return_value=httpx.Response(200, text="# T01 knowledge")
        )
        message = (
            "See https://raw.githubusercontent.com/jpablo/vibe-types/main/T01.md and again "
            "https://raw.githubusercontent.com/jpablo/vibe-types/main/T01.md for guidance."
        )
        docs = await fetch_vibe_types_knowledge_docs(message)
        assert docs == ["# T01 knowledge"]
        assert route.call_count == 1
