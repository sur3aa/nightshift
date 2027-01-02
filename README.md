![NightShift: twelve lab PCs wake at 21:45, share jobs from one controller and sleep again at 08:30](assets/hero.svg)

[![tests](https://github.com/sur3aa/nightshift/actions/workflows/tests.yml/badge.svg)](https://github.com/sur3aa/nightshift/actions/workflows/tests.yml)

# NightShift

A job queue, a Linux worker and a Windows installer that put idle PCs to work overnight. It wakes each PC, shares jobs from one queue, and restores everything before morning. It's designed for 12 Windows 11 PCs.

## How a night goes

| Time | What happens |
| --- | --- |
| **21:45** | Task Scheduler wakes each PC, turns the screen off and starts Linux inside WSL2. |
| **Overnight** | Each PC asks the controller for work, runs it as a user with no privileges, and sends the result back. |
| **08:25** | No job may still be running. The controller stops handing out anything that wouldn't finish in time. |
| **08:30** | Linux shuts down, the memory is freed, the screen settings are restored and the PC sleeps. If someone is already using it, it stays awake. |

Queue a job in the afternoon and it runs that night. From the `controller` folder, once the PCs are [set up](docs/setup.md), this splits a file across every PC and merges the answers:

```console
$ python controller.py run-script examples/word_count.py --input examples/lines.txt --split
$ python controller.py wait <job>
```

## Try it without a lab

This runs the real controller through 200 simulated nights where PCs are unplugged, replies get lost and the power goes. It takes under a minute and needs only Python:

```console
$ pip install -r controller/requirements.txt
$ python simulation/simulate.py
200 simulations, 7,514 tasks, 23,239 faults, 7,194 results kept, 21 s
Every rule held.
```

[How the simulation works](docs/simulation.md)

## The problems worth reading about

**Windows goes back to sleep.** A PC woken by a timer falls asleep again after about two minutes unless something holds it awake. The night task holds it until morning. [`nightshift-power.ps1`](node/nightshift-power.ps1)

**PCs vanish.** People unplug them, and updates restart them. Each task is only lent to a PC. If the PC goes quiet, the task goes to another one, and a late answer from the first is refused. [`controller.py`](controller/controller.py)

**Finished work was being thrown away.** The controller takes back any task a PC stops reporting. The worker stopped reporting a task as soon as it finished, which was before the result had been uploaded. If a heartbeat landed in that gap, a long job was queued again and its good result was refused. Now a PC reports a task until the result has arrived. [The test](tests/test_end_to_end.py) fails without the fix.

**"Done" was a little early.** A job was marked done just before its merged results were written, so anything waiting for it could open a file that wasn't there. Twelve workers in a test found that one.

**A bad script could take down the whole lab.** A task that crashed its PC went back in the queue without being counted, so it moved to the next PC, and the next. I didn't find that by reading the code. I found it by running the controller through simulated nights where PCs are unplugged, replies get lost and the power goes. [How the simulator works, and what else it found](docs/simulation.md)

**The night that didn't quite end.** If a worker stops, the night task starts it again, but not in the last ten minutes before morning. Once the morning came, that check looked at the *next* 08:30, which was tomorrow's, and decided there was plenty of time. So if the morning task failed to run, the worker could be started again with people at their desks. [A short night on a real PC](live/Test-Night.ps1) caught it: a worker that had been stopped came back in working hours.

**One damaged file, and a PC's whole night is stuck.** When the controller can't be reached, a PC saves its results and sends them later. If the power went while one was being saved, the PC stopped at that half-written file every time, and nothing behind it was ever sent. Damaged files are now skipped and that task runs again.

**The night the clocks change.** In Melbourne one night in October is an hour shorter. The controller counted the hours on the clock face, so it handed out work that would still be running at 08:30. It now counts real seconds.

**A line that isn't a line.** Python's `splitlines()` also cuts at characters such as U+2028, which are allowed inside JSON. Splitting a file across PCs could break a record in two, and a CSV field with a line break in it was cut as well. Files are now split as bytes, only where a record really ends. [The tests](tests/test_faults.py) for these and a dozen smaller faults all failed on the version before.

**An installer that locked itself out.** One `icacls` command was meant to keep daytime users away from the keys. Windows answered "Successfully processed", and every file was left with an empty list of who may open it, so the worker's own account couldn't read its script. The script had only ever been checked for typing mistakes. [Installing it for real](live/Test-Install.ps1) failed the first time. It also turned up that the installer un-hid accounts belonging to other programs, and that the uninstaller left settings behind.

**08:30 or 30 August?** Type `SLEEP_TIME=8.30` with a dot and the installer said everything was fine. Task Scheduler had read it as a date, so the PC would have gone back to sleep on 30 August. `SLEEP_TIME=8` was worse: the install stopped at its last step, with the account made, Linux in place and the power settings changed. Times are now checked before anything is touched. [The tests](tests/windows/Common.Tests.ps1) hold the clock still at 08:29 and 08:30, and [a second script](tests/windows/Test-TheTests.ps1) breaks the code 20 ways to prove they notice.

## What has been tested

| Part | How | Status |
| --- | --- | --- |
| Queue, retries, splitting, merging, the worker | 66 tests, including 12 real worker processes sharing one job. [A script](tests/break_it.py) puts 25 faults in, one at a time, and the tests notice them all | Runs on every push |
| Crashes, lost replies, power cuts | [Simulated nights](docs/simulation.md), each replayable from its seed | Runs on every push |
| Staying awake, the screen, restarts, the morning | [A short night on a real Windows PC](live/Test-Night.ps1), 10 checks. Linux is a stand-in there | Runs on every push |
| The clock, the config file, PC names | [34 tests](tests/windows/Common.Tests.ps1) in Windows PowerShell 5.1 | Runs on every push |
| Installing, the Linux side, removing | [Installed on a real Windows PC](live/Test-Install.ps1), one job done, removed, and the PC compared with before. Tailscale is a stand-in, and the PC isn't restarted | Runs on every push |
| Waking up and really sleeping | Depends on each PC's hardware | Pilot one PC first, using [step 7 of the guide](docs/setup.md) |

I haven't rolled this version out to a whole lab. Many small all-in-one PCs only support Modern Standby, where timed wake-up is unreliable, so the guide starts with one PC and a real sleep test.

## Security

- Workers and the controller talk over Tailscale, and every request needs a token.
- Jobs run as a separate Linux user that can't read the token or start Windows programs. The worker doesn't follow links a job leaves behind, so it can't be tricked into reading the token for it.
- This isn't a sandbox for hostile code. Only run scripts you trust.
- The dashboard takes its token in the address, so it ends up in browser history. Open it only on the controller PC.
- Use it only on PCs you own or have permission to manage.

## Start here

[Setup guide](docs/setup.md) · [Controller](controller/controller.py) · [Worker](node/worker.py) · [Simulator](simulation/simulate.py) · [Tests](tests)

MIT licence.
