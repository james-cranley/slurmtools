# slurmtools

Pragmatic helper scripts for SLURM users on the University of Cambridge clusters (CSD3), and adaptable elsewhere. They cover the whole life of a job, built so that both people and AI agents can follow it cheaply:

| Step | Tool | What it does |
|---|---|---|
| Choose a queue | `qjump` | Picks the partition likely to start your job soonest |
| Write a job | `slurmer` | Turns a text file of commands into a batch script; `--check` validates it, `--submit` submits it |
| Submit | `sbatcher` | Submits any batch script, with automatic retries via `tenacity` |
| Retry | `tenacity` | A tiny follow-up job that resubmits on TIMEOUT / OUT_OF_MEMORY with more time / cores |
| Wait | `slurmwait` | Blocks until jobs end (following retries), then prints a summary |
| Inspect | `slurmstat` | One line per job: state, exit code, time and memory used vs requested, failing commands |
| Debug interactively | `bashaslurm` | Runs a batch script's body in your current shell |

Every submission, final state and retry is recorded in `jobs.jsonl` in the directory you submitted from (see [Job ledger](#job-ledger)).

## Setup

```bash
cd                                         # clone into your HOME directory
git clone git@github.com:james-cranley/slurmtools.git
chmod +x "$HOME/slurmtools/src"/*
export PATH="$HOME/slurmtools/src:$PATH"   # add to ~/.bashrc for persistence
```

The Python tools need Python ≥ 3.8 (≥ 3.11 to read the settings file), but it doesn't have to be on your PATH or activated: each tool starts as a short shell script that runs `src/_python`, which picks the first suitable interpreter from `$SLURMTOOLS_PYTHON`, `python` / `python3` on PATH, the conda named in the `conda init` block of `~/.bashrc`, then `~/miniforge3`, `~/miniconda3` and `~/anaconda3`. So the tools also work in non-interactive shells that don't activate conda, such as Claude Code's, cron jobs and `ssh host command`. If none is found, set `SLURMTOOLS_PYTHON=/path/to/python`.

### Settings

All settings, notably your SLURM account and e-mail, live in one file, `~/.config/slurmtools.toml`; command-line flags (`-A`, `-p`, ...) override it for a single job. Copy [`slurmtools.example.toml`](slurmtools.example.toml) there and edit it. To keep it under version control, store it in your dotfiles repo and symlink it, e.g. `ln -s ~/dotfiles/slurmtools.toml ~/.config/slurmtools.toml`.

| Setting | Default | Meaning |
|---|---|---|
| `account_base` | `TEICHMANN-SL3` (or `POLONIUS-TEICHMANN-SL3` if `mybalance` lists it) | Account stem; `-CPU` or `-GPU` is appended |
| `email` | none | Adds `--mail-type=ALL` e-mail notifications to `slurmer` scripts |
| `cpu_partitions`, `gpu_partitions` | `qjump`'s built-in lists | Partitions `qjump` chooses from |
| `watcher_partition` | `auto` (chosen by `qjump`) | Where `tenacity` watcher jobs run |
| `watcher_account` | the job's account, `-GPU` → `-CPU` | Account for watcher jobs |
| `ledger` | `true` | Write `jobs.jsonl` |
| `headroom` | `1.5` | `slurmer --fit` requests this × the worst earlier run |

Set `SLURMTOOLS_CONFIG` to read the settings file from elsewhere. Reading it needs Python ≥ 3.11, which the tools pick automatically when available. The environment variables older versions used (`SLURMER_ACCOUNT_BASE`, `MY_CAM_EMAIL`) are ignored, with a warning if set.

`sbatcher` submits hand-written scripts unchanged, so it can't fill in the account or e-mail: put `#SBATCH -A <account_base>-CPU` (or `-GPU`) and `--mail-user=<email>` in the script, using the values from this file. SLURM's own default account may differ.

## Quick start

```bash
slurmer commands.txt -J my_job -t 2 -c 4 --check    # validate: partition, account, time limit, conda env
slurmer commands.txt -J my_job -t 2 -c 4 --submit   # submit with automatic retries; prints the job ID
slurmwait 12345678                                  # wait (following retries), then summarise
slurmstat 12345678                                  # summary at any time
```

## `qjump`
<details>
<summary>click here</summary>

Identifies the SLURM partition with the **lowest** "Highest Priority" value among pending jobs blocked by the Priority reason, as a heuristic for the likely shortest queue. Partitions with no Priority-blocked jobs count as 0 (the best case); ties are broken by fewest blocked jobs, then by list order. CPU and GPU partitions are listed at the top of the script, or come from the settings file via `slurmer`.

```bash
qjump                          # best CPU partition (default)
qjump --device gpu             # best GPU partition
qjump --partitions a,b,c       # choose among these partitions only
qjump --table                  # table of all partitions with pending-job stats
```

Credit: [Theo Nelson](mailto:tmn2126@columbia.edu) for the original idea.

</details>

## `slurmer`
<details>
<summary>click here</summary>

Generates SLURM batch scripts from a plain text file of commands, one per line. By default the commands run in series; `--parallel` or `--array` run them concurrently when each line is independent. It reduces SLURM submission to writing a text file with one command per row, and works just as well for one-line jobs.

**Execution modes**

* **Serial** (default): commands run one after another (`parallel -j1`).
* **Parallel** (`--parallel`): commands run concurrently with GNU Parallel, sharing the requested resources.
* **Array** (`--array`): a SLURM array job, one task per command, each with the requested resources.

**Output modes**

* Default: the script is written to `<job-name>.sh` and printed on stdout (so `slurmer ... | sbatch` works), with notes on stderr.
* `--quiet`: prints only the script's path.
* `--check`: checks the partition exists (and has GPUs for GPU jobs), you have an association with the account on that partition, `-t` is within the partition/QOS limit (e.g. 36 h on SL2, 12 h on SL3), the conda env exists and the logs directory is writable. On its own it writes nothing.
* `--submit`: checks, writes, submits with a `tenacity` retry watcher (`--no-retry` to skip it) and prints only the job ID on stdout.

**Sizing from history**: if `./jobs.jsonl` has completed earlier runs with the same job name (`-J`), `slurmer` prints their worst wall time and peak memory, and a suggested `-t` / `--mem`: the worst run × `headroom` (1.5 by default), at least 10 minutes and 1G. For serial jobs, time is scaled by the number of commands. `--fit` applies the suggestion (memory only for CPU jobs); with no history it keeps your `-t` / `--mem`. Requesting close to what jobs need lets SLURM's backfill start them sooner and avoids paying for unused cores; if an estimate is too tight, `tenacity` retries with more.

**Arguments of note**

* `-c <cores>`: required for CPU jobs. `-g <gpus>`: makes it a GPU job.
* `-t <time>`: hours (`2`, `1.5`) or `H:MM[:SS]` (`0:30`).
* `--mem <size>`: memory per node, e.g. `20G` (default: the partition's per-core allocation).
* `-J <name>`: job name. `-A <account>`: account (default from settings). `-p <partition>`: default `auto` (via `qjump`; if `qjump` fails, e.g. when SLURM is slow, the first of `cpu_partitions` / `gpu_partitions`, else `icelake-himem` / `ampere`, with a warning).
* `--conda <env>`: activate a conda environment first.
* `--no-mps`: GPU + `--parallel` jobs use CUDA MPS for multi-process GPU sharing unless this is given.

**Logging**: everything goes in `logs/<job-name>/`:

* SLURM's `.o` / `.e` files (`%A_%a` for arrays);
* for serial/parallel jobs, each command's stdout and stderr (`cmd1`, `cmd1.err`, ...) and `joblog.tsv`, GNU Parallel's table of exit code and runtime per command;
* copies of the script (`slurm.sh`) and commands file, and `slurmer.json` with the settings used.

The generated script exits with the commands' status, so a failed command makes the job FAILED (and e-mails and `tenacity` see it as a failure). On a `tenacity` retry, GNU Parallel reruns only the commands that failed or never ran.

**Examples**

```bash
slurmer commands.txt -J testjob -t 2 -c 4                  # serial (default)
slurmer commands.txt -J testjob -t 2 -c 4 --parallel       # run all commands concurrently
slurmer commands.txt -J testjob -t 2 -g 1 --array          # SLURM array, 1 GPU each
slurmer commands.txt -J testjob -t 2 -g 1 --parallel       # concurrently, sharing 1 GPU
slurmer commands.txt -J testjob -t 2 -c 4 --conda myenv    # in a conda environment
slurmer commands.txt -J testjob -t 2 -c 4 --mem 32G --submit
```

**Dependencies**: Python ≥ 3.8, GNU Parallel (loaded with `module load` inside the script), `qjump`.

**Testing**: `cd ~/slurmtools/test && bash test.sh`, then inspect the logs; `bash reset.sh` cleans up.

</details>

## `sbatcher`
<details>
<summary>click here</summary>

Submits any SLURM batch script from the current directory and queues a `tenacity` watcher job that retries it on TIMEOUT or OUT_OF_MEMORY. It must be run on a login node (it checks the hostname contains "login"). It copies the script next to its logs for provenance, prints the job ID on stdout and records both jobs in `jobs.jsonl`.

```bash
sbatcher myjob.sh                                  # submit with default retry settings
sbatcher myjob.sh --max-retries 3 --time-increment 1
sbatcher myjob.sh --no-retry --quiet               # plain submission; prints only the job ID
```

`sbatcher` is a drop-in replacement for `sbatch script.sh`: it submits the script unchanged, so its own `#SBATCH` settings (log paths such as `-o logs/<analysis>.<step>.%j.out.txt`, time, memory, e-mail) all apply. It also creates the `-o` directory if it's missing, keeps a copy of the script there, and puts the watcher's `tenacity.<jobid>.log` beside it.

</details>

## `tenacity`
<details>
<summary>click here</summary>

The retry watcher. `sbatcher` and `slurmer --submit` queue it as a 1-CPU, 40-minute job on the partition `qjump` picks with `--dependency=afterany:<jobid>`, so it starts when the watched job ends and survives login-node reboots (unlike the earlier `screen`-based version). It waits up to 30 minutes for the accounting database (sacct) to record the job as finished, since it can lag or be briefly down. It:

1. reads the job's final state from `sacct` and records it in `jobs.jsonl`;
2. on **TIMEOUT**, adds `--time-increment` hours (default 2), up to `--max-hours` (default 36) and the account's QOS limit;
3. on **OUT_OF_MEMORY** (CPU jobs only), adds `--core-increment` cores (default 2) up to `--max-cores` (default 16), and scales `--mem` by the same factor if the script sets it;
4. writes `<script>.retry<N>.sh` in the log directory (array jobs: only the failed task indices), submits it from the original working directory, and queues a watcher for the retry, up to `--max-retries` (default 3).

Other failures (non-zero exit codes, cancellations) are recorded but not retried. Each watcher logs to `<logdir>/tenacity.<jobid>.log`. It reads `#SBATCH` options in short or long form (`-c 4`, `--cpus-per-task=4`, `--time=`, `--mem=`, ...).

</details>

## `slurmstat`
<details>
<summary>click here</summary>

A compact status report, designed to replace `squeue` + `sacct` + reading logs:

```text
$ slurmstat 42245840
42245840  t_fail  FAILED  exit=1:0  time 00:00:09/00:05:00 (3%)  mem 23M/3.3G (1%)  1cpu
  -- 42245840 command 2 failed (exit 1, signal 0): false
```

* One line per job (state, exit code, elapsed vs limit, peak vs requested memory, CPUs); array jobs get a summary line plus the tasks that didn't complete (`--all` lists every task).
* For failures: the failing commands from `joblog.tsv` with the end of their stderr, or else the end of the job's stderr (`--tail N` lines, default 20).
* Hints when a completed job used under a quarter of its time limit or memory.
* `--json` for machine-readable output.
* Exit status: 0 all completed, 1 some failed, 2 some still pending/running, 3 not found.

</details>

## `slurmwait`
<details>
<summary>click here</summary>

Waits until jobs end, then prints the `slurmstat` summary. It checks `sacct` every `--interval` seconds (default 60) and prints a line only when a state changes. If a job fails and has a `tenacity` watcher, it waits for the watcher and follows the retry, so the final report is about the last attempt (`--no-follow` to stop at the first). `--timeout MIN` gives up after MIN minutes (exit 2). Exit status otherwise as `slurmstat`.

```bash
slurmwait 12345678 12345679 --interval 120
```

</details>

## `bashaslurm`
<details>
<summary>click here</summary>

Strips the `#SBATCH` lines and the shebang from a SLURM script and **runs** the remainder in `bash`, so you can execute the body of a batch script interactively (e.g. inside a `sintr` session):

```bash
bashaslurm slurmscript.sh
```

To just see the stripped script without running it: `grep -v -e '^#SBATCH' -e '^#!' slurmscript.sh`.
</details>

## Job ledger

`jobs.jsonl` (in the directory you submitted from) gets one JSON line per event:

| `event` | Written by | Contents |
|---|---|---|
| `submit` | `slurmer --submit`, `sbatcher` | job name, job and watcher IDs, script, working and log directories, resources, git commit (and whether the tree was dirty), commands file, number of commands, mode and `slurmer` settings |
| `final` | `tenacity` | the job's final state counts, failed tasks and usage (worst wall time and peak memory of completed tasks) |
| `retry` | `tenacity` | new job ID, the job it retries, why (e.g. `TIMEOUT: time 00:02:00 → 00:05:00`), its watcher |
| `gave_up` | `tenacity` | why retrying stopped (cap reached, sbatch failed) |

It answers "what exactly did I run, from which commit, and what happened?" for people, and gives AI agents a cheap record across sessions. It's small; consider committing it in analysis repos.

## For AI agents

See [`AGENTS.md`](AGENTS.md): a one-page guide to using these tools with minimal tokens.

---

[James Cranley](mailto:jc2226@cam.ac.uk)
June 2025, updated November 2026
