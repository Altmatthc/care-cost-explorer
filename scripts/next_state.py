#!/usr/bin/env python3
"""
Rolling multi-state program: advance ONE step per tick, unattended.

    python scripts/next_state.py            # one tick (what the cron runs)
    python scripts/next_state.py --show     # print program state, change nothing
    python scripts/next_state.py --init tx  # (re)create the queue with tx in flight

State lives in logs/state-program.json (local, gitignored). Each tick:
  * a harvest / re-harvest / finish for the current state is still running  -> quiet
  * harvest finished -> launch `run_state.py <st> finish` (detached; publishes)
  * finish stopped on coherence (rc 3) -> one targeted re-harvest, then finish
    again with --ignore-coherence
  * finish failed (publish throttle etc.) -> retried next tick, 3 attempts max
  * finish ok / zero-ok state / exhausted -> record, pop the next state,
    run registry+geocode (foreground, minutes), launch its harvest (detached)
Prints a line only when something changed, so a no-agent cron can forward
stdout verbatim and stay silent otherwise.
"""
from __future__ import annotations

import argparse
import json
import os
import platform
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
LOGS = ROOT / "logs"
VENV_PY = ROOT / (".venv/Scripts/python.exe" if platform.system() == "Windows"
                  else ".venv/bin/python")
PY = str(VENV_PY) if VENV_PY.exists() else sys.executable
STATE_PATH = LOGS / "state-program.json"
RUN_STATE = str(ROOT / "scripts" / "run_state.py")
MAX_FINISH_ATTEMPTS = 3

# Harvest concurrency. The harvest parallelises across HOST GROUPS, not
# hospitals, so useful workers are capped by the group count (TN 31, WA 30,
# MA 26) — and ~35-48% of each state's hospitals land in the single sequential
# `_none` group (no resolvable domain), which is the hard floor on wall time no
# matter how many workers run. 8 roughly halves the queueing above that floor;
# 12 adds ~10 points; past the group count it buys nothing. Workers take
# different domains, so per-host politeness is preserved by the grouping.
HARVEST_WORKERS = 8

# A harvest is judged dead only when its STATUS FILE stops advancing. The log
# is useless for this (buffered output: WA ran healthily for 5.7h without a
# single log write), but build_data checkpoints <state>-status.json after every
# hospital, so its mtime is real progress. Only consulted when the rc file is
# absent AND no process matched, i.e. a kill that skipped the rc write.
# Generous because one leadless hospital can burn a long discovery+timeout
# chain before the next checkpoint: a false "dead" runs `finish` against a live
# harvest, a false "alive" costs one wasted tick.
STATUS_STALL_LIMIT = 90 * 60

# Population order, minus already-published (ca, fl) and PR (skipped per user).
DEFAULT_QUEUE = ["ny", "pa", "il", "oh", "ga", "nc", "mi", "nj", "va", "wa",
                 "az", "tn", "ma", "in", "mo", "md", "wi", "co", "mn", "sc",
                 "al", "la", "ky", "or", "ok", "ct", "ut", "ia", "nv", "ar",
                 "ms", "ks", "nm", "ne", "id", "wv", "hi", "nh", "me", "mt",
                 "ri", "de", "sd", "nd", "ak", "dc", "vt", "wy"]


def now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def load_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_state(st: dict) -> None:
    LOGS.mkdir(exist_ok=True)
    st["updated"] = now()
    STATE_PATH.write_text(json.dumps(st, indent=1), encoding="utf-8")


def _cmdlines() -> list[str]:
    """Command lines of live python processes. PowerShell by full path (the
    cron environment may not have it on PATH), with WMIC/tasklist fallbacks."""
    if platform.system() != "Windows":
        try:
            r = subprocess.run(["pgrep", "-af", "python"], capture_output=True, text=True, timeout=30)
            return r.stdout.splitlines()
        except Exception:
            return []
    ps = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    for cmd in (
        [str(ps), "-NoProfile", "-NonInteractive", "-Command",
         "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | "
         "Select-Object -ExpandProperty CommandLine"],
        ["wmic", "process", "where", "name='python.exe'", "get", "CommandLine"],
    ):
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
            if r.returncode == 0 and r.stdout.strip():
                return r.stdout.splitlines()
        except Exception:
            continue
    return []


def processes_matching(fragment: str) -> int:
    """Count live python processes whose command line contains `fragment`."""
    return sum(1 for ln in _cmdlines() if fragment in ln)


def stage_active(state: str, stage: str) -> bool:
    """Is a run_state.py <state> <stage> still running?

    Belt and braces, in order of authority:
      1. A live process match wins outright.
      2. launch_detached writes an rc file when the stage EXITS, so
         'launched, no rc file' means still running — for prices as well as
         finish. This is the authoritative signal and must be checked before
         any mtime heuristic.
      3. Only if neither applies, fall back to log mtime.

    Process scanning alone proved unreliable from the cron environment
    (returned nothing while a harvest ran), which is why the fallbacks exist —
    but a fallback must never OVERRIDE a positive signal. A harvest at
    workers=8 can legitimately write nothing for 40+ minutes while every
    concurrent host group is still in discovery/WAF backoff, and the old
    20-minute log window declared it finished mid-run: a tick then launched
    `finish` against a live harvest (TN, 2026-11-28 14:09 — stopped
    harmlessly at the coherence guard, but the phase was corrupted).
    """
    if processes_matching(f"run_state.py {state} {stage}"):
        return True
    rc = LOGS / f"{state}-{stage}.rc"
    log = LOGS / (f"{state}-prices.log" if stage == "prices" else f"{state}-finish.log")
    launched = LOGS / (f"{state}-prices-driver.out" if stage == "prices"
                       else f"{state}-finish-driver.out")
    if launched.exists() and not rc.exists():
        if stage == "finish":
            # finish is minutes, not hours; no rc 30 min after launch is a crash
            return (time.time() - launched.stat().st_mtime) < 1800
        # A harvest was launched through launch_detached, which ALWAYS writes
        # the rc file when the stage exits (the --_wrap child does it after
        # subprocess.call returns). So "launched, no rc" is complete and
        # reliable on its own: the harvest has not exited. Do NOT second-guess
        # it with a log-mtime window.
        #
        # Two real misfires came from doing exactly that: output is buffered,
        # so a harvest can log nothing for HOURS while its status/shard files
        # advance normally (WA: silent 5.7h while healthy, TN: 42 min at
        # start-up). Each time a tick declared the live harvest finished and
        # ran `finish` against it. The coherence guard happened to stop both
        # before any merge, which was luck, not design. Widening the window
        # only moves the threshold; the window itself was the bug.
        #
        # The one failure mode left is a harvest KILLED before its rc is
        # written (force-kill, reboot, OOM), which would otherwise pin the
        # program in `harvest` forever. Guard that with the status file, not
        # the log: build_data checkpoints <state>-status.json after EVERY
        # hospital, so its mtime tracks real progress even while stdout sits
        # in a buffer. A status file untouched for STATUS_STALL_LIMIT with no
        # rc and no visible process means the harvest died.
        status = DATA / f"{state}-status.json"
        if status.exists():
            return (time.time() - status.stat().st_mtime) < STATUS_STALL_LIMIT
        # No status file yet: judge by launch age (registry/discovery can run
        # a while before the first checkpoint).
        return (time.time() - launched.stat().st_mtime) < STATUS_STALL_LIMIT
    if rc.exists():
        # The stage wrote its rc, so it EXITED. This is decisive: never let a
        # recently-touched log resurrect a finished stage (that would pin the
        # program in `harvest` forever and nothing would ever publish).
        return False
    if stage == "prices" and (DATA / f"{state}-status.json").exists():
        # Harvest not launched via launch_detached (hand-run), so there is no
        # rc file to key off. Use the status file's mtime for the same reason
        # as above — never the log.
        return (time.time() - (DATA / f"{state}-status.json").stat().st_mtime) < STATUS_STALL_LIMIT
    return False


def launch_detached(args: list[str], log: Path, rc_file: Path) -> None:
    """Start a run_state.py stage that outlives this tick; rc lands in rc_file."""
    rc_file.unlink(missing_ok=True)
    cmd = [PY, str(Path(__file__).resolve()), "--_wrap", str(rc_file), "--", PY, *args]
    kw = {}
    if platform.system() == "Windows":
        kw["creationflags"] = (subprocess.CREATE_NEW_PROCESS_GROUP
                               | getattr(subprocess, "DETACHED_PROCESS", 0x8))
    else:
        kw["start_new_session"] = True
    with log.open("a", encoding="utf-8") as fh:
        fh.write(f"\n# {now()} launched: {' '.join(args)}\n")
        subprocess.Popen(cmd, cwd=ROOT, stdout=fh, stderr=subprocess.STDOUT,
                         stdin=subprocess.DEVNULL, close_fds=True, **kw)


def wrap(rc_file: str, cmd: list[str]) -> int:
    rc = subprocess.call(cmd, cwd=ROOT)
    Path(rc_file).write_text(str(rc), encoding="utf-8")
    _handoff(Path(rc_file), rc)
    return rc


def _handoff(rc_file: Path, rc: int) -> None:
    """After a stage exits cleanly, run ONE tick so the queue advances now.

    Without this the program only moves when the 4-hourly cron fires, so every
    state ended with 0-4h of dead time (~2h average, ~2 days across a 23-state
    queue). The publishing stage cannot advance the program itself: it exits,
    leaving the rc file as a note, and reading that note is a separate job.
    This hands the baton back instead of dropping it.

    Deliberately narrow, because this runs INSIDE a detached stage process and
    a mistake here launches states nobody asked for:
      * only on rc == 0. A failure must stay parked for the retry/attempt
        logic in tick() -- never advance past a broken state.
      * only for a `finish` stage. A finished harvest already triggers the
        next stage of the SAME state via the normal tick, and hooking it would
        mean two writers to the program file during the longest stage.
      * `check=False`, 5-minute cap, all exceptions swallowed. The stage's own
        exit code is the contract with tick(); a failed hand-off must never
        change it. Worst case we fall back to the cron, which is exactly
        today's behaviour.
      * tick() itself re-reads state from disk and its own guards (hold,
        stage_active, finish_attempts) decide what happens -- this only
        supplies the invocation, never the decision.
    """
    if rc != 0 or not rc_file.name.endswith("-finish.rc"):
        return
    try:
        subprocess.run([PY, str(Path(__file__).resolve())], cwd=ROOT,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       stdin=subprocess.DEVNULL, timeout=300, check=False)
    except Exception:
        pass


def read_rc(rc_file: Path):
    try:
        return int(rc_file.read_text(encoding="utf-8").strip())
    except Exception:
        return None


def counts(state: str) -> str:
    try:
        st = json.loads((DATA / f"{state}-status.json").read_text(encoding="utf-8"))
    except Exception:
        return "no status"
    from collections import Counter
    c = Counter(v.get("status") for v in st.values())
    return f"{len(st)} hospitals: " + ", ".join(f"{k} {v}" for k, v in c.most_common())


def regions_count(state: str):
    try:
        return json.load(open(DATA / "regions.json", encoding="utf-8")).get(state, {}).get("hospitals")
    except Exception:
        return None


def stage_tail(state: str, n: int = 3) -> str:
    p = LOGS / f"{state}-stages.log"
    if not p.exists():
        return ""
    lines = p.read_text(encoding="utf-8", errors="replace").splitlines()[-n:]
    return "\n".join("    " + ln for ln in lines)


# --------------------------------------------------------------------------
REFRESH_DAYS = 90   # >= merge's RECONFIRM_DAYS (45), which is a floor on row
                    # age, not an expiring window: an older row still qualifies
                    # for a reconfirm. Sized to the realistic full-cycle time
                    # across ~51 regions at one state per tick, so the stale
                    # backlog stops growing faster than it is worked off.


def refresh_due() -> list[tuple[str, str]]:
    """Published regions whose data is REFRESH_DAYS+ old, oldest first."""
    try:
        regions = json.loads((DATA / "regions.json").read_text(encoding="utf-8"))
    except Exception:
        return []
    due = []
    for code, m in regions.items():
        upd = m.get("updated")
        if not upd:
            continue
        try:
            age = (datetime.now() - datetime.fromisoformat(upd[:10])).days
        except ValueError:
            continue
        if age >= REFRESH_DAYS and (DATA / f"{code}-hospitals.json").exists():
            due.append((code, upd))
    return sorted(due, key=lambda x: x[1])


def start_next(st: dict, out: list[str]) -> None:
    st["finish_attempts"] = 0
    st["reharvested"] = False
    st["never_reharvested"] = False
    st.pop("never_ids_regen", None)
    st.pop("quota_wall_since", None)

    # HOLD: stop launching NEW states while leaving the current one free to
    # finish and publish. Set by `--hold <why>`, cleared by `--resume`.
    #
    # Why this exists: the gap between one state publishing and the next
    # launching is the ONLY safe window for maintenance that touches shared
    # files — hints.py edits, --only re-harvests of already-published states,
    # build_data.py parser changes. Two harvests on different states still
    # share data/host-cooldowns.json and the HTTP file-cache with NO locking,
    # and a clobbered cache entry yields zero-row shards that look like a
    # successful pass. That window is minutes wide and a tick closes it
    # automatically, so it cannot be held open by intending to be quick —
    # MN's 43-minute post-finish gap was lost exactly that way, leaving 14
    # recoverable hospitals waiting on SC.
    if st.get("hold"):
        st["current"] = None
        st["phase"] = "held"
        out.append(f"program HELD — not starting a new state ({st['hold']}). "
                   f"{len(st['queue'])} queued. Clear with: "
                   f"next_state.py --resume")
        return

    # Breadth-first by the user's standing choice: EVERY state gets first-pass
    # coverage and goes live before any published region is re-harvested. A
    # refresh costs about as much as a first pass (the 90d threshold is past
    # build_data's 30d --max-age, so no hospital hits the skip branch; the
    # saving is 304s avoiding download+parse, not round-trips), so letting one
    # jump the queue directly delays a state that has no coverage at all.
    # Refreshes therefore run only once the queue is drained.
    if st["queue"]:
        st["mode"] = "first"
        state = st["queue"].pop(0)
        st["current"] = state
        out.append(f"{state.upper()}: registry + geocode")
        r = subprocess.run([PY, RUN_STATE, state, "registry"], cwd=ROOT,
                           capture_output=True, text=True)
        if r.returncode != 0:
            st["failed"][state] = f"registry rc={r.returncode}"
            out.append(f"{state.upper()}: registry FAILED (rc={r.returncode}) — skipping")
            out.append(stage_tail(state))
            start_next(st, out)
            return
        out.append(stage_tail(state, 2))
        launch_detached([RUN_STATE, state, "prices", "--workers", str(HARVEST_WORKERS)],
                        LOGS / f"{state}-prices-driver.out", LOGS / f"{state}-prices.rc")
        st["phase"] = "harvest"
        st["phase_since"] = now()
        out.append(f"{state.upper()}: harvest launched (background)")
        return

    # Queue drained: maintenance phase. Trend history only grows on re-harvest
    # (the GitHub Actions update-data schedule never fires), so this is the
    # only refresh cadence.
    due = refresh_due()
    if due:
        state, upd = due[0]
        st["current"] = state
        st["mode"] = "refresh"
        out.append(f"{state.upper()}: refresh (last data {upd}) — registry + incremental harvest")
        subprocess.run([PY, RUN_STATE, state, "registry"], cwd=ROOT, capture_output=True, text=True)
        launch_detached([RUN_STATE, state, "prices", "--workers", str(HARVEST_WORKERS)],
                        LOGS / f"{state}-prices-driver.out", LOGS / f"{state}-prices.rc")
        st["phase"] = "harvest"
        st["phase_since"] = now()
        return

    st["mode"] = "first"
    st["current"] = None
    st["phase"] = "complete"
    out.append("program complete — queue empty (refresh cycle continues)")


def tick(st: dict) -> list[str]:
    out: list[str] = []
    state = st.get("current")
    phase = st.get("phase")
    st.setdefault("refreshed", {})
    st.setdefault("mode", "first")
    if not state:
        # Either queue has states, or a refresh is due — start the next.
        if st.get("queue") or refresh_due():
            start_next(st, out)
        return out

    if phase in ("harvest", "reharvest"):
        if stage_active(state, "prices"):
            return out
        out.append(f"{state.upper()}: harvest finished — {counts(state)}")
        args = [RUN_STATE, state, "finish"]
        # Only the rc==3 coherence gap is legitimately ignorable (a file with no
        # standard codes can never produce a catalogue). An rc==5 re-harvest must
        # be re-checked honestly: --ignore-coherence there would suppress the
        # never-attempted guard and publish a state with unharvested hospitals.
        if phase == "reharvest" and st.get("reharvested"):
            args.append("--ignore-coherence")
        launch_detached(args, LOGS / f"{state}-finish-driver.out", LOGS / f"{state}-finish.rc")
        st["phase"] = "finish"
        st["phase_since"] = now()
        st["finish_attempts"] = st.get("finish_attempts", 0) + 1
        out.append(f"{state.upper()}: finish launched (merge/validate/commit/publish)")
        return out

    if phase == "finish":
        if stage_active(state, "finish"):
            return out
        rc = read_rc(LOGS / f"{state}-finish.rc")
        if rc == 0:
            entry = {"hospitals": regions_count(state), "counts": counts(state), "at": now()}
            if st.get("mode") == "refresh":
                st.setdefault("refreshed", {})[state] = entry
                out.append(f"{state.upper()}: REFRESHED — {regions_count(state)} hospitals live")
            else:
                st["done"][state] = entry
                out.append(f"{state.upper()}: PUBLISHED — {regions_count(state)} hospitals live")
            out.append(stage_tail(state, 2))
            start_next(st, out)
            return out
        if rc == 3 and not st.get("reharvested"):
            ids = (LOGS / f"{state}-reharvest-ids.txt").read_text(encoding="utf-8").strip()
            st["reharvested"] = True
            # --refresh-all is essential: the gap is "ok but no catalogue", and a
            # catalogue is only written when the price file is actually fetched
            # and parsed. Without forcing a re-fetch these hospitals come back
            # "unchanged since last run", the fetch (and catalogue write) is
            # skipped, and the gap never closes. Bypass the not-modified cache.
            launch_detached([RUN_STATE, state, "prices", "--only", ids, "--refresh-all"],
                            LOGS / f"{state}-prices-driver.out", LOGS / f"{state}-prices.rc")
            st["phase"] = "reharvest"
            st["phase_since"] = now()
            out.append(f"{state.upper()}: coherence gap — re-harvesting {ids.count(',') + 1} hospitals (forced re-fetch)")
            return out
        if rc == 4:
            st["failed"][state] = "zero ok hospitals"
            out.append(f"{state.upper()}: no usable price files at all — moving on")
            start_next(st, out)
            return out
        if rc == 5 and not st.get("never_reharvested"):
            # Registry hospitals with no status entry at all: a harvest that died
            # partway. Retrying the identical finish can never clear this (the
            # guard is deterministic), so harvest the missing ids before trying
            # again. No --refresh-all here, unlike the rc==3 path: these were
            # never fetched, so there is no not-modified cache entry to bypass.
            ids_path = LOGS / f"{state}-never-ids.txt"
            ids = ids_path.read_text(encoding="utf-8").strip() if ids_path.exists() else ""
            if ids:
                st["never_reharvested"] = True
                launch_detached([RUN_STATE, state, "prices", "--only", ids],
                                LOGS / f"{state}-prices-driver.out", LOGS / f"{state}-prices.rc")
                st["phase"] = "reharvest"
                st["phase_since"] = now()
                out.append(f"{state.upper()}: {ids.count(',') + 1} hospitals never attempted "
                           f"— harvesting them before publish")
                return out
            # No ids file (gitignored scratch gets pruned, so an rc=5 from an
            # earlier session loses it). The guard regenerates it on the next
            # finish, so give that ONE tick without spending an attempt —
            # otherwise the generic retry re-runs an identical command against
            # a deterministic guard and dead-ends a recoverable state.
            # Bounded by a one-shot flag: if the file is still missing after
            # that, something else is wrong and the normal attempt budget
            # applies rather than looping forever.
            if not st.get("never_ids_regen"):
                st["never_ids_regen"] = True
                st["finish_attempts"] = max(0, st.get("finish_attempts", 1) - 1)
                launch_detached([RUN_STATE, state, "finish"],
                                LOGS / f"{state}-finish-driver.out", LOGS / f"{state}-finish.rc")
                st["phase_since"] = now()
                out.append(f"{state.upper()}: rc=5 with no ids file — re-running finish "
                           f"to regenerate it (no attempt consumed)")
                return out
        if rc == 7:
            # Quota wall, not a failure. The primary per-user GitHub limit
            # resets hourly, so the publisher's minute-scale in-script retries
            # cannot clear it. Retry on a later tick WITHOUT consuming a finish
            # attempt — otherwise three throttled publishes mark a fully
            # harvested, merged, validated and pushed region `failed` for a
            # quota that clears on its own (FL, 1440/1662 assets uploaded).
            # The manifest is left unwritten, so the re-run resumes.
            waited = 0
            since = st.get("quota_wall_since")
            if since:
                try:
                    waited = (datetime.now() - datetime.fromisoformat(since)).total_seconds() / 60
                except ValueError:
                    waited = 0
            else:
                st["quota_wall_since"] = now()
            st["finish_attempts"] = max(0, st.get("finish_attempts", 1) - 1)
            if waited < 60:
                out.append(f"{state.upper()}: publish hit the GitHub quota wall — "
                           f"waiting for the hourly reset ({waited:.0f} min so far), "
                           f"no attempt consumed")
                return out
            st.pop("quota_wall_since", None)
            launch_detached([RUN_STATE, state, "finish"]
                            + (["--ignore-coherence"] if st.get("reharvested") else []),
                            LOGS / f"{state}-finish-driver.out", LOGS / f"{state}-finish.rc")
            st["phase_since"] = now()
            out.append(f"{state.upper()}: quota window reset — resuming publish "
                       f"(resumes from manifest)")
            return out
        if st.get("finish_attempts", 0) >= MAX_FINISH_ATTEMPTS:
            st["failed"][state] = f"finish rc={rc} after {MAX_FINISH_ATTEMPTS} attempts"
            out.append(f"{state.upper()}: finish FAILED (rc={rc}) {MAX_FINISH_ATTEMPTS}x — "
                       f"needs a look; moving on")
            out.append(stage_tail(state, 3))
            start_next(st, out)
            return out
        # retry (publish throttle, Pages lag...)
        launch_detached([RUN_STATE, state, "finish"] + (["--ignore-coherence"] if st.get("reharvested") else []),
                        LOGS / f"{state}-finish-driver.out", LOGS / f"{state}-finish.rc")
        st["finish_attempts"] += 1
        st["phase_since"] = now()
        out.append(f"{state.upper()}: finish rc={rc}; retry {st['finish_attempts']}/{MAX_FINISH_ATTEMPTS}")
        out.append(stage_tail(state, 2))
        return out
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--show", action="store_true")
    ap.add_argument("--init", metavar="STATE", help="reset the program with STATE in flight (phase harvest)")
    ap.add_argument("--hold", metavar="WHY",
                    help="finish the current state, then stop before starting "
                         "the next (keeps the post-publish maintenance window "
                         "open for hints/re-harvests/parser edits)")
    ap.add_argument("--resume", action="store_true",
                    help="clear a --hold and let the program start states again")
    ap.add_argument("--_wrap", metavar="RCFILE")
    ap.add_argument("rest", nargs="*")
    a = ap.parse_args()
    if a._wrap:
        return wrap(a._wrap, a.rest)
    if a.init:
        st = {"queue": [s for s in DEFAULT_QUEUE if s != a.init], "current": a.init,
              "phase": "harvest", "phase_since": now(), "finish_attempts": 0,
              "reharvested": False, "mode": "first", "done": {}, "refreshed": {},
              "failed": {}, "started": now()}
        save_state(st)
        print(json.dumps(st, indent=1))
        return 0
    st = load_state()
    if not st:
        print("no program state — run --init <state>")
        return 1
    if a.show:
        print(json.dumps(st, indent=1))
        if st.get("hold"):
            print(f"\n*** HELD: {st['hold']} — no new state will start. "
                  f"Clear with --resume ***")
        if st.get("current"):
            print(f"\n{st['current']}: {counts(st['current'])}")
            print(stage_tail(st["current"], 4))
        return 0
    if a.hold:
        st["hold"] = a.hold
        save_state(st)
        cur = st.get("current")
        print(f"HELD: {a.hold}")
        print(f"  {cur or 'nothing'} in flight; it will finish and publish normally.")
        print(f"  No new state starts until: next_state.py --resume")
        print(f"  {len(st['queue'])} states queued.")
        return 0
    if a.resume:
        why = st.pop("hold", None)
        if st.get("phase") == "held":
            # 'held' is not a phase tick() knows how to advance from; put the
            # program back where start_next() can pick the next state.
            st["phase"] = "complete"
            st["current"] = None
        save_state(st)
        print(f"resumed (was held: {why})" if why else "not held; nothing to clear")
        return 0
    lines = tick(st)
    save_state(st)
    if lines:
        done, left = len(st["done"]), len(st["queue"])
        # "by this program" is load-bearing: CA and FL were published by hand
        # before the program existed, so done/ holds 49 of the 51 live regions.
        # State the live total too, or the smaller number reads as two missing
        # states. san-diego is a metro sub-region, not a state in the rotation.
        try:
            regions = json.loads((DATA / "regions.json").read_text(encoding="utf-8"))
            live = len([c for c in regions if c != "san-diego"])
        except Exception:
            live = None
        print("\n".join(lines))
        scope = f"{done} of {live} live regions" if live else str(done)
        print(f"[program] {scope} published by this program, {left} queued, "
              f"{len(st.get('refreshed', {}))} refreshed, {len(st['failed'])} flagged")
    return 0


if __name__ == "__main__":
    sys.exit(main())
