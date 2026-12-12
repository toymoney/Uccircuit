"""Keeps the daily jobs alive with no human involved. Runs every 10 minutes (08:30-16:20 IST) and starts whatever
should be running but isn't: never started (GitHub dropped/delayed the cron), crashed, cancelled, or hit the job time limit.
The jobs are resumable (they continue from the files already recorded), so a restart loses nothing."""
import os
import requests
from .config import TRACK_UNTIL
from .util import now_ist, at, day_dir, tg, git_sync, log

API = "https://api.github.com"
MAX_ATTEMPTS = 3
MORNING_GRACE, MORNING_LAST = "09:08:00", "13:00:00"     # primary cron is 09:05 IST; after 09:08 a missing run gets restarted
EOD_START, EOD_LAST = "15:45:00", "19:00:00"


def decide(now, files, attempts, running):
    """Pure function: which jobs to start right now."""
    out = []
    if now.weekday() >= 5:
        return out
    if (at(MORNING_GRACE, now) <= now < at(MORNING_LAST, now) and "morning_done.txt" not in files
            and not running.get("morning") and attempts.get("morning", 0) < MAX_ATTEMPTS):
        out.append("morning")
    if (at(EOD_START, now) <= now < at(EOD_LAST, now) and "eod_done.txt" not in files
            and not running.get("eod") and attempts.get("eod", 0) < MAX_ATTEMPTS):
        out.append("eod")
    return out


def _h():
    return {"Authorization": f"Bearer {os.getenv('GITHUB_TOKEN', '')}", "Accept": "application/vnd.github+json"}


def is_running(repo, wf):
    for st in ("in_progress", "queued"):
        r = requests.get(f"{API}/repos/{repo}/actions/workflows/{wf}/runs", params={"status": st, "per_page": 5}, headers=_h(), timeout=20)
        r.raise_for_status()
        if r.json().get("total_count", 0) > 0:
            return True
    return False


def dispatch(repo, wf, ref):
    requests.post(f"{API}/repos/{repo}/actions/workflows/{wf}/dispatches", headers=_h(), json={"ref": ref}, timeout=20).raise_for_status()


def main():
    now, d = now_ist(), day_dir()
    repo, ref = os.getenv("GITHUB_REPOSITORY", ""), os.getenv("GITHUB_REF_NAME", "main")
    files = {p.name for p in d.iterdir()}
    attempts = {j: int((d / f"attempts_{j}.txt").read_text() or 0) for j in ("morning", "eod") if (d / f"attempts_{j}.txt").exists()}
    running = {j: is_running(repo, f"radar_{j}.yml") for j in ("morning", "eod")}
    todo = decide(now, files, attempts, running)
    log(f"watchdog {now:%a %H:%M} IST: files={len(files)} attempts={attempts} running={running} -> start {todo}")
    for job in ("morning", "eod"):                # tell once when automatic retries are exhausted
        if attempts.get(job, 0) >= MAX_ATTEMPTS and f"{job}_done.txt" not in files and not running[job] and f"gaveup_{job}.txt" not in files \
                and ((job == "morning" and at(MORNING_GRACE, now) <= now < at(MORNING_LAST, now)) or (job == "eod" and now >= at(EOD_START, now))):
            (d / f"gaveup_{job}.txt").write_text(now.isoformat()); git_sync(f"{now:%Y-%m-%d} watchdog gave up {job}")
            tg(f"RADAR watchdog: {job} job failed {MAX_ATTEMPTS} automatic restarts today - needs a look (token? Actions log?).")
    for job in todo:
        n = attempts.get(job, 0) + 1
        (d / f"attempts_{job}.txt").write_text(str(n))
        git_sync(f"{now:%Y-%m-%d} watchdog restart {job} #{n}")
        dispatch(repo, f"radar_{job}.yml", ref)
        tg(f"RADAR watchdog {now:%H:%M} IST: {job} job was not running - restarted automatically (attempt {n}/{MAX_ATTEMPTS}).")


if __name__ == "__main__":
    main()
