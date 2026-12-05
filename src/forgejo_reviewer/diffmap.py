"""Work out which lines of a unified diff can carry an inline comment.

Forgejo accepts a review comment on any path and line, including ones that are not part of the
pull request, and then shows it without code context. Findings are therefore checked against the
diff before posting.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")

NEW = "new"
OLD = "old"


@dataclass
class FileLines:
    new: set[int] = field(default_factory=set)  # added and context lines, new-file numbering
    old: set[int] = field(default_factory=set)  # removed lines, old-file numbering


def _strip_prefix(path: str) -> str:
    path = path.strip()
    if path.startswith('"') and path.endswith('"'):
        path = path[1:-1]
    if path.startswith(("a/", "b/")):
        path = path[2:]
    return path


class DiffMap:
    def __init__(self, diff_text: str):
        self.files: dict[str, FileLines] = {}
        self._parse(diff_text)

    def _parse(self, text: str) -> None:
        current: FileLines | None = None
        old_path: str | None = None
        old_line = new_line = 0
        old_left = new_left = 0  # lines still expected in the current hunk
        for raw in text.splitlines():
            if raw.startswith(("@@ ", "diff --git ")):
                old_left = new_left = 0  # a hunk never contains these; tolerate bad counts
            if old_left > 0 or new_left > 0:
                # Inside a hunk: the header's counts say where it ends, so removed or added
                # lines that happen to look like file headers are not misread.
                if raw.startswith("\\"):
                    continue  # "\ No newline at end of file"
                if raw.startswith("+"):
                    if current is not None:
                        current.new.add(new_line)
                    new_line += 1
                    new_left -= 1
                elif raw.startswith("-"):
                    if current is not None:
                        current.old.add(old_line)
                    old_line += 1
                    old_left -= 1
                else:
                    if current is not None:
                        current.new.add(new_line)
                    old_line += 1
                    new_line += 1
                    old_left -= 1
                    new_left -= 1
                continue
            if raw.startswith("diff --git "):
                current, old_path = None, None
            elif raw.startswith("--- "):
                old_path = _strip_prefix(raw[4:].split("\t")[0])
            elif raw.startswith("+++ "):
                new_path = _strip_prefix(raw[4:].split("\t")[0])
                path = old_path if new_path == "/dev/null" else new_path
                if path and path != "/dev/null":
                    current = self.files.setdefault(path, FileLines())
            elif match := _HUNK.match(raw):
                old_line, new_line = int(match.group(1)), int(match.group(3))
                old_left = int(match.group(2)) if match.group(2) is not None else 1
                new_left = int(match.group(4)) if match.group(4) is not None else 1

    def commentable(self, path: str, line: int, side: str = NEW) -> bool:
        lines = self.files.get(path)
        if lines is None:
            return False
        return line in (lines.old if side == OLD else lines.new)

    @property
    def paths(self) -> list[str]:
        return sorted(self.files)
