from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path
from urllib.parse import urlencode

ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "futureeval_bot"


def _load_production_modules():
    package = types.ModuleType("candidate_futureeval_bot")
    package.__path__ = [str(PACKAGE)]
    sys.modules[package.__name__] = package

    core = types.ModuleType("candidate_futureeval_bot.core")
    for name in ("Config", "Contract", "State"):
        setattr(core, name, type(name, (), {}))
    core.canonical = lambda value: value
    core.utcnow = lambda: None
    sys.modules[core.__name__] = core

    readiness = types.ModuleType("candidate_futureeval_bot.readiness")
    readiness.ReadinessStopped = type("ReadinessStopped", (Exception,), {})
    readiness.check = lambda *args, **kwargs: None
    sys.modules[readiness.__name__] = readiness

    loaded = {}
    for short, filename in (
        ("filter_shape_diagnostic", "filter_shape_diagnostic.py"),
        ("api", "api.py"),
        ("inventory_diagnostics", "inventory_diagnostics.py"),
    ):
        name = f"{package.__name__}.{short}"
        spec = importlib.util.spec_from_file_location(name, PACKAGE / filename)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
        loaded[short] = module

    spec = importlib.util.spec_from_file_location(
        "candidate_operational_summary", PACKAGE / "operational_summary.py")
    summary = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = summary
    spec.loader.exec_module(summary)
    loaded["summary"] = summary
    return loaded


def _binding():
    return {
        "operation_id": 7,
        "repository": "danielbrindlekhym/Fall-2026-FutureEval-Bot-Tournament",
        "workflow_path": ".github/workflows/forecast.yml",
        "workflow_run_id": "77",
        "workflow_run_attempt": "1",
        "source_sha": "a" * 40,
        "config_fingerprint": "b" * 64,
        "started_at": "2026-11-30T10:00:00Z",
    }


def _outer(shape, *, version=3, subtype="continuation_filter_mismatch"):
    value = {
        "schema_version": version,
        "status": "failed",
        "failure_subtype": subtype,
        "pagination_disposition": "continuation_rejected" if subtype == "continuation_filter_mismatch" else "request_failed",
        "pages_completed": 1,
        "items_received": 100,
        "last_page_items": 100,
        "pagination_complete": False,
    }
    if version != 1:
        value["filter_mismatch_shape"] = shape
    return value


def test_real_api_mismatch_attaches_count_only_shape_and_stops_before_next_request():
    modules = _load_production_modules()
    api = modules["api"]
    remote = object.__new__(api.Metaculus)
    remote.BASE = "https://www.metaculus.com/api"
    remote.inventory_failure_subtype = "unknown"
    remote.inventory_pagination_disposition = "not_started"
    remote.feed_pages = []
    calls = []
    pairs = [
        ("include_coherence", "false"),
        ("include_cp_history", "false"),
        ("include_cp_scores", "false"),
        ("include_movements", "false"),
        ("tournaments", "33121"),
        ("with_cp", "false"),
        ("limit", "100"),
        ("order_by", "scheduled_close_time"),
        ("order_by", "duplicate"),
        ("tournaments", "33121"),
        ("private_marker", "x"),
        ("private_marker", "y"),
        ("offset", "100"),
    ]

    def request(method, path, **kwargs):
        calls.append((method, path, kwargs))
        return {"results": [{}], "next": "/api/posts/?" + urlencode(pairs)}

    remote.request = request
    try:
        remote.posts(33121)
    except api.FeedPaginationIncomplete as error:
        shape = error.filter_mismatch_shape
    else:
        raise AssertionError("filter drift must remain a hard pagination failure")

    assert len(calls) == 1, "mismatch must stop before any continuation request"
    assert shape["schema_version"] == 3 and shape["status"] == "available"
    assert shape["expected_pair_count"] == 9
    assert shape["actual_pair_count"] == 12
    assert shape["missing_expected_key_count"] == 1
    assert shape["repeated_expected_key_excess_count"] == 2
    assert shape["shared_key_value_mismatch_count"] == 2
    assert shape["unknown_key_pair_count"] == 2
    assert shape["mismatch_detected"] is True
    assert shape["continuation_allowed"] is False
    assert "private_marker" not in json.dumps(shape)
    assert "duplicate" not in json.dumps(shape)
    assert "posts/?" not in json.dumps(shape)

    progress = remote.inventory_progress()
    progress["filter_mismatch_shape"] = shape
    record = _outer(shape)
    assert modules["inventory_diagnostics"].validate_diagnostics(record) == record


def test_producer_uses_v3_only_for_filter_shape_and_preserves_v2_defaults():
    diagnostics = _load_production_modules()["inventory_diagnostics"]

    class State:
        active_operation_id = 7

        class DB:
            @staticmethod
            def execute(*_args):
                return type("Row", (), {"fetchone": lambda self: {
                    "operation_id": 7,
                    "repository": _binding()["repository"],
                    "workflow_path": _binding()["workflow_path"],
                    "workflow_run_id": "77",
                    "workflow_run_attempt": "1",
                    "source_sha": "a" * 40,
                    "config_fingerprint": "b" * 64,
                    "started_at": _binding()["started_at"],
                    "status": "started",
                }})()

        db = DB()

        def set_meta(self, key, value):
            self.saved = (key, value)

    state = State()
    recorder = diagnostics.InventoryDiagnostics(state)
    v3_shape = {
        "schema_version": 3, "status": "available", "reason": None,
        "expected_pair_count": 5, "actual_pair_count": 9, "pair_count_capped": False,
        "missing_expected_key_count": 0, "repeated_expected_key_excess_count": 2,
        "shared_key_value_mismatch_count": 2, "unknown_key_pair_count": 2,
        "mismatch_detected": True, "continuation_allowed": False,
    }
    recorder.failed("continuation_filter_mismatch", disposition="continuation_rejected",
                    progress={"pagination_disposition": "continuation_rejected",
                              "pagination_complete": False, "pages_completed": 1,
                              "items_received": 100, "last_page_items": 100,
                              "filter_mismatch_shape": v3_shape})
    assert recorder.progress["schema_version"] == 3
    assert recorder.progress["filter_mismatch_shape"] == v3_shape
    assert diagnostics.validate_diagnostics(recorder.progress) == recorder.progress

    recorder.failed("continuation_query_missing", disposition="continuation_rejected",
                    progress={"pagination_disposition": "continuation_rejected",
                              "pagination_complete": False, "pages_completed": 1,
                              "items_received": 100, "last_page_items": 100})
    assert recorder.progress["schema_version"] == 2
    assert recorder.progress["filter_mismatch_shape"] is None


def test_v1_v2_and_v3_producer_and_operational_summary_compatibility():
    modules = _load_production_modules()
    diag = modules["inventory_diagnostics"]
    summary = modules["summary"]
    v1 = _outer(None, version=1, subtype="continuation_query_missing")
    v1["pagination_disposition"] = "continuation_rejected"
    v2shape = {
        "keys_equal": False,
        "key_multiplicities_equal": False,
        "decoded_values_equal": False,
        "expected_pair_count": 5,
        "actual_pair_count": 9,
        "pair_count_capped": False,
    }
    v2 = _outer(v2shape, version=2)
    v3shape = {
        "schema_version": 3,
        "status": "available",
        "reason": None,
        "expected_pair_count": 5,
        "actual_pair_count": 9,
        "pair_count_capped": False,
        "missing_expected_key_count": 0,
        "repeated_expected_key_excess_count": 2,
        "shared_key_value_mismatch_count": 2,
        "unknown_key_pair_count": 2,
        "mismatch_detected": True,
        "continuation_allowed": False,
    }
    v3 = _outer(v3shape)
    binding = _binding()

    for record in (v1, v2, v3):
        assert diag.validate_diagnostics(record) == record
        persisted = {"binding": binding, "diagnostics": record}
        assert diag.summary_diagnostics(persisted, binding, "failed") == record
        assert summary._summary_inventory_diagnostics(persisted, binding, "failed") == record


def test_invalid_v3_shape_is_unknown_in_both_readers_and_cannot_open_pagination():
    modules = _load_production_modules()
    diag = modules["inventory_diagnostics"]
    summary = modules["summary"]
    bad_shape = {
        "schema_version": 3,
        "status": "available",
        "reason": None,
        "expected_pair_count": 5,
        "actual_pair_count": 9,
        "pair_count_capped": False,
        "missing_expected_key_count": 0,
        "repeated_expected_key_excess_count": 2,
        "shared_key_value_mismatch_count": 2,
        "unknown_key_pair_count": 2,
        "mismatch_detected": True,
        "continuation_allowed": True,
    }
    record = _outer(bad_shape)
    binding = _binding()
    persisted = {"binding": binding, "diagnostics": record}
    assert diag.validate_diagnostics(record) is None
    assert diag.summary_diagnostics(persisted, binding, "failed")["status"] == "unknown"
    assert summary._summary_inventory_diagnostics(persisted, binding, "failed")["status"] == "unknown"


def test_unavailable_v3_shape_is_preserved_as_diagnostic_only():
    modules = _load_production_modules()
    from candidate_futureeval_bot.filter_shape_diagnostic import classify_filter_drift
    shape = classify_filter_drift([("other", "x")], "/api/posts/?offset=2")
    assert shape["status"] == "unavailable"
    assert shape["reason"] == "expected_key_allowlist_mismatch"
    record = _outer(shape)
    assert modules["inventory_diagnostics"].validate_diagnostics(record) == record
    assert modules["summary"]._valid_diagnostics(record) == record
