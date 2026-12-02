import os

import pytest

from omirec import ai, config


@pytest.mark.skipif(os.name != "nt", reason="Windows DPAPI")
def test_keys_encrypted_at_rest(tmp_path, monkeypatch):
    monkeypatch.setattr(ai, "KEYS_FILE", tmp_path / "ai-keys.bin")
    ai.set_key("openai", "sk-test-1234567890SECRET")
    raw = (tmp_path / "ai-keys.bin").read_bytes()
    assert b"SECRET" not in raw and b"sk-test" not in raw          # not readable on disk
    assert ai.keys_for("openai", {}) == ["sk-test-1234567890SECRET"]
    st = ai.key_status({"gemini": ["AIzaXYZ"]})
    assert st["openai"] == {"saved": True, "from_file": 0} and "sk-" not in str(st)
    ai.set_key("openai", None)
    assert ai.keys_for("openai", {}) == []


def test_errors_hide_keys():
    assert "sk-abc" not in ai.safe("Incorrect API key provided: sk-abcdef123456")
    assert "AIza" not in ai.safe("bad key AIzaSyABCDEFGHIJKLMNOP")
