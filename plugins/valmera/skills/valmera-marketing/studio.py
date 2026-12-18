#!/usr/bin/env python3
"""The studio recorder: what the product really did with one clip and one sentence, kept with receipts.

A marketing film may show an edit only if the product made it. This drives the product itself, the
way a person does, and keeps what came back:

    python studio.py record --spec spec.json [--run studio-1113a] [--parallel 2]
    python studio.py collect --run studio-1113a          # again, after a stop
    python studio.py ledger                               # every recording, as facts

spec.json:
    {"settings": {"be": "main", "fe": "main", "spend_cap_usd": 3.0},
     "sessions": [{"sid": "why-not-me-punchy", "source": "<file the owner already works from>",
                   "t0": 7916.7, "t1": 7944.2, "plan": "plus_2026",
                   "asks": [{"text": "Make it punchy.", "phase": "before_first_result"},
                            {"text": "Open on his last line.", "phase": "after_result", "export_before": true}]}]}
    An ask may carry "shorts": {"plan_s": 1800, "edit_s": 4200, "final_s": 2400}: the Shorts board it makes is carried to
    finished films (Edit on every card, every reel exported and downloaded to shorts/). "view": "phone" on a session
    photographs the Studio as a phone shows it (ui/).
    Follow-ups in the same session: a session with "follow_ups": {"dir": <folder>, "wait_s": 1800} hands each result to
    the caller before the next request (Recording.turn: exports/ask<i>.mp4 kept, <dir>/turn_<i>.json written) and waits
    for <dir>/answer_<i>.json: {"text": ...} is typed next, into an ask marked {"live": true, "phase": "after_result"}
    (its words are written from the check of the result before it), {"stop": true} ends the session on that result.
    The record keeps every typed ask (its phase, follow_up, written_from) and every export with its sha256.

What happens, per session, on a local stack of the product at that commit (the Gauntlet's runner:
its own database, storage and worker; nothing of production is written, no customer is involved):
a new synthetic account signs in, uploads the clip through the file picker, types each sentence
into the composer, waits for each result, presses Export, and downloads the MP4. `export_before`
presses Export before the sentence too, so a film can show the same project before and after it.

Kept under .tmp/valmera-studio/records/<sid>/: `upload.mp4` (the clip as uploaded), `exports/` (each
MP4 as the browser downloaded it), `edl/v<N>.json` (every version of the project's edit), `journey.json`
(every step, reply and timing), and `record.json`: the facts a film may show, each with its file and
sha256. Nothing here publishes, and nothing reads what a customer wrote.
"""
import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time

V = "/Users/masaoodi/Documents/Valmera"
G = f"{V}/.valmera/week-1106/gauntlet"
ROOT = os.environ.get("VALMERA_STUDIO") or f"{V}/.tmp/valmera-studio"
CORPUS, RECORDS = os.path.join(ROOT, "corpus"), os.path.join(ROOT, "records")
BIN = f"{V}/audit/subscriber-reliability-20260908/bin-arm"
FF, FP = os.environ.get("SHELL_FFMPEG", BIN + "/ffmpeg"), os.environ.get("SHELL_FFPROBE", BIN + "/ffprobe")
PY = f"{V}/.valmera/venv-worker/bin/python"
HEAVY = f"{V}/.valmera/week-1106/heavy.sh"


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def probe(path):
    r = subprocess.run([FP, "-v", "error", "-select_streams", "v:0", "-show_entries",
                        "stream=width,height,avg_frame_rate:format=duration", "-of", "json", path],
                       capture_output=True, text=True, check=True)
    d = json.loads(r.stdout)
    s = d["streams"][0]
    n, den = (s.get("avg_frame_rate") or "30/1").split("/")
    return dict(w=int(s["width"]), h=int(s["height"]), fps=round(float(n) / float(den or 1), 3), dur=round(float(d["format"]["duration"]), 3))


# ----------------------------------------------------------------- the session a person would have

def write_session(row):
    """One recording as the runner reads it: a clip and the sentences, in order."""
    sid = row["sid"]
    d = os.path.join(CORPUS, sid)
    media = os.path.join(d, "media", "1")
    os.makedirs(media, exist_ok=True)
    name = row.get("filename") or f"{sid}.mp4"
    clip = os.path.join(media, name)
    if not os.path.exists(clip):
        # the clip as an editor would have it: the source's own seconds, re-wrapped as H.264 so a browser can pick it
        subprocess.run([FF, "-v", "error", "-y", "-ss", f"{row['t0']:.3f}", "-i", row["source"], "-t", f"{row['t1'] - row['t0']:.3f}",
                        "-map", "0:v:0", "-map", "0:a:0", "-c:v", "libx264", "-preset", "slow", "-crf", "14", "-pix_fmt", "yuv420p",
                        "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", clip + ".part.mp4"], check=True)
        os.replace(clip + ".part.mp4", clip)
    p = probe(clip)
    steps = [dict(type="upload", asset_ids=[1], first=True)]
    for a in row["asks"]:
        # a live ask's words are not known yet: they are written in the session, from the check of the result before it
        steps.append(dict(type="prompt", text=a.get("text"), typed_phase=a.get("phase", "after_result"), export_before=bool(a.get("export_before")),
                          shorts=a.get("shorts"), live=bool(a.get("live"))))
    plan = row.get("plan", "plus_2026")
    view = "phone" if row.get("view") == "phone" else "desktop"
    doc = dict(sid=sid, project_id=0, kind="edit", mode="edit", surface="studio",
               account={"class": row.get("class", "plus"), "plan": plan, "device_type": view, "device_browser": "chrome"},
               uploads=[dict(asset_id=1, project_id=0, kind="original", filename=name, bytes=os.path.getsize(clip), duration_s=p["dur"],
                             width=p["w"], height=p["h"], fps=p["fps"])],
               steps=steps, studio=dict(source=row["source"], t0=row["t0"], t1=row["t1"], note=row.get("note"), view=view,
                                        follow_ups=row.get("follow_ups")))
    with open(os.path.join(d, "session.json"), "w") as f:
        json.dump(doc, f, indent=1, ensure_ascii=False)
    return clip


# ----------------------------------------------------------------- the product's own work time, never the queue's
#
# Marketing batch of 9 Dec 2026: the Studio beat printed "23 / 35 / 27 MIN LATER" for 30-s clips and showed "Waiting in
# line to be analyzed". Five recordings shared one local analysis queue, so the time from upload to the first result was
# the queue's (first_result_s 1356-2112 s), not the product's. The recorder now clocks the product's work itself: a job
# clock samples the project's jobs and counts only the seconds in which one of them is running (a queued job does no
# work). The film labels that time; and the Studio is photographed once the product has taken the clip in hand.

RUNNING_STATES = ("running",)

# Marketing batch of 17 Dec 2026: the label still printed "22 MIN LATER". The job clock counted the seconds a job of the
# project ran, but five recordings shared the Mac and its one local stack, so a running job ran at a fifth of its speed:
# a job's running time under contention is a number made by the other sessions, not by the product. The clock now also
# samples the stack's other running jobs and the machine's load; a second in which anything else shared the machine is
# counted as shared. The film prints a time only when nearly every working second was the product's alone.
SHARED_LOAD = 1.0          # the machine's 1-minute load per core above which a second is shared with other work


def host_busy():
    """True when the machine's 1-minute load per core is over SHARED_LOAD (other work shares its cores)."""
    try:
        return os.getloadavg()[0] / float(os.cpu_count() or 1) > SHARED_LOAD
    except (OSError, AttributeError):
        return False


class JobClock:
    """Samples one project's jobs and keeps the spans (seconds on the recording's clock) in which any of them runs, and
    the spans in which it ran while the machine was shared (`others(pid)`: the stack's running jobs of other projects;
    `busy()`: the machine's own load). `jobs(pid)` returns the job rows (each with a `state`); `clock()` is the
    recording's clock."""

    def __init__(self, jobs, clock, every_s=1.0, others=None, busy=None):
        self.jobs, self.clock, self.every_s = jobs, clock, float(every_s)
        self.others, self.busy = others, busy
        self.spans, self._open, self._stop, self._thread = [], None, False, None
        self.shared, self._open_shared = [], None

    def _is_shared(self, pid):
        try:
            if self.others and any((r.get("state") in RUNNING_STATES) for r in self.others(pid) or ()):
                return True
        except Exception:  # noqa: BLE001   unmeasured: counted as shared, so no time is printed on a guess
            return True
        try:
            return bool(self.busy and self.busy())
        except Exception:  # noqa: BLE001
            return True

    def sample(self, pid):
        if not pid:
            return
        t = self.clock()
        try:
            busy = any((r.get("state") in RUNNING_STATES) for r in self.jobs(pid) or ())
        except Exception:  # noqa: BLE001   a missed sample is a gap in the clock, never a failed recording
            return
        shared = busy and self._is_shared(pid)
        if busy and self._open is None:
            self._open = t
        elif not busy and self._open is not None:
            self.spans.append([self._open, t])
            self._open = None
        if shared and self._open_shared is None:
            self._open_shared = t
        elif not shared and self._open_shared is not None:
            self.shared.append([self._open_shared, t])
            self._open_shared = None

    def close(self):
        if self._open is not None:
            self.spans.append([self._open, self.clock()])
            self._open = None
        if self._open_shared is not None:
            self.shared.append([self._open_shared, self.clock()])
            self._open_shared = None
        return self.spans

    def start(self, pid_of):
        import threading

        def loop():
            while not self._stop:
                self.sample(pid_of())
                time.sleep(self.every_s)
        self._thread = threading.Thread(target=loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._stop = True
        if self._thread:
            self._thread.join(timeout=5)
        return self.close()


def work_seconds(spans, lo, hi):
    """Seconds of [lo, hi] in which the product was working (the union of the running spans)."""
    if lo is None or hi is None:
        return None
    total, end = 0.0, float(lo)
    for a, b in sorted((float(a), float(b)) for a, b in spans or ()):
        a, b = max(a, end), min(b, float(hi))
        if b > a:
            total += b - a
            end = b
    return round(total, 1)


def wait_out_queue(jobs, pid, clock, sleep, limit_s, ui_queued=None, ui_limit_s=20.0):
    """Wait until the product has taken the clip in hand: no index job of the project is still queued, and the Studio no
    longer shows its queued screen (`ui_queued()`, the product's own state on the page). Returns the seconds waited.
    The sentence is then typed and photographed on the product working, never on "Waiting in line"."""
    t0 = clock()
    while clock() - t0 < limit_s:
        try:
            queued = any(r.get("type") == "index" and r.get("state") == "queued" for r in jobs(pid) or ())
        except Exception:  # noqa: BLE001
            queued = False
        if not queued:
            break
        sleep(1.0)
    t1 = clock()
    while ui_queued and clock() - t1 < ui_limit_s:
        try:
            if not ui_queued():
                break
        except Exception:  # noqa: BLE001
            break
        sleep(0.5)
    return round(clock() - t0, 1)


# ----------------------------------------------------------------- one browser, one session

def drive(run, sid, browser="chrome"):
    """The Gauntlet's driver with two things a recording needs: an export before a sentence, and every EDL version kept."""
    os.environ["GAUNTLET_CORPUS"] = CORPUS
    sys.path.insert(0, os.path.join(G, "runner"))
    import drive as D

    class Recording(D.Replay):
        def send(self, text):
            """The sentence typed the way a person types it, the real Studio photographed at every word (a film shows the
            product's own screen, never a drawing of it): ui/type_<send>_<k>.png, at the view's device scale, numbered by
            the sentences sent (a count of the files over 100 named a follow-up's photographs type_00 too, over the first's)."""
            p = self.page
            if not os.path.exists(os.path.join(self.out, "shots", "site.png")):
                self.site_shot()
            if self.pid and not getattr(self, "sends", 0):
                # the first sentence is typed on the product working, never on its queue (9 Dec: "Waiting in line")
                waited = wait_out_queue(self.project_jobs, self.pid, D.awake, lambda s: p.wait_for_timeout(int(s * 1000)),
                                        D.TIME_LIMITS["first"],
                                        ui_queued=lambda: p.get_by_text("Waiting in line to be analyzed").count() > 0)
                self.log.doc["queue_waited_s"] = waited
            self.sent_at = getattr(self, "sent_at", []) + [D.awake()]
            ta = p.locator("textarea").first
            ta.click(timeout=15000)
            self.sends = getattr(self, "sends", 0) + 1
            tag = f"type_{self.sends - 1:02d}"
            self.shot(f"{tag}_00")
            words = text.split()
            fields = []
            for k, w in enumerate(words):
                ta.press_sequentially(w + (" " if k < len(words) - 1 else ""), delay=18)
                self.shot(f"{tag}_{k + 1:02d}")
                try:
                    fields.append(ta.evaluate("""e => {
                    const r = e.getBoundingClientRect();
                    return {box:[r.left/innerWidth,r.top/innerHeight,r.right/innerWidth,r.bottom/innerHeight],
                            scroll:e.scrollTop, font:parseFloat(getComputedStyle(e).fontSize)/innerWidth};
                    }"""))
                except Exception:  # The screenshot and submitted sentence still carry the proof.
                    fields.append(None)
            if ta.input_value() != text:          # the composer is the person's: whatever it made of the keys, it sends the sentence
                ta.fill(text)
                self.shot(f"{tag}_{len(words):02d}")
            elif fields and all(fields):
                try:
                    with open(os.path.join(self.out, "shots", f"{tag}_field.json"), "w") as stream:
                        json.dump(dict(text=text, words=fields), stream)
                except OSError:
                    pass  # The recording also supports a shaped word reveal without field metadata.
            p.wait_for_timeout(250)
            if self.view == "phone":
                p.get_by_role("button", name="Send").click(timeout=10000)
            else:
                ta.press("Enter")
            p.wait_for_timeout(700)
            self.shot(f"{tag}_sent")

        def site_shot(self):
            """The website's own front page as this view shows it (the stack serves the same frontend as valmera.io), at
            three times the device scale: a film's call to action shows the site itself (owner, 17 Nov: "something that
            shows the website directly")."""
            try:
                ctx = self.page.context.browser.new_context(**dict(D.VIEWS[self.view], device_scale_factor=3))
                pg = ctx.new_page()
                pg.goto(self.stack.st["fe_url"] + "/", wait_until="networkidle", timeout=60000)
                pg.wait_for_timeout(2500)
                pg.screenshot(path=os.path.join(self.out, "shots", "site.png"))
                ctx.close()
            except Exception as e:  # noqa: BLE001   a recording never fails on its site photograph
                self.log.doc["site_shot_error"] = str(e)[:200]

        def watch(self, tag):
            super().watch(tag)
            self.shot(f"result_{tag}")            # the Studio with its result in the player

        def do_prompt(self, i, step, pending):
            fu = (self.doc.get("studio") or {}).get("follow_ups") or None
            if step.get("live"):
                # a follow-up, typed in this same session after its result was checked (turn): its words came back from
                # the check; with none, the session ends on the result it has
                text, self.next_text = getattr(self, "next_text", None), None
                if not text:
                    return False
                step = dict(step, text=text)
            if step.get("export_before") and self.pid and self.log.doc.get("renders"):
                self.keep_export(f"before_ask_{i}")
            ok = super().do_prompt(i, step, pending)
            if step.get("live"):
                row = (self.log.doc.get("steps") or [{}])[-1]
                if row.get("prompt") == step["text"]:
                    row.update(follow_up=True, written_from=f"ask{getattr(self, 'turn_i', None)}")
                    self.log.save()
            if step.get("shorts") and self.pid:
                try:
                    self.finish_shorts(dict(step["shorts"]) if isinstance(step["shorts"], dict) else {})
                except Exception as e:  # noqa: BLE001   what was kept stays kept; the record says where it stopped
                    self.log.doc.setdefault("shorts", {})["error"] = str(e)[:400]
                    self.log.save()
            if fu and ok and self.pid:
                self.turn(i, step["text"], fu)
            return ok

        def turn(self, i, text, fu):
            """The result of request i, exported and handed to the workflow while this session stays open, the way a
            person watches a result before typing the next message: the export (exports/ask<i>.mp4, with its EDL in
            edl/), the upload and the requests typed so far go to <dir>/turn_<i>.json; the session waits for
            <dir>/answer_<i>.json, {"text": the follow-up to type} or {"stop": true}. With no answer in wait_s the
            session ends on this result."""
            d = fu["dir"]
            os.makedirs(d, exist_ok=True)
            self.next_text, self.final_from, self.turn_i = None, None, i
            if self.log.doc.get("renders"):
                self.keep_export(f"ask{i}")
            row = next((e for e in reversed(self.log.doc.get("exports") or []) if e.get("tag") == f"ask{i}"), None)
            exports = []
            if row and os.path.exists(os.path.join(self.out, row["file"])):
                tdir = os.path.join(d, f"turn_{i}")
                os.makedirs(os.path.join(tdir, "exports"), exist_ok=True)
                os.makedirs(os.path.join(tdir, "edl"), exist_ok=True)
                dst = os.path.join(tdir, "exports", f"ask{i}.mp4")
                shutil.copy2(os.path.join(self.out, row["file"]), dst)
                if row.get("edl_version") is not None:
                    e = self.stack.q("SELECT json FROM edls WHERE project_id=%s AND version=%s", (self.pid, row["edl_version"]), one=True)
                    if e:
                        with open(os.path.join(tdir, "edl", f"v{int(row['edl_version']):03d}.json"), "w") as f:
                            json.dump(e["json"], f, ensure_ascii=False)
                exports.append(dict(tag="final", file=dst, edl_version=row.get("edl_version"), sha256=sha256(dst), **probe(dst)))
            st = self.doc.get("studio") or {}
            clip_dir = os.path.join(CORPUS, self.a.sid, "media", "1")
            clip = os.path.join(clip_dir, sorted(os.listdir(clip_dir))[0])
            asks = [dict(text=s["prompt"], phase=s.get("typed_phase")) for s in self.log.doc.get("steps") or [] if s.get("prompt")]
            if not hasattr(self, "indexed_words"):
                indexed = self.stack.q("SELECT json->'words' AS words FROM indexes WHERE video_sha256=%s",
                                       (sha256(clip),), one=True) or {}
                self.indexed_words = [{k: w[k] for k in ("w", "t0", "t1")} for w in indexed.get("words") or []]
                with open(os.path.join(self.out, "words.json"), "w") as f:
                    json.dump(self.indexed_words, f)
            doc = dict(words=self.indexed_words, i=i, sid=self.a.sid, text=text, asks=asks, state="done", failures=list(self.log.doc.get("failures") or []),
                       source=dict(file=st.get("source"), t0=st.get("t0"), t1=st.get("t1")),
                       upload=dict(file=clip, sha256=sha256(clip), **probe(clip)), exports=exports, at=time.time())
            with open(os.path.join(d, f"turn_{i}.json.part"), "w") as f:
                json.dump(doc, f, ensure_ascii=False, default=str)
            os.replace(os.path.join(d, f"turn_{i}.json.part"), os.path.join(d, f"turn_{i}.json"))
            ans_p, t, ans = os.path.join(d, f"answer_{i}.json"), time.time(), None
            while time.time() - t < float(fu.get("wait_s") or 1800):
                if os.path.exists(ans_p):
                    try:
                        ans = json.load(open(ans_p))
                        break
                    except ValueError:
                        pass
                self.page.wait_for_timeout(3000)
            ans = ans if isinstance(ans, dict) else dict(stop=True, why="no answer in time")
            self.log.doc.setdefault("turns", []).append(dict(i=i, export=row and row.get("file"), answer=ans, waited_s=round(time.time() - t, 1)))
            self.log.save()
            self.next_text = str(ans.get("text") or "").strip() or None
            self.final_from = None if self.next_text else row

        def api(self, method, path, body=None):
            """The product's own API from the signed-in page, as the Studio's buttons call it (the session's token)."""
            return self.page.evaluate("""async ([m, p, b]) => {
              const r = await fetch('/api-backend' + p, {method: m, headers: {'Content-Type': 'application/json',
                'Authorization': 'Bearer ' + localStorage.getItem('token')}, body: m === 'GET' ? undefined : JSON.stringify(b || {})});
              let j = null; try { j = await r.json(); } catch (e) {}
              return {status: r.status, body: j}; }""", [method, path, body])

        def wait_jobs(self, ids, kind, limit_s):
            """Until every project in ids has a settled job of this type (or the time is up): {project: state}."""
            t = time.time()
            while True:
                rows = self.stack.q("""SELECT DISTINCT ON (project_id) project_id, state FROM video_jobs
                                       WHERE project_id = ANY(%s) AND type = %s ORDER BY project_id, id DESC""", (list(ids), kind))
                st = {r["project_id"]: r["state"] for r in rows}
                if (len(st) == len(ids) and all(v not in ("queued", "running") for v in st.values())) or time.time() - t > limit_s:
                    return st
                self.page.wait_for_timeout(5000)

        def finish_shorts(self, opts):
            """The Studio's Shorts board, carried to finished films the way a person does it: the scout's board lands
            from the one typed sentence, Edit is pressed on every card (the product's own autonomous editor finishes each
            reel), every reel is exported, and every export is downloaded. Photographs of the board are kept (ui/)."""
            t0 = time.time()
            rec = self.log.doc.setdefault("shorts", {})
            st = self.wait_jobs([self.pid], "shorts_plan", float(opts.get("plan_s") or 1800))
            kids = [r["id"] for r in self.stack.q("SELECT id FROM projects WHERE parent_project_id=%s ORDER BY id", (self.pid,))]
            meta = (self.stack.q("SELECT meta FROM projects WHERE id=%s", (self.pid,), one=True) or {}).get("meta") or {}
            clips = {c.get("child_project_id"): c for c in (meta.get("shorts") or {}).get("clips") or []}
            rec.update(plan=st.get(self.pid), plan_s=round(time.time() - t0, 1), children=kids,
                       clips=[{k: v for k, v in (clips.get(k) or {}).items() if k in ("title", "hook", "start", "end", "child_project_id")} for k in kids])
            self.log.save()
            try:
                self.page.reload(wait_until="domcontentloaded", timeout=60000)
                self.page.wait_for_timeout(4000)
            except Exception:  # noqa: BLE001
                pass
            self.shot("board_00")
            if not kids:
                return
            # Edit on every card. The Studio runs a few editors at once and answers the rest "busy" (429): pressed again as
            # each one finishes, the way a person does (17 Nov: 7 of 10 first presses met busy_capacity).
            rec["edit"], t_e = {}, time.time()
            while time.time() - t_e < float(opts.get("edit_s") or 4200):
                have = {r["project_id"] for r in self.stack.q("""SELECT DISTINCT project_id FROM video_jobs
                                                                 WHERE project_id = ANY(%s) AND type = 'agent_turn'""", (kids,))}
                for k in [k for k in kids if k not in have]:
                    code = self.api("POST", f"/projects/{self.pid}/shorts/{k}/edit", {}).get("status")
                    rec["edit"][str(k)] = code
                    if code == 429:
                        break
                if len(have) == len(kids):
                    break
                self.page.wait_for_timeout(20000)
            self.log.save()
            rec["edited"] = {str(k): v for k, v in self.wait_jobs(kids, "agent_turn", float(opts.get("edit_s") or 4200)).items()}
            rec["edit_s"] = round(time.time() - t0, 1)
            self.log.save()
            try:
                self.page.reload(wait_until="domcontentloaded", timeout=60000)
                self.page.wait_for_timeout(4000)
            except Exception:  # noqa: BLE001
                pass
            self.shot("board_01")
            versions = {}
            for k in kids:
                v = self.stack.q("SELECT max(version) AS v FROM edls WHERE project_id=%s", (k,), one=True)
                if v and v["v"]:
                    versions[k] = int(v["v"])
                    rec.setdefault("export", {})[str(k)] = self.api("POST", f"/projects/{k}/render/final", {"edl_version": versions[k]}).get("status")
            self.log.save()
            rec["finals"] = {str(k): v for k, v in self.wait_jobs(list(versions), "final", float(opts.get("final_s") or 2400)).items()}
            out = os.path.join(self.out, "shorts")
            os.makedirs(out, exist_ok=True)
            got = []
            for k in versions:
                r = self.stack.q("""SELECT id, storage_key, meta FROM assets WHERE project_id=%s AND kind='render'
                                    ORDER BY (meta->>'variant' = 'final') DESC NULLS LAST, id DESC LIMIT 1""", (k,), one=True)
                if not r:
                    continue
                dest = os.path.join(out, f"short_{k}.mp4")
                try:
                    self.stack.s3.download_file(self.stack.st["bucket"], r["storage_key"], dest)
                    got.append(dict(project_id=k, file=f"shorts/short_{k}.mp4", edl_version=versions[k], variant=(r["meta"] or {}).get("variant")))
                except Exception as e:  # noqa: BLE001
                    got.append(dict(project_id=k, error=str(e)[:200]))
            rec.update(files=got, seconds=round(time.time() - t0, 1))
            self.log.save()

        def snap_edl(self, version):
            """The export's own edit list, written to edl/v<NNN>.json the moment its MP4 is downloaded (17 Dec, 8a4af3:
            the snapshots were written only when the session ended; a browser call that froze after the export ended the
            process first, and the film's supply found ask1's v024.json missing). Never fails the recording."""
            if version is None or not self.pid:
                return
            try:
                path = os.path.join(self.out, "edl", f"v{int(version):03d}.json")
                if os.path.exists(path):
                    return
                e = self.stack.q("SELECT json FROM edls WHERE project_id=%s AND version=%s", (self.pid, int(version)), one=True)
                if e:
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    with open(path + ".part", "w") as f:
                        json.dump(e["json"], f, ensure_ascii=False)
                    os.replace(path + ".part", path)
            except Exception as exc:  # noqa: BLE001   the end of the session writes every version again
                self.log.doc.setdefault("edl_snap_errors", []).append(str(exc)[:200])

        def keep_export(self, tag):
            v = self.edl()
            self.download()
            src = os.path.join(self.out, "delivered.mp4")
            if os.path.exists(src):
                os.replace(src, os.path.join(self.out, f"export_{tag}.mp4"))
                self.snap_edl(v and v["version"])
                self.log.doc.setdefault("exports", []).append(dict(tag=tag, file=f"export_{tag}.mp4", edl_version=v and v["version"], at_s=self.log.t()))
            self.log.doc.pop("delivered", None)
            self.log.save()

        def download(self):
            fr = getattr(self, "final_from", None)
            v = self.edl()
            if fr and v and v["version"] == fr.get("edl_version") and os.path.exists(os.path.join(self.out, fr["file"])):
                # the session ended on a result it already exported (turn): the same edit version, the same file
                shutil.copy2(os.path.join(self.out, fr["file"]), os.path.join(self.out, "delivered.mp4"))
                self.snap_edl(v["version"])
                self.log.doc["delivered"] = dict(file="delivered.mp4", what=f"the export of the last request ({fr['tag']}), the same edit version",
                                                 edl_version=v["version"])
                self.log.save()
                return
            super().download()
            if (self.log.doc.get("delivered") or {}).get("file") == "delivered.mp4":
                self.log.doc["delivered"]["edl_version"] = v and v["version"]
                self.snap_edl(v and v["version"])

        def project_jobs(self, pid):
            # the project and its Shorts children (a board's editors work on the children)
            return self.stack.q("""SELECT id, type, state FROM video_jobs WHERE project_id=%s
                                   OR project_id IN (SELECT id FROM projects WHERE parent_project_id=%s)""", (pid, pid))

        def other_jobs(self, pid):
            # what else the stack is running (the other recordings' projects): their seconds are not the product's own
            return self.stack.q("""SELECT id, state FROM video_jobs WHERE state='running' AND project_id<>%s
                                   AND project_id NOT IN (SELECT id FROM projects WHERE parent_project_id=%s)""", (pid, pid))

        def run(self):
            self.clock = JobClock(self.project_jobs, D.awake, others=self.other_jobs, busy=host_busy)
            self.clock.start(lambda: self.pid)
            try:
                super().run()
            finally:
                self.before_close()

        def before_close(self):
            """The session's own facts (work clock, every EDL version, assets, jobs), written once the session is over and
            before the browser closes: drive.Replay.run calls it ahead of ctx.close(), which can hang on a long recording
            (17 Dec, 8a4af3: the watchdog ended the process 715 s into the close and these were never written)."""
            if getattr(self, "_closed_record", False):
                return
            self._closed_record = True
            clock = self.clock
            try:
                # the product's own work time (queue excluded): to the first result, and per typed sentence
                spans = clock.stop()
                t_up, fr = getattr(self, "t_upload", None), self.log.doc.get("first_result_s")
                work = dict(spans=[[round(a, 1), round(b, 1)] for a, b in spans], t_upload=t_up)
                shared = list(getattr(clock, "shared", []))
                work["shared_spans"] = [[round(a, 1), round(b, 1)] for a, b in shared]
                if t_up is not None and fr is not None:
                    work["first_result_s"] = work_seconds(spans, t_up, t_up + float(fr))
                    work["first_result_shared_s"] = work_seconds(shared, t_up, t_up + float(fr))
                sends = list(getattr(self, "sent_at", []))
                if sends:                      # from Send to the end (a Shorts board's finished films included)
                    now = D.awake()
                    work["after_send_s"] = work_seconds(spans, sends[0], now)
                    work["after_send_shared_s"] = work_seconds(shared, sends[0], now)
                prompts = [s for s in self.log.doc.get("steps") or [] if s.get("prompt")]
                for s, at in zip(prompts, sends):
                    if s.get("seconds") is not None:
                        s["work_s"] = work_seconds(spans, at, at + float(s["seconds"]))
                self.log.doc["work"] = work
                self.log.save()
            except Exception as e:  # noqa: BLE001   a record without its work clock shows no time label
                self.log.doc["work_error"] = str(e)[:200]
            try:
                out = os.path.join(self.out, "edl")
                os.makedirs(out, exist_ok=True)
                for r in self.stack.q("SELECT version, json FROM edls WHERE project_id=%s ORDER BY version", (self.pid,)):
                    with open(os.path.join(out, f"v{int(r['version']):03d}.json"), "w") as f:
                        json.dump(r["json"], f, ensure_ascii=False)
                # every asset's provenance (a stock picture's provider, author, licence and page) for SOURCES.md
                assets = self.stack.q("SELECT id, kind, storage_key, meta FROM assets WHERE project_id=%s ORDER BY id", (self.pid,))
                with open(os.path.join(self.out, "assets.json"), "w") as f:
                    json.dump([dict(r) for r in assets], f, default=str, indent=1)
                jobs = self.stack.q("""SELECT id, type, state, created_at, updated_at FROM video_jobs
                                       WHERE project_id=%s ORDER BY id""", (self.pid,))
                with open(os.path.join(self.out, "jobs.json"), "w") as f:
                    json.dump([dict(r) for r in jobs], f, default=str, indent=1)
            except Exception as e:  # noqa: BLE001   a record without its EDLs says so; the session's result stands
                with open(os.path.join(self.out, "edl_error.txt"), "w") as f:
                    f.write(str(e)[:400])

    try:
        view = (json.load(open(os.path.join(CORPUS, sid, "session.json"))).get("studio") or {}).get("view") or "desktop"
    except (OSError, ValueError):
        view = "desktop"
    a = argparse.Namespace(run=run, sid=sid, browser=browser, view=view, max_prompts=None, no_record=False, stop_after=None)
    Recording(a).run()


# ----------------------------------------------------------------- a run: the stack, the sessions, what is kept

def ensure_batch_stack(stack, run, settings_file, spec_file):
    """Both Studio slots share one lazy startup. Finish-only resumes need no stack."""
    import fcntl
    directory = stack.run_dir(run)
    os.makedirs(directory, exist_ok=True)
    with open(os.path.join(directory, "batch-start.lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if os.path.exists(os.path.join(directory, "stack.json")) and stack.load_stack(run).get("state") == "up":
            return
        if settings_file is None:
            # A recording already queued by an older launcher has its settings under the spec's settings key.
            settings_file = os.path.join(directory, "batch-settings.json")
            with open(spec_file) as f, open(settings_file, "w") as out:
                json.dump(json.load(f)["settings"], out)
        stack.up(run, stack.load_settings(settings_file))


FROZEN_RETRIES = 2      # a session whose browser froze before its first export is driven again this many times


def frozen_again(run_dir, sid, retried):
    """True when the session just ended on a frozen browser call (drive's watchdog: runner_crash "drive frozen") before
    anything was exported: its folder is set aside and the session is driven again from the start, the way a person
    reopens a hung tab. A session that froze after its export keeps what it has (the export is judged as it is)."""
    sdir = os.path.join(run_dir, "sessions", sid)
    try:
        j = json.load(open(os.path.join(sdir, "journey.json")))
    except (OSError, ValueError):
        return False
    frozen = any(f.get("kind") == "runner_crash" and "drive frozen" in str(f.get("detail")) for f in j.get("failures") or [])
    if not frozen or j.get("exports") or (j.get("delivered") or {}).get("file") or retried.get(sid, 0) >= FROZEN_RETRIES:
        return False
    retried[sid] = retried.get(sid, 0) + 1
    aside = f"{sdir}.frozen{retried[sid]}"
    shutil.rmtree(aside, ignore_errors=True)
    os.rename(sdir, aside)
    return True


def record(a):
    spec = json.load(open(a.spec))
    run = a.run or "studio-" + time.strftime("%m%d%H%M")
    os.makedirs(CORPUS, exist_ok=True)
    os.chmod(ROOT, 0o700)
    for row in spec["sessions"]:
        write_session(row)
    os.environ["GAUNTLET_CORPUS"] = CORPUS
    sys.path.insert(0, os.path.join(G, "runner"))
    import gauntlet as GT
    import stack as S
    settings = S.merged(json.loads(json.dumps(S.DEFAULTS)), spec.get("settings") or {})
    sids = [r["sid"] for r in spec["sessions"] if not GT.finished(run, r["sid"])]
    print(f"{len(sids)} sessions: {' '.join(sids)}", flush=True)
    if sids:
        stack_path = os.path.join(S.run_dir(run), "stack.json")
        if getattr(a, "attached", False):
            ensure_batch_stack(S, run, os.environ.get("VALMERA_BATCH_SETTINGS"), a.spec)
        elif not (os.path.exists(stack_path) and S.load_stack(run).get("state") == "up"):
            room = GT.production_room()
            if room:
                settings["replay_room_usd"] = room
            S.up(run, settings)
        st = S.load_stack(run)
        cap = float(settings.get("spend_cap_usd") or 1e9)
        logs = os.path.join(st["dir"], "logs")
        queue, live, retried = list(sids), {}, {}
        while queue or live:
            while queue and len(live) < a.parallel:
                sid = queue.pop(0)
                fh = open(os.path.join(logs, f"drive_{sid}.log"), "ab")
                live[sid] = subprocess.Popen([PY, os.path.abspath(__file__), "drive", "--run", run, "--sid", sid], stdout=fh,
                                             stderr=subprocess.STDOUT, start_new_session=True)
                print(f"started {sid} pid {live[sid].pid}", flush=True)
            time.sleep(5)
            for sid, p in list(live.items()):
                if p.poll() is not None:
                    print(f"finished {sid} rc={p.returncode} spend ${S.spend(st)}", flush=True)
                    del live[sid]
                    if frozen_again(S.run_dir(run), sid, retried):
                        print(f"{sid}: a browser call froze before anything was exported; recording it again", flush=True)
                        queue.append(sid)
            if (S.spend(st) or 0) >= cap * 1.25 and "worker" in st["pids"]:
                print(S.stop("worker", st["pids"]["worker"]), flush=True)
                break
        if not getattr(a, "attached", False):
            with open(os.path.join(st["dir"], "run.json"), "w") as fh:
                json.dump(dict(sessions=sids, spend_usd=S.spend(st), finished_at=time.time()), fh, indent=1)
            try:
                GT.report_spend(st)
            except Exception as exc:  # noqa: BLE001
                print(f"spend report failed: {str(exc)[:200]}", flush=True)
            if not a.keep_up:
                S.down(run, False)
    for row in spec["sessions"]:
        try:
            kept = collect_one(run, row["sid"])
            print(json.dumps(kept)[:600], flush=True)
            if getattr(a, "attached", False) and os.path.isfile(os.path.join(kept["kept"], "record.json")):
                session = os.path.join(S.run_dir(run), "sessions", row["sid"])
                for name in ("renders", "shots", "ui", "exports"):
                    shutil.rmtree(os.path.join(session, name), ignore_errors=True)
        except Exception as e:  # noqa: BLE001
            print(f"{row['sid']}: not kept: {e}", flush=True)


def edl_facts(j):
    """An EDL as counts a film may show. Lengths of lists and sums of ranges: nothing is read for meaning."""
    keep = j.get("keep") or []
    out = dict(segments=len(keep))
    try:
        out["kept_s"] = round(sum(float(x[1]) - float(x[0]) for x in keep), 2)
    except (TypeError, IndexError, ValueError):
        pass
    cap = j.get("captions")
    if isinstance(cap, dict):
        out["captions"] = True
        for k in ("words", "lines", "items"):
            if isinstance(cap.get(k), list):
                out["caption_" + k] = len(cap[k])
    for k in ("motion", "texts", "effects", "inserts", "sfx", "transitions", "broll", "overlays", "speed_ramps", "zooms", "cards"):
        v = j.get(k)
        if isinstance(v, (list, dict)) and v:
            out[k] = len(v)
    return out


def collect_one(run, sid):
    sys.path.insert(0, os.path.join(G, "runner"))
    import stack as S
    sdir = os.path.join(S.run_dir(run), "sessions", sid)
    j = json.load(open(os.path.join(sdir, "journey.json")))
    sess = json.load(open(os.path.join(CORPUS, sid, "session.json")))
    out = os.path.join(RECORDS, sid)
    if os.path.exists(os.path.join(out, "record.json")):
        return dict(sid=sid, kept=out, note="already kept")
    tmp = out + ".partial"
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(os.path.join(tmp, "exports"))
    os.makedirs(os.path.join(tmp, "edl"))
    clip_dir = os.path.join(CORPUS, sid, "media", "1")
    clip = os.path.join(clip_dir, os.listdir(clip_dir)[0])
    shutil.copy2(clip, os.path.join(tmp, "upload.mp4"))
    shutil.copy2(os.path.join(sdir, "journey.json"), os.path.join(tmp, "journey.json"))
    if os.path.exists(os.path.join(sdir, "jobs.json")):
        shutil.copy2(os.path.join(sdir, "jobs.json"), os.path.join(tmp, "jobs.json"))
    edls = {}
    for n in sorted(os.listdir(os.path.join(sdir, "edl"))) if os.path.isdir(os.path.join(sdir, "edl")) else []:
        shutil.copy2(os.path.join(sdir, "edl", n), os.path.join(tmp, "edl", n))
        edls[int(n[1:4])] = edl_facts(json.load(open(os.path.join(sdir, "edl", n))))
    exports = []
    for e in j.get("exports") or []:
        exports.append(dict(e, src=os.path.join(sdir, e["file"])))
    d = j.get("delivered") or {}
    if d.get("file") == "delivered.mp4":
        exports.append(dict(tag="final", file="delivered.mp4", src=os.path.join(sdir, "delivered.mp4"), edl_version=d.get("edl_version"), what=d.get("what")))
    kept = []
    for e in exports:
        if not os.path.exists(e["src"]):
            continue
        dst = os.path.join(tmp, "exports", f"{e['tag']}.mp4")
        shutil.copy2(e["src"], dst)
        kept.append(dict(tag=e["tag"], file=os.path.join(out, "exports", f"{e['tag']}.mp4"), edl_version=e.get("edl_version"), sha256=sha256(dst), **probe(dst)))
    ui = []                                  # the Studio's own screen: the typing, word by word, and the result (send, watch)
    shots = os.path.join(sdir, "shots")
    for n in sorted(os.listdir(shots)) if os.path.isdir(shots) else []:
        if (n.startswith("type_") and n.endswith("_field.json")) or n.endswith(".png") and (n.startswith("type_") or n.startswith("result_") or n.startswith("01_uploaded") or n == "site.png"
                                  or n.startswith("board_")):
            os.makedirs(os.path.join(tmp, "ui"), exist_ok=True)
            shutil.copy2(os.path.join(shots, n), os.path.join(tmp, "ui", n))
            ui.append(n)
    vids = os.path.join(sdir, "ui")
    for n in sorted(os.listdir(vids)) if os.path.isdir(vids) else []:
        if n.endswith(".webm"):
            os.makedirs(os.path.join(tmp, "ui"), exist_ok=True)
            shutil.copy2(os.path.join(vids, n), os.path.join(tmp, "ui", "session.webm"))
            ui.append("session.webm")
    shorts = []                              # the Shorts board carried to films (finish_shorts): one export per reel
    sh = j.get("shorts") or {}
    for f in sh.get("files") or []:
        src = os.path.join(sdir, f.get("file") or "")
        if f.get("file") and os.path.exists(src):
            os.makedirs(os.path.join(tmp, "shorts"), exist_ok=True)
            dst = os.path.join(tmp, "shorts", os.path.basename(src))
            shutil.copy2(src, dst)
            clip = next((c for c in sh.get("clips") or [] if c.get("child_project_id") == f["project_id"]), {})
            shorts.append(dict(project_id=f["project_id"], file=os.path.join(out, "shorts", os.path.basename(src)), edl_version=f.get("edl_version"),
                               title=clip.get("title"), source_window=[clip.get("start"), clip.get("end")], sha256=sha256(dst), **probe(dst)))
    previews = []
    for r in j.get("renders") or []:
        if r.get("file") and os.path.exists(os.path.join(sdir, r["file"])):
            dst = os.path.join(tmp, "exports", "preview_" + os.path.basename(r["file"]))
            shutil.copy2(os.path.join(sdir, r["file"]), dst)
            previews.append(dict(step=r.get("step"), edl_version=r.get("edl_version"), file=os.path.join(out, "exports", os.path.basename(dst)),
                                 quality=r.get("quality"), sha256=sha256(dst), **probe(dst)))
    asks = []
    for s in j.get("steps") or []:
        if s.get("prompt"):
            asks.append(dict(text=s["prompt"], phase=s.get("typed_phase"), seconds=s.get("seconds"), work_s=s.get("work_s"), result=s.get("result"), reply=s.get("reply"),
                             edl_before=s.get("edl_before"), edl_after=s.get("edl_after"), changed=s.get("edit_changed"),
                             follow_up=bool(s.get("follow_up")), written_from=s.get("written_from")))
    rec = dict(sid=sid, run=run, be_sha=j.get("be_sha"), fe_sha=j.get("fe_sha"), account=dict(plan=j.get("plan"), cls=j.get("account_class")),
               words=json.load(open(os.path.join(sdir, "words.json"))) if os.path.isfile(os.path.join(sdir, "words.json")) else [],
               models=j.get("settings"), recorded_at=j.get("started_at"), state=j.get("state"), failures=j.get("failures"),
               source=dict(file=sess["studio"]["source"], t0=sess["studio"]["t0"], t1=sess["studio"]["t1"]),
               upload=dict(file=os.path.join(out, "upload.mp4"), sha256=sha256(os.path.join(tmp, "upload.mp4")), **probe(os.path.join(tmp, "upload.mp4"))),
               first_result_s=j.get("first_result_s"), first_result_work_s=(j.get("work") or {}).get("first_result_s"),
               first_result_shared_s=(j.get("work") or {}).get("first_result_shared_s"),
               after_send_work_s=(j.get("work") or {}).get("after_send_s"),
               after_send_shared_s=(j.get("work") or {}).get("after_send_shared_s"), queue_waited_s=j.get("queue_waited_s"), seconds=j.get("seconds"), cost_usd=j.get("cost_usd"), asks=asks, exports=kept, previews=previews,
               turns=j.get("turns"),
               assets=json.load(open(os.path.join(sdir, "assets.json"))) if os.path.isfile(os.path.join(sdir, "assets.json")) else [],
               edl_versions={str(k): v for k, v in sorted(edls.items())}, journey=os.path.join(out, "journey.json"),
               shorts=dict(plan=sh.get("plan"), children=sh.get("children"), edited=sh.get("edited"), finals=sh.get("finals"),
                           seconds=sh.get("seconds"), error=sh.get("error"), films=shorts) if sh else None,
               ui=dict(view=j.get("view") or (sess.get("studio") or {}).get("view"), dir=os.path.join(out, "ui"), files=ui) if ui else None,
               journey_sha256=sha256(os.path.join(tmp, "journey.json")))
    with open(os.path.join(tmp, "record.json"), "w") as f:
        json.dump(rec, f, indent=1, ensure_ascii=False, default=str)
    os.makedirs(RECORDS, exist_ok=True)
    os.replace(tmp, out)
    return dict(sid=sid, kept=out, exports=[(k["tag"], k["w"], k["h"], k["dur"]) for k in kept], asks=len(asks), state=rec["state"],
                failures=[f.get("kind") for f in rec["failures"] or []], cost_usd=rec["cost_usd"])


def ledger(root=None):
    """Every finished recording that still has an export on disk."""
    root = root or RECORDS
    rows = []
    for n in sorted(os.listdir(root)) if os.path.isdir(root) else []:
        p = os.path.join(root, n, "record.json")
        if not os.path.exists(p):
            continue
        r = json.load(open(p))
        r["exports"] = [e for e in r.get("exports") or [] if os.path.exists(e["file"])]
        if r["exports"] and os.path.exists(r["upload"]["file"]):
            r["folder"] = os.path.join(root, n)
            rows.append(r)
    return rows


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("record")
    r.add_argument("--spec", required=True)
    r.add_argument("--run")
    r.add_argument("--parallel", type=int, default=2)
    r.add_argument("--attached", action="store_true", help="use the stack owned by the film batch")
    r.add_argument("--keep-up", action="store_true")
    d = sub.add_parser("drive")
    d.add_argument("--run", required=True)
    d.add_argument("--sid", required=True)
    c = sub.add_parser("collect")
    c.add_argument("--run", required=True)
    c.add_argument("--sid")
    sub.add_parser("ledger")
    a = ap.parse_args()
    if a.cmd == "record":
        record(a)
    elif a.cmd == "drive":
        drive(a.run, a.sid)
    elif a.cmd == "collect":
        sids = [a.sid] if a.sid else sorted(os.listdir(CORPUS))
        for sid in sids:
            try:
                print(json.dumps(collect_one(a.run, sid)))
            except Exception as e:  # noqa: BLE001
                print(f"{sid}: {e}")
    else:
        print(json.dumps([dict(sid=x["sid"], asks=[q["text"] for q in x["asks"]], exports=[(e["tag"], e["dur"]) for e in x["exports"]],
                               first_result_s=x["first_result_s"]) for x in ledger()], indent=1, ensure_ascii=False))


if __name__ == "__main__":
    main()
