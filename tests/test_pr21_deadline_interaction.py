"""Synthetic interaction of the saved-sample restart queue and deadline reserve."""
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

from futureeval_bot import __main__ as cli, api, core


def test_restarted_exhaustion_and_receipt_delay_do_not_consume_fresh_slots(tmp_path, monkeypatch):
    started = datetime(2030, 1, 1, tzinfo=timezone.utc)
    now = [started]
    monkeypatch.setattr(cli, "utcnow", lambda: now[0])
    monkeypatch.setattr(core, "utcnow", lambda: now[0])
    cfg = replace(core.Config(), registration_confirmed=True, live_enabled=True)
    posts = [
        {"id": i, "question": {"id": i, "type": "binary", "status": "open",
                               "open_time": started.isoformat(),
                               "scheduled_close_time": (started + timedelta(seconds=500 + 100 * i
                                   if i <= 2 else 3600 * i)).isoformat()}}
        for i in range(1, 8)
    ]
    path = tmp_path / "synthetic.db"
    with closing(core.State(path)) as state:
        state.set_meta("practice_verified_formats", sorted(core.SUPPORTED))
        state.set_meta("offline_checks_passed", {"passed": True, "config_fingerprint": cfg.fingerprint,
                                               "source_hashes": core.source_hashes()})
        state.discover(core.Contract.from_post(posts[0], cfg.season_project), cfg)
        state.update(1, research=core.canonical({"sources": []}), phase="researched")
        # A completed malformed sample and handled non-OK reservations, before
        # any per-job terminal error is recorded. The cost guard is cleared.
        for i in range(cfg.max_calls_per_question):
            call = state.reserve_call(1, cfg.models[0], cfg, cost_receipt_guard=True)
            if i == 0:
                state.finish_call(call, {"choices": [{"message": {"content": "malformed"}}]},
                                  0, cost_receipt_guard=True)
            else:
                state.release_cost_receipt_guard(call)

    reads, model_calls = [], []
    remote = object.__new__(api.Metaculus)
    remote.user_id = cfg.expected_bot_user_id

    def request(method, path, **kwargs):
        assert method == "GET"
        if path == "/posts/":
            return {"results": posts, "next": None}
        if path == "/questions/bulk-forecast-read/":
            qid = kwargs["params"]["question_ids"]
            reads.append(qid)
            if qid == 2:
                now[0] += timedelta(seconds=450)
            return {"results": [{"question_id": qid, "forecasts": []}]}
        assert path == "/comments/" and kwargs["params"]["author_is_staff"] == "true"
        return {"results": [], "next": None}

    remote.request = request
    submit = Mock()
    monkeypatch.setattr(cli, "reconcile_and_submit", submit)
    research = Mock(return_value={"sources": []})
    monkeypatch.setattr(cli, "research", research)

    with closing(core.State(path)) as state:
        assert not state.meta("cost_guard_halt")
        assert state.job(1)["error"] is None and state.job(1)["payload"] is None

        class StubModel:
            config = cfg

            def rate_limit_circuit_open(self, config):
                return False

            def complete(self, question_id, prompt, index, timeout):
                model_calls.append(question_id)
                call = state.reserve_call(question_id, cfg.models[index], cfg, cost_receipt_guard=True)
                response = {"choices": [{"message": {"content": core.canonical({
                    "probability_yes": .5, "reasoning": "Invented substantive reasoning for the synthetic test."
                })}}]}
                state.finish_call(call, response, 0, cost_receipt_guard=True)

        result = cli.run(cfg, state, remote, StubModel(), max_questions=5)
        assert reads == [2, 3, 4, 5, 6, 7]
        assert [c.args[2] for c in submit.call_args_list] == [3, 4, 5, 6, 7]
        assert model_calls == [qid for qid in range(3, 8) for _ in range(cfg.samples_per_question)]
        assert research.call_count == 5 and not result["failures"]
        assert state.meta("last_run")["questions_considered"] == 5
        assert state.call_count(1) == cfg.max_calls_per_question
        assert state.call_count(2) == 0 and state.job(2)["payload"] is None
        assert not state.meta("cost_guard_halt")
