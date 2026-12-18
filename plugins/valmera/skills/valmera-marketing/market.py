#!/usr/bin/env python3
"""valmera-marketing: one command, one finished marketing film for editors.

    python3 market.py                      the run finds the editor's pain or technique by itself
    python3 market.py captions that pop    a few words: the film is about them
    python3 market.py --out <folder> ...   deliver somewhere else (default: /Users/masaoodi/Documents/Valmera/Marketing Films)

That is the whole input. The run (proof.py on the workflow shell) does everything else and can be started again with the
same words to continue where it stopped:

  ideas     the editor's pain or technique, found from what editors answered to (the marketing references) and the clips
            the owner works from; the clip, its seconds and the sentence to type
  script    REAL output first: the clip is uploaded to a local stack of the product (the Gauntlet's runner; never a
            customer's project), the sentence typed, the export downloaded; a vision model checks the export against the
            sentence and a sentence whose result is not visible is never shown; then the narration, every claim audited
            against the recording's receipts
  supply    the narrator (Phonon Easton), real footage per line, the before and the after cut in with their own sound
  score     the story reel builder at a pace set from this film's own narration against the references' medians; every
            picture checked against the exact words it sits under (gpt-6-sol, low), a misfit dropped and the cut rebuilt
  render    Valmera's engine, the shell's brand finish and the music it chooses (film.mp4) and the film without it
  deliver   once, complete: <out>/<date>-wf2-<style>-<title>-<id>/ with film.mp4, film_clean.mp4, film.json (receipts,
            credits, measures) and SOURCES.md. The run's work folder, the recording and its stack are deleted.

Never publishes. Model calls use the Mac's local Codex subscription proxy. Exit 0 delivered, 2 stopped (run the same
command again), 1 failed. The last line of stdout is one JSON object.
"""
import datetime as dt
import json
import os
import subprocess
import sys
import time

V = "/Users/masaoodi/Documents/Valmera"
VV = f"{V}/.valmera"
PY = f"{VV}/venv-worker/bin/python"
if os.path.exists(PY) and os.path.realpath(sys.executable) != os.path.realpath(PY) and not os.environ.get("MARKET_NO_REEXEC"):
    os.execv(PY, [PY, os.path.realpath(__file__)] + sys.argv[1:])

HERE = os.path.dirname(os.path.realpath(__file__))      # through the Claude Code link (codex/) too
CODEX_PROXY = f"{VV}/tools/codex-proxy"
OUT_ROOT = os.environ.get("MARKET_OUT_ROOT", f"{V}/Marketing Films")
STATE_ROOT = os.environ.get("MARKET_STATE_ROOT", f"{VV}/workflow/marketing")     # its own work root: a start sweeps only its own runs
SHARED = f"{VV}/workflow"
TRIES = 3


def jload(p, default=None):
    try:
        with open(p) as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def alive(pid):
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ValueError, TypeError):
        return False


def engines_worker():
    """The worker with this week's engines: the checkout beside this plugin when it has them, else the synced main
    checkout (the installed copy under hustler-server sits beside an older worker; the Codex cache has none)."""
    d = HERE
    for _ in range(6):
        d = os.path.dirname(d)
        w = os.path.join(d, "worker")
        if all(os.path.exists(os.path.join(w, n)) for n in ("broll_source.py", "scene/run.py", "footage/run.py", "music_film.py")):
            return w
    return f"{V}/worktrees/skill-main/worker"


def environment():
    """Use the existing local subscription wrapper for every workflow subprocess."""
    env = dict(os.environ)
    base = f"http://127.0.0.1:{env.get('CODEX_PROXY_PORT') or '8788'}/v1"
    if (env.get("CODEX_PROXY_LOCAL"), env.get("OPENAI_BASE_URL"), env.get("OPENAI_API_KEY")) != (
        "1", base, "local-codex-only"
    ):
        wrapper = f"{CODEX_PROXY}/run.sh"
        if not os.path.isfile(wrapper):
            raise SystemExit(json.dumps(dict(failed=f"Local Codex proxy wrapper missing: {wrapper}")))
        # Restart so the wrapper's Python startup hook also covers modules imported by the launcher.
        os.execv("/bin/zsh", ["/bin/zsh", wrapper, sys.executable, os.path.join(HERE, "market.py"), *sys.argv[1:]])
    w = engines_worker()
    env.setdefault("VALMERA_WORKER", w)
    env.setdefault("VALMERA_SCENE_WORKER", env["VALMERA_WORKER"])
    env.pop("ANTHROPIC_API_KEY", None)
    env.pop("ANTHROPIC_TRIAL_KEY", None)
    env.pop("CODEX_API_KEY", None)
    env.update(WRITER_PROVIDER="openai", SHELL_LLM="openai", SHELL_STATE_ROOT=STATE_ROOT, PYTHONDONTWRITEBYTECODE="1", WF2_ENGINE="proof")
    return env


def prepare_state():
    """The stories' own state root: the ledger starts with the workflow's delivered stories (never told twice, the last
    three styles rested), and the licensed music cache is the shared one."""
    os.makedirs(os.path.join(STATE_ROOT, "work"), exist_ok=True)
    led = os.path.join(STATE_ROOT, "ledger.json")
    if not os.path.exists(led):
        with open(led, "w") as f:
            json.dump({"wf2": []}, f, ensure_ascii=False, indent=1)
    mc, smc = os.path.join(STATE_ROOT, "music_cache"), os.path.join(SHARED, "music_cache")
    if not os.path.lexists(mc) and os.path.isdir(smc):
        os.symlink(smc, mc)


def stopped_run(topic):
    """A stopped run of the same words (none: a new run)."""
    work = os.path.join(STATE_ROOT, "work")
    best = None
    for n in sorted(os.listdir(work)) if os.path.isdir(work) else []:
        st = jload(os.path.join(work, n, "run.json"), {}) or {}
        if st.get("workflow") != "wf2" or alive(st.get("pid")):
            continue
        if (st.get("args") or {}).get("line") == (topic or None) and (st.get("args") or {}).get("one_command"):
            best = n
    return best


def last_json(text):
    for line in reversed((text or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                return json.loads(line)
            except ValueError:
                continue
    return {}


def start_proxy(env):
    service = subprocess.run(
        [PY, f"{CODEX_PROXY}/service.py", "start"], env=env, capture_output=True, text=True,
    )
    if service.returncode or not last_json(service.stdout).get("ok"):
        raise SystemExit(json.dumps(dict(failed="Local Codex subscription proxy could not start", detail=service.stderr.strip())))


def sources_md(folder):
    """SOURCES.md beside the film: every fact's page, every clip and photograph with its source and licence, the music."""
    rec = jload(os.path.join(folder, "film.json"), {}) or {}
    sc = (rec.get("script") or {}).get("script") or {}
    from wf4_sources import story_sidecar
    script = rec.get("script") or {}
    arc = story_sidecar(folder, script, script.get("receipts") or
                        ((rec.get("checks") or {}).get("marketing") or {}).get("receipts"))
    st = (rec.get("checks") or {}).get("stories") or {}
    out = [f"# {sc.get('title') or rec.get('idea')}", "", f"Style: {(rec.get('style') or {}).get('name')}. Delivered {rec.get('delivered')}.", ""]
    if arc:                         # the film's opening, turn and payoff, from its saved script and recording (STORY.md)
        out += ["## Story", "", *arc, ""]
    rc = ((rec.get("checks") or {}).get("marketing") or {}).get("receipts") or (script.get("receipts") or {})
    if not rc.get("pictures") and os.path.isfile(str(script.get("record") or "")):
        # the receipts were written before the export's edit list was restored: the pictures are read again now
        try:
            sys.path.insert(0, HERE)
            import proof as _P
            srec = jload(script["record"], {}) or {}
            ex = next((e for e in srec.get("exports") or [] if e.get("tag") == "final"), (srec.get("exports") or [None])[-1])
            rc = dict(rc, pictures=_P.export_pictures(srec, ex))
        except Exception:  # noqa: BLE001 - SOURCES keeps what the receipts hold
            pass
    sys.path.insert(0, HERE)
    import source_supply as SUP
    out += ["## Source recording (the clip every before and after is cut from)", "",
            SUP.source_line(rc.get("source_credit") or SUP.source_credit(rc.get("source"))), ""]
    out += ["## Facts (each quote fetched and found on its page)", ""]
    for f in sc.get("facts") or []:
        out.append(f"- {f.get('claim')} - \"{f.get('quote')}\" - {f.get('url')}")
    out += ["", "## Pictures and footage (paste into the post's caption when publishing)", ""]
    seen = set()
    for c in st.get("credits") or []:
        k = (c.get("page"), tuple(c.get("time_range") or []))
        if k in seen:
            continue
        seen.add(k)
        tr = f" {c['time_range'][0]:.1f}-{c['time_range'][1]:.1f} s" if c.get("time_range") else ""
        out.append(f"- {c.get('title') or c.get('name')} ({c.get('credit') or ''}; {c.get('licence') or ''}){tr}: {c.get('page')}")
    for p in rc.get("pictures") or []:           # what the product placed in the export, with the credit it kept
        at = f" at {float(p['start']):.1f} s" if isinstance(p.get("start"), (int, float)) else ""
        out.append(f"- {p.get('what') or p.get('asset')} ({p.get('credit') or p.get('provider') or 'credit not recorded'}; "
                   f"{p.get('licence') or 'licence not recorded'}), in Valmera's export{at}: {p.get('page') or p.get('asset')}")
    if not (st.get("credits") or rc.get("pictures")):
        out.append("- Every picture is the source recording above, Valmera's own Studio and valmera.io.")
    if rc:
        out += ["", "## The recording (what Valmera really did)", "",
                f"- Typed into the Studio, {rc.get('phase')}: \"{rc.get('typed')}\"",
                *[f"- Then typed in the same session, {f.get('phase')}: \"{f.get('typed')}\"" for f in rc.get("follow_ups") or []],
                *[f"- Export {e.get('tag')}: sha256 {e.get('sha256')} (edit v{e.get('edl_version')})" for e in rc.get("exports") or []],
                f"- Upload: {(rc.get('upload') or {}).get('seconds')} s, {(rc.get('upload') or {}).get('w')}x{(rc.get('upload') or {}).get('h')}, sha256 {(rc.get('upload') or {}).get('sha256')}",
                f"- Export: {(rc.get('export') or {}).get('seconds')} s, {(rc.get('export') or {}).get('w')}x{(rc.get('export') or {}).get('h')}, sha256 {(rc.get('export') or {}).get('sha256')}",
                f"- Product: {json.dumps(rc.get('product'))}; source clip {json.dumps(rc.get('source'))}"]
    mu = rec.get("music") or {}
    if mu:
        out += ["", "## Music", "", f"- {mu.get('credit') or mu.get('title') or json.dumps(mu)[:300]}"]
    with open(os.path.join(folder, "SOURCES.md"), "w") as f:
        f.write("\n".join(out) + "\n")


def main():
    sys.path.insert(0, os.path.join(os.path.dirname(HERE), "_shell"))
    import delivered as DL
    # --out <folder> | --test-out <folder> (either form, anywhere) and the topic's words; any other flag is refused. A test
    # run is never a delivery, never in the ledger and never in a delivery folder
    cli = DL.driver_cli(sys.argv[1:], "market.py", OUT_ROOT)
    out_root, test, topic = cli["out_root"], cli["test"], cli["topic"]
    env = environment()
    start_proxy(env)
    if not test:                                     # the shell started here leaves the delivered ledger to this driver
        env[DL.DRIVER_ENV] = DL.driver_token("wf2")
    prepare_state()
    rid = stopped_run(topic)
    if rid:
        return single(cli, env, rid)
    from batch_films import run_driver
    os.environ.update(env)
    return run_driver("wf2", STATE_ROOT, topic, out_root, sources_md)


def single(cli, env, rid):
    """Complete a one-film run checkpointed by the previous driver."""
    import delivered as DL
    out_root, test, topic = cli["out_root"], cli["test"], cli["topic"]
    os.makedirs(out_root, exist_ok=True)
    run_py = [PY, os.path.join(HERE, "run.py"), "run"]
    outbox = os.path.join(STATE_ROOT, "outbox")         # the shell delivers here; the folder moves to out_root whole, once
    os.makedirs(outbox, exist_ok=True)
    t0 = time.time()
    log = os.path.join(STATE_ROOT, f"market-{dt.datetime.now():%Y%m%d-%H%M%S}.log")
    res, last_err = {}, None
    for attempt in range(TRIES + 1):
        cmd = run_py + (["--resume", rid, "--out", outbox] if rid else
                        ["--out", outbox, "--args", json.dumps(dict(line=topic, look=False, one_command=True, delivered_ledger="off" if test else "driver"), ensure_ascii=False)])
        with open(log, "a") as lf:
            r = subprocess.run(cmd, cwd=HERE, env=env, stdout=subprocess.PIPE, stderr=lf, text=True)
            lf.write(r.stdout)
        res = last_json(r.stdout)
        if r.returncode == 0 and res.get("delivered"):
            break
        if r.returncode == 2 and res.get("run_id"):
            rid = res["run_id"]
            err = (res.get("stopped") or {}).get("error")
            print(f"stopped in {(res.get('stopped') or {}).get('stage')}: {str(err)[:200]}; continuing", file=sys.stderr, flush=True)
            if err == last_err and attempt >= 1:
                break                      # the same stop twice: report it, the same command continues later
            last_err = err
            time.sleep(20)
            continue
        rid = rid or stopped_run(topic)            # killed without a word (a signal, a closed laptop): the same words continue it
        break
    if res.get("delivered"):
        staged = res["delivered"]
        try:
            sources_md(staged)
        except Exception as e:  # noqa: BLE001 - the film is delivered; its sources are in film.json
            print(f"SOURCES.md not written: {e!r}", file=sys.stderr)
        folder = os.path.join(out_root, os.path.basename(staged))
        if os.path.exists(folder):
            raise SystemExit(json.dumps(dict(failed=f"{folder} exists: a folder is delivered once", staged=staged)))
        # complete, in one step: nothing is added after this. The shared delivered ledger records it in the same lock
        try:
            if test:
                os.rename(staged, folder)
            else:
                DL.deliver_once(DL.row_from_film(staged, "wf2", folder=folder), commit=lambda: os.rename(staged, folder))
        except DL.AlreadyDelivered as e:
            raise SystemExit(json.dumps(dict(refused=f"already delivered: {e}", delivered=e.row.get("folder"), staged=staged)))
        rec = jload(os.path.join(folder, "film.json"), {}) or {}
        st = (rec.get("checks") or {}).get("stories") or {}
        mk = (rec.get("checks") or {}).get("marketing") or {}
        os.remove(log) if os.path.exists(log) else None
        print(json.dumps(dict(delivered=folder, title=(rec.get("script") or {}).get("title"), style=(rec.get("style") or {}).get("id"),
                              topic=topic, seconds=round(time.time() - t0), spend_usd=rec.get("spend_usd"), checks_ok=res.get("checks_ok"),
                              measured=st.get("measured"), pictures_fit=mk.get("pictures_fit"), typed=(mk.get("receipts") or {}).get("typed"), follow_ups=[f.get("typed") for f in (mk.get("receipts") or {}).get("follow_ups") or []], music=bool(rec.get("music")), work_empty=res.get("work_empty"),
                              files=sorted(os.listdir(folder))), ensure_ascii=False))
        return 0
    st = (jload(os.path.join(STATE_ROOT, "work", rid, "run.json"), {}) or {}) if rid else {}
    print(json.dumps(dict(stopped=res.get("stopped") or st.get("stopped") or dict(stage=next((s for s in ("ideas", "script", "supply", "score", "render", "check", "deliver")
                                                                                         if s not in (st.get("done") or [])), None), error="the run was interrupted"),
                          run_id=rid, topic=topic, log=log,
                          again="python3 market.py " + (topic or "")), ensure_ascii=False))
    return 2 if rid else 1


if __name__ == "__main__":
    sys.exit(main())
