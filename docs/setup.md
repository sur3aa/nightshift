# Setup guide

Turns Windows 11 lab PCs into an overnight compute cluster, controlled from one PC. Get permission from whoever owns the PCs and the network before you start.

```
 21:45  Task Scheduler wakes each PC (WakeToRun)
        ├─ SYSTEM: keep-awake ON, display off, start the worker task
        └─ 'nightshift' user: boot WSL2 Ubuntu → systemd starts sshd, tailscaled, nightshift-worker
                                                        │  polls over Tailscale
 controller PC: controller.py serve  ◄─────────────────────────┘  (pull tasks, push JSON results)
        controller.py run-script job.py --input data.txt --split   → results/<job>/merged/
 08:30  stop worker (running tasks are re-queued) → wsl --shutdown → restore display timeout → Sleep
 09:00  daytime users: no WSL, no Tailscale, no background load
```

---

## 0. Design choices

| First idea | What the scripts do | Why |
|---|---|---|
| WSL started by a **SYSTEM** task | Power tasks run as SYSTEM. WSL runs as a hidden local account named `nightshift`, which gets a random password nobody knows. | Each WSL distro belongs to one Windows user. WSL does not run reliably as SYSTEM. |
| Monitor off with `SendMessage` | `SendMessage` is still called. The display timeout is also set to 1 minute for the night, then restored at 08:30. | SYSTEM tasks run in session 0, where `SendMessage` often can't reach the visible screen. The timeout makes sure the screen goes dark. |
| PC simply wakes at 21:45 | The wake task also holds a keep-awake request (`SetThreadExecutionState`) all night. | Without it, Windows puts a timer-woken PC back to sleep after about 2 minutes. |
| WSL starts, then the scripts wait | One `wsl.exe` process stays open all night. | WSL stops a distro on its own once no `wsl.exe` is attached. |
| Install packages on every PC | Recommended: build a **golden image** once on the controller PC (step 3). | Each PC then installs offline in minutes. Without the golden image, every PC downloads about 600 MB, including Chromium. |
| Worker uses `D:\ubuntu-wsl.tar.gz` | Setup finds the image next to `INSTALL.bat` and copies it to `C:` first. | The USB drive letter isn't always `D:`. Copying first also lets you remove the stick before the reboot. |

**Sleep type: test this before buying into the design.** Small Intel N-series all-in-ones often support only **Modern Standby (S0ix)**, not classic S3 sleep. On these PCs, timed wake-up and "stay awake with the screen off" may not work as expected. `INSTALL.bat` prints the sleep type it finds. Do the pilot in step 7 on ONE PC before you set up the rest.

---

## 1. Prepare the controller PC (once)

1. Install **Python 3.10+** (python.org, tick "Add to PATH") and **Tailscale for Windows**, and sign in.
2. Copy the `controller` folder somewhere permanent, for example `C:\NightShift_Controller`.
3. In a terminal in that folder, run:
   ```powershell
   pip install -r requirements.txt
   python controller.py init
   ```
   `init` creates `controller.env` with a random `API_TOKEN` and your controller PC's Tailscale IP. It also prints the two lines (`CONTROLLER_URL=…` and `API_TOKEN=…`) to paste into the USB config in step 4.
4. Allow the workers to reach the controller. Only Tailscale addresses are allowed. Run this in an **Admin** PowerShell:
   ```powershell
   New-NetFirewallRule -DisplayName "NightShift controller" -Direction Inbound -Protocol TCP `
     -LocalPort 8765 -RemoteAddress 100.64.0.0/10 -Action Allow
   ```
5. Make an SSH key, if you don't have one, so you can log in to the nodes:
   ```powershell
   ssh-keygen -t ed25519
   ```
6. **Keep the controller PC awake at night:** in Settings → Power, set "When plugged in, put my device to sleep after" to **Never**. Workers keep results on disk and resend them if the controller PC is briefly unreachable. Tasks can only start while `controller.py serve` is running.

## 2. Tailscale auth key (once)

In the Tailscale admin console:

1. **Access controls**: add a tag owner so the nodes can be tagged:
   ```json
   "tagOwners": { "tag:nightshift": ["autogroup:admin"] }
   ```
   If your policy file is not the default "allow all", also allow `tag:nightshift → <controller IP>:8765`, and allow your user → `tag:nightshift:22` for SSH.
2. **Settings → Keys → Generate auth key**, with these settings:
   - **Reusable**: ON (one key for all 12 PCs)
   - **Ephemeral**: OFF (the nodes go offline every day and must not be deleted)
   - **Pre-approved**: ON (only shown if device approval is enabled)
   - **Tags**: `tag:nightshift`. Tagged devices have node-key expiry turned off by default, so the nodes never need re-login.
   - **Expiration**: 1–7 days, just long enough for the rollout.
3. Copy the `tskey-auth-…` value. **Revoke the key after the last PC is installed.** The nodes stay joined.

## 3. Download what goes on the USB stick

| File | Where to get it | Name on the stick |
|---|---|---|
| Ubuntu 24.04 WSL image | ubuntu.com/download/wsl, or `releases.ubuntu.com/noble` → "WSL image" (`ubuntu-24.04.x-wsl-amd64.wsl`) | input for the golden-image step below |
| WSL offline installer | github.com/microsoft/WSL/releases → latest `wsl.2.x.x.0.x64.msi` | keep the name (`wsl…x64.msi`) |

**Build the golden image (recommended).** This runs on the controller PC, with internet, and takes about 10–20 minutes. Plug in the stick; in this example it is `E:`:

```powershell
cd C:\NightShift_Controller
powershell -ExecutionPolicy Bypass -File .\tools\build_golden_image.ps1 `
    -WslImage "$env:USERPROFILE\Downloads\ubuntu-24.04.3-wsl-amd64.wsl" `
    -UsbNodeSetup "E:\node"
```

The script imports the image, installs openssh, Python, Tailscale, Playwright with Chromium, your `EXTRA_PIP_PACKAGES` and the worker service. It then wipes every per-machine identity (Tailscale keys, SSH host keys, machine-id) and exports `ubuntu-wsl.tar.gz` straight to the stick.

*No golden image?* Copy the downloaded `.wsl` file to the stick as `ubuntu-wsl.tar.gz` (it is a gzip tarball). Each PC then needs internet during install, and each one takes about 10–15 minutes.

## 4. Fill in the USB stick

```
E:\node\
  INSTALL.bat            ← double-click on each lab PC
  UNINSTALL.bat
  setup.ps1  nightshift-common.ps1  nightshift-power.ps1  nightshift-wsl.ps1
  provision.sh  worker.py
  nightshift.conf        ← copy of nightshift.conf.example, then EDIT
  authorized_keys        ← copy of authorized_keys.example, then paste your public key
  ubuntu-wsl.tar.gz      ← from step 3
  wsl.2.x.x.0.x64.msi    ← from step 3
```

In `nightshift.conf`, set at least these three:

```
TAILSCALE_AUTH_KEY=tskey-auth-…
CONTROLLER_URL=http://100.x.y.z:8765      (printed by controller.py init)
API_TOKEN=…                               (printed by controller.py init)
```

The schedule (`WAKE_TIME`, `SLEEP_TIME`), WSL limits (`WSL_MEMORY=5GB`, `WSL_PROCESSORS=6`) and `MAX_CONCURRENT` can stay at their defaults. Times are `HH:mm` with a colon, such as `08:30`. The installer stops before changing anything if one isn't.

## 5. Check the BIOS on each PC (once)

- **Intel Virtualization Technology (VT-x)**: Enabled. WSL2 needs it.
- If present, turn **Wake on RTC / timer wake** on and **ErP / deep-sleep power saving** off. These settings can block timed wake-up.
- The PCs must be put to **Sleep**, not **shut down**. A PC that is switched off cannot wake itself.

## 6. Start the controller

On the controller PC, keep this running in its own window:

```powershell
python controller.py serve
```

## 7. Pilot ONE PC

1. On the lab PC, double-click `INSTALL.bat` and accept the admin prompt.
   - If WSL wasn't installed yet, the PC restarts once. Setup then continues by itself, and you can pull the stick as soon as the restart message appears. Logs are in `C:\NightShift\logs\`.
   - When it finishes, it prints the node name (for example `nightshift-lab-pc-01`) and its Tailscale IP.
2. **Functional test (daytime).**
   - On the controller PC, set `ENFORCE_NIGHT_WINDOW=0` in `controller.env`, then restart `serve`.
   - On the lab PC, open an **Admin** PowerShell and leave this running:
     ```powershell
     powershell -ep bypass -File C:\NightShift\nightshift-power.ps1 -Action Night -Force
     ```
   - On the controller PC:
     ```powershell
     python controller.py nodes                       # the node should show WORKER = UP within about a minute
     python controller.py run-script examples\hello.sh --broadcast
     python controller.py run-script examples\word_count.py --input examples\lines.txt --split
     python controller.py status
     ssh nightshift@<node Tailscale IP>                # then: journalctl -u nightshift-worker -f
     ```
   - On the lab PC, in a second Admin window, run this to stop without sleeping:
     ```powershell
     powershell -ep bypass -File C:\NightShift\nightshift-power.ps1 -Action Morning -NoSleep
     ```
     `controller.py nodes` should then show the worker as down. `C:\NightShift\logs\power.log` should say "WSL VM is down".
3. **Real Sleep → Wake test.** This is the important one. Here it is shown for 14:00; use your own times. In an Admin `cmd` on the lab PC:
   ```cmd
   type nul > C:\NightShift\state\allow-daytime.flag
   schtasks /change /tn NightShift_Wake  /st 14:10
   schtasks /change /tn NightShift_Sleep /st 14:40
   powercfg /waketimers
   ```
   `powercfg /waketimers` should list NightShift_Wake. Then choose **Start → Power → Sleep**.
   - At 14:10 the PC should wake with its screen dark, and within about 2 minutes `controller.py nodes` should show it **UP**.
   - It must **stay** up until 14:40. This proves the keep-awake works.
   - At 14:40 it should go back to sleep.

   Then restore the real schedule:
   ```cmd
   schtasks /change /tn NightShift_Wake  /st 21:45
   schtasks /change /tn NightShift_Sleep /st 08:30
   del C:\NightShift\state\allow-daytime.flag
   ```
   **If the PC doesn't wake, or falls asleep again quickly** (common on Modern Standby PCs), try these in order:
   1. Look for an S3 / "Legacy sleep" option in the BIOS.
   2. Check `powercfg /requests` while it should be awake.
   3. As a fallback, don't sleep the PCs at 21:30. Leave them on with the screen off: the 21:45 task works the same on an awake PC, and the 08:30 task still puts them to sleep for the morning.
4. Put `ENFORCE_NIGHT_WINDOW=1` back in `controller.env`.

## 8. Roll out to the other 11 PCs

On each PC: plug in the stick, double-click `INSTALL.bat`, and wait for "DONE". Then run `python controller.py nodes`; tonight after 21:45 it should show 12/12. Finally, **revoke the Tailscale auth key** and wipe it from `nightshift.conf` on the stick.

## 9. Everyday use (on the controller PC)

```powershell
python controller.py serve                                    # keep running overnight
python controller.py nodes                                    # who is online
python controller.py run-cmd "nproc && free -m"               # every online node
python controller.py run-script scrape.py --input urls.txt --split --chunks 24 --timeout 1800
python controller.py run-script analyse.py --input data.json --split --extra config.yaml --env MODE=fast
python controller.py status                                   # all jobs
python controller.py status <JOB>                             # one job's tasks
python controller.py wait <JOB>                               # follow live
python controller.py retry <JOB>   /   cancel <JOB>   /   merge <JOB>
```

Dashboard: `http://<controller Tailscale IP>:8765/?token=<API_TOKEN>`

- **Queue jobs any time.** Tasks wait in the queue until the nodes wake. No task starts if its `--timeout` would run past 08:25, and a timeout longer than the whole night is refused.
- **Splitting** keeps the header of a `.csv` in every part and never cuts a quoted field. Save text as UTF-8: UTF-16 is refused.
- **When a script ends, everything it started is stopped too**, so don't leave work running in the background.
- **File names that Windows doesn't allow** are changed on the way back: `08:30.csv` becomes `08_30.csv`.
- **Chunks and slots:** 12 nodes × `MAX_CONCURRENT=2` gives 24 slots. Use `--chunks 24` for CPU-bound work; 1–2 Playwright browsers per node is right with 5 GB of WSL RAM.
- **Failures:** a lost node or a 08:30 shutdown sends its task back to the queue automatically. Use `retry` for tasks that failed because of a bug in your script.

### Writing a job script

```python
import os, json
rows = open(os.environ["INPUT_FILE"]).read().splitlines()   # this task's chunk
result = [{"line": r, "length": len(r)} for r in rows]
json.dump(result, open(os.path.join(os.environ["OUTPUT_DIR"], "result.json"), "w"))
```

Every file written to `$OUTPUT_DIR` comes back to the controller PC and is merged into `results/<job>/merged/`. JSON lists are concatenated, and `.jsonl`, `.txt` and `.csv` files are joined (CSV keeps one header). Other variables available to the script: `CHUNK_INDEX`, `CHUNK_COUNT`, `NODE_NAME`, `TASK_ID`, `JOB_ID`. Jobs run as the unprivileged `nsjob` user inside a throw-away folder, so **only run code you trust**.

## 10. Troubleshooting

| Symptom | Look at |
|---|---|
| Install failed | `C:\NightShift\logs\nightshift-setup-*.log`, `wsl-provision.log` |
| Didn't wake / went back to sleep | `power.log`, then run `powercfg /waketimers` and `powercfg /lastwake` (Admin) |
| Woke but node never appears | `wsl-start.log`; then SSH in and run `journalctl -u nightshift-worker -u tailscaled` |
| Node shows UP but no tasks start | Is `ENFORCE_NIGHT_WINDOW` blocking it (daytime)? Is the `--timeout` too long for the time left tonight? |
| Results missing | `results/<job>/tasks/<n>/stderr.txt` and `meta.json` |
| Re-run setup on a PC | Double-click `INSTALL.bat` again. It is safe to repeat. `setup.ps1 -Reinstall` wipes the distro first. |
| Remove everything | `UNINSTALL.bat` puts the power settings back and removes the account, tasks and files. If Windows still has the account's profile folder open, that goes at the next restart. Then delete the machine in the Tailscale admin console |

Windows Update may restart a PC overnight. Its running tasks are re-queued, that PC sits out until the next night, and the 08:30 task still puts it to sleep.

## 11. Security notes

- `C:\NightShift` is readable only by SYSTEM, Administrators and the hidden `nightshift` account. Daytime users can't see the token.
- Inside WSL, jobs run as `nsjob` and can't read the worker's API token. Windows interop is off inside WSL, so jobs can't launch Windows programs.
- sshd accepts **keys only**. It is reachable through Tailscale only, because WSL's NAT hides it from the LAN.
- The API token lets anything on your tailnet queue jobs. Keep `controller.env` private and run `controller.py init --force` if it leaks, then update `/etc/nightshift/worker.env` on the nodes over SSH.
- Get the OK from whoever owns the lab PCs and the internet connection. Scraping from 12 machines comes from one public IP, so keep delays in your scrapers and respect site terms.
