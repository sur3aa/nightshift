"""Puts one fault at a time into the controller or the worker and runs the tests. Run it on Linux.

    python tests/break_it.py
"""
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONTROLLER, WORKER = "controller/controller.py", "node/worker.py"
FAULTS = [
    (CONTROLLER, "a job's summary.json is overwritten by ours", "while name.lower() in OUR_FILES or", "while"),
    (CONTROLLER, "names Windows doesn't allow are used as they are", """re.sub(r'[<>:"|?*\\x00-\\x1f]', "_", part)""", "part"),
    (CONTROLLER, "a.txt replaces A.txt", "taken[(path + name).lower()] = kind", "pass"),
    (CONTROLLER, "results can be written anywhere", 'if not parts or ".." in parts:', "if not parts:"),
    (CONTROLLER, "a task its PC still reports is taken away", "until = min(now + 180, r[\"started\"] + r[\"timeout\"] + 3600)", "until = 0"),
    (CONTROLLER, "a PC can keep a task another PC has", "WHERE status='running' AND node=?\", (node,)", "WHERE status='running' AND ?!=''\", (node,)"),
    (CONTROLLER, "a cancelled task goes back in the queue", '.fetchone()["status"] != "cancelled":', '.fetchone()["status"] != "":'),
    (CONTROLLER, "a finished job can be cancelled", 'if job["status"] not in ("queued", "running"):', "if False:"),
    (CONTROLLER, "a task longer than the night waits for ever", 'if int(s["timeout"]) + 60 > night:', "if False:"),
    (CONTROLLER, "the controller starts with a wrong time", "    night_length()     #", "    #"),
    (CONTROLLER, "the clock change is forgotten", "return int(stop_dt.timestamp() - now.timestamp())", "return int((stop_dt - now).total_seconds())"),
    (CONTROLLER, "a quoted CSV field is cut in two", "if is_csv and line.count(b'\"') % 2:", "if False:"),
    (CONTROLLER, "UTF-16 is split into rubbish", 'if raw[:2] in (b"\\xff\\xfe", b"\\xfe\\xff"):', "if False:"),
    (CONTROLLER, "a second file with the same name is dropped", "if names.count(n) > 1:", "if False:"),
    (CONTROLLER, "Windows line endings reach bash", '.replace(b"\\r\\n", b"\\n")', ""),
    (CONTROLLER, "a late answer is accepted", 'or row["node"] != node:', "or False:"),
    (CONTROLLER, "a crash doesn't use up an attempt", 'if task["attempts"] < task["max_attempts"]:', "if True:"),
    (WORKER, "a damaged result blocks the rest", "            p.unlink(missing_ok=True)\n            continue", "            break"),
    (WORKER, "background programs are left running", "                kill_leftovers(p)\n", ""),
    (WORKER, "a program that ignores the first signal stays", "    kill_leftovers(p)\n    p.wait()", "    p.wait()"),
    (WORKER, "links are followed", "os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK", "os.O_RDONLY | os.O_NONBLOCK"),
    (WORKER, "the output folder can be a link", "    if out_dir.is_symlink():", "    if False:"),
    (WORKER, "a job starting during the stop is missed", "            if stop_event.is_set():      #", "            if False:      #"),
    (WORKER, "a finished task is no longer reported", "            delivering.add(tid)\n", ""),
    (WORKER, "a job sees the token", 'SECRET_ENV = {"API_TOKEN",', "SECRET_ENV = {"),
]

missed = 0
for name, what, good, bad in FAULTS:
    file = ROOT / name
    source = file.read_text(encoding="utf-8")
    if source.count(good) != 1:
        sys.exit(f'"{what}" should match exactly one place in {name}')
    try:
        file.write_text(source.replace(good, bad), encoding="utf-8", newline="\n")
        out = subprocess.run([sys.executable, "-m", "pytest", "-q", "tests/test_faults.py", "tests/test_controller.py", "tests/test_end_to_end.py"],
                             cwd=ROOT, capture_output=True, text=True, timeout=600).stdout
    finally:
        file.write_text(source, encoding="utf-8", newline="\n")
    # Some tests must still pass: code that can't load proves nothing.
    noticed = bool(re.search(r"\d+ failed, \d+ passed", out))
    missed += not noticed
    print("noticed" if noticed else "MISSED ", what, flush=True)
print(f"{len(FAULTS) - missed} of {len(FAULTS)} faults noticed")
sys.exit(1 if missed else 0)
