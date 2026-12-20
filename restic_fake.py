"""A fake restic CLI over several named repositories, for the rotation tests (no restic, no B2).

A repository is identified by the last path segment of RESTIC_REPOSITORY. `subprocess_run` stands in for
subprocess.run, `run_cmd` for backup.run_cmd. Every repository command is recorded in `calls` as
(repository name, argument list after the binary).
"""

import json
import types

MISSING_STDERR = ("Fatal: unable to open config file: Stat: The specified key does not exist.\n"
                  "Is there a repository at the following location?\ns3:https://example.test/bucket/restic")
DENIED_STDERR = ("Fatal: unable to open config file: Stat: Access Denied.\n"
                 "Is there a repository at the following location?\ns3:https://example.test/bucket/restic")


# `restic backup` flags that take a value; every other non-flag argument is a path to back up.
_BACKUP_VALUE_FLAGS = ("--host", "--tag", "--files-from", "--files-from-raw")


def snap(snapshot_id, time, tags=("daily",), host="h1", paths=("/srv/backups",)):
    return {"id": snapshot_id, "time": time, "tags": list(tags), "hostname": host, "paths": list(paths)}


class FakeRestic:
    def __init__(self, repos=None, unreadable=(), now_iso="2027-01-05T03:00:00.123456789+00:00"):
        self.repos = {name: list(snaps) for name, snaps in (repos or {}).items()}
        self.unreadable = set(unreadable)
        self.now_iso = now_iso
        self.calls = []
        self.created = 0

    def commands(self, verb, name=None):
        return [args for repo, args in self.calls if verb in args[:2] and (name is None or repo == name)]

    def _answer(self, cmd, env):
        args = list(cmd[1:])
        if args == ["version"]:
            return 0, "restic 0.16.4 compiled with go1.21 on linux/amd64\n", ""
        name = env["RESTIC_REPOSITORY"].rpartition("/")[2]
        self.calls.append((name, args))
        verb = next(a for a in args if not a.startswith("-"))
        if name in self.unreadable:
            return 1, "", DENIED_STDERR
        if verb == "init":
            if name in self.repos:
                return 1, "", "Fatal: create repository: config file already exists"
            self.repos[name] = []
            return 0, "created restic repository\n", ""
        if name not in self.repos:
            return 1, "", MISSING_STDERR
        if verb == "snapshots":
            host = args[args.index("--host") + 1] if "--host" in args else None
            return 0, json.dumps([s for s in self.repos[name] if host in (None, s["hostname"])]), ""
        if verb == "backup":
            self.created += 1
            snapshot_id = f"{self.created:08x}" + "0" * 56
            tags = [args[i + 1] for i, a in enumerate(args) if a == "--tag"]
            host = args[args.index("--host") + 1] if "--host" in args else ""
            paths = [a for i, a in enumerate(args[args.index("backup") + 1:], start=args.index("backup") + 1)
                     if not a.startswith("-") and args[i - 1] not in _BACKUP_VALUE_FLAGS]
            self.repos[name].append(snap(snapshot_id, self.now_iso, tags=tags, host=host, paths=paths))
            return 0, f"snapshot {snapshot_id[:8]} saved\n", ""
        if verb == "forget":
            ids = {a for a in args[args.index("forget") + 1:] if not a.startswith("-")}
            self.repos[name] = [s for s in self.repos[name] if s["id"] not in ids]
            return 0, "", ""
        return 0, "", ""  # unlock and anything else

    def subprocess_run(self, cmd, env=None, **kwargs):
        code, out, err = self._answer(cmd, env or {})
        return types.SimpleNamespace(returncode=code, stdout=out, stderr=err)

    def run_cmd(self, cmd, env=None, cwd=None, show_on_success=False):
        code, out, err = self._answer(cmd, env or {})
        return code == 0, out, err
