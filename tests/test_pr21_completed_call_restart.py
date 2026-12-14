"""Synthetic SQLite restart and queue audit for PR21."""
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

from futureeval_bot import __main__ as cli, api, core


class Interrupted(BaseException):
    pass


@pytest.mark.parametrize("usable", [False, True], ids=["malformed", "usable"])
def test_restart(tmp_path, monkeypatch, usable):
    now = datetime(2030, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(cli, "utcnow", lambda: now)
    monkeypatch.setattr(core, "utcnow", lambda: now)
    monkeypatch.setattr(api, "check_readiness", Mock())
    monkeypatch.setattr(cli, "research", Mock(return_value={"sources": []}))
    submit = Mock()
    monkeypatch.setattr(cli, "reconcile_and_submit", submit)
    cfg = replace(core.Config(), registration_confirmed=True, live_enabled=True)
    remote = Mock(feed_pages=[])
    remote.forecasts.return_value = []
    remote.comments.return_value = []
    remote.posts.return_value = [
        {"id": i, "question": {"id": i, "type": "binary", "status": "open",
         "open_time": now.isoformat(), "scheduled_close_time": (now + timedelta(hours=i)).isoformat()}}
        for i in range(1, 7)
    ]
    path = tmp_path / "synthetic.db"
    transport = Mock()
    monkeypatch.setattr(api.requests, "Session", Mock(return_value=transport))

    def model(state):
        client = api.FreeModel(cfg, state, "invented")
        client.catalog = {m: {"id": m, "pricing": {"prompt": "0", "completion": "0"}}
                          for m in cfg.models}
        return client

    with closing(core.State(path)) as state:
        state.set_meta("practice_verified_formats", sorted(core.SUPPORTED))
        state.set_meta("offline_checks_passed", {"passed": True, "config_fingerprint": cfg.fingerprint,
                                                 "source_hashes": core.source_hashes()})
        good = core.canonical({"probability_yes": .5, "reasoning": "Invented substantive reasoning for the synthetic queue test."})
        first = {"usage": {"cost": 0}, "choices": [{"message": {"content": good if usable else "malformed"}}]}
        transport.post.side_effect = [Mock(ok=True, json=Mock(return_value=first)),
                                      Mock(ok=False, status_code=503), Mock(ok=False, status_code=503)]
        release = state.release_cost_receipt_guard

        def interrupt_after_release(call_id):
            release(call_id)
            if state.call_count(1) == cfg.max_calls_per_question:
                raise Interrupted

        monkeypatch.setattr(state, "release_cost_receipt_guard", interrupt_after_release)
        with pytest.raises(Interrupted):
            cli.run(cfg, state, remote, model(state), max_questions=5)
        assert submit.call_count == 0

    with closing(core.State(path)) as state:
        assert not state.meta("cost_guard_halt")
        job = state.job(1)
        assert job["error"] is None and job["payload"] is None
        assert len(state.completed_calls(1)) == 1
        transport.reset_mock()
        transport.post.side_effect = None
        assert state.call_count(1) == 3
        response = {"usage": {"cost": 0}, "choices": [{"message": {"content": core.canonical(
            {"probability_yes": .5, "reasoning": "Invented substantive reasoning for the synthetic queue test."}
        )}}]}
        transport.post.return_value = Mock(ok=True, json=Mock(return_value=response))
        queries = []
        state.db.set_trace_callback(queries.append)
        result = cli.run(cfg, state, remote, model(state), max_questions=5)
        assert sum("GROUP BY calls.question_id" in query for query in queries) == 1
        assert [c.args[2] for c in submit.call_args_list] == ([1, 2, 3, 4, 5] if usable else [2, 3, 4, 5, 6])
        assert [f["question_id"] for f in result["failures"]] == []
        assert state.meta("last_run")["questions_considered"] == 5
        assert state.call_count(1) == 3 and state.call_count(6) == (0 if usable else 2)
        assert transport.post.call_count == (8 if usable else 10)


def test_inconclusive_recovery_retains_priority(monkeypatch):
    from futureeval_bot import forecast

    contract = Mock(question_id=1, kind="numeric")
    state = Mock()
    state.completed_calls.return_value = [{"cost": 0, "response": "{}"}]
    validation = Mock(side_effect=RuntimeError("Synthetic unexpected parser failure"))
    monkeypatch.setattr(forecast, "parse_sample", validation)
    assert forecast.may_recover_saved_sample(state, contract)
    validation.assert_not_called()
    contract.kind = "binary"
    assert forecast.may_recover_saved_sample(state, contract)
    validation.assert_called_once()
