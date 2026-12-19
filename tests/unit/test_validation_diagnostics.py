"""Validation diagnostics are bounded observations, independent of acceptance."""

from rlm.validation.runner import MAX_LOG, _record_log, _sample_disk


def test_error_survives_both_truncation_limits():
    receipt = {"status": "failed"}
    output = b"a" * 80000 + b"\nERROR: first token=private\n" + b"x" * 9000 + b"\nFAIL second"
    log = _record_log(receipt, output)
    assert receipt["first_error"] == "ERROR: first token=[REDACTED]"
    assert receipt["first_error"].encode() in log
    assert b"private" not in log
    assert len(log) <= MAX_LOG
    assert receipt["logs_truncated"]


def test_only_failed_commands_get_error_hints():
    for status, output in [("passed", b"error: fixture"), ("failed", b"no match")]:
        receipt = {"status": status}
        assert _record_log(receipt, output) == output
        assert "first_error" not in receipt


def test_sample_tracks_peak_after_release():
    peaks = {}
    for line in [
        b"tmpfs 65536 65536 0 100% /tmp",
        b"tmpfs 65536 1 65535 1% /tmp",
        b"tmpfs 131072 4096 126976 4% /work",
        b"tmpfs 5 9 0 100% /tmp",
        b"tmpfs 10 5 5 50% /other",
        b"malformed",
    ]:
        _sample_disk(peaks, line)
    assert peaks == {
        "/tmp": {"peak_bytes": 67108864, "capacity_bytes": 67108864, "full": True},
        "/work": {"peak_bytes": 4194304, "capacity_bytes": 134217728, "full": False},
    }
