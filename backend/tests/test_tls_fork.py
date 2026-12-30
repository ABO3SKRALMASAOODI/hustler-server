"""30 Dec 2026: a web worker forked while the gunicorn master was inside
OpenSSL could never finish an HTTPS handshake (tls_fork.py)."""
import os
import signal
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

import tls_fork

BACKEND = Path(__file__).resolve().parents[1]


def run(code, *args, timeout=60):
    return subprocess.run([sys.executable, "-W", "ignore", "-c",
                           textwrap.dedent(code), *args], cwd=BACKEND,
                          capture_output=True, text=True, timeout=timeout)


def test_the_app_warms_tls_and_installs_the_gate_before_anything_else():
    src = (BACKEND / "app.py").read_text()
    first_module = src.index("from flask import Flask")
    assert src.index("_tls_fork.warm()") < first_module
    assert src.index("_tls_fork.install()") < first_module
    assert '_tls_fork.heal(payload["storage"])' in src


def test_warm_completes_a_handshake_without_network():
    assert tls_fork.warm() is True


@pytest.mark.skipif(not hasattr(os, "fork"), reason="no fork")
def test_a_fork_waits_for_the_handshake_under_way():
    """A master thread is inside a handshake (its peer is slow) when the
    worker is forked: the fork happens after it, and the worker connects."""
    out = run("""
        import os, signal, ssl, threading, time
        import tls_fork
        inside, order = threading.Event(), []
        real = ssl.SSLObject.do_handshake
        def slow(self, *a, **k):
            inside.set(); time.sleep(1.0); order.append("handshake ended")
            return real(self, *a, **k)
        ssl.SSLObject.do_handshake = slow
        tls_fork.install(); tls_fork.install()
        def hello():
            side = ssl.create_default_context().wrap_bio(
                ssl.MemoryBIO(), ssl.MemoryBIO(), server_hostname="x")
            try: side.do_handshake()
            except ssl.SSLWantReadError: pass
        t = threading.Thread(target=hello); t.start(); inside.wait(5)
        pid = os.fork()
        if pid == 0:
            signal.alarm(20)
            hello()
            os._exit(0 if order[0] == "handshake ended" else 4)
        assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 0
        t.join(5)
        hello()                      # the parent's gate is open again
        assert tls_fork.GATE._busy == 0 and tls_fork.GATE._forking == 0
        print("ok")
    """)
    assert out.stdout.strip() == "ok", out.stderr


def test_gated_ssl_still_makes_real_connections_and_contexts():
    out = run("""
        import ssl, tls_fork
        tls_fork.install()
        assert tls_fork.warm() is True
        class Own(ssl.SSLContext): pass
        assert type(Own(ssl.PROTOCOL_TLS_CLIENT)) is Own
        import botocore.httpsession, requests, urllib3.util.ssl_ as u
        assert u.create_urllib3_context().verify_mode == ssl.CERT_REQUIRED
        requests.Session().close()
        import threading
        held = tls_fork.GATE
        held.before_fork()              # a fork is under way: this waits
        t = threading.Thread(target=ssl.create_default_context); t.start()
        t.join(0.3); assert t.is_alive()
        held.after_in_parent(); t.join(5); assert not t.is_alive()
        print("ok")
    """)
    assert out.stdout.strip() == "ok", out.stderr


def test_a_handshake_that_never_ends_does_not_hold_the_fork_for_good():
    gate = tls_fork.ForkGate(wait_s=0.2)
    release = threading.Event()

    def stuck():
        with gate:
            release.wait(10)
    t = threading.Thread(target=stuck)
    t.start()
    while not gate._busy:
        time.sleep(0.01)
    began = time.time()
    gate.before_fork()
    assert 0.15 < time.time() - began < 3
    gate.after_in_parent()
    release.set()
    t.join(5)
    assert gate._busy == 0


STUCK = {"passes": 0, "stalled_s": 345,
         "stack": ["ssl.py:1346 do_handshake", "ssl.py:1075 _create"]}


@pytest.mark.parametrize("change", [
    {"passes": 3}, {"stalled_s": None}, {"stalled_s": 60},
    {"stack": ["socket.py:962 getaddrinfo"]}, {"passes": None}])
def test_only_a_worker_born_stuck_is_replaced(change):
    kills = []
    assert not tls_fork.heal({**STUCK, **change},
                             kill=lambda *a: kills.append(a))
    assert not tls_fork.heal(None, kill=lambda *a: kills.append(a))
    assert kills == []


def test_a_stuck_worker_is_replaced_once(monkeypatch):
    monkeypatch.setattr(tls_fork, "_healing", [])
    kills, timers = [], []

    class Timer:
        def __init__(self, s, fn, args=()):
            timers.append((s, args))

        def start(self):
            pass
    kw = dict(kill=lambda *a: kills.append(a), timer=Timer)
    assert tls_fork.heal(STUCK, **kw) is True
    assert tls_fork.heal(STUCK, **kw) is False
    assert kills == [(os.getpid(), signal.SIGTERM)]
    assert timers == [(tls_fork.EXIT_GRACE_S, (0,))]
