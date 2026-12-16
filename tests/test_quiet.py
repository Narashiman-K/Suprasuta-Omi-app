import subprocess
import sys

import pytest

import omirec  # noqa: F401


@pytest.mark.skipif(sys.platform != "win32", reason="Windows only")
def test_helpers_start_hidden():
    assert getattr(subprocess.Popen, "_omirec_quiet", False)
    p = subprocess.run([sys.executable, "-c", "print(1)"], capture_output=True, text=True)
    assert p.stdout.strip() == "1"
