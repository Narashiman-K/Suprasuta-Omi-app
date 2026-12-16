"""Suprasuta Omi Recorder.

Release name: <YYYY><MM><major>.<minor>, e.g. 2026122.0 = December 2026, release 2.0 (from 2026122.0;
earlier releases were called N-12-2026-1.2). Minor releases add 0.1; major releases go to the next whole number.
__version__ is the store package number: <YYYY>.<MM>.<major*100+minor>.0, e.g. 2026.12.200.0 (the Microsoft Store
needs four numbers up to 65535 with the last one 0; release 2.1 would be 201, 3.0 would be 300).
"""
RELEASE = "2026122.0"
__version__ = "2026.12.200.0"


import sys as _sys

if _sys.platform == "win32":
    # The app runs under pythonw (no console). Without this, every helper it starts (ffmpeg, ffprobe and so on)
    # opens its own console window that takes focus. Hide them all, in the main process and in worker processes.
    import subprocess as _sp

    _NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW
    _OWN_CONSOLE = 0x00000010 | 0x00000008  # CREATE_NEW_CONSOLE, DETACHED_PROCESS

    class _QuietPopen(_sp.Popen):
        def __init__(self, *args, **kwargs):
            if len(args) <= 13:  # creationflags not given positionally
                f = kwargs.get("creationflags") or 0
                if not f & _OWN_CONSOLE:
                    kwargs["creationflags"] = f | _NO_WINDOW
            super().__init__(*args, **kwargs)

    if not getattr(_sp.Popen, "_omirec_quiet", False):
        _QuietPopen._omirec_quiet = True
        _sp.Popen = _QuietPopen
