#!/usr/bin/env bash
# =============================================================================
#  provision.sh - prepares the NightShift Ubuntu (WSL2) environment.
#  Always runs as root:   wsl -d Ubuntu -u root --exec /bin/bash provision.sh ...
#
#  Modes
#    golden <dir>          ONCE on the controller PC (build_golden_image.ps1): install
#                          every package + Playwright/Chromium, then wipe all
#                          per-machine identity (Tailscale state, SSH host keys,
#                          machine-id). The exported image goes on the USB stick
#                          so each lab PC installs in seconds with no downloads.
#    setup  <dir> <node>   On each lab PC (INSTALL.bat): install anything missing
#                          (needs internet only if you skipped the golden image),
#                          users, SSH, worker service, /etc/wsl.conf.
#    join   <dir> <node>   On each lab PC after a WSL restart (systemd running):
#                          join the tailnet with the auth key, test controller.
#
#  <dir> contains nightshift.conf, worker.py, authorized_keys
#        (C:\NightShift = /mnt/c/NightShift on the lab PCs)
#
#  Linux users created
#    nightshift  - admin login for YOU (SSH key only, passwordless sudo)
#    nsjob       - unprivileged user that every job runs as
#  The worker service itself runs as root so it can drop each job to 'nsjob'
#  and keep the API token out of the jobs' reach.
# =============================================================================
set -euo pipefail

MODE="${1:-}"
SRC="${2:-/mnt/c/NightShift}"
NODE_NAME="${3:-}"

NS_HOME=/opt/nightshift
ADMIN_USER=nightshift
JOB_USER=nsjob
CONF_FILE="$SRC/nightshift.conf"

log() { echo "[provision:$MODE] $(date '+%H:%M:%S') $*"; }
die() { echo "[provision:$MODE] ERROR: $*" >&2; exit 1; }

[ "$(id -u)" -eq 0 ] || die "must run as root (wsl -u root ...)"
[[ "$MODE" =~ ^(golden|setup|join)$ ]] || die "usage: provision.sh <golden|setup|join> <dir> [node-name]"

# ---------------------------------------------------------------------------
# Read nightshift.conf (KEY=VALUE; Windows CRLF / BOM tolerated; no eval)
# ---------------------------------------------------------------------------
declare -A CONF=()
if [ -f "$CONF_FILE" ]; then
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%$'\r'}"
    line="${line#$'\xef\xbb\xbf'}"
    [[ -z "${line//[[:space:]]/}" || "$line" =~ ^[[:space:]]*# ]] && continue
    [[ "$line" == *=* ]] || continue
    key="$(printf '%s' "${line%%=*}" | tr -d '[:space:]')"
    val="$(printf '%s' "${line#*=}" | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' \
                                          -e 's/^"\(.*\)"$/\1/' -e "s/^'\(.*\)'\$/\1/")"
    CONF["$key"]="$val"
  done < "$CONF_FILE"
else
  log "WARNING: $CONF_FILE not found - using defaults"
fi
cfg() { local v="${CONF[$1]:-}"; printf '%s' "${v:-${2:-}}"; }

# ---------------------------------------------------------------------------
configure_wsl_conf() {
  log "writing /etc/wsl.conf (systemd on, default user $ADMIN_USER, no Windows interop)"
  cat > /etc/wsl.conf <<EOF
# Written by NightShift provision.sh
[boot]
systemd=true

[user]
default=$ADMIN_USER

[interop]
# jobs must not be able to start Windows programs
enabled=false
appendWindowsPath=false
EOF
  # cloud-init only slows down boot here
  mkdir -p /etc/cloud && touch /etc/cloud/cloud-init.disabled
}

# ---------------------------------------------------------------------------
ensure_users() {
  if ! id "$ADMIN_USER" &>/dev/null; then
    useradd -m -s /bin/bash "$ADMIN_USER"
    log "created user $ADMIN_USER"
  fi
  passwd -l "$ADMIN_USER" >/dev/null           # no password logins at all
  echo "$ADMIN_USER ALL=(ALL) NOPASSWD:ALL" > /etc/sudoers.d/90-nightshift
  chmod 440 /etc/sudoers.d/90-nightshift

  if ! id "$JOB_USER" &>/dev/null; then
    useradd -m -s /usr/sbin/nologin "$JOB_USER"
    log "created user $JOB_USER"
  fi
  passwd -l "$JOB_USER" >/dev/null
}

# ---------------------------------------------------------------------------
install_packages() {
  local base=(openssh-server python3 python3-venv python3-pip jq curl ca-certificates gnupg)
  local need=()
  for p in "${base[@]}" tailscale; do dpkg -s "$p" &>/dev/null || need+=("$p"); done
  if [ ${#need[@]} -eq 0 ]; then
    log "all packages already installed (golden image) - no download needed"
    return
  fi
  log "installing: ${need[*]}  (needs internet)"
  export DEBIAN_FRONTEND=noninteractive
  apt-get update -y
  apt-get install -y --no-install-recommends "${base[@]}"
  if ! dpkg -s tailscale &>/dev/null; then
    # Official Tailscale apt repository
    . /etc/os-release
    install -d -m 0755 /usr/share/keyrings
    curl -fsSL "https://pkgs.tailscale.com/stable/ubuntu/${VERSION_CODENAME}.noarmor.gpg" \
         -o /usr/share/keyrings/tailscale-archive-keyring.gpg
    curl -fsSL "https://pkgs.tailscale.com/stable/ubuntu/${VERSION_CODENAME}.tailscale-keyring.list" \
         -o /etc/apt/sources.list.d/tailscale.list
    apt-get update -y
    apt-get install -y tailscale
  fi
}

# ---------------------------------------------------------------------------
install_python_env() {
  if [ ! -x "$NS_HOME/venv/bin/python" ]; then
    log "creating Python venv in $NS_HOME/venv"
    install -d -m 755 "$NS_HOME"
    python3 -m venv "$NS_HOME/venv"
    "$NS_HOME/venv/bin/pip" install --quiet --upgrade pip
  fi
  local extra; extra="$(cfg EXTRA_PIP_PACKAGES 'requests beautifulsoup4 lxml')"
  if [ -n "$extra" ]; then
    # shellcheck disable=SC2086
    "$NS_HOME/venv/bin/pip" install --quiet $extra \
      || log "WARNING: pip install of '$extra' failed (offline?) - continuing"
  fi
  if [ "$(cfg INSTALL_PLAYWRIGHT 1)" = "1" ]; then
    if "$NS_HOME/venv/bin/python" -c "import playwright" 2>/dev/null && [ -d "$NS_HOME/ms-playwright" ]; then
      log "Playwright + Chromium already present"
    else
      log "installing Playwright + Chromium (~400 MB, needs internet)"
      "$NS_HOME/venv/bin/pip" install --quiet playwright
      PLAYWRIGHT_BROWSERS_PATH="$NS_HOME/ms-playwright" \
        "$NS_HOME/venv/bin/python" -m playwright install --with-deps chromium
    fi
  fi
  chmod -R a+rX "$NS_HOME"
}

# ---------------------------------------------------------------------------
install_worker() {
  install -d -m 755 "$NS_HOME" /etc/nightshift
  install -d -m 711 /var/lib/nightshift
  if [ -f "$SRC/worker.py" ]; then
    tr -d '\r' < "$SRC/worker.py" > "$NS_HOME/worker.py"
    chmod 644 "$NS_HOME/worker.py"
  else
    die "$SRC/worker.py not found"
  fi

  log "writing systemd unit nightshift-worker.service"
  cat > /etc/systemd/system/nightshift-worker.service <<EOF
[Unit]
Description=NightShift worker agent
After=network-online.target tailscaled.service
Wants=network-online.target
# Golden image has no env file yet -> service stays idle until 'setup'
ConditionPathExists=/etc/nightshift/worker.env

[Service]
Type=simple
User=root
EnvironmentFile=/etc/nightshift/worker.env
Environment=JOB_USER=$JOB_USER
Environment=WORK_ROOT=/var/lib/nightshift/sandbox
Environment=PLAYWRIGHT_BROWSERS_PATH=$NS_HOME/ms-playwright
ExecStart=$NS_HOME/venv/bin/python -u $NS_HOME/worker.py
Restart=always
RestartSec=10
# SIGTERM to the worker first: it kills its jobs and reports them as
# 'interrupted' so the controller re-queues them; then SIGKILL the rest.
KillMode=mixed
TimeoutStopSec=45
Nice=5
# Hard cap for the worker + every job it starts (WSL itself has WSL_MEMORY)
MemoryMax=$(cfg WORKER_MEMORY_MAX 4500M)

[Install]
WantedBy=multi-user.target
EOF
  systemctl enable nightshift-worker.service 2>/dev/null \
    || ln -sf /etc/systemd/system/nightshift-worker.service /etc/systemd/system/multi-user.target.wants/nightshift-worker.service
  systemctl enable tailscaled.service 2>/dev/null || true
}

write_worker_env() {
  log "writing /etc/nightshift/worker.env (root-only, jobs cannot read it)"
  umask 077
  cat > /etc/nightshift/worker.env <<EOF
CONTROLLER_URL=$(cfg CONTROLLER_URL)
API_TOKEN=$(cfg API_TOKEN)
NODE_NAME=$NODE_NAME
MAX_CONCURRENT=$(cfg MAX_CONCURRENT 2)
EOF
  chmod 600 /etc/nightshift/worker.env
  umask 022
}

# ---------------------------------------------------------------------------
configure_ssh() {
  install -d -m 700 -o "$ADMIN_USER" -g "$ADMIN_USER" "/home/$ADMIN_USER/.ssh"
  if [ -f "$SRC/authorized_keys" ]; then
    tr -d '\r' < "$SRC/authorized_keys" > "/home/$ADMIN_USER/.ssh/authorized_keys"
    chown "$ADMIN_USER:$ADMIN_USER" "/home/$ADMIN_USER/.ssh/authorized_keys"
    chmod 600 "/home/$ADMIN_USER/.ssh/authorized_keys"
    log "installed SSH public key(s) for $ADMIN_USER"
  else
    log "no authorized_keys in $SRC - SSH login disabled until you add one"
  fi
  install -d /etc/ssh/sshd_config.d
  cat > /etc/ssh/sshd_config.d/10-nightshift.conf <<EOF
# NightShift: key-only logins for the admin user. sshd is only reachable via
# Tailscale (WSL NAT hides it from the school/office LAN).
PasswordAuthentication no
KbdInteractiveAuthentication no
PermitRootLogin no
AllowUsers $ADMIN_USER
EOF
  # Ubuntu 24.04 uses socket activation by default; a plain service is simpler here
  systemctl disable ssh.socket 2>/dev/null || true
  systemctl enable ssh.service 2>/dev/null \
    || ln -sf /usr/lib/systemd/system/ssh.service /etc/systemd/system/multi-user.target.wants/ssh.service
}

regen_host_keys() {
  if ! ls /etc/ssh/ssh_host_*_key >/dev/null 2>&1; then
    log "generating unique SSH host keys for this node"
    ssh-keygen -A
  fi
}

# ---------------------------------------------------------------------------
join_tailnet() {
  [ -n "$NODE_NAME" ] || die "node name missing"
  if [ "$(ps -p 1 -o comm= | tr -d ' ')" != "systemd" ]; then
    die "systemd is not PID 1 - is /etc/wsl.conf correct and WSL up to date (wsl --version >= 2.x)?"
  fi
  log "waiting for systemd to finish booting"
  timeout 90 systemctl is-system-running --wait >/dev/null 2>&1 || true
  systemctl enable --now tailscaled >/dev/null 2>&1 || systemctl start tailscaled
  for _ in $(seq 1 30); do tailscale status --json >/dev/null 2>&1 && break; sleep 1; done

  local state; state="$(tailscale status --json 2>/dev/null | jq -r '.BackendState // ""' || true)"
  if [ "$state" = "Running" ]; then
    log "already joined to the tailnet"
  else
    local key; key="$(cfg TAILSCALE_AUTH_KEY)"
    [[ -n "$key" && "$key" != *REPLACE* && "$key" != *REMOVED* ]] || die "TAILSCALE_AUTH_KEY is not set in nightshift.conf"
    log "joining tailnet as $NODE_NAME"
    # --accept-dns=false keeps WSL's own DNS working; CONTROLLER_URL uses an IP.
    tailscale up --auth-key="$key" --hostname="$NODE_NAME" \
                 --accept-dns=false --accept-routes=false --timeout=120s
  fi
  local ip4; ip4="$(tailscale ip -4 2>/dev/null | head -n1 || true)"
  log "Tailscale IPv4: ${ip4:-unknown}"

  systemctl restart ssh.service >/dev/null 2>&1 || true
  systemctl restart nightshift-worker.service >/dev/null 2>&1 || true

  local url token code
  url="$(cfg CONTROLLER_URL)"; token="$(cfg API_TOKEN)"
  code="$(curl -s -o /dev/null -w '%{http_code}' --max-time 10 \
               -H "X-NightShift-Token: $token" "$url/api/ping" || true)"
  if [ "$code" = "200" ]; then
    log "controller at $url is reachable"
  else
    log "WARNING: controller at $url answered '$code' - is 'python controller.py serve' running on the controller PC?"
  fi
  echo "NIGHTSHIFT_TS_IP=${ip4}"
}

# ---------------------------------------------------------------------------
golden_cleanup() {
  log "wiping per-machine identity so every clone is unique"
  systemctl stop nightshift-worker tailscaled 2>/dev/null || true
  rm -rf /var/lib/tailscale/*                     # machine + node keys
  rm -f /etc/ssh/ssh_host_*                       # regenerated per node in 'setup'
  truncate -s 0 /etc/machine-id; rm -f /var/lib/dbus/machine-id
  rm -f /etc/nightshift/worker.env "/home/$ADMIN_USER/.ssh/authorized_keys"
  rm -rf /var/lib/nightshift/sandbox
  apt-get clean
  rm -rf /var/lib/apt/lists/* /root/.cache /tmp/* /root/.bash_history
  log "golden image ready - now: wsl --terminate, then wsl --export"
}

# ---------------------------------------------------------------------------
case "$MODE" in
  golden)
    configure_wsl_conf
    ensure_users
    install_packages
    install_python_env
    install_worker
    configure_ssh
    golden_cleanup
    ;;
  setup)
    [ -n "$NODE_NAME" ] || die "node name missing"
    configure_wsl_conf
    ensure_users
    install_packages
    install_python_env
    install_worker
    write_worker_env
    configure_ssh
    regen_host_keys
    log "setup finished for $NODE_NAME"
    ;;
  join)
    join_tailnet
    ;;
esac
