"""Suprasuta Omi Recorder.

Release name: <YYYY><MM><major>.<minor>, e.g. 2026122.0 = December 2026, release 2.0 (from 2026122.0;
earlier releases were called N-12-2026-1.2). Minor releases add 0.1; major releases go to the next whole number.
__version__ is the store package number: <YYYY>.<MM>.<major*100+minor>.0, e.g. 2026.12.200.0 (the Microsoft Store
needs four numbers up to 65535 with the last one 0; release 2.1 would be 201, 3.0 would be 300).
"""
RELEASE = "2026122.0"
__version__ = "2026.12.200.0"
