"""Real workers, as separate processes, against a real controller. Linux only, like the worker."""
import json
import os
import socket
import subprocess
import sys
import threading
import time

import pytest

from conftest import ROOT, load

pytestmark = pytest.mark.skipif(os.name == "nt", reason="the worker runs in Linux (WSL2)")


@pytest.fixture
def cluster(controller, tmp_path):
    import uvicorn
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(controller.build_app(), host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=server.run, daemon=True).start()
    procs = []

    def start(name):
        inherited = {k: v for k, v in os.environ.items() if not k.startswith("NIGHTSHIFT_")}
        env = {**inherited, "CONTROLLER_URL": f"http://127.0.0.1:{port}", "API_TOKEN": "test-token",
               "NODE_NAME": name, "WORK_ROOT": str(tmp_path / name), "POLL_INTERVAL": "0.2",
               "HEARTBEAT_INTERVAL": "0.3", "MAX_CONCURRENT": "1"}
        p = subprocess.Popen([sys.executable, str(ROOT / "node" / "worker.py")], env=env)
        procs.append(p)
        return p

    yield controller, start
    for p in procs:
        p.terminate()
    for p in procs:
        p.wait(timeout=40)
    server.should_exit = True


def wait_for(check, seconds=30):
    end = time.time() + seconds
    while time.time() < end:
        if check():
            return
        time.sleep(0.1)
    raise AssertionError("timed out")


def status(c, job):
    return c.job_progress(job)[0]["status"]


def test_twelve_nodes_share_one_job(cluster, tmp_path):
    c, start = cluster
    source = tmp_path / "lines.txt"
    source.write_text("".join(f"line number {i}\n" for i in range(48)))
    script = ROOT / "controller" / "examples" / "word_count.py"
    specs = [{"kind": "python", "script_name": script.name, "timeout": 60, "files": [
        {"name": script.name, "src": str(script), "role": "script", "shared": True},
        {"name": source.name, "src": str(part), "role": "input"}]}
        for part in c.split_input(source, 24, tmp_path / "parts")]
    job = c.create_job("words", specs)
    for n in range(1, 13):
        start(f"pc-{n:02d}")
    wait_for(lambda: status(c, job) == "done", 60)
    rows = json.loads((c.RESULTS_DIR / job / "merged" / "word_counts.json").read_text())
    assert [r["text"] for r in rows] == [f"line number {i}" for i in range(48)]
    assert len({r["node"] for r in rows}) > 1


def test_jobs_cannot_see_the_token(cluster):
    c, start = cluster
    job = c.create_job("env", [{"kind": "bash", "command": "env > $OUTPUT_DIR/env.txt", "timeout": 30}])
    start("pc-01")
    wait_for(lambda: status(c, job) == "done")
    assert "test-token" not in (c.RESULTS_DIR / job / "merged" / "env.txt").read_text()


def test_the_morning_stop_puts_work_back_in_the_queue(cluster):
    c, start = cluster
    job = c.create_job("long", [{"kind": "bash", "command": "sleep 60", "timeout": 90}])
    worker = start("pc-01")
    wait_for(lambda: c.job_progress(job)[1].get("running"))
    time.sleep(0.5)
    worker.terminate()
    wait_for(lambda: c.job_progress(job)[1] == {"pending": 1})


def test_a_finished_task_stays_owned_until_its_result_arrives(tmp_path, monkeypatch):
    """A long task used to be re-queued, and its result thrown away, if a heartbeat
    went out after it finished but before the upload was complete."""
    monkeypatch.setenv("WORK_ROOT", str(tmp_path))
    w = load("worker_under_test", ROOT / "node" / "worker.py")
    seen = []
    monkeypatch.setattr(w, "send_result", lambda result: seen.append(w.held_task_ids()))
    w.run_task({"task_id": "t1", "job_id": "j1", "kind": "bash", "command": "true", "timeout": 30})
    assert seen == [["t1"]], "still reported during the upload"
    assert w.held_task_ids() == [], "released afterwards"
    w.PENDING_DIR.mkdir()
    (w.PENDING_DIR / "t2.json").write_text("{}")
    assert w.held_task_ids() == ["t2"], "a result saved to disk is still reported"
