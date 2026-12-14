"""Synthetic repeated SQLite restart and reserved fresh capacity."""
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from futureeval_bot import __main__ as cli, api, core


@pytest.mark.parametrize("cap,scenario,expected_writes,expected_fresh", [
    (5, "viable", [1, 2, 3, 4], [7]),
    (5, "read_failure", [2, 3, 4], [7]),
    (5, "external", [1, 2, 3, 4, 5], []),
    (5, "no_candidates", [1, 2, 3, 4, 5], []),
    (5, "deadline", [1, 2, 3, 4, 5], []),
    (1, "viable", [], [7]),
    (1, "external", [1], []),
])
def test_frozen_recovery_capacity_across_restarts(tmp_path, monkeypatch, cap, scenario,
                                                  expected_writes, expected_fresh):
    started = datetime(2030, 1, 1, tzinfo=timezone.utc)
    now = [started]
    monkeypatch.setattr(cli, "utcnow", lambda: now[0])
    monkeypatch.setattr(core, "utcnow", lambda: now[0])
    cfg = replace(core.Config(), registration_confirmed=True, live_enabled=True)
    posts = {i: {"id": i, "question": {"id": i, "type": "binary",
                "status": "closed" if i <= 6 else "open",
                "open_time": (started-timedelta(hours=2)).isoformat(),
                "scheduled_close_time": (started+timedelta(hours=-1 if i <= 6 else 2)).isoformat()}}
             for i in range(1, 7 if scenario == "no_candidates" else 9)}
    payload = '{"probability_yes":0.5}'
    marker = "Synthetic frozen marker"
    remote = object.__new__(api.Metaculus)
    remote.user_id = cfg.expected_bot_user_id
    writes, prepared, sequence = [], [], []

    def request(method, path, **kwargs):
        if method == "POST":
            assert path == "/comments/create/"
            qid = kwargs["json"]["on_post"]
            writes.append(qid)
            sequence.append(("frozen", qid))
            raise TimeoutError("Synthetic unresolved comment acknowledgement")
        assert method == "GET"
        if path == "/posts/":
            return {"results": list(posts.values()), "next": None}
        if path.startswith("/posts/"):
            return posts[int(path.split("/")[2])]
        if path == "/questions/bulk-forecast-read/":
            qid = kwargs["params"]["question_ids"]
            if qid == 1 and scenario == "read_failure":
                sequence.append(("frozen_read_failure", qid))
                raise api.ServiceError("Synthetic receipt read failure")
            if qid > 6 and scenario == "deadline":
                sequence.append(("fresh_read", qid))
                now[0] = started + timedelta(hours=2, seconds=-cfg.deadline_reserve_seconds)
            forecasts = [{"author_id": remote.user_id, "forecast_values": [.5,.5]}] if (
                qid <= 6 or scenario == "external") else []
            return {"results": [{"question_id": qid, "forecasts": forecasts}]}
        assert path == "/comments/"
        return {"results": [], "next": None}

    remote.request = request
    model = SimpleNamespace(config=cfg, rate_limit_circuit_open=lambda _: False, complete=Mock())

    def prepare(state, contract, *args):
        prepared.append(contract.question_id)
        sequence.append(("fresh", contract.question_id))
        raise api.ServiceError("Synthetic stop at fresh preparation")

    monkeypatch.setattr(cli, "prepare", prepare)
    db = tmp_path / "synthetic.db"
    with closing(core.State(db)) as state:
        state.set_meta("practice_verified_formats", sorted(core.SUPPORTED))
        state.set_meta("offline_checks_passed", {"passed": True, "config_fingerprint": cfg.fingerprint,
                                               "source_hashes": core.source_hashes()})
        for i, post in posts.items():
            state.discover(core.Contract.from_post(post, cfg.season_project), cfg)
            if i <= 6:
                state.update(i, phase="prepared", payload=payload, explanation=marker)
            else:
                state.update(i, phase="researched", research='{"sources":[]}')
    for iteration in range(1 if scenario == "deadline" else 2):
        writes.clear()
        prepared.clear()
        sequence.clear()
        now[0] = started + timedelta(minutes=iteration+1)
        with closing(core.State(db)) as state:
            cli.run(cfg, state, remote, model, max_questions=cap)
            assert writes == expected_writes
            assert prepared == expected_fresh
            assert len(writes) == len(set(writes))
            assert state.meta("last_run")["questions_considered"] == (
                len(writes) + len(prepared) + int(scenario == "read_failure")) == cap
            expected_sequence = [("frozen", i) for i in writes] + [("fresh", i) for i in prepared]
            if scenario == "deadline":
                expected_sequence.insert(4, ("fresh_read", 7))
            elif scenario == "read_failure":
                expected_sequence.insert(0, ("frozen_read_failure", 1))
            assert sequence == expected_sequence
            assert all(state.job(i)["phase"] == "submitting" for i in writes)
            assert state.db.execute("SELECT count(*) FROM calls").fetchone()[0] == 0
            assert not state.meta("cost_guard_halt")
            model.complete.assert_not_called()
