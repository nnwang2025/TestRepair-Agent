"""Workspace checkpoint creation, immutability, restoration and conflicts.

All tests use a real temporary candidate tree.  The only injected failure is a
deliberate OSError from the atomic writer, used to prove restore errors report
the actual post-failure revision instead of claiming success.
"""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from src.runtime.workspace import (CheckpointConflict, CheckpointError,
                                   CheckpointRestoreError, Workspace)


class CheckpointTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="mda-checkpoint-test-")
        self.addCleanup(self.temporary.cleanup)
        self.project = Path(self.temporary.name) / "project"
        self.project.mkdir()
        self.write("pkg/a.py", b"a = 1\n")
        self.write("pkg/deleted.py", b"gone = False\n")
        self.write("docs/readme.txt", b"docs\n")
        self.workspace = Workspace(str(self.project))
        self.addCleanup(self.workspace.close)

    def write(self, relative: str, data: bytes) -> Path:
        target = self.project / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return target

    def test_checkpoint_restores_modified_added_and_deleted_files(self) -> None:
        checkpoint = self.workspace.create_checkpoint()
        original_revision = self.workspace.revision()
        self.assertEqual(checkpoint.revision, original_revision)
        (self.workspace.root / "pkg/a.py").write_bytes(b"a = 2\n")
        (self.workspace.root / "pkg/deleted.py").unlink()
        (self.workspace.root / "pkg/new.py").write_bytes(b"new = True\n")
        (self.workspace.root / "newdir").mkdir()
        (self.workspace.root / "newdir/empty").mkdir()

        restored = self.workspace.restore_checkpoint(
            checkpoint.checkpoint_id, expected_revision=self.workspace.revision())

        self.assertEqual(restored["status"], "restored")
        self.assertEqual(restored["revision"], original_revision)
        self.assertEqual((self.workspace.root / "pkg/a.py").read_bytes(), b"a = 1\n")
        self.assertEqual((self.workspace.root / "pkg/deleted.py").read_bytes(),
                         b"gone = False\n")
        self.assertFalse((self.workspace.root / "pkg/new.py").exists())
        self.assertFalse((self.workspace.root / "newdir/empty").exists())
        self.assertEqual(self.workspace.changes(), [])
        self.assertEqual((self.project / "pkg/a.py").read_bytes(), b"a = 1\n")

    def test_checkpoint_is_immutable_and_never_enters_patch_metadata(self) -> None:
        checkpoint = self.workspace.create_checkpoint()
        with self.assertRaises(TypeError):
            checkpoint.files["pkg/a.py"] = b"tampered"
        (self.workspace.root / "pkg/a.py").write_bytes(b"a = 3\n")

        patch = self.workspace.export_patch("attempt")
        encoded = json.dumps(patch)
        self.assertNotIn(checkpoint.checkpoint_id, encoded)
        self.assertNotIn("cp-", encoded)
        self.assertEqual([item["file"] for item in patch["changes"]], ["pkg/a.py"])
        self.assertFalse((self.workspace.root / checkpoint.checkpoint_id).exists())

    def test_external_change_is_rejected_without_overwriting_anything(self) -> None:
        checkpoint = self.workspace.create_checkpoint()
        (self.workspace.root / "pkg/a.py").write_bytes(b"attempt = 1\n")
        expected = self.workspace.revision()
        (self.workspace.root / "pkg/a.py").write_bytes(b"external = 2\n")
        (self.workspace.root / "external.py").write_bytes(b"x = 1\n")
        actual = self.workspace.revision()
        self.assertNotEqual(actual, expected)

        with self.assertRaises(CheckpointConflict) as raised:
            self.workspace.restore_checkpoint(checkpoint.checkpoint_id,
                                              expected_revision=expected)
        self.assertEqual(raised.exception.actual_revision, actual)
        self.assertEqual(raised.exception.expected_revision, expected)
        self.assertEqual((self.workspace.root / "pkg/a.py").read_bytes(),
                         b"external = 2\n")
        self.assertEqual((self.workspace.root / "external.py").read_bytes(), b"x = 1\n")

    def test_type_conflict_is_reported_before_restore(self) -> None:
        checkpoint = self.workspace.create_checkpoint()
        target = self.workspace.root / "pkg/a.py"
        target.unlink()
        target.mkdir()
        (target / "child.py").write_bytes(b"x = 1\n")

        with self.assertRaises(CheckpointConflict) as raised:
            self.workspace.restore_checkpoint(checkpoint.checkpoint_id)
        self.assertTrue(target.is_dir())
        self.assertEqual(raised.exception.actual_revision,
                         self.workspace.revision())

    def test_restore_failure_reports_actual_state_instead_of_success(self) -> None:
        checkpoint = self.workspace.create_checkpoint()
        (self.workspace.root / "pkg/a.py").write_bytes(b"changed = True\n")
        candidate_revision = self.workspace.revision()
        with patch.object(Workspace, "_write_atomic",
                          side_effect=OSError("simulated disk failure")):
            with self.assertRaises(CheckpointRestoreError) as raised:
                self.workspace.restore_checkpoint(
                    checkpoint.checkpoint_id, expected_revision=candidate_revision)
        self.assertEqual(raised.exception.checkpoint_id, checkpoint.checkpoint_id)
        self.assertEqual(raised.exception.actual_revision, candidate_revision)
        self.assertIn("simulated disk failure", raised.exception.cause or "")
        self.assertEqual((self.workspace.root / "pkg/a.py").read_bytes(),
                         b"changed = True\n")

    def test_checkpoint_integrity_is_verified(self) -> None:
        checkpoint = self.workspace.create_checkpoint()
        # Simulate in-memory corruption: replacement remains a read-only mapping.
        from types import MappingProxyType
        from dataclasses import replace
        corrupted = replace(checkpoint, files=MappingProxyType(
            {**dict(checkpoint.files), "pkg/a.py": b"corrupt\n"}))
        self.workspace._checkpoints[checkpoint.checkpoint_id] = corrupted
        with self.assertRaises(CheckpointError) as raised:
            self.workspace.restore_checkpoint(checkpoint.checkpoint_id)
        self.assertIn("integrity", str(raised.exception))


if __name__ == "__main__":
    unittest.main()
