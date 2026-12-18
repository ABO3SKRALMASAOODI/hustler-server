"""#3191 (p6845): the customer's script had a turn into its close that was recorded (503.6-508.2 s);
keep_segments left it out and the reply did not say so. Each recorded line is put back; a line no
take records is named."""
import json

import script_cover


class Ctx:
    def __init__(self, msgs, index):
        self.request_contract_history = [{"role": "user", "content": m} for m in msgs[:-1]]
        self.user_message = msgs[-1]
        self.index = index


SENTS = [{"t0": 100.0, "t1": 104.0, "text": "Um dos maiores teólogos roubou uma pera."},
         {"t0": 200.0, "t1": 206.0, "text": "Agostinho conta isso nas Confissões."},
         {"t0": 503.6, "t1": 508.2, "text": "Mas lembre-se que existe um amigo que faz isso tudo melhor."},
         {"t0": 590.0, "t1": 597.6, "text": "Ele te deixa entrar e jamais te deixa cair."}]
SCRIPT = "GANCHO ... " + "x" * 300


def _ask(lines, follow=True):
    def ask(system, user, **kw):
        assert "transcript" in json.loads(user)
        return {"text": json.dumps({"script": True, "follow_now": follow, "lines": lines})}
    return ask


LINES = [{"text": "Um dos maiores teólogos roubou uma pera", "recorded": [0, 0]},
         {"text": "Agostinho conta isso nas Confissões", "recorded": [1, 1]},
         {"text": "Mas tem um Amigo que faz isso melhor", "recorded": [2, 2]},
         {"text": "Ninguém tem maior amor", "recorded": None},
         {"text": "Ele te deixa entrar", "recorded": [3, 3]}]


def test_a_recorded_line_left_out_is_put_back_between_its_neighbours():
    ctx = Ctx([SCRIPT], {"sentences": SENTS})
    segs = [[100.0, 104.2], [200.0, 206.0], [590.2, 597.6]]
    out, note = script_cover.repair(ctx, segs, _ask(LINES))
    assert out == [[100.0, 104.2], [200.0, 206.0], [503.6, 508.2], [590.2, 597.6]]
    assert "503.6-508.2" in note and "Ninguém tem maior amor" in note


def test_a_partly_kept_line_grows_its_segment():
    ctx = Ctx([SCRIPT], {"sentences": SENTS})
    segs = [[100.0, 104.2], [200.0, 206.0], [505.5, 508.2], [590.0, 597.6]]
    out, note = script_cover.repair(ctx, segs, _ask(LINES))
    assert [503.6, 508.2] in out and len(out) == 4


def test_a_request_that_drops_lines_is_left_as_written():
    ctx = Ctx([SCRIPT, "make it a 30 second teaser"], {"sentences": SENTS})
    segs = [[100.0, 104.2]]
    out, note = script_cover.repair(ctx, segs, _ask(LINES, follow=False))
    assert out == segs and note == ""


def test_no_script_no_model_no_change():
    ctx = Ctx(["warmer colours please"], {"sentences": SENTS})
    called = []
    out, note = script_cover.repair(ctx, [[1.0, 2.0]], lambda *a, **k: called.append(1))
    assert out == [[1.0, 2.0]] and note == "" and not called
    ctx = Ctx([SCRIPT], {"sentences": SENTS})
    out, note = script_cover.repair(ctx, [[1.0, 2.0]], lambda *a, **k: None)
    assert out == [[1.0, 2.0]] and note == ""
