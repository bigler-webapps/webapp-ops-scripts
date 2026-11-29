import pytest

import stack_recovery as r
from test_stack_recovery import FakeDocker, make_test_state


pytestmark = pytest.mark.skipif(r.fcntl is None, reason="Linux flock is required")


@pytest.fixture
def setup(tmp_path):
    root, lock = make_test_state(tmp_path)
    record = dict(schema=r.SCHEMA_VERSION, project="demo_staging", app="demo", source="refresh", operation_id="old",
                  status="recovery-required", database="completed", artifacts="completed",
                  migration="failed", checks="failed", cutover={}, repair_ids=["repair-1"])
    r.record_repair("repair-1", "demo_staging", "demo", "refresh", "run-old", root)
    r._write_json(r.state_path("demo_staging", root), record)
    r._write_startup_gate("demo_staging", "blocked", record, root)
    docker = FakeDocker()
    def admission(project="demo_staging", app="demo", source="refresh"):
        return r.StagingDeployAdmission(project, app, source, lock_path=lock, state_root=root, runner=docker)
    return root, lock, record, docker, admission


def test_verified_closes_recovery_and_repairs(setup):
    root, _, _, _, admission = setup
    evidence = dict(source_sha="abc", run_id="42", attempt="1", image_digest="sha256:abc",
                    one_shot_services=["init-volumes"], services=["backend", "db", "init-volumes"])
    with admission() as deploy:
        deploy.before_activate()
        assert r.read_startup_gate("demo_staging", root)["gate"] == "open"
        result = deploy.verified(evidence)
    assert result["status"] == "completed"
    assert result["migration"] == result["checks"] == "completed"
    assert result["completed_by_deploy"] == {k: evidence[k] for k in ("source_sha", "run_id", "attempt", "image_digest")}
    assert r._read_json(root / "repairs" / "repair-1.json")["status"] == "completed"
    assert r.read_startup_gate("demo_staging", root)["gate"] == "open"


def test_failed_release_blocks_and_stops_current_services(setup):
    root, _, _, docker, admission = setup
    with admission() as deploy:
        deploy.before_activate()
        result = deploy.failed()
    assert result["status"] == "recovery-required"
    assert r.read_startup_gate("demo_staging", root)["gate"] == "blocked"
    assert not docker.items["be1111111111"]["State"]["Running"]
    assert docker.items["be1111111111"]["HostConfig"]["RestartPolicy"]["Name"] == "no"
    assert docker.items["db1111111111"]["State"]["Running"]


@pytest.mark.parametrize("field,value", [("database", "failed"), ("artifacts", "failed"),
                                         ("cutover", {"state": "restored"})])
def test_refuses_incomplete_phases(setup, field, value):
    root, _, record, _, admission = setup
    record[field] = value
    r._write_json(r.state_path("demo_staging", root), record)
    with pytest.raises(r.RecoveryError):
        admission().admit()


@pytest.mark.parametrize("kwargs", [dict(app="foreign"), dict(source="restore")])
def test_refuses_foreign_identity(setup, kwargs):
    with pytest.raises(r.RecoveryError):
        setup[-1](**kwargs).admit()


def test_refuses_gate_with_foreign_project_record(setup):
    root, _, record, _, admission = setup
    record["project"] = "other_staging"
    r._write_json(r.state_path("demo_staging", root), record)
    with pytest.raises(r.RecoveryError):
        admission().admit()


def test_lock_is_held_until_failure(setup):
    _, lock, _, _, admission = setup
    deploy = admission()
    assert deploy.admit() is True
    other = r._open_lock(lock)
    try:
        with pytest.raises(BlockingIOError):
            r.fcntl.flock(other, r.fcntl.LOCK_EX | r.fcntl.LOCK_NB)
        deploy.failed()
        r.fcntl.flock(other, r.fcntl.LOCK_EX | r.fcntl.LOCK_NB)
    finally:
        import os
        os.close(other)


def test_refuses_production_and_host_markers(setup):
    root, _, record, _, admission = setup
    prod = {**record, "project": "demo"}
    r._write_json(r.state_path("demo", root), prod)
    r._write_startup_gate("demo", "blocked", prod, root)
    with pytest.raises(r.RecoveryError):
        admission(project="demo").admit()
    r._write_json(r._host_reservation_path(root), {"status": "active"})
    with pytest.raises(r.RecoveryError):
        admission().admit()
    r._host_reservation_path(root).unlink()
    r._write_json(r._auto_restart_path(root), {"status": "active"})
    with pytest.raises(r.RecoveryError):
        admission().admit()


def test_inert_open_gate(setup):
    root, _, record, docker, admission = setup
    record["status"] = "completed"
    record["closure_provenance"] = {"reason": "manual"}
    r._write_json(r.state_path("demo_staging", root), record)
    r._write_startup_gate("demo_staging", "open", record, root)
    with admission() as deploy:
        deploy.before_activate()
        assert deploy.verified({})["closure_provenance"] == record["closure_provenance"]
    assert not docker.calls


def test_closure_provenance_survives_later_transaction(setup):
    root, lock, record, docker, _ = setup
    record.update(status="completed", closure_provenance={"reason": "manual"})
    r._write_json(r.state_path("demo_staging", root), record)
    r._write_startup_gate("demo_staging", "open", record, root)
    with r.RecoveryTransaction("demo_staging", "demo", "old", "refresh", state_root=root,
                               lock_path=lock, runner=docker) as tx:
        assert tx.complete()["closure_provenance"] == record["closure_provenance"]
    with r.RecoveryTransaction("demo_staging", "demo", "new", "refresh", state_root=root,
                               lock_path=lock, runner=docker) as tx:
        assert tx.record["closure_provenance"] == record["closure_provenance"]


def test_unhealthy_release_cannot_verify(setup):
    _, _, _, docker, admission = setup
    docker.items["be1111111111"]["State"]["Health"] = {"Status": "starting"}
    with admission() as deploy:
        deploy.before_activate()
        with pytest.raises(r.RecoveryError):
            deploy.verified(dict(source_sha="a", run_id="b", attempt="1", image_digest="d",
                                 one_shot_services=["init-volumes"], services=["backend"]))


def test_sdk_admit_resolves_identity_and_close_before_activation(setup):
    root, lock, _, docker, _ = setup
    deploy = r.StagingDeployAdmission("demo_staging", lock_path=lock, state_root=root, runner=docker)
    assert deploy.admit() is True
    assert (deploy.app, deploy.source, deploy.operation_id) == ("demo", "refresh", "staging-deploy")
    deploy.close()
    deploy.close()
    assert r.read_startup_gate("demo_staging", root)["gate"] == "blocked"
    assert r.read_status("demo_staging", root)["status"] == "recovery-required"
    assert deploy.fd is None
    assert not any(call[1] == "start" for call in docker.calls)


@pytest.mark.parametrize("field,value", [("app", "other"), ("source", "restore")])
def test_sdk_omitted_identity_refuses_gate_record_mismatch(setup, field, value):
    root, lock, record, docker, _ = setup
    record[field] = value
    r._write_json(r.state_path("demo_staging", root), record)
    deploy = r.StagingDeployAdmission("demo_staging", lock_path=lock, state_root=root, runner=docker)
    with pytest.raises(r.RecoveryError):
        deploy.admit()
    assert deploy.fd is None


def test_sdk_refuses_project_app_mismatch(setup):
    root, lock, record, docker, _ = setup
    record.update(project="other_staging")
    r._write_json(r.state_path("other_staging", root), record)
    r._write_startup_gate("other_staging", "blocked", record, root)
    deploy = r.StagingDeployAdmission("other_staging", lock_path=lock, state_root=root, runner=docker)
    with pytest.raises(r.RecoveryError):
        deploy.admit()
    assert deploy.fd is None


def test_sdk_close_after_activation(setup):
    root, _, _, _, admission = setup
    deploy = admission()
    assert deploy.admit() is True
    deploy.before_activate()
    deploy.close()
    assert r.read_startup_gate("demo_staging", root)["gate"] == "blocked"


def test_sdk_failed_after_verified_is_noop(setup):
    root, _, _, _, admission = setup
    deploy = admission()
    assert deploy.admit() is True
    deploy.before_activate()
    result = deploy.verified(dict(source_sha="a", run_id="b", attempt="1", image_digest="d",
                                  one_shot_services=["init-volumes"], services=["backend"]))
    deploy.failed()
    deploy.close()
    assert r.read_status("demo_staging", root) == result
    assert result["status"] == "completed"
    assert r.read_startup_gate("demo_staging", root)["gate"] == "open"


def test_sdk_inert_admit_returns_true(setup):
    root, _, record, _, admission = setup
    record["status"] = "completed"
    r._write_json(r.state_path("demo_staging", root), record)
    r._write_startup_gate("demo_staging", "open", record, root)
    deploy = admission()
    assert deploy.admit() is True
    deploy.close()
    assert r.read_startup_gate("demo_staging", root)["gate"] == "open"


def deploy_evidence():
    return dict(source_sha="abc", run_id="42", attempt="1", image_digest="sha256:abc",
                one_shot_services=["init-volumes"], services=["backend", "db", "init-volumes"])


@pytest.mark.parametrize("field", ["source_sha", "run_id", "attempt", "image_digest"])
@pytest.mark.parametrize("value", [None, "  ", "x" * 257])
def test_review_provenance_refused(setup, field, value):
    evidence = deploy_evidence()
    if value is None:
        del evidence[field]
    else:
        evidence[field] = value
    with setup[-1]() as deploy:
        deploy.before_activate()
        with pytest.raises(r.RecoveryError, match="provenance"):
            deploy.verified(evidence)


@pytest.mark.parametrize("field,value", [("status", "completed"), ("project", "other_staging"),
                                          ("app", "other"), ("source", "restore"), (None, None)])
def test_review_invalid_repair_leaves_record_unresolved(setup, field, value):
    root, _, _, _, admission = setup
    path = root / "repairs" / "repair-1.json"
    if field is None:
        path.unlink()
    else:
        repair = r._read_json(path)
        repair[field] = value
        r._write_json(path, repair)
    with admission() as deploy:
        deploy.before_activate()
        with pytest.raises(r.RecoveryError, match="repair identity"):
            deploy.verified(deploy_evidence())
        assert r.read_status("demo_staging", root)["status"] == "recovery-required"


@pytest.mark.parametrize("inventory", [None, "backend", ["backend", 1]])
def test_review_invalid_service_list_refused(setup, inventory):
    evidence = deploy_evidence()
    if inventory is None:
        del evidence["services"]
    else:
        evidence["services"] = inventory
    with setup[-1]() as deploy:
        deploy.before_activate()
        with pytest.raises(r.RecoveryError, match="service inventory"):
            deploy.verified(evidence)


@pytest.mark.parametrize("case", ["empty", "foreign", "unlabelled", "stopped", "missing"])
def test_review_invalid_container_inventory_refused(setup, case):
    import subprocess

    _, _, _, docker, admission = setup
    evidence = deploy_evidence()
    deploy = admission()
    if case == "empty":
        original_runner = deploy.runner
        def runner(cmd, **kwargs):
            if cmd[1:5] == ["ps", "-a", "-q", "-f"]:
                return subprocess.CompletedProcess(cmd, 0, "", "")
            return original_runner(cmd, **kwargs)
        deploy.runner = runner
    elif case == "foreign":
        docker.items["be1111111111"]["Config"]["Labels"]["com.docker.compose.project"] = "other"
    elif case == "unlabelled":
        del docker.items["be1111111111"]["Config"]["Labels"]["com.docker.compose.service"]
    elif case == "stopped":
        docker.items["be1111111111"]["State"]["Running"] = False
    else:
        evidence["services"].append("worker")
    try:
        deploy.admit()
        deploy.before_activate()
        with pytest.raises(r.RecoveryError):
            deploy.verified(evidence)
    finally:
        deploy.close()
