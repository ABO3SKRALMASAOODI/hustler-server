"""TLS that survives gunicorn's fork.

30 Dec 2026: after a deploy one of the three web workers could not open any
HTTPS connection. Its first call sat in ``do_handshake`` for over eight
minutes on a socket with a 5 s timeout, because it was not waiting on the
network: gunicorn preloads the app in its master, a master thread was inside
OpenSSL when the worker was forked, and the worker got a copy of OpenSSL's
lock held by a thread that does not exist there. Google sign-in, checkout,
storage and model calls on that worker can only hang, and /healthz stays ok.
Forking during a process's first handshake reproduces it
(tests/test_tls_fork.py).

* ``warm()`` runs OpenSSL's one-time setup on the main thread, before any
  module starts a thread.
* ``install()`` makes a fork wait for the handshakes, contexts and
  certificate loads under way in the parent; new ones start right after the fork.
* ``heal()`` replaces a worker that came up stuck all the same: gunicorn
  starts a new one in its place.
"""

import functools
import os
import signal
import ssl
import threading
import time

# The handshakes in this app have socket timeouts of 5 to 30 s.
FORK_WAIT_S = 30.0
# One probe pass is a handful of calls of at most 15 s each.
STUCK_AFTER_S = 120.0
EXIT_GRACE_S = 40.0


def warm():
    """One TLS 1.3 ClientHello with the system certificates loaded, and one
    complete TLS 1.2 handshake in memory. No network, never raises."""
    try:
        hello = ssl.create_default_context()
        side = hello.wrap_bio(ssl.MemoryBIO(), ssl.MemoryBIO(),
                              server_hostname="localhost")
        try:
            side.do_handshake()
        except ssl.SSLWantReadError:
            pass
        a = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        a.check_hostname = False
        a.verify_mode = ssl.CERT_NONE
        b = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        for ctx in (a, b):      # anonymous: no key or certificate to keep
            ctx.maximum_version = ssl.TLSVersion.TLSv1_2
            ctx.set_ciphers("AECDH-AES256-SHA:@SECLEVEL=0")
        up, down = ssl.MemoryBIO(), ssl.MemoryBIO()
        sides = [a.wrap_bio(down, up), b.wrap_bio(up, down, server_side=True)]
        for _ in range(8):
            for side in list(sides):
                try:
                    side.do_handshake()
                    sides.remove(side)
                except ssl.SSLWantReadError:
                    pass
            if not sides:
                return True
        return False
    except Exception:  # noqa: BLE001: a saving, never a reason not to boot
        return False


class ForkGate:
    """Counts the OpenSSL calls under way; a fork waits for them to end and
    holds back new ones until it is done."""

    def __init__(self, wait_s=FORK_WAIT_S):
        self.wait_s = float(wait_s)
        self._new()

    def _new(self):
        self._cond = threading.Condition(threading.Lock())
        self._busy = 0
        self._forking = 0
        self._here = threading.local()

    def __enter__(self):
        depth = getattr(self._here, "depth", 0)
        with self._cond:
            if not depth:       # a nested call never waits for its own fork
                self._cond.wait_for(lambda: not self._forking,
                                    timeout=self.wait_s)
            self._busy += 1
        self._here.depth = depth + 1
        return self

    def __exit__(self, *exc):
        self._here.depth -= 1
        with self._cond:
            self._busy -= 1
            self._cond.notify_all()
        return False

    def before_fork(self):
        mine = getattr(self._here, "depth", 0)
        with self._cond:
            self._forking += 1
            self._cond.wait_for(lambda: self._busy <= mine,
                                timeout=self.wait_s)

    def after_in_parent(self):
        with self._cond:
            self._forking -= 1
            self._cond.notify_all()


GATE = ForkGate()
_installed = []


def _gated(cls, name):
    """Run ``cls.name`` inside the gate. A classmethod or __new__ keeps its
    kind; the first argument is the instance or the class either way."""
    raw = cls.__dict__[name]
    real = getattr(raw, "__func__", raw)

    @functools.wraps(real)
    def call(first, *args, **kwargs):
        with GATE:
            return real(first, *args, **kwargs)
    kind = type(raw) if isinstance(raw, (classmethod, staticmethod)) else None
    setattr(cls, name, kind(call) if kind else call)


def _through_gate(real):
    def call(self, *args, **kwargs):
        with GATE:
            return real(self, *args, **kwargs)
    call.__name__ = real.__name__
    return call


def install():
    """Idempotent. subprocess is untouched: it execs, and runs no fork hook."""
    if _installed or not hasattr(os, "register_at_fork"):
        return
    _installed.append(True)
    # Every call that enters OpenSSL's shared state with the GIL released.
    _gated(ssl.SSLContext, "__new__")
    for cls in (ssl.SSLSocket, ssl.SSLObject):
        _gated(cls, "_create")
        _gated(cls, "do_handshake")
    # Inherited from the C base class: a plain override on the subclass.
    for name in ("load_verify_locations", "set_default_verify_paths",
                 "load_cert_chain"):
        real = getattr(ssl.SSLContext, name)
        setattr(ssl.SSLContext, name, _through_gate(real))
    os.register_at_fork(before=GATE.before_fork,
                        after_in_parent=GATE.after_in_parent,
                        after_in_child=GATE._new)


_healing = []


def heal(storage_status, kill=os.kill, exit_=os._exit, timer=threading.Timer):
    """Called by /healthz with this process's storage status. A process whose
    very first store probe has not returned after STUCK_AFTER_S was born
    stuck: end it gracefully, so gunicorn puts a working one in its place.
    One that has ever finished a pass is never touched. True when it acts."""
    st = storage_status or {}
    if (_healing or st.get("passes") != 0
            or (st.get("stalled_s") or 0) < STUCK_AFTER_S
            or not any("do_handshake" in str(f)
                       for f in st.get("stack") or [])):
        return False
    _healing.append(time.time())
    print(f"[tls] worker {os.getpid()} was forked with OpenSSL locked "
          f"({st.get('stalled_s')} s in its first handshake): replacing it",
          flush=True)
    # A request thread stuck the same way would hold up the exit for good.
    t = timer(EXIT_GRACE_S, exit_, args=(0,))
    t.daemon = True
    t.start()
    kill(os.getpid(), signal.SIGTERM)
    return True
