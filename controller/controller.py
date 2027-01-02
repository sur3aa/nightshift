#!/usr/bin/env python3
"""
NightShift Controller - runs on the controller PC.

One file, two roles:

  1. API server (FastAPI) that the 12 lab-PC workers talk to over Tailscale:
        python controller.py serve
     Keep this running in its own terminal while the cluster works.

  2. CLI that you use to queue work and look at results (any other terminal):
        python controller.py init                    # first time: token + config
        python controller.py nodes                   # who is online?
        python controller.py run-cmd "nproc && free -m"          # on every online node
        python controller.py run-script job.py --input urls.txt --split
        python controller.py status [JOB_ID]
        python controller.py wait JOB_ID             # follow progress live
        python controller.py merge JOB_ID            # rebuild results/JOB_ID/merged
        python controller.py retry JOB_ID | cancel JOB_ID

How work flows
--------------
* Jobs are stored in SQLite (data/nightshift.db). You can queue them in the
  afternoon - nothing runs until the nodes wake at 21:45 and start polling.
* A job is split into tasks. Unpinned tasks are pulled by whichever node has
  a free slot (fast nodes simply do more). Broadcast tasks are pinned to one
  node each.
* A task that is lost (node crashed / went to sleep) is re-queued when its
  lease expires; a task stopped by the 08:30 shutdown comes back as
  'interrupted' and is re-queued straight away.
* The controller does not hand out a task whose timeout would run past
  HARD_STOP (08:25 by default), so nothing gets cut in half in the morning.
* Each result is saved to results/<job>/tasks/<nnn>/ and, when the job
  finishes, everything is merged into results/<job>/merged/:
      *.json   lists are concatenated, other JSON becomes a list (chunk order)
      *.jsonl / *.ndjson / *.txt / *.log   concatenated
      *.csv    concatenated, header kept once
      other    copied as name__<chunk>.ext
      stdout_all.txt + summary.json

Requirements: Python 3.10+, pip install -r requirements.txt (fastapi, uvicorn).
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import html
import io
import json
import os
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
JOBS_DIR = DATA_DIR / "jobs"
RESULTS_DIR = BASE_DIR / "results"
DB_PATH = DATA_DIR / "nightshift.db"
ENV_PATH = BASE_DIR / "controller.env"

DEFAULTS = {
    "API_TOKEN": "",
    "HOST": "127.0.0.1",            # set to the controller PC's Tailscale IP by `init`
    "PORT": "8765",
    "NODE_PREFIX": "nightshift",
    "EXPECTED_NODES": "12",
    "HEARTBEAT_STALE": "60",        # seconds without heartbeat -> worker offline
    "DEFAULT_TIMEOUT": "3600",      # per task, seconds
    "ENFORCE_NIGHT_WINDOW": "1",    # 0 = hand out tasks at any time (daytime tests)
    "NIGHT_START": "21:40",
    "HARD_STOP": "08:25",           # no task may still be running at this time
}


# =========================================================================
# Config
# =========================================================================
def load_config() -> dict:
    cfg = dict(DEFAULTS)
    if ENV_PATH.exists():
        for raw in ENV_PATH.read_text(encoding="utf-8-sig").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            cfg[k.strip()] = v.strip().strip('"').strip("'")
    for k in DEFAULTS:                       # NIGHTSHIFT_PORT=9000 etc. override
        if os.environ.get("NIGHTSHIFT_" + k):
            cfg[k] = os.environ["NIGHTSHIFT_" + k]
    return cfg


CFG = load_config()


def die(msg: str, code: int = 1):
    print(f"error: {msg}", file=sys.stderr)
    sys.exit(code)


# =========================================================================
# Database
# =========================================================================
SCHEMA = """
CREATE TABLE IF NOT EXISTS nodes (
    name TEXT PRIMARY KEY, last_seen REAL, ts_ip TEXT,
    running INTEGER DEFAULT 0, slots INTEGER DEFAULT 0, info TEXT);
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, name TEXT, created REAL, status TEXT,
    total INTEGER, finished REAL);
CREATE TABLE IF NOT EXISTS tasks (
    id TEXT PRIMARY KEY, job_id TEXT, idx INTEGER, kind TEXT,
    command TEXT, script_name TEXT, args TEXT, files TEXT, env TEXT,
    timeout INTEGER, pinned_node TEXT, node TEXT, status TEXT,
    attempts INTEGER DEFAULT 0, max_attempts INTEGER DEFAULT 3,
    lease_until REAL, created REAL, started REAL, finished REAL, exit_code INTEGER);
CREATE INDEX IF NOT EXISTS idx_tasks_status ON tasks(status);
CREATE INDEX IF NOT EXISTS idx_tasks_job ON tasks(job_id);
"""
# task status: pending -> running -> done | failed | timeout | error | lost | cancelled
# job status : queued -> running -> merging -> done | done_with_errors | cancelled
OPEN_STATES = ("pending", "running")
_db_lock = threading.RLock()


def connect() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA busy_timeout=30000")
    con.executescript(SCHEMA)
    return con


@contextmanager
def tx():
    """One write transaction. Never nest these."""
    with _db_lock:
        con = connect()
        try:
            con.execute("BEGIN IMMEDIATE")
            yield con
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
        finally:
            con.close()


def query(sql: str, params=()) -> list:
    con = connect()
    try:
        return con.execute(sql, params).fetchall()
    finally:
        con.close()


# =========================================================================
# Night window
# =========================================================================
def _hhmm(s: str) -> dt.time:
    h, m = s.strip().split(":")
    return dt.time(int(h), int(m))


def night_length() -> int:
    """Seconds from NIGHT_START to HARD_STOP. A time that can't be read stops the program."""
    times = []
    for key in ("NIGHT_START", "HARD_STOP"):
        try:
            times.append(_hhmm(CFG[key]))
        except ValueError:
            die(f"{key}={CFG[key]} isn't a time. Write it like 08:25.")
    start, stop = (t.hour * 3600 + t.minute * 60 for t in times)
    if start == stop:
        die("NIGHT_START and HARD_STOP are the same, so there would be no night.")
    return (stop - start) % 86400 if CFG["ENFORCE_NIGHT_WINDOW"] == "1" else 10 ** 9


def seconds_left_tonight(now: Optional[dt.datetime] = None) -> int:
    """Seconds until HARD_STOP, or 0 during the day (no new tasks)."""
    if CFG["ENFORCE_NIGHT_WINDOW"] != "1":
        return 10 ** 9
    now = now or dt.datetime.now()
    start, stop = _hhmm(CFG["NIGHT_START"]), _hhmm(CFG["HARD_STOP"])
    if stop <= now.time() < start:
        return 0
    stop_dt = dt.datetime.combine(now.date(), stop)
    if stop_dt <= now:
        stop_dt += dt.timedelta(days=1)
    # Real seconds, not clock-face ones: on two nights a year the clocks change before morning.
    return int(stop_dt.timestamp() - now.timestamp())


# =========================================================================
# Core logic (shared by API + CLI)
# =========================================================================
def new_job_id() -> str:
    return dt.datetime.now().strftime("j%Y%m%d-%H%M%S-") + secrets.token_hex(2)


TASK_FOLDER_NAMES = {"_stdout.txt", "_stderr.txt", "output"}


def create_job(name: str, specs: list, max_attempts: int = 3) -> str:
    """specs: [{kind, command|script_name, args, env, timeout, pinned_node,
                files:[{name, src, role, shared}]}]"""
    if not specs:
        die("nothing to queue")
    night = night_length()
    for s in specs:
        if int(s["timeout"]) + 60 > night:
            die(f"a timeout of {s['timeout']} s is longer than the night ({night} s), so the task would never start")
        names = [f["name"].lower() for f in s.get("files", [])]
        for n in names:
            if names.count(n) > 1:
                die(f"two files are called {n}; every file of a task needs its own name")
            if n in TASK_FOLDER_NAMES:
                die(f"{n} is used by the worker itself; give the file another name")
    job_id = new_job_id()
    jdir = JOBS_DIR / job_id
    jdir.mkdir(parents=True)
    now = time.time()
    rows = []
    for i, s in enumerate(specs):
        files = []
        for f in s.get("files", []):
            sub = "shared" if f.get("shared") else f"chunks/{i:03d}"
            dest = jdir / sub / f["name"]
            dest.parent.mkdir(parents=True, exist_ok=True)
            if not dest.exists():
                shutil.copy2(f["src"], dest)
                if dest.suffix.lower() in (".sh", ".bash"):   # saved on Windows, run by bash on Linux
                    dest.write_bytes(dest.read_bytes().replace(b"\r\n", b"\n"))
            files.append({"name": f["name"], "role": f.get("role", "file"), "path": f"{sub}/{f['name']}"})
        rows.append((f"{job_id}-t{i:03d}", job_id, i, s["kind"], s.get("command"), s.get("script_name"),
                     json.dumps(s.get("args", [])), json.dumps(files), json.dumps(s.get("env", {})),
                     int(s["timeout"]), s.get("pinned_node"), "pending", max_attempts, now))
    with tx() as con:
        con.execute("INSERT INTO jobs(id,name,created,status,total) VALUES(?,?,?,?,?)",
                    (job_id, name, now, "queued", len(rows)))
        con.executemany("""INSERT INTO tasks(id,job_id,idx,kind,command,script_name,args,files,env,
                           timeout,pinned_node,status,max_attempts,created)
                           VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", rows)
    return job_id


def cancelled(con, task, now: float) -> bool:
    """A cancelled job takes nothing back, or its tasks would stay pending for ever."""
    if con.execute("SELECT status FROM jobs WHERE id=?", (task["job_id"],)).fetchone()["status"] != "cancelled":
        return False
    con.execute("UPDATE tasks SET status='cancelled', finished=?, lease_until=NULL WHERE id=?", (now, task["id"]))
    return True


def give_back(con, task, now: float):
    """A node lost this task: back to pending, or 'lost' once its attempts are used up."""
    if cancelled(con, task, now):
        return
    if task["attempts"] < task["max_attempts"]:
        con.execute("UPDATE tasks SET status='pending', node=NULL, lease_until=NULL WHERE id=?", (task["id"],))
    else:
        con.execute("UPDATE tasks SET status='lost', finished=? WHERE id=?", (now, task["id"]))


def requeue_expired(con) -> set:
    """Tasks whose node vanished and never came back in time."""
    now = time.time()
    rows = con.execute("SELECT id, job_id, attempts, max_attempts FROM tasks "
                       "WHERE status='running' AND lease_until < ?", (now,)).fetchall()
    for r in rows:
        give_back(con, r, now)
    return {r["job_id"] for r in rows}


def claim_task(node: str) -> Optional[dict]:
    left = seconds_left_tonight()
    if left <= 0:
        return None
    # Finish other jobs before lending anything. The other way round, a power cut during
    # a merge used up an attempt of a task that no PC had ever received.
    with tx() as con:
        affected = requeue_expired(con)
    for j in affected:
        maybe_finish_job(j)
    with tx() as con:
        row = con.execute(
            """SELECT t.*, j.total AS job_total FROM tasks t JOIN jobs j ON j.id = t.job_id
               WHERE t.status='pending' AND j.status IN ('queued','running')
                 AND (t.pinned_node IS NULL OR t.pinned_node = ?)
                 AND t.timeout + 60 <= ?
               ORDER BY (t.pinned_node IS NULL), j.created, t.idx
               LIMIT 1""", (node, left)).fetchone()
        if row:
            now = time.time()
            con.execute("""UPDATE tasks SET status='running', node=?, attempts=attempts+1,
                           started=?, lease_until=? WHERE id=?""",
                        (node, now, now + row["timeout"] + 180, row["id"]))
            con.execute("UPDATE jobs SET status='running' WHERE id=? AND status='queued'", (row["job_id"],))
    if not row:
        return None
    return {
        "task_id": row["id"], "job_id": row["job_id"], "idx": row["idx"],
        "chunk_count": row["job_total"], "kind": row["kind"], "command": row["command"],
        "script_name": row["script_name"], "args": json.loads(row["args"] or "[]"),
        "env": json.loads(row["env"] or "{}"), "timeout": row["timeout"],
        "files": [{"name": f["name"], "role": f["role"]} for f in json.loads(row["files"] or "[]")],
    }


def record_heartbeat(body: dict):
    node = str(body.get("node", ""))[:100]
    if not node:
        return
    now = time.time()
    reported = set(body.get("running") or [])
    info = {k: body.get(k) for k in ("version", "cpus", "load1", "mem_total_mb", "mem_avail_mb")}
    affected = set()
    with tx() as con:
        con.execute("""INSERT INTO nodes(name,last_seen,ts_ip,running,slots,info) VALUES(?,?,?,?,?,?)
                       ON CONFLICT(name) DO UPDATE SET last_seen=excluded.last_seen, ts_ip=excluded.ts_ip,
                       running=excluded.running, slots=excluded.slots, info=excluded.info""",
                    (node, now, body.get("ts_ip") or "", len(reported), int(body.get("slots") or 0),
                     json.dumps(info)))
        # Worker restarted and forgot a task? Take it back now instead of waiting for the lease.
        # It still counts as an attempt: a task that crashes its PC must not go round forever.
        for r in con.execute("SELECT * FROM tasks WHERE status='running' AND node=?", (node,)).fetchall():
            if r["id"] in reported:
                # Still downloading, running or uploading. Renewed for an hour past the timeout at
                # most, so a result that can never be delivered doesn't hold the job up.
                until = min(now + 180, r["started"] + r["timeout"] + 3600)
                con.execute("UPDATE tasks SET lease_until=MAX(lease_until, ?) WHERE id=?", (until, r["id"]))
            elif r["started"] < now - 90:
                give_back(con, r, now)
                affected.add(r["job_id"])
    for j in affected:
        maybe_finish_job(j)


def task_result_dir(job_id: str, idx: int) -> Path:
    return RESULTS_DIR / job_id / "tasks" / f"{idx:03d}"


WINDOWS_DEVICES = re.compile(r"(con|prn|aux|nul|com\d|lpt\d)(\.|$)", re.I)


def windows_path(rel: str, taken: dict) -> Optional[str]:
    """Where to keep a file that a job called `rel`. None if it points outside the folder.

    Linux allows names that Windows doesn't (08:30.csv), and A.txt next to a.txt.
    `taken` remembers what this task has used so far.
    """
    parts = [p for p in str(rel).replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts or ".." in parts:
        return None
    path = ""
    for i, part in enumerate(parts):
        kind = "file" if i == len(parts) - 1 else "folder"
        part = re.sub(r'[<>:"|?*\x00-\x1f]', "_", part).rstrip(". ") or "_"
        if WINDOWS_DEVICES.match(part):
            part = "_" + part
        name, n = part, 1
        while (path + name).lower() in taken and "file" in (kind, taken[(path + name).lower()]):   # folders can be shared
            n += 1
            name = f"{Path(part).stem}~{n}{Path(part).suffix}"
        taken[(path + name).lower()] = kind
        path += name + ("/" if kind == "folder" else "")
    return path


def store_result(task_id: str, node: str, res: dict) -> dict:
    with tx() as con:
        row = con.execute("SELECT * FROM tasks WHERE id=?", (task_id,)).fetchone()
        if row is None:
            return {"ok": False, "reason": "unknown task"}
        if row["status"] != "running" or row["node"] != node:
            return {"ok": False, "reason": "stale result ignored (task was re-queued)"}
        status = res.get("status", "error")
        if status == "interrupted":
            # morning shutdown: does not count as a failed attempt
            if not cancelled(con, row, time.time()):
                con.execute("""UPDATE tasks SET status='pending', node=NULL, lease_until=NULL,
                               attempts=MAX(attempts-1,0) WHERE id=?""", (task_id,))
                return {"ok": True, "requeued": True}
        else:
            if status not in ("done", "failed", "timeout", "error"):
                status = "error"
            write_task_result(row, node, res)
            con.execute("UPDATE tasks SET status=?, finished=?, exit_code=?, lease_until=NULL WHERE id=?",
                        (status, time.time(), res.get("exit_code"), task_id))
        job_id = row["job_id"]
    maybe_finish_job(job_id)
    return {"ok": True}


def write_task_result(row, node: str, res: dict):
    d = task_result_dir(row["job_id"], row["idx"])
    if d.exists():
        shutil.rmtree(d)
    (d / "output").mkdir(parents=True)
    (d / "stdout.txt").write_text(res.get("stdout") or "", encoding="utf-8", errors="replace")
    (d / "stderr.txt").write_text(res.get("stderr") or "", encoding="utf-8", errors="replace")
    files = res.get("files") or {}
    saved, refused, taken = [], [], {}
    for rel, b64 in files.items():
        name = windows_path(rel, taken)
        if name is None:
            refused.append(rel)
            continue
        p = d / "output" / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(base64.b64decode(b64))
        saved.append(name)
    meta = {k: v for k, v in res.items() if k not in ("files", "stdout", "stderr")}
    meta.update(node=node, idx=row["idx"], task_id=row["id"], output_files=sorted(saved),
                skipped_files=sorted((res.get("skipped_files") or []) + refused))
    (d / "meta.json").write_text(json.dumps(meta, indent=2), encoding="utf-8")


def maybe_finish_job(job_id: str):
    with tx() as con:
        job = con.execute("SELECT * FROM jobs WHERE id=?", (job_id,)).fetchone()
        if not job or job["status"] in ("merging", "done", "done_with_errors"):
            return
        open_n = con.execute("SELECT COUNT(*) FROM tasks WHERE job_id=? AND status IN ('pending','running')",
                             (job_id,)).fetchone()[0]
        if open_n:
            return
        final = "cancelled"
        if job["status"] != "cancelled":
            bad = con.execute("SELECT COUNT(*) FROM tasks WHERE job_id=? AND status!='done'",
                              (job_id,)).fetchone()[0]
            final = "done" if bad == 0 else "done_with_errors"
            con.execute("UPDATE jobs SET status='merging' WHERE id=?", (job_id,))
    # 'done' must mean the merged results are on disk, so it is set after the merge.
    try:
        merge_job(job_id, final)
    except Exception as e:  # e.g. a merged file is open in Excel: housekeeping tries again
        print(f"could not merge {job_id}, will try again: {e}", file=sys.stderr)
        with tx() as con:
            con.execute("UPDATE jobs SET status='running' WHERE id=? AND status='merging'", (job_id,))
        return
    with tx() as con:
        con.execute("UPDATE jobs SET status=?, finished=? WHERE id=? AND status='merging'",
                    (final, time.time(), job_id))


def resume_merges():
    """Finish any merge that was cut off when the controller last stopped."""
    for r in query("SELECT id FROM jobs WHERE status='merging'"):
        with tx() as con:
            con.execute("UPDATE jobs SET status='running' WHERE id=?", (r["id"],))
        maybe_finish_job(r["id"])


# =========================================================================
# Merging results
# =========================================================================
OUR_FILES = {"summary.json", "stdout_all.txt"}
TEXT_CONCAT = {".jsonl", ".ndjson", ".txt", ".log", ".md"}


def merge_job(job_id: str, status: Optional[str] = None) -> Path:
    jdir = RESULTS_DIR / job_id
    tdirs = sorted(p for p in (jdir / "tasks").glob("*") if p.is_dir()) if (jdir / "tasks").exists() else []
    mdir = jdir / "merged"
    if mdir.exists():
        shutil.rmtree(mdir)
    mdir.mkdir(parents=True)

    groups: dict[str, list[tuple[str, Path]]] = {}
    summary = []
    with (mdir / "stdout_all.txt").open("w", encoding="utf-8") as so:
        for td in tdirs:
            meta = json.loads((td / "meta.json").read_text(encoding="utf-8")) if (td / "meta.json").exists() else {}
            summary.append({k: meta.get(k) for k in
                            ("idx", "task_id", "node", "status", "exit_code", "duration_sec", "output_files", "skipped_files")})
            so.write(f"===== chunk {td.name}  node={meta.get('node')}  status={meta.get('status')}  "
                     f"exit={meta.get('exit_code')} =====\n")
            if (td / "stdout.txt").exists():
                so.write((td / "stdout.txt").read_text(encoding="utf-8", errors="replace"))
            so.write("\n")
            out = td / "output"
            for f in sorted(out.rglob("*")) if out.exists() else []:
                if f.is_file():
                    groups.setdefault(f.relative_to(out).as_posix(), []).append((td.name, f))

    notes, merged_names = [], []
    for rel, items in sorted(groups.items()):
        name = rel
        while name.lower() in OUR_FILES or (name != rel and name in groups):
            name = "job_" + name
        if name != rel:
            notes.append(f"{rel}: that name is used by NightShift, so the merged file is called {name}")
        target = mdir / name
        target.parent.mkdir(parents=True, exist_ok=True)
        merged_names.append(name)
        suffix = target.suffix.lower()
        try:
            if suffix == ".json":
                data = [json.loads(p.read_text(encoding="utf-8")) for _, p in items]
                merged = [x for d in data for x in d] if all(isinstance(d, list) for d in data) else data
                target.write_text(json.dumps(merged, indent=2, ensure_ascii=False), encoding="utf-8")
            elif suffix == ".csv":
                with target.open("w", encoding="utf-8", newline="") as out_f:
                    header_written = False
                    for _, p in items:
                        lines = p.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
                        if not lines:
                            continue
                        if not header_written:
                            out_f.writelines(lines)
                            header_written = True
                        else:
                            out_f.writelines(lines[1:])
                        if lines[-1] and not lines[-1].endswith("\n"):
                            out_f.write("\n")
            elif suffix in TEXT_CONCAT:
                with target.open("wb") as out_f:
                    for _, p in items:
                        b = p.read_bytes()
                        out_f.write(b)
                        if b and not b.endswith(b"\n"):
                            out_f.write(b"\n")
            else:
                for idx, p in items:
                    shutil.copy2(p, target.with_name(f"{target.stem}__{idx}{target.suffix}"))
        except Exception as e:  # e.g. invalid JSON in one chunk -> keep every chunk's file
            notes.append(f"{rel}: could not merge ({e}); copied per chunk instead")
            for idx, p in items:
                shutil.copy2(p, target.with_name(f"{target.stem}__{idx}{target.suffix}"))

    job = query("SELECT * FROM jobs WHERE id=?", (job_id,))
    (mdir / "summary.json").write_text(json.dumps({
        "job_id": job_id,
        "name": job[0]["name"] if job else None,
        "status": status or (job[0]["status"] if job else None),
        "merged_at": dt.datetime.now().isoformat(timespec="seconds"),
        "merged_files": merged_names,
        "notes": notes,
        "tasks": summary,
    }, indent=2), encoding="utf-8")
    return mdir


# =========================================================================
# Tailscale + nodes
# =========================================================================
def tailscale_exe() -> Optional[str]:
    for c in (shutil.which("tailscale"), r"C:\Program Files\Tailscale\tailscale.exe"):
        if c and Path(c).exists():
            return c
    return None


def tailscale_peers() -> Optional[dict]:
    """{node_name: {online, ip}} for tailnet devices whose name starts with NODE_PREFIX."""
    exe = tailscale_exe()
    if not exe:
        return None
    try:
        out = subprocess.run([exe, "status", "--json"], capture_output=True, text=True, timeout=15)
        data = json.loads(out.stdout or "{}")
    except Exception:
        return None
    prefix = CFG["NODE_PREFIX"].lower()
    peers = {}
    for p in (data.get("Peer") or {}).values():
        host = (p.get("HostName") or "").lower()
        dns = (p.get("DNSName") or "").split(".")[0].lower()
        name = host if host.startswith(prefix) else dns
        if name.startswith(prefix):
            peers[name] = {"online": bool(p.get("Online")), "ip": (p.get("TailscaleIPs") or [""])[0]}
    return peers


def tailscale_self_ip() -> str:
    exe = tailscale_exe()
    if not exe:
        return ""
    try:
        out = subprocess.run([exe, "ip", "-4"], capture_output=True, text=True, timeout=10)
        return (out.stdout.strip().splitlines() or [""])[0]
    except Exception:
        return ""


def online_workers() -> list:
    return query("SELECT * FROM nodes WHERE last_seen >= ? ORDER BY name",
                 (time.time() - float(CFG["HEARTBEAT_STALE"]),))


def status_snapshot() -> dict:
    stale = float(CFG["HEARTBEAT_STALE"])
    now = time.time()
    nodes = [{"name": r["name"], "alive": (now - (r["last_seen"] or 0)) < stale, "last_seen": r["last_seen"],
              "ts_ip": r["ts_ip"], "running": r["running"], "slots": r["slots"],
              "info": json.loads(r["info"] or "{}")} for r in query("SELECT * FROM nodes ORDER BY name")]
    counts: dict = {}
    for r in query("SELECT job_id, status, COUNT(*) AS n FROM tasks GROUP BY job_id, status"):
        counts.setdefault(r["job_id"], {})[r["status"]] = r["n"]
    jobs = [{"id": j["id"], "name": j["name"], "status": j["status"], "total": j["total"],
             "created": j["created"], "counts": counts.get(j["id"], {})}
            for j in query("SELECT * FROM jobs ORDER BY created DESC LIMIT 30")]
    return {"time": now, "seconds_left_tonight": seconds_left_tonight(), "nodes": nodes, "jobs": jobs}


# =========================================================================
# Input splitting
# =========================================================================
def chunk_list(seq: list, n: int) -> list:
    n = max(1, min(n, len(seq))) if seq else 1
    k, m = divmod(len(seq), n)
    return [seq[i * k + min(i, m):(i + 1) * k + min(i + 1, m)] for i in range(n)]


def split_records(data: bytes, is_csv: bool) -> list:
    """Lines end at a newline and nowhere else. A CSV field in quotes can have newlines in it."""
    records, open_quote = [], False
    for line in io.BytesIO(data):
        if open_quote:
            records[-1] += line
        else:
            records.append(line)
        if is_csv and line.count(b'"') % 2:
            open_quote = not open_quote
    return records


def split_input(path: Path, n: int, outdir: Path) -> list:
    """Split a .json (list or object), .csv (header kept) or any text file (by line)."""
    suffix = path.suffix.lower()
    parts_out = []
    raw = path.read_bytes()
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        die(f"{path.name} is saved as UTF-16 (PowerShell's > does that). Save it as UTF-8 first.")
    if suffix == ".json":
        data = json.loads(raw.decode("utf-8-sig"))
        if isinstance(data, list):
            parts = chunk_list(data, n)
        elif isinstance(data, dict):
            parts = [dict(c) for c in chunk_list(list(data.items()), n)]
        else:
            die("JSON input must be a list or an object to be split")
        for i, part in enumerate(parts):
            p = outdir / f"{i:03d}" / path.name
            p.parent.mkdir(parents=True)
            p.write_bytes(json.dumps(part, ensure_ascii=False).encode("utf-8"))
            parts_out.append(p)
    else:
        lines = split_records(raw, suffix == ".csv")     # bytes, so any encoding comes out as it went in
        header = []
        if suffix == ".csv" and lines:
            header, lines = lines[:1], lines[1:]
        lines = [ln if ln.endswith(b"\n") else ln + b"\n" for ln in lines if ln.strip()]
        for i, part in enumerate(chunk_list(lines, n)):
            p = outdir / f"{i:03d}" / path.name
            p.parent.mkdir(parents=True)
            p.write_bytes(b"".join(header + part))
            parts_out.append(p)
    return parts_out


# =========================================================================
# API server
# =========================================================================
def build_app():
    from fastapi import Depends, FastAPI, Header, HTTPException, Query
    from fastapi.responses import FileResponse, HTMLResponse, Response

    token = CFG["API_TOKEN"]
    app = FastAPI(title="NightShift Controller", docs_url=None, redoc_url=None)

    def auth(x_nightshift_token: Optional[str] = Header(default=None)):
        if not x_nightshift_token or not secrets.compare_digest(x_nightshift_token, token):
            raise HTTPException(status_code=401, detail="bad token")

    guarded = [Depends(auth)]

    @app.get("/api/ping", dependencies=guarded)
    def ping():
        return {"ok": True, "time": time.time(), "seconds_left_tonight": seconds_left_tonight()}

    @app.post("/api/heartbeat", dependencies=guarded)
    def heartbeat(body: dict):
        record_heartbeat(body)
        return {"ok": True}

    @app.get("/api/tasks/next", dependencies=guarded)
    def next_task(node: str):
        task = claim_task(node)
        return task if task else Response(status_code=204)

    @app.get("/api/tasks/{task_id}/files/{name}", dependencies=guarded)
    def task_file(task_id: str, name: str, x_nightshift_node: Optional[str] = Header(default=None)):
        rows = query("SELECT * FROM tasks WHERE id=?", (task_id,))
        if not rows:
            raise HTTPException(404)
        row = rows[0]
        if row["node"] != x_nightshift_node:
            raise HTTPException(409, "task not assigned to this node")
        for f in json.loads(row["files"] or "[]"):
            if f["name"] == name:
                p = JOBS_DIR / row["job_id"] / f["path"]
                if p.exists():
                    return FileResponse(p, filename=name)
        raise HTTPException(404)

    @app.post("/api/tasks/{task_id}/result", dependencies=guarded)
    def task_result(task_id: str, body: dict, x_nightshift_node: Optional[str] = Header(default=None)):
        return store_result(task_id, x_nightshift_node or body.get("node", ""), body)

    @app.get("/api/status", dependencies=guarded)
    def api_status():
        return status_snapshot()

    @app.get("/", response_class=HTMLResponse)
    def dashboard(t: str = Query(default="", alias="token")):
        if not t or not secrets.compare_digest(t, token):
            return HTMLResponse("<h3>NightShift</h3><p>Open /?token=YOUR_API_TOKEN</p>", status_code=401)
        s = status_snapshot()
        e = html.escape
        node_rows = "".join(
            f"<tr><td>{e(n['name'])}</td><td class={'ok' if n['alive'] else 'off'}>{'online' if n['alive'] else 'offline'}</td>"
            f"<td>{n['running']}/{n['slots']}</td><td>{e(n['ts_ip'] or '')}</td>"
            f"<td>{e(str(n['info'].get('load1', '')))}</td><td>{e(str(n['info'].get('mem_avail_mb', '')))}</td>"
            f"<td>{fmt_age(n['last_seen'])}</td></tr>" for n in s["nodes"])
        job_rows = "".join(
            f"<tr><td>{e(j['id'])}</td><td>{e(j['name'] or '')}</td><td>{e(j['status'])}</td>"
            f"<td>{j['counts'].get('done', 0)}/{j['total']}</td><td>{j['counts'].get('running', 0)}</td>"
            f"<td>{j['counts'].get('pending', 0)}</td>"
            f"<td>{sum(v for k, v in j['counts'].items() if k not in ('done', 'running', 'pending'))}</td></tr>"
            for j in s["jobs"])
        alive = sum(1 for n in s["nodes"] if n["alive"])
        return f"""<!doctype html><html><head><meta charset=utf-8><meta http-equiv=refresh content=10>
<title>NightShift</title><style>
body{{font-family:system-ui,sans-serif;margin:24px;background:#0f1115;color:#e6e6e6}}
table{{border-collapse:collapse;margin-bottom:28px;min-width:640px}}td,th{{padding:6px 12px;border-bottom:1px solid #2a2d35;text-align:left}}
th{{color:#9aa0aa;font-weight:500}}.ok{{color:#4ade80}}.off{{color:#f87171}}h2{{font-weight:600}}</style></head><body>
<h2>NightShift - {alive}/{CFG['EXPECTED_NODES']} workers online</h2>
<p>Seconds left tonight for new tasks: {s['seconds_left_tonight'] if s['seconds_left_tonight'] < 10**8 else 'unlimited'}</p>
<table><tr><th>Node</th><th>Worker</th><th>Tasks</th><th>Tailscale IP</th><th>Load</th><th>Free MB</th><th>Heartbeat</th></tr>{node_rows}</table>
<table><tr><th>Job</th><th>Name</th><th>Status</th><th>Done</th><th>Running</th><th>Pending</th><th>Problems</th></tr>{job_rows}</table>
</body></html>"""

    return app


def housekeeping():
    """Every minute: re-queue expired leases and finish jobs that were left hanging."""
    with tx() as con:
        affected = requeue_expired(con)
    affected |= {r["id"] for r in query(
        """SELECT id FROM jobs j WHERE status IN ('queued','running') AND NOT EXISTS
           (SELECT 1 FROM tasks WHERE job_id=j.id AND status IN ('pending','running'))""")}
    for j in affected:
        maybe_finish_job(j)


def housekeeping_loop():
    while True:
        time.sleep(60)
        try:
            housekeeping()
        except Exception as e:
            print(f"housekeeping error: {e}", file=sys.stderr)


# =========================================================================
# CLI helpers
# =========================================================================
def fmt_age(ts) -> str:
    if not ts:
        return "-"
    s = int(time.time() - ts)
    if s < 120:
        return f"{s}s ago"
    if s < 7200:
        return f"{s // 60}m ago"
    if s < 172800:
        return f"{s // 3600}h ago"
    return f"{s // 86400}d ago"


def print_table(headers: list, rows: list):
    rows = [[("" if c is None else str(c)) for c in r] for r in rows]
    widths = [max([len(h)] + [len(r[i]) for r in rows]) for i, h in enumerate(headers)]
    print("  ".join(h.ljust(w) for h, w in zip(headers, widths)))
    print("  ".join("-" * w for w in widths))
    for r in rows:
        print("  ".join(c.ljust(w) for c, w in zip(r, widths)))


def job_progress(job_id: str) -> tuple:
    job = query("SELECT * FROM jobs WHERE id=?", (job_id,))
    if not job:
        die(f"no such job: {job_id}")
    counts = {r["status"]: r["n"] for r in query(
        "SELECT status, COUNT(*) AS n FROM tasks WHERE job_id=? GROUP BY status", (job_id,))}
    return job[0], counts


def parse_env_pairs(pairs: list) -> dict:
    env = {}
    for p in pairs or []:
        if "=" not in p:
            die(f"--env expects KEY=VALUE, got {p!r}")
        k, v = p.split("=", 1)
        env[k] = v
    return env


def resolve_targets(nodes_arg: Optional[str]) -> list:
    if nodes_arg:
        return [n.strip().lower() for n in nodes_arg.split(",") if n.strip()]
    return [r["name"] for r in online_workers()]


def queued_msg(job_id: str, n: int):
    print(f"queued job {job_id} with {n} task(s)")
    left = seconds_left_tonight()
    if left <= 0:
        print(f"  (daytime: tasks start after {CFG['NIGHT_START']} when the nodes wake up)")
    print(f"  follow it:  python controller.py wait {job_id}")
    print(f"  results  :  {RESULTS_DIR / job_id / 'merged'}")


# =========================================================================
# CLI commands
# =========================================================================
def cmd_init(args):
    if ENV_PATH.exists() and not args.force:
        cfg = load_config()
        print(f"{ENV_PATH.name} already exists (use --force to regenerate the token).")
    else:
        ip = tailscale_self_ip() or "127.0.0.1"
        token = secrets.token_urlsafe(32)
        ENV_PATH.write_text(f"""# NightShift controller settings (created {dt.datetime.now():%Y-%m-%d %H:%M})
# Keep this file private - API_TOKEN lets anyone on your tailnet queue jobs.
API_TOKEN={token}
# Listen only on the controller PC's Tailscale IP (not on the LAN / Wi-Fi)
HOST={ip}
PORT=8765
NODE_PREFIX=nightshift
EXPECTED_NODES=12
HEARTBEAT_STALE=60
DEFAULT_TIMEOUT=3600
# Set to 0 for daytime testing (nodes started with -Force)
ENFORCE_NIGHT_WINDOW=1
NIGHT_START=21:40
HARD_STOP=08:25
""", encoding="utf-8")
        cfg = load_config()
        print(f"created {ENV_PATH}")
        if ip == "127.0.0.1":
            print("WARNING: Tailscale CLI not found / not connected - edit HOST in controller.env "
                  "to the controller PC's Tailscale IP (tailscale ip -4).")
    print("\nPut these two lines into node\\nightshift.conf:\n")
    print(f"CONTROLLER_URL=http://{cfg['HOST']}:{cfg['PORT']}")
    print(f"API_TOKEN={cfg['API_TOKEN']}\n")


def cmd_serve(args):
    if not CFG["API_TOKEN"]:
        die("no API_TOKEN - run:  python controller.py init")
    night_length()     # a wrong time must be noticed now, not when the first PC asks for work
    try:
        import uvicorn
    except ImportError:
        die("missing packages - run:  pip install -r requirements.txt")
    host = args.host or CFG["HOST"]
    port = int(args.port or CFG["PORT"])
    if host in ("0.0.0.0", "::"):
        print("WARNING: listening on ALL interfaces. Prefer the controller PC's Tailscale IP.")
    connect().close()
    resume_merges()
    threading.Thread(target=housekeeping_loop, daemon=True).start()
    print(f"NightShift controller on http://{host}:{port}   dashboard: http://{host}:{port}/?token=<API_TOKEN>")
    uvicorn.run(build_app(), host=host, port=port, log_level="warning")


def cmd_nodes(args):
    peers = tailscale_peers()
    hb = {r["name"]: r for r in query("SELECT * FROM nodes")}
    names = sorted(set(peers or {}) | set(hb))
    stale = float(CFG["HEARTBEAT_STALE"])
    rows, alive = [], 0
    for n in names:
        p = (peers or {}).get(n)
        h = hb.get(n)
        worker_ok = bool(h and time.time() - (h["last_seen"] or 0) < stale)
        alive += worker_ok
        info = json.loads(h["info"] or "{}") if h else {}
        rows.append([n,
                     ("online" if p["online"] else "offline") if p else ("?" if peers is None else "not in tailnet"),
                     "UP" if worker_ok else "down",
                     f"{h['running']}/{h['slots']}" if h and worker_ok else "-",
                     (p or {}).get("ip") or (h["ts_ip"] if h else ""),
                     info.get("load1", "") if worker_ok else "",
                     info.get("mem_avail_mb", "") if worker_ok else "",
                     fmt_age(h["last_seen"]) if h else "-"])
    if not rows:
        print("No nodes seen yet (none in the tailnet with prefix "
              f"'{CFG['NODE_PREFIX']}' and no heartbeats).")
        return
    print_table(["NODE", "TAILSCALE", "WORKER", "TASKS", "IP", "LOAD", "FREE_MB", "HEARTBEAT"], rows)
    print(f"\n{alive}/{CFG['EXPECTED_NODES']} workers ready.", end=" ")
    if peers is None:
        print("(Tailscale CLI not found - showing heartbeats only)", end="")
    print()


def cmd_run_cmd(args):
    targets = resolve_targets(args.nodes)
    if not targets:
        die("no workers online right now. Use --nodes nightshift-pc01,... to queue for specific nodes "
            "(they run it when they wake), or try again after the nodes are up.")
    specs = [{"kind": "bash", "command": args.command, "timeout": args.timeout, "pinned_node": n,
              "env": parse_env_pairs(args.env)} for n in targets]
    job_id = create_job(args.name or f"cmd: {args.command[:50]}", specs, max_attempts=args.retries + 1)
    queued_msg(job_id, len(specs))


def cmd_run_script(args):
    script = Path(args.script)
    if not script.is_file():
        die(f"script not found: {script}")
    if script.suffix.lower() == ".py":
        kind = "python"
    elif script.suffix.lower() in (".sh", ".bash"):
        kind = "shell"
    else:
        die("script must be .py or .sh")
    shared = [{"name": script.name, "src": str(script), "role": "script", "shared": True}]
    for extra in args.extra or []:
        ep = Path(extra)
        if not ep.is_file():
            die(f"extra file not found: {ep}")
        shared.append({"name": ep.name, "src": str(ep), "role": "file", "shared": True})
    base = {"kind": kind, "script_name": script.name, "args": args.args or [], "timeout": args.timeout,
            "env": parse_env_pairs(args.env)}
    name = args.name or script.name

    with tempfile.TemporaryDirectory() as tmp:
        specs = []
        if args.input:
            inp = Path(args.input)
            if not inp.is_file():
                die(f"input not found: {inp}")
            if args.split:
                n = args.chunks or len(online_workers()) or int(CFG["EXPECTED_NODES"])
                for chunk in split_input(inp, n, Path(tmp)):
                    specs.append({**base, "files": shared + [{"name": inp.name, "src": str(chunk), "role": "input"}]})
                print(f"split {inp.name} into {len(specs)} chunk(s)")
            else:
                specs.append({**base, "files": shared + [{"name": inp.name, "src": str(inp),
                                                          "role": "input", "shared": True}]})
        elif args.broadcast:
            targets = resolve_targets(args.nodes)
            if not targets:
                die("no workers online for --broadcast (use --nodes to pin to named nodes)")
            specs = [{**base, "files": shared, "pinned_node": n} for n in targets]
        else:
            specs = [{**base, "files": shared} for _ in range(max(1, args.repeat))]
        job_id = create_job(name, specs, max_attempts=args.retries + 1)
    queued_msg(job_id, len(specs))


def cmd_status(args):
    if not args.job:
        jobs = query("SELECT * FROM jobs ORDER BY created DESC LIMIT ?", (args.limit,))
        if not jobs:
            print("no jobs yet")
            return
        rows = []
        for j in jobs:
            _, c = job_progress(j["id"])
            problems = sum(v for k, v in c.items() if k not in ("done", "running", "pending"))
            rows.append([j["id"], (j["name"] or "")[:40], j["status"], f"{c.get('done', 0)}/{j['total']}",
                         c.get("running", 0), c.get("pending", 0), problems,
                         dt.datetime.fromtimestamp(j["created"]).strftime("%m-%d %H:%M")])
        print_table(["JOB", "NAME", "STATUS", "DONE", "RUN", "PEND", "PROBLEMS", "CREATED"], rows)
        return
    job, counts = job_progress(args.job)
    print(f"job {job['id']}  '{job['name']}'  status={job['status']}  "
          + "  ".join(f"{k}={v}" for k, v in sorted(counts.items())))
    rows = []
    for t in query("SELECT * FROM tasks WHERE job_id=? ORDER BY idx", (args.job,)):
        dur = f"{t['finished'] - t['started']:.0f}s" if t["finished"] and t["started"] else ""
        rows.append([t["idx"], t["status"], t["node"] or t["pinned_node"] or "", t["attempts"],
                     "" if t["exit_code"] is None else t["exit_code"], dur])
    print_table(["#", "STATUS", "NODE", "TRIES", "EXIT", "TIME"], rows)
    print(f"\nresults: {RESULTS_DIR / args.job}")


def cmd_wait(args):
    last = None
    while True:
        job, counts = job_progress(args.job)
        line = (f"{dt.datetime.now():%H:%M:%S}  {job['status']:<17} done {counts.get('done', 0)}/{job['total']}  "
                f"running {counts.get('running', 0)}  pending {counts.get('pending', 0)}  "
                f"problems {sum(v for k, v in counts.items() if k not in ('done', 'running', 'pending'))}")
        if line[10:] != last:
            print(line, flush=True)
            last = line[10:]
        if job["status"] in ("done", "done_with_errors", "cancelled") and not counts.get("running"):
            print(f"\nmerged results: {RESULTS_DIR / args.job / 'merged'}")
            return
        time.sleep(args.interval)


def cmd_merge(args):
    job_progress(args.job)
    print(f"merged into {merge_job(args.job)}")


def cmd_cancel(args):
    job, _ = job_progress(args.job)
    if job["status"] not in ("queued", "running"):
        print(f"nothing to cancel: the job is {job['status']}")
        return
    with tx() as con:
        n = con.execute("UPDATE tasks SET status='cancelled', finished=? WHERE job_id=? AND status='pending'",
                        (time.time(), args.job)).rowcount
        con.execute("UPDATE jobs SET status='cancelled', finished=? WHERE id=?", (time.time(), args.job))
    print(f"cancelled {n} pending task(s); running tasks finish and are kept")
    maybe_finish_job(args.job)


def cmd_retry(args):
    job_progress(args.job)
    with tx() as con:
        n = con.execute("""UPDATE tasks SET status='pending', node=NULL, attempts=0, lease_until=NULL,
                           finished=NULL, exit_code=NULL
                           WHERE job_id=? AND status IN ('failed','timeout','error','lost','cancelled')""",
                        (args.job,)).rowcount
        if n:
            con.execute("UPDATE jobs SET status='queued', finished=NULL WHERE id=?", (args.job,))
    print(f"re-queued {n} task(s)")


# =========================================================================
def main():
    ap = argparse.ArgumentParser(description="NightShift controller (controller side)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("init", help="create controller.env with a new API token")
    p.add_argument("--force", action="store_true")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("serve", help="run the API server the workers connect to")
    p.add_argument("--host")
    p.add_argument("--port")
    p.set_defaults(func=cmd_serve)

    p = sub.add_parser("nodes", help="show which lab PCs are online")
    p.set_defaults(func=cmd_nodes)

    p = sub.add_parser("run-cmd", help="run a bash command on every online node (or --nodes)")
    p.add_argument("command")
    p.add_argument("--nodes", help="comma-separated node names (default: all online)")
    p.add_argument("--timeout", type=int, default=int(CFG["DEFAULT_TIMEOUT"]))
    p.add_argument("--env", action="append", metavar="KEY=VALUE")
    p.add_argument("--retries", type=int, default=2)
    p.add_argument("--name")
    p.set_defaults(func=cmd_run_cmd)

    p = sub.add_parser("run-script", help="push a .py/.sh script (optionally split an input file)")
    p.add_argument("script")
    p.add_argument("--input", help="input file (.txt/.csv/.json/.jsonl ...)")
    p.add_argument("--split", action="store_true", help="split --input into chunks across nodes")
    p.add_argument("--chunks", type=int, help="number of chunks (default: online workers, else 12)")
    p.add_argument("--broadcast", action="store_true", help="run once on every online node (no input)")
    p.add_argument("--nodes", help="with --broadcast: comma-separated node names")
    p.add_argument("--repeat", type=int, default=1, help="queue N copies (no input)")
    p.add_argument("--extra", action="append", metavar="FILE", help="extra file every task gets")
    p.add_argument("--arg", dest="args", action="append", metavar="ARG", help="argument for the script")
    p.add_argument("--env", action="append", metavar="KEY=VALUE")
    p.add_argument("--timeout", type=int, default=int(CFG["DEFAULT_TIMEOUT"]))
    p.add_argument("--retries", type=int, default=2)
    p.add_argument("--name")
    p.set_defaults(func=cmd_run_script)

    p = sub.add_parser("status", help="list jobs, or show one job's tasks")
    p.add_argument("job", nargs="?")
    p.add_argument("--limit", type=int, default=15)
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("wait", help="follow a job until it finishes")
    p.add_argument("job")
    p.add_argument("--interval", type=int, default=10)
    p.set_defaults(func=cmd_wait)

    for name, fn, hlp in (("merge", cmd_merge, "re-merge a job's results"),
                          ("cancel", cmd_cancel, "cancel a job's pending tasks"),
                          ("retry", cmd_retry, "re-queue failed/lost tasks of a job")):
        p = sub.add_parser(name, help=hlp)
        p.add_argument("job")
        p.set_defaults(func=fn)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
