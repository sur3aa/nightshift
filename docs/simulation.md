# Testing NightShift against bad nights

A queue that works when everything works is easy. This one has to cope with PCs being unplugged, Wi-Fi dropping, and the controller itself losing power halfway through writing a result.

Waiting for that to happen on 12 real PCs would take months, and I couldn't replay a failure once I'd seen it. So I run the real controller in a simulation and break everything around it.

## What is real and what is simulated

| Real | Simulated |
| --- | --- |
| Every controller function: queueing, lending, heartbeats, retries, merging | The clock, so four nights pass in a fraction of a second |
| The SQLite database and its transactions | 3 to 12 PCs, following the same steps as [the worker](../node/worker.py) |
| The merged result files on disk | The network, power cuts and locked files |

The worker is a model of `node/worker.py`, not the file itself. The [end-to-end tests](../tests/test_end_to_end.py) run the real worker over real HTTP.

## What goes wrong

During the first two nights:

- a PC is switched off at the wall, or a task crashes it
- a PC loses its network for up to two hours, but keeps working
- the controller is switched off for up to half an hour
- the controller **does what it was asked, but the reply never arrives**
- the controller loses power while merging the results
- a merged file is open in another program, so it can't be written

The last two nights are calm. By the end of them every job has to be finished.

## The rules

The run stops as soon as one of these is broken:

1. A task never starts more often than its retry limit.
2. A task isn't handed out again once its result has been accepted.
3. A late answer from a PC that lost the task is never kept.
4. No task can still be running when the PCs go to sleep at 08:30.
5. Every job finishes.
6. "Done" means the merged results are on disk, with exactly one row per finished task.
7. A task isn't given up while it still has attempts left.

## What it found

In the first 300 runs, only 115 passed.

**A task that crashes its PC went round for ever (131 runs).** There were two ways to take a task back. If a PC went quiet, the lease expired and the attempt was counted. If the PC restarted quickly and reported that it had nothing running, the task went straight back in the queue *without checking the limit*. So a script that crashes Windows would crash one PC, move to the next, and carry on until morning. Both paths now go through one function, `give_back`.

**A job could say "done" with no results (54 runs).** If the merged file was open in another program, such as Excel, the merge failed, and a `finally` marked the job done anyway. Now the job goes back to running and is merged again a minute later.

Neither bug shows up when you read one function at a time, because each function looks fine on its own.

**A task could be given up without ever running (1 run in 5,000).** This one only appeared after the first two were fixed. When a PC asked for work, the controller lent it a task, then finished merging some *other* job, and only then replied. In seed 1445 the power went during that merge. The PC never heard about its task, but the attempt had been counted, and it was the only one that task had. Now the controller finishes other jobs before it lends anything. [The test](../tests/test_controller.py) is named after what happened, and fails without the fix.

After that, the same 5,000 seeds passed: 178,475 tasks and 569,237 faults in about eight minutes on a laptop. Most of the faults are lost replies.

## Does the simulator notice anything?

A test that always passes proves nothing, so [four tests](../tests/test_simulation.py) damage the controller on purpose: accept late answers, ignore the retry limit, forget failed merges, ignore the morning. The simulator has to catch all four.

My first version missed two of them. It only looked at the final state, and a late answer that was wrongly accepted looked the same as a good one by then. The rules are now checked at the moment a result is stored.

## Replaying a night

Everything in a run comes from its seed, so any failure can be replayed step by step:

```console
$ python simulation/simulate.py --seed 42 --story
Mon 22:20:25  pc-01 takes job0-t018, attempt 1
Mon 22:36:20  FAULT  pc-01: PC switched off at the wall
```

```console
$ python simulation/simulate.py --nights 1000
```

## What it doesn't prove

- Nothing about waking and sleeping real hardware. That still needs [a pilot on one PC](setup.md).
- Nothing about faults I didn't think of, such as a failing disk or a wrong clock.
- The clock can jump four nights, but two requests never arrive in the same instant. The end-to-end test with 12 worker processes covers that.
