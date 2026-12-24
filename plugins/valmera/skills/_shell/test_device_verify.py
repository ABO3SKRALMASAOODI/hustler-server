"""chain.render measures every laid device on the drawn frames (worker scene.palette.verify) and repairs a broken one in
the scene's own asks, then lays and draws again (9 Dec 2026, Raj Shamani rating cause 3: 17 of 21 films shipped a broken
device render and nothing looked at a frame)."""
import json
import os
import shlex
import sys
import types

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.join(os.path.dirname(HERE), "valmera-stories"))
import chain  # noqa: E402


def test_a_device_that_measures_broken_is_repaired_and_the_film_drawn_again(tmp_path, monkeypatch):
    wk = tmp_path / "worker"
    (wk / "scene" / "palette").mkdir(parents=True)
    (wk / "scene" / "palette" / "verify.py").write_text("# the engine's verifier\n")
    monkeypatch.setattr(chain.brand, "worker_dir", lambda: str(wk))
    monkeypatch.setattr(chain, "engine_kind", lambda: "scene")
    monkeypatch.setattr(chain, "measure_devices", lambda *a, **k: None)
    l1 = tmp_path / "l1.json"
    l1.write_text(json.dumps({"devices": [{"dev": "type_run", "id": "dr3", "f": [534, 984]}]}))

    def lay(ctx, path):
        doc = json.load(open(path))
        out = f"{path}.laid.{doc['devices'][0]['f'][1]}.json"
        json.dump(doc, open(out, "w"))
        return out
    monkeypatch.setattr(chain, "lay_devices", lay)
    drawn = []

    def sh(ctx, cmd, label=None, heavy=False, model=False, timeout=None):
        line = cmd[-1]
        if "scene.run" in line:
            scene = line.split("--l1 ")[1].split(" ")[0]
            drawn.append(scene)
            open(line.split("--out ")[1].split(" ")[0], "w").write("film")
            return ""
        assert "scene.palette.verify" in line and "VALMERA_MODELS=" in line      # the face model is found where the palette finds it
        args = shlex.split(line.split("&&", 1)[1])
        out = args[args.index("--out") + 1]
        rnd = int(args[args.index("--round") + 1]) if "--round" in args else 99
        broken = "984" in args[args.index("--scene") + 1]
        got = {"measured": {"failing": int(broken)}, "devices": [{"id": "dr3", "ok": not broken}], "failures": [], "repairs": []}
        if broken:
            got["failures"] = [{"id": "dr3", "dev": "type_run", "check": "frozen", "detail": "stands still 14.6 s", "frames": [546, 984]}]
            got["repairs"] = [{"id": "dr3", "repair": {"set": {"f": [534, 561]}}}]
            if "--repair-l1" in args:
                p = args[args.index("--repair-l1") + 1]
                doc = json.load(open(p))
                doc["devices"][0]["f"] = [534, 561]
                json.dump(doc, open(p, "w"))
                got["applied"] = [{"id": "dr3", "set": {"f": [534, 561]}, "round": rnd}]
        json.dump(got, open(out, "w"))
        return ""
    monkeypatch.setattr(chain, "sh", sh)
    ctx = types.SimpleNamespace(supply=str(tmp_path), run_id="t", log=lambda *a: None)
    rd = chain.render(ctx, {}, {"l1": str(l1)})
    assert len(drawn) == 2 and drawn[0].endswith(".984.json") and drawn[1].endswith(".561.json")
    rec = json.load(open(tmp_path / "devices_verify.json"))
    assert rec["repaired"] == 1
    assert rec["rounds"][0]["failures"][0]["check"] == "frozen" and rec["rounds"][-1]["measured"]["failing"] == 0
    assert json.load(open(l1))["devices"][0]["f"] == [534, 561]            # the repair lives in the scene's own asks
    assert rd["film"].endswith("film_engine.mp4")
