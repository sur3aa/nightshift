"""Faults found by trying to break v0.4.1. Every test here failed on it."""
import argparse
import csv
import io
import json
import os
import signal
import time
import types

import pytest

from conftest import ROOT, load
from test_controller import age, files, queue, task


def run_script(script, **options):
    given = dict(script=str(script), input=None, split=False, chunks=None, broadcast=False, nodes=None, repeat=1,
                 extra=None, args=None, env=None, timeout=60, retries=2, name=None)
    return argparse.Namespace(**{**given, **options})


def merged(c, job):
    return c.RESULTS_DIR / job / "merged"


def deliver(c, outputs):
    job = queue(c)
    answer = c.store_result(c.claim_task("pc-01")["task_id"], "pc-01", {"status": "done", "files": files(**outputs)})
    assert answer["ok"]
    return job


# ---------------------------------------------------------------- results
@pytest.mark.parametrize("name", ["summary.json", "Summary.json", "stdout_all.txt"])
def test_a_result_called_like_one_of_our_own_files_is_kept(controller, name):
    job = deliver(controller, {name: '["mine"]'})
    found = [p for p in merged(controller, job).iterdir() if "mine" in p.read_text()]
    assert found, sorted(p.name for p in merged(controller, job).iterdir())
    assert json.loads((merged(controller, job) / "summary.json").read_text())["job_id"] == job
    assert (merged(controller, job) / "stdout_all.txt").read_text().startswith("===== chunk")


def test_names_that_windows_does_not_allow_are_changed_not_lost(controller):
    """The jobs run on Linux, where all of these are fine. The results land on Windows."""
    names = ["at 08:30.txt", "what?.txt", "what*.txt", "nul.txt", "ends with a dot.", "Same.txt", "same.txt", "a/b:c.txt"]
    job = deliver(controller, {n: f"content {i}" for i, n in enumerate(names)})
    folder = controller.RESULTS_DIR / job / "tasks" / "000" / "output"
    found = {p.read_text() for p in folder.rglob("*") if p.is_file()}
    assert found == {f"content {i}" for i in range(len(names))}
    for p in folder.rglob("*"):
        assert not set(p.name) & set('<>:"|?*'), p.name
    assert len({str(p).lower() for p in folder.rglob("*")}) == len(list(folder.rglob("*")))


def test_a_pc_that_still_reports_its_task_keeps_it(controller):
    """A slow download or a controller that was away used to cost a finished task its result."""
    queue(controller, timeout=60)
    tid = controller.claim_task("pc-01")["task_id"]
    age(controller, tid, 600)
    with controller.tx() as con:
        con.execute("UPDATE tasks SET lease_until=?", (time.time() + 1,))
    controller.record_heartbeat({"node": "pc-01", "running": [tid]})
    controller.record_heartbeat({"node": "pc-02", "running": [tid]})
    assert task(controller, tid)["lease_until"] > time.time() + 60
    controller.record_heartbeat({"node": "pc-01", "running": []})
    assert task(controller, tid)["status"] == "pending"


def test_only_the_pc_that_has_a_task_can_keep_it(controller):
    queue(controller)
    tid = controller.claim_task("pc-01")["task_id"]
    with controller.tx() as con:
        con.execute("UPDATE tasks SET lease_until=1")
    controller.record_heartbeat({"node": "pc-02", "running": [tid]})
    assert task(controller, tid)["lease_until"] == 1


# ---------------------------------------------------------------- cancelling
def cancel(c, job):
    c.cmd_cancel(argparse.Namespace(job=job))


def test_cancelling_a_finished_job_changes_nothing(controller):
    job = deliver(controller, {"a.txt": "x"})
    cancel(controller, job)
    assert controller.job_progress(job)[0]["status"] == "done"


@pytest.mark.parametrize("end", ["morning", "crash"])
def test_a_cancelled_task_does_not_wait_for_ever(controller, end):
    job = queue(controller)
    tid = controller.claim_task("pc-01")["task_id"]
    cancel(controller, job)
    if end == "morning":
        controller.store_result(tid, "pc-01", {"status": "interrupted"})
    else:
        age(controller, tid, 120)
        controller.record_heartbeat({"node": "pc-01", "running": []})
    assert controller.job_progress(job)[1] == {"cancelled": 1}
    assert (merged(controller, job) / "summary.json").is_file()


# ---------------------------------------------------------------- the night
def test_a_task_longer_than_the_night_is_refused(controller):
    """It used to wait in the queue for ever, and nothing said why."""
    controller.CFG["ENFORCE_NIGHT_WINDOW"] = "1"
    queue(controller, timeout=10 * 3600)
    with pytest.raises(SystemExit):
        queue(controller, timeout=11 * 3600)
    controller.CFG["ENFORCE_NIGHT_WINDOW"] = "0"
    queue(controller, timeout=11 * 3600)


@pytest.mark.parametrize("key, value", [("HARD_STOP", "8.25"), ("HARD_STOP", "25:00"), ("NIGHT_START", "21"), ("NIGHT_START", "08:25")])
def test_the_controller_does_not_start_with_a_wrong_time(controller, monkeypatch, capsys, key, value):
    import uvicorn
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: None)
    monkeypatch.setattr(controller.threading, "Thread", lambda **k: types.SimpleNamespace(start=lambda: None))
    args = argparse.Namespace(host=None, port=None)
    controller.cmd_serve(args)
    controller.CFG[key] = value
    with pytest.raises(SystemExit):
        controller.cmd_serve(args)
    assert key in capsys.readouterr().err


@pytest.mark.skipif(not hasattr(time, "tzset"), reason="the time zone can only be changed on Linux")
@pytest.mark.parametrize("night, hours", [((2026, 10, 2), 10.75), ((2026, 10, 3), 9.75), ((2027, 4, 3), 11.75)])
def test_the_night_the_clocks_change(controller, monkeypatch, night, hours):
    """Melbourne, October: 08:25 comes an hour sooner than the clock on the wall suggests."""
    controller.CFG["ENFORCE_NIGHT_WINDOW"] = "1"
    monkeypatch.setenv("TZ", "Australia/Melbourne")
    time.tzset()
    try:
        assert controller.seconds_left_tonight(controller.dt.datetime(*night, 21, 40)) == hours * 3600
    finally:
        monkeypatch.undo()
        time.tzset()


# ---------------------------------------------------------------- splitting
def split(c, tmp_path, name, data, n):
    source = tmp_path / name
    source.write_bytes(data)
    return [p.read_bytes() for p in c.split_input(source, n, tmp_path / "parts")]


def test_a_line_is_only_split_where_it_ends(controller, tmp_path):
    rows = [{"text": f"one\u2028two\x85three\x0cfour {i}"} for i in range(4)]
    data = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows).encode()
    parts = split(controller, tmp_path, "rows.jsonl", data, 2)
    assert len(parts) == 2 and b"".join(parts) == data


def test_a_csv_field_can_have_lines_in_it(controller, tmp_path):
    rows = [["id", "note"]] + [[str(i), f"first\n\nsecond, \"{i}\""] for i in range(6)]
    text = io.StringIO()
    csv.writer(text).writerows(rows)
    parts = split(controller, tmp_path, "notes.csv", text.getvalue().encode(), 4)
    read = [list(csv.reader(io.StringIO(p.decode(), newline=""))) for p in parts]
    assert len(read) == 4 and all(r[0] == rows[0] for r in read)
    assert [row for r in read for row in r[1:]] == rows[1:]


def test_splitting_leaves_every_byte_alone(controller, tmp_path):
    """Old Excel files are not UTF-8, and Windows must not add its own line endings."""
    data = "name\ncafé\nnaïve\n".encode("cp1252")
    assert b"".join(split(controller, tmp_path, "names.txt", data, 3)) == data


def test_utf16_is_refused_and_a_json_mark_is_not(controller, tmp_path):
    """PowerShell 5.1 writes the first with > and the second with Out-File -Encoding utf8."""
    assert split(controller, tmp_path, "list.json", b"\xef\xbb\xbf[1, 2]", 2) == [b"[1]", b"[2]"]
    with pytest.raises(SystemExit):
        split(controller, tmp_path, "list.txt", "a\nb\n".encode("utf-16"), 2)


# ---------------------------------------------------------------- queueing
def test_two_files_with_the_same_name_are_refused(controller, tmp_path):
    """The second was dropped and the job ran with the first."""
    for folder in ("a", "b"):
        (tmp_path / folder).mkdir()
        (tmp_path / folder / "config.yaml").write_text(folder)
    script = tmp_path / "job.py"
    script.write_text("")
    with pytest.raises(SystemExit):
        controller.cmd_run_script(run_script(script, extra=[str(tmp_path / f / "config.yaml") for f in "ab"]))
    assert not controller.query("SELECT * FROM jobs")


def test_a_file_the_worker_would_refuse_is_refused_when_queueing(controller, tmp_path):
    script, clash = tmp_path / "job.py", tmp_path / "output"
    script.write_text("")
    clash.write_text("")
    with pytest.raises(SystemExit):
        controller.cmd_run_script(run_script(script, extra=[str(clash)]))


def test_a_shell_script_saved_on_windows_runs_on_linux(controller, tmp_path):
    script = tmp_path / "job.sh"
    script.write_bytes(b"#!/bin/bash\r\necho hello\r\n")
    controller.cmd_run_script(run_script(script))
    sent = next(controller.JOBS_DIR.rglob("job.sh"))
    assert sent.read_bytes() == b"#!/bin/bash\necho hello\n"
    assert script.read_bytes().count(b"\r") == 2, "the original is left alone"


# ---------------------------------------------------------------- the worker
linux = pytest.mark.skipif(os.name == "nt", reason="the worker runs in Linux (WSL2)")


@pytest.fixture
def worker(tmp_path, monkeypatch):
    monkeypatch.setenv("WORK_ROOT", str(tmp_path / "work"))
    monkeypatch.setenv("LOG_TAIL_BYTES", "1000")
    w = load("worker_under_test", ROOT / "node" / "worker.py")
    w.WORK_ROOT.mkdir()
    w.results = []
    monkeypatch.setattr(w, "send_result", w.results.append)

    def too_long(*_):
        raise TimeoutError("the worker is stuck")
    signal.signal(signal.SIGALRM, too_long)
    signal.alarm(25)
    yield w
    signal.alarm(0)


def run(w, command, **more):
    w.run_task({"task_id": "t1", "job_id": "j1", "kind": "bash", "command": command, "timeout": 30, **more})
    assert w.held_task_ids() == [], "the task is let go"
    assert len(w.results) == 1
    return w.results[0]


def alive(pid):
    try:
        with open(f"/proc/{pid}/stat") as f:
            return f.read().rsplit(")", 1)[1].split()[0] != "Z"
    except FileNotFoundError:
        return False


@linux
def test_one_damaged_result_does_not_block_the_others(worker, monkeypatch):
    """The power went while a result was being saved. Every result after it was stuck on that PC."""
    worker.PENDING_DIR.mkdir()
    (worker.PENDING_DIR / "a.json").write_text('{"task_id": "a", "sta')
    for tid in ("b", "c", "d"):
        (worker.PENDING_DIR / f"{tid}.json").write_text(json.dumps({"task_id": tid}))
    sent = []

    def api(method, path, body=None, timeout=30):
        if body["task_id"] == "b":
            raise worker.urllib.error.HTTPError(path, 500, "broken", {}, None)
        sent.append(body["task_id"])
    monkeypatch.setattr(worker, "api_json", api)
    worker.flush_pending()
    assert sent == ["c", "d"]
    assert worker.held_task_ids() == ["b"], "the damaged one is given back, the refused one is tried again"


@linux
@pytest.mark.parametrize("command", ["sleep 300 & echo $!", "(trap '' TERM; while :; do sleep 1; done) & echo $!; sleep 300"])
def test_nothing_a_job_started_is_left_running(worker, command):
    result = run(worker, command, timeout=2)
    pid = int(result["stdout"].split()[0])
    time.sleep(0.3)
    assert not alive(pid)


@linux
@pytest.mark.parametrize("trick", ["rm -rf output; ln -s {secret} output", "ln -sf {secret}/worker.env _stdout.txt", "rm _stderr.txt; mkfifo _stderr.txt"])
def test_a_job_cannot_make_the_worker_read_for_it(worker, tmp_path, trick):
    """The worker runs as root, the job doesn't."""
    secret = tmp_path / "etc"
    secret.mkdir()
    (secret / "worker.env").write_text("API_TOKEN=hunter2")
    result = run(worker, trick.format(secret=secret))
    assert "hunter2" not in result["stdout"] and not result["files"]


@linux
def test_an_output_that_cannot_be_read_still_gives_a_result(worker, monkeypatch):
    def gone(_):
        raise PermissionError("output")
    monkeypatch.setattr(worker, "collect_outputs", gone)
    result = run(worker, "echo hello")
    assert result["status"] == "error" and "PermissionError" in result["error"]
    assert "hello" in result["stdout"]


@linux
def test_a_job_that_starts_during_the_morning_stop_is_stopped(worker, monkeypatch):
    real = worker.subprocess.Popen

    def popen(*a, **k):
        p = real(*a, **k)
        worker.stop_event.set()     # the signal arrives before the job is on the list to be killed
        worker._kill_all()
        return p
    monkeypatch.setattr(worker.subprocess, "Popen", popen)
    began = time.time()
    assert run(worker, "sleep 20")["status"] == "interrupted"
    assert time.time() - began < 10


@linux
def test_python_files_can_start_with_an_underscore(worker):
    assert worker.safe_name("__init__.py") == "__init__.py"
    for name in ("_stdout.txt", "_stderr.txt", "output", ".."):
        with pytest.raises(ValueError):
            worker.safe_name(name)
