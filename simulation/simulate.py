#!/usr/bin/env python3
"""Runs the real controller through thousands of bad nights, without a single PC.

The controller's own code hands out the work. Everything around it is simulated:
the clock, the network, the PCs and their faults. A night is decided entirely by
its seed, so any failure can be replayed exactly.

    python simulation/simulate.py --nights 1000
    python simulation/simulate.py --seed 42 --story
"""
import argparse
import base64
import csv
import datetime as dt
import heapq
import importlib.util
import multiprocessing
import os
import random
import sqlite3
import sys
import tempfile
import time as real_time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EPOCH = dt.datetime(2027, 1, 4, 21, 0)     # Monday, 21:00
DAY = 24 * 3600
WAKE, SLEEP = 45 * 60, 11.5 * 3600         # 21:45 and 08:30, counted from 21:00
NIGHTS = 4                                 # faults on the first two, then calm
STEP = 60                                  # seconds between polls and heartbeats


class RuleBroken(Exception):
    """The controller did something it promises never to do."""


class NetworkDown(Exception):
    """The request, or the reply to it, never arrived."""


class PowerCut(BaseException):
    """The controller PC died. Not an Exception, so its code cannot catch it."""


def load_controller():
    os.environ.setdefault("NIGHTSHIFT_API_TOKEN", "simulated")
    spec = importlib.util.spec_from_file_location("simulated_controller", ROOT / "controller" / "controller.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class SharedConnection:
    """One in-memory database that survives a power cut, like the file on disk does."""

    def __init__(self, sim, schema):
        self.sim = sim
        self.con = sqlite3.connect(":memory:", isolation_level=None)
        self.con.row_factory = sqlite3.Row
        self.con.executescript(schema)

    def execute(self, sql, params=()):
        if self.sim.power_cut:
            if self.con.in_transaction:
                self.con.execute("ROLLBACK")   # what SQLite does when the PC comes back
            raise PowerCut
        return self.con.execute(sql, params)

    def executemany(self, sql, rows):
        return self.con.executemany(sql, rows)

    def close(self):
        pass


class PC:
    def __init__(self, name, slots):
        self.name, self.slots = name, slots
        self.on = False
        self.life = 0            # goes up at every start, so events from an old life are ignored
        self.cut_off_until = 0   # no network until then
        self.running = {}        # task id -> task
        self.delivering = {}     # finished, still trying to send
        self.saved = {}          # results on disk, which survive a crash

    def held(self):
        return sorted({*self.running, *self.delivering, *self.saved})


class Simulation:
    def __init__(self, controller, seed, folder):
        self.c, self.seed = controller, seed
        self.rng = random.Random(seed)
        self.now, self.order, self.events = 0.0, 0, []
        self.story, self.faults = [], Counter()
        self.power_cut = False
        self.controller_up = True
        self.behaviour = {}      # task id -> how long it takes and how it ends
        self.jobs = []
        self.accepted = {}       # task id -> PC whose result was kept
        self.used = Counter()    # attempts that count
        self._connect(folder)

    # ---------------------------------------------------------- plumbing
    def _connect(self, folder):
        c = self.c
        c.DATA_DIR = folder / "data"
        c.JOBS_DIR = c.DATA_DIR / "jobs"
        c.RESULTS_DIR = folder / "results"
        shared = SharedConnection(self, c.SCHEMA)
        c.connect = lambda: shared
        c.time = self            # the controller only uses time.time()
        c.CFG["ENFORCE_NIGHT_WINDOW"] = "1"
        c.new_job_id = lambda: f"job{len(self.jobs)}"
        real_window = getattr(c, "_real_window", c.seconds_left_tonight)
        c._real_window = real_window
        c.seconds_left_tonight = lambda: real_window(self.clock())
        real_merge = getattr(c, "_real_merge", c.merge_job)
        c._real_merge = real_merge
        trouble = {}

        def merge(job_id, status=None):
            # Decided per job, so the order in which jobs finish cannot change it.
            dice = trouble.setdefault(job_id, random.Random(f"{self.seed}-{job_id}"))
            roll = dice.random() if self.faulty() else 1
            if roll < 0.15:
                self.fault("power cut during a merge")
                self.power_cut, self.controller_up = True, False
                self.after(120, self.controller_starts)
                raise PowerCut
            if roll < 0.30:
                self.fault("merged file locked by another program")
                raise PermissionError("the file is open in another program")
            return real_merge(job_id, status)

        c.merge_job = merge

    def time(self):
        return EPOCH.timestamp() + self.now

    def clock(self):
        return EPOCH + dt.timedelta(seconds=self.now)

    def after(self, seconds, action, *args):
        self.order += 1
        heapq.heappush(self.events, (self.now + seconds, self.order, action, args))

    def tell(self, text):
        self.story.append(f"{self.clock():%a %H:%M:%S}  {text}")

    def fault(self, kind, who=""):
        self.faults[kind] += 1
        self.tell(f"FAULT  {who + ': ' if who else ''}{kind}")

    def faulty(self):
        return self.now < 2 * DAY

    def ask(self, pc, call, *args):
        """One HTTP request. The reply can be lost after the controller has acted on it."""
        if not self.controller_up or self.now < pc.cut_off_until:
            raise NetworkDown
        try:
            answer = call(*args)
        except RuleBroken:
            raise
        except (PowerCut, Exception):   # an error in the controller reaches the PC as HTTP 500
            raise NetworkDown from None
        if self.faulty() and self.rng.random() < 0.01:
            self.fault("reply lost", pc.name)
            raise NetworkDown
        return answer

    # ---------------------------------------------------------- the PCs, as in node/worker.py
    def pc_starts(self, pc):
        if pc.on or not WAKE <= self.now % DAY < SLEEP:
            return
        pc.on, pc.life = True, pc.life + 1
        self.after(self.rng.uniform(0, STEP), self.poll, pc, pc.life)
        self.after(self.rng.uniform(0, STEP), self.heartbeat, pc, pc.life)

    def pc_crashes(self, pc, why):
        if not pc.on:
            return
        self.fault(why, pc.name)
        pc.on, pc.running, pc.delivering = False, {}, {}
        self.after(self.rng.choice([90, 180, 1200, 7200]), self.pc_starts, pc)

    def pc_sleeps(self, pc):
        if not pc.on:
            return
        for tid in sorted(pc.running):
            self.deliver(pc, pc.life, {"task_id": tid, "status": "interrupted"}, last_try=True)
        pc.on, pc.running, pc.delivering = False, {}, {}

    def heartbeat(self, pc, life):
        if not pc.on or life != pc.life:
            return
        try:
            self.ask(pc, self.c.record_heartbeat, {"node": pc.name, "running": pc.held(), "slots": pc.slots})
        except NetworkDown:
            pass
        self.after(STEP, self.heartbeat, pc, life)

    def poll(self, pc, life):
        if not pc.on or life != pc.life:
            return
        try:
            for tid in sorted(pc.saved):
                self.send(pc, pc.saved[tid])
                del pc.saved[tid]
            while len(pc.running) < pc.slots:
                task = self.ask(pc, self.claim, pc)
                if not task:
                    break
                self.start(pc, task)
        except NetworkDown:
            pass
        self.after(STEP, self.poll, pc, life)

    def claim(self, pc):
        task = self.c.claim_task(pc.name)
        if task:
            tid = task["task_id"]
            self.used[tid] += 1
            self.tell(f"{pc.name} takes {tid}, attempt {self.used[tid]}")
            limit = self.behaviour[tid]["max_attempts"]
            if self.used[tid] > limit:
                raise RuleBroken(f"{tid} was started {self.used[tid]} times, but its limit is {limit}")
            if tid in self.accepted:
                raise RuleBroken(f"{tid} was handed out again after its result was accepted")
            if (self.now + task["timeout"]) % DAY > SLEEP:
                raise RuleBroken(f"{tid} could still be running when the PCs go to sleep")
        return task

    def start(self, pc, task):
        tid = task["task_id"]
        does = self.behaviour[tid]
        pc.running[tid] = task
        if does["ends"] == "crash":
            self.after(does["takes"], self.crash_from_task, pc, pc.life, tid)
        else:
            self.after(min(does["takes"], task["timeout"]), self.finish, pc, pc.life, tid)

    def crash_from_task(self, pc, life, tid):
        if pc.on and life == pc.life and tid in pc.running:
            self.pc_crashes(pc, f"{tid} crashed the PC")

    def finish(self, pc, life, tid):
        if not pc.on or life != pc.life or tid not in pc.running:
            return
        task, does = pc.running.pop(tid), self.behaviour[tid]
        status = "timeout" if does["takes"] > task["timeout"] else does["ends"]
        rows = base64.b64encode(f"task\n{tid}\n".encode()).decode()
        self.deliver(pc, life, {"task_id": tid, "status": status, "files": {"rows.csv": rows}})

    def deliver(self, pc, life, result, attempt=0, last_try=False):
        if not pc.on or life != pc.life:
            return
        tid = result["task_id"]
        pc.delivering[tid] = result
        try:
            self.send(pc, result)
        except NetworkDown:
            if attempt < 4 and not last_try:
                self.after(min(60, 5 * 2 ** attempt), self.deliver, pc, life, result, attempt + 1)
                return
            pc.saved[tid] = result
        pc.delivering.pop(tid, None)

    def send(self, pc, result):
        self.ask(pc, self.receive, pc, result)

    def receive(self, pc, result):
        tid, status = result["task_id"], result["status"]
        before = self.row(tid)
        # The controller can save a result and then lose power, so look at the database, not the reply.
        try:
            self.c.store_result(tid, pc.name, dict(result))
        finally:
            after = self.row(tid)
            if after["status"] != before["status"]:
                if before["status"] != "running":
                    raise RuleBroken(f"{tid} was {before['status']}, then {pc.name} changed it")
                if before["node"] != pc.name:
                    raise RuleBroken(f"{tid} was lent to {before['node']}, but a late answer from {pc.name} was kept")
                if status == "interrupted":
                    self.used[tid] = after["attempts"]
                else:
                    self.accepted[tid] = pc.name
                    self.tell(f"{pc.name} delivers {tid}: {status}")

    def row(self, tid):
        return self.c.connect().con.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()

    # ---------------------------------------------------------- the controller PC
    def controller_stops(self):
        if self.controller_up:
            self.fault("controller switched off")
            self.controller_up = False
            self.after(self.rng.uniform(10, 1800), self.controller_starts)

    def controller_starts(self):
        self.power_cut, self.controller_up = False, True
        try:
            self.c.resume_merges()
        except (PowerCut, OSError):
            pass

    def every_minute(self):
        if self.controller_up:
            try:
                self.c.housekeeping()
            except (PowerCut, OSError):
                pass
        self.after(60, self.every_minute)

    # ---------------------------------------------------------- one run
    def plan(self):
        rng = self.rng
        pcs = [PC(f"pc-{i + 1:02d}", rng.choice([1, 2])) for i in range(rng.randint(3, 12))]
        self.planned = rng.randint(1, 5)
        self.queue_job(pcs)
        for _ in range(self.planned - 1):     # the rest arrive while the PCs are busy
            self.after(rng.randrange(2) * DAY + rng.uniform(0, SLEEP), self.queue_job, pcs)
        for night in range(NIGHTS):
            for pc in pcs:
                self.after(night * DAY + WAKE + rng.uniform(0, 120), self.pc_starts, pc)
                self.after(night * DAY + SLEEP, self.pc_sleeps, pc)
        for _ in range(rng.randint(0, 25)):
            when = rng.randrange(2) * DAY + rng.triangular(WAKE, SLEEP, WAKE)
            kind = rng.choice(["crash", "crash", "network", "network", "controller"])
            if kind == "crash":
                self.after(when, self.pc_crashes, rng.choice(pcs), "PC switched off at the wall")
            elif kind == "network":
                self.after(when, self.cut_network, rng.choice(pcs), rng.uniform(30, 7200))
            else:
                self.after(when, self.controller_stops)
        self.after(60, self.every_minute)
        return pcs

    def queue_job(self, pcs):
        if not self.controller_up:
            self.after(600, self.queue_job, pcs)
            return
        rng, job = self.rng, f"job{len(self.jobs)}"
        broadcast, limit, specs = rng.random() < 0.2, rng.randint(1, 4), []
        for i in range(len(pcs) if broadcast else rng.randint(1, 25)):
            timeout = rng.choice([300, 1800, 3600])
            self.behaviour[f"{job}-t{i:03d}"] = {
                "takes": timeout * rng.uniform(0.05, 1.1), "max_attempts": limit,
                "ends": rng.choices(["done", "failed", "crash"], [92, 5, 3])[0]}
            specs.append({"kind": "bash", "command": "true", "timeout": timeout,
                          "pinned_node": pcs[i].name if broadcast else None})
        self.jobs.append(self.c.create_job("simulated", specs, limit))
        self.tell(f"{job} is queued with {len(specs)} tasks")

    def cut_network(self, pc, seconds):
        self.fault(f"network gone for {seconds / 60:.0f} min", pc.name)
        self.faults["network gone"] += 1
        pc.cut_off_until = max(pc.cut_off_until, self.now + seconds)

    def finished(self):
        rows = self.c.connect().con.execute("SELECT status FROM jobs").fetchall()
        return len(rows) == self.planned and all(r["status"] in ("done", "done_with_errors") for r in rows)

    def run(self):
        self.plan()
        while self.events and self.events[0][0] < NIGHTS * DAY:
            self.now, _, action, args = heapq.heappop(self.events)
            action(*args)
            if self.order % 50 == 0 and self.controller_up and self.finished():
                break
        self.check_the_end()

    def check_the_end(self):
        if not self.finished():
            raise RuleBroken("two calm nights later, a job still hasn't finished")
        for job in self.jobs:
            tasks = self.c.query("SELECT * FROM tasks WHERE job_id=?", (job,))
            merged = self.c.RESULTS_DIR / job / "merged"
            if not (merged / "summary.json").is_file():
                raise RuleBroken(f"{job} says it is done, but its results were never merged")
            for t in tasks:
                if t["status"] == "lost" and self.used[t["id"]] < t["max_attempts"]:
                    raise RuleBroken(f"{t['id']} was given up with attempts left")
                if t["id"] in self.accepted and t["status"] not in ("done", "failed", "timeout"):
                    raise RuleBroken(f"{t['id']} was finished, then became {t['status']}")
            want = sorted(t["id"] for t in tasks if t["status"] != "lost")
            have = []
            if (merged / "rows.csv").is_file():
                with (merged / "rows.csv").open(encoding="utf-8", newline="") as f:
                    have = sorted(r["task"] for r in csv.DictReader(f))
            if have != want:
                raise RuleBroken(f"{job} has {len(have)} merged results, expected {len(want)}")


def simulate(seed, controller=None):
    """Run one seed. Returns the simulation, with .broken set if a rule was broken."""
    with tempfile.TemporaryDirectory(prefix="nightshift-") as folder:
        sim = Simulation(controller or load_controller(), seed, Path(folder))
        sim.broken = None
        try:
            sim.run()
        except RuleBroken as exc:
            sim.broken = str(exc)
            sim.tell(f"BROKEN {exc}")
        return sim


def quiet():
    sys.stderr = open(os.devnull, "w")   # the controller logs every merge it has to retry


def summary(seed):
    sim = simulate(seed)
    return seed, sim.broken, sum(sim.faults.values()), len(sim.behaviour), len(sim.accepted)


def main():
    parser = argparse.ArgumentParser(description="Run the NightShift controller through simulated bad nights.")
    parser.add_argument("--nights", type=int, default=200, help="how many seeds to run (default: 200)")
    parser.add_argument("--first", type=int, default=0, help="seed to start from (default: 0)")
    parser.add_argument("--seed", type=int, help="run one seed only")
    parser.add_argument("--story", action="store_true", help="with --seed, print everything that happened")
    args = parser.parse_args()

    if args.seed is not None:
        sim = simulate(args.seed)
        if args.story:
            print("\n".join(sim.story))
        print(sim.broken or f"Seed {args.seed} kept every rule. {sum(sim.faults.values())} faults.")
        return 1 if sim.broken else 0

    started, broken, faults, tasks, accepted = real_time.time(), [], 0, 0, 0
    workers = max(1, (os.cpu_count() or 2) // 2)
    with multiprocessing.Pool(workers, quiet) as pool:
        for seed, problem, f, t, a in pool.imap_unordered(
                summary, range(args.first, args.first + args.nights), chunksize=4):
            faults, tasks, accepted = faults + f, tasks + t, accepted + a
            if problem:
                broken.append((seed, problem))
    print(f"{args.nights} simulations, {tasks:,} tasks, {faults:,} faults, "
          f"{accepted:,} results kept, {real_time.time() - started:.0f} s")
    for seed, problem in sorted(broken)[:10]:
        print(f"  seed {seed}: {problem}")
    print(f"{len(broken)} broke a rule" if broken else "Every rule held.")
    return 1 if broken else 0


if __name__ == "__main__":
    sys.exit(main())
