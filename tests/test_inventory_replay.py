"""Replay invented pagination responses through the production run entry point."""
from urllib.parse import urlencode
from unittest.mock import Mock

import pytest

from futureeval_bot import __main__ as command
from futureeval_bot.api import FeedPaginationIncomplete, Metaculus
from futureeval_bot.core import Config, State


@pytest.mark.parametrize("subtype", [
    None, "continuation_filter_mismatch", "continuation_repeated_or_nonadvancing",
    "continuation_offset_invalid", "continuation_missing",
])
def test_inventory_replay(tmp_path, monkeypatch, subtype):
    config = Config()
    expected_params = {"include_coherence": "false", "include_cp_history": "false",
                      "include_cp_scores": "false", "include_movements": "false",
                      "tournaments": config.season_project, "include_descriptions": "true", "with_cp": "false",
              "limit": 100, "order_by": "scheduled_close_time"}
    query = dict(expected_params, offset=100)
    if subtype == "continuation_filter_mismatch":
        query.update({f"invented_{i}": "fixture" for i in range(4)})
    elif subtype == "continuation_repeated_or_nonadvancing":
        query["offset"] = 0
    elif subtype == "continuation_offset_invalid":
        query["offset"] = 101
    first = {"results": [{"id": i} for i in range(1, 101)]}
    if subtype != "continuation_missing":
        first["next"] = "?" + urlencode(query)
    pages = iter([first, {"results": [{"id": 101}], "next": None}])
    offsets = []

    def request(method, path, *, params):
        assert (method, path) == ("GET", "/posts/")
        offsets.append(params["offset"])
        assert params == dict(expected_params, offset=offsets[-1])
        return next(pages)

    remote = object.__new__(Metaculus)
    remote.request = request
    model = Mock()
    monkeypatch.setattr(command, "live_gate", Mock())
    for name in ("research", "prepare", "reconcile_and_submit"):
        monkeypatch.setattr(command, name, Mock(side_effect=AssertionError(name)))
    state = State(tmp_path / "synthetic.db")
    try:
        if subtype is None:
            command.run(config, state, remote, model)
            assert offsets == [0, 100]
            assert remote.inventory_progress()["pagination_complete"] is True
            assert remote.inventory_progress()["items_received"] == 101
        else:
            with pytest.raises(FeedPaginationIncomplete) as caught:
                command.run(config, state, remote, model)
            error = caught.value
            assert error.failure_subtype == subtype
            assert error.pagination_disposition == "continuation_rejected"
            assert (error.pages_completed, error.items_received) == (1, 100)
            assert offsets == [0]
            if subtype == "continuation_filter_mismatch":
                shape = error.filter_mismatch_shape
                assert shape["expected_pair_count"] == 9
                assert shape["actual_pair_count"] == 13
                assert shape["unknown_key_pair_count"] == 4
                for key in ("missing_expected_key_count", "shared_key_value_mismatch_count",
                            "repeated_expected_key_excess_count"):
                    assert shape[key] == 0
        assert model.mock_calls == []
        assert state.db.execute("SELECT COUNT(*) FROM calls").fetchone()[0] == 0
        command.reconcile_and_submit.assert_not_called()
    finally:
        state.close()
