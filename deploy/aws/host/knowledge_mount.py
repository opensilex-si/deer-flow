#!/usr/bin/env python3
"""Make the source of the /mnt/knowledge sandbox mount. Run as root by setup.sh.

    knowledge_mount.py <knowledge folder>

Docker starts no sandbox when a mount source is missing. Releases come from the
knowledge exporter. Until the first one, or when `live` points at nothing,
`live` points at `releases/empty`. The exporter's host script creates that
release with the same layout, so change both together.
"""

import fcntl
import os
import sys
import tempfile
from pathlib import Path

EMPTY_INDEX = "# Company knowledge\n\nNo documents are installed.\n"


def make_directory(path: Path) -> None:
    path.mkdir(exist_ok=True)
    path.chmod(0o755)


def make_empty_release(root: Path) -> None:
    """Build it aside and rename it into place, so that it is never half made."""
    make_directory(root / "releases")
    empty = root / "releases" / "empty"
    if empty.exists():
        return
    staging = root / "staging"
    staging.mkdir(mode=0o700, exist_ok=True)
    holder = Path(tempfile.mkdtemp(dir=staging))
    release = holder / "empty"
    make_directory(release)
    make_directory(release / "content")
    for path, text in ((release / "RELEASE", "empty\n"), (release / "content" / "INDEX.md", EMPTY_INDEX)):
        path.write_text(text, encoding="utf-8")
        path.chmod(0o644)
    os.rename(release, empty)
    holder.rmdir()


def prepare(root: Path) -> None:
    make_directory(root)
    live = root / "live"
    # The lock of the exporter's host script, so an install cannot run meanwhile.
    with open(root / "lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not live.exists():
            if live.is_symlink():
                print(f"warning: {live} points at nothing; using the empty release", file=sys.stderr)
            make_empty_release(root)
            pending = root / "live.new"
            pending.unlink(missing_ok=True)
            pending.symlink_to("releases/empty")
            os.replace(pending, live)
        if not (live.is_symlink() and (live / "content").is_dir()):
            sys.exit(f"{live} is not a link to a release with a content folder")


if __name__ == "__main__":
    prepare(Path(sys.argv[1]))
