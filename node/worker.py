#!/usr/bin/env python3
"""
NightShift worker agent - runs inside WSL2 on every lab PC (systemd service
'nightshift-worker', started at night, stopped at SLEEP_TIME).

Loop
----
* Heartbeat every 15 s  ->  POST /api/heartbeat   (so `controller.py nodes`
  can show who is alive and what it is running).
* When a slot is free   ->  GET  /api/tasks/next?node=<name>
  (204 = nothing to do; the controller also refuses new work close to the
  morning cut-off so nothing gets killed half way).
* For each task: make a fresh folder  /var/lib/nightshift/sandbox/<task_id>/,
  download the task's files into it, run it as the unprivileged 'nsjob' user
  with a timeout, low CPU priority and its own process group.
* Send the result back  ->  POST /api/tasks/<task_id>/result  as JSON:
  status, exit code, duration, stdout/stderr tails and every file the job
  wrote into $OUTPUT_DIR (base64). If the controller PC is unreachable the result is
  kept on disk and re-sent later.
* On SIGTERM (morning stop) running jobs are killed and reported as
  'interrupted'; the controller puts them back in the queue for the next night.

Task kinds (sent by the controller)
-----------------------------------
  python : <venv python> -u <script> [args...]
  shell  : bash <script> [args...]
  bash   : bash -c "<command>"

Environment every job gets
--------------------------
  INPUT_FILE   path of this task's input chunk (if any)
  OUTPUT_DIR   write your result files here (JSON recommended) - they are
               sent back and merged on the controller PC
  TASK_DIR, TASK_ID, JOB_ID, CHUNK_INDEX, CHUNK_COUNT, NODE_NAME
  plus any --env KEY=VALUE you passed to the controller.

"Sandbox" = throw-away folder + separate Linux user + timeout + memory cap
(systemd MemoryMax) + no access to the API token. It is NOT protection
against hostile code: only run scripts you trust.

Standard library only.
"""
import base64
import json
import os
import pwd
import shutil
import signal
import socket
import stat
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

VERSION = "1.1"


def _env(name, default=""):
    return os.environ.get(name, default).strip()


# ---------------------------------------------------------------- settings
CONTROLLER_URL = _env("CONTROLLER_URL").rstrip("/")
API_TOKEN = _env("API_TOKEN")
NODE_NAME = _env("NODE_NAME") or socket.gethostname().lower()
MAX_CONCURRENT = max(1, int(_env("MAX_CONCURRENT", "2")))
POLL_INTERVAL = float(_env("POLL_INTERVAL", "5"))
HEARTBEAT_INTERVAL = float(_env("HEARTBEAT_INTERVAL", "15"))
WORK_ROOT = Path(_env("WORK_ROOT") or str(Path.home() / "sandbox"))
JOB_USER = _env("JOB_USER")                     # 'nsjob' (only used when running as root)
MAX_RESULT_BYTES = int(_env("MAX_RESULT_BYTES", str(25 * 1024 * 1024)))
LOG_TAIL_BYTES = int(_env("LOG_TAIL_BYTES", str(64 * 1024)))
KEEP_TASK_DIRS = _env("KEEP_TASK_DIRS", "0") == "1"
PENDING_DIR = WORK_ROOT / "_pending_results"

# Variables a job must never see
SECRET_ENV = {"API_TOKEN", "CONTROLLER_URL", "INVOCATION_ID", "NOTIFY_SOCKET", "JOURNAL_STREAM"}

# ---------------------------------------------------------------- state
stop_event = threading.Event()
running = {}              # task_id -> Popen (None while the task is preparing)
delivering = set()         # finished, but the controller doesn't have the result yet
running_lock = threading.Lock()
task_threads = []


def log(msg):
    print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} [{NODE_NAME}] {msg}", flush=True)


# ---------------------------------------------------------------- HTTP
def _request(method, path, body=None, timeout=30):
    headers = {
        "X-NightShift-Token": API_TOKEN,
        "X-NightShift-Node": NODE_NAME,
        "User-Agent": f"nightshift-worker/{VERSION}",
    }
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(CONTROLLER_URL + path, data=data, method=method, headers=headers)
    return urllib.request.urlopen(req, timeout=timeout)


def api_json(method, path, body=None, timeout=30):
    with _request(method, path, body, timeout) as r:
        raw = r.read()
        if r.status == 204 or not raw:
            return None
        return json.loads(raw)


def download(path, dest):
    with _request("GET", path, timeout=600) as r, open(dest, "wb") as f:
        shutil.copyfileobj(r, f, 1024 * 1024)


def q(s):
    return urllib.parse.quote(str(s), safe="")


# ---------------------------------------------------------------- node info
_ts_cache = {"ip": "", "at": 0.0}


def tailscale_ip():
    if time.time() - _ts_cache["at"] > 300:
        try:
            out = subprocess.run(["tailscale", "ip", "-4"], capture_output=True, text=True, timeout=5)
            _ts_cache["ip"] = (out.stdout.strip().splitlines() or [""])[0]
        except Exception:
            pass
        _ts_cache["at"] = time.time()
    return _ts_cache["ip"]


def system_info():
    info = {"cpus": os.cpu_count() or 0}
    try:
        info["load1"] = round(os.getloadavg()[0], 2)
    except OSError:
        pass
    try:
        mem = {}
        with open("/proc/meminfo") as f:
            for line in f:
                k, v = line.split(":", 1)
                mem[k] = int(v.strip().split()[0])
        info["mem_total_mb"] = mem.get("MemTotal", 0) // 1024
        info["mem_avail_mb"] = mem.get("MemAvailable", 0) // 1024
    except Exception:
        pass
    return info


def held_task_ids():
    """Every task this node still owns: running, uploading, or saved on disk.

    The controller re-queues a task its node stops reporting, so a finished task
    must stay in this list until the result has been delivered.
    """
    with running_lock:
        ids = set(running) | delivering
    if PENDING_DIR.exists():
        ids |= {p.stem for p in PENDING_DIR.glob("*.json")}
    return sorted(ids)


def heartbeat_loop():
    while not stop_event.is_set():
        ids = held_task_ids()
        body = {"node": NODE_NAME, "running": ids, "slots": MAX_CONCURRENT,
                "version": VERSION, "ts_ip": tailscale_ip(), **system_info()}
        try:
            api_json("POST", "/api/heartbeat", body, timeout=15)
        except Exception as e:  # controller down / PC asleep - keep trying
            log(f"heartbeat failed: {e}")
        stop_event.wait(HEARTBEAT_INTERVAL)


# ---------------------------------------------------------------- helpers
def safe_name(name):
    """File names from the controller must be plain names, never paths."""
    base = os.path.basename(str(name).replace("\\", "/"))
    if base in ("", ".", "..", "output", "_stdout.txt", "_stderr.txt"):
        raise ValueError(f"bad file name: {name!r}")
    return base


def job_identity():
    """(uid, gid, home) of the job user when we run as root, else None."""
    if not JOB_USER or os.geteuid() != 0:
        return None
    pw = pwd.getpwnam(JOB_USER)
    return pw.pw_uid, pw.pw_gid, pw.pw_dir


def chown_tree(path, uid, gid):
    for root, dirs, files in os.walk(path):
        os.chown(root, uid, gid)
        for n in dirs + files:
            os.chown(os.path.join(root, n), uid, gid, follow_symlinks=False)


def kill_group(p, grace=5.0):
    """Ask the job to stop, then kill it and everything it started (Chromium etc.)."""
    try:
        os.killpg(p.pid, signal.SIGTERM)
        p.wait(timeout=grace)
    except (ProcessLookupError, subprocess.TimeoutExpired):
        pass
    kill_leftovers(p)
    p.wait()


def kill_leftovers(p):
    """The job itself can be gone while something it started in the background is still running."""
    try:
        os.killpg(p.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def open_job_file(path):
    """Open a file the job could have replaced. The worker is root, so it must not follow a link
    to a file the job can't read itself, or wait on a pipe."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError(f"{path} is not a plain file")
    return os.fdopen(fd, "rb")


def tail(path, limit=LOG_TAIL_BYTES):
    try:
        with open_job_file(path) as f:
            size = os.fstat(f.fileno()).st_size
            if size > limit:
                f.seek(size - limit)
            data = f.read()
        text = data.decode("utf-8", errors="replace")
        return ("...[truncated]...\n" + text) if size > limit else text
    except OSError:
        return ""


def collect_outputs(out_dir):
    files, skipped, total = {}, [], 0
    if out_dir.is_symlink():
        return files, skipped
    for p in sorted(out_dir.rglob("*")):
        if p.is_symlink() or not p.is_file():
            continue
        rel = p.relative_to(out_dir).as_posix()
        size = p.stat().st_size
        if total + size > MAX_RESULT_BYTES:
            skipped.append(rel)
            continue
        with open_job_file(p) as f:
            files[rel] = base64.b64encode(f.read()).decode("ascii")
        total += size
    return files, skipped


def child_env(task, tdir, input_name, home):
    env = {k: v for k, v in os.environ.items() if k not in SECRET_ENV}
    env.update({
        "TASK_ID": task["task_id"],
        "JOB_ID": task["job_id"],
        "CHUNK_INDEX": str(task.get("idx", 0)),
        "CHUNK_COUNT": str(task.get("chunk_count", 1)),
        "NODE_NAME": NODE_NAME,
        "TASK_DIR": str(tdir),
        "OUTPUT_DIR": str(tdir / "output"),
        "PYTHONUNBUFFERED": "1",
        "HOME": home,
        "PATH": str(Path(sys.executable).parent) + os.pathsep + env.get("PATH", "/usr/bin:/bin"),
    })
    if input_name:
        env["INPUT_FILE"] = str(tdir / input_name)
    for k, v in (task.get("env") or {}).items():
        if k not in SECRET_ENV:
            env[str(k)] = str(v)
    return env


# ---------------------------------------------------------------- run a task
def run_task(task):
    tid = task["task_id"]
    tdir = WORK_ROOT / tid
    started = time.time()
    status, exit_code, error = "error", None, ""
    try:
        if tdir.exists():
            shutil.rmtree(tdir)
        (tdir / "output").mkdir(parents=True)

        # 1. files
        input_name = None
        for f in task.get("files", []):
            name = safe_name(f["name"])
            download(f"/api/tasks/{q(tid)}/files/{q(f['name'])}", tdir / name)
            if f.get("role") == "input":
                input_name = name

        # 2. command line
        kind = task.get("kind")
        args = [str(a) for a in task.get("args") or []]
        if kind == "python":
            cmd = [sys.executable, "-u", safe_name(task["script_name"])] + args
        elif kind == "shell":
            cmd = ["bash", safe_name(task["script_name"])] + args
        elif kind == "bash":
            cmd = ["bash", "-c", task["command"]]
        else:
            raise ValueError(f"unknown task kind {kind!r}")
        cmd = ["nice", "-n", "10"] + cmd

        # 3. drop privileges to the job user
        ident = job_identity()
        popen_extra = {}
        home = str(tdir)
        if ident:
            uid, gid, home = ident
            chown_tree(tdir, uid, gid)
            os.chmod(tdir, 0o700)
            popen_extra = {"user": uid, "group": gid, "extra_groups": [], "umask": 0o077}

        timeout = int(task.get("timeout") or 3600)
        log(f"start {tid} ({kind}) timeout={timeout}s")
        with open(tdir / "_stdout.txt", "wb") as so, open(tdir / "_stderr.txt", "wb") as se:
            if stop_event.is_set():
                raise InterruptedError("worker is stopping")
            p = subprocess.Popen(cmd, cwd=tdir, env=child_env(task, tdir, input_name, home),
                                 stdin=subprocess.DEVNULL, stdout=so, stderr=se,
                                 start_new_session=True, **popen_extra)
            with running_lock:
                running[tid] = p
            if stop_event.is_set():      # the stop came while the job was starting, so nobody else kills it
                kill_group(p, grace=3)
            try:
                exit_code = p.wait(timeout=timeout)
                status = "done" if exit_code == 0 else "failed"
                kill_leftovers(p)
            except subprocess.TimeoutExpired:
                kill_group(p)
                exit_code, status, error = -9, "timeout", f"killed after {timeout}s"
        if stop_event.is_set() and status != "done":
            status = "interrupted"
    except InterruptedError as e:
        status, error = "interrupted", str(e)
    except Exception:
        status, error = ("interrupted" if stop_event.is_set() else "error"), traceback.format_exc()
    finally:
        with running_lock:
            delivering.add(tid)
            running.pop(tid, None)

    files, skipped = {}, []
    if (tdir / "output").exists() and status != "interrupted":
        try:
            files, skipped = collect_outputs(tdir / "output")
        except Exception:
            status, error = "error", traceback.format_exc()
    finished = time.time()
    result = {
        "task_id": tid, "job_id": task.get("job_id"), "node": NODE_NAME,
        "status": status, "exit_code": exit_code, "error": error[-8000:],
        "started": started, "finished": finished, "duration_sec": round(finished - started, 2),
        "stdout": tail(tdir / "_stdout.txt"), "stderr": tail(tdir / "_stderr.txt"),
        "files": files, "skipped_files": skipped,
    }
    log(f"end   {tid}: {status} exit={exit_code} {result['duration_sec']}s files={len(files)}")
    try:
        send_result(result)
    finally:
        with running_lock:
            delivering.discard(tid)
    if not KEEP_TASK_DIRS:
        shutil.rmtree(tdir, ignore_errors=True)


# ---------------------------------------------------------------- results
def send_result(result):
    tid = result["task_id"]
    for attempt in range(5):
        try:
            api_json("POST", f"/api/tasks/{q(tid)}/result", result, timeout=300)
            return True
        except urllib.error.HTTPError as e:
            if e.code in (400, 401, 403, 404, 409, 413):
                log(f"result for {tid} rejected by controller: HTTP {e.code}")
                return False
            err = e
        except Exception as e:
            err = e
        if stop_event.is_set() and attempt >= 1:
            break
        time.sleep(min(60, 5 * 2 ** attempt))
    PENDING_DIR.mkdir(parents=True, exist_ok=True)
    part = PENDING_DIR / f"{tid}.part"          # a power cut must not leave half a result
    part.write_text(json.dumps(result))
    os.replace(part, PENDING_DIR / f"{tid}.json")
    log(f"could not deliver result for {tid} ({err}); saved for later")
    return False


def flush_pending():
    if not PENDING_DIR.exists():
        return
    for p in sorted(PENDING_DIR.glob("*.json")):
        try:
            result = json.loads(p.read_text())
        except (OSError, ValueError) as e:
            log(f"saved result {p.stem} is damaged ({e}); the task will run again")
            p.unlink(missing_ok=True)
            continue
        try:
            api_json("POST", f"/api/tasks/{q(p.stem)}/result", result, timeout=300)
            p.unlink()
            log(f"delivered saved result {p.stem}")
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                break
            if e.code in (400, 404, 409, 413):
                p.unlink()
            # anything else: keep it, but don't let it hold up the others
        except Exception:
            break


# ---------------------------------------------------------------- shutdown
def _kill_all():
    with running_lock:
        procs = [p for p in running.values() if p is not None]
    for p in procs:
        kill_group(p, grace=3)


def on_signal(signum, _frame):
    if not stop_event.is_set():
        log(f"signal {signum}: stopping, running tasks will be reported as interrupted")
        stop_event.set()
        threading.Thread(target=_kill_all, daemon=True).start()


# ---------------------------------------------------------------- main
def main():
    if not CONTROLLER_URL or not API_TOKEN:
        log("CONTROLLER_URL / API_TOKEN missing (see /etc/nightshift/worker.env)")
        sys.exit(2)
    WORK_ROOT.mkdir(parents=True, exist_ok=True)
    os.chmod(WORK_ROOT, 0o711)
    for d in WORK_ROOT.iterdir():                   # leftovers from last night
        if d.is_dir() and d != PENDING_DIR:
            shutil.rmtree(d, ignore_errors=True)

    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    threading.Thread(target=heartbeat_loop, daemon=True).start()
    log(f"worker {VERSION} up: controller={CONTROLLER_URL} slots={MAX_CONCURRENT} "
        f"job_user={JOB_USER or '(same user)'} python={sys.executable}")

    backoff = POLL_INTERVAL
    while not stop_event.is_set():
        flush_pending()
        with running_lock:
            busy = len(running)
        if busy >= MAX_CONCURRENT:
            stop_event.wait(1)
            continue
        try:
            task = api_json("GET", f"/api/tasks/next?node={q(NODE_NAME)}", timeout=30)
            backoff = POLL_INTERVAL
        except Exception as e:
            log(f"poll failed: {e}")
            stop_event.wait(backoff)
            backoff = min(60.0, backoff * 2)
            continue
        if not task:
            stop_event.wait(POLL_INTERVAL)
            continue
        with running_lock:
            running[task["task_id"]] = None        # reserve the slot right away
        t = threading.Thread(target=run_task, args=(task,), daemon=True)
        task_threads.append(t)
        t.start()

    log("waiting up to 30 s for tasks to report...")
    deadline = time.time() + 30
    for t in task_threads:
        t.join(max(0.0, deadline - time.time()))
    log("worker stopped")


if __name__ == "__main__":
    main()
