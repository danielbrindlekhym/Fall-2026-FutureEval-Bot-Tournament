"""Privacy-safe fixed-schema inventory diagnostics for a single hosted operation."""
from __future__ import annotations

import json

SCHEMA_VERSION = 2
FILTER_SHAPE_SCHEMA_VERSION = 3
FAILURE_SUBTYPES = frozenset({
    "none", "transport_timeout", "transport_connection", "transport_other", "http_auth",
    "http_not_found", "http_rate_limited", "http_server_exhausted", "http_other",
    "response_top_level_shape", "response_results_shape", "response_post_shape",
    "response_question_shape", "continuation_missing", "continuation_fragment",
    "continuation_query_missing", "continuation_origin_or_path", "continuation_query_syntax",
    "continuation_offset_invalid", "continuation_filter_mismatch",
    "continuation_repeated_or_nonadvancing", "page_limit_exhausted",
    "supported_metadata_invalid", "state_read_failed", "state_write_failed",
    "other_inventory", "unknown",
})
DISPOSITIONS = frozenset({
    "not_started", "terminal_no_next", "terminal_boundary_checked", "next_validated", "continuation_rejected",
    "request_failed", "response_shape_failed", "page_limit_reached", "unknown",
})
DIAGNOSTIC_KEYS_V1 = frozenset({
    "schema_version", "status", "failure_subtype", "pagination_disposition",
    "pages_completed", "items_received", "last_page_items", "pagination_complete",
})
DIAGNOSTIC_KEYS_V2 = DIAGNOSTIC_KEYS_V1 | {"filter_mismatch_shape"}
DIAGNOSTIC_KEYS_V3 = DIAGNOSTIC_KEYS_V2
# Keep the historical public name for code that imported the v2 key set.
DIAGNOSTIC_KEYS = DIAGNOSTIC_KEYS_V2
FILTER_SHAPE_KEYS_V2 = frozenset({
    "keys_equal", "key_multiplicities_equal", "decoded_values_equal",
    "expected_pair_count", "actual_pair_count", "pair_count_capped",
})
FILTER_SHAPE_KEYS = FILTER_SHAPE_KEYS_V2
FILTER_SHAPE_KEYS_V3 = frozenset({
    "schema_version", "status", "reason", "expected_pair_count", "actual_pair_count",
    "pair_count_capped", "missing_expected_key_count", "repeated_expected_key_excess_count",
    "shared_key_value_mismatch_count", "unknown_key_pair_count", "mismatch_detected",
    "continuation_allowed",
})
FILTER_SHAPE_UNAVAILABLE_REASONS = frozenset({
    "expected_pairs_invalid", "expected_field_limit_exceeded", "expected_key_allowlist_mismatch",
    "continuation_input_invalid", "continuation_url_limit_exceeded", "continuation_url_invalid",
    "continuation_fragment_present", "continuation_query_missing", "query_field_limit_exceeded",
    "query_syntax_invalid", "continuation_query_invalid",
})
BINDING_KEYS = frozenset({
    "operation_id", "repository", "workflow_path", "workflow_run_id",
    "workflow_run_attempt", "source_sha", "config_fingerprint", "started_at",
})
UNKNOWN_DIAGNOSTICS = {
    "schema_version": SCHEMA_VERSION, "status": "unknown", "failure_subtype": "unknown",
    "pagination_disposition": "unknown", "pages_completed": None,
    "items_received": None, "last_page_items": None, "pagination_complete": None,
    "filter_mismatch_shape": None,
}


def _integer(value, maximum):
    return type(value) is int and 0 <= value <= maximum


def _valid_filter_shape(value):
    if not isinstance(value, dict) or set(value) != FILTER_SHAPE_KEYS:
        return False
    if any(type(value[key]) is not bool for key in (
            "keys_equal", "key_multiplicities_equal", "decoded_values_equal", "pair_count_capped")):
        return False
    return (_integer(value["expected_pair_count"], 64)
            and _integer(value["actual_pair_count"], 64)
            and (not value["pair_count_capped"]
                 or value["expected_pair_count"] == 64 or value["actual_pair_count"] == 64))


def _valid_filter_shape_v3(value):
    if not isinstance(value, dict) or set(value) != FILTER_SHAPE_KEYS_V3:
        return False
    if value.get("schema_version") != FILTER_SHAPE_SCHEMA_VERSION or type(value.get("schema_version")) is not int:
        return False
    if value.get("status") not in {"available", "unavailable"}:
        return False
    reason = value.get("reason")
    if (reason is not None and
            (not isinstance(reason, str) or reason not in FILTER_SHAPE_UNAVAILABLE_REASONS)):
        return False
    if (value["status"] == "available") != (reason is None):
        return False
    if type(value.get("pair_count_capped")) is not bool or value.get("continuation_allowed") is not False:
        return False
    for key in ("expected_pair_count", "actual_pair_count"):
        if value.get(key) is not None and not _integer(value[key], 64):
            return False
    mismatch = value.get("mismatch_detected")
    if value["status"] == "available":
        for key, cap in (("missing_expected_key_count", 5), ("repeated_expected_key_excess_count", 5),
                         ("shared_key_value_mismatch_count", 5), ("unknown_key_pair_count", 64)):
            if not _integer(value.get(key), cap):
                return False
        if type(value.get("expected_pair_count")) is not int or type(value.get("actual_pair_count")) is not int:
            return False
        if type(mismatch) is not bool or not mismatch:
            return False
        if value["pair_count_capped"] and value["expected_pair_count"] != 64 and value["actual_pair_count"] != 64:
            return False
    else:
        if mismatch is not None or any(value.get(key) is not None for key in (
                "missing_expected_key_count", "repeated_expected_key_excess_count",
                "shared_key_value_mismatch_count", "unknown_key_pair_count")):
            return False
    if value["pair_count_capped"] and value.get("expected_pair_count") != 64 and value.get("actual_pair_count") != 64:
        return False
    return True


def validate_diagnostics(value):
    if not isinstance(value, dict) or value.get("schema_version") not in (1, 2, 3):
        return None
    version = value["schema_version"]
    expected_keys = DIAGNOSTIC_KEYS_V1 if version == 1 else DIAGNOSTIC_KEYS_V2 if version == 2 else DIAGNOSTIC_KEYS_V3
    if set(value) != expected_keys or type(value.get("schema_version")) is not int:
        return None
    if not isinstance(value.get("status"), str) or value.get("status") not in {"complete", "failed", "partial", "unknown"}:
        return None
    if not isinstance(value.get("failure_subtype"), str) or value.get("failure_subtype") not in FAILURE_SUBTYPES:
        return None
    if not isinstance(value.get("pagination_disposition"), str) or value.get("pagination_disposition") not in DISPOSITIONS:
        return None
    pages, items, last = (value.get("pages_completed"), value.get("items_received"),
                          value.get("last_page_items"))
    if pages is not None and not _integer(pages, 30):
        return None
    if items is not None and not _integer(items, 3000):
        return None
    if last is not None and not _integer(last, 100):
        return None
    if value.get("pagination_complete") is not None and type(value.get("pagination_complete")) is not bool:
        return None
    if items is not None and pages is not None and items > pages * 100:
        return None
    if last is not None and items is not None and last > items:
        return None
    if pages == 0 and ((items is not None and items != 0) or (last is not None and last != 0)):
        return None
    status, subtype, disposition, complete = (
        value["status"], value["failure_subtype"], value["pagination_disposition"],
        value["pagination_complete"])
    shape = value.get("filter_mismatch_shape")
    if version in (2, 3):
        shape_valid = (_valid_filter_shape(shape) if version == 2 else
                       _valid_filter_shape_v3(shape))
        if shape is not None and not shape_valid:
            return None
        if subtype == "continuation_filter_mismatch" and shape is None:
            return None
        if subtype != "continuation_filter_mismatch" and shape is not None:
            return None
        if version == 3 and subtype != "continuation_filter_mismatch":
            return None
    if disposition == "terminal_boundary_checked" and (
            version != 2 or complete is not True or type(items) is not int or items < 1
            or type(last) is not int or last >= 100 or type(pages) is not int
            or pages + (1 if last == 0 else 2) > 30):
        return None
    if status == "complete":
        if (subtype != "none" or disposition not in ("terminal_no_next", "terminal_boundary_checked") or complete is not True
                or not _integer(pages, 30) or pages < 1 or not _integer(items, 3000)
                or not _integer(last, 100)):
            return None
    elif status == "unknown":
        if (subtype != "unknown" or disposition != "unknown" or complete is not None
                or pages is not None or items is not None or last is not None):
            return None
    elif subtype == "none":
        return None
    if status == "partial" and complete is True:
        return None
    if disposition == "continuation_rejected" and complete is not False:
        return None
    if complete is True and disposition not in ("terminal_no_next", "terminal_boundary_checked"):
        return None
    keys = (
        "schema_version", "status", "failure_subtype", "pagination_disposition",
        "pages_completed", "items_received", "last_page_items", "pagination_complete")
    clean = {key: value[key] for key in keys}
    if version in (2, 3):
        clean["filter_mismatch_shape"] = shape
    return clean


def summary_diagnostics(raw, expected_binding, operation_status):
    """Project only schema fields after exact operation binding; fail closed to unknown."""
    try:
        record = json.loads(raw) if isinstance(raw, str) else raw
        if not isinstance(record, dict) or set(record) != {"binding", "diagnostics"}:
            return dict(UNKNOWN_DIAGNOSTICS)
        binding = record["binding"]
        if not isinstance(binding, dict) or set(binding) != BINDING_KEYS:
            return dict(UNKNOWN_DIAGNOSTICS)
        if not isinstance(expected_binding, dict) or binding != expected_binding:
            return dict(UNKNOWN_DIAGNOSTICS)
        clean = validate_diagnostics(record["diagnostics"])
        if clean is None:
            return dict(UNKNOWN_DIAGNOSTICS)
        if clean["status"] == "complete" and operation_status != "completed":
            return dict(UNKNOWN_DIAGNOSTICS)
        return clean
    except (TypeError, ValueError, json.JSONDecodeError):
        return dict(UNKNOWN_DIAGNOSTICS)


class InventoryDiagnostics:
    """Best-effort persistence; instrumentation failure never masks inventory outcome."""

    def __init__(self, state):
        self.state = state
        self.binding = None
        self.key = None
        self.remote = None
        self.progress = dict(UNKNOWN_DIAGNOSTICS)
        try:
            operation_id = state.active_operation_id
            if operation_id:
                row = state.db.execute(
                    "SELECT operation_id,repository,workflow_path,workflow_run_id,workflow_run_attempt,"
                    "source_sha,config_fingerprint,started_at,status FROM operations WHERE operation_id=?",
                    (operation_id,)).fetchone()
                if row is not None and row["status"] == "started":
                    self.binding = {key: row[key] for key in BINDING_KEYS}
                    self.key = "inventory_diagnostics:" + operation_id
        except Exception:
            self.binding = self.key = None
        self._save(UNKNOWN_DIAGNOSTICS)

    def attach(self, remote):
        self.remote = remote

    def _progress(self):
        try:
            if self.remote is not None:
                progress = self.remote.inventory_progress()
                if isinstance(progress, dict):
                    return progress
        except Exception:
            pass
        return {}

    def _save(self, value):
        clean = validate_diagnostics(value)
        if self.binding is None or self.key is None or clean is None:
            return
        try:
            self.state.set_meta(self.key, {"binding": self.binding, "diagnostics": clean})
        except Exception:
            # Missing/failed persistence is rendered as unknown by the summary reader.
            pass

    def failed(self, subtype="unknown", *, disposition=None, progress=None):
        if subtype not in FAILURE_SUBTYPES or subtype == "none":
            subtype = "unknown"
        p = progress if isinstance(progress, dict) else self._progress()
        current_disposition = disposition or p.get("pagination_disposition", "unknown")
        if current_disposition not in DISPOSITIONS:
            current_disposition = "unknown"
        pages, items, last = p.get("pages_completed"), p.get("items_received"), p.get("last_page_items")
        pagination_complete = p.get("pagination_complete")
        if current_disposition == "continuation_rejected":
            pagination_complete = False
        if type(pagination_complete) not in (bool, type(None)):
            pagination_complete = None
        shape = p.get("filter_mismatch_shape")
        schema_version = (FILTER_SHAPE_SCHEMA_VERSION if subtype == "continuation_filter_mismatch"
                          and isinstance(shape, dict) and shape.get("schema_version") == FILTER_SHAPE_SCHEMA_VERSION
                          else SCHEMA_VERSION)
        record = {
            "schema_version": schema_version, "status": "failed", "failure_subtype": subtype,
            "pagination_disposition": current_disposition, "pages_completed": pages,
            "items_received": items, "last_page_items": last,
            "pagination_complete": pagination_complete,
            "filter_mismatch_shape": shape,
        }
        if validate_diagnostics(record) is None:
            record.update(pages_completed=None, items_received=None, last_page_items=None,
                          pagination_disposition="unknown", pagination_complete=None)
            if subtype == "none":
                record["failure_subtype"] = "unknown"
        self.progress = record
        self._save(record)

    def complete(self):
        p = self._progress()
        record = {
            "schema_version": SCHEMA_VERSION, "status": "complete", "failure_subtype": "none",
            "pagination_disposition": p.get("pagination_disposition"),
            "pages_completed": p.get("pages_completed"), "items_received": p.get("items_received"),
            "last_page_items": p.get("last_page_items"), "pagination_complete": p.get("pagination_complete"),
            "filter_mismatch_shape": None,
        }
        if validate_diagnostics(record) is None:
            self.failed("unknown")
        else:
            self.progress = record
            self._save(record)


def collect_inventory(remote, project, state, config, diagnostics, *, supported,
                      contract_factory, is_future, service_error, on_invalid_post):
    """Complete the full page chain and discovery transaction before returning any work."""
    diagnostics.attach(remote)
    try:
        posts = remote.posts(project)
    except Exception as error:
        subtype = getattr(error, "failure_subtype", None)
        disposition = getattr(error, "pagination_disposition", None)
        progress = remote.inventory_progress() if hasattr(remote, "inventory_progress") else None
        if disposition == "continuation_rejected":
            progress = {
                "pages_completed": getattr(error, "pages_completed", None),
                "items_received": getattr(error, "items_received", None),
                "last_page_items": getattr(error, "last_page_items", None),
                "pagination_disposition": disposition, "pagination_complete": False,
                "filter_mismatch_shape": getattr(error, "filter_mismatch_shape", None),
            }
        if not subtype:
            subtype = getattr(remote, "inventory_failure_subtype", "unknown")
        if not disposition:
            disposition = getattr(remote, "inventory_pagination_disposition", None)
        diagnostics.failed(subtype, disposition=disposition, progress=progress)
        raise
    contracts, skipped = {}, 0
    for post in posts:
        if not isinstance(post, dict):
            diagnostics.failed("response_post_shape", disposition="response_shape_failed")
            raise service_error("Inventory post shape invalid")
        question = post.get("question")
        if question is not None and not isinstance(question, dict):
            diagnostics.failed("response_question_shape", disposition="response_shape_failed")
            raise service_error("Inventory question shape invalid")
        q = question or {}
        if q.get("type") not in supported:
            skipped += 1
            continue
        try:
            contract = contract_factory(post, project)
        except (ValueError, KeyError, TypeError):
            diagnostics.failed("supported_metadata_invalid")
            try:
                on_invalid_post(post)
            except Exception:
                # Optional telemetry must not replace the primary metadata failure.
                pass
            raise service_error("Supported question metadata failed validation") from None
        if is_future(contract):
            continue
        try:
            state.discover(contract, config)
        except Exception:
            diagnostics.failed("state_write_failed")
            raise
        contracts[contract.question_id] = contract
    diagnostics.complete()
    return posts, contracts, skipped

