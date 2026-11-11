"""Validate the published TestRepair v2 fixtures without evaluating answers.

This check is intended for offline CI and public clones.  It reads the manifest
and directory layout only; it does not import the agent runtime, call a model,
or execute any fixture or held-out test.  The evaluator-only ``oracle/``
material is allowed to be absent and is never copied into the fixtures.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path, PurePosixPath
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_MANIFEST = ROOT / "evals" / "testrepair" / "tasks.v2.json"
REQUIRED_CATEGORIES = {
    "single-file-logic",
    "parameter-boundary",
    "exception-handling",
    "data-type",
    "multi-file-call-relationship",
    "state-and-data-processing",
    "exception-scope",
    "data-processing-order",
    "feedback-driven-localization",
    "multi-defect-feedback",
}
TASK_TYPES = {"feature", "fix", "refactor", "maintenance", "understand"}


class ValidationError(ValueError):
    """A public benchmark layout problem."""


def _linked(path: Path) -> bool:
    return path.is_symlink() or bool(getattr(path, "is_junction", lambda: False)())


def _inside(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _relative(raw: Any, label: str) -> Path:
    if not isinstance(raw, str) or not raw.strip():
        raise ValidationError(f"{label} must be a nonempty relative path")
    normalized = raw.replace("\\", "/")
    pure = PurePosixPath(normalized)
    if pure.is_absolute() or ":" in normalized or any(part in {"", ".", ".."} for part in pure.parts):
        raise ValidationError(f"{label} must stay inside its declared root: {raw!r}")
    return Path(*pure.parts)


def _resolve_inside(base: Path, raw: Any, label: str) -> Path:
    candidate = (base / _relative(raw, label)).resolve()
    if not _inside(candidate, base.resolve()):
        raise ValidationError(f"{label} escapes its declared root: {raw!r}")
    return candidate


def _test_files(directory: Path) -> list[Path]:
    return sorted(
        path for path in directory.rglob("test*.py")
        if path.is_file() and not _linked(path)
    )


def validate(manifest_path: Path = DEFAULT_MANIFEST) -> dict[str, Any]:
    path = Path(manifest_path).resolve()
    raw_bytes = path.read_bytes()
    manifest = json.loads(raw_bytes.decode("utf-8-sig"))
    if not isinstance(manifest, dict) or manifest.get("version") != 1:
        raise ValidationError("manifest must be an object with version: 1")
    if manifest.get("task_set_version") != 2:
        raise ValidationError("public benchmark validator expects task_set_version: 2")
    tasks = manifest.get("tasks")
    if not isinstance(tasks, list) or len(tasks) != 10:
        raise ValidationError("v2 manifest must contain exactly 10 tasks")

    manifest_dir = path.parent
    seen: set[str] = set()
    categories: set[str] = set()
    fixture_ids: list[str] = []
    visible_test_count = 0
    evaluator_material_present = False

    for index, entry in enumerate(tasks, start=1):
        if not isinstance(entry, dict):
            raise ValidationError(f"task {index}: must be an object")
        task_id = entry.get("id")
        if not isinstance(task_id, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", task_id):
            raise ValidationError(f"task {index}: invalid id")
        if task_id in seen:
            raise ValidationError(f"duplicate task id: {task_id}")
        seen.add(task_id)
        if entry.get("task_type") not in TASK_TYPES:
            raise ValidationError(f"{task_id}: unsupported task_type")
        if entry.get("task_type") != "fix":
            raise ValidationError(f"{task_id}: the v2 benchmark contains only fix tasks")
        category = entry.get("category")
        if not isinstance(category, str) or not category.strip():
            raise ValidationError(f"{task_id}: category is required")
        categories.add(category)
        question = entry.get("question")
        if not isinstance(question, str) or not question.strip():
            raise ValidationError(f"{task_id}: question is required")
        if re.search(r"oracle|evaluation_tests", question, re.IGNORECASE):
            raise ValidationError(f"{task_id}: question leaks evaluator-only paths")

        repo = _resolve_inside(manifest_dir, entry.get("repo"), f"{task_id}.repo")
        if _linked(manifest_dir / _relative(entry.get("repo"), f"{task_id}.repo")):
            raise ValidationError(f"{task_id}: linked fixture repositories are not supported")
        if not repo.is_dir():
            raise ValidationError(f"{task_id}: fixture repository is missing: {repo}")
        fixture_ids.append(task_id)
        if (repo / "oracle").exists() or (repo / "evaluation_tests").exists():
            raise ValidationError(f"{task_id}: evaluator-only material must not be inside the fixture")
        if (repo / "reference_solutions.py").exists():
            raise ValidationError(f"{task_id}: reference solutions must not be inside the fixture")

        visible = _resolve_inside(repo, entry.get("visible_tests"), f"{task_id}.visible_tests")
        if _linked(repo / _relative(entry.get("visible_tests"), f"{task_id}.visible_tests")):
            raise ValidationError(f"{task_id}: visible_tests must not be a link")
        if not visible.is_dir() or not _test_files(visible):
            raise ValidationError(f"{task_id}: visible_tests has no test*.py files")
        visible_test_count += len(_test_files(visible))

        acceptance = entry.get("acceptance")
        if not isinstance(acceptance, dict):
            raise ValidationError(f"{task_id}: acceptance is required")
        if acceptance.get("runner") not in {"unittest", "pytest"}:
            raise ValidationError(f"{task_id}: acceptance.runner must be unittest or pytest")
        acceptance_source = _resolve_inside(
            manifest_dir, acceptance.get("source"), f"{task_id}.acceptance.source"
        )
        if _inside(acceptance_source, repo) or _inside(repo, acceptance_source):
            raise ValidationError(f"{task_id}: held-out acceptance must be outside the fixture")
        target = _relative(acceptance.get("target", "evaluation_tests"), f"{task_id}.acceptance.target")
        if (repo / target).exists():
            raise ValidationError(f"{task_id}: acceptance.target would overwrite a fixture path")
        if acceptance_source.is_dir() and not _linked(acceptance_source):
            evaluator_material_present = True

        reference_raw = entry.get("reference")
        if reference_raw is not None:
            reference = _resolve_inside(manifest_dir, reference_raw, f"{task_id}.reference")
            if _inside(reference, repo) or _inside(repo, reference):
                raise ValidationError(f"{task_id}: reference fix must be outside the fixture")
            if reference.is_dir() and not _linked(reference):
                evaluator_material_present = True

    missing = REQUIRED_CATEGORIES - categories
    if missing:
        raise ValidationError(f"missing required categories: {', '.join(sorted(missing))}")

    return {
        "ok": True,
        "manifest": path.relative_to(ROOT).as_posix() if _inside(path, ROOT) else path.as_posix(),
        "manifest_sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "task_count": len(tasks),
        "categories": sorted(categories),
        "fixture_ids": fixture_ids,
        "visible_test_files": visible_test_count,
        "evaluator_material_present": evaluator_material_present,
        "model_calls": 0,
        "fixture_code_executed": False,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, default=DEFAULT_MANIFEST)
    args = parser.parse_args(argv)
    try:
        report = validate(args.manifest)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 1
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
