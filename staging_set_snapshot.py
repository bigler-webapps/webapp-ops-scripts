"""B2 tag hram-staging-set: absolute Docker volume _data paths contain
infrastructure/<selected>, runs/<selected>, jobs, scenarios and data.
This snapshot is for staging, not disaster recovery.
unsafe_path indicates a missing, symlinked, or escaping path, checked inside the backend container.
"""

import datetime
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import restic_rotation as rotation  # noqa: E402

TAG = "hram-staging-set"
MAX_BYTES = 10_000_000_000
TIMEOUT_SECONDS = 120
BACKUP_TIMEOUT_SECONDS = 3600
FORGET_TIMEOUT_SECONDS = 1800
UNSAFE_PATH = "unsafe_path"
SELECTOR_FAILURE = "selector_failure"
EMPTY_SELECTION = "empty_selection"
SIZE_EXCEEDED = "size_exceeded"
SNAPSHOT_FAILURE = "snapshot_failure"
SUCCESS = "ok"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,199}\Z", re.ASCII)
DESTINATION = "/app/hram_artifacts"
VOLUME = "hram_production_pipeline_artifacts_volume"


def command(args):
    return subprocess.run(args, capture_output=True, text=True, timeout=TIMEOUT_SECONDS, check=True).stdout


def selection(docker):
    ids = command(docker + ["ps", "-q"]).split()
    if not ids:
        raise ValueError("backend unavailable")
    containers = json.loads(command(docker + ["inspect"] + ids))
    matches = []
    for container in containers:
        labels = (container.get("Config") or {}).get("Labels") or {}
        if (labels.get("com.docker.compose.project") == "hram_production"
                and labels.get("com.docker.compose.service") == "backend"
                and labels.get("dbrecv.enable") != "true"
                and not any(k.startswith("backup.pg.") for k in labels)):
            matches.append(container)
    if len(matches) != 1:
        raise ValueError("backend ambiguous or unavailable")
    container = matches[0]
    mounts = [m for m in container.get("Mounts", []) if m.get("Type") == "volume"
              and m.get("Name") == VOLUME and m.get("Destination") == DESTINATION]
    if len(mounts) != 1 or not re.fullmatch(r"/var/lib/docker/volumes/[^/]+/_data", mounts[0].get("Source", "")):
        raise ValueError("volume unavailable")
    relative = []
    for subtree in ("infrastructure", "runs"):
        names = json.loads(command(docker + ["exec", container["Id"], "python", "manage.py",
                                             "staging_artifact_selection", subtree]))
        if not isinstance(names, list) or not all(isinstance(n, str) and NAME.fullmatch(n) for n in names):
            raise ValueError("invalid selection")
        if not names:
            return None
        relative.extend(subtree + "/" + name for name in sorted(set(names)))
    relative.extend(("jobs", "scenarios", "data"))
    return container["Id"], mounts[0]["Source"], relative


# Runs inside the backend container as its own user: the host volume path is not readable by the
# receiver account (/var/lib/docker is root-only), the mounted destination is. argv: root, paths...
# Exit 0 only when every component is present, none is a symlink and nothing escapes the root.
CHECK_SCRIPT = (
    "import os,stat,sys\n"
    "root=sys.argv[1]\n"
    "try:\n"
    " real=os.path.realpath(root)\n"
    " for path in sys.argv[2:]:\n"
    "  cur=root\n"
    "  for part in path.split('/'):\n"
    "   if part in ('','.','..'): sys.exit(1)\n"
    "   cur=os.path.join(cur,part)\n"
    "   if stat.S_ISLNK(os.lstat(cur).st_mode): sys.exit(1)\n"
    "  if os.path.commonpath((real,os.path.realpath(cur)))!=real: sys.exit(1)\n"
    "except (OSError,ValueError): sys.exit(1)\n"
)


def safe_paths(docker, container, relative):
    """Check the selected paths and their components inside the container, below the mounted destination.
    A failing check command (missing path, symlink, escape, script error) is unsafe; a timeout or a
    missing docker binary propagates and is reported as a selector failure."""
    try:
        command(docker + ["exec", container, "python", "-I", "-c", CHECK_SCRIPT, DESTINATION] + relative)
    except subprocess.CalledProcessError:
        return False
    return True


def retain(restic, repository, env, now, host):
    """Keep the newest three staging-set snapshots of the host over the whole repository family.

    The candidates are read like backup.py reads them; each surplus snapshot is forgotten by id in the
    repository that holds it. Fails closed: an unreadable candidate forgets nothing. False on any failure.
    """
    reads = rotation.read_candidates(restic, repository, env, now, host=host)
    try:
        plan = rotation.staging_forget_plan(reads, host)
    except rotation.RotationError as exc:
        print(f"staging set: retention skipped, nothing forgotten ({exc})")
        return False
    ok = True
    for name, snapshot_ids in plan.items():
        forget_env = dict(env, RESTIC_REPOSITORY=rotation.repository_url(repository, name))
        result = subprocess.run([restic, "forget", "--prune", "--"] + snapshot_ids, env=forget_env,
                                capture_output=True, text=True, timeout=FORGET_TIMEOUT_SECONDS)
        if result.returncode:
            print(f"staging set: {name}: forget failed")
            ok = False
    return ok


def backup(docker, restic, repository, host, now=None):
    """Snapshot the staging set into the ACTIVE repository derived from the delivered URL and `now` (UTC)."""
    try:
        selected = selection(docker)
        if selected is None:
            return EMPTY_SELECTION
        container, root, relative = selected
        # This narrows the TOCTOU window; restic reads the paths later.
        if not safe_paths(docker, container, relative):
            return UNSAFE_PATH
        # du runs as the backend user, which has access to its mounted artifacts;
        # do not follow symlinks, matching restic's default behaviour.
        paths = [DESTINATION + "/" + path for path in relative]
        output = command(docker + ["exec", container, "du", "-sb", "--total", "--"] + paths)
        size = int(output.strip().splitlines()[-1].split()[0])
        if size > MAX_BYTES:
            return SIZE_EXCEEDED
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, IndexError):
        return SELECTOR_FAILURE

    env = os.environ.copy()
    now = now or datetime.datetime.now(datetime.timezone.utc)
    try:
        env["RESTIC_REPOSITORY"] = rotation.active_repository_url(repository, now)
    except rotation.RotationError as exc:
        print(f"staging set: {exc}")
        return SNAPSHOT_FAILURE
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n") as path_file:
            # --files-from-raw reads NUL-separated names; a newline would be part of the name.
            path_file.write("".join(root + "/" + path + "\0" for path in relative))
            path_file.flush()
            result = subprocess.run([restic, "backup", "--host", host, "--tag", TAG,
                                     "--files-from-raw", path_file.name], env=env, capture_output=True, text=True,
                                    timeout=BACKUP_TIMEOUT_SECONDS)
        if result.returncode:
            return SNAPSHOT_FAILURE
        if not retain(restic, repository, env, now, host):
            return SNAPSHOT_FAILURE
    except (OSError, subprocess.SubprocessError):
        return SNAPSHOT_FAILURE
    return SUCCESS  # exactly the code: backup.py prints it as STAGING_SET=<code>, which the receiver matches closed
