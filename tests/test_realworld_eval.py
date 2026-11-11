"""Preparation plumbing tests; synthetic archive fixtures are not agent benchmarks."""
from __future__ import annotations

import io
import json
from pathlib import Path
import subprocess
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from scripts import prepare_realworld_eval as prep

REAL_WORLD_ACCEPTANCE = prep.SUITE / "acceptance"


class RealWorldPreparationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="mda-preparation-test-")
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def archive(self, entries=None, name="source.tar.gz"):
        archive = self.root / name
        with tarfile.open(archive, "w:gz") as bundle:
            for filename, value, kind in entries or [("source/LICENSE", b"fixture license", "file"),
                                                     ("source/module.py", b"VALUE = 1\n", "file")]:
                item = tarfile.TarInfo(filename)
                if kind == "link":
                    item.type = tarfile.SYMTYPE
                    item.linkname = "../../outside"
                    bundle.addfile(item)
                else:
                    item.size = len(value)
                    bundle.addfile(item, io.BytesIO(value))
        source = {"archive_sha256": prep.sha256(archive), "archive_prefix": "source",
                  "license_path": "LICENSE", "archive_url": "https://codeload.github.com/example/example/tar.gz/fixed"}
        return archive, source

    def test_verified_extraction_keeps_source_and_license(self):
        archive, source = self.archive()
        target = self.root / "extracted"
        prep.extract_verified(archive, target, source)
        self.assertEqual((target / "module.py").read_text(), "VALUE = 1\n")
        self.assertTrue((target / "LICENSE").is_file())

    def test_checksum_mismatch_stops_before_extraction(self):
        archive, source = self.archive()
        archive.write_bytes(archive.read_bytes() + b"tampered")
        with self.assertRaisesRegex(ValueError, "SHA256 mismatch"):
            prep.extract_verified(archive, self.root / "candidate", source)
        self.assertFalse((self.root / "candidate").exists())

    def test_traversal_links_duplicates_and_device_names_rejected(self):
        cases = [
            [("source/../outside", b"x", "file")],
            [("/source/absolute", b"x", "file")],
            [("other/file.py", b"x", "file")],
            [("source/link", b"", "link")],
            [("source/a", b"1", "file"), ("source/A", b"2", "file")],
            [("source/NUL.txt", b"x", "file")],
            [("source/unsafe:stream", b"x", "file")],
        ]
        for index, entries in enumerate(cases):
            with self.subTest(case=index):
                archive, source = self.archive(entries, f"bad-{index}.tar.gz")
                with self.assertRaises(ValueError):
                    prep.extract_verified(archive, self.root / f"bad-{index}", source)
        self.assertFalse((self.root / "outside").exists())

    def test_extraction_limits_and_license_requirement(self):
        archive, source = self.archive()
        with patch.object(prep, "MAX_EXTRACTED_BYTES", 1):
            with self.assertRaisesRegex(ValueError, "bounds"):
                prep.extract_verified(archive, self.root / "too-large", source)
        archive, source = self.archive([("source/module.py", b"x", "file")], "unlicensed.tar.gz")
        with self.assertRaisesRegex(ValueError, "license"):
            prep.extract_verified(archive, self.root / "unlicensed", source)

    def suite(self):
        suite = self.root / "suite"
        suite.mkdir()
        acceptance = suite / "acceptance"
        acceptance.mkdir()
        (acceptance / "test_example.py").write_text("import unittest\n", encoding="utf-8")
        archive, source = self.archive()
        source.update({"revision": "f" * 40, "repo_url": "https://github.com/example/example", "license": "MIT"})
        (suite / "sources.lock.json").write_text(json.dumps({"version": 1, "sources": {"fixture": source}}))
        tasks = {"version": 1, "tasks": [{"id": "fixture-task", "source_id": "fixture", "task_type": "feature",
                                          "question": "Fixture plumbing only", "task_origin": "Unit-test fixture, not real benchmark",
                                          "acceptance": {"source": "acceptance", "runner": "unittest", "target": "evaluation_tests"}}]}
        (suite / "tasks.json").write_text(json.dumps(tasks))
        output = self.root / "output"
        (output / "downloads").mkdir(parents=True)
        (output / "downloads/fixture.tar.gz").write_bytes(archive.read_bytes())
        return suite, output

    def test_prepare_is_offline_idempotent_and_keeps_oracle_outside_repo(self):
        suite, output = self.suite()
        with patch.object(prep, "SUITE", suite), patch.object(prep, "urlopen", side_effect=AssertionError("No network")):
            first = prep.prepare(output)
            before = first.read_bytes()
            self.assertEqual(prep.prepare(output).read_bytes(), before)
        tasks = json.loads(first.read_text())["tasks"]
        repo = Path(tasks[0]["repo"])
        self.assertFalse((repo / "evaluation_tests").exists())
        self.assertFalse((repo / "reference_solutions.py").exists())
        self.assertFalse(Path(tasks[0]["acceptance"]["source"]).is_relative_to(repo))
        self.assertEqual(json.loads((output / "provenance.json").read_text())[0]["source_mutations"], [])

    def test_prepare_refuses_existing_modified_repository(self):
        suite, output = self.suite()
        with patch.object(prep, "SUITE", suite):
            prep.prepare(output)
            module = output / "repos/fixture-task/module.py"
            module.write_text("USER_CHANGE = True\n")
            with self.assertRaisesRegex(ValueError, "repository changed"):
                prep.prepare(output)
            self.assertEqual(module.read_text(), "USER_CHANGE = True\n")

    def test_offline_missing_cache_does_not_download(self):
        suite, _ = self.suite()
        with patch.object(prep, "SUITE", suite), patch.object(prep, "download", side_effect=AssertionError("Not authorized")):
            with self.assertRaisesRegex(ValueError, "--download"):
                prep.prepare(self.root / "empty-output")

    def test_timeout_is_reported_and_credentials_are_not_forwarded(self):
        error = subprocess.TimeoutExpired(["python"], 1, output=b"test started")
        with patch.dict("os.environ", {"OPENAI_API_KEY": "should-not-leak"}), \
             patch.object(prep.subprocess, "run", side_effect=error) as run:
            result = prep.run_command(self.root, ["-m", "unittest"])
        self.assertFalse(result["passed"])
        self.assertTrue(result["timed_out"])
        self.assertNotIn("OPENAI_API_KEY", run.call_args.kwargs["env"])

    @unittest.skipUnless(REAL_WORLD_ACCEPTANCE.is_dir(), "evaluator-only acceptance tests are not published")
    def test_tracked_suite_has_three_types_and_locked_sources(self):
        sources = json.loads((prep.SUITE / "sources.lock.json").read_text())["sources"]
        tasks = json.loads((prep.SUITE / "tasks.json").read_text())["tasks"]
        self.assertEqual({task["task_type"] for task in tasks}, {"feature", "fix", "refactor"})
        self.assertEqual(len(sources), 2)
        for task in tasks:
            source = sources[task["source_id"]]
            self.assertRegex(source["revision"], r"^[a-f0-9]{40}$")
            self.assertRegex(source["archive_sha256"], r"^[a-f0-9]{64}$")
            self.assertEqual(task["revision"], source["revision"])
            self.assertEqual(task["license"], source["license"])
            self.assertIn("Locally authored", task["task_origin"])
            self.assertTrue((prep.SUITE / task["acceptance"]["source"]).is_dir())


if __name__ == "__main__":
    unittest.main()
