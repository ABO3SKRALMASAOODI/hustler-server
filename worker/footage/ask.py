"""One model call for the footage engine: OpenAI through score.call's seam (call_openai), metered.

MODEL is gpt-6-sol at low effort: lane Q's skeptic (week-1112/lanes/Q/skeptic.json) found it safe,
and better than Opus, for picture checks. FOOTAGE_MODEL overrides it for a replay.
Paid from the OpenAI credit until 30 Nov 2026, OpenAI money after that.
"""
import base64
import json
import os
import time
import threading

MODEL = os.environ.get("FOOTAGE_MODEL", "gpt-6-sol")
EFFORT = os.environ.get("FOOTAGE_EFFORT", "low")
_LOCAL_CALL = threading.BoundedSemaphore(1)


def ask(system, content, purpose, budget_s=120.0, max_tokens=6000, model=None):
    if os.environ.get('CODEX_PROXY_LOCAL') == '1':
        # The adapter is shared with other lanes. Start the call's own deadline
        # after admission rather than queuing many calls that expire together.
        with _LOCAL_CALL:
            return _ask(system,content,purpose,budget_s,max_tokens,model)
    return _ask(system,content,purpose,budget_s,max_tokens,model)


def _ask(system, content, purpose, budget_s=120.0, max_tokens=6000, model=None):
    """(text, usd). content: text or Claude-shaped blocks (text and base64 images).

    A provider failure (a dropped network, a 5xx, a timeout) is retried with growing waits for up to
    FOOTAGE_RETRY_WINDOW_S, each attempt on a fresh budget: 7 Dec, a DNS outage behind the local proxy made one
    planner call fail once and stopped the whole footage pass. A refusal (out of credit) is returned at once."""
    from score import call
    local = os.environ.get('CODEX_PROXY_LOCAL') == '1'
    if local:
        budget_s = max(budget_s, 1205.0)  # adapter allows 1200s including its shared queue
    window = float(os.environ.get("FOOTAGE_RETRY_WINDOW_S", 3600.0 if local else 30.0))
    started, k = time.monotonic(), 0
    while True:
        deadline = time.monotonic() + budget_s
        try:
            r = call.stream(model or MODEL, system, content, max_tokens=max_tokens, effort=EFFORT, purpose=purpose,
                            deadline=deadline, thinking=False)
            return r.text, float(r.usd or 0.0)
        except call.Refused:
            raise                # out of credit or a refusal: a retry would hear the same answer
        except Exception as exc:  # noqa: BLE001 provider failures are retried until the window closes
            __import__("openai_budget").propagate(exc)
            k += 1
            wait = min(300.0, 3.0 * 2 ** (k - 1)) if local else 3.0
            if time.monotonic() - started + wait > window:
                raise
            time.sleep(wait)


def image_block(path):
    with open(path, "rb") as f:
        data = base64.standard_b64encode(f.read()).decode()
    return {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": data}}


def json_obj(text):
    """The first JSON object in an answer, or {}."""
    s = str(text or "")
    i = s.find("{")
    dec = json.JSONDecoder()
    while i >= 0:
        try:
            obj, _ = dec.raw_decode(s, i)
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
        i = s.find("{", i + 1)
    return {}
