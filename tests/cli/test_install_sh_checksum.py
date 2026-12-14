"""install.sh never installs an archive it could not verify."""

from __future__ import annotations

import shlex
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="install.sh is POSIX-only (see issue #1099)."
)

INSTALL_SH = Path(__file__).parents[2] / "install.sh"


def _verify_without_checksum_asset(channel: str) -> subprocess.CompletedProcess[str]:
    script = textwrap.dedent(f"""\
        eval "$(awk '/^verify_release_checksum\\(\\)/{{p=1}} p{{print}} p&&/^}}/{{exit}}' {shlex.quote(str(INSTALL_SH))})"
        die() {{ echo "DIE: $*"; exit 3; }}
        warn() {{ echo "WARN: $*"; }}
        release_has_asset() {{ return 1; }}
        INSTALL_CHANNEL={channel}
        version=1.2.3
        checksum_asset=opensre.tar.gz.sha256
        verify_release_checksum
        echo "RETURNED $?"
    """)
    return subprocess.run(["bash", "-c", script], capture_output=True, text=True, check=False)


def test_a_versioned_release_without_a_checksum_is_refused() -> None:
    result = _verify_without_checksum_asset("stable")
    assert result.returncode == 3, result.stdout + result.stderr
    assert "refusing to install an unverified archive" in result.stdout


def test_a_main_build_without_a_checksum_is_fetched_again_not_installed() -> None:
    result = _verify_without_checksum_asset("main")
    assert "RETURNED 1" in result.stdout, result.stdout + result.stderr
