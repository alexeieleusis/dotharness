"""Deterministic fixture repo for the code_health golden-parity test, and the recorder for ``expected.json``.

The repo has no renames, no score ties and no ``tests/`` directories (decisions D-1, D-2, D-5). Commit dates and
authors are fixed, so the same repo is produced on every run.

Recording ``expected.json`` from the TypeScript original (needs node >= 22.18 and a ``zx`` install)::

    python tests/data/code_health/build_fixture.py /path/to/refactor-hotspots.ts /path/to/node_modules/zx

The script builds the fixture in a temporary directory, runs the TS script there once per scenario in
:data:`SCENARIOS`, strips per-file ``files``/``content`` and keeps the fields in :data:`COMPARED_FIELDS`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

AUTHOR = "me@example.com"
OTHER = "other@example.com"
SINCE = "2000-01-01"

#: Per-unit fields compared by the golden test (R7.10.2 minus per-file content).
COMPARED_FIELDS = (
    "key",
    "dir",
    "slug",
    "loc",
    "smells",
    "smellScore",
    "commitsAll",
    "commitsMine",
    "fixCommits",
    "churnScore",
    "finalScore",
)

#: Scenario name -> extra CLI flags (shared by both implementations).
SCENARIOS: dict[str, list[str]] = {
    "mine": [],
    "everyone": ["--all"],
    "top2": ["--all", "--top", "2"],
}

_ENV = {"GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_SYSTEM": os.devnull}


def _lines(n: int, prefix: str = "const v") -> str:
    return "".join(f"{prefix}{i} = {i};\n" for i in range(n))


def _write(repo: Path, rel: str, content: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)


def _commit(repo: Path, day: int, email: str, subject: str) -> None:
    stamp = f"2025-03-{day:02d}T12:00:00+00:00"
    env = {
        **os.environ,
        **_ENV,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": email,
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": email,
        "GIT_AUTHOR_DATE": stamp,
        "GIT_COMMITTER_DATE": stamp,
    }
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True, env=env)  # noqa: S607
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", subject], check=True, capture_output=True, env=env)  # noqa: S607


def build(repo: Path) -> Path:
    """Create the fixture repo in ``repo`` (an existing empty directory) and return it."""
    env = {**os.environ, **_ENV}
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, capture_output=True, env=env)  # noqa: S607
    subprocess.run(["git", "-C", str(repo), "config", "user.email", AUTHOR], check=True, capture_output=True, env=env)  # noqa: S607

    # widget: state/mutation smells, domain file with a test, hooks split.
    _write(
        repo, "src/feat/widget.tsx", "const [a] = useState(1);\nconst [b] = useState(2);\nconst m = useMutation(x);\n"
    )
    _write(repo, "src/feat/use-widget.ts", "export const x = 1;\n")
    _write(repo, "src/feat/use-widget-state.ts", "const [s] = useState(0);\n")
    _write(repo, "src/feat/widget-domain.ts", "export const d = 1;\n")
    _write(repo, "src/feat/__tests__/widget-domain.test.ts", "test('d', () => {});\n")
    # widget-form: longer slug must claim its own hook, not widget.
    _write(repo, "src/feat/widget-form.tsx", "export const F = 1;\n")
    _write(repo, "src/feat/use-widget-form.ts", "const [a] = useState(1);\n")
    # big: monolithic component without hooks.
    _write(repo, "src/feat/big.tsx", _lines(300))
    # calm: no smell at all, plus ignored files.
    _write(repo, "src/feat/calm.tsx", "export const C = 1;\n")
    _write(repo, "src/feat/types.ts", "export type T = number;\n")
    _write(repo, "src/feat/calm.stories.tsx", "export default {};\n")
    # panel: hooks without domain file; one monolithic hook; several mutations.
    _write(repo, "src/other/panel.tsx", "const a = useMutation(1);\nconst b = useMutation(2);\n")
    _write(repo, "src/other/use-panel.ts", _lines(260))
    # gadget: domain file with no domain test, only the other author touches it.
    _write(repo, "src/other/gadget.tsx", "export const G = 1;\n")
    _write(repo, "src/other/use-gadget.ts", "const [a] = useState(1);\nconst [b] = useState(2);\n")
    _write(repo, "src/other/gadget-domain.ts", "export const gd = 1;\n")
    _commit(repo, 1, AUTHOR, "add feature files")

    _write(
        repo,
        "src/feat/widget.tsx",
        "const [a] = useState(1);\nconst [b] = useState(2);\nconst m = useMutation(x);\n// 2\n",
    )
    _commit(repo, 2, AUTHOR, "fix widget crash")
    _write(repo, "src/feat/use-widget.ts", "export const x = 2;\n")
    _write(repo, "src/feat/__tests__/widget-domain.test.ts", "test('d', () => {});\ntest('e', () => {});\n")
    _commit(repo, 3, OTHER, "tweak widget hook")
    _write(repo, "src/feat/widget-form.tsx", "export const F = 2;\n")
    _commit(repo, 4, OTHER, "Bug in widget form")
    _write(repo, "src/feat/big.tsx", _lines(301))
    _commit(repo, 5, AUTHOR, "grow big")
    _write(repo, "src/feat/big.tsx", _lines(305))
    _write(
        repo, "src/other/panel.tsx", "const a = useMutation(1);\nconst b = useMutation(2);\nconst c = useMutation(3);\n"
    )
    _commit(repo, 6, AUTHOR, "panel mutations")
    _write(repo, "src/other/use-panel.ts", _lines(262))
    _commit(repo, 7, AUTHOR, "fix panel bug in hook")
    _write(repo, "src/other/gadget-domain.ts", "export const gd = 2;\n")
    _commit(repo, 8, OTHER, "update gadget domain")
    _write(repo, "src/other/use-gadget.ts", "const [a] = useState(1);\nconst [b] = useState(2);\n// c\n")
    _commit(repo, 9, OTHER, "debugging gadget")
    _write(repo, "src/feat/calm.tsx", "export const C = 2;\n")
    _commit(repo, 10, AUTHOR, "touch calm")
    # gadget ends at 1 of 5 commits by AUTHOR (below both ownership thresholds).
    _write(repo, "src/other/gadget.tsx", "export const G = 2;\n")
    _commit(repo, 11, OTHER, "gadget polish")
    _write(repo, "src/other/gadget.tsx", "export const G = 3;\n")
    _commit(repo, 12, OTHER, "gadget polish again")
    return repo


def _record(script: Path, zx_dir: Path) -> dict[str, object]:
    """Run the TS script once per scenario in a fresh fixture and return the golden data."""
    scenarios: dict[str, object] = {}
    with tempfile.TemporaryDirectory() as tmp:
        base = Path(tmp)
        run_dir = base / "run"
        (run_dir / "node_modules").mkdir(parents=True)
        (run_dir / "node_modules" / "zx").symlink_to(zx_dir.resolve())
        ts = run_dir / "refactor-hotspots.ts"
        ts.write_text(script.read_text())
        repo = base / "repo"
        repo.mkdir()
        build(repo)
        for name, flags in SCENARIOS.items():
            out = base / f"{name}.json"
            cmd = ["node", str(ts), "--since", SINCE, *flags, "--json", str(out)]
            subprocess.run(cmd, cwd=repo, check=True, capture_output=True, env={**os.environ, **_ENV})
            units = json.loads(out.read_text())
            scenarios[name] = {
                "flags": flags,
                "units": [{k: u[k] for k in COMPARED_FIELDS} for u in units],
            }
    return {"since": SINCE, "author": AUTHOR, "scenarios": scenarios}


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    golden = _record(Path(sys.argv[1]), Path(sys.argv[2]))
    target = Path(__file__).with_name("expected.json")
    target.write_text(json.dumps(golden, indent=2) + "\n")
    print(f"wrote {target}")
