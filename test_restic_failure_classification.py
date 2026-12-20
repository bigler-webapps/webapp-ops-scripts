"""Which restic failures mean "the repository does not exist" (MISSING, the only case that allows `init`)
and which mean "cannot be read" (UNREADABLE), over the stderr and exit codes restic prints.

Provenance of the fixtures: the texts are written from the messages of restic 0.16 and 0.17 as remembered
from its source and from operator logs; none was captured from a live run in this work. Reconstructed, so
verify against a real run when one is at hand: the 0.17 "repository does not exist" prefix, the exact S3
wording for an unknown access key, and the lock message (the PID, host and timestamps are made up).
Exit codes: 0.16 uses 1 for every fatal error; 0.17 added 10 (repository does not exist), 11 (failed to
lock the repository) and 12 (wrong password).
"""

import subprocess

import pytest

import restic_rotation as rot

LOCATION = "Is there a repository at the following location?\ns3:https://s3.example.test/bucket/restic"

# (a) an S3 repository whose config object does not exist
MISSING_016 = (1, "Fatal: unable to open config file: Stat: The specified key does not exist.\n" + LOCATION)
MISSING_017 = (10, "Fatal: repository does not exist: unable to open config file: Stat: The specified key does not exist.\n" + LOCATION)

# (b) access denied / invalid credentials
DENIED_016 = (1, "Fatal: unable to open config file: Stat: Access Denied.\n" + LOCATION)
BAD_KEY_017 = (1, "Fatal: unable to open config file: Stat: The Access Key Id you provided does not exist in our records.\n" + LOCATION)
BAD_SECRET = (1, "Fatal: unable to open config file: Stat: The request signature we calculated does not match the signature "
                 "you provided. Check your key and signing method.\n" + LOCATION)

# (c) wrong password
PASSWORD_016 = (1, "Fatal: wrong password or no key found")
PASSWORD_017 = (12, "Fatal: wrong password or no key found")

# (d) lock timeout (a repository that is locked exclusively)
LOCK_016 = (1, "unable to create lock in backend: repository is already locked exclusively by PID 4242 on backup-host by root "
               "(UID 0, GID 0)\nlock was created at 2027-01-05 03:00:00 (2m3s ago)\nstorage ID 0a1b2c3d\n"
               "the `unlock` command can be used to remove stale locks")
LOCK_017 = (11, "Fatal: unable to create lock in backend: repository is already locked exclusively by PID 4242 on backup-host "
                "by root (UID 0, GID 0)\nlock was created at 2027-01-05 03:00:00 (2m3s ago)\nstorage ID 0a1b2c3d\n"
                "the `unlock` command can be used to remove stale locks")


@pytest.mark.parametrize("fixture", [MISSING_016, MISSING_017], ids=["0.16", "0.17"])
def test_an_absent_config_object_is_missing(fixture):
    assert rot.classify_failure(*fixture) == rot.MISSING


@pytest.mark.parametrize("fixture", [DENIED_016, BAD_KEY_017, BAD_SECRET, PASSWORD_016, PASSWORD_017, LOCK_016, LOCK_017],
                         ids=["denied", "unknown-key", "bad-signature", "password-0.16", "password-0.17", "lock-0.16", "lock-0.17"])
def test_credentials_password_and_lock_failures_are_unreadable(fixture):
    assert rot.classify_failure(*fixture) == rot.UNREADABLE


def test_exit_code_10_alone_is_missing():
    assert rot.classify_failure(10, "") == rot.MISSING
    assert rot.classify_failure(10, "anything at all") == rot.MISSING
    for code in (1, 2, 3, 11, 12, 130):
        assert rot.classify_failure(code, "") == rot.UNREADABLE
    # The location hint that every "cannot open" message carries is not evidence of an absent repository.
    assert rot.classify_failure(1, LOCATION) == rot.UNREADABLE
    assert rot.classify_failure(11, MISSING_016[1]) == rot.MISSING  # the S3 answer decides, whatever the code


@pytest.mark.parametrize("fixture,status", [(MISSING_016, rot.MISSING), (MISSING_017, rot.MISSING), (DENIED_016, rot.UNREADABLE),
                                            (PASSWORD_017, rot.UNREADABLE), (LOCK_017, rot.UNREADABLE)])
def test_read_repository_reports_the_classification(monkeypatch, fixture, status):
    code, stderr = fixture
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: subprocess.CompletedProcess(a, code, "", stderr))
    read = rot.read_repository("restic", "s3:https://s3.example.test/bucket/restic", {})
    assert read.status == status
    assert (read.detail == "") == (status == rot.MISSING)
