"""PR19-only sanitized collection diagnostic, invoked as Python stdin from repo root."""

import errno
import hashlib
import importlib.metadata
import importlib.util
import io
import json
import os
import pathlib
import re
import runpy
import shlex
import socket
import subprocess
import sys
import tempfile
import time
from collections import Counter, defaultdict
from contextlib import redirect_stderr, redirect_stdout

import pytest


ROOT = pathlib.Path.cwd().resolve()
DIAG_ROOT = pathlib.Path(os.environ["DIAGNOSTIC_ROOT"])
TAG = os.environ["DIAGNOSTIC_TAG"]
SAFE_EXCEPTION_CLASSES = {
    "AssertionError", "ConftestImportFailure", "FileNotFoundError", "ImportError",
    "KeyError", "ModuleNotFoundError", "OSError", "Other", "PermissionError",
    "RuntimeError", "TypeError", "ValueError",
}
SAFE_EXCEPTION_MODULES = {
    "_pytest.config", "builtins", "futureeval_bot", "importlib", "os", "pluggy",
    "pytest", "socket", "tempfile", "tests", "other",
}
SAFE_TOP_LEVEL_MODULES = {
    "_pytest", "builtins", "futureeval_bot", "importlib", "os", "pluggy",
    "pytest", "socket", "tempfile", "tests", "none", "other",
}

EXPECTED_BASELINE_ADDITIONS = frozenset(('tests/test_inventory_diagnostics.py::InventoryDiagnosticsTests::test_complete_feed_requires_terminal_page_and_successful_discovery', 'tests/test_inventory_diagnostics.py::InventoryDiagnosticsTests::test_every_invalid_continuation_fails_closed_after_one_page', 'tests/test_inventory_diagnostics.py::InventoryDiagnosticsTests::test_exact_operation_binding_and_unknown_fallback', 'tests/test_inventory_diagnostics.py::InventoryDiagnosticsTests::test_failed_diagnostic_persistence_does_not_mask_primary_error', 'tests/test_inventory_diagnostics.py::InventoryDiagnosticsTests::test_invalid_post_telemetry_failure_preserves_metadata_error_and_subtype', 'tests/test_inventory_diagnostics.py::InventoryDiagnosticsTests::test_metadata_and_state_write_failures_are_distinct', 'tests/test_inventory_diagnostics.py::InventoryDiagnosticsTests::test_page_30_terminal_and_multi_page_contiguous_feed_complete_at_existing_cap', 'tests/test_inventory_diagnostics.py::InventoryDiagnosticsTests::test_page_30_valid_continuation_fails_without_request_31', 'tests/test_inventory_diagnostics.py::InventoryDiagnosticsTests::test_read_only_operational_summary_emits_only_bound_diagnostic_schema', 'tests/test_inventory_diagnostics.py::InventoryDiagnosticsTests::test_rejected_continuation_never_reaches_discovery', 'tests/test_inventory_diagnostics.py::InventoryDiagnosticsTests::test_request_failures_map_to_fixed_transport_and_http_enums', 'tests/test_inventory_diagnostics.py::InventoryDiagnosticsTests::test_schema_enum_null_bounds_and_complete_semantics'))
REFERENCE_BASELINE_DIGEST = "f9eb354c599a3fd401278fbf4dde5c5e4df3929a0956a374a9df01471df1537d"
REFERENCE_BASELINE_COUNT = 294
REFERENCE_BASE_COMMIT = "238a6c43a7daa75ae0d8a51065374de94692fcef"
REFERENCE_BASE_TREE = "74aedb8b8ecc75868d72ccfb48049a31921bab1e"
EXPECTED_REFERENCE_PYTEST = "9.1.1"
REFERENCE_COLLECTION_DIGEST = "f82299c1df62ba323b30dbd8693851701287e371b2ccf9aedef6affe1984c32e"


def atomic_json(path, value):
    temp_path = path.with_suffix(path.suffix + ".tmp")
    with temp_path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temp_path, path)


def valid_name(value, dotted=False):
    if not isinstance(value, str) or not value or len(value) > 128:
        return False
    return all(part.isidentifier() for part in (value.split(".") if dotted else [value]))


def safe_exception_class(value):
    return value if value in SAFE_EXCEPTION_CLASSES else "Other"


def safe_exception_module(value):
    return value if value in SAFE_EXCEPTION_MODULES else "other"


def safe_top_level_module(value):
    top_level = value.split(".", 1)[0] if isinstance(value, str) else "other"
    return top_level if top_level in SAFE_TOP_LEVEL_MODULES else "other"


def named_rule(lines, marker, required):
    matches = [line for line in lines if marker in line]
    return len(matches) == 1 and all(piece in matches[0] for piece in required)


def exact_comment_rule_tokens(lines, marker):
    matches = []
    for line in lines:
        try:
            tokens = shlex.split(line, comments=False, posix=True)
        except (TypeError, ValueError):
            return None
        if not tokens or tokens[0] != "-A":
            continue
        comments = []
        index = 0
        while index < len(tokens):
            if tokens[index] == "--comment":
                if index + 1 >= len(tokens):
                    return None
                comments.append(tokens[index + 1])
                index += 2
            else:
                index += 1
        if marker in comments:
            matches.append(tokens)
    return matches


def established_rule_matches(lines, marker):
    matches = exact_comment_rule_tokens(lines, marker)
    if matches is None or len(matches) != 1:
        return False
    tokens = matches[0]
    if "!" in tokens or tokens.count("-A") != 1 or tokens[:2] != ["-A", "OUTPUT"]:
        return False

    modules = []
    comments = []
    states = []
    jumps = []
    index = 2
    while index < len(tokens):
        option = tokens[index]
        if option not in ("-m", "--comment", "--ctstate", "-j", "--jump"):
            return False
        if index + 1 >= len(tokens):
            return False
        value = tokens[index + 1]
        if option == "-m":
            modules.append(value)
        elif option == "--comment":
            comments.append(value)
        elif option == "--ctstate":
            states.append(value)
        else:
            jumps.append(value)
        index += 2

    if modules.count("conntrack") != 1 or modules.count("comment") != 1 or len(modules) != 2:
        return False
    if comments != [marker] or len(states) != 1 or len(jumps) != 1 or jumps[0] != "ACCEPT":
        return False
    state_items = states[0].split(",")
    return (
        len(state_items) == 2
        and all(state_items)
        and len(set(state_items)) == 2
        and set(state_items) == {"ESTABLISHED", "RELATED"}
    )


def empty_firewall_diagnostics():
    markers = ("loopback", "established", "blocked_new")
    return {
        "rule_save": {
            family: {
                "result": "not_run",
                "exit_code": None,
                "marker_counts_capped_at_2": {marker: None for marker in markers},
            }
            for family in ("ipv4", "ipv6")
        },
        "probes": {
            name: {"result": "not_run", "errno": "none"}
            for name in ("loopback", "new_outbound_ipv4")
        },
    }


def safe_errno_category(value):
    categories = {
        errno.ECONNREFUSED: "connection_refused",
        errno.EHOSTUNREACH: "host_unreachable",
        errno.ENETUNREACH: "network_unreachable",
        errno.EACCES: "permission_denied",
        errno.EPERM: "permission_denied",
        errno.ETIMEDOUT: "timed_out",
    }
    return categories.get(value, "other") if type(value) is int else "none"


def test_loopback_socket():
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
            server.bind(("127.0.0.1", 0))
            server.listen(1)
            server.settimeout(1)
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as client:
                client.settimeout(1)
                client.connect(server.getsockname())
                accepted, _ = server.accept()
                accepted.close()
        return True, "allowed", "none"
    except OSError as exc:
        return False, "probe_error", safe_errno_category(exc.errno)
    except BaseException:
        return False, "probe_error", "other"


def test_new_outbound_socket_is_blocked():
    allowed_rejections = {
        errno.ECONNREFUSED,
        errno.EHOSTUNREACH,
        errno.ENETUNREACH,
        errno.EACCES,
        errno.EPERM,
    }
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
            probe.settimeout(1)
            code = probe.connect_ex(("198.51.100.1", 443))
            if code in allowed_rejections:
                return True, "blocked", safe_errno_category(code)
            if code == 0:
                return False, "reachable", "none"
            return False, "unexpected_error", safe_errno_category(code)
    except OSError as exc:
        return False, "probe_error", safe_errno_category(exc.errno)
    except BaseException:
        return False, "probe_error", "other"


def preflight():
    checks = {}
    firewall_diagnostics = empty_firewall_diagnostics()
    tmp = pathlib.Path(os.environ["TMPDIR"]).resolve()
    checks["cwd_is_checkout_root"] = (
        (ROOT / "tests" / "conftest.py").is_file()
        and (ROOT / "futureeval_bot").is_dir()
    )
    checks["checkout_root_on_sys_path"] = "" in sys.path or any(
        pathlib.Path(entry or ".").resolve() == ROOT for entry in sys.path
    )
    checks["effective_temp_matches_env"] = pathlib.Path(tempfile.gettempdir()).resolve() == tmp
    try:
        fd, name = tempfile.mkstemp(prefix="pr19-preflight-", dir=str(tmp))
        with os.fdopen(fd, "wb") as stream:
            stream.write(b"bounded-diagnostic")
            stream.flush()
            os.fsync(stream.fileno())
        checks["tempfile_roundtrip"] = pathlib.Path(name).read_bytes() == b"bounded-diagnostic"
        pathlib.Path(name).unlink()
    except OSError:
        checks["tempfile_roundtrip"] = False
    try:
        with pathlib.Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as summary:
            summary.write("\n### PR19 sanitized collection preflight\n")
        checks["summary_file_writable"] = True
    except OSError:
        checks["summary_file_writable"] = False
    try:
        from _pytest.capture import CaptureManager

        manager = CaptureManager("fd")
        manager.start_global_capturing()
        manager.stop_global_capturing()
        checks["pytest_capture_initializes"] = True
    except BaseException:
        checks["pytest_capture_initializes"] = False
    checks["pytest_discoverable"] = importlib.util.find_spec("pytest") is not None
    checks["futureeval_bot_discoverable"] = importlib.util.find_spec("futureeval_bot") is not None
    try:
        runpy.run_path(str(ROOT / "tests" / "conftest.py"), run_name="__pr19_preflight_conftest__")
        checks["conftest_import"] = True
    except BaseException:
        checks["conftest_import"] = False

    rule_specs = {
        "ipv4": ("iptables-save", {
            "loopback": ("loopback_rule_v4", TAG + "-v4-lo", ["-o lo", "-j ACCEPT"]),
            "established": ("established_rule_v4", TAG + "-v4-established", ["--ctstate ESTABLISHED,RELATED", "-j ACCEPT"]),
            "blocked_new": ("blocked_new_socket_rule_v4", TAG + "-v4-reject", ["-j REJECT"]),
        }),
        "ipv6": ("ip6tables-save", {
            "loopback": ("loopback_rule_v6", TAG + "-v6-lo", ["-o lo", "-j ACCEPT"]),
            "established": ("established_rule_v6", TAG + "-v6-established", ["--ctstate ESTABLISHED,RELATED", "-j ACCEPT"]),
            "blocked_new": ("blocked_new_socket_rule_v6", TAG + "-v6-reject", ["-j REJECT"]),
        }),
    }
    for family, (tool, specs) in rule_specs.items():
        diagnostic = firewall_diagnostics["rule_save"][family]
        try:
            saved = subprocess.run(["sudo", tool, "-t", "filter"], capture_output=True, text=True)
            code = saved.returncode
            if type(code) is not int or not 0 <= code <= 255:
                diagnostic["result"] = "invalid_exit"
                continue
            diagnostic["exit_code"] = code
            diagnostic["result"] = "success" if code == 0 else "nonzero_exit"
            if code != 0:
                continue
            if not isinstance(saved.stdout, str):
                diagnostic["result"] = "invalid_output"
                continue
            lines = saved.stdout.splitlines()
            for marker_name, (check_name, marker, required) in specs.items():
                if marker_name == "established":
                    matching = exact_comment_rule_tokens(lines, marker)
                    diagnostic["marker_counts_capped_at_2"][marker_name] = (
                        None if matching is None else min(len(matching), 2)
                    )
                    checks[check_name] = established_rule_matches(lines, marker)
                else:
                    matching = [line for line in lines if marker in line]
                    diagnostic["marker_counts_capped_at_2"][marker_name] = min(len(matching), 2)
                    checks[check_name] = len(matching) == 1 and all(piece in matching[0] for piece in required)
        except BaseException:
            diagnostic["result"] = "launch_error"

    checks.setdefault("loopback_rule_v4", False)
    checks.setdefault("loopback_rule_v6", False)
    checks.setdefault("established_rule_v4", False)
    checks.setdefault("established_rule_v6", False)
    checks.setdefault("blocked_new_socket_rule_v4", False)
    checks.setdefault("blocked_new_socket_rule_v6", False)

    loopback_ok, loopback_result, loopback_errno = test_loopback_socket()
    checks["loopback_socket_allowed"] = loopback_ok
    firewall_diagnostics["probes"]["loopback"] = {"result": loopback_result, "errno": loopback_errno}
    outbound_ok, outbound_result, outbound_errno = test_new_outbound_socket_is_blocked()
    checks["blocked_new_socket_probe_v4"] = outbound_ok
    firewall_diagnostics["probes"]["new_outbound_ipv4"] = {"result": outbound_result, "errno": outbound_errno}
    return checks, firewall_diagnostics


candidate_baseline_ids = []

def collection_result():
    expected_new = {
        "tests/test_inventory_diagnostics.py::InventoryDiagnosticsTests::test_filter_mismatch_shape_distinguishes_structure_without_values",
        "tests/test_inventory_diagnostics.py::InventoryDiagnosticsTests::test_decoded_equivalent_filter_is_accepted_and_pair_counts_are_bounded",
        "tests/test_inventory_diagnostics.py::InventoryDiagnosticsTests::test_filter_mismatch_shape_is_persisted_and_summary_projection_is_fixed",
    }
    expected_collisions = {
        "tests/test_receipt_guard.py::test_invalid_cost_never_allows_another_post[false-nan]": [
            "tests/test_receipt_guard.py::test_invalid_cost_never_allows_another_post[False-NaN]",
            "tests/test_receipt_guard.py::test_invalid_cost_never_allows_another_post[False-nan]",
        ],
        "tests/test_receipt_guard.py::test_invalid_cost_never_allows_another_post[true-nan]": [
            "tests/test_receipt_guard.py::test_invalid_cost_never_allows_another_post[True-NaN]",
            "tests/test_receipt_guard.py::test_invalid_cost_never_allows_another_post[True-nan]",
        ],
    }
    record = {
        "pytest_execution_confirmed": False,
        "collection_hook_reached": False,
        "counts": {"baseline": None, "new": None, "total": None},
        "checks": {},
        "baseline_digest": None,
        "exit_code": None,
        "failure_category": None,
        "failure_stage": None,
        "exception_source": "unknown",
        "exception_class": None,
        "exception_module": None,
        "normalized_top_level_module": None,
    }

    def record_exception(exc, stage):
        cls = type(exc)
        record["failure_stage"] = stage
        record["exception_class"] = safe_exception_class(cls.__name__)
        record["exception_module"] = safe_exception_module(cls.__module__)
        cause = exc.__cause__ or exc.__context__
        if cause is None:
            record["exception_source"] = "direct_exception"
            record["normalized_top_level_module"] = "none"
        else:
            record["exception_source"] = "nested_cause"
            name = getattr(cause, "name", None)
            if isinstance(name, str) and re.fullmatch(r"[A-Za-z_][A-Za-z0-9_.]*", name):
                record["normalized_top_level_module"] = safe_top_level_module(name)
            else:
                record["normalized_top_level_module"] = safe_top_level_module(type(cause).__module__)
        record["failure_category"] = (
            "pytest_initial_conftest_import" if stage == "initial_conftests" else "pytest_configuration"
        )

    class CollectionIdentity:
        @pytest.hookimpl(wrapper=True, tryfirst=True)
        def pytest_load_initial_conftests(self, early_config, parser, args):
            try:
                result = yield
                return result
            except BaseException as exc:
                record_exception(exc, "initial_conftests")
                raise

        @pytest.hookimpl(wrapper=True, tryfirst=True)
        def pytest_sessionstart(self, session):
            record["pytest_execution_confirmed"] = True
            try:
                result = yield
                return result
            except BaseException as exc:
                record_exception(exc, "session_start")
                raise

        def pytest_collection_finish(self, session):
            record["collection_hook_reached"] = True
            nodeids = [item.nodeid for item in session.items]
            counts = Counter(nodeids)
            folded = defaultdict(list)
            for nodeid in sorted(nodeids):
                folded[nodeid.casefold()].append(nodeid)
            collisions = {key: values for key, values in folded.items() if len(values) > 1}
            actual_new = {
                nodeid for nodeid in nodeids if nodeid in expected_new
            }
            baseline = [nodeid for nodeid in nodeids if nodeid not in expected_new]
            baseline_digest = hashlib.sha256(("\n".join(sorted(baseline)) + "\n").encode()).hexdigest()
            candidate_baseline_ids[:] = baseline
            checks = {
                "baseline_count": len(baseline) == 306 and len(set(baseline)) == 306
                and len(baseline) == int(os.environ["EXPECTED_BASELINE_TEST_CASES"]),
                "baseline_digest": baseline_digest == os.environ["EXPECTED_BASELINE_NODE_ID_SHA256"],
                "expected_12_additions": len(EXPECTED_BASELINE_ADDITIONS) == 12 and EXPECTED_BASELINE_ADDITIONS.isdisjoint(expected_new)
                and set(baseline).intersection(EXPECTED_BASELINE_ADDITIONS) == EXPECTED_BASELINE_ADDITIONS,
                "new_id_set": len(expected_new) == 3 and actual_new == expected_new,
                "total_count": len(nodeids) == int(os.environ["EXPECTED_TEST_CASES"])
                and len(counts) == len(nodeids),
                "unique_ids": len(counts) == len(nodeids),
                "casefold_collisions": len(folded) == 307 and collisions == expected_collisions,
                "path_scope": all(nodeid.startswith("tests/") for nodeid in nodeids),
            }
            record["checks"] = checks
            record["counts"] = {"baseline": len(baseline), "new": len(actual_new), "total": len(nodeids)}
            record["baseline_digest"] = baseline_digest
            if not all(checks.values()):
                record["failure_category"] = "collection_identity"
                record["failure_stage"] = "collection_finish"
                record["exception_source"] = "direct_exception"
                record["exception_class"] = "AssertionError"
                record["exception_module"] = "builtins"
                record["normalized_top_level_module"] = "none"
                raise AssertionError("collection identity checks failed")

    class Observer:
        def pytest_sessionstart(self, session):
            record["pytest_execution_confirmed"] = True

    stdout = io.StringIO()
    stderr = io.StringIO()
    code = None  # None means pytest.main raised before returning an exit status.
    try:
        with redirect_stdout(stdout), redirect_stderr(stderr):
            code = int(pytest.main(["tests", "--collect-only", "-q"], plugins=[CollectionIdentity(), Observer()]))
    except BaseException as exc:
        if record["exception_source"] == "unknown":
            record_exception(exc, "pytest_main")
    record["exit_code"] = code
    captured = stdout.getvalue() + "\n" + stderr.getvalue()
    if code is not None and code != 0 and record["failure_category"] is None:
        if "ConftestImportFailure" in captured or "ImportError while loading conftest" in captured:
            record["failure_category"] = "pytest_import_output"
            record["failure_stage"] = "initial_conftests"
            record["exception_source"] = "output_derived"
            record["exception_class"] = "ConftestImportFailure" if "ConftestImportFailure" in captured else "ImportError"
        else:
            record["failure_category"] = "pytest_usage_exit" if code == 4 else "pytest_nonzero_exit"
            record["failure_stage"] = "pytest_main"
            record["exception_source"] = "exit_code_only"
    if code == 0 and not record["collection_hook_reached"]:
        record["failure_category"] = "collection_hook_not_reached"
        record["failure_stage"] = "pytest_main"
        record["exception_source"] = "exit_code_only"
    return record, code

def empty_reference_collection(status="not_run"):
    return {
        "status": status,
        "counts": {"reference_total": None, "reference_core": None,
                   "reference_additions": None, "candidate_baseline": len(candidate_baseline_ids),
                   "candidate_core": None},
        "digests": {"reference_total_sha256": None, "reference_core_sha256": None,
                    "candidate_baseline_sha256": None, "candidate_core_sha256": None},
        "checks": {name: False for name in (
            "reference_count", "reference_unique", "reference_total_digest", "reference_core_digest", "reference_addition_set",
            "candidate_baseline_count", "candidate_baseline_digest", "candidate_equals_reference",
            "exact_reconstruction", "path_scope", "runtime_versions", "reference_identity",
        )},
    }


def reference_collection_result():
    result = empty_reference_collection("unavailable")
    try:
        root = DIAG_ROOT.resolve(strict=True)
        reference_root = pathlib.Path(os.environ["REFERENCE_ROOT"]).resolve(strict=True)
        if reference_root.parent != root or reference_root.name != "reference-main" or pathlib.Path(os.environ["REFERENCE_ROOT"]).is_symlink():
            return result
        expected_digest = os.environ.get("EXPECTED_REFERENCE_BASELINE_NODE_ID_SHA256", "")
        expected_count = os.environ.get("EXPECTED_REFERENCE_BASELINE_TEST_CASES", "")
        expected_total = os.environ.get("EXPECTED_REFERENCE_COLLECTION_TEST_CASES", "")
        expected_total_digest = os.environ.get("EXPECTED_REFERENCE_COLLECTION_NODE_ID_SHA256", "")
        if (expected_digest != REFERENCE_BASELINE_DIGEST
                or expected_count != str(REFERENCE_BASELINE_COUNT)
                or expected_total != str(REFERENCE_BASELINE_COUNT + len(EXPECTED_BASELINE_ADDITIONS))
                or expected_total_digest != REFERENCE_COLLECTION_DIGEST):
            return result
        git_identity = subprocess.run(
            ["git", "-C", str(reference_root), "rev-parse", "HEAD", "HEAD^{tree}"],
            env={"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", str(root))},
            capture_output=True, text=True, timeout=10, check=False,
        )
        actual_identity = git_identity.stdout.splitlines() if git_identity.returncode == 0 else []
        reference_identity = actual_identity == [REFERENCE_BASE_COMMIT, REFERENCE_BASE_TREE]
        child_code = r'''import contextlib, io, json, sys
import importlib.metadata
import pytest
captured = {"nodeids": None, "hook": False}
class Collector:
    def pytest_collection_finish(self, session):
        captured["hook"] = True
        captured["nodeids"] = [item.nodeid for item in session.items]
stdout = io.StringIO()
stderr = io.StringIO()
code = None
try:
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = int(pytest.main(["tests", "--collect-only", "-q"], plugins=[Collector()]))
except BaseException:
    pass
payload = {
    "hook": captured["hook"],
    "exit_code": code if type(code) is int else None,
    "nodeids": captured["nodeids"] if isinstance(captured["nodeids"], list) else [],
    "python_version": sys.version.split()[0],
    "pytest_version": importlib.metadata.version("pytest"),
}
sys.stdout.write(json.dumps(payload, sort_keys=True) + "\n")
'''
        safe_env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": os.environ.get("HOME", str(root)),
            "TMPDIR": os.environ.get("TMPDIR", str(root)),
            "LANG": "C.UTF-8",
            "PYTHONUTF8": "1",
            "LITELLM_LOCAL_MODEL_COST_MAP": "True",
        }
        completed = subprocess.run(
            [sys.executable, "-c", child_code], cwd=str(reference_root), env=safe_env,
            capture_output=True, text=True, timeout=120, check=False,
        )
        payload = json.loads(completed.stdout) if completed.returncode == 0 else {}
        ids = payload.get("nodeids") if isinstance(payload, dict) else None
        if not isinstance(ids, list) or any(not isinstance(x, str) for x in ids):
            return result
        unique = set(ids)
        candidate_list = candidate_baseline_ids
        candidate_set = set(candidate_list)
        expected_set = EXPECTED_BASELINE_ADDITIONS
        reference_additions = unique.intersection(expected_set)
        observed_additions = candidate_set.intersection(expected_set)
        reference_core = unique - expected_set
        candidate_remainder = candidate_set - expected_set
        reference_core_digest = hashlib.sha256(("\n".join(sorted(reference_core)) + "\n").encode()).hexdigest()
        remainder_digest = hashlib.sha256(("\n".join(sorted(candidate_remainder)) + "\n").encode()).hexdigest()
        candidate_digest = hashlib.sha256(("\n".join(sorted(candidate_set)) + "\n").encode()).hexdigest()
        reference_digest = hashlib.sha256(("\n".join(sorted(unique)) + "\n").encode()).hexdigest()
        expected_candidate_digest = os.environ.get("EXPECTED_BASELINE_NODE_ID_SHA256", "")
        checks = {
            "reference_count": payload.get("hook") is True and payload.get("exit_code") == 0
                and len(ids) == REFERENCE_BASELINE_COUNT + len(expected_set),
            "reference_unique": len(unique) == len(ids),
            "reference_total_digest": reference_digest == expected_total_digest,
            "reference_core_digest": len(reference_core) == REFERENCE_BASELINE_COUNT
                and reference_core_digest == expected_digest,
            "reference_addition_set": len(expected_set) == 12 and reference_additions == expected_set,
            "candidate_baseline_count": len(candidate_set) == 306 and len(candidate_set) == len(candidate_list),
            "candidate_baseline_digest": candidate_digest == expected_candidate_digest,
            "candidate_equals_reference": candidate_set == unique,
            "exact_reconstruction": len(candidate_remainder) == REFERENCE_BASELINE_COUNT
                and candidate_remainder == reference_core and remainder_digest == reference_core_digest,
            "path_scope": all(x.startswith("tests/") for x in ids + candidate_list),
            "reference_identity": reference_identity
                and os.environ.get("REFERENCE_COMMIT_SHA") == REFERENCE_BASE_COMMIT
                and os.environ.get("REFERENCE_TREE_SHA") == REFERENCE_BASE_TREE,
            "runtime_versions": payload.get("python_version") == sys.version.split()[0]
                and payload.get("pytest_version") == EXPECTED_REFERENCE_PYTEST
                and re.fullmatch(r"3\.12\.[0-9]+", sys.version.split()[0]) is not None
                and importlib.metadata.version("pytest") == EXPECTED_REFERENCE_PYTEST,
        }
        return {
            "status": "passed" if all(checks.values()) else "failed",
            "counts": {"reference_total": len(ids), "reference_core": len(reference_core),
                       "reference_additions": len(reference_additions), "candidate_baseline": len(candidate_set),
                       "candidate_core": len(candidate_remainder)},
            "digests": {"reference_total_sha256": reference_digest,
                        "reference_core_sha256": reference_core_digest,
                        "candidate_baseline_sha256": candidate_digest,
                        "candidate_core_sha256": remainder_digest},
            "checks": checks,
        }
    except BaseException:
        return result


record = {
    "schema_version": 3,
    "head_sha": os.environ.get("EXPECTED_HEAD_SHA", ""),
    "base_sha": os.environ.get("EXPECTED_BASE_SHA", ""),
    "python_version": sys.version.split()[0],
    "pytest_version": importlib.metadata.version("pytest"),
    "plugin_autoload_enabled": True,
    "collection_only": True,
    "test_bodies_run": False,
    "preflight": {},
    "firewall_diagnostics": empty_firewall_diagnostics(),
    "collection": {},
    "reference_collection": empty_reference_collection(),
    "status": "started",
}
atomic_json(DIAG_ROOT / "started-child.json", record)
try:
    record["preflight"], record["firewall_diagnostics"] = preflight()
    if not all(record["preflight"].values()):
        record["status"] = "preflight_failed"
        record["collection"] = {
            "pytest_execution_confirmed": False,
            "collection_hook_reached": False,
            "counts": {"baseline": None, "new": None, "total": None},
            "checks": {},
            "exit_code": None,
            "failure_category": "preflight_failed",
            "failure_stage": "preflight",
            "exception_source": "unknown",
            "exception_class": None,
            "exception_module": None,
            "normalized_top_level_module": None,
        }
        exit_code = 1
    else:
        result, exit_code = collection_result()
        record["collection"] = result
        record["reference_collection"] = reference_collection_result()
        reference_ok = record["reference_collection"].get("status") == "passed"
        if not reference_ok:
            exit_code = 1
        record["status"] = "collection_passed" if exit_code == 0 and all(result["checks"].values()) and reference_ok else "collection_failed"
except BaseException as exc:
    cls = type(exc)
    record["status"] = "diagnostic_error"
    record["collection"] = {
        "pytest_execution_confirmed": False,
        "collection_hook_reached": False,
        "counts": {"baseline": None, "new": None, "total": None},
        "checks": {},
        "exit_code": None,
        "failure_category": "diagnostic_error",
        "failure_stage": "preflight_or_parent",
        "exception_source": "direct_exception",
        "exception_class": safe_exception_class(cls.__name__),
        "exception_module": safe_exception_module(cls.__module__),
        "normalized_top_level_module": None,
    }
    exit_code = 1
finally:
    record["ended_utc"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    atomic_json(DIAG_ROOT / "child-result.json", record)

raise SystemExit(exit_code if type(exit_code) is int else 1)
