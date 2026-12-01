# slurmtools – guide for AI agents

Tools for submitting and monitoring SLURM jobs on CSD3 with minimal output. All are on PATH (`~/slurmtools/src`) and find their own Python ≥ 3.8 – no conda activation needed (if one can't be found, set `SLURMTOOLS_PYTHON`). Don't read the source; this page and `<tool> --help` are enough.

## Workflow

1. Put one shell command per line in a text file (relative paths resolve from the submission directory).
2. Validate (seconds, writes nothing):
   `slurmer cmds.txt -J <name> -t <hours|H:MM> -c <cores> [--mem 20G] [--conda env] [--parallel|--array] --check`
3. Submit (prints only the job ID; a tenacity watcher retries TIMEOUT/OOM automatically):
   `slurmer ... --submit` (same arguments). For an existing batch script (e.g. an analysis's
   `NNN_run.sh`): `sbatcher script.sh` instead of `sbatch` – it submits the script unchanged
   (its `#SBATCH` log paths and resources apply) and still attaches the retry watcher.
4. Wait without polling: run `slurmwait <jobid>` in the background; it exits when the job (and any retries) end and prints the summary.
5. Inspect at any time: `slurmstat <jobid>` (`--json` for structured output).

## Reading the results

- Exit status of `slurmstat`/`slurmwait`: 0 all completed · 1 some failed · 2 still pending/running · 3 not found.
- A `slurmstat` line: `jobid name STATE [exit=X:Y] time used/limit (%) mem peak/requested (%) Ncpu [Mgpu]` (not started yet: `req time mem` instead of usage).
- Failures show the failing command(s) with the end of their stderr; usually no need to open logs.
- Logs: `logs/<name>/` (`cmdN`, `cmdN.err`, `joblog.tsv`, SLURM `.o`/`.e`, `slurm.sh`, `commands.txt`).
- History: `jobs.jsonl` in the submission directory (events `submit`, `final`, `retry`, `gave_up`) – read it to recover job IDs from earlier sessions instead of searching.

## Rules

- Never run heavy work on the login node; submit it.
- Use `--check` before `--submit`; fix reported errors rather than retrying blindly.
- Size jobs from evidence: reuse the same `-J` name for reruns of the same job, and add `--fit`
  to set `-t` / `--mem` from earlier completed runs in `./jobs.jsonl` (worst run × 1.5). Without
  history, estimate generously for one long command (a timeout loses the whole run) and tightly
  for many short commands (retries resume where they stopped).
- Don't loop over `squeue`/`sacct`; use `slurmwait`.
- `-c` is required for CPU jobs; `-g N` makes a GPU job. Account, e-mail and partitions come from `~/.config/slurmtools.toml`; pass `-A`/`-p` only to override.
- Capture the job ID with `J=$(slurmer ... --submit)` (stdout is only the job ID; errors go to stderr
  with a non-zero exit). If SLURM is slow and sbatch times out, the tools look the job up in squeue;
  if they still can't tell, the error says "may or may not have been submitted": check
  `squeue --me -n <name>` before resubmitting, never resubmit blindly.
- Retries only happen for TIMEOUT and OUT_OF_MEMORY; a FAILED job needs its error fixed.
