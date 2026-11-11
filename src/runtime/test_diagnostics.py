"""Deterministic parsing of pytest and unittest results.

The parser is deliberately independent of the model and of the test runner's
human-readable layout where a machine-readable pytest JUnit report is
available.  It never executes code; callers pass the already bounded output
from ``run_bounded_command`` and, optionally, a JUnit XML file produced in a
temporary directory outside the candidate workspace.

Failure signatures are stable across workspace paths and line-number-only
changes, while still distinguishing different tests and different errors.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
from typing import Any, Iterable
import xml.etree.ElementTree as ET


PASSED = "passed"
FAILED = "failed"
ERROR = "error"
SKIPPED = "skipped"
TIMEOUT = "timeout"
COLLECTION_ERROR = "collection_error"
NO_TESTS = "no_tests"
ALL_SKIPPED = "all_skipped"
UNKNOWN = "unknown"

OUTPUT_TAIL_CHARS = 12_000
FAILURE_RAW_CHARS = 4_000
SIGNATURE_MESSAGE_CHARS = 300

_EXCEPTION_RE = re.compile(
    r"^(?:E\s+)?(?P<type>[A-Za-z_][\w.]*(?:Error|Exception|Warning|Failure|Interrupt|Exit|Timeout|Skip))"
    r"(?::\s*(?P<message>.*))?$"
)
_PYTEST_FRAME_RE = re.compile(r"^\s*(?P<file>.+?):(?P<line>\d+): in (?P<function>.+?)\s*$")
_UNITTEST_FRAME_RE = re.compile(r'^\s*File "(?P<file>.+)", line (?P<line>\d+), in (?P<function>.+?)\s*$')
_UNITTEST_TEST_RE = re.compile(r"^(?P<name>\S+) \((?P<id>.+?)\) \.\.\. (?P<status>.*)$")
_UNITTEST_BLOCK_RE = re.compile(r"^(?P<kind>FAIL|ERROR): (?P<name>.+?) \((?P<id>.+?)\)\s*$")
_SUMMARY_RE = re.compile(r"\bRan\s+(?P<count>\d+)\s+tests?\s+in\s+(?P<seconds>\d+(?:\.\d+)?)s\b", re.I)
_PYTEST_COUNT_RE = re.compile(r"\b(?P<count>\d+)\s+(?P<kind>passed|failed|error|errors|skipped)\b", re.I)
_PYTEST_FAILED_RE = re.compile(r"^(?P<outcome>FAILED|ERROR)\s+(?P<id>\S+)(?:\s+-\s+(?P<message>.*))?$", re.M)
_COLLECTION_RE = re.compile(r"(?:ERROR collecting|errors during collection|error during collection|"
                            r"collected\s+0\s+items)", re.I)


@dataclass(frozen=True)
class TracebackFrame:
    """One source frame extracted from a traceback."""

    file: str
    line: int | None
    function: str | None
    code: str | None = None
    in_candidate: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TestFailure:
    """A failed or errored test with its normalized diagnostic fields."""

    test_id: str
    outcome: str
    framework: str
    kind: str
    exception_type: str | None
    message: str | None
    file: str | None
    line: int | None
    frames: list[TracebackFrame] = field(default_factory=list)
    failure_signature: str = ""
    raw: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "test_id": self.test_id,
            "outcome": self.outcome,
            "framework": self.framework,
            "kind": self.kind,
            "exception_type": self.exception_type,
            "message": self.message,
            "file": self.file,
            "line": self.line,
            "frames": [frame.to_dict() for frame in self.frames],
            "failure_signature": self.failure_signature,
            "raw": self.raw,
        }


@dataclass
class TestResult:
    """A single discovered test and its outcome."""

    test_id: str
    outcome: str
    duration_seconds: float | None = None
    message: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TestRunReport:
    """Structured, serializable result of one pytest/unittest invocation."""

    framework: str
    status: str
    exit_code: int | None
    timed_out: bool
    duration_seconds: float | None
    tests_collected: int
    tests_run: int
    passed: int
    failed: int
    errors: int
    skipped: int
    tests: list[TestResult] = field(default_factory=list)
    failures: list[TestFailure] = field(default_factory=list)
    collection_error: bool = False
    output_truncated: bool = False
    output_bytes: int = 0
    output_digest: str = ""
    output_tail: str = ""
    parse_warnings: list[str] = field(default_factory=list)
    revision: str | None = None
    command: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "framework": self.framework,
            "status": self.status,
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "duration_seconds": self.duration_seconds,
            "tests_collected": self.tests_collected,
            "tests_run": self.tests_run,
            "passed": self.passed,
            "failed": self.failed,
            "errors": self.errors,
            "skipped": self.skipped,
            "tests": [test.to_dict() for test in self.tests],
            "failures": [failure.to_dict() for failure in self.failures],
            "collection_error": self.collection_error,
            "output_truncated": self.output_truncated,
            "output_bytes": self.output_bytes,
            "output_digest": self.output_digest,
            "output_tail": self.output_tail,
            "parse_warnings": list(self.parse_warnings),
            "revision": self.revision,
            "command": list(self.command),
        }


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _tail(text: str, limit: int = OUTPUT_TAIL_CHARS) -> str:
    return text[-limit:] if len(text) > limit else text


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def _safe_float(value: Any) -> float | None:
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return result if result >= 0 else None


def _root_text(root: str | Path | None) -> str | None:
    if root is None:
        return None
    try:
        return str(Path(root).resolve()).replace("\\", "/").rstrip("/")
    except (OSError, ValueError):
        return str(root).replace("\\", "/").rstrip("/")


def _normalize_path(value: str | None, root: str | Path | None) -> tuple[str, bool]:
    """Return a stable path and whether it belongs to the candidate workspace."""
    if not value:
        return "<unknown>", False
    cleaned = str(value).strip().strip('"').replace("\\", "/")
    root_text = _root_text(root)
    if root_text:
        if cleaned == root_text:
            return ".", True
        prefix = root_text + "/"
        if cleaned.startswith(prefix):
            return cleaned[len(prefix):], True
    # Keep only a basename for external absolute paths. Absolute temporary
    # directories otherwise make identical failures look different.
    if re.match(r"^[A-Za-z]:/", cleaned) or cleaned.startswith("/"):
        return f"<external>/{PurePosixPath(cleaned).name}", False
    return cleaned, True


def _normalize_test_id(value: str) -> str:
    cleaned = str(value or "<unknown>").strip().replace("\\", "/")
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned or "<unknown>"


def _normalize_message(value: str | None, root: str | Path | None) -> str | None:
    if value is None:
        return None
    text = str(value).replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return None
    root_text = _root_text(root)
    if root_text:
        text = text.replace(root_text, "<workspace>")
    text = re.sub(r"(?i)(?:[A-Za-z]:)?[\\/][^\s:'\"]*[\\/](?:tmp|temp)[\\/][^\s:'\"]+", "<temp>", text)
    text = re.sub(r"0x[0-9a-fA-F]+", "0x<addr>", text)
    text = re.sub(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b",
                  "<uuid>", text)
    text = re.sub(r"[ \t]+", " ", text)
    return text.strip() or None


def _stable_signature(
    *,
    framework: str,
    test_id: str,
    kind: str,
    exception_type: str | None,
    message: str | None,
    frames: Iterable[TracebackFrame],
    root: str | Path | None,
) -> str:
    candidate_frames = [
        {"file": frame.file, "function": frame.function}
        for frame in frames if frame.in_candidate
    ]
    material = {
        "framework": framework,
        "test_id": _normalize_test_id(test_id),
        "kind": kind,
        "exception_type": exception_type or UNKNOWN,
        "message": (_normalize_message(message, root) or "")[:SIGNATURE_MESSAGE_CHARS],
        "candidate_frames": candidate_frames,
    }
    return hashlib.sha256(
        json.dumps(material, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _kind_for(exception_type: str | None, message: str | None, collection_error: bool = False) -> str:
    if collection_error:
        return "collection"
    if exception_type and exception_type.endswith("AssertionError"):
        return "assertion"
    if message and message.lstrip().startswith("assert "):
        return "assertion"
    if exception_type:
        return "exception"
    return UNKNOWN


def _exception_from_text(text: str) -> tuple[str | None, str | None]:
    """Extract the last explicit exception line, without inventing a cause."""
    lines = [line.strip() for line in text.replace("\r\n", "\n").splitlines() if line.strip()]
    for line in reversed(lines):
        # Ignore separators, source locations and code snippets.
        if re.fullmatch(r"[-=_]{3,}", line):
            continue
        candidate = line[2:].strip() if line.startswith("E ") else line
        match = _EXCEPTION_RE.match(candidate)
        if match:
            return match.group("type"), match.group("message") or None
    # A bare assertion detail is a useful message, but the type is not guessed.
    for line in reversed(lines):
        candidate = line[2:].strip() if line.startswith("E ") else line
        if candidate.startswith("assert "):
            return None, candidate
    return None, None


def _frames_from_text(text: str, root: str | Path | None) -> list[TracebackFrame]:
    lines = text.replace("\r\n", "\n").splitlines()
    frames: list[TracebackFrame] = []
    for index, line in enumerate(lines):
        match = _UNITTEST_FRAME_RE.match(line) or _PYTEST_FRAME_RE.match(line)
        if not match:
            continue
        path, in_candidate = _normalize_path(match.group("file"), root)
        code = None
        if index + 1 < len(lines):
            following = lines[index + 1].strip()
            if following and not following.startswith(("File ", "Traceback", "E ", ">")):
                code = following[:300]
        frames.append(TracebackFrame(
            file=path,
            line=_safe_int(match.group("line"), 0) or None,
            function=match.group("function").strip() or None,
            code=code,
            in_candidate=in_candidate,
        ))
    return frames


def _first_candidate_frame(frames: list[TracebackFrame]) -> TracebackFrame | None:
    for frame in frames:
        if frame.in_candidate:
            return frame
    return frames[0] if frames else None


def _make_failure(
    *,
    framework: str,
    test_id: str,
    outcome: str,
    text: str,
    message_hint: str | None,
    root: str | Path | None,
    collection_error: bool = False,
) -> TestFailure:
    frames = _frames_from_text(text, root)
    exception_type, message = _exception_from_text(text)
    if message is None and message_hint:
        message = message_hint
    if exception_type is None and message_hint:
        hinted = _EXCEPTION_RE.match(message_hint.strip())
        if hinted:
            exception_type = hinted.group("type")
            if not message or message == message_hint:
                message = hinted.group("message") or message
    kind = _kind_for(exception_type, message, collection_error)
    first = _first_candidate_frame(frames)
    normalized_test_id = _normalize_test_id(test_id)
    signature = _stable_signature(
        framework=framework,
        test_id=normalized_test_id,
        kind=kind,
        exception_type=exception_type,
        message=message,
        frames=frames,
        root=root,
    )
    return TestFailure(
        test_id=normalized_test_id,
        outcome=outcome,
        framework=framework,
        kind=kind,
        exception_type=exception_type,
        message=_normalize_message(message, root),
        file=first.file if first else None,
        line=first.line if first else None,
        frames=frames,
        failure_signature=signature,
        raw=text[:FAILURE_RAW_CHARS] or None,
    )


def _derive_status(
    *,
    timed_out: bool,
    collection_error: bool,
    tests_collected: int,
    tests_run: int,
    passed: int,
    failed: int,
    errors: int,
    skipped: int,
    parse_ok: bool,
) -> str:
    if timed_out:
        return TIMEOUT
    if collection_error:
        return COLLECTION_ERROR
    if not parse_ok:
        return UNKNOWN
    if tests_collected == 0:
        return NO_TESTS
    if tests_run == 0 and skipped > 0:
        return ALL_SKIPPED
    if failed:
        return FAILED
    if errors:
        return ERROR
    if passed:
        return PASSED
    return UNKNOWN


def _base_report(
    *,
    framework: str,
    root: str | Path | None,
    output: str,
    command: list[str] | None,
    exit_code: int | None,
    timed_out: bool,
    output_truncated: bool,
    output_bytes: int,
    revision: str | None,
    duration_seconds: float | None,
    parse_warnings: list[str] | None = None,
) -> TestRunReport:
    return TestRunReport(
        framework=framework,
        status=UNKNOWN,
        exit_code=exit_code,
        timed_out=timed_out,
        duration_seconds=duration_seconds,
        tests_collected=0,
        tests_run=0,
        passed=0,
        failed=0,
        errors=0,
        skipped=0,
        output_truncated=output_truncated,
        output_bytes=output_bytes or len(output.encode("utf-8", errors="replace")),
        output_digest=_digest(output),
        output_tail=_tail(output),
        parse_warnings=list(parse_warnings or []),
        revision=revision,
        command=list(command or []),
    )


def _finish_report(report: TestRunReport, *, parse_ok: bool) -> TestRunReport:
    report.status = _derive_status(
        timed_out=report.timed_out,
        collection_error=report.collection_error,
        tests_collected=report.tests_collected,
        tests_run=report.tests_run,
        passed=report.passed,
        failed=report.failed,
        errors=report.errors,
        skipped=report.skipped,
        parse_ok=parse_ok,
    )
    # Stable, deterministic ordering makes reports and signatures reproducible.
    report.tests.sort(key=lambda item: item.test_id)
    report.failures.sort(key=lambda item: (item.test_id, item.failure_signature))
    return report


def parse_junit_xml(
    xml_path: str | Path,
    *,
    root: str | Path | None,
    framework: str = "pytest",
    output: str = "",
    command: list[str] | None = None,
    exit_code: int | None = None,
    timed_out: bool = False,
    output_truncated: bool = False,
    output_bytes: int = 0,
    revision: str | None = None,
    duration_seconds: float | None = None,
) -> TestRunReport:
    """Parse a pytest JUnit XML report and combine it with bounded output."""
    report = _base_report(
        framework=framework, root=root, output=output, command=command, exit_code=exit_code,
        timed_out=timed_out, output_truncated=output_truncated, output_bytes=output_bytes,
        revision=revision, duration_seconds=duration_seconds,
    )
    try:
        tree = ET.parse(str(xml_path))
    except (OSError, ET.ParseError) as exc:
        report.parse_warnings.append(f"JUnit XML unavailable or invalid: {type(exc).__name__}: {exc}")
        return report
    root_node = tree.getroot()
    cases = list(root_node.iter("testcase"))
    suite_times = [
        value for value in (
            _safe_float(node.get("time")) for node in root_node.iter("testsuite")
        ) if value is not None
    ]
    if report.duration_seconds is None and suite_times:
        report.duration_seconds = round(sum(suite_times), 6)

    for case in cases:
        classname = (case.get("classname") or "").strip()
        name = (case.get("name") or "").strip()
        test_id = f"{classname}::{name}" if classname else name
        test_id = _normalize_test_id(test_id)
        duration = _safe_float(case.get("time"))
        failure_node = next((child for child in case if child.tag.split("}")[-1] == "failure"), None)
        error_node = next((child for child in case if child.tag.split("}")[-1] == "error"), None)
        skipped_node = next((child for child in case if child.tag.split("}")[-1] == "skipped"), None)
        if failure_node is not None or error_node is not None:
            node = failure_node if failure_node is not None else error_node
            outcome = FAILED if failure_node is not None else ERROR
            text = node.text or ""
            message_hint = node.get("message")
            is_collection = bool(
                outcome == ERROR and (
                    not classname or name.endswith(".py") or "collection" in (message_hint or "").casefold()
                    or "importerror" in (message_hint or "").casefold()
                    or "modulenotfounderror" in (message_hint or "").casefold()
                )
            )
            report.collection_error |= is_collection
            failure = _make_failure(
                framework=framework, test_id=test_id, outcome=outcome, text=text,
                message_hint=message_hint, root=root, collection_error=is_collection,
            )
            report.failures.append(failure)
            report.tests.append(TestResult(test_id, outcome, duration, failure.message))
            if outcome == FAILED:
                report.failed += 1
            else:
                report.errors += 1
        elif skipped_node is not None:
            message = skipped_node.get("message") or (skipped_node.text or "").strip() or None
            report.skipped += 1
            report.tests.append(TestResult(test_id, SKIPPED, duration, message))
        else:
            report.passed += 1
            report.tests.append(TestResult(test_id, PASSED, duration, None))

    report.tests_collected = len(cases)
    report.tests_run = report.passed + report.failed + report.errors
    if not cases:
        report.parse_warnings.append("JUnit XML contains no test cases")
    return _finish_report(report, parse_ok=True)


def parse_pytest_output(
    output: str,
    *,
    root: str | Path | None,
    command: list[str] | None = None,
    exit_code: int | None = None,
    timed_out: bool = False,
    output_truncated: bool = False,
    output_bytes: int = 0,
    revision: str | None = None,
    duration_seconds: float | None = None,
) -> TestRunReport:
    """Fallback parser for pytest output when JUnit XML is unavailable."""
    report = _base_report(
        framework="pytest", root=root, output=output, command=command, exit_code=exit_code,
        timed_out=timed_out, output_truncated=output_truncated, output_bytes=output_bytes,
        revision=revision, duration_seconds=duration_seconds,
    )
    counts: dict[str, int] = {}
    for match in _PYTEST_COUNT_RE.finditer(output):
        kind = match.group("kind").lower()
        if kind == "errors":
            kind = "error"
        counts[kind] = _safe_int(match.group("count"))
    report.passed = counts.get("passed", 0)
    report.failed = counts.get("failed", 0)
    report.errors = counts.get("error", 0)
    report.skipped = counts.get("skipped", 0)
    collected_match = re.search(r"\bcollected\s+(\d+)\s+items?\b", output, re.I)
    if collected_match:
        report.tests_collected = _safe_int(collected_match.group(1))
    else:
        report.tests_collected = report.passed + report.failed + report.errors + report.skipped
    report.tests_run = report.passed + report.failed + report.errors
    report.collection_error = bool(_COLLECTION_RE.search(output)) or (
        exit_code in {2, 3, 4} and report.tests_collected == 0
    )
    summary_match = re.search(r"\b(\d+(?:\.\d+)?)s\b", output)
    if report.duration_seconds is None and summary_match:
        report.duration_seconds = _safe_float(summary_match.group(1))

    for match in _PYTEST_FAILED_RE.finditer(output):
        test_id = _normalize_test_id(match.group("id"))
        message_hint = match.group("message")
        outcome = ERROR if match.group("outcome") == "ERROR" else FAILED
        # The text fallback cannot reliably reconstruct a full traceback block.
        failure = _make_failure(
            framework="pytest", test_id=test_id, outcome=outcome, text="",
            message_hint=message_hint, root=root,
        )
        report.failures.append(failure)
        report.tests.append(TestResult(test_id, outcome, None, failure.message))
    if report.failures:
        report.tests_collected = max(report.tests_collected, len(report.failures))
        if not counts:
            report.failed = sum(failure.outcome == FAILED for failure in report.failures)
            report.errors = sum(failure.outcome == ERROR for failure in report.failures)
            report.tests_run = report.passed + report.failed + report.errors
    parse_ok = bool(counts) or bool(report.failures) or report.collection_error or "no tests ran" in output.casefold()
    if not parse_ok:
        report.parse_warnings.append("No recognizable pytest summary or failure lines")
    if len(report.tests) < report.tests_collected:
        report.parse_warnings.append(
            f"Only {len(report.tests)} of {report.tests_collected} test outcomes were recoverable from text output"
        )
    return _finish_report(report, parse_ok=parse_ok)


def _unittest_status(value: str) -> tuple[str, str | None]:
    cleaned = value.strip()
    lowered = cleaned.casefold()
    if lowered == "ok":
        return PASSED, None
    if lowered == "fail":
        return FAILED, None
    if lowered == "error":
        return ERROR, None
    if lowered.startswith("skipped"):
        reason = cleaned[len("skipped"):].strip()
        return SKIPPED, reason or None
    if lowered == "expected failure":
        return SKIPPED, "expected failure"
    if lowered == "unexpected success":
        return FAILED, "unexpected success"
    return UNKNOWN, cleaned or None


def parse_unittest_output(
    output: str,
    *,
    root: str | Path | None,
    command: list[str] | None = None,
    exit_code: int | None = None,
    timed_out: bool = False,
    output_truncated: bool = False,
    output_bytes: int = 0,
    revision: str | None = None,
    duration_seconds: float | None = None,
) -> TestRunReport:
    """Parse ``python -m unittest discover -v`` output deterministically."""
    report = _base_report(
        framework="unittest", root=root, output=output, command=command, exit_code=exit_code,
        timed_out=timed_out, output_truncated=output_truncated, output_bytes=output_bytes,
        revision=revision, duration_seconds=duration_seconds,
    )
    lines = output.replace("\r\n", "\n").splitlines()
    seen: dict[str, TestResult] = {}
    block_indices: list[int] = []
    for index, line in enumerate(lines):
        match = _UNITTEST_TEST_RE.match(line)
        if match:
            test_id = _normalize_test_id(match.group("id"))
            outcome, message = _unittest_status(match.group("status"))
            if test_id in seen:
                if seen[test_id].outcome != outcome:
                    seen[test_id].outcome = outcome
                    seen[test_id].message = message
            else:
                seen[test_id] = TestResult(test_id, outcome, None, message)
        if _UNITTEST_BLOCK_RE.match(line):
            block_indices.append(index)

    for position, start in enumerate(block_indices):
        end = block_indices[position + 1] if position + 1 < len(block_indices) else len(lines)
        header = _UNITTEST_BLOCK_RE.match(lines[start])
        if not header:
            continue
        kind = header.group("kind")
        test_id = _normalize_test_id(header.group("id"))
        block_text = "\n".join(lines[start:end])
        # Stop at the summary separator if a later block is not present.
        summary_index = block_text.find("\n----------------------------------------------------------------------\nRan ")
        if summary_index > 0:
            block_text = block_text[:summary_index]
        is_collection = "_FailedTest" in header.group("id") or "unittest.loader._FailedTest" in block_text
        report.collection_error |= is_collection
        failure = _make_failure(
            framework="unittest", test_id=test_id, outcome=FAILED if kind == "FAIL" else ERROR,
            text=block_text, message_hint=None, root=root, collection_error=is_collection,
        )
        report.failures.append(failure)
        if test_id in seen:
            seen[test_id].outcome = failure.outcome
            seen[test_id].message = failure.message
        else:
            seen[test_id] = TestResult(test_id, failure.outcome, None, failure.message)

    report.tests = list(seen.values())
    report.passed = sum(test.outcome == PASSED for test in report.tests)
    report.failed = sum(test.outcome == FAILED for test in report.tests)
    report.errors = sum(test.outcome == ERROR for test in report.tests)
    report.skipped = sum(test.outcome == SKIPPED for test in report.tests)
    report.tests_collected = len(report.tests)

    summary_match = _SUMMARY_RE.search(output)
    if summary_match:
        reported_count = _safe_int(summary_match.group("count"))
        report.tests_collected = max(report.tests_collected, reported_count)
        if report.duration_seconds is None:
            report.duration_seconds = _safe_float(summary_match.group("seconds"))
        report.parse_warnings.append(
            f"unittest summary reports {reported_count} tests; {len(report.tests)} outcomes recovered"
        ) if reported_count > len(report.tests) else None
    failed_match = re.search(r"\bFAILED\s*\((?P<body>[^)]*)\)", output, re.I)
    if failed_match:
        body = failed_match.group("body")
        for key, field_name in (("failures", "failed"), ("errors", "errors"), ("skipped", "skipped")):
            count_match = re.search(rf"\b{key}=(\d+)", body)
            if count_match:
                setattr(report, field_name, _safe_int(count_match.group(1)))
        # If the summary reports counts but individual test lines were lost to
        # output truncation, keep a consistent collected total.
        report.tests_collected = max(report.tests_collected,
                                     report.passed + report.failed + report.errors + report.skipped)
    elif re.search(r"^OK\b", output, re.M):
        report.failed = 0
        report.errors = 0
        ok_match = re.search(r"\bOK\s*\((?P<body>[^)]*)\)", output)
        if ok_match:
            skipped_match = re.search(r"\bskipped=(\d+)", ok_match.group("body"))
            if skipped_match:
                report.skipped = _safe_int(skipped_match.group(1))
        report.tests_collected = max(report.tests_collected,
                                     report.passed + report.failed + report.errors + report.skipped)
        if report.tests_collected == 0 and report.passed == 0:
            report.parse_warnings.append("unittest reported OK without recoverable test cases")
    report.tests_run = report.passed + report.failed + report.errors
    parse_ok = bool(summary_match or failed_match or report.tests)
    if not parse_ok:
        report.parse_warnings.append("No recognizable unittest test lines or summary")
    return _finish_report(report, parse_ok=parse_ok)


def build_test_report(
    *,
    framework: str,
    output: str,
    root: str | Path | None,
    command: list[str] | None = None,
    exit_code: int | None = None,
    timed_out: bool = False,
    output_truncated: bool = False,
    output_bytes: int = 0,
    revision: str | None = None,
    duration_seconds: float | None = None,
    junit_xml_path: str | Path | None = None,
) -> TestRunReport:
    """Build the best available report for a completed test invocation."""
    if framework == "pytest" and junit_xml_path is not None and Path(junit_xml_path).is_file():
        try:
            return parse_junit_xml(
                junit_xml_path, root=root, framework="pytest", output=output, command=command,
                exit_code=exit_code, timed_out=timed_out, output_truncated=output_truncated,
                output_bytes=output_bytes, revision=revision, duration_seconds=duration_seconds,
            )
        except (OSError, ET.ParseError) as exc:
            # Fall through to text parsing while preserving the XML problem.
            xml_warning = f"JUnit XML parse failed: {type(exc).__name__}: {exc}"
        else:
            xml_warning = ""
    else:
        xml_warning = ""
    if framework == "pytest":
        report = parse_pytest_output(
            output, root=root, command=command, exit_code=exit_code, timed_out=timed_out,
            output_truncated=output_truncated, output_bytes=output_bytes, revision=revision,
            duration_seconds=duration_seconds,
        )
    elif framework == "unittest":
        report = parse_unittest_output(
            output, root=root, command=command, exit_code=exit_code, timed_out=timed_out,
            output_truncated=output_truncated, output_bytes=output_bytes, revision=revision,
            duration_seconds=duration_seconds,
        )
    else:
        raise ValueError(f"Unsupported test framework: {framework}")
    if xml_warning:
        report.parse_warnings.insert(0, xml_warning)
    return report
