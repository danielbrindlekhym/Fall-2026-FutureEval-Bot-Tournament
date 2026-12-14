from contextlib import closing
from dataclasses import asdict, replace
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
import time

import pytest

from futureeval_bot import __main__ as cli, api, core


START = datetime(2030, 1, 1, tzinfo=timezone.utc)
PAYLOAD = '{"probability_yes":0.5}'
MARKER = "Synthetic frozen marker"


@pytest.mark.parametrize(
    "current,frozen,remaining,receipt_delay,staff_delay,saved,expected",
    [
        (600, 300, 450, 0, 0, "none", ("missed", 0, 0, 0, None)),
        (300, 600, 450, 0, 0, "none", ("discovered", 0, 0, 0, None)),
        (600, 300, 700, 150, 0, "none", ("discovered", 1, 0, 0, None)),
        (300, 600, 700, 150, 0, "none", ("discovered", 1, 0, 0, None)),
        (300, 300, 400, 150, 0, "none", ("discovered", 1, 0, 0, None)),
        (300, 300, 400, 0, 100, "none", ("discovered", 1, 1, 0, None)),
        (300, 300, 400, 0, 0, "research_crosses", ("researched", 1, 1, 1, None)),
        (300, 300, 400, 0, 0, "none", ("researched", 1, 1, 1, 100)),
        (600, 300, 900, 0, 0, "none", ("researched", 1, 1, 1, 300)),
        (300, 600, 900, 0, 0, "none", ("researched", 1, 1, 1, 300)),
        (600, 300, 450, 0, 0, "sample", ("researched", 0, 0, 0, None)),
        (300, 600, 450, 0, 0, "sample", ("researched", 0, 0, 0, None)),
        (600, 300, 700, 150, 0, "sample", ("researched", 1, 0, 0, None)),
        (600, 300, 450, 0, 0, "payload", ("verified", 1, 0, 0, None)),
    ],
)
def test_run_respects_both_deadline_reserves(monkeypatch, current, frozen, remaining,
                                            receipt_delay, staff_delay, saved, expected):
    now = [START]
    monkeypatch.setattr(cli, "utcnow", lambda: now[0])
    monkeypatch.setattr(core, "utcnow", lambda: now[0])
    config = replace(core.Config(), registration_confirmed=True, live_enabled=True,
                     deadline_reserve_seconds=current)
    job_config = replace(config, deadline_reserve_seconds=frozen)
    post = {"id": 10, "question": {"id": 11, "type": "binary", "status": "open",
            "open_time": (START - timedelta(hours=1)).isoformat(),
            "scheduled_close_time": (START + timedelta(seconds=remaining)).isoformat()}}
    remote = object.__new__(api.Metaculus)
    remote.user_id = config.expected_bot_user_id
    receipts = staff = 0

    def request(method, path, **kwargs):
        nonlocal receipts, staff
        assert method == "GET"
        if path == "/posts/":
            return {"results": [post], "next": None}
        if path == "/questions/bulk-forecast-read/":
            receipts += 1
            now[0] += timedelta(seconds=receipt_delay)
            forecasts = [{"author_id": remote.user_id, "forecast_values": [.5, .5]}] if saved == "payload" else []
            return {"results": [{"question_id": 11, "forecasts": forecasts}]}
        assert path == "/comments/"
        if kwargs["params"].get("author_is_staff") == "true":
            staff += 1
            now[0] += timedelta(seconds=staff_delay)
            return {"results": [], "next": None}
        assert saved == "payload" and kwargs["params"]["is_private"] == "true"
        return {"results": [{"id": 12, "author": {"id": remote.user_id},
                             "on_post": 10, "is_private": True, "text": MARKER}], "next": None}

    remote.request = request
    model = Mock(config=config)
    model.rate_limit_circuit_open.return_value = False
    def research_response(*args):
        if saved == "research_crosses":
            now[0] += timedelta(seconds=100)
        return {"sources": []}

    research = Mock(side_effect=research_response)
    monkeypatch.setattr(cli, "research", research)
    budgets = []

    def prepare(state, contract, config, model, evidence, stop_at):
        assert config == job_config and model.config == job_config
        budgets.append(round(stop_at - time.monotonic()))
        raise api.ServiceError("Synthetic stop at preparation boundary")

    monkeypatch.setattr(cli, "prepare", prepare)
    with closing(core.State(":memory:")) as state:
        state.discover(core.Contract.from_post(post, config.season_project), job_config)
        state.set_meta("launch_time", START.isoformat())
        state.set_meta("launch_config", asdict(job_config))
        state.set_meta("practice_verified_formats", sorted(core.SUPPORTED))
        state.set_meta("offline_checks_passed", {"passed": True, "config_fingerprint": config.fingerprint,
                                               "source_hashes": core.source_hashes()})
        if saved == "sample":
            state.update(11, research='{"sources":[]}', phase="researched")
            call = state.reserve_call(11, job_config.models[0], job_config)
            state.finish_call(call, {"choices": [{"message": {"content":
                '{"reasoning":"Synthetic valid reasoning for a saved forecast.","probability_yes":0.5}'}}]}, 0)
            before = state.completed_calls(11)
        elif saved == "payload":
            state.update(11, payload=PAYLOAD, explanation=MARKER, phase="prepared")

        cli.run(config, state, remote, model, max_questions=5)
        observed = (state.job(11)["phase"], receipts, staff, research.call_count,
                    budgets[0] if budgets else None)
        assert observed == expected
        assert len(budgets) == int(expected[-1] is not None)
        assert state.call_count(11) == int(saved == "sample")
        if saved == "sample":
            assert state.completed_calls(11) == before
            assert state.job(11)["payload"] is None
        elif saved == "payload":
            assert state.job(11)["payload"] == PAYLOAD
        assert model.config == config
        model.complete.assert_not_called()
