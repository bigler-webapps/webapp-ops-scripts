import ast
import builtins
import datetime
import json
import os
import subprocess
import sys
import types
from pathlib import Path, PurePosixPath

import pytest
import backup
import staging_set_snapshot as staging
import volume_selection as volumes
from restic_fake import FakeRestic, snap

real_run = subprocess.run  # the unpatched runner, for the check script executed for real

DELIVERED = "s3:https://s3.example.test/bucket-202612/restic"
NOW = datetime.datetime(2027, 1, 5, 3, 0, tzinfo=datetime.timezone.utc)  # period start 2027-01-04
ACTIVE = "s3:https://s3.example.test/bucket-202612/restic-20270104"


def staging_family():
    """A fake restic family: four older staging-set snapshots in two period repositories and a daily one."""
    staged = ("hram-staging-set",)
    host = "research-prod"
    return FakeRestic({
        "restic-20261221": [snap("a" * 64, "2026-12-22T03:00:00Z", staged, host), snap("b" * 64, "2026-12-30T03:00:00Z", staged, host),
                            snap("x" * 64, "2027-01-02T03:00:00Z", ("daily",), host)],
        "restic-20270104": [snap("c" * 64, "2027-01-04T01:00:00Z", staged, host), snap("d" * 64, "2027-01-04T02:00:00Z", staged, host)],
    }, now_iso="2027-01-05T03:00:00.000000000+00:00")


def install_commands(monkeypatch, *, answers=None, size=123, failure=False, restic=None):
    calls = []
    restic = restic or staging_family()
    answers = answers or {"infrastructure": ["build-2", "build-1"], "runs": ["run-1"]}
    container = {"Id": "backend-id", "Config": {"Labels": {
        "com.docker.compose.project": "hram_production", "com.docker.compose.service": "backend"}},
        "Mounts": [{"Type": "volume", "Name": staging.VOLUME, "Destination": staging.DESTINATION,
                    "Source": "/var/lib/docker/volumes/hram_production_pipeline_artifacts_volume/_data"}]}

    def fake_run(cmd, **kwargs):
        calls.append((cmd, kwargs))
        if cmd[0] == "restic":
            return restic.subprocess_run(cmd, **kwargs)
        if "ps" in cmd:
            out = "backend-id"
        elif "inspect" in cmd:
            out = json.dumps([container])
        elif "staging_artifact_selection" in cmd:
            if failure:
                raise subprocess.TimeoutExpired(cmd, 120)
            out = json.dumps(answers[cmd[-1]])
        elif "du" in cmd:
            out = f"{size}\ttotal\n"
        else:
            out = ""
        return types.SimpleNamespace(stdout=out, returncode=0)

    monkeypatch.setattr(staging.subprocess, "run", fake_run)
    return calls


def test_mapping_and_bounded_retention(monkeypatch):
    fake = staging_family()
    calls = install_commands(monkeypatch, restic=fake)
    monkeypatch.setattr(staging, "safe_paths", lambda *_: True)
    written = []

    class PathFile:
        name = "/tmp/staging-paths"

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def write(self, data):
            written.append(data)

        def flush(self):
            pass

    monkeypatch.setattr(staging.tempfile, "NamedTemporaryFile", lambda **kwargs: PathFile())
    selected = staging.selection(["docker"])
    assert selected == ("backend-id", "/var/lib/docker/volumes/hram_production_pipeline_artifacts_volume/_data",
                        ["infrastructure/build-1", "infrastructure/build-2", "runs/run-1",
                         "jobs", "scenarios", "data"])
    assert staging.backup(["docker"], "restic", DELIVERED, "research-prod", NOW) == "ok"
    base = "/var/lib/docker/volumes/hram_production_pipeline_artifacts_volume/_data/"
    # --files-from-raw is NUL-separated: one entry per selected path, no newline anywhere.
    assert written == [base + "infrastructure/build-1\0" + base + "infrastructure/build-2\0" + base + "runs/run-1\0"
                       + base + "jobs\0" + base + "scenarios\0" + base + "data\0"]
    assert "\n" not in written[0] and written[0].count("\0") == 6
    restic = [(cmd, kw) for cmd, kw in calls if cmd[0] == "restic"]
    base_url = DELIVERED[:-len("restic")]
    read = ["restic", "snapshots", "--json", "--no-lock", "--host", "research-prod"]
    assert [cmd for cmd, _ in restic] == [
        ["restic", "backup", "--host", "research-prod", "--tag", "hram-staging-set",
         "--files-from-raw", "/tmp/staging-paths"],
        read, read, read,  # the candidates: legacy, the previous period, the active one
        ["restic", "forget", "--prune", "--", "b" * 64, "a" * 64],
    ]
    assert [kw["env"]["RESTIC_REPOSITORY"] for _, kw in restic] == [
        ACTIVE, base_url + "restic", base_url + "restic-20261221", ACTIVE, base_url + "restic-20261221"]
    assert [kw["timeout"] for _, kw in restic] == [3600, 120, 120, 120, 1800]
    # Family bound: the newest three staging-set snapshots of the host exist over all repositories, nothing else.
    held = {name: sorted(s["id"][:1] for s in snaps if "hram-staging-set" in s["tags"]) for name, snaps in fake.repos.items()}
    assert held == {"restic-20261221": [], "restic-20270104": ["0", "c", "d"]}  # "0" is the snapshot just made
    assert [s["id"] for s in fake.repos["restic-20261221"]] == ["x" * 64]  # the daily snapshot is untouched
    assert fake.commands("init") == [] and [name for name, args in fake.calls if args[0] == "backup"] == ["restic-20270104"]
    du = next(cmd for cmd, _ in calls if "du" in cmd)
    assert not any("pipeline_cache" in p or "calibration_outputs" in p for p in du)
    assert all(kw.get("timeout") == staging.TIMEOUT_SECONDS for cmd, kw in calls if cmd[0] == "docker")


def test_skip_codes_do_not_run_restic(monkeypatch):
    monkeypatch.setattr(staging, "safe_paths", lambda *_: True)  # path safety has its own tests
    for options, expected in [({"failure": True}, staging.SELECTOR_FAILURE),
                              ({"answers": {"infrastructure": [], "runs": ["x"]}}, staging.EMPTY_SELECTION),
                              ({"size": staging.MAX_BYTES + 1}, staging.SIZE_EXCEEDED),
                              ({"answers": {"infrastructure": ["../escape"], "runs": ["x"]}}, staging.SELECTOR_FAILURE)]:
        calls = install_commands(monkeypatch, **options)
        assert staging.backup(["docker"], "restic", "repo", "research-prod") == expected
        assert not any(cmd[0] == "restic" for cmd, _ in calls)


def test_dr_selection_and_gate_unchanged():
    cfg = volumes.load_config()
    names = ["hram_production_excel_volume", "hram_production_assistant_cli_sessions",
             "hram_production_pipeline_artifacts_volume", "hram_production_calibration_outputs_volume"]
    assert volumes.select_volumes(names, cfg) == sorted(names[:2])
    assert cfg["max_total_bytes_per_host"] == 17_000_000_000
    assert "*pipeline_artifacts*" in cfg["exclude"] and "*calibration_outputs*" in cfg["exclude"]


def test_the_local_retention_is_the_tagged_14_8_12_forget(monkeypatch):
    calls = []
    monkeypatch.setattr(backup, "RESTIC_PASSWORD", "pw")
    monkeypatch.setattr(backup, "restic_repo_ready", lambda *args: None)
    monkeypatch.setattr(backup.os, "uname", lambda: types.SimpleNamespace(nodename="research-prod"), raising=False)
    monkeypatch.setattr(backup, "run_cmd", lambda cmd, **kw: (calls.append(cmd) or True, "snapshot abcdef12 saved", ""))
    assert backup.run_restic("repo", "Local")[0]
    forget = next(c for c in calls if "forget" in c)
    assert forget[forget.index("--tag") + 1] == "daily"
    assert [forget[forget.index(flag) + 1] for flag in ("--keep-daily", "--keep-weekly", "--keep-monthly")] == ["14", "8", "12"]


def test_dr_retention_is_tagged(monkeypatch):
    """B2: only `daily` snapshots are forgotten, by snapshot id in the repository holding each, without --keep flags."""
    host = "research-prod"
    fake = FakeRestic({
        "restic-20261221": [snap("a" * 64, "2026-12-30T01:00:00Z", host=host), snap("b" * 64, "2026-12-30T02:00:00Z", host=host),
                            snap("e" * 64, "2026-12-30T03:00:00Z", tags=("hram-staging-set",), host=host)],
        "restic-20270104": [snap("c" * 64, "2027-01-04T01:00:00Z", host=host), snap("d" * 64, "2027-01-04T02:00:00Z", host=host)],
    }, now_iso="2027-01-05T03:00:00.000000000+00:00")
    monkeypatch.setattr(subprocess, "run", fake.subprocess_run)
    monkeypatch.setattr(backup, "run_cmd", fake.run_cmd)
    monkeypatch.setattr(backup, "RESTIC_PASSWORD", "pw")
    monkeypatch.setattr(backup, "DUMP_DIR", PurePosixPath("/srv/backups"))
    monkeypatch.setattr(backup.os, "uname", lambda: types.SimpleNamespace(nodename=host), raising=False)
    monkeypatch.setattr(backup, "require_b2_version", lambda *_: None)
    assert backup.run_restic(DELIVERED, "B2", now=NOW)[0]
    forgets = [(name, args) for name, args in fake.calls if "forget" in args[:2]]
    assert forgets == [("restic-20261221", ["--quiet", "forget", "--prune", "--", "a" * 64]),
                       ("restic-20270104", ["--quiet", "forget", "--prune", "--", "c" * 64])]
    assert not any(arg.startswith("--keep-") or arg == "--tag" for _, args in forgets for arg in args)
    assert any(s["id"] == "e" * 64 for s in fake.repos["restic-20261221"])  # the staging-set snapshot stays


@pytest.mark.parametrize("code", [staging.SELECTOR_FAILURE, staging.EMPTY_SELECTION, staging.SIZE_EXCEEDED])
def test_skip_is_in_verdict_after_both_regular_backups(monkeypatch, capsys, code):
    calls = []
    monkeypatch.setattr(backup.os, "uname", lambda: types.SimpleNamespace(nodename="research-prod"), raising=False)
    monkeypatch.setattr(backup, "RESTIC_REPO_LOCAL", "local")
    monkeypatch.setattr(backup, "RESTIC_REPO_B2", "b2")
    monkeypatch.setattr(backup, "determine_docker_command", lambda: ["docker"])
    monkeypatch.setattr(backup, "ensure_restic_available", lambda: None)
    monkeypatch.setattr(backup, "generate_paths_file", lambda: None)
    monkeypatch.setattr(backup, "perform_db_dumps", lambda: [])
    monkeypatch.setattr(backup, "record_b2_snapshot", lambda *_: None)
    monkeypatch.setattr(backup, "record_run_dumps", lambda *_: None)
    monkeypatch.setattr(backup, "run_restic", lambda url, name, **kw: (calls.append(name) or True, "snapshot"))
    monkeypatch.setattr(staging, "backup", lambda *args: calls.append("staging") or code)
    backup.main()
    out = capsys.readouterr().out
    assert calls == ["Local", "B2", "staging"]
    assert f"STAGING_SET={code}" in out and "Backup Success" in out


@pytest.mark.parametrize("step,timeout", [("backup", False), ("forget", False),
                                           ("backup", True), ("forget", True)])
def test_restic_failure_and_timeout(monkeypatch, tmp_path, step, timeout):
    calls = install_commands(monkeypatch)
    monkeypatch.setattr(staging, "safe_paths", lambda *_: True)
    fake_run = staging.subprocess.run
    named_tempfile = staging.tempfile.NamedTemporaryFile
    monkeypatch.setattr(staging.tempfile, "NamedTemporaryFile",
                        lambda **kwargs: named_tempfile(dir=tmp_path, **kwargs))

    def failing_run(cmd, **kwargs):
        if cmd[0] == "restic" and cmd[1] == step:
            calls.append((cmd, kwargs))
            if timeout:
                raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])
            return types.SimpleNamespace(returncode=1)
        return fake_run(cmd, **kwargs)

    monkeypatch.setattr(staging.subprocess, "run", failing_run)
    assert staging.backup(["docker"], "restic", DELIVERED, "research-prod", NOW) == "snapshot_failure"
    assert [cmd[1] for cmd, _ in calls if cmd[0] == "restic"] == (
        ["backup"] if step == "backup" else ["backup", "snapshots", "snapshots", "snapshots", "forget"])
    assert list(tmp_path.iterdir()) == []


def test_an_unreadable_repository_forgets_nothing_and_fails_the_step(monkeypatch, capsys):
    fake = staging_family()
    fake.unreadable = {"restic-20261221"}
    calls = install_commands(monkeypatch, restic=fake)
    monkeypatch.setattr(staging, "safe_paths", lambda *_: True)
    assert staging.backup(["docker"], "restic", DELIVERED, "research-prod", NOW) == staging.SNAPSHOT_FAILURE
    assert [cmd[1] for cmd, _ in calls if cmd[0] == "restic"] == ["backup", "snapshots", "snapshots", "snapshots"]
    assert "nothing forgotten" in capsys.readouterr().out


def test_a_rotation_error_runs_no_restic_command_and_logs_no_repository_url(monkeypatch, capsys):
    calls = install_commands(monkeypatch)
    monkeypatch.setattr(staging, "safe_paths", lambda *_: True)
    assert staging.backup(["docker"], "restic", "s3:https://key:secret@h/b/other", "research-prod", NOW) == staging.SNAPSHOT_FAILURE
    out = capsys.readouterr().out
    assert "must end with the path segment 'restic'" in out
    assert not any(cmd[0] == "restic" for cmd, _ in calls)
    assert "key:secret" not in out and "@h/b" not in out


def test_a_missing_active_repository_fails_the_staging_backup_and_runs_no_forget(monkeypatch, tmp_path):
    fake = FakeRestic({})  # the active repository does not exist, so `restic backup` fails
    calls = install_commands(monkeypatch, restic=fake)
    monkeypatch.setattr(staging, "safe_paths", lambda *_: True)
    named_tempfile = staging.tempfile.NamedTemporaryFile
    monkeypatch.setattr(staging.tempfile, "NamedTemporaryFile", lambda **kwargs: named_tempfile(dir=tmp_path, **kwargs))
    assert staging.backup(["docker"], "restic", DELIVERED, "research-prod", NOW) == staging.SNAPSHOT_FAILURE
    assert [cmd[1] for cmd, _ in calls if cmd[0] == "restic"] == ["backup"]
    assert fake.commands("forget") == [] and fake.commands("init") == []


@pytest.mark.parametrize("host,repository", [("other-host", "b2"), ("research-prod", None)])
def test_staging_step_skipped_without_host_and_repository(monkeypatch, capsys, host, repository):
    calls = []
    monkeypatch.setattr(backup.os, "uname", lambda: types.SimpleNamespace(nodename=host), raising=False)
    monkeypatch.setattr(backup, "RESTIC_REPO_LOCAL", "local")
    monkeypatch.setattr(backup, "RESTIC_REPO_B2", repository)
    monkeypatch.setattr(backup, "determine_docker_command", lambda: ["docker"])
    monkeypatch.setattr(backup, "ensure_restic_available", lambda: None)
    monkeypatch.setattr(backup, "generate_paths_file", lambda: None)
    monkeypatch.setattr(backup, "perform_db_dumps", lambda: [])
    monkeypatch.setattr(backup, "record_b2_snapshot", lambda *_: None)
    monkeypatch.setattr(backup, "record_run_dumps", lambda *_: None)
    monkeypatch.setattr(backup, "run_restic", lambda url, name, **kw: (calls.append(name) or True, "snapshot"))
    monkeypatch.setattr(staging, "backup", lambda *args: calls.append("staging"))
    backup.main()
    assert calls == ["Local", "B2"]
    assert "STAGING_SET=" not in capsys.readouterr().out


def run_check_for_real(monkeypatch, root):
    """Execute the container check script on this machine, with the mounted destination mapped to `root`."""
    inner = staging.subprocess.run

    def run(cmd, **kwargs):
        if staging.CHECK_SCRIPT in cmd:
            args = [sys.executable, "-I", "-c", staging.CHECK_SCRIPT, str(root)] + cmd[cmd.index(staging.DESTINATION) + 1:]
            return real_run(args, **kwargs)
        return inner(cmd, **kwargs)

    monkeypatch.setattr(staging.subprocess, "run", run)


def test_the_check_runs_in_the_container_and_never_touches_the_host_volume(monkeypatch):
    calls = install_commands(monkeypatch)
    lstats = []
    monkeypatch.setattr(staging.os, "lstat", lambda *a, **k: lstats.append(a) or (_ for _ in ()).throw(PermissionError()))
    monkeypatch.setattr(staging.os.path, "realpath", lambda *a, **k: lstats.append(a) or (_ for _ in ()).throw(PermissionError()))
    result = staging.backup(["docker"], "restic", DELIVERED, "research-prod", NOW)
    assert result == "ok"
    assert lstats == []
    checks = [cmd for cmd, _ in calls if staging.CHECK_SCRIPT in cmd]
    assert len(checks) == 1
    cmd = checks[0]
    assert cmd[:4] == ["docker", "exec", "backend-id", "python"]
    assert cmd[cmd.index(staging.CHECK_SCRIPT) + 1] == staging.DESTINATION
    assert not any(str(arg).startswith("/var/lib/docker") for arg in cmd)
    order = [i for i, (c, _) in enumerate(calls) if staging.CHECK_SCRIPT in c or "du" in c]
    assert staging.CHECK_SCRIPT in calls[order[0]][0] and "du" in calls[order[1]][0]


def test_no_host_path_check_remains_in_the_module():
    tree = ast.parse(Path(staging.__file__).read_text(encoding="utf-8"))
    used = {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)} | {
        n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    assert not used & {"lstat", "realpath", "commonpath", "S_ISLNK", "stat"}
    assert "stat" not in {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}


@pytest.mark.parametrize("failure", [subprocess.CalledProcessError(1, "docker"), subprocess.CalledProcessError(126, "docker")])
def test_a_failing_check_command_is_unsafe_and_nothing_runs_after_it(monkeypatch, failure):
    calls = install_commands(monkeypatch)
    inner = staging.subprocess.run

    def run(cmd, **kwargs):
        if staging.CHECK_SCRIPT in cmd:
            raise failure
        return inner(cmd, **kwargs)

    monkeypatch.setattr(staging.subprocess, "run", run)
    assert staging.backup(["docker"], "restic", "repo", "research-prod") == staging.UNSAFE_PATH
    assert not [cmd for cmd, _ in calls if cmd[0] == "restic" or "du" in cmd]


def test_a_check_that_cannot_run_is_a_selector_failure_not_unsafe(monkeypatch):
    install_commands(monkeypatch)
    inner = staging.subprocess.run

    def run(cmd, **kwargs):
        if staging.CHECK_SCRIPT in cmd:
            raise subprocess.TimeoutExpired(cmd, 120)
        return inner(cmd, **kwargs)

    monkeypatch.setattr(staging.subprocess, "run", run)
    assert staging.backup(["docker"], "restic", "repo", "research-prod") == staging.SELECTOR_FAILURE


@pytest.mark.parametrize("case", ["infrastructure", "entry", "outside", "missing", "clean"])
def test_host_path_guard(monkeypatch, tmp_path, capsys, case):
    root = tmp_path / "volume" / "_data"
    for path in ("infrastructure/build", "runs/run", "jobs", "scenarios", "data"):
        (root / path).mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    if case != "clean":
        target = {"infrastructure": root / "infrastructure", "entry": root / "runs" / "run",
                  "outside": root / "jobs", "missing": root / "data"}[case]
        if case == "infrastructure":
            (target / "build").rmdir()
        target.rmdir()
        if case != "missing":
            destination = outside if case == "outside" else root / "scenarios"
            try:
                os.symlink(destination, target, target_is_directory=True)
            except (OSError, NotImplementedError) as exc:
                pytest.skip(f"symlink creation unavailable: {exc}")
    calls = install_commands(monkeypatch)
    run_check_for_real(monkeypatch, root)
    monkeypatch.setattr(staging, "selection", lambda _: ("backend-id", str(root),
                        ["infrastructure/build", "runs/run", "jobs", "scenarios", "data"]))
    result = staging.backup(["docker"], "restic", DELIVERED, "research-prod", NOW)
    assert result == ("ok" if case == "clean" else staging.UNSAFE_PATH)
    assert bool([cmd for cmd, _ in calls if cmd[0] == "restic"]) == (case == "clean")
    assert bool([cmd for cmd, _ in calls if "du" in cmd]) == (case == "clean")
    assert str(root) not in capsys.readouterr().out


@pytest.mark.parametrize("case", ["two", "dbrecv", "pg", "volume", "destination", "source"])
def test_selector_rejections_report_failure(monkeypatch, case):
    container = {"Id": "backend", "Config": {"Labels": {
        "com.docker.compose.project": "hram_production", "com.docker.compose.service": "backend"}},
        "Mounts": [{"Type": "volume", "Name": staging.VOLUME, "Destination": staging.DESTINATION,
                    "Source": "/var/lib/docker/volumes/volume/_data"}]}
    labels = container["Config"]["Labels"]
    mount = container["Mounts"][0]
    if case == "dbrecv":
        labels["dbrecv.enable"] = "true"
    elif case == "pg":
        labels["backup.pg.user"] = "user"
    elif case == "volume":
        mount["Name"] = "wrong"
    elif case == "destination":
        mount["Destination"] = "/wrong"
    elif case == "source":
        mount["Source"] = "/outside/_data"
    containers = [container, container] if case == "two" else [container]
    calls = []
    def command(args):
        calls.append(args)
        return "backend" if "ps" in args else json.dumps(containers)
    monkeypatch.setattr(staging, "command", command)
    with pytest.raises(ValueError):
        staging.selection(["docker"])
    assert staging.backup(["docker"], "restic", "repo", "research-prod") == staging.SELECTOR_FAILURE
    assert all("du" not in call for call in calls)


@pytest.mark.parametrize("import_failure", [True, False])
def test_staging_snapshot_failure_preserves_success(monkeypatch, capsys, import_failure):
    calls = []
    monkeypatch.setattr(backup.os, "uname", lambda: types.SimpleNamespace(nodename="research-prod"), raising=False)
    monkeypatch.setattr(backup, "RESTIC_REPO_LOCAL", "local")
    monkeypatch.setattr(backup, "RESTIC_REPO_B2", "b2")
    monkeypatch.setattr(backup, "determine_docker_command", lambda: ["docker"])
    monkeypatch.setattr(backup, "ensure_restic_available", lambda: None)
    monkeypatch.setattr(backup, "generate_paths_file", lambda: None)
    monkeypatch.setattr(backup, "perform_db_dumps", lambda: [])
    monkeypatch.setattr(backup, "record_b2_snapshot", lambda *_: None)
    monkeypatch.setattr(backup, "record_run_dumps", lambda *_: None)
    monkeypatch.setattr(backup, "run_restic", lambda url, name, **kw: (calls.append(name) or True, "snapshot"))
    monkeypatch.setattr(staging, "backup", lambda *args: calls.append("staging") or staging.SNAPSHOT_FAILURE)
    original_import = builtins.__import__
    def guarded_import(name, *args, **kwargs):
        if import_failure and name == "staging_set_snapshot":
            raise ImportError("unavailable")
        return original_import(name, *args, **kwargs)
    monkeypatch.setattr(builtins, "__import__", guarded_import)
    backup.main()
    assert calls == (["Local", "B2"] if import_failure else ["Local", "B2", "staging"])
    output = capsys.readouterr().out
    assert "STAGING_SET=snapshot_failure" in output
    assert "Backup Success" in output
