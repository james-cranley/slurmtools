"""
_slurmtools.py – helpers shared by the slurmtools commands (not a command itself).

Settings precedence (highest first):
    command-line flags  >  ~/.config/slurmtools.toml  >  environment variables
    (SLURMER_ACCOUNT_BASE, MY_CAM_EMAIL)  >  built-in defaults
Set SLURMTOOLS_CONFIG to read the TOML from somewhere else.

The job ledger is a JSON-lines file, jobs.jsonl, in the directory a job was
submitted from (its SLURM working directory). Each line is one event:
    submit  – a job and its tenacity watcher were submitted
    final   – a watcher saw the job end (state, failed tasks)
    retry   – a watcher resubmitted the job with more time/cores/memory
    gave_up – a watcher stopped retrying (cap reached)
"""
import datetime
import getpass
import json
import math
import os
import re
import shlex
import subprocess
import sys

if sys.version_info < (3, 8):
    sys.exit(f"slurmtools: needs Python >= 3.8, but {sys.executable} is "
             f"{sys.version.split()[0]}; run the command directly (it finds a "
             "suitable Python) or set SLURMTOOLS_PYTHON")
import time

HERE = os.path.dirname(os.path.realpath(__file__))
USER = getpass.getuser()

# ───────────────────────── settings ─────────────────────────
CONFIG_PATH = os.path.expanduser(
    os.environ.get("SLURMTOOLS_CONFIG", "~/.config/slurmtools.toml")
)
DEFAULTS = {
    "account_base": None,  # e.g. "TEICHLAB-SL2" → TEICHLAB-SL2-CPU / -GPU
    "email": None,  # adds --mail-type=ALL / --mail-user to slurmer scripts
    "cpu_partitions": None,  # qjump candidates; None → qjump's built-in list
    "gpu_partitions": None,
    "watcher_partition": "auto",  # tenacity watcher jobs: "auto" = ask qjump
    "watcher_account": None,  # None → the job's account, with -GPU → -CPU
    "ledger": True,  # write jobs.jsonl
    "headroom": 1.5,  # slurmer --fit: request this × the worst earlier run
}
ENV_VARS = {"account_base": "SLURMER_ACCOUNT_BASE", "email": "MY_CAM_EMAIL"}
_config = None


def warn(msg: str) -> None:
    print(f"slurmtools: warning: {msg}", file=sys.stderr)


def config() -> dict:
    """Merged settings: TOML overrides environment, which overrides defaults."""
    global _config
    if _config is not None:
        return _config
    cfg = dict(DEFAULTS)
    for key, var in ENV_VARS.items():
        if os.environ.get(var):
            cfg[key] = os.environ[var]
    if os.path.isfile(CONFIG_PATH):
        try:
            import tomllib  # Python ≥ 3.11
        except ImportError:
            warn(f"{CONFIG_PATH} ignored: reading TOML needs Python ≥ 3.11")
        else:
            try:
                with open(CONFIG_PATH, "rb") as fh:
                    data = tomllib.load(fh)
            except Exception as e:
                sys.exit(f"slurmtools: cannot read {CONFIG_PATH}: {e}")
            for key in sorted(set(data) - set(DEFAULTS)):
                warn(f"{CONFIG_PATH}: unknown setting {key!r} ignored")
            cfg.update({k: v for k, v in data.items() if k in DEFAULTS})
    _config = cfg
    return cfg


# ───────────────────────── shell ─────────────────────────
def run(args, timeout=60, cwd=None) -> str:
    """Run a command (list, no shell); return stdout. RuntimeError on failure."""
    try:
        p = subprocess.run(
            args, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, timeout=timeout, cwd=cwd,
        )
    except FileNotFoundError:
        raise RuntimeError(f"{args[0]}: command not found")
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{shlex.join(args)} timed out after {timeout}s")
    if p.returncode != 0:
        raise RuntimeError(f"{shlex.join(args)} failed: {p.stderr.strip()}")
    return p.stdout.rstrip("\n")


def sbatch(script: str, cwd: str) -> str:
    """Submit *script* from *cwd*; return the job ID."""
    return run(["sbatch", "--parsable", script], cwd=cwd).split(";")[0].strip()


# ───────────────────────── partitions, accounts & limits ─────────────────────────
def qjump_partition(gpu: bool = False) -> str:
    """Partition with the shortest expected queue, from qjump (honouring the
    cpu_partitions / gpu_partitions settings). RuntimeError if none."""
    qjump = os.path.join(HERE, "qjump")
    cmd = [qjump] + (["--device", "gpu"] if gpu else [])
    parts = config()["gpu_partitions" if gpu else "cpu_partitions"]
    if parts:
        cmd += ["--partitions", ",".join(parts)]
    part = run(cmd, timeout=60)
    if not part or part.startswith("<") or len(part.split()) != 1:
        raise RuntimeError(f"qjump returned no usable partition ({part!r})")
    return part


def watcher_partition() -> str:
    """Partition for a tenacity watcher: the configured one, or qjump's pick
    (so the watcher doesn't sit behind a long queue); icelake as fallback."""
    part = config()["watcher_partition"]
    if part and part != "auto":
        return part
    try:
        return qjump_partition(gpu=False)
    except RuntimeError as e:
        warn(f"{e}; watcher goes to icelake")
        return "icelake"


def default_account(gpu: bool) -> str:
    kind = "GPU" if gpu else "CPU"
    base = config()["account_base"]
    if base:
        return f"{base}-{kind}"
    prefix = "POLONIUS-" if _has_polonius() else ""
    return f"{prefix}TEICHMANN-SL3-{kind}"


def _has_polonius() -> bool:
    # mybalance can take minutes, so its answer is cached for a day
    cache = os.path.expanduser("~/.cache/slurmtools/polonius")
    try:
        if time.time() - os.path.getmtime(cache) < 86400:
            with open(cache) as fh:
                return fh.read().strip() == "1"
    except OSError:
        pass
    try:
        has = "POLONIUS" in run(["mybalance"], timeout=180)
    except RuntimeError as e:
        warn(f"mybalance failed ({e}); assuming no POLONIUS account")
        return False
    try:
        os.makedirs(os.path.dirname(cache), exist_ok=True)
        with open(cache, "w") as fh:
            fh.write("1" if has else "0")
    except OSError:
        pass
    return has


def partition_info(partition: str):
    """(time limit in minutes or None, has_gpus) – or None if no such partition."""
    out = run(["sinfo", "-h", "-p", partition, "-o", "%l|%G"], timeout=30)
    rows = [ln.split("|") for ln in out.splitlines() if ln.strip()]
    if not rows:
        return None
    return to_minutes(rows[0][0]), any("gpu" in r[1] for r in rows)


def account_qos(account: str, partition: str):
    """Default QOS for (user, account, partition); '' if the user has no
    association with that account on that partition; None if unknown."""
    try:
        out = run(
            ["sacctmgr", "-nP", "show", "assoc", f"user={USER}",
             f"account={account.lower()}", "format=Partition,DefaultQOS"],
            timeout=30,
        )
    except RuntimeError:
        return None
    for line in out.splitlines():
        part, _, qos = line.partition("|")
        if part in ("", partition):  # blank partition = all partitions
            return qos or "normal"
    return ""


def qos_max_wall(qos: str):
    try:
        out = run(["sacctmgr", "-nP", "show", "qos", qos, "format=MaxWall"], timeout=30)
    except RuntimeError:
        return None
    return to_minutes(out.strip()) if out.strip() else None


def max_walltime(account: str, partition: str):
    """Longest wall time (minutes) allowed for this account on this partition,
    from the partition limit and the account's default QOS; None if unknown."""
    limits = []
    try:
        info = partition_info(partition)
        if info and info[0]:
            limits.append(info[0])
    except RuntimeError:
        pass
    qos = account_qos(account, partition)
    if qos:
        q = qos_max_wall(qos)
        if q:
            limits.append(q)
    return min(limits) if limits else None


# ───────────────────────── units ─────────────────────────
def to_minutes(s):
    """SLURM time string → minutes (float). None for blank/UNLIMITED."""
    s = (s or "").strip()
    if not s or s.upper() in ("UNLIMITED", "INFINITE", "INVALID", "NONE", "PARTITION_LIMIT"):
        return None
    try:
        days = 0
        if "-" in s:  # D-H, D-H:M, D-H:M:S
            d, s = s.split("-", 1)
            days = int(d)
            h, m, sec = ([int(x) for x in s.split(":")] + [0, 0])[:3]
        else:  # M, M:S, H:M:S
            parts = [float(x) for x in s.split(":")]
            if len(parts) == 1:
                h, m, sec = 0, parts[0], 0
            elif len(parts) == 2:
                h, (m, sec) = 0, parts
            else:
                h, m, sec = parts[:3]
        return days * 1440 + h * 60 + m + sec / 60
    except ValueError:
        return None


def fmt_minutes(mins) -> str:
    """Minutes → SLURM [D-]HH:MM:SS."""
    total = int(round(mins * 60))
    d, rem = divmod(total, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    return (f"{d}-" if d else "") + f"{h:02d}:{m:02d}:{s:02d}"


_UNITS = {"B": 1 / 1024 ** 2, "K": 1 / 1024, "M": 1, "G": 1024, "T": 1024 ** 2}


def to_mb(s, default_unit="M"):
    """'8G', '3420Mc', '123456K' → MB (float); None if unparseable/blank."""
    m = re.fullmatch(r"([\d.]+)([KMGT]?)[cn]?", (s or "").strip())
    if not m:
        return None
    return float(m[1]) * _UNITS[m[2] or default_unit]


def fmt_mb(mb) -> str:
    return f"{mb / 1024:.1f}G" if mb >= 1024 else f"{mb:.0f}M"


# ───────────────────────── sacct ─────────────────────────
ACTIVE_STATES = {
    "PENDING", "RUNNING", "REQUEUED", "RESIZING", "SUSPENDED", "CONFIGURING",
    "COMPLETING", "REQUEUE_HOLD", "REQUEUE_FED", "SIGNALING", "STAGE_OUT",
}
_FIELDS = ("JobID", "JobIDRaw", "JobName", "State", "ExitCode", "Elapsed",
           "Timelimit", "ReqMem", "MaxRSS", "AllocCPUS", "ReqCPUS", "ReqTRES",
           "AllocTRES", "Reason", "StdOut", "StdErr", "WorkDir", "Partition", "Account")


def is_final(state: str) -> bool:
    return state not in ACTIVE_STATES


def jobs(jobids) -> list:
    """One dict per job (or array task) from sacct, with peak memory taken
    over all its steps. Pending arrays appear as a single '123_[1-5]' row."""
    out = run(["sacct", "-n", "-P", "--delimiter=\t", "-j", ",".join(jobids),
               "--format=" + ",".join(_FIELDS)], timeout=60)
    rows = [dict(zip(_FIELDS, ln.split("\t"))) for ln in out.splitlines() if ln.strip()]
    steps = {}
    for r in rows:
        if "." in r["JobID"]:
            steps.setdefault(r["JobID"].split(".")[0], []).append(r)
    result = []
    for r in rows:
        if "." in r["JobID"]:
            continue
        jid = r["JobID"]
        master, _, task = jid.partition("_")
        mine = steps.get(jid, [])
        rss = [to_mb(x["MaxRSS"], "B") if x["MaxRSS"] and x["MaxRSS"][-1].isdigit()
               else to_mb(x["MaxRSS"]) for x in [r] + mine]
        rss = [x for x in rss if x]
        # pending jobs have nothing allocated yet: fall back to what was requested
        cpus = int(r["AllocCPUS"] or 0) or int(r["ReqCPUS"] or 0)
        gpus = re.search(r"gres/gpu=(\d+)", r["AllocTRES"] or r["ReqTRES"] or "")
        req = to_mb(r["ReqMem"])
        if req is not None and r["ReqMem"].endswith("c"):  # older SLURM: per CPU
            req *= max(cpus, 1)
        j = {
            "jobid": jid, "master": master, "task": task or None,
            "name": r["JobName"], "state": (r["State"].split() or ["UNKNOWN"])[0],
            "exit": r["ExitCode"], "reason": r["Reason"],
            "step_states": sorted({(x["State"].split() or [""])[0] for x in mine}),
            "elapsed_min": to_minutes(r["Elapsed"]), "limit_min": to_minutes(r["Timelimit"]),
            "req_mem_mb": req, "max_rss_mb": max(rss) if rss else None, "cpus": cpus,
            "gpus": int(gpus.group(1)) if gpus else 0,
            "workdir": r["WorkDir"], "partition": r["Partition"], "account": r["Account"],
        }
        j["stdout"] = _expand_log(r["StdOut"], j, r["JobIDRaw"])
        # no separate --error: stderr goes to the --output file
        j["stderr"] = _expand_log(r["StdErr"], j, r["JobIDRaw"]) or j["stdout"]
        result.append(j)
    _pending_info(result)
    return result


def _pending_info(js) -> None:
    """sacct doesn't know why a job is waiting: ask squeue (one call, only if
    something is pending) for the reason and estimated start time."""
    pending = [j for j in js if j["state"] == "PENDING"]
    if not pending:
        return
    try:
        out = run(["squeue", "-h", "-j", ",".join(sorted({j["master"] for j in pending})),
                   "-o", "%i|%r|%S"], timeout=30)
    except RuntimeError:
        return  # job may have left the queue between the two calls
    info = {}
    for ln in out.splitlines():
        jid, reason, start = (ln.split("|") + ["", ""])[:3]
        info[jid.strip()] = (reason.strip(), start.strip())
    for j in pending:
        reason, start = info.get(j["jobid"], ("", ""))
        if reason:
            j["reason"] = reason
        if start and start not in ("N/A", "Unknown"):
            j["est_start"] = start



def _expand_log(pattern, j, rawid):
    """Fill in SLURM filename patterns (%A %a %j %x %u) and make absolute."""
    if not pattern:
        return None
    vals = {"A": j["master"], "a": j["task"] or "", "j": rawid, "x": j["name"],
            "u": USER, "%": "%"}

    def sub(m):
        v = vals.get(m[2])
        if v is None:
            return m[0]
        return v.zfill(int(m[1])) if m[1] else v

    path = re.sub(r"%(\d*)([AajxuN%])", sub, pattern)
    return os.path.normpath(path if os.path.isabs(path) else os.path.join(j["workdir"] or ".", path))


def is_oom(j) -> bool:
    return (j["state"] == "OUT_OF_MEMORY" or "OUT_OF_MEMORY" in j["step_states"]
            or j["exit"].startswith("137") or "OutOfMemory" in (j["reason"] or ""))


# ───────────────────────── ledger ─────────────────────────
def ledger_file(directory=None) -> str:
    return os.path.join(os.path.abspath(directory or os.getcwd()), "jobs.jsonl")


def ledger_append(record: dict, path=None) -> None:
    if not config()["ledger"]:
        return
    path = path or ledger_file()
    rec = {"time": datetime.datetime.now().isoformat(timespec="seconds"), **record}
    try:
        with open(path, "a") as fh:
            fh.write(json.dumps(rec) + "\n")
    except OSError as e:
        warn(f"could not write ledger {path}: {e}")


def ledger_read(path) -> list:
    recs = []
    try:
        with open(path) as fh:
            for ln in fh:
                try:
                    recs.append(json.loads(ln))
                except ValueError:
                    pass
    except OSError:
        pass
    return recs


def git_info(directory):
    try:
        commit = run(["git", "-C", directory, "rev-parse", "--short", "HEAD"], timeout=10)
        dirty = bool(run(["git", "-C", directory, "status", "--porcelain",
                          "--untracked-files=no"], timeout=30))
        return {"commit": commit, "dirty": dirty}
    except RuntimeError:
        return None


# ───────────────────────── batch scripts ─────────────────────────
_ALIASES = {
    "-c": "cpus", "--cpus-per-task": "cpus", "-t": "time", "--time": "time",
    "--mem": "mem", "-a": "array", "--array": "array", "-A": "account",
    "--account": "account", "-p": "partition", "--partition": "partition",
    "-o": "output", "--output": "output", "-e": "error", "--error": "error",
    "-D": "chdir", "--chdir": "chdir", "-J": "job_name", "--job-name": "job_name",
    "--gres": "gres", "-G": "gpus", "--gpus": "gpus",
}
_RENDER = {"cpus": "--cpus-per-task={}", "time": "--time={}", "mem": "--mem={}",
           "array": "--array={}", "chdir": "--chdir={}"}


def _header_len(lines) -> int:
    """sbatch stops reading #SBATCH lines at the first command."""
    for i, ln in enumerate(lines):
        s = ln.strip()
        if s and not s.startswith("#"):
            return i
    return len(lines)


def _options(directive: str):
    """Yield (key, value, tokens) for each option on one '#SBATCH ...' line."""
    toks = shlex.split(directive[len("#SBATCH"):], comments=True)
    i = 0
    while i < len(toks):
        t = toks[i]
        if t.startswith("--") and "=" in t:
            name, val, used = *t.split("=", 1), [t]
        elif t.startswith("-") and not t.startswith("--") and len(t) > 2:
            name, val, used = t[:2], t[2:], [t]  # e.g. -c4
        elif t.startswith("-"):
            nxt = toks[i + 1] if i + 1 < len(toks) and not toks[i + 1].startswith("-") else None
            name, val = t, nxt or ""
            used = [t] + ([nxt] if nxt else [])
        else:
            name, val, used = None, None, [t]
        i += len(used)
        yield _ALIASES.get(name), val, used


def parse_script(path) -> dict:
    with open(path) as fh:
        lines = fh.read().splitlines()
    info = {k: None for k in set(_ALIASES.values())}
    for ln in lines[: _header_len(lines)]:
        if ln.startswith("#SBATCH"):
            for key, val, _ in _options(ln):
                if key:
                    info[key] = val
    info["cpus_n"] = int(info["cpus"]) if info["cpus"] else 1
    info["minutes"] = to_minutes(info["time"])
    info["mem_mb"] = to_mb(info["mem"]) if info["mem"] else None
    info["gpu"] = bool((info["gres"] and "gpu" in info["gres"]) or info["gpus"])
    return info


def rewrite_script(text: str, changes: dict, body_lines=()) -> str:
    """Replace the #SBATCH options in *changes* (keys as in parse_script) and
    insert *body_lines* just after the #SBATCH header."""
    lines = text.splitlines()
    n = _header_len(lines)
    head, body = [], lines[n:]
    for ln in lines[:n]:
        if ln.startswith("#SBATCH"):
            keep = [tok for key, _, used in _options(ln) if key not in changes for tok in used]
            if not keep:
                continue
            if len(keep) != len(shlex.split(ln[len("#SBATCH"):], comments=True)):
                ln = "#SBATCH " + " ".join(shlex.quote(t) for t in keep)
        head.append(ln)
    last = max((i for i, ln in enumerate(head) if ln.startswith("#SBATCH")), default=0)
    new = [("#SBATCH " + _RENDER[k].format(v)) for k, v in changes.items()]
    head[last + 1:last + 1] = new
    extra = [ln for ln in body_lines if ln not in lines]
    return "\n".join(head + extra + body) + "\n"


def log_dir(info: dict, workdir: str) -> str:
    """Directory of the script's #SBATCH -o file (where tenacity logs go)."""
    out = info.get("output")
    if not out:
        return workdir
    d = os.path.dirname(os.path.expandvars(out.split("%")[0]))
    return os.path.normpath(os.path.join(workdir, d)) if d else workdir


# ───────────────────────── submission & retries ─────────────────────────
def add_retry_args(p) -> None:
    g = p.add_argument_group("retry options (passed to tenacity)")
    g.add_argument("--max-retries", type=int, default=3)
    g.add_argument("--time-increment", type=float, default=2,
                   help="hours added after a TIMEOUT (default 2)")
    g.add_argument("--max-hours", type=float, default=36,
                   help="never ask for more wall time than this (default 36; "
                        "the account/partition limit also applies)")
    g.add_argument("--core-increment", type=int, default=2,
                   help="cores added after OUT_OF_MEMORY (default 2)")
    g.add_argument("--max-cores", type=int, default=16)


def retry_argv(ns) -> list:
    return ["--max-retries", str(ns.max_retries), "--time-increment", str(ns.time_increment),
            "--max-hours", str(ns.max_hours), "--core-increment", str(ns.core_increment),
            "--max-cores", str(ns.max_cores)]


def submit_watcher(jobid, script, attempt, retry_args, ledger, logdir, workdir, account):
    """Queue a 1-CPU tenacity job that starts when *jobid* ends (afterany)."""
    cfg = config()
    watcher_account = cfg["watcher_account"] or re.sub(
        r"(?i)-gpu$", "-CPU", account or default_account(False))
    cmd = [sys.executable, os.path.join(HERE, "tenacity"), "--jobid", jobid,
           "-s", script, "--attempt", str(attempt), "--ledger", ledger,
           "--logdir", logdir, *retry_args]
    args = ["sbatch", "--parsable", f"--dependency=afterany:{jobid}",
            "-p", watcher_partition(), "-A", watcher_account,
            "-N", "1", "-n", "1", "-c", "1", "--mem=1G", "-t", "00:40:00",
            "-J", f"tenacity.{jobid}", "-o", os.path.join(logdir, f"tenacity.{jobid}.log"),
            "--mail-type=NONE", f"--chdir={workdir}", "--wrap", shlex.join(cmd)]
    return run(args).split(";")[0].strip()


def submit_job(script, watch=True, retry_args=(), record=None):
    """sbatch *script* from the current directory (plus a tenacity watcher);
    log it to the ledger. Returns (jobid, watcher_jobid or None, ledger path)."""
    script = os.path.abspath(script)
    info = parse_script(script)
    workdir = os.path.abspath(info["chdir"] or os.getcwd())
    logdir = log_dir(info, workdir)
    os.makedirs(logdir, exist_ok=True)  # SLURM won't create it
    ledger = ledger_file(workdir)
    jobid = sbatch(script, os.getcwd())
    watcher = None
    if watch:
        try:
            watcher = submit_watcher(jobid, script, 0, list(retry_args), ledger,
                                     logdir, workdir, info["account"])
        except RuntimeError as e:
            warn(f"job {jobid} submitted, but its tenacity watcher was not: {e}")
    ledger_append({
        "event": "submit", "jobid": jobid, "name": info["job_name"], "watcher_jobid": watcher,
        "script": script, "workdir": workdir, "logdir": logdir,
        "resources": {k: info[k] for k in ("partition", "account", "cpus", "time",
                                           "mem", "gres", "array")},
        "git": git_info(workdir), **(record or {}),
    }, ledger)
    return jobid, watcher, ledger


# ───────────────────────── resource history ─────────────────────────
def usage(js) -> dict:
    """Worst run time and peak memory over the COMPLETED tasks in *js*."""
    done = [j for j in js if j["state"] == "COMPLETED" and j["elapsed_min"] is not None]
    if not done:
        return {}
    return {"elapsed_min": round(max(j["elapsed_min"] for j in done), 2),
            "max_rss_mb": round(max(j["max_rss_mb"] or 0 for j in done), 1),
            "cpus": max(j["cpus"] for j in done), "completed_tasks": len(done)}


def history(name, ledger, max_jobs=10) -> list:
    """Completed earlier runs of job *name* in *ledger* (retries count as the
    job they retry), one dict per run/task, from sacct. [] if none."""
    recs = ledger_read(ledger)
    roots = [r for r in recs if r.get("event") == "submit" and r.get("name") == name][-max_jobs:]
    origin = {r["jobid"]: r for r in roots}
    for r in recs:  # chronological, so chains of retries resolve in order
        if r.get("event") == "retry" and r.get("retry_of") in origin:
            origin[r["jobid"]] = origin[r["retry_of"]]
    if not origin:
        return []
    try:
        js = jobs(list(origin))
    except RuntimeError:
        return []
    return [{"elapsed_min": j["elapsed_min"], "max_rss_mb": j["max_rss_mb"] or 0,
             "n_commands": origin[j["master"]].get("n_commands"),
             "mode": origin[j["master"]].get("mode")}
            for j in js if j["state"] == "COMPLETED" and j["elapsed_min"] is not None
            and j["master"] in origin]


def suggest(runs, n_commands=None, mode=None) -> dict:
    """Wall time and memory to request, from earlier runs plus headroom.
    Serial jobs' time is scaled by the number of commands."""
    h = float(config()["headroom"])
    if mode == "serial" and n_commands and all(
            r["n_commands"] and r["mode"] == "serial" for r in runs):
        t = max(r["elapsed_min"] / r["n_commands"] for r in runs) * n_commands
    else:
        t = max(r["elapsed_min"] for r in runs)
    minutes = max(10, math.ceil(t * h / 5) * 5)  # ≥ 10 min, in 5-min steps
    mem = max(1024, math.ceil(max(r["max_rss_mb"] for r in runs) * h / 256) * 256)
    return {"minutes": minutes, "mem_mb": mem, "runs": len(runs),
            "worst_elapsed_min": max(r["elapsed_min"] for r in runs),
            "worst_rss_mb": max(r["max_rss_mb"] for r in runs)}


def fmt_mem_request(mb) -> str:
    """MB → a --mem value (G if whole gigabytes)."""
    mb = int(mb)
    return f"{mb // 1024}G" if mb % 1024 == 0 else f"{mb}M"


# ───────────────────────── status report ─────────────────────────
def status_code(js) -> int:
    """0 all COMPLETED · 1 some failed · 2 some still queued/running · 3 not found."""
    if not js:
        return 3
    if any(not is_final(j["state"]) for j in js):
        return 2
    return 1 if any(j["state"] != "COMPLETED" for j in js) else 0


def _pct(a, b):
    return f" ({100 * a / b:.0f}%)" if a is not None and b else ""


def describe(j) -> str:
    state = j["state"]
    if state == "PENDING" and j["reason"] not in ("", "None", None):
        state += f" ({j['reason']}"
        if j.get("est_start"):
            day, _, hm = j["est_start"].partition("T")
            today = datetime.date.today().isoformat()
            state += ", est. start " + (hm[:5] if day == today else f"{day} {hm[:5]}")
        state += ")"
    parts = [j["jobid"], j["name"], state]
    if is_final(j["state"]) and j["state"] != "COMPLETED":
        parts.append(f"exit={j['exit']}")
    if j["elapsed_min"]:
        lim = fmt_minutes(j["limit_min"]) if j["limit_min"] else "?"
        parts.append(f"time {fmt_minutes(j['elapsed_min'])}/{lim}"
                     + _pct(j["elapsed_min"], j["limit_min"]))
    if j["max_rss_mb"] is not None and j["req_mem_mb"]:
        parts.append(f"mem {fmt_mb(j['max_rss_mb'])}/{fmt_mb(j['req_mem_mb'])}"
                     + _pct(j["max_rss_mb"], j["req_mem_mb"]))
    elif not j["elapsed_min"]:  # not started: show the request instead
        req = [fmt_minutes(j["limit_min"]) if j["limit_min"] else None,
               fmt_mb(j["req_mem_mb"]) if j["req_mem_mb"] else None]
        if any(req):
            parts.append("req " + " ".join(x for x in req if x))
    parts.append(f"{j['cpus']}cpu" + (f" {j['gpus']}gpu" if j["gpus"] else ""))
    return "  ".join(parts)


def tail(path, n) -> list:
    if not path:
        return []
    try:
        with open(path, "rb") as fh:
            fh.seek(0, 2)
            fh.seek(max(0, fh.tell() - 65536))
            lines = fh.read().decode(errors="replace").splitlines()[-n:]
    except OSError:
        return []
    return [ln[:300] for ln in lines]  # long lines waste tokens


def joblog_failures(j) -> list:
    """Failed rows of GNU Parallel's joblog.tsv next to the job's log files."""
    for log in (j["stderr"], j["stdout"]):
        if not log:
            continue
        path = os.path.join(os.path.dirname(log), "joblog.tsv")
        try:
            with open(path) as fh:
                rows = [ln.rstrip("\n").split("\t") for ln in fh][1:]
        except OSError:
            continue
        return [{"seq": r[0], "exit": r[6], "signal": r[7], "command": r[8][:300],
                 "stderr": os.path.join(os.path.dirname(path), f"cmd{r[0]}.err")}
                for r in rows if len(r) >= 9 and (r[6] != "0" or r[7] != "0")]
    return []


def _hints(js) -> list:
    done = [j for j in js if j["state"] == "COMPLETED"]
    if not done:
        return []
    out = []
    el = max(j["elapsed_min"] or 0 for j in done)
    lim = max(j["limit_min"] or 0 for j in done)
    if lim >= 60 and el < 0.25 * lim:
        out.append(f"hint: longest run used {fmt_minutes(el)} of a {fmt_minutes(lim)} "
                   "limit; a shorter -t may start sooner (slurmer --fit sets it from history)")
    rss = max((j["max_rss_mb"] or 0) for j in done)
    req = max((j["req_mem_mb"] or 0) for j in done)
    if req >= 4096 and rss and rss < 0.25 * req:
        out.append(f"hint: peak memory {fmt_mb(rss)} of {fmt_mb(req)} requested")
    return out


def report(js, n_tail=20, show_all=False):
    """Compact human/agent-readable status. Returns (text, details for JSON)."""
    lines, details = [], []
    groups = {}
    for j in js:
        groups.setdefault(j["master"], []).append(j)
    for master, g in groups.items():
        if len(g) > 1 or g[0]["task"]:
            counts = {}
            for j in g:
                counts[j["state"]] = counts.get(j["state"], 0) + 1
            summary = ", ".join(f"{v} {k}" for k, v in sorted(counts.items()))
            lines.append(f"{master}  {g[0]['name']}  array: {summary}")
            show = g if show_all or len(g) <= 5 else [j for j in g if j["state"] != "COMPLETED"]
            lines += ["  " + describe(j) for j in show]
        else:
            lines.append(describe(g[0]))
        lines += ["  " + h for h in _hints(g)]
        failed = [j for j in g if is_final(j["state"]) and j["state"] != "COMPLETED"]
        for j in failed[:3]:  # detail for the first few failures only
            d = {"jobid": j["jobid"], "stderr": j["stderr"], "stderr_tail": tail(j["stderr"], n_tail),
                 "failed_commands": joblog_failures(j)[:5]}
            for c in d["failed_commands"]:
                c["stderr_tail"] = tail(c["stderr"], n_tail)
            details.append(d)
            if d["failed_commands"]:
                for c in d["failed_commands"]:
                    lines.append(f"  -- {j['jobid']} command {c['seq']} failed (exit {c['exit']}, "
                                 f"signal {c['signal']}): {c['command']}")
                    lines += ["     | " + ln for ln in c["stderr_tail"]]
            elif d["stderr_tail"]:
                lines.append(f"  -- {j['jobid']} stderr ({j['stderr']}), last lines:")
                lines += ["     | " + ln for ln in d["stderr_tail"]]
        if len(failed) > 3:
            lines.append(f"  ({len(failed) - 3} more failed tasks not shown)")
    return "\n".join(lines), details
