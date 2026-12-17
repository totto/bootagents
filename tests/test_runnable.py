"""Tests for functions.core.runnable.Runnable and the runnables built on it."""
import os, sys
import pytest
from functions.core import runnable
from functions.core.runnable import Runnable


class Echo(Runnable):
    ran = []

    def __init__(self, *args):
        super().__init__()
        self.args = args
    @classmethod
    def from_argv(cls, argv): return cls(*argv)
    def run(self): Echo.ran.append(self.args)


def test_cannot_instantiate_without_run():
    with pytest.raises(TypeError):
        Runnable()


def test_main_builds_from_argv_and_runs():
    Echo.ran.clear()
    Echo.main(["a", "b"])
    assert Echo.ran == [("a", "b")]


def test_main_defaults_to_sys_argv(monkeypatch):
    Echo.ran.clear()
    monkeypatch.setattr(sys, "argv", ["prog", "x"])
    Echo.main()
    assert Echo.ran == [("x",)]


def test_popen_runs_the_class_module_as_a_process(monkeypatch):
    calls = []
    monkeypatch.setattr(runnable.subprocess, "Popen", lambda cmd: calls.append(cmd) or "proc")
    assert Echo.popen("role", 9301) == "proc"
    assert calls == [[sys.executable, "-m", Echo.__module__, "role", "9301"]]


def test_label_defaults_to_the_lowercase_class_name():
    assert Echo().label == "echo"


def test_log_formats_with_label_and_depth_and_keeps_lines():
    e = Echo()
    e.depth = 1
    assert e.log("hi") == "  [echo] hi"
    assert e.record("raw line") == "raw line"
    assert list(e.logs) == ["  [echo] hi", "raw line"]


def test_log_buffer_is_bounded_and_per_instance():
    a, b = Echo(), Echo()
    for i in range(80): a.log(str(i))
    assert len(a.logs) == a.logs.maxlen == 50 and len(b.logs) == 0


def test_context_parser_knows_the_context_flags():
    p = Runnable.context_parser()
    assert vars(p.parse_args([])) == {"depth": 0, "budget": runnable.MAX_AGENTS, "parent_port": None}
    a = p.parse_args(["--depth", "2", "--budget", "3", "--parent-port", "9300"])
    assert (a.depth, a.budget, a.parent_port) == (2, 3, 9300)


def test_spawn_child_passes_context_one_level_deeper(monkeypatch):
    calls = []
    monkeypatch.setattr(runnable.subprocess, "Popen", lambda cmd: calls.append(cmd) or "proc")
    parent = Echo()
    parent.port, parent.depth = 9300, 1
    assert parent.spawn_child(Echo, "researcher", port=9401, budget=5) == "proc"
    assert calls == [[sys.executable, "-m", Echo.__module__, "researcher", "9401",
                      "--depth", "2", "--budget", "5", "--parent-port", "9300"]]


def test_stop_terminates_waits_kills_stragglers_and_waits_for_the_killed():
    class P:
        def __init__(self, hangs): self.hangs, self.events = hangs, []
        def terminate(self): self.events.append("terminate")
        def wait(self, timeout):
            self.events.append("wait")
            if self.hangs: raise TimeoutError
        def kill(self): self.events.append("kill"); self.hangs = False         # a killed process ends
    ok, stuck = P(False), P(True)
    Runnable.stop([ok, stuck])
    assert ok.events == ["terminate", "wait"] and stuck.events == ["terminate", "wait", "kill", "wait"]


def test_stop_does_not_hang_on_a_process_that_cannot_be_reaped():
    class P:
        def terminate(self): pass
        def kill(self): pass
        def wait(self, timeout): raise TimeoutError                             # not even a kill ends it
    Runnable.stop([P()], grace=0)                                               # returns: it does not wait for ever


posix = pytest.mark.skipif(os.name != "posix", reason="signals")


@posix
@pytest.mark.parametrize("frozen", [False, True], ids=["ignores_terminate", "frozen_and_ignores_terminate"])
def test_stop_leaves_no_zombie_behind_a_process_that_will_not_stop(frozen):
    """A real process that ignores SIGTERM (and is frozen with SIGSTOP in the second case) has to be killed, and afterwards its
    process id must be gone: a killed process that is not waited for stays a zombie, which pid_alive counts as alive."""
    import signal, subprocess, time
    from functions import ports
    p = subprocess.Popen([sys.executable, "-c", "import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(600)"])
    time.sleep(0.5)
    if frozen: os.kill(p.pid, signal.SIGSTOP)
    Runnable.stop([p], grace=0.5)
    assert p.returncode == -signal.SIGKILL and not ports.pid_alive(p.pid)


@posix
def test_stop_lets_a_process_that_stops_on_terminate_go_without_killing_it():
    import signal, subprocess, time
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(600)"])
    time.sleep(0.3)
    Runnable.stop([p], grace=5)
    assert p.returncode == -signal.SIGTERM


def test_main_watches_the_parent_when_there_is_one(monkeypatch):
    watched = []
    monkeypatch.setattr(runnable, "watch_parent", watched.append)
    class Child(Echo):
        parent_port = 9300
    Echo.ran.clear()
    Child.main([])
    assert watched == [9300] and Echo.ran == [()]
    watched.clear(); Echo.main([])
    assert watched == []


def test_watch_parent_exits_after_repeated_misses():
    import threading
    dead = threading.Event()
    runnable.watch_parent(1, interval=0.01, misses=3, check=lambda: False, on_dead=dead.set)
    assert dead.wait(2)


def test_watch_parent_stays_alive_while_the_parent_answers():
    import threading
    dead = threading.Event()
    runnable.watch_parent(1, interval=0.01, misses=3, check=lambda: True, on_dead=dead.set)
    assert not dead.wait(0.2)


def test_popen_resolves_the_module_name_inside_a_python_dash_m_process(monkeypatch):
    """In `python -m pkg.mod` the class's module is __main__; popen must still start `pkg.mod`."""
    import types
    calls = []
    monkeypatch.setattr(runnable.subprocess, "Popen", lambda cmd: calls.append(cmd))
    monkeypatch.setattr(sys.modules["__main__"], "__spec__", types.SimpleNamespace(name="pkg.mod"), raising=False)
    Main = type("Main", (Runnable,), {"run": lambda self: None, "__module__": "__main__"})
    Main.popen("x")
    assert calls == [[sys.executable, "-m", "pkg.mod", "x"]]


def test_popen_refuses_when_run_as_a_plain_script(monkeypatch):
    monkeypatch.setattr(sys.modules["__main__"], "__spec__", None, raising=False)
    Main = type("Main", (Runnable,), {"run": lambda self: None, "__module__": "__main__"})
    with pytest.raises(RuntimeError):
        Main.popen()


def test_all_bootagents_runnables_share_the_base_class():
    from client.demo import Demo
    from bootagents.lead import Lead
    from client.monitor import Monitor
    from bootagents.worker import Worker
    for cls in (Demo, Lead, Monitor, Worker):
        assert issubclass(cls, Runnable)


def test_worker_from_argv():
    from bootagents.worker import Worker
    w = Worker.from_argv(["critic", "9400"])
    assert (w.role, w.port) == ("critic", 9400)


def test_demo_from_argv_defaults():
    from client.demo import Demo, DEFAULT_REQUEST
    assert Demo.from_argv([]).request == DEFAULT_REQUEST
    assert Demo.from_argv(["hi"]).request == "hi"
