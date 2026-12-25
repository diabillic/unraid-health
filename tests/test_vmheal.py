from types import SimpleNamespace

from unraid import userscripts, vmheal
from unraid.findings import Finding
from unraid.state import State

CFG = SimpleNamespace(userscripts_enabled=True)
NOW = 1_800_000_000


def vm(**over):
    return {"name": "pbs", "healthy": True, "problem": None, "action": None, "fixed": False, "waiting": None,
            "confirming": False, "gave_up": False, "error": None, "down_since": None} | over


def down(**over):
    return vm(healthy=False, problem="its web address doesn't answer", down_since=NOW - 720) | over


def state():
    return State("/nonexistent/state.json")


def run(st, *vms, reply=None, cfg=CFG):
    def call():
        if isinstance(reply, Exception):
            raise reply
        return reply if reply is not None else {"configured": True, "skipped": None, "vms": list(vms)}
    return vmheal.run(cfg, st, NOW, call)


def test_healthy_is_silent():
    assert run(state(), vm()) == []
    assert run(state(), reply={"configured": False, "skipped": None, "vms": []}) == []


def test_not_called_without_ssh():
    assert run(state(), reply=AssertionError("must not connect"), cfg=SimpleNamespace(userscripts_enabled=False)) == []


def test_first_failed_check_is_not_an_alert_yet():
    assert run(state(), down(confirming=True, waiting="checking again before acting")) == []


def test_repair_is_announced_once_as_fixed():
    [f] = run(state(), down(healthy=True, action="power cycled it", fixed=True))
    assert f.once and f.resolved
    assert "`pbs`" in f.summary and "web address" in f.summary and "power cycled it" in f.summary and "12 min" in f.summary


def test_failed_repair_is_an_error_until_healthy():
    st = state()
    [f] = run(st, down(action="restarted its services"))
    assert f.key == "vmheal:pbs" and f.severity == "error" and not f.once
    assert "restarted its services" in f.summary
    assert run(st, vm()) == []


def test_repair_command_error_is_shown():
    [f] = run(state(), down(action="started it", error="Cannot access storage file"))
    assert "Cannot access storage file" in f.summary


def test_waiting_for_the_ups_says_so():
    [f] = run(state(), down(waiting="the UPS is on battery"))
    assert f.severity == "warning" and "the UPS is on battery" in f.summary


def test_giving_up_is_its_own_alert_and_keeps_the_open_one():
    fs = run(state(), down(gave_up=True))
    assert [f.key for f in fs] == ["vmheal:pbs", "vmheal:pbs:gave-up"]
    assert all(f.severity == "error" for f in fs)


def test_known_problem_is_kept_when_a_cycle_cannot_check():
    st = state()
    run(st, down(action="started it"))
    assert [f.key for f in run(st, reply=userscripts.ReportError("ssh exit 255"))] == ["vmheal:pbs"]
    assert [f.key for f in run(st, reply={"configured": True, "skipped": "another check is running", "vms": []})] == ["vmheal:pbs"]
    assert [f.key for f in run(st, reply={"error": "unknown command"})] == ["vmheal:pbs"]
    assert run(st, vm()) == []


def test_vm_dropped_from_the_list_is_forgotten():
    st = state()
    run(st, down(action="started it"))
    assert run(st, vm(name="other")) == []
    assert run(st, reply=userscripts.ReportError("x")) == []


def test_runs_in_the_cycle_and_a_crash_does_not_lose_it(monkeypatch):
    from unraid import __main__ as main
    sent = []
    monkeypatch.setattr(main, "Checks", lambda *a: SimpleNamespace(run=lambda: [], unchecked=[], report=None))
    monkeypatch.setattr(main.autoupdate, "run", lambda *a: [])
    monkeypatch.setattr(main, "escalate", lambda *a: None)
    for m in (main.summary, main.appdata_backup, main.space):
        monkeypatch.setattr(m, "run", lambda *a: None)
    cfg = SimpleNamespace(pools_enabled=False, release_notes=False, userscripts_enabled=True)
    notifier = SimpleNamespace(send=lambda findings, *a, **k: sent.append(findings), outbox=None)
    st = state()
    st.save = lambda: None
    monkeypatch.setattr(main.vmheal, "run", lambda *a: [Finding("vmheal:pbs", "pbs down")])
    main.run_cycle(cfg, None, st, notifier)

    def boom(*a):
        raise RuntimeError("x")
    monkeypatch.setattr(main.vmheal, "run", boom)
    main.run_cycle(cfg, None, st, notifier)
    assert [[f.key for f in fs] for fs in sent] == [["vmheal:pbs"], []]
