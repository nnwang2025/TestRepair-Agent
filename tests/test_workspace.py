"""Behavioral coverage for staging, transactional delivery, and stale patches."""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from src.runtime.workspace import Workspace, WorkspaceError, StalePatchError


class WorkspaceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="mda-workspace-test-")
        self.addCleanup(self.temporary.cleanup)
        self.project = Path(self.temporary.name) / "project"
        self.project.mkdir()

    def write(self, relative: str, data: bytes) -> Path:
        target = self.project / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return target

    def workspace(self) -> Workspace:
        result = Workspace(str(self.project))
        self.addCleanup(result.close)
        return result

    def test_stages_uncommitted_content_and_keeps_original_unchanged(self) -> None:
        self.write("src/app.py", b"value = 'uncommitted'\r\n")
        self.write("untracked.py", b"NEW = True\n")
        workspace = self.workspace()
        self.assertFalse(workspace.root.is_relative_to(self.project))
        self.assertEqual((workspace.root / "src/app.py").read_bytes(), b"value = 'uncommitted'\r\n")
        (workspace.root / "src/app.py").write_bytes(b"value = 'candidate'\r\n")
        self.assertEqual((self.project / "src/app.py").read_bytes(), b"value = 'uncommitted'\r\n")
        self.assertEqual((workspace.root / "untracked.py").read_bytes(), b"NEW = True\n")

    def test_known_runtime_artifacts_and_secret_files_are_not_managed(self) -> None:
        excluded = [".git/config", ".venv/bin/python", ".env", ".env.example", ".tmp-run/state.json",
                    ".pytest_cache/state", "src/__pycache__/app.pyc", ".minidevagent/history.json",
                    "results.log", ".coverage", "coverage.xml", "build/lib/app.py"]
        for name in excluded:
            self.write(name, b"excluded")
        self.write("tests/fixtures/source.json", b"{}")
        self.write("pyproject.toml", b"[tool.project]\n")
        workspace = self.workspace()
        for name in excluded:
            self.assertFalse((workspace.root / name).exists(), name)
        (workspace.root / ".coverage.new").write_bytes(b"coverage")
        (workspace.root / "tests/new_test.py").write_bytes(b"assert True\n")
        self.assertEqual([change["file"] for change in workspace.changes()], ["tests/new_test.py"])
        self.assertTrue((workspace.root / "tests/fixtures/source.json").exists())

    def test_create_edit_delete_apply_preserves_bytes_and_backups(self) -> None:
        self.write("edit.py", b"x = 1\r\n")
        self.write("delete.py", b"obsolete = True\n")
        self.write("manifest.json", b'{"source": true}\r\n')
        workspace = self.workspace()
        (workspace.root / "edit.py").write_bytes(b"x = 2\r\n")
        (workspace.root / "delete.py").unlink()
        (workspace.root / "manifest.json").write_bytes(b'{"source": false}\r\n')
        (workspace.root / "new").mkdir()
        (workspace.root / "new/module.py").write_bytes(b"y = 3\n")
        exported = json.loads(json.dumps(workspace.export_patch("Batch")))
        result = Workspace.apply(str(self.project), exported)
        self.assertTrue(result["applied"])
        self.assertEqual((self.project / "edit.py").read_bytes(), b"x = 2\r\n")
        self.assertEqual((self.project / "new/module.py").read_bytes(), b"y = 3\n")
        self.assertFalse((self.project / "delete.py").exists())
        backup = Path(result["backup_dir"])
        self.assertEqual((backup / "files/edit.py").read_bytes(), b"x = 1\r\n")
        self.assertEqual((backup / "files/delete.py").read_bytes(), b"obsolete = True\n")
        self.assertEqual((backup / "files/manifest.json").read_bytes(), b'{"source": true}\r\n')
        self.assertEqual(json.loads((backup / "manifest.json").read_text())["summary"], "Batch")

    def test_stale_file_rejects_entire_batch(self) -> None:
        self.write("a.py", b"a = 1\n")
        self.write("b.py", b"b = 1\n")
        workspace = self.workspace()
        (workspace.root / "a.py").write_bytes(b"a = 2\n")
        (workspace.root / "b.py").write_bytes(b"b = 2\n")
        exported = workspace.export_patch()
        self.write("b.py", b"b = 'user edit'\n")
        with self.assertRaises(StalePatchError):
            Workspace.apply(str(self.project), exported)
        self.assertEqual((self.project / "a.py").read_bytes(), b"a = 1\n")
        self.assertEqual((self.project / "b.py").read_bytes(), b"b = 'user edit'\n")

    def test_unchanged_dependency_edit_or_addition_invalidates_patch(self) -> None:
        self.write("app.py", b"x = 1\n")
        self.write("config.toml", b"setting = 1\n")
        for kind in ("edit", "add", "delete"):
            with self.subTest(kind=kind):
                workspace = self.workspace()
                (workspace.root / "app.py").write_bytes(b"x = 2\n")
                exported = workspace.export_patch()
                if kind == "edit":
                    self.write("config.toml", b"setting = 2\n")
                elif kind == "add":
                    self.write("new_dependency.py", b"VALUE = 1\n")
                else:
                    (self.project / "config.toml").unlink()
                with self.assertRaises(StalePatchError):
                    Workspace.apply(str(self.project), exported)
                self.assertEqual((self.project / "app.py").read_bytes(), b"x = 1\n")

    def test_runtime_outputs_do_not_make_source_patch_stale(self) -> None:
        self.write("app.py", b"x = 1\n")
        workspace = self.workspace()
        (workspace.root / "app.py").write_bytes(b"x = 2\n")
        exported = workspace.export_patch()
        self.write("__pycache__/app.pyc", b"bytecode")
        self.write(".pytest_cache/results", b"pass")
        self.assertTrue(Workspace.apply(str(self.project), exported)["applied"])

    def test_rejects_escape_and_metadata_patch_paths(self) -> None:
        self.write("app.py", b"x = 1\n")
        workspace = self.workspace()
        (workspace.root / "app.py").write_bytes(b"x = 2\n")
        exported = workspace.export_patch()
        invalid = ["../outside.py", "/outside.py", "C:/outside.py", "a/../../outside.py",
                   "a\\outside.py", "a//b.py", "./app.py", ".git/config", ".env", ".minidevagent/state",
                   "app.py:stream", "CON", "test./file.py", "file.py "]
        for name in invalid:
            with self.subTest(path=name):
                candidate = copy.deepcopy(exported)
                candidate["changes"][0]["file"] = name
                with self.assertRaises(WorkspaceError):
                    Workspace.apply(str(self.project), candidate)
        self.assertEqual((self.project / "app.py").read_bytes(), b"x = 1\n")

    def test_rejects_unsafe_patch_id_and_wrong_project(self) -> None:
        workspace = self.workspace()
        exported = workspace.export_patch()
        exported["patch_id"] = "../escape"
        with self.assertRaises(WorkspaceError):
            Workspace.apply(str(self.project), exported)
        exported = workspace.export_patch()
        exported["project_root"] = str(self.project.parent)
        with self.assertRaises(WorkspaceError):
            Workspace.apply(str(self.project), exported)

    def test_changed_payload_cannot_reuse_verified_revision(self) -> None:
        self.write("app.py", b"x = 1\n")
        workspace = self.workspace()
        (workspace.root / "app.py").write_bytes(b"x = 2\n")
        exported = workspace.export_patch()
        exported["changes"][0]["new_code"] = "x = 999\n"
        with self.assertRaisesRegex(WorkspaceError, "disagree"):
            Workspace.apply(str(self.project), exported)
        data = b"x = 999\n"
        exported["changes"][0]["new_bytes"] = base64.b64encode(data).decode("ascii")
        exported["changes"][0]["new_sha256"] = hashlib.sha256(data).hexdigest()
        from src.runtime.workspace import _diff
        exported["changes"][0]["diff"] = _diff("app.py", b"x = 1\n", data)
        exported["diff"] = exported["changes"][0]["diff"]
        with self.assertRaisesRegex(WorkspaceError, "revision"):
            Workspace.apply(str(self.project), exported)

    def test_misleading_diff_is_rejected(self):
        self.write("app.py", b"x = 1")
        workspace = self.workspace()
        (workspace.root / "app.py").write_bytes(b"x = 2")
        exported = workspace.export_patch()
        self.assertIn("\\ No newline at end of file", exported["diff"])
        exported["diff"] = "harmless-looking diff"
        with self.assertRaisesRegex(WorkspaceError, "diff"):
            Workspace.apply(str(self.project), exported)

    def test_rollback_preserves_concurrent_user_edit(self):
        self.write("a.py", b"x = 1\n")
        self.write("z.py", b"z = 1\n")
        workspace = self.workspace()
        (workspace.root / "a.py").write_bytes(b"x = 2\n")
        (workspace.root / "z.py").write_bytes(b"z = 2\n")
        exported = workspace.export_patch()
        original_write = Workspace._write_atomic

        def concurrent_edit(target, data, mode):
            if target.name == "z.py":
                (self.project / "a.py").write_bytes(b"user change\n")
                raise OSError("disk failure after concurrent edit")
            original_write(target, data, mode)

        with patch.object(Workspace, "_write_atomic", side_effect=concurrent_edit):
            with self.assertRaisesRegex(WorkspaceError, "rollback was incomplete"):
                Workspace.apply(str(self.project), exported)
        self.assertEqual((self.project / "a.py").read_bytes(), b"user change\n")
        self.assertEqual((self.project / "z.py").read_bytes(), b"z = 1\n")

    def test_binary_and_empty_file_changes_are_lossless(self) -> None:
        self.write("fixture.bin", b"\xff\x00\xfe\r\n")
        self.write("empty.txt", b"")
        workspace = self.workspace()
        (workspace.root / "fixture.bin").write_bytes(b"\xfd\x00\xfe\r\n")
        (workspace.root / "empty.txt").unlink()
        (workspace.root / "new_empty.txt").write_bytes(b"")
        exported = json.loads(json.dumps(workspace.export_patch(), ensure_ascii=False))
        self.assertIn("Binary files", exported["diff"])
        Workspace.apply(str(self.project), exported)
        self.assertEqual((self.project / "fixture.bin").read_bytes(), b"\xfd\x00\xfe\r\n")
        self.assertFalse((self.project / "empty.txt").exists())
        self.assertEqual((self.project / "new_empty.txt").read_bytes(), b"")

    def test_failed_apply_restores_edits_deletions_and_new_files(self) -> None:
        self.write("a_edit.py", b"a = 1\r\n")
        self.write("b_delete.py", b"b = 1\n")
        workspace = self.workspace()
        (workspace.root / "a_edit.py").write_bytes(b"a = 2\r\n")
        (workspace.root / "b_delete.py").unlink()
        (workspace.root / "c_new").mkdir()
        (workspace.root / "c_new/module.py").write_bytes(b"c = 1\n")
        (workspace.root / "z_fail.py").write_bytes(b"z = 1\n")
        exported = workspace.export_patch()
        original_write = Workspace._write_atomic

        def failing_write(target: Path, data: bytes, mode: int) -> None:
            if target.name == "z_fail.py":
                # Include the hard case where an OS/library failure follows the write.
                target.write_bytes(data)
                raise OSError("simulated disk failure")
            original_write(target, data, mode)

        with patch.object(Workspace, "_write_atomic", side_effect=failing_write):
            with self.assertRaisesRegex(WorkspaceError, "rolled back"):
                Workspace.apply(str(self.project), exported)
        self.assertEqual((self.project / "a_edit.py").read_bytes(), b"a = 1\r\n")
        self.assertEqual((self.project / "b_delete.py").read_bytes(), b"b = 1\n")
        self.assertFalse((self.project / "c_new").exists())
        self.assertFalse((self.project / "z_fail.py").exists())

    def test_revision_changes_with_managed_files_but_ignores_generated_cache(self) -> None:
        self.write("app.py", b"x = 1\n")
        workspace = self.workspace()
        before = workspace.revision()
        (workspace.root / "__pycache__").mkdir()
        (workspace.root / "__pycache__/app.pyc").write_bytes(b"generated")
        self.assertEqual(workspace.revision(), before)
        (workspace.root / "app.py").write_bytes(b"x = 2\n")
        self.assertNotEqual(workspace.revision(), before)
        self.assertEqual(workspace.revision(), workspace.export_patch()["candidate_revision"])

    def test_explicit_snapshot_size_and_count_errors(self) -> None:
        self.write("a.py", b"x = 1\n")
        self.write("b.py", b"x = 2\n")
        for attribute, limit in [("MAX_FILES", 1), ("MAX_BYTES", 1), ("MAX_FILE_BYTES", 1)]:
            with self.subTest(limit=attribute), patch.object(Workspace, attribute, limit):
                with self.assertRaises(WorkspaceError):
                    Workspace(str(self.project))

    def test_symbolic_links_are_excluded_and_cannot_be_patch_targets(self) -> None:
        outside = Path(self.temporary.name) / "outside"
        outside.mkdir()
        (outside / "secret.py").write_bytes(b"SECRET = 1\n")
        link = self.project / "linked"
        try:
            link.symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"Symlinks unavailable: {exc}")
        workspace = self.workspace()
        self.assertFalse((workspace.root / "linked").exists())
        (workspace.root / "linked").mkdir()
        (workspace.root / "linked/secret.py").write_bytes(b"SECRET = 2\n")
        with self.assertRaisesRegex(WorkspaceError, "link|junction"):
            Workspace.apply(str(self.project), workspace.export_patch())
        self.assertEqual((outside / "secret.py").read_bytes(), b"SECRET = 1\n")

    def test_concurrent_applications_serialize_and_only_one_can_succeed(self) -> None:
        self.write("app.py", b"x = 1\n")
        workspace = self.workspace()
        (workspace.root / "app.py").write_bytes(b"x = 2\n")
        exported = workspace.export_patch()
        outcomes = []
        barrier = threading.Barrier(2)

        def run() -> None:
            barrier.wait(timeout=5)
            try:
                outcomes.append(Workspace.apply(str(self.project), copy.deepcopy(exported))["status"])
            except StalePatchError:
                outcomes.append("stale")

        threads = [threading.Thread(target=run) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive())
        self.assertCountEqual(outcomes, ["applied", "stale"])

    def test_context_manager_cleans_up_and_closed_workspace_is_not_reused(self) -> None:
        with Workspace(str(self.project)) as workspace:
            stage = workspace.root.parent
            self.assertTrue(stage.exists())
        self.assertFalse(stage.exists())
        with self.assertRaises(WorkspaceError):
            workspace.revision()
        workspace.close()


if __name__ == "__main__":
    unittest.main()
