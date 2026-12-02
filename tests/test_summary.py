from omirec import summary


SEGS = [{"o0": 5, "label": "Asha", "text": "Let us launch on Friday."},
        {"o0": 65, "label": "Speaker 2", "text": "I will send the report by Monday."}]
REC = {"started": "2026-12-02T10:00:00", "duration_s": 120}


def test_prompt_hides_speaker_numbers():
    p, att = summary.build_prompt(REC, SEGS, "English")
    assert "Participant 2 (unnamed)" in att and "Asha" in att
    assert "] Speaker 2:" not in p and "[00:01:05] Participant 2 (unnamed):" in p
    assert "2026-12-02 (Wednesday)" in p or "2026-12-02 Wednesday" in p


def test_clean_rejects_invented_owner_and_times():
    d = {"actions": [{"action": "Send report", "owner": "Ravi", "times": ["00:01:05", "09:99:99"]},
                     {"action": "Launch", "owner": "Asha", "times": ["00:00:05"]}]}
    out = summary._clean(d, ["Asha", "Participant 2 (unnamed)"], ["00:00:05", "00:01:05"])
    assert out["actions"][0]["owner"] == "To be confirmed"      # Ravi never attended
    assert out["actions"][0]["times"] == ["00:01:05"]            # made-up time dropped
    assert out["actions"][1]["due"] == summary.NS
    assert out["next_meeting"]["when"] == summary.NS
    md = summary.to_markdown(out, REC, ["Asha"])
    assert "| 2 | Launch _(at 00:00:05)_ | Asha | Not stated |" in md and "## Next meeting" in md
