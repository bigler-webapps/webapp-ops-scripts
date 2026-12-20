"""The code backup.py prints as STAGING_SET=<code> must be one the research-prod receiver recognises.

The receiver (webapp-management, ops_backup_receiver) matches `STAGING_SET=([a-z_]{1,32})$` against a closed set; a code
with a suffix such as ` bytes=n` journals as `absent`. The literals below mirror receiver.py; where the sibling checkout
exists, they are also compared with the receiver's own source so a drift on either side fails here.
"""
import datetime
import json
import re
import subprocess
import types
from pathlib import Path

import pytest
import staging_set_snapshot as staging

NOW = datetime.datetime(2027, 1, 5, 3, 0, tzinfo=datetime.timezone.utc)

PATTERN = rb"^\[[0-9:]{8}\] STAGING_SET=([a-z_]{1,32})$"
CODES = {"ok", "empty_selection", "unsafe_path", "size_exceeded", "selector_failure", "snapshot_failure"}
RECEIVER = Path(__file__).resolve().parent.parent / "webapp-management" / "ansible" / "roles" / "ops_backup_receiver" / "files" / "receiver.py"


def line_for(value):
    return f"[00:00:00] STAGING_SET={value}".encode()


def run_backup(monkeypatch, *, size=123, failure=None, names=("x",), safe=True):
    container = {"Id": "backend-id", "Config": {"Labels": {
        "com.docker.compose.project": "hram_production", "com.docker.compose.service": "backend"}},
        "Mounts": [{"Type": "volume", "Name": staging.VOLUME, "Destination": staging.DESTINATION,
                    "Source": "/var/lib/docker/volumes/v/_data"}]}

    def fake_run(cmd, **kwargs):
        if failure == "restic" and cmd[0] == "restic":
            return types.SimpleNamespace(stdout="", returncode=1)
        if cmd[0] == "restic":
            return types.SimpleNamespace(stdout="[]" if cmd[1] == "snapshots" else "", stderr="", returncode=0)
        if "ps" in cmd:
            out = "backend-id"
        elif "inspect" in cmd:
            out = json.dumps([container])
        elif "staging_artifact_selection" in cmd:
            if failure == "selector":
                raise subprocess.TimeoutExpired(cmd, 120)
            out = json.dumps(list(names))
        elif "du" in cmd:
            out = f"{size}\ttotal\n"
        else:
            out = ""
        return types.SimpleNamespace(stdout=out, returncode=0)

    monkeypatch.setattr(staging.subprocess, "run", fake_run)
    monkeypatch.setattr(staging, "safe_paths", lambda *_: safe)
    return staging.backup(["docker"], "restic", "s3:https://s3.example.test/bucket-202612/restic", "research-prod", NOW)


def test_every_code_the_module_defines_matches_the_receiver_pattern_and_set():
    defined = {staging.SUCCESS, staging.EMPTY_SELECTION, staging.UNSAFE_PATH, staging.SIZE_EXCEEDED,
               staging.SELECTOR_FAILURE, staging.SNAPSHOT_FAILURE}
    assert defined == CODES
    for value in defined:
        match = re.fullmatch(PATTERN, line_for(value), re.M)
        assert match and match.group(1).decode() == value


def test_every_value_backup_returns_is_a_bare_known_code(monkeypatch):
    results = {run_backup(monkeypatch),                              # success
               run_backup(monkeypatch, names=()),                    # nothing selected
               run_backup(monkeypatch, safe=False),                  # unsafe path
               run_backup(monkeypatch, failure="selector"),          # selector cannot run
               run_backup(monkeypatch, size=staging.MAX_BYTES + 1),  # size gate
               run_backup(monkeypatch, failure="restic")}            # restic failure
    assert results == CODES
    for value in results:
        match = re.fullmatch(PATTERN, line_for(value), re.M)
        assert match and match.group(1).decode() == value and value in CODES


def test_a_success_with_a_suffix_would_not_match_the_receiver():
    assert re.fullmatch(PATTERN, line_for("ok bytes=123"), re.M) is None


def test_the_literals_equal_the_receivers_own_source_when_the_sibling_checkout_exists():
    if not RECEIVER.exists():
        pytest.skip("webapp-management checkout not next to this repository")
    source = RECEIVER.read_text(encoding="utf-8")
    block = re.search(r"STAGING_SET_CODES = frozenset\(\{(.*?)\}\)", source, re.S)
    assert block and set(re.findall(r'"([a-z_]+)"', block.group(1))) == CODES
    assert re.search(r'STAGING_SET = re\.compile\(rb"\^\\\[\[0-9:\]\{8\}\\\] STAGING_SET=\(\[a-z_\]\{1,32\}\)\$", re\.M\)', source)
