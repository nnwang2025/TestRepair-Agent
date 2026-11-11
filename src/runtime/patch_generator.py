from __future__ import annotations

from dataclasses import dataclass
import difflib
from typing import Any


@dataclass
class PatchCandidate:
    file: str
    summary: str
    old_code: str
    new_code: str
    diff: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "file": self.file,
            "summary": self.summary,
            "old_code": self.old_code,
            "new_code": self.new_code,
            "diff": self.diff,
        }


class PatchGenerator:
    def generate(self, file_path: str, old_content: str, new_content: str, summary: str) -> dict[str, Any]:
        diff = "".join(
            difflib.unified_diff(
                old_content.splitlines(keepends=True),
                new_content.splitlines(keepends=True),
                fromfile=f"a/{file_path}",
                tofile=f"b/{file_path}",
            )
        )
        return PatchCandidate(file_path, summary, old_content, new_content, diff).to_dict()
