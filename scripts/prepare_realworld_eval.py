"""Prepare checksum-locked real Python repositories; no model calls.

Downloaded snapshots live in ignored eval-results. --verify runs independent
unittest acceptance against baseline/reference copies and upstream smoke tests.
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from typing import Any
from urllib.request import urlopen


ROOT = Path(__file__).resolve().parents[1]
SUITE = ROOT / "evals/real_world"
DEFAULT_OUTPUT = ROOT / "eval-results/real-world"
MAX_ARCHIVE_BYTES = 20 * 1024 * 1024
MAX_EXTRACTED_BYTES = 100 * 1024 * 1024


def _linked(path: Path) -> bool:
    return path.is_symlink() or getattr(path, "is_junction", lambda: False)()


def _directory_path(path: Path) -> Path:
    absolute = path.absolute()
    if any(_linked(item) for item in (absolute, *absolute.parents)):
        raise ValueError("Preparation paths cannot traverse links or junctions")
    if absolute.exists() and not absolute.is_dir():
        raise ValueError("Expected a directory")
    return absolute.resolve()


def sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(65536), b""):
            digest.update(block)
    return digest.hexdigest()


def archive_verified(path: Path, expected: str) -> None:
    if not path.is_file() or _linked(path) or path.stat().st_size > MAX_ARCHIVE_BYTES:
        raise ValueError("Expected a regular archive within the download size limit")
    if sha256(path) != expected:
        raise ValueError(f"Archive SHA256 mismatch: {path.name}")


def download(source: dict[str, Any], archive: Path) -> None:
    url = source["archive_url"]
    if not url.startswith("https://codeload.github.com/"):
        raise ValueError("Only locked official GitHub codeload archives are supported")
    # A partial download is never used as the authoritative cache entry.
    with tempfile.NamedTemporaryFile(dir=archive.parent, suffix=".download", delete=False) as stream:
        partial = Path(stream.name)
        try:
            with urlopen(url, timeout=45) as response:
                total = 0
                for block in iter(lambda: response.read(65536), b""):
                    total += len(block)
                    if total > MAX_ARCHIVE_BYTES:
                        raise ValueError("Download exceeds archive size limit")
                    stream.write(block)
            stream.close()
            archive_verified(partial, source["archive_sha256"])
            partial.replace(archive)
        finally:
            stream.close()
            partial.unlink(missing_ok=True)


def extract_verified(archive: Path, destination: Path, source: dict[str, Any]) -> None:
    """Extract only ordinary members beneath the exact locked archive prefix."""
    archive_verified(archive, source["archive_sha256"])
    destination = _directory_path(destination)
    destination.mkdir(parents=True, exist_ok=False)
    total, count, seen = 0, 0, set()
    with tarfile.open(archive, "r:gz") as bundle:
        for member in bundle:
            path = PurePosixPath(member.name)
            if (path.is_absolute() or ".." in path.parts or not path.parts
                    or path.parts[0] != source["archive_prefix"] or "\\" in member.name):
                raise ValueError("Archive member escapes the locked source root")
            parts = path.parts[1:]
            if not parts:
                if not member.isdir():
                    raise ValueError("Archive root must be a directory")
                continue
            if any(any(c in part for c in ':<>"|?*') or part.endswith((".", " "))
                   or any(ord(c) < 32 for c in part)
                   or re.fullmatch(r"(?i)(con|prn|aux|nul|com[1-9]|lpt[1-9])", part.split(".")[0])
                   for part in parts):
                raise ValueError("Unsafe archive path")
            key = "/".join(parts).casefold()
            if key in seen:
                raise ValueError("Duplicate or case-colliding archive member")
            seen.add(key)
            if not member.isdir() and not member.isfile():
                raise ValueError("Linked/special archive entries are not allowed")
            target = destination.joinpath(*parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            total += member.size
            count += 1
            if total > MAX_EXTRACTED_BYTES or count > 10000 or member.size > 10 * 1024 * 1024:
                raise ValueError("Archive extraction exceeds bounds")
            target.parent.mkdir(parents=True, exist_ok=True)
            with bundle.extractfile(member) as incoming, target.open("xb") as outgoing:
                shutil.copyfileobj(incoming, outgoing, length=65536)
    if not (destination / source["license_path"]).is_file():
        raise ValueError("Upstream license file is absent")


def tree_hash(root: Path) -> str:
    root = _directory_path(root)
    entries = {}
    for path in sorted(root.rglob("*")):
        if _linked(path):
            raise ValueError("Prepared repositories cannot contain links")
        if path.is_file() and "__pycache__" not in path.parts:
            entries[path.relative_to(root).as_posix()] = sha256(path)
    return hashlib.sha256(json.dumps(entries, sort_keys=True).encode()).hexdigest()


def prepare(output: Path = DEFAULT_OUTPUT, *, allow_download: bool = False) -> Path:
    output = _directory_path(output)
    output.mkdir(parents=True, exist_ok=True)
    cache, repos = _directory_path(output / "downloads"), _directory_path(output / "repos")
    cache.mkdir(exist_ok=True)
    repos.mkdir(exist_ok=True)
    locks = json.loads((SUITE / "sources.lock.json").read_text(encoding="utf-8"))["sources"]
    manifest = json.loads((SUITE / "tasks.json").read_text(encoding="utf-8"))
    provenance = []
    with tempfile.TemporaryDirectory(prefix="prepare-", dir=output) as staging:
        for name, source in locks.items():
            archive = cache / f"{name}.tar.gz"
            if not archive.exists():
                if not allow_download:
                    raise ValueError(f"Missing {archive.name}; rerun with --download to fetch official locked source")
                download(source, archive)
            extract_verified(archive, Path(staging) / name, source)
        for task in manifest["tasks"]:
            source = locks[task["source_id"]]
            baseline = Path(staging) / task["source_id"]
            target = repos / task["id"]
            fingerprint = tree_hash(baseline)
            if target.exists():
                if tree_hash(target) != fingerprint:
                    raise ValueError(f"Prepared repository changed: {target}; use a new output directory")
            else:
                shutil.copytree(baseline, target)
            task["repo"] = str(target)
            task["acceptance"]["source"] = str((SUITE / task["acceptance"]["source"]).resolve())
            provenance.append({"task_id": task["id"], **source, "tree_sha256": fingerprint,
                               "source_mutations": [], "task_origin": task["task_origin"]})
    path = output / "tasks.json"
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    (output / "provenance.json").write_text(json.dumps(provenance, indent=2), encoding="utf-8")
    return path


def run_command(repo: Path, args: list[str], timeout: float = 45) -> dict[str, Any]:
    allowed = {"PATH", "SYSTEMROOT", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP", "LANG"}
    env = {key: value for key, value in os.environ.items() if key.upper() in allowed}
    env.update({"PYTHONPATH": str(repo), "PYTHONDONTWRITEBYTECODE": "1", "PYTHONIOENCODING": "utf-8",
                "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"})
    command = [sys.executable, "-B", *args]
    try:
        result = subprocess.run(command, cwd=repo, env=env, stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=timeout,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except subprocess.TimeoutExpired as exc:
        return {"passed": False, "returncode": None, "timed_out": True, "tests": None,
                "output": (exc.output or b"").decode("utf-8", errors="replace")[-12000:], "command": command}
    text = result.stdout.decode("utf-8", errors="replace")
    count = re.findall(r"Ran (\d+) tests?", text)
    return {"passed": result.returncode == 0, "returncode": result.returncode,
            "tests": int(count[-1]) if count else None, "output": text[-12000:], "command": command}


def verify(manifest: Path) -> dict[str, Any]:
    spec = importlib.util.spec_from_file_location("realworld_reference", SUITE / "reference_solutions.py")
    reference = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reference)
    tasks = json.loads(manifest.read_text(encoding="utf-8"))["tasks"]
    results = []
    for task in tasks:
        with tempfile.TemporaryDirectory(prefix="realworld-solvability-") as directory:
            baseline, candidate = Path(directory) / "baseline", Path(directory) / "reference"
            shutil.copytree(task["repo"], baseline)
            shutil.copytree(task["repo"], candidate)
            reference.apply_reference(task["id"], candidate)
            for root in (baseline, candidate):
                shutil.copytree(task["acceptance"]["source"], root / "evaluation_tests")
            command = ["-m", "unittest", "discover", "-s", "evaluation_tests", "-p", "test*.py", "-v"]
            original_check = run_command(baseline, command)
            reference_check = run_command(candidate, command)
            smoke_args = (["-m", "unittest", "tests.test_more.ChunkedTests", "-v"]
                          if task["source_id"] == "more-itertools"
                          else ["-m", "doctest", "-o", "NORMALIZE_WHITESPACE", "boltons/iterutils.py"])
            upstream = run_command(baseline, smoke_args)
            result = {"id": task["id"], "baseline_acceptance": original_check,
                      "reference_acceptance": reference_check, "upstream_smoke": upstream,
                      "no_model_calls": True}
            if task["task_type"] == "refactor":
                result["baseline_behavior"] = run_command(baseline, ["-m", "unittest", "discover", "-s",
                                                                     "evaluation_tests", "-p", "test_behavior.py", "-v"])
            result["valid"] = (not original_check["passed"] and bool(original_check["tests"])
                               and reference_check["passed"] and bool(reference_check["tests"])
                               and upstream["passed"] and result.get("baseline_behavior", {"passed": True})["passed"])
            results.append(result)
    report = {"suite": "real-world-small-v1", "python": sys.version, "no_model_calls": True,
              "all_valid": all(item["valid"] for item in results), "results": results,
              "note": "Baseline/reference solvability validation is not agent performance or upstream issue resolution."}
    (manifest.parent / "preparation-report.json").write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-root", type=Path, default=DEFAULT_OUTPUT)
    parser.add_argument("--download", action="store_true", help="download missing checksum-locked GitHub archives")
    parser.add_argument("--verify", action="store_true", help="execute trusted upstream smoke/held-out tests on temporary copies")
    args = parser.parse_args(argv)
    manifest = prepare(args.output_root, allow_download=args.download)
    print(f"Prepared manifest: {manifest}")
    if args.verify:
        report = verify(manifest)
        print(json.dumps({"all_valid": report["all_valid"], "tasks": len(report["results"]), "no_model_calls": True}))
        return 0 if report["all_valid"] else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
