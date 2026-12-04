"""Exercise the five-slot queue with synthetic contracts and local SQLite receipts."""
import json
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

from futureeval_bot import __main__ as command, core


@pytest.mark.parametrize(("scenario", "expected"), [
    ("exhausted", [2, 3, 4, 5, 6]),
    ("saved_completion", [1, 2, 3, 4, 5]),
    ("frozen_payload", [6, 2, 3, 4, 5]),
    ("practice", []),
])
def test_five_slot_queue(tmp_path, monkeypatch, scenario, expected):
    now = datetime(2030, 1, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(core, "utcnow", lambda: now)
    config = core.Config()
    frozen = replace(config, max_calls_per_question=2)
    practice = scenario == "practice"
    project = config.practice_project if practice else config.season_project
    state = core.State(tmp_path / "synthetic.db")
    contracts = {}
    response = {"choices": [{"message": {"content": json.dumps({
        "probability_yes": 0.5, "reasoning": "Synthetic reasoning for the offline queue regression."
    })}}]}
    try:
        for qid in range(6, 0, -1):
            contract = core.Contract(qid, qid, "binary", "Synthetic", "", "", "",
                                     (now + timedelta(hours=qid)).isoformat(), now.isoformat(), project)
            contracts[qid] = contract
            state.discover(contract, frozen if qid == 1 else config)
            state.update(qid, research="{}")

        for index in range(frozen.max_calls_per_question):
            call = state.reserve_call(1, frozen.models[0], frozen, cost_receipt_guard=True)
            if scenario == "saved_completion" and index == 0:
                state.finish_call(call, response, 0, cost_receipt_guard=True)
            else:
                state.release_cost_receipt_guard(call)
        state.update(1, error="Prior synthetic failure")
        if scenario == "frozen_payload":
            state.update(6, payload='{"probability_yes":0.5}', phase="prepared", error="Retry")

        model = Mock(config=config)
        model.rate_limit_circuit_open.return_value = False

        def complete(qid, prompt, index, timeout):
            cfg = model.config
            call = state.reserve_call(qid, cfg.models[0], cfg, cost_receipt_guard=True)
            state.finish_call(call, response, 0, cost_receipt_guard=True)

        model.complete.side_effect = complete
        remote = Mock()
        remote.forecasts.return_value = []
        reconcile = Mock()
        monkeypatch.setattr(command, "live_gate", lambda *args: None)
        monkeypatch.setattr(command, "collect_inventory", lambda *args, **kwargs: ([], contracts, []))
        monkeypatch.setattr(command, "reconcile_and_submit", reconcile)
        remote.feed_pages = []
        if practice:
            monkeypatch.setattr(state, "incomplete_reservation_counts", Mock(side_effect=AssertionError))
        result = command.run(config, state, remote, model, practice=practice, max_questions=5)
        assert [call.args[2] for call in reconcile.call_args_list] == expected
        assert state.call_count(1) == frozen.max_calls_per_question
        assert state.call_count(6) == (2 if scenario == "exhausted" else 0)
        if practice:
            state.incomplete_reservation_counts.assert_not_called()
            assert [failure["question_id"] for failure in result["failures"]] == [1]
        else:
            assert result["failures"] == []
    finally:
        state.close()
