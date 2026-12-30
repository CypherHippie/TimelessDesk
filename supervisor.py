"""Supervisor: keeps desk.py AND dashboard.py running. Restarts either one
after a crash and logs every restart (also into db.sqlite events).
Works on Windows and Linux (no Unix-only signals or paths)."""
import os
import signal
import subprocess
import sys
import time

BASE = os.path.dirname(os.path.abspath(__file__))
PY = sys.executable
LOG = os.path.join(BASE, "logs", "supervisor.log")
os.makedirs(os.path.dirname(LOG), exist_ok=True)
STOP_FILE = os.path.join(BASE, "supervisor.stop")
stop = False

CHILDREN = [
    # name, script, pid file, log file
    ("desk.py", "desk.py", "desk.pid", "desk.stdout.log"),
    ("dashboard.py", "dashboard.py", "dashboard.pid", "dashboard.stdout.log"),
]


def log(msg):
    sys.path.insert(0, BASE)
    import db
    line = "%s %s" % (db.ts(), msg)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def db_event(kind, detail):
    try:
        sys.path.insert(0, BASE)
        import db
        c = db.connect()
        db.event(c, kind, detail)
        c.close()
    except Exception:
        pass


def _term(*_):
    global stop
    stop = True


def _pid_alive(pid):
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            out = subprocess.run(["tasklist", "/FI", "PID eq %d" % pid, "/NH", "/FO", "CSV"],
                                 capture_output=True, text=True, timeout=10,
                                 creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
            return ('"%d"' % pid) in out
        except Exception:
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


PLANNED_RESTART_MAX_AGE = 120  # seconds; older marker files are stale and ignored


def consume_planned_restart(name, base=None, now=None):
    """GB-41: True when a fresh planned-restart marker exists for child `name`
    (e.g. 'desk.py'). Markers: planned_restart_<name>.flag (per child, deleted when used)
    or planned_restart_<stem>.flag (e.g. planned_restart_desk.flag), or the shared
    planned_restart.flag (covers both children; left in place and expires by age).
    Fresh = modified no more than PLANNED_RESTART_MAX_AGE seconds ago. Stale markers are
    removed."""
    base = base or BASE
    now = time.time() if now is None else now
    stem = name[:-3] if name.endswith(".py") else name
    found = False
    for fn, shared in (("planned_restart_%s.flag" % name, False),
                       ("planned_restart_%s.flag" % stem, False),
                       ("planned_restart.flag", True)):
        path = os.path.join(base, fn)
        try:
            if not os.path.exists(path):
                continue
            age = now - os.path.getmtime(path)
            fresh = -5 <= age <= PLANNED_RESTART_MAX_AGE
            if fresh:
                found = True
                if not shared:
                    try:
                        os.remove(path)
                    except Exception:
                        pass
            elif not shared or age > PLANNED_RESTART_MAX_AGE:
                try:
                    os.remove(path)
                except Exception:
                    pass
        except Exception:
            pass
    return found


class Child:
    def __init__(self, name, script, pidfile, logfile):
        self.name = name
        self.script = os.path.join(BASE, script)
        self.pidfile = os.path.join(BASE, pidfile)
        self.logfile = os.path.join(BASE, "logs", logfile)
        self.proc = None
        self.out = None
        self.runs = 0
        self.started = 0.0
        self.backoff = 2
        self.next_start = 0.0

    def start(self):
        env = dict(os.environ)
        env["TIMELESS_DASHBOARD_WATCH_PARENT"] = "1"
        self.out = open(self.logfile, "a", encoding="utf-8")
        kwargs = {}
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self.proc = subprocess.Popen([PY, self.script], cwd=BASE, stdout=self.out, stderr=self.out,
                                     env=env, **kwargs)
        with open(self.pidfile, "w") as f:
            f.write(str(self.proc.pid))
        self.runs += 1
        self.started = time.time()
        if self.runs > 1:
            log("restarted %s pid=%d (restart #%d)" % (self.name, self.proc.pid, self.runs - 1))
            if consume_planned_restart(self.name):
                # GB-41: a deploy/planned restart is not a crash, so clean-nights stay accurate
                log("planned restart of %s (marker file)" % self.name)
                db_event("RESTART_PLANNED", "%s restarted pid=%d" % (self.name, self.proc.pid))
            else:
                db_event("RESTART_AFTER_CRASH", "%s restarted pid=%d" % (self.name, self.proc.pid))
        else:
            log("started %s pid=%d" % (self.name, self.proc.pid))

    def stop(self):
        if self.proc is None or self.proc.poll() is not None:
            return
        self.proc.terminate()
        try:
            self.proc.wait(10)
        except Exception:
            self.proc.kill()
            try:
                self.proc.wait(5)
            except Exception:
                pass


def main():
    global stop
    signal.signal(signal.SIGINT, _term)
    signal.signal(signal.SIGTERM, _term)
    if hasattr(signal, "SIGBREAK"):  # Windows Ctrl+Break
        signal.signal(signal.SIGBREAK, _term)
    try:
        if os.path.exists(STOP_FILE):
            os.remove(STOP_FILE)
    except Exception:
        pass
    with open(os.path.join(BASE, "supervisor.pid"), "w") as f:
        f.write(str(os.getpid()))
    log("supervisor started pid=%d" % os.getpid())
    children = [Child(*c) for c in CHILDREN if os.path.exists(os.path.join(BASE, c[1]))]
    for ch in children:
        ch.start()
    while not stop:
        time.sleep(1)
        if os.path.exists(STOP_FILE):
            stop = True
            break
        for ch in children:
            if ch.proc is not None and ch.proc.poll() is None:
                continue
            if ch.proc is not None:
                rc = ch.proc.returncode
                ran = time.time() - ch.started
                log("%s pid=%d exited rc=%s after %.0fs" % (ch.name, ch.proc.pid, rc, ran))
                ch.backoff = 2 if ran > 60 else min(ch.backoff * 2, 60)
                ch.next_start = time.time() + ch.backoff
                ch.proc = None
                try:
                    ch.out.close()
                except Exception:
                    pass
            if ch.proc is None and time.time() >= ch.next_start:
                ch.start()
    for ch in children:
        ch.stop()
    try:
        if os.path.exists(STOP_FILE):
            os.remove(STOP_FILE)
    except Exception:
        pass
    log("supervisor stopped; " + " and ".join(ch.name for ch in children) + " stopped")


if __name__ == "__main__":
    main()
