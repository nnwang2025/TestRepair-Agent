"""Trusted, immutable repair constraints for TestRepair tasks.

A contract is created from task configuration or by the runtime, never from a
model message.  It binds the files a repair may touch, the tests that motivated
the repair, and the protected paths that always remain read-only.  The checks in
this module are lexical and deterministic; the workspace layer remains
responsible for symlink, traversal and patch-application enforcement.
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
import hashlib
import json
from pathlib import PurePosixPath
import re
from typing import Any, Iterable, Mapping


CONTRACT_VERSION = 1
_REVISION_RE = re.compile(r"^[0-9a-f]{64}$")
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,95}$")
_SYMBOL_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")

# These are never editable, regardless of what a task configuration says.
PROTECTED_DIRECTORY_NAMES = frozenset({"tests", "test", "testing", "__tests__"})
PROTECTED_FILE_NAMES = frozenset({
    "conftest.py", "pytest.ini", "tox.ini", "setup.cfg", "pyproject.toml",
    "noxfile.py", ".coveragerc", "coverage.cfg",
})
PROTECTED_FILE_PATTERNS = ("test_*.py", "*_test.py")


class RepairContractError(ValueError):
    """The supplied repair constraints are invalid or unsafe."""


def normalize_relative_path(value: Any, label: str = "path") -> str:
    """Return a canonical, workspace-relative POSIX path or raise."""
    if not isinstance(value, str) or not value.strip():
        raise RepairContractError(f"{label} must be a nonempty relative path")
    if "\\" in value or "\x00" in value:
        raise RepairContractError(f"{label} must use POSIX separators: {value!r}")
    path = PurePosixPath(value.strip())
    if path.is_absolute() or value.strip() != path.as_posix():
        raise RepairContractError(f"{label} must be canonical and relative: {value!r}")
    if path.as_posix() == ".":
        raise RepairContractError(f"{label} must name a file or directory, not the project root")
    for part in path.parts:
        if part in {"", ".", ".."} or any(ord(char) < 32 for char in part):
            raise RepairContractError(f"{label} contains an unsafe component: {value!r}")
        if ":" in part or any(char in part for char in '<>"|?*'):
            raise RepairContractError(f"{label} contains an unsafe component: {value!r}")
        if part.endswith((".", " ")):
            raise RepairContractError(f"{label} has a non-canonical component: {value!r}")
    return path.as_posix()


def path_matches(selector: str, path: str) -> bool:
    """Whether ``path`` equals or lives under a canonical selector."""
    selected = selector.casefold()
    candidate = path.casefold()
    return candidate == selected or candidate.startswith(selected + "/")


_TEST_ROOT_TOKENS = frozenset({"tests", "test", "testing", "__tests__"})
_TEST_ROOT_WILDCARDS = frozenset({"tests", "testing", "__tests__"})


def _test_tokens(value: object) -> list[str]:
    """Tokenize path, pytest ``::`` and unittest dot identifiers.

    Discovery can prefix the same test with its test root
    (``tests.test_config...``, ``tests/test_config.py::...``) while a manifest
    selector names the module (``test_config``).  The root is not part of the
    test identity, so strip leading test-root components.  Only whole tokens
    are removed: a production module such as ``contest.py`` is untouched.
    """
    text = str(value).strip().replace("\\", "/").replace("::", "/")
    text = re.sub(r"\.py(?=/|$)", "", text, flags=re.IGNORECASE)
    tokens = [part.casefold() for part in re.split(r"[./]", text) if part]
    root_index = next(
        (index for index, token in enumerate(tokens) if token in _TEST_ROOT_TOKENS),
        None,
    )
    if root_index is not None and root_index + 1 < len(tokens):
        # Discovery may prefix the test root with a staging/workspace directory
        # (``minidevagent-<run>.repo.tests.test_mod...``); the test identity
        # starts after the root, not at the first token.
        tokens = tokens[root_index + 1:]
    return tokens


def canonical_test_tokens(value: object) -> tuple[str, ...]:
    """Public canonical test identity, without discovery-root prefixes."""
    return tuple(_test_tokens(value))


def test_matches(selector: str, test_id: str) -> bool:
    """Conservative selector matching for a failing test identifier.

    Exact IDs are preferred.  A selector may also name a whole test file,
    class/module prefix, or leaf test name.  Path, pytest ``::`` and unittest
    dot forms are tokenized so a trusted manifest can use either notation.
    A selector that names only a test root (``tests``) matches every test.
    Matching is token-based prefix/suffix, never a raw substring, so unrelated
    tests are not merged merely because they share a word.
    """
    selected = _test_tokens(selector)
    candidate = _test_tokens(test_id)
    if not selected or not candidate:
        return False
    if len(selected) == 1 and selected[0] in _TEST_ROOT_WILDCARDS:
        # A contract may deliberately scope a whole test directory.
        return True
    if candidate == selected:
        return True
    if len(selected) < len(candidate) and candidate[:len(selected)] == selected:
        return True
    return len(selected) < len(candidate) and candidate[-len(selected):] == selected


def selector_coverage(selectors: Iterable[str], tests: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """Single coverage calculation for feedback, attempts, review and finish.

    A selector is covered only when at least one matching test was observed.
    It passes only when every matching test passed; a selector that matches a
    passing and a failing test is therefore reported as failing, not covered.
    """
    required = list(dict.fromkeys(str(item) for item in selectors))
    observed = [item for item in tests
                if isinstance(item, Mapping) and isinstance(item.get("test_id"), str)]
    covered: list[str] = []
    failing: list[str] = []
    missing: list[str] = []
    for selector in required:
        matched = [item for item in observed if test_matches(selector, item["test_id"])]
        if not matched:
            missing.append(selector)
            continue
        covered.append(selector)
        if any(item.get("outcome") != "passed" for item in matched):
            failing.append(selector)
    return {
        "required": required,
        "covered": covered,
        "passed": [selector for selector in covered if selector not in failing],
        "failing": failing,
        "missing": missing,
        "covered_count": len(covered),
        "passed_count": len(covered) - len(failing),
        "complete": not missing and not failing,
    }


def is_test_or_config_path(path: str) -> bool:
    """Always-protected tests and execution configuration."""
    item = PurePosixPath(path.replace("\\", "/"))
    parts = [part.casefold() for part in item.parts]
    if any(part in PROTECTED_DIRECTORY_NAMES for part in parts[:-1]):
        return True
    name = parts[-1] if parts else ""
    if name in PROTECTED_FILE_NAMES:
        return True
    return any(
        PurePosixPath(name).match(pattern) for pattern in PROTECTED_FILE_PATTERNS
    )


def _string_tuple(value: Any, label: str, *, allow_empty: bool = False) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Iterable):
        raise RepairContractError(f"{label} must be a sequence of strings")
    items = []
    seen = set()
    for raw in value:
        if not isinstance(raw, str) or not raw.strip():
            raise RepairContractError(f"{label} entries must be nonempty strings")
        cleaned = raw.strip()
        if cleaned.casefold() in seen:
            raise RepairContractError(f"{label} contains a duplicate: {cleaned!r}")
        seen.add(cleaned.casefold())
        items.append(cleaned)
    if not items and not allow_empty:
        raise RepairContractError(f"{label} must not be empty")
    return tuple(items)


def _path_tuple(value: Any, label: str, *, allow_empty: bool = False) -> tuple[str, ...]:
    items = _string_tuple(value, label, allow_empty=allow_empty)
    result = []
    seen = set()
    for item in items:
        canonical = normalize_relative_path(item, label)
        if canonical.casefold() in seen:
            raise RepairContractError(f"{label} contains a duplicate after normalization: {item!r}")
        seen.add(canonical.casefold())
        result.append(canonical)
    return tuple(result)


def _budget(value: Any) -> dict[str, int]:
    if value is None:
        return {"max_test_runs": 6, "max_seconds": 300}
    if not isinstance(value, Mapping):
        raise RepairContractError("execution_budget must be an object")
    result: dict[str, int] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not key:
            raise RepairContractError("execution_budget keys must be nonempty strings")
        if not isinstance(item, int) or isinstance(item, bool) or item < 0:
            raise RepairContractError("execution_budget values must be nonnegative integers")
        result[key] = item
    return result


@dataclass(frozen=True)
class RepairContract:
    """Immutable constraints for one repair task."""

    task_id: str
    project_id: str
    baseline_revision: str | None
    target_tests: tuple[str, ...]
    regression_tests: tuple[str, ...]
    allowed_edit_paths: tuple[str, ...]
    forbidden_paths: tuple[str, ...] = ()
    max_attempts: int = 3
    execution_budget: Mapping[str, int] = field(
        default_factory=lambda: {"max_test_runs": 6, "max_seconds": 300}
    )
    contract_version: int = CONTRACT_VERSION
    contract_id: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.task_id, str) or not _ID_RE.fullmatch(self.task_id):
            raise RepairContractError("task_id must be a short filesystem-safe identifier")
        if not isinstance(self.project_id, str) or not self.project_id.strip():
            raise RepairContractError("project_id must be a nonempty string")
        if self.baseline_revision is not None and (
                not isinstance(self.baseline_revision, str)
                or not _REVISION_RE.fullmatch(self.baseline_revision)):
            raise RepairContractError("baseline_revision must be a 64-character lowercase SHA-256 or null")
        object.__setattr__(self, "target_tests", _string_tuple(self.target_tests, "target_tests"))
        object.__setattr__(self, "regression_tests", _string_tuple(self.regression_tests, "regression_tests"))
        object.__setattr__(
            self, "allowed_edit_paths",
            _path_tuple(self.allowed_edit_paths, "allowed_edit_paths", allow_empty=True),
        )
        explicit_forbidden = tuple(
            normalize_relative_path(item, "forbidden_paths") for item in self.forbidden_paths
        )
        forbidden = tuple(dict.fromkeys((
            *explicit_forbidden,
            "tests", "test", "testing", "__tests__",
            "conftest.py", "pytest.ini", "tox.ini", "setup.cfg", "pyproject.toml",
            "noxfile.py", ".coveragerc", "coverage.cfg",
        )))
        object.__setattr__(
            self, "forbidden_paths", _path_tuple(forbidden, "forbidden_paths")
        )
        if not isinstance(self.max_attempts, int) or isinstance(self.max_attempts, bool) \
                or not 1 <= self.max_attempts <= 100:
            raise RepairContractError("max_attempts must be an integer between 1 and 100")
        object.__setattr__(self, "execution_budget", _budget(self.execution_budget))
        if not isinstance(self.contract_version, int) or isinstance(self.contract_version, bool) \
                or self.contract_version < 1:
            raise RepairContractError("contract_version must be a positive integer")
        if not self.contract_id:
            object.__setattr__(self, "contract_id", self._seal())

    def _seal(self) -> str:
        payload = {
            "task_id": self.task_id,
            "project_id": self.project_id,
            "baseline_revision": self.baseline_revision,
            "target_tests": list(self.target_tests),
            "regression_tests": list(self.regression_tests),
            "allowed_edit_paths": list(self.allowed_edit_paths),
            "forbidden_paths": list(self.forbidden_paths),
            "max_attempts": self.max_attempts,
            "execution_budget": dict(sorted(self.execution_budget.items())),
            "contract_version": self.contract_version,
        }
        encoded = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
        return hashlib.sha256(encoded.encode("ascii")).hexdigest()

    def with_baseline(self, revision: str) -> "RepairContract":
        """Bind an unbound contract to the actual candidate base revision."""
        if not isinstance(revision, str) or not _REVISION_RE.fullmatch(revision):
            raise RepairContractError("Runtime baseline revision must be a SHA-256 digest")
        if self.baseline_revision is not None and self.baseline_revision != revision:
            raise RepairContractError(
                "Candidate revision does not match the trusted contract baseline"
            )
        if self.baseline_revision == revision:
            return self
        return replace(self, baseline_revision=revision, contract_id="")

    def is_allowed_edit_path(self, path: str) -> bool:
        canonical = normalize_relative_path(path)
        return any(path_matches(selector, canonical) for selector in self.allowed_edit_paths)

    def is_forbidden_path(self, path: str) -> bool:
        canonical = normalize_relative_path(path)
        return (is_test_or_config_path(canonical)
                or any(path_matches(selector, canonical) for selector in self.forbidden_paths))

    def matching_targets(self, test_id: str) -> list[str]:
        return [selector for selector in self.target_tests if test_matches(selector, test_id)]

    def target_tests_missing_from(self, failing_ids: Iterable[str]) -> list[str]:
        ids = list(failing_ids)
        return [selector for selector in self.target_tests
                if not any(test_matches(selector, test_id) for test_id in ids)]

    def to_dict(self) -> dict[str, Any]:
        return {
            "contract_id": self.contract_id,
            "contract_version": self.contract_version,
            "task_id": self.task_id,
            "project_id": self.project_id,
            "baseline_revision": self.baseline_revision,
            "target_tests": list(self.target_tests),
            "regression_tests": list(self.regression_tests),
            "allowed_edit_paths": list(self.allowed_edit_paths),
            "forbidden_paths": list(self.forbidden_paths),
            "max_attempts": self.max_attempts,
            "execution_budget": dict(self.execution_budget),
        }

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "RepairContract":
        if not isinstance(value, Mapping):
            raise RepairContractError("Repair contract must be an object")
        allowed_keys = {
            "task_id", "project_id", "baseline_revision", "target_tests",
            "regression_tests", "allowed_edit_paths", "forbidden_paths",
            "max_attempts", "execution_budget", "contract_version",
        }
        unknown = set(value) - allowed_keys
        if unknown:
            raise RepairContractError(f"Unknown repair contract fields: {sorted(unknown)}")
        required = {"task_id", "project_id", "target_tests", "regression_tests", "allowed_edit_paths"}
        missing = required - set(value)
        if missing:
            raise RepairContractError(f"Missing repair contract fields: {sorted(missing)}")
        return cls(
            task_id=value["task_id"],
            project_id=value["project_id"],
            baseline_revision=value.get("baseline_revision"),
            target_tests=tuple(value["target_tests"]),
            regression_tests=tuple(value["regression_tests"]),
            allowed_edit_paths=tuple(value["allowed_edit_paths"]),
            forbidden_paths=tuple(value.get("forbidden_paths", ())),
            max_attempts=value.get("max_attempts", 3),
            execution_budget=value.get("execution_budget") or {"max_test_runs": 6, "max_seconds": 300},
            contract_version=value.get("contract_version", CONTRACT_VERSION),
        )

    @classmethod
    def from_task_config(cls, value: Mapping[str, Any]) -> "RepairContract":
        """Create a contract from a trusted task manifest entry.

        The manifest may place the contract directly on the task or under a
        ``repair_contract`` key.  Unknown fields are rejected so a typo cannot
        silently weaken a restriction.
        """
        if not isinstance(value, Mapping):
            raise RepairContractError("Task configuration must be an object")
        if isinstance(value.get("repair_contract"), Mapping):
            raw = dict(value["repair_contract"])
            raw.setdefault("task_id", value.get("id"))
            project_id = value.get("project_id") or value.get("repo") or value.get("id")
            raw.setdefault("project_id", project_id)
        else:
            raw = dict(value)
        return cls.from_mapping(raw)
