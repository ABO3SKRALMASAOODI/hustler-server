#!/usr/bin/env python3
"""Valmera render box: host control (images, slots, updates, disk hygiene).

    boxctl.py update     pull main; when the worker fingerprint changed, build
                         the two executor images and roll every slot onto them,
                         draining each before it is replaced (systemd timer,
                         every 2 min; one run at a time)
    boxctl.py apply      make every configured slot container exist and run
                         the current release (boot, config changes)
    boxctl.py clean      disk hygiene and recycling of idle slots whose
                         memory crept up (systemd timer, every 15 min)
    boxctl.py recycle    recycle crept idle slots at once while memory is
                         near the reserve or a call waits (systemd timer,
                         every 45 s; does nothing otherwise)
    boxctl.py status     one JSON line: release, slots, disk

Pull-based: the box reads the public repository over HTTPS and needs no
credential to update itself. The images are built from the SAME Dockerfiles
and build arguments as the Cloudflare lanes (worker/cloudflare/wrangler.jsonc:
the batch image, FULL_COMPUTE=1 + WHISPER_MODEL=medium, serves the media
lanes; Dockerfile.agent-base serves agent, mcp and shorts), tagged with the
worker's source fingerprint (worker/version.py), so a slot's /health reports
exactly the code the dispatcher compares against.

Rolling update with drain: half of each lane's slots are retired (admission
stops giving them calls), each is replaced once idle, then the other half.
Admission's strict release matching sends every call to a slot running its
dispatcher's release, so old and new dispatchers are both served during the
switch and no job ever runs on other code.
"""

import fcntl
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone

CONFIG_PATH = os.getenv("BOX_CONFIG", "/etc/valmera/box.json")
RELEASE_PATH = os.getenv("BOX_RELEASE", "/var/lib/valmera/release.json")
DATA_DIR = os.getenv("BOX_DATA_DIR", "/var/lib/valmera")
REPO = os.getenv("BOX_REPO", "/opt/valmera/repo")
BOX_HOME = os.getenv("BOX_HOME", "/opt/valmera/box")
ENV_PATH = os.getenv("BOX_ENV_FILE", "/etc/valmera/executor.env")
SLOT_ENV_PATH = os.getenv("BOX_SLOT_ENV_FILE", "/etc/valmera/slot.env")
ADMIN_TOKEN_PATH = os.getenv("BOX_ADMIN_TOKEN_FILE",
                             "/etc/valmera/admin.token")
LOCK_PATH = "/run/valmera-boxctl.lock"
# Which of the repository's slot plans (box/host/box*.json) this host runs:
# the first box runs box.json (no file), a second box the plan its install
# named (box/host/add_box.sh writes this file, e.g. "box-h2.json").
PLAN_NAME_PATH = os.getenv("BOX_PLAN_NAME_FILE", "/etc/valmera/plan")
CHANGED_FLAG = os.path.join(DATA_DIR, "env-changed")
STATE_DB = os.getenv("BOX_STATE_DB", os.path.join(DATA_DIR,
                                                  "admission.sqlite"))
LOG_PATH = "/var/log/valmera/boxctl.log"
NETWORK = "valmera"
SUBNET = "172.30.0.0/24"
GATEWAY = "172.30.0.1"
ROLES = {"interactive": "executor", "batch": "executor",
         "agent": "agent_executor", "mcp": "mcp_executor",
         "shorts": "shorts_executor"}
EXEC_LANES = {"interactive", "batch"}


def log(msg):
    line = f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ} {msg}"
    print(line, flush=True)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def sh(args, check=True, timeout=None, capture=True, cwd=None):
    out = subprocess.run(args, capture_output=capture, text=True,
                         timeout=timeout, cwd=cwd)
    if check and out.returncode != 0:
        raise RuntimeError(f"{' '.join(args[:4])} failed ({out.returncode}): "
                           f"{(out.stderr or out.stdout or '')[-600:]}")
    return out


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return default


def write_json(path, obj):
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=2, sort_keys=True)
    os.replace(tmp, path)


def config():
    return load_json(CONFIG_PATH, {})


def plan_name():
    """This host's slot plan file in box/host ("box.json" by default)."""
    try:
        with open(PLAN_NAME_PATH, encoding="utf-8") as fh:
            name = fh.read().strip()
    except OSError:
        name = ""
    return name if re.fullmatch(r"box[a-z0-9-]*\.json", name) else "box.json"


def release():
    return load_json(RELEASE_PATH, {})


# ── admission's admin API (localhost + token) ──────────────────────────────
def admin(method, path, body=None):
    cfg = config()
    try:
        with open(ADMIN_TOKEN_PATH, encoding="ascii") as fh:
            token = fh.read().strip()
    except OSError:
        token = ""
    req = urllib.request.Request(
        f"http://127.0.0.1:{int(cfg.get('listen_port', 8090))}{path}",
        method=method, data=(json.dumps(body).encode() if body is not None
                             else None),
        headers={"X-Admin-Token": token,
                 "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=60) as resp:
        return json.load(resp)


def admission_state():
    try:
        return admin("GET", "/admin/state")
    except Exception as exc:  # noqa: BLE001
        log(f"admission state unavailable: {exc}")
        return None


# ── source and images ──────────────────────────────────────────────────────
def fetch_main():
    sh(["git", "-C", REPO, "fetch", "-q", "origin", "main"], timeout=300)
    commit = sh(["git", "-C", REPO, "rev-parse", "FETCH_HEAD"]).stdout.strip()
    sh(["git", "-C", REPO, "checkout", "-q", "--detach", "--force", commit])
    return commit


def source_version():
    out = sh([sys.executable, "-c",
              "import version; print(version.code_version())"],
             cwd=os.path.join(REPO, "worker"))
    return out.stdout.strip()


IMAGE_REPOS = ("valmera-interactive", "valmera-exec", "valmera-agent")


def image_names(source):
    """(interactive, batch, agent): the three Cloudflare lane images."""
    return (f"valmera-interactive:{source}", f"valmera-exec:{source}",
            f"valmera-agent:{source}")


def image_exists(name):
    return sh(["docker", "image", "inspect", name], check=False).returncode == 0


def build_images(source):
    """The exact wrangler.jsonc image_vars of each Cloudflare lane: the
    interactive image (FULL_COMPUTE=0, no Whisper, Chromium headless shell),
    the batch image (FULL_COMPUTE=1, Whisper medium) and the agent image."""
    interactive_image, exec_image, agent_image = image_names(source)
    worker = os.path.join(REPO, "worker")
    for name, args in (
            (exec_image, ["-f", "Dockerfile.cloudflare",
                          "--build-arg", "FULL_COMPUTE=1",
                          "--build-arg", "WHISPER_MODEL=medium"]),
            (interactive_image, ["-f", "Dockerfile.cloudflare",
                                 "--build-arg", "FULL_COMPUTE=0",
                                 "--build-arg", "WHISPER_MODEL="]),
            (agent_image, ["-f", "Dockerfile.agent-base"])):
        if image_exists(name):
            continue
        log(f"building {name}")
        started = time.monotonic()
        # Low priority: a build must not take CPU from customers' renders.
        sh(["nice", "-n", "19", "ionice", "-c", "3", "docker", "build", "-q",
            *args, "--build-arg", f"SOURCE_VERSION={source}", "-t", name,
            "."], cwd=worker, timeout=7200)
        log(f"built {name} in {time.monotonic() - started:.0f}s")
    return exec_image, agent_image


def install_box_tooling():
    """Copy box/ from the fetched commit to BOX_HOME; names of changed files."""
    src = os.path.join(REPO, "box")
    changed = []
    for root, _dirs, files in os.walk(src):
        for name in files:
            path = os.path.join(root, name)
            rel = os.path.relpath(path, src)
            dest = os.path.join(BOX_HOME, rel)
            with open(path, "rb") as fh:
                new = fh.read()
            try:
                with open(dest, "rb") as fh:
                    if fh.read() == new:
                        continue
            except OSError:
                pass
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with open(dest + ".tmp", "wb") as fh:
                fh.write(new)
            os.chmod(dest + ".tmp", 0o755 if name.endswith((".py", ".sh"))
                     else 0o644)
            os.replace(dest + ".tmp", dest)
            changed.append(rel)
    return changed


# Host files the repository owns, kept in place by every update run (E1,
# 30 Oct 2026): a box-only push changes the box's units and host config with
# no hands on it. Destination -> source under BOX_HOME/host.
HOST_FILES = {
    "/etc/needrestart/conf.d/valmera.conf": "needrestart-valmera.conf",
    "/etc/systemd/journald.conf.d/valmera.conf": "journald-valmera.conf",
    "/etc/logrotate.d/valmera": "logrotate-valmera",
}
UNIT_DIR = "/etc/systemd/system"
# Long-running services: a changed unit file is reloaded, never restarted
# here (restart_services owns their restarts, deferred while calls run).
_LONG_RUNNING = {"valmera-admission.service", "valmera-provision.service"}


def _write_if_changed(src, dest, mode=0o644):
    with open(src, "rb") as fh:
        new = fh.read()
    try:
        with open(dest, "rb") as fh:
            if fh.read() == new:
                return False
    except OSError:
        pass
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    with open(dest + ".tmp", "wb") as fh:
        fh.write(new)
    os.chmod(dest + ".tmp", mode)
    os.replace(dest + ".tmp", dest)
    return True


def install_host_files():
    """Install changed systemd units and host config from BOX_HOME/host.

    New timers are enabled and started; a changed oneshot or timer is picked
    up by daemon-reload; admission and provisioning are never restarted
    here. Returns the destinations that changed."""
    host = os.path.join(BOX_HOME, "host")
    changed, units = [], []
    try:
        names = sorted(os.listdir(host))
    except OSError:
        return changed
    for name in names:
        if name.startswith("valmera-") and name.endswith(
                (".service", ".timer")):
            dest = os.path.join(UNIT_DIR, name)
            if _write_if_changed(os.path.join(host, name), dest):
                changed.append(dest)
                units.append(name)
    for dest, name in HOST_FILES.items():
        src = os.path.join(host, name)
        if os.path.exists(src) and _write_if_changed(src, dest):
            changed.append(dest)
    if units:
        sh(["systemctl", "daemon-reload"], check=False)
    for name in units:
        if name.endswith(".timer"):
            sh(["systemctl", "enable", "--now", name], check=False)
        elif name == "valmera-resume.service":
            sh(["systemctl", "enable", name], check=False)
        elif name not in _LONG_RUNNING:
            pass  # oneshots run from their timers
    if any(d.startswith("/etc/systemd/journald") for d in changed):
        sh(["systemctl", "restart", "systemd-journald"], check=False)
    if changed:
        log("host files installed: " + ", ".join(changed))
    return changed


def ensure_host_packages():
    """python3-psycopg2 for health_report.py (installed once, if missing)."""
    if sh(["dpkg", "-s", "python3-psycopg2"], check=False).returncode == 0:
        return
    out = sh(["apt-get", "install", "-y", "-q", "python3-psycopg2"],
             check=False, timeout=600)
    log("installed python3-psycopg2" if out.returncode == 0 else
        "python3-psycopg2 install failed (apt busy?); retry next run")


# ── slot containers ────────────────────────────────────────────────────────
def container_name(slot):
    return slot.get("container") or f"vbox-{slot['name']}"


def container_info(name):
    # The cache label holds "|" itself (cache_label), so it is read LAST
    # and keeps everything after the fourth separator.
    out = sh(["docker", "inspect", "-f",
              "{{.Config.Image}}|{{.State.Running}}|{{.Created}}|"
              "{{range $p, $b := .HostConfig.PortBindings}}"
              "{{range $b}}{{.HostPort}}{{end}}{{end}}|"
              "{{index .Config.Labels \"valmera.cache\"}}", name],
             check=False)
    if out.returncode != 0:
        return None
    return parse_container_info(out.stdout)


def parse_container_info(text):
    image, running, created, port, cache = (text.strip().split("|", 4)
                                            + ["", "", ""])[:5]
    return {"image": image, "running": running == "true", "created": created,
            "port": port.strip(), "cache": cache.strip()}


def _slot_drifted(slot, info, source):
    """Missing, stopped, on another image, published on another port, or
    created with another shared-cache setup."""
    return (info is None or not info["running"]
            or info["image"] != slot_image(slot, source)
            or (info.get("port") and info["port"] != str(slot["port"]))
            or info.get("cache", "") != cache_label())


# ── the box-wide render cache (E3, 30 Oct 2026) ────────────────────────────
# Every slot used to keep its motion-graphic clips, plate moments and (with
# worker/render_memo.py) its picture-check answers in its own container
# layer: lost on every release roll, and a short's next render, landing on
# another of six slots, re-rendered all of it. One host directory shared by
# every slot is the same content-addressed cache seen by all of them (keys
# hold content, code and runtime digests, so slots on two releases during a
# roll never share a wrong answer). box.json "shared_cache":
#   {"dir": "/var/lib/valmera/cache", "motion_max_gib": 12, "memo": true,
#    "max_age_days": 4}
# An empty or absent "dir" keeps the per-container caches (old behaviour).
SHARED_CACHE_MOUNT = "/var/cache/valmera"


def cache_conf(cfg=None):
    conf = dict((cfg if cfg is not None else config()).get("shared_cache")
                or {})
    if not str(conf.get("dir") or "").strip():
        return None
    conf["dir"] = str(conf["dir"]).strip()
    return conf


def cache_label(cfg=None):
    """The slot label naming its shared-cache setup ("" when off): a slot
    whose label differs is recreated by the next drained roll."""
    conf = cache_conf(cfg)
    if conf is None:
        return ""
    return (f"{conf['dir']}|{float(conf.get('motion_max_gib', 12)):g}|"
            f"{int(bool(conf.get('memo', True)))}")


def cache_args(cfg=None):
    """docker run arguments for the shared cache ([] when off)."""
    conf = cache_conf(cfg)
    if conf is None:
        return []
    os.makedirs(conf["dir"], exist_ok=True)
    max_bytes = int(float(conf.get("motion_max_gib", 12)) * 1024 ** 3)
    args = ["-v", f"{conf['dir']}:{SHARED_CACHE_MOUNT}",
            "-e", f"MOTION_CACHE_DIR={SHARED_CACHE_MOUNT}/motion",
            "-e", f"MOTION_CACHE_MAX_BYTES={max_bytes}",
            "--label", f"valmera.cache={cache_label(cfg)}"]
    if conf.get("memo", True):
        args += ["-e", "RENDER_MEMO=1"]
    return args


def clean_shared_cache(conf, tight, now=None):
    """Age out the shared cache: files untouched for ``max_age_days`` (a
    hit refreshes a clip's mtime), or for 6 h when the disk is under its
    low-water mark. The writers bound it by size and count themselves;
    this is the backstop. Returns the number of files removed."""
    if not conf:
        return 0
    now = time.time() if now is None else now
    limit = (6 * 3600 if tight else
             float(conf.get("max_age_days", 4)) * 86400)
    removed = 0
    for root, _dirs, files in os.walk(conf["dir"]):
        for name in files:
            path = os.path.join(root, name)
            try:
                st = os.stat(path)
                if now - max(st.st_mtime, st.st_atime) > limit:
                    os.remove(path)
                    removed += 1
            except OSError:
                pass
    return removed


def _bytes(size):
    size = str(size).strip().lower()
    mult = {"k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}.get(size[-1:], 1)
    return int(float(size.rstrip("kmg")) * mult)


def sync_limits():
    """Apply box.json's per-slot CPU and memory limits to running slots in
    place (docker update): a limit change needs no drain or restart.

    A running export may hold idle cores beyond its plan (admission's
    _apply_cpus, #787): its CPU set is admission's until the call ends."""
    borrowing = {s.get("name") for s in
                 (admission_state() or {}).get("slot_detail") or []
                 if s.get("borrowed_cpuset")}
    for slot in config().get("slots", []):
        name = container_name(slot)
        out = sh(["docker", "inspect", "-f",
                  "{{.HostConfig.NanoCpus}}|{{.HostConfig.Memory}}|"
                  "{{.HostConfig.CpusetCpus}}", name], check=False)
        if out.returncode != 0:
            continue
        nano, mem, cpuset = (out.stdout.strip().split("|") + ["", "", ""])[:3]
        nano, mem = int(nano or 0), int(mem or 0)
        want_nano = int(float(slot.get("cpus", 1)) * 1e9)
        want_mem = _bytes(slot.get("memory", "2g"))
        want_set = str(slot.get("cpuset") or "")
        if slot.get("name") in borrowing:
            continue
        if nano == want_nano and mem == want_mem and cpuset == want_set:
            continue
        args = ["docker", "update", "--cpus", str(slot.get("cpus", 1)),
                "--memory", str(slot.get("memory", "2g")),
                "--memory-swap", str(slot.get("memory", "2g"))]
        if want_set or cpuset:
            args += ["--cpuset-cpus", want_set or f"0-{os.cpu_count() - 1}"]
        res = sh(args + [name], check=False)
        log(f"limits {name}: cpus {nano / 1e9:g}->{want_nano / 1e9:g}, "
            f"memory {mem >> 20}->{want_mem >> 20} MiB, cpuset "
            f"{cpuset or 'all'}->{want_set or 'all'} "
            f"({'ok' if res.returncode == 0 else res.stderr.strip()[:160]})")


def ensure_network():
    if sh(["docker", "network", "inspect", NETWORK],
          check=False).returncode == 0:
        return
    sh(["docker", "network", "create", "--driver", "bridge",
        "--subnet", SUBNET, "--gateway", GATEWAY,
        "-o", "com.docker.network.bridge.name=vbox0", NETWORK])


def slot_image(slot, source):
    interactive_image, exec_image, agent_image = image_names(source)
    if slot["lane"] == "interactive":
        return interactive_image
    return exec_image if slot["lane"] == "batch" else agent_image


def free_port(port, name):
    """Remove another IDLE slot container still publishing ``port`` (a slot
    plan re-numbered the ports); a busy one keeps it until a later run."""
    out = sh(["docker", "ps", "-a", "--filter", f"publish={int(port)}",
              "--format", "{{.Names}}|{{.Label \"valmera.slot\"}}"],
             check=False)
    state = None
    for line in out.stdout.split():
        other, _, other_slot = line.partition("|")
        if other == name or not other_slot:
            continue
        state = state or admission_state() or {}
        if slot_busy(state, other_slot):
            raise RuntimeError(f"port {port} is held by busy slot {other}")
        sh(["docker", "rm", "-f", other], check=False)
        log(f"removed {other}: it held port {port} of the new slot plan")


def run_slot(slot, source):
    """(Re)create one slot container on ``source``'s image."""
    name = container_name(slot)
    sh(["docker", "rm", "-f", name], check=False)
    free_port(slot["port"], name)
    scratch = os.path.join(DATA_DIR, "slots", slot["name"])
    shutil.rmtree(scratch, ignore_errors=True)
    os.makedirs(scratch, exist_ok=True)
    cfg = config()
    port = int(cfg.get("listen_port", 8090))
    mem = str(slot.get("memory", "2g"))
    args = [
        "docker", "run", "-d", "--name", name,
        "--restart", "unless-stopped",
        "--network", NETWORK,
        "-p", f"127.0.0.1:{int(slot['port'])}:8080",
        "--cpus", str(slot.get("cpus", 1)),
        *(["--cpuset-cpus", str(slot["cpuset"])] if slot.get("cpuset")
          else []),
        "--memory", mem, "--memory-swap", mem,
        "--pids-limit", str(slot.get("pids", 4096)),
        "--cpu-shares", "1024",
        "--shm-size", str(slot.get("shm", "512m")),
        "--stop-timeout", "900",
        "-v", f"{scratch}:/tmp/valmera",
        "--label", f"valmera.slot={slot['name']}",
        "--label", f"valmera.lane={slot['lane']}",
        "--label", f"valmera.source={source}",
        "--env-file", SLOT_ENV_PATH,
        "--env-file", ENV_PATH,
        "-e", f"WORKER_ROLE={ROLES[slot['lane']]}",
        "-e", "EXECUTOR_PROVIDER=box",
        "-e", f"BOX_SLOT={slot['name']}",
        "-e", f"BOX_SLOT_CPUS={slot.get('cpus', 1)}",
        "-e", f"BOX_EXECUTOR_URL=http://{GATEWAY}:{port}",
        *cache_args(cfg),
        slot_image(slot, source),
    ]
    sh(args, timeout=300)


def wait_ready(slot, source, timeout_s=240):
    deadline = time.monotonic() + timeout_s
    url = f"http://127.0.0.1:{int(slot['port'])}/health"
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=5) as resp:
                body = json.load(resp)
            if body.get("status") == "ok" and \
                    body.get("role") == ROLES[slot["lane"]] and \
                    body.get("code_version") == source:
                return True
        except Exception:  # noqa: BLE001
            pass
        time.sleep(3)
    return False


def slot_busy(state, name):
    for s in (state or {}).get("slot_detail", []):
        if s.get("name") == name:
            return bool(s.get("busy"))
    return False


# How long ONE update run waits for a busy slot before leaving it on its
# release for the next run (the timer fires every 2 min; a call is never
# killed). R1 chaos, 30 Oct 2026: with the whole drain_timeout_s (2 h) per
# run, one 2-h index on a retiring slot held the update service for its
# whole run, so nothing else converged meanwhile: no killed slot came back,
# and a worker release pushed in that window would not even be BUILT, so
# every new box job (dispatcher on the new fingerprint, skew "hold") would
# have waited for the index to finish.
ROLL_WAIT_PER_RUN_S = 300.0


def roll_wait_s(cfg):
    try:
        per_run = float(cfg.get("roll_wait_per_run_s", ROLL_WAIT_PER_RUN_S))
    except (TypeError, ValueError):
        per_run = ROLL_WAIT_PER_RUN_S
    try:
        total = float(cfg.get("drain_timeout_s", 7200))
    except (TypeError, ValueError):
        total = 7200.0
    return max(30.0, min(total, per_run))


def roll_slots(slots, source, drain_timeout_s):
    """Retire, drain, replace and readmit ``slots`` together."""
    for slot in slots:
        try:
            admin("POST", "/admin/slot", {"name": slot["name"],
                                          "retiring": True})
        except Exception as exc:  # noqa: BLE001
            log(f"could not retire {slot['name']}: {exc}")
    pending = list(slots)
    deadline = time.monotonic() + drain_timeout_s
    while pending:
        state = admission_state()
        for slot in list(pending):
            if state is not None and slot_busy(state, slot["name"]) and \
                    time.monotonic() < deadline:
                continue
            if state is not None and slot_busy(state, slot["name"]):
                # Past the drain bound the slot keeps its old release and
                # stays retired until a later run: never kill a call.
                log(f"{slot['name']} still busy after drain window; "
                    "leaving it on its release for the next run")
                try:
                    admin("POST", "/admin/slot", {"name": slot["name"],
                                                  "retiring": False})
                except Exception:  # noqa: BLE001
                    pass
                pending.remove(slot)
                continue
            log(f"replacing {slot['name']} with {source}")
            try:
                run_slot(slot, source)
                ready = wait_ready(slot, source)
            except Exception as exc:  # noqa: BLE001
                log(f"slot {slot['name']} failed to start: {exc}")
                ready = False
            if not ready:
                log(f"slot {slot['name']} not ready on {source}")
            try:
                admin("POST", "/admin/slot", {"name": slot["name"],
                                              "retiring": False})
                admin("POST", "/admin/refresh", {})
            except Exception as exc:  # noqa: BLE001
                log(f"could not readmit {slot['name']}: {exc}")
            pending.remove(slot)
        if pending:
            time.sleep(5)


def stale_slots(source):
    """Configured slots whose container is missing, stopped or on another
    image, plus all of them when the environment changed."""
    env_changed = os.path.exists(CHANGED_FLAG)
    out = []
    for slot in config().get("slots", []):
        info = container_info(container_name(slot))
        if env_changed or _slot_drifted(slot, info, source):
            out.append(slot)
    return out


def provisioned():
    """Whether provision.py has delivered the secrets every slot needs."""
    names = set()
    try:
        with open(ENV_PATH, encoding="utf-8") as fh:
            for line in fh:
                key, sep, value = line.strip().partition("=")
                if sep and value:
                    names.add(key)
    except OSError:
        return False
    return {"REMOTE_EXECUTOR_SECRET", "DATABASE_URL",
            "S3_ACCESS_KEY_ID"}.issubset(names)


def converge(source, commit, drain_timeout_s):
    if not provisioned():
        log("executor secrets not provisioned yet (box-provision workflow); "
            "slots wait")
        return False
    ensure_network()
    todo = stale_slots(source)
    if not todo:
        return False
    log(f"rolling {len(todo)} slot(s) onto {source}")
    # Wave 1: missing or stopped containers (nothing to drain) and about
    # half of each lane's live slots, never the whole lane while it serves;
    # wave 2: the rest, once wave 1 serves the new release.
    lane_size = {}
    for slot in config().get("slots", []):
        lane_size[slot["lane"]] = lane_size.get(slot["lane"], 0) + 1
    by_lane = {}
    for slot in todo:
        by_lane.setdefault(slot["lane"], []).append(slot)
    # Idle slots go into wave 1 before busy ones (ticket #842, 13 Nov 2026).
    # Under skew "hold" the dispatcher runs a new job only on a slot of the
    # new release, so the new release must serve each lane as soon as it can.
    # Wave 1 used to take the first half of each lane in config order: agent1
    # was mid-way through a 20-min turn, agent2 sat idle on the old release,
    # and a customer's next request waited 337 s for wave 1's drain window
    # before agent2 was replaced. An idle slot is replaced in seconds.
    state = admission_state()
    first, second = [], []
    for lane, items in by_lane.items():
        dead = [s for s in items
                if not (container_info(container_name(s)) or {}).get(
                    "running")]
        live = [s for s in items if s not in dead]
        # Stable sort: idle first, config order kept within each group.
        live.sort(key=lambda s: slot_busy(state, s["name"]))
        first.extend(dead)
        half = (len(live) + 1) // 2
        if lane_size[lane] > 1 and len(live) == lane_size[lane]:
            half = min(half, lane_size[lane] - 1)
        first.extend(live[:half])
        second.extend(live[half:])
    roll_slots(first, source, drain_timeout_s)
    rel = release()
    if rel.get("source") and rel.get("source") != source:
        rel["previous_source"] = rel["source"]
    rel.update({"source": source, "commit": commit,
                "deployed_at": datetime.now(timezone.utc).isoformat()})
    write_json(RELEASE_PATH, rel)
    if second:
        # Parents (mcp, agent, shorts) before the media lanes their children
        # use: an old parent still draining keeps old media slots to call.
        parents = [s for s in second if s["lane"] not in EXEC_LANES]
        media = [s for s in second if s["lane"] in EXEC_LANES]
        if parents:
            roll_slots(parents, source, drain_timeout_s)
        if media:
            roll_slots(media, source, drain_timeout_s)
    if os.path.exists(CHANGED_FLAG) and not stale_slots_without_env(source):
        os.remove(CHANGED_FLAG)
    return True


def stale_slots_without_env(source):
    out = []
    for slot in config().get("slots", []):
        info = container_info(container_name(slot))
        if _slot_drifted(slot, info, source):
            out.append(slot)
    return out


STATE_DB_PATH = os.getenv("BOX_STATE_DB",
                          os.path.join(DATA_DIR, "admission.sqlite"))


def admission_restart_blocker(state=None):
    """Why admission must not restart now, or None when it may.

    R1 chaos (30 Oct 2026): `systemctl restart valmera-admission` with five
    queue-backed calls in flight (two approval previews, a final, a 30-min
    and a 2-h index) lost nothing: each finished on its first claim and the
    dispatcher reconciled it from PostgreSQL; a call still waiting in the
    queue is refused with proof that nothing ran and asks again within
    seconds. Waiting for a fully idle box instead held a slot-plan change
    behind a 2-h index and needed a drain, which made every new call (the
    owner's podcast agents' read-only MCP calls included) wait 50+ minutes.
    Only a synchronous child's answer is lost in a restart (it has no queue
    row), and a call between slot and /run would be refused mid-start, so
    those two still block. Children last seconds."""
    try:
        import sqlite3
        db = sqlite3.connect(f"file:{STATE_DB_PATH}?mode=ro", uri=True,
                             timeout=5)
        try:
            rows = db.execute(
                "SELECT status, job FROM calls WHERE status IN "
                "('starting','running','unknown','stopping')").fetchall()
        finally:
            db.close()
    except Exception:  # noqa: BLE001 - unreadable: the old, idle-only rule
        state = admission_state() if state is None else state
        state = state or {}
        busy = (state.get("slots") or {}).get("busy", 0)
        depth = (state.get("queue") or {}).get("depth", 0)
        return "calls in flight" if busy or depth else None
    for status, job in rows:
        if status == "starting":
            return "a call is starting on a slot"
        try:
            child = (json.loads(job or "{}") or {}).get("id") is None
        except ValueError:
            child = False
        if child and status in ("running", "unknown"):
            return "a synchronous child call is running"
    return None


def restart_services(changed):
    """Pick up new box tooling. Admission restarts are safe (its state is
    durable and every in-flight queue call is recovered as `unknown` until
    its executor finishes and the dispatcher reconciles it); they wait only
    for synchronous children and starting calls (admission_restart_blocker),
    never for long renders or indexes."""
    units = []
    if "provision.py" in changed:
        units.append("valmera-provision")
    if "admission.py" in changed:
        blocker = admission_restart_blocker()
        if blocker:
            log(f"admission.py changed; restart deferred ({blocker})")
            flag = os.path.join(DATA_DIR, "admission-restart-pending")
            open(flag, "w").close()
        else:
            units.append("valmera-admission")
    plan = os.path.join(BOX_HOME, "host", plan_name())
    try:
        with open(plan, "rb") as fh:
            repo_plan = fh.read()
        with open(CONFIG_PATH, "rb") as fh:
            live_plan = fh.read()
    except OSError:
        repo_plan = live_plan = b""
    if repo_plan and repo_plan != live_plan:
        # The repository's slot plan is the source of truth. Scalar settings
        # reload live; a new slot list needs admission restarted (deferred
        # while calls are in flight, like a code change).
        before = [(s.get("name"), s.get("lane")) for s in
                  config().get("slots", [])]
        shutil.copyfile(plan, CONFIG_PATH + ".tmp")
        os.replace(CONFIG_PATH + ".tmp", CONFIG_PATH)
        after = [(s.get("name"), s.get("lane")) for s in
                 config().get("slots", [])]
        log(f"installed {plan_name()} from the repository")
        if before != after and "valmera-admission" not in units:
            blocker = admission_restart_blocker()
            if blocker:
                open(os.path.join(DATA_DIR, "admission-restart-pending"),
                     "w").close()
                log(f"slot list changed; admission restart deferred "
                    f"({blocker})")
            else:
                units.append("valmera-admission")
    for unit in units:
        sh(["systemctl", "restart", unit], check=False)
        log(f"restarted {unit}")


def pending_admission_restart():
    flag = os.path.join(DATA_DIR, "admission-restart-pending")
    if not os.path.exists(flag):
        return
    if admission_restart_blocker():
        return
    sh(["systemctl", "restart", "valmera-admission"], check=False)
    os.remove(flag)
    log("restarted valmera-admission (deferred)")


def orphan_containers(names, plan_containers, admitted_containers):
    """Slot containers ("vbox-*") the slot plan no longer lists and the
    running admission no longer serves: a slot removed from box.json."""
    return sorted(n for n in names if n.startswith("vbox-")
                  and n not in plan_containers
                  and n not in admitted_containers)


def slot_has_live_call(slot_name, path=None):
    """Whether admission's ledger holds a live call on this slot (read
    only). Unreadable counts as yes: never remove what might be working."""
    try:
        db = sqlite3.connect(f"file:{path or STATE_DB}?mode=ro", uri=True,
                             timeout=5)
        try:
            row = db.execute(
                "SELECT 1 FROM calls WHERE slot=? AND status IN "
                "('submitted','starting','running','unknown','stopping') "
                "LIMIT 1", (slot_name,)).fetchone()
        finally:
            db.close()
        return row is not None
    except Exception:  # noqa: BLE001
        return True


def remove_orphan_slots():
    """Remove the containers of slots dropped from the plan, once the
    running admission no longer lists them (its restart applied the plan),
    so an idle dropped slot never keeps its memory. Never touches any other
    container (test containers, databases) and never a slot admission
    still serves."""
    state = admission_state()
    if state is None:
        return []
    admitted = {container_name({"name": s.get("name")})
                for s in state.get("slot_detail") or [] if s.get("name")}
    plan = {container_name(s) for s in config().get("slots", [])}
    out = sh(["docker", "ps", "-a", "--format", "{{.Names}}"], check=False)
    if out.returncode != 0:
        return []
    gone = []
    for name in orphan_containers(out.stdout.split(), plan, admitted):
        if slot_has_live_call(name[len("vbox-"):]):
            log(f"{name} left the plan but still holds a call; kept")
            continue
        sh(["docker", "rm", "-f", name], check=False)
        log(f"removed {name}: its slot is no longer in the plan")
        gone.append(name)
    return gone


def cmd_update():
    cfg = config()
    commit = fetch_main()
    source = source_version()
    changed = install_box_tooling()
    if changed:
        log(f"box tooling changed: {', '.join(sorted(changed))}")
    restart_services(changed)
    pending_admission_restart()
    try:
        ensure_host_packages()
        install_host_files()
    except Exception as exc:  # noqa: BLE001 - never blocks a release
        log(f"host files: {type(exc).__name__}: {str(exc)[:200]}")
    build_images(source)
    converge(source, commit, roll_wait_s(cfg))
    sync_limits()
    try:
        remove_orphan_slots()
    except Exception as exc:  # noqa: BLE001 - never blocks a release
        log(f"orphan slots: {type(exc).__name__}: {str(exc)[:200]}")
    rel = release()
    if rel.get("source") != source or rel.get("commit") != commit:
        rel.update({"source": source, "commit": commit})
        rel.setdefault("deployed_at",
                       datetime.now(timezone.utc).isoformat())
        write_json(RELEASE_PATH, rel)


def cmd_apply():
    rel = release()
    source = rel.get("source")
    if not source:
        commit = fetch_main()
        source = source_version()
        build_images(source)
        rel.update({"source": source, "commit": commit})
    converge(source, rel.get("commit"), roll_wait_s(config()))
    sync_limits()


# ── disk hygiene ───────────────────────────────────────────────────────────
def free_gb(path=DATA_DIR):
    return shutil.disk_usage(path).free / 1024 ** 3


# Idle slot containers creep (0.7-3.5 GiB each over a day: allocator arenas,
# model caches). 27 Nov 2026 22:35 UTC: four idle batch slots held 10.9 GiB,
# MemAvailable 2.5 < reserve 3.5, so four trial calls waited 19 minutes
# with 30 slots free. ``clean`` (every 15 min) now restarts the fattest IDLE
# slots before memory can hold calls back: retired first so admission gives
# them nothing, re-checked idle, restarted, readmitted once healthy.
IDLE_RECYCLE_GIB = 1.5          # an idle slot above this is always recycled
IDLE_RECYCLE_TIGHT_GIB = 0.75   # ... above this while memory is near reserve
IDLE_RECYCLE_MAX_PER_RUN = 3


def slot_memory_gib():
    out = sh(["docker", "stats", "--no-stream", "--format",
              "{{.Name}} {{.MemUsage}}"], check=False, timeout=120)
    if out.returncode != 0:
        return {}
    return parse_slot_memory(out.stdout)


def parse_slot_memory(text):
    mem = {}
    for line in text.splitlines():
        name, _, usage = line.strip().partition(" ")
        if not name.startswith("vbox-"):
            continue
        used = usage.split("/")[0].strip().lower().replace("ib", "")
        try:
            mem[name[len("vbox-"):]] = _bytes(used) / 1024 ** 3
        except ValueError:
            continue
    return mem


def memory_pressed(state):
    """True while memory is near the reserve or a call waits for room.

    5 Dec 2026 (#555): six analyses of one upload were sent together; five
    ran, and each left its idle batch slot holding ~3.8 GiB. The sixth
    waited for memory with five slots free until the 15-minute ``clean``
    recycled them (19:55 -> 20:01 UTC), so an analysis of 111 s of video
    took 10.5 minutes. ``recycle`` reacts to this within a minute."""
    state = state or {}
    memory = state.get("memory") or {}
    try:
        if float(memory["available_gib"]) < \
                float(memory["reserve_gib"]) + 1.5:
            return True
    except (KeyError, TypeError, ValueError):
        pass
    try:
        return int((state.get("queue") or {}).get("depth") or 0) > 0
    except (TypeError, ValueError):
        return False


def recycle_candidates(state, mem, cfg):
    """Idle, admitted slots worth a restart, fattest first."""
    threshold = float(cfg.get("idle_recycle_gib", IDLE_RECYCLE_GIB))
    if memory_pressed(state):
        threshold = float(cfg.get("idle_recycle_tight_gib",
                                  IDLE_RECYCLE_TIGHT_GIB))
    out = []
    for s in (state or {}).get("slot_detail") or []:
        name = s.get("name")
        if not name or s.get("busy") or s.get("retiring") or \
                not s.get("ready") or s.get("call"):
            continue
        used = mem.get(name, 0.0)
        if used > threshold:
            out.append((used, name))
    out.sort(reverse=True)
    limit = int(cfg.get("idle_recycle_max_per_run",
                        IDLE_RECYCLE_MAX_PER_RUN))
    return [name for _, name in out[:limit]]


def recycle_idle_slots(only_when_pressed=False):
    cfg = config()
    state = admission_state()
    if state is None or state.get("draining"):
        return []
    if only_when_pressed and not memory_pressed(state):
        return []
    names = recycle_candidates(state, slot_memory_gib(), cfg)
    plan = {s["name"]: s for s in cfg.get("slots", [])}
    release_of = {s.get("name"): s.get("release")
                  for s in state.get("slot_detail") or []}
    done = []
    for name in names:
        slot = plan.get(name)
        if slot is None:
            continue
        try:
            admin("POST", "/admin/slot", {"name": name, "retiring": True})
        except Exception as exc:  # noqa: BLE001
            log(f"recycle {name}: could not retire: {exc}")
            continue
        try:
            if slot_busy(admission_state(), name) or \
                    slot_has_live_call(name):
                log(f"recycle {name}: took a call meanwhile; kept")
                continue
            sh(["docker", "restart", "-t", "20", container_name(slot)],
               check=False, timeout=120)
            ready = wait_ready(slot, release_of.get(name), timeout_s=180)
            log(f"recycled idle {name} (memory creep)"
                f"{'' if ready else '; not ready yet'}")
            done.append(name)
        finally:
            try:
                admin("POST", "/admin/slot", {"name": name,
                                              "retiring": False})
                admin("POST", "/admin/refresh", {})
            except Exception as exc:  # noqa: BLE001
                log(f"recycle {name}: could not readmit: {exc}")
    return done


def cmd_clean():
    """Bounded disk use, never touching a busy slot's working files.

    * every slot's scratch: job workdirs older than 12 h, and the source
      cache (srccache) beyond 24 h, or beyond 2 h when the disk is under
      its low-water mark;
    * images: every valmera-* tag other than the current and previous
      release; dangling layers; build cache above 20 GB;
    * stopped containers that no slot owns;
    * the shared render cache: entries untouched for its max age (6 h when
      the disk is tight).
    """
    cfg = config()
    low_water = float(cfg.get("disk_low_water_gib", 40))
    state = admission_state()
    busy = {s.get("name") for s in (state or {}).get("slot_detail", [])
            if s.get("busy")}
    tight = free_gb() < low_water
    now = time.time()
    removed = 0
    for slot in cfg.get("slots", []):
        if slot["name"] in busy:
            continue
        root = os.path.join(DATA_DIR, "slots", slot["name"])
        if not os.path.isdir(root):
            continue
        for entry in os.scandir(root):
            try:
                age = now - entry.stat(follow_symlinks=False).st_mtime
            except OSError:
                continue
            if entry.name == "srccache" and entry.is_dir():
                limit = 2 * 3600 if tight else 24 * 3600
                for cached in os.scandir(entry.path):
                    try:
                        if now - cached.stat().st_atime > limit:
                            os.remove(cached.path)
                            removed += 1
                    except OSError:
                        pass
                continue
            if age > 12 * 3600 or (tight and age > 3600):
                if entry.is_dir(follow_symlinks=False):
                    shutil.rmtree(entry.path, ignore_errors=True)
                else:
                    try:
                        os.remove(entry.path)
                    except OSError:
                        pass
                removed += 1
    removed += clean_shared_cache(cache_conf(cfg), tight, now)
    rel = release()
    # Under the low-water mark the previous release's images go too (the
    # current one always stays): the disk guard must never let admission
    # reach its refusal line (disk_min_free_gib) because of old layers.
    keep = {rel.get("source")} if tight else \
        {rel.get("source"), rel.get("previous_source")}
    images = sh(["docker", "images", "--format",
                 "{{.Repository}}:{{.Tag}}"]).stdout.split()
    in_use = {(container_info(container_name(s)) or {}).get("image")
              for s in cfg.get("slots", [])}
    for image in images:
        repo, _, tag = image.partition(":")
        if repo in IMAGE_REPOS and tag not in keep \
                and image not in in_use:
            sh(["docker", "rmi", image], check=False)
            log(f"removed image {image}")
    sh(["docker", "image", "prune", "-f"], check=False)
    sh(["docker", "builder", "prune", "-f", "--keep-storage",
        "5GB" if tight else "20GB"], check=False, timeout=600)
    log(f"clean: removed {removed} scratch entries; "
        f"{free_gb():.1f} GB free{' (was tight)' if tight else ''}")
    try:
        recycle_idle_slots()
    except Exception as exc:  # noqa: BLE001 - hygiene never fails clean
        log(f"idle recycle: {type(exc).__name__}: {str(exc)[:200]}")


def cmd_recycle():
    """Free crept idle-slot memory now when a call needs it (#555)."""
    try:
        recycle_idle_slots(only_when_pressed=True)
    except Exception as exc:  # noqa: BLE001 - the next tick tries again
        log(f"idle recycle: {type(exc).__name__}: {str(exc)[:200]}")


def cmd_status():
    rel = release()
    slots = []
    for slot in config().get("slots", []):
        info = container_info(container_name(slot)) or {}
        slots.append({"name": slot["name"], "lane": slot["lane"],
                      "image": info.get("image"),
                      "running": info.get("running")})
    print(json.dumps({"release": rel, "slots": slots,
                      "free_gb": round(free_gb(), 1)}))


def main(argv):
    cmd = argv[1] if len(argv) > 1 else "status"
    fn = {"update": cmd_update, "apply": cmd_apply, "clean": cmd_clean,
          "recycle": cmd_recycle, "status": cmd_status}.get(cmd)
    if fn is None:
        print(__doc__)
        return 2
    if cmd == "status":
        fn()
        return 0
    with open(LOCK_PATH, "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(f"another boxctl run holds {LOCK_PATH}")
            return 0
        fn()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
