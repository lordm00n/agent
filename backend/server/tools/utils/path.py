"""Path resolution for tools: ~ expansion + relative-to-cwd. Deliberately no
interception (no .. escape checks): with bash available, Python-level path
checks are theater — the real boundary is a future process-level sandbox.
See docs/harness-kit/specs/builtin-tools-2026-10-25/design.md."""

import os


def resolve(cwd: str, path: str) -> str:
    """Resolve path against cwd; ~ expands; absolute paths win."""
    return os.path.normpath(os.path.join(os.path.expanduser(cwd), os.path.expanduser(path)))
