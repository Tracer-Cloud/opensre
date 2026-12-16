"""Third-party actions run with CI secrets, so a moved tag must not change what runs."""

from __future__ import annotations

import re
from pathlib import Path

_GITHUB = Path(__file__).parents[2] / ".github"
_USES = re.compile(r"^\s*(?:-\s+)?uses:\s*[\"']?([^\s\"'#]+)", re.MULTILINE)
_PINNED = re.compile(r"@[0-9a-f]{40}$")


def test_every_external_action_is_pinned_to_a_commit() -> None:
    files = [path for path in _GITHUB.rglob("*") if path.suffix in {".yml", ".yaml"}]
    used = [(path.name, ref) for path in files for ref in _USES.findall(path.read_text("utf-8"))]
    assert used
    loose = [
        entry for entry in used if not entry[1].startswith("./") and not _PINNED.search(entry[1])
    ]
    assert loose == []
