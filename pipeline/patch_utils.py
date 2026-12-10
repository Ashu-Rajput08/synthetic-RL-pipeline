"""Minimal unified-diff application used for independent patch validation."""
from __future__ import annotations

import re


_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def apply_unified_patch(source: str, patch: str) -> str:
    source_lines = source.splitlines(keepends=True)
    patch_lines = patch.splitlines(keepends=True)
    output: list[str] = []
    source_index = 0
    index = 0
    while index < len(patch_lines):
        match = _HUNK.match(patch_lines[index])
        if not match:
            index += 1
            continue
        old_start = int(match.group(1))
        old_count = int(match.group(2) or "1")
        target_index = old_start - 1 if old_count else old_start
        if target_index < source_index or target_index > len(source_lines):
            raise ValueError("Patch hunk has an invalid source offset")
        output.extend(source_lines[source_index:target_index])
        source_index = target_index
        index += 1
        consumed = 0
        while index < len(patch_lines) and not patch_lines[index].startswith("@@ "):
            line = patch_lines[index]
            if line.startswith("\\ No newline at end of file"):
                index += 1
                continue
            if not line:
                raise ValueError("Malformed empty diff line")
            marker, content = line[0], line[1:]
            if marker == " ":
                if source_index >= len(source_lines) or source_lines[source_index] != content:
                    raise ValueError("Patch context does not match source")
                output.append(content)
                source_index += 1
                consumed += 1
            elif marker == "-":
                if source_index >= len(source_lines) or source_lines[source_index] != content:
                    raise ValueError("Patch removal does not match source")
                source_index += 1
                consumed += 1
            elif marker == "+":
                output.append(content)
            else:
                break
            index += 1
        if consumed != old_count:
            raise ValueError(f"Patch hunk consumed {consumed} source lines; expected {old_count}")
    output.extend(source_lines[source_index:])
    return "".join(output)
