"""Exercise real filesystem permissions and links on the host without elevation."""

import os
import subprocess
from pathlib import Path

from panread import local


def assert_private(case, path):
    if os.name == "nt":
        if path.is_dir():
            with local.guard_directory(path, private=True):
                pass
        else:
            with local.regular_file(path, private=True):
                pass
    else:
        case.assertEqual(path.stat().st_mode & 0o777, 0o700 if path.is_dir() else 0o600)


def make_public(path):
    if os.name == "nt":
        # Synthetic test state only. Add a second principal, independent of OS language.
        tool = Path(os.environ["SystemRoot"]) / "System32" / "icacls.exe"
        subprocess.run(
            [str(tool), str(path), "/grant", "*S-1-5-32-545:R"],
            capture_output=True,
            check=True,
            timeout=10,
        )
    else:
        path.chmod(0o755 if path.is_dir() else 0o644)


def directory_link(link, target):
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def file_link(link, target):
    if os.name == "nt":
        os.link(target, link)
    else:
        link.symlink_to(target)
