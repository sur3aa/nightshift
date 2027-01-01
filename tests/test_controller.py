"""The rules that decide who runs what, and what happens when a PC disappears."""
import base64
import csv
import datetime as dt
import json

import pytest


def queue(c, n=1, timeout=60, max_attempts=3):
    return c.create_job("test", [{"kind": "bash", "command": "true", "timeout": timeout}] * n, max_attempts)


def task(c, task_id):
    return c.query("SELECT * FROM tasks WHERE id=?", (task_id,))[0]


def age(c, task_id, seconds):
    """Pretend the task started `seconds` ago."""
    with c.tx() as con:
        con.execute("UPDATE tasks SET started=started-? WHERE id=?", (seconds, task_id))


def files(**named):
    return {k.replace("__", "."): base64.b64encode(v.encode()).decode() for k, v in named.items()}


@pytest.mark.parametrize("clock, open_", [
    ("21:39", False), ("21:40", True), ("03:00", True), ("08:24", True), ("08:25", False), ("12:00", False)])
def test_tasks_are_only_handed_out_at_night(controller, clock, open_):
    controller.CFG["ENFORCE_NIGHT_WINDOW"] = "1"
    now = dt.datetime.combine(dt.date(2027, 1, 5), dt.time.fromisoformat(clock))
    assert (controller.seconds_left_tonight(now) > 0) is open_


def test_a_task_that_would_run_into_the_morning_waits(controller, monkeypatch):
    queue(controller, timeout=3600)
    monkeypatch.setattr(controller, "seconds_left_tonight", lambda: 1800)
    assert controller.claim_task("pc-01") is None
    monkeypatch.setattr(controller, "seconds_left_tonight", lambda: 7200)
    assert controller.claim_task("pc-01")


def test_two_pcs_never_get_the_same_task(controller):
    queue(controller, n=2)
    claimed = [controller.claim_task(n) for n in ("pc-01", "pc-02", "pc-03")]
    assert claimed[0]["task_id"] != claimed[1]["task_id"]
    assert claimed[2] is None


def test_a_dead_pc_loses_its_task_to_the_next_one(controller):
    queue(controller)
    tid = controller.claim_task("pc-01")["task_id"]
    with controller.tx() as con:
        con.execute("UPDATE tasks SET lease_until=1")
    assert controller.claim_task("pc-02")["task_id"] == tid
    late = controller.store_result(tid, "pc-01", {"status": "done"})
    assert late["ok"] is False, "a late result from the first PC must not overwrite the second"


def test_a_task_that_keeps_dying_is_given_up(controller):
    job = queue(controller, max_attempts=2)
    for _ in range(2):
        assert controller.claim_task("pc-01")
        with controller.tx() as con:
            con.execute("UPDATE tasks SET lease_until=1")
    assert controller.claim_task("pc-01") is None
    assert controller.job_progress(job)[1] == {"lost": 1}


def test_the_morning_stop_does_not_use_up_an_attempt(controller):
    queue(controller, max_attempts=1)
    tid = controller.claim_task("pc-01")["task_id"]
    assert controller.store_result(tid, "pc-01", {"status": "interrupted"})["requeued"]
    assert task(controller, tid)["attempts"] == 0
    assert controller.claim_task("pc-02")["task_id"] == tid


def test_a_task_the_worker_forgot_is_queued_again(controller):
    queue(controller)
    tid = controller.claim_task("pc-01")["task_id"]
    age(controller, tid, 120)
    controller.record_heartbeat({"node": "pc-01", "running": [tid]})
    assert task(controller, tid)["status"] == "running"
    controller.record_heartbeat({"node": "pc-01", "running": []})
    assert task(controller, tid)["status"] == "pending"


def test_a_task_that_crashes_its_pc_is_given_up(controller):
    """The PC is back within minutes, long before the lease runs out."""
    job = queue(controller, max_attempts=2)
    for _ in range(2):
        tid = controller.claim_task("pc-01")["task_id"]
        age(controller, tid, 120)
        controller.record_heartbeat({"node": "pc-01", "running": []})
    assert controller.claim_task("pc-01") is None
    assert controller.query("SELECT status FROM jobs WHERE id=?", (job,))[0]["status"] == "done_with_errors"


def test_a_merge_that_fails_is_tried_again(controller, monkeypatch):
    job = queue(controller)
    tid = controller.claim_task("pc-01")["task_id"]
    real = controller.merge_job
    monkeypatch.setattr(controller, "merge_job", lambda *_: (_ for _ in ()).throw(PermissionError("open in Excel")))
    controller.store_result(tid, "pc-01", {"status": "done"})
    assert controller.query("SELECT status FROM jobs WHERE id=?", (job,))[0]["status"] == "running"
    monkeypatch.setattr(controller, "merge_job", real)
    controller.housekeeping()
    assert controller.query("SELECT status FROM jobs WHERE id=?", (job,))[0]["status"] == "done"
    assert (controller.RESULTS_DIR / job / "merged" / "summary.json").is_file()


def test_results_cannot_be_written_outside_the_job_folder(controller, tmp_path):
    queue(controller)
    tid = controller.claim_task("pc-01")["task_id"]
    controller.store_result(tid, "pc-01", {"status": "done", "files": files(**{"../../../escaped__txt": "x"})})
    assert not list(tmp_path.rglob("escaped.txt"))


def test_results_come_back_as_one_file(controller):
    job = queue(controller, n=2)
    for n, pc in enumerate(("pc-01", "pc-02")):
        t = controller.claim_task(pc)
        controller.store_result(t["task_id"], pc, {"status": "done", "files": files(
            rows__json=json.dumps([n]), table__csv=f"pc,value\n{pc},{n}\n")})
    merged = controller.RESULTS_DIR / job / "merged"
    assert json.loads((merged / "rows.json").read_text()) == [0, 1]
    assert list(csv.reader((merged / "table.csv").open())) == [["pc", "value"], ["pc-01", "0"], ["pc-02", "1"]]
    assert json.loads((merged / "summary.json").read_text())["status"] == "done"


def test_done_means_the_results_are_on_disk(controller, monkeypatch):
    job = queue(controller)
    tid = controller.claim_task("pc-01")["task_id"]
    during = []
    merge = controller.merge_job
    monkeypatch.setattr(controller, "merge_job", lambda *a: (
        during.append(controller.job_progress(job)[0]["status"]), merge(*a)))
    controller.store_result(tid, "pc-01", {"status": "done"})
    assert during == ["merging"]
    assert controller.job_progress(job)[0]["status"] == "done"


def test_a_merge_cut_off_by_a_restart_is_finished(controller):
    job = queue(controller)
    controller.store_result(controller.claim_task("pc-01")["task_id"], "pc-01", {"status": "done"})
    with controller.tx() as con:
        con.execute("UPDATE jobs SET status='merging'")
    controller.resume_merges()
    assert controller.job_progress(job)[0]["status"] == "done"


@pytest.mark.parametrize("lines, chunks", [(10, 3), (2, 12), (12, 12)])
def test_splitting_keeps_every_line_once(controller, tmp_path, lines, chunks):
    source = tmp_path / "in.txt"
    source.write_text("".join(f"line {i}\n" for i in range(lines)))
    parts = controller.split_input(source, chunks, tmp_path / "parts")
    assert len(parts) == min(lines, chunks)
    assert "".join(p.read_text() for p in parts) == source.read_text()


def test_the_api_refuses_a_wrong_token(controller):
    from fastapi.testclient import TestClient
    client = TestClient(controller.build_app())
    assert client.get("/api/ping").status_code == 401
    assert client.get("/api/ping", headers={"X-NightShift-Token": "guess"}).status_code == 401
    assert client.get("/api/ping", headers={"X-NightShift-Token": "test-token"}).status_code == 200


def test_a_power_cut_while_finishing_another_job_costs_no_attempt(controller, monkeypatch):
    """Found by the simulator, seed 1445: a task was given up that no PC had ever received."""
    finishing = queue(controller)
    controller.claim_task("pc-01")
    with controller.tx() as con:
        con.execute("UPDATE tasks SET lease_until=0, max_attempts=1 WHERE job_id=?", (finishing,))
    waiting = queue(controller)

    class PowerCut(BaseException):
        pass

    def cut(*_):
        raise PowerCut
    monkeypatch.setattr(controller, "merge_job", cut)
    with pytest.raises(PowerCut):
        controller.claim_task("pc-02")
    task = controller.query("SELECT status, attempts FROM tasks WHERE job_id=?", (waiting,))[0]
    assert (task["status"], task["attempts"]) == ("pending", 0)
