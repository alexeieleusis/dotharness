"""Read the vibe_heal (SonarQube) review a prior run left on disk, for inclusion in a review prompt."""

import re
from pathlib import Path

from dotharness.pr_review.config import SubDir


def get_vibe_heal_context(subdirs: list[SubDir], working_dir: str, branch: str) -> str:
    if not subdirs:
        return ""
    seen_keys: set[str] = set()
    parts: list[str] = []
    for subdir in subdirs:
        props_path = Path(working_dir) / subdir.path / "sonar-project.properties"
        project_key = _read_sonar_project_key(props_path)
        if not project_key or project_key in seen_keys:
            continue
        seen_keys.add(project_key)
        review_path = Path.home() / ".vibe-heal" / "reviews" / project_key / branch / "review.md"
        cleaned = _read_vibe_heal_review(review_path, project_key)
        if cleaned:
            parts.append(cleaned)
    return "\n\n".join(parts)


def _read_vibe_heal_review(review_path: Path, project_key: str) -> str | None:
    reviews_base = (Path.home() / ".vibe-heal" / "reviews" / project_key).resolve()
    try:
        review_path.resolve().relative_to(reviews_base)
    except ValueError:
        return None
    if not review_path.exists():
        return None
    try:
        cleaned = review_path.read_text(encoding="utf-8")
    except Exception:
        return None
    while True:
        new_cleaned = re.sub(r"<details>.*?</details>", "", cleaned, flags=re.DOTALL | re.IGNORECASE)
        if new_cleaned == cleaned:
            break
        cleaned = new_cleaned
    return re.sub(r"</?details>", "", cleaned, flags=re.IGNORECASE).strip()


def _read_sonar_project_key(props_path: Path) -> str | None:
    if not props_path.exists():
        return None
    try:
        for line in props_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            if stripped.startswith("sonar.projectKey="):
                value = stripped.split("=", 1)[1].strip()
                if not value:
                    return None
                if "/" in value or "\\" in value or ".." in value:
                    return None
                return value
    except Exception:  # noqa: S110
        pass
    return None
