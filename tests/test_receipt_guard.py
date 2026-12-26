"""Synthetic requests and temporary SQLite/checkpoints only; never live data."""
import json
import sqlite3
from types import SimpleNamespace

import pytest
import requests

from futureeval_bot.api import FreeModel, ServiceError
from futureeval_bot.core import Config, State
from futureeval_bot.cloud import CloudState, snapshot

PRIVATE = 'synthetic-private-response-never-in-errors'


def reply(data=None, *, error=None, ok=True):
    def decode(**kwargs):
        if error:
            raise error
        return json.loads(json.dumps(data), **kwargs)
    return SimpleNamespace(ok=ok, status_code=200 if ok else 503, json=decode)


class Session:
    def __init__(self, completion, receipt=None):
        self.completion, self.receipt = completion, receipt
        self.posts, self.gets = 0, 0
    def post(self, *args, **kwargs):
        self.posts += 1
        assert kwargs['json']['plugins'] == []
        assert set(kwargs['json']['provider']['max_price'].values()) == {0}
        if isinstance(self.completion, BaseException):
            raise self.completion
        return self.completion
    def get(self, *args, **kwargs):
        self.gets += 1
        assert kwargs['timeout'] == 20
        assert kwargs['allow_redirects'] is False
        assert kwargs['params'] == {'id': 'synthetic-generation'}
        if isinstance(self.receipt, BaseException):
            raise self.receipt
        return self.receipt


def completion(cost=None):
    data = {'id': 'synthetic-generation', 'usage': {}, 'choices': [{'message': {'content': PRIVATE}}]}
    if cost is not None:
        data['usage']['cost'] = cost
    return reply(data)


def model(state, session):
    config = Config(models=['test/model:free'])
    result = FreeModel(config, state, 'synthetic-test-key')
    result.session = session
    result.catalog = {'test/model:free': {'id': 'test/model:free', 'pricing': {'prompt': '0', 'completion': '0'}}}
    return result


@pytest.fixture
def state(tmp_path):
    value = State(tmp_path / 'synthetic.db')
    yield value
    value.close()


def blocked_next(state, session):
    with pytest.raises((ServiceError, RuntimeError)):
        model(state, session).complete(99, 'synthetic', 0, 30)
    assert session.posts == 1
    assert state.call_count(99) == 0


@pytest.mark.parametrize('bad', [None, False, True, {}, [], 'private-bad-cost', 'NaN', float('nan'),
    'Infinity', float('inf'), -1, .01, '1e-999', '1e999'])
@pytest.mark.parametrize('inline', [True, False])
def test_invalid_cost_never_allows_another_post(state, bad, inline):
    session = Session(completion(bad) if inline else completion(), reply({'data': {'id': 'synthetic-generation', 'total_cost': bad}}))
    if inline and bad is None:
        session.receipt = reply({'data': {}})
    with pytest.raises(ServiceError) as caught:
        model(state, session).complete(1, 'synthetic', 0, 30)
    assert PRIVATE not in str(caught.value) and 'private-bad-cost' not in str(caught.value)
    assert state.call_count(1) == 1 and state.meta('cost_guard_halt')
    json.dumps(state.meta('cost_guard_halt'), allow_nan=False)
    assert session.gets == int(not inline or bad is None)
    expected = ("started", None)
    if type(bad) in (int, float) and bad in (-1, .01):
        expected = ("done", bad)
    elif isinstance(bad, str) and bad in ("1e-999", "1e999"):
        expected = ("done", None)
    reopened = State(state.path)
    try:
        assert tuple(reopened.db.execute("SELECT status, cost FROM calls").fetchone()) == expected
        assert reopened.meta('cost_guard_halt')
    finally:
        reopened.close()
    blocked_next(state, session)


@pytest.mark.parametrize('receipt', [requests.Timeout(PRIVATE), reply(error=ValueError(PRIVATE)),
    reply({'data': None}), reply([]), reply({'data': {}}), reply(ok=False)])
def test_receipt_failures_halt_and_survive_sqlite_restart(state, receipt):
    session = Session(completion(), receipt)
    with pytest.raises(ServiceError) as caught:
        model(state, session).complete(1, 'synthetic', 0, 30)
    assert PRIVATE not in str(caught.value)
    reopened = State(state.path)
    try:
        assert reopened.call_count(1) == 1 and reopened.meta('cost_guard_halt')
        assert session.gets == 1
        assert tuple(reopened.db.execute("SELECT status, cost FROM calls").fetchone()) == ("started", None)
        blocked_next(reopened, session)
    finally:
        reopened.close()


@pytest.mark.parametrize('response', [reply(error=ValueError(PRIVATE)), reply([]), reply({'usage': None})])
def test_malformed_completion_body_is_halted(state, response):
    session = Session(response)
    with pytest.raises(ServiceError) as caught:
        model(state, session).complete(1, 'synthetic', 0, 30)
    assert PRIVATE not in str(caught.value)
    blocked_next(state, session)


@pytest.mark.parametrize('cost', [0, 0.0, '0', '0.000', '-0', '0e-999'])
@pytest.mark.parametrize('inline', [True, False])
def test_confirmed_zero_clears_guard_only_with_saved_response(state, cost, inline):
    snapshots = []
    state.checkpoint = lambda s: snapshots.append(s.db.serialize())
    session = Session(completion(cost) if inline else completion(), reply({'data': {'id': 'synthetic-generation', 'total_cost': cost}}))
    m = model(state, session)
    for index in range(2):
        assert m.complete(1, 'synthetic', index, 30)['usage'] is not None
    assert session.posts == 2 and session.gets == (0 if inline else 2)
    assert state.call_count(1) == 2 and state.meta('cost_guard_halt') is None
    assert not state.cost_receipt_halted
    reopened = State(state.path)
    try:
        assert [tuple(row) for row in reopened.db.execute("SELECT status, cost FROM calls")] == [
            ("done", 0.0), ("done", 0.0)]
        assert not reopened.meta('cost_guard_halt')
    finally:
        reopened.close()
    assert len(snapshots) == 4  # Same two durable saves/call as before.
    for i, snapshot in enumerate(snapshots):
        db = sqlite3.connect(':memory:')
        try:
            db.deserialize(snapshot)
            pending = db.execute("SELECT value FROM meta WHERE key='cost_guard_halt'").fetchone()
            assert bool(pending) == (i % 2 == 0)
            if pending:
                assert json.loads(pending[0])['reason'] == 'pending_zero_cost_receipt'
        finally:
            db.close()


@pytest.mark.parametrize('completion_failure', [requests.ConnectTimeout(PRIVATE), reply(ok=False)])
def test_handled_completion_transport_policy_is_preserved(state, completion_failure, tmp_path):
    session = Session(completion_failure)
    saves = []
    state.checkpoint = lambda current: saves.append(snapshot(current.db))
    expected_error = ("cost receipt remains unconfirmed" if isinstance(completion_failure, requests.ConnectTimeout)
                      else "HTTP 503")
    with pytest.raises(ServiceError, match=expected_error):
        model(state, session).complete(1, 'synthetic', 0, 30)
    assert len(saves) == 1 and session.posts == 1 and session.gets == 0
    assert tuple(state.db.execute("SELECT status, cost FROM calls").fetchone()) == ("started", None)
    marker = state.meta('cost_guard_halt')
    assert marker["reason"] == "pending_zero_cost_receipt"
    assert state.cost_receipt_halted
    with pytest.raises(ServiceError, match="Cost guard is halted"):
        model(state, session).complete(2, 'synthetic', 0, 30)
    with pytest.raises(RuntimeError, match="Cost receipt guard is halted"):
        state.reserve_call(2, 'test/model:free', Config(), cost_receipt_guard=True)
    assert session.posts == 1 and state.call_count(2) == 0

    path = tmp_path / "restored-checkpoint.db"
    CloudState.restore(SimpleNamespace(read=lambda: saves[0]), path)
    reopened = State(path)
    try:
        assert reopened.meta('cost_guard_halt') == marker
        assert reopened.call_count(1) == 1
        blocked_next(reopened, session)
    finally:
        reopened.close()


def test_interrupted_request_keeps_prospective_marker_on_restart(state):
    session = Session(KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        model(state, session).complete(1, 'synthetic', 0, 30)
    reopened = State(state.path)
    try:
        blocked_next(reopened, session)
    finally:
        reopened.close()


def test_reservation_checkpoint_failure_prevents_send(state):
    def fail(_):
        raise RuntimeError('synthetic checkpoint unavailable')
    state.checkpoint = fail
    session = Session(completion(0))
    with pytest.raises(RuntimeError):
        model(state, session).complete(1, 'synthetic', 0, 30)
    assert session.posts == 0 and state.call_count(1) == 1
    assert state.meta('cost_guard_halt') and state.cost_receipt_halted


def test_failed_zero_receipt_checkpoint_blocks_new_instance_and_durable_restart(state, tmp_path):
    snapshots = []
    def checkpoint(s):
        if snapshots:
            raise RuntimeError('synthetic durable write failed')
        snapshots.append(s.db.serialize())
    state.checkpoint = checkpoint
    session = Session(completion(0))
    with pytest.raises(RuntimeError):
        model(state, session).complete(1, 'synthetic', 0, 30)
    assert state.cost_receipt_halted
    blocked_next(state, session)
    restored = State(tmp_path / 'durable-restart.db')
    restored.db.deserialize(snapshots[0])
    try:
        assert restored.call_count(1) == 1 and restored.meta('cost_guard_halt')
        blocked_next(restored, session)
    finally:
        restored.close()


def test_sqlite_response_write_failure_keeps_pending_guard(state):
    def authorize(action, table, column, *args):
        return sqlite3.SQLITE_DENY if action == sqlite3.SQLITE_UPDATE and table == 'calls' else sqlite3.SQLITE_OK
    state.db.set_authorizer(authorize)
    session = Session(completion(0))
    with pytest.raises(sqlite3.DatabaseError):
        model(state, session).complete(1, 'synthetic', 0, 30)
    assert state.meta('cost_guard_halt')
    blocked_next(state, session)


def test_existing_operator_halt_is_never_cleared(state):
    state.set_meta('cost_guard_halt', {'reason': 'operator-review', 'call_id': 5})
    session = Session(completion(0))
    with pytest.raises(ServiceError):
        model(state, session).complete(1, 'synthetic', 0, 30)
    with pytest.raises(RuntimeError):
        state.release_cost_receipt_guard(5)
    assert session.posts == 0 and state.meta('cost_guard_halt')['reason'] == 'operator-review'


def test_call_limits_unchanged(state):
    session = Session(completion(0))
    m = model(state, session)
    for index in range(3):
        m.complete(1, 'synthetic', index, 30)
    with pytest.raises(RuntimeError, match='allowance exhausted'):
        m.complete(1, 'synthetic', 0, 30)
    assert session.posts == 3 and state.call_count(1) == 3


def test_historical_uncertain_reservations_are_retained_without_reinterpretation(state):
    config = Config(models=['test/model:free'])
    old = state.reserve_call(7, 'test/model:free', config)
    session = Session(completion(0))
    model(state, session).complete(1, 'synthetic', 0, 30)
    row = state.db.execute('SELECT status,cost FROM calls WHERE id=?', (old,)).fetchone()
    assert tuple(row) == ('started', None)
    assert state.summary()['reserved_model_calls'] == 2
    assert state.summary()['calls_without_cost_receipt'] == 1
    assert not state.meta('cost_guard_halt')


def test_daily_call_limit_counts_old_uncertainty(state):
    config = Config(models=['test/model:free'])
    for i in range(40):
        state.reserve_call(i, 'test/model:free', config)
    session = Session(completion(0))
    with pytest.raises(RuntimeError, match='allowance exhausted'):
        model(state, session).complete(99, 'synthetic', 0, 30)
    assert session.posts == 0 and state.summary()['reserved_model_calls'] == 40


def test_reservation_transaction_failure_never_sends(state):
    state.db.execute("CREATE TRIGGER fail_receipt_marker BEFORE INSERT ON meta BEGIN SELECT RAISE(ABORT, 'synthetic write failure'); END")
    session = Session(completion(0))
    with pytest.raises(sqlite3.DatabaseError):
        model(state, session).complete(1, 'synthetic', 0, 30)
    assert session.posts == 0 and state.call_count(1) == 0


def test_unserializable_success_response_keeps_durable_guard(state):
    data = completion(0).json()
    data['synthetic_invalid_field'] = float('nan')
    session = Session(reply(data))
    with pytest.raises(ServiceError):
        model(state, session).complete(1, 'synthetic', 0, 30)
    assert state.meta('cost_guard_halt')
    blocked_next(state, session)


def test_uncertain_checkpoint_that_applied_zero_record_is_safe_after_restore(state, tmp_path):
    saves = []
    def checkpoint(s):
        saves.append(s.db.serialize())
        if len(saves) == 2:
            raise RuntimeError('synthetic write applied but acknowledgement lost')
    state.checkpoint = checkpoint
    session = Session(completion(0))
    with pytest.raises(RuntimeError):
        model(state, session).complete(1, 'synthetic', 0, 30)
    blocked_next(state, session)
    restored = State(tmp_path / 'applied-restart.db')
    restored.db.deserialize(saves[-1])
    try:
        assert restored.meta('cost_guard_halt') is None
        assert restored.completed_calls(1)[0]['cost'] == 0
        assert restored.call_count(1) == 1
    finally:
        restored.close()


@pytest.mark.parametrize("prior", ["legacy_unknown", "confirmed_zero"])
def test_restored_reservation_gate(state, prior, tmp_path):
    config = Config(models=['test/model:free'])
    if prior == "legacy_unknown":
        state.reserve_call(7, config.models[0], config)
    elif prior == "confirmed_zero":
        model(state, Session(completion(0))).complete(7, 'synthetic', 0, 30)
    assert state.meta('cost_guard_halt') is None
    previous = [tuple(row) for row in state.db.execute("SELECT id,status,cost FROM calls ORDER BY id")]
    assert len(previous) == 1
    session = Session(completion(0))
    path = tmp_path / "restored-checkpoint.db"
    CloudState.restore(SimpleNamespace(read=lambda: snapshot(state.db)), path)
    reopened = State(path)
    try:
        if prior == "confirmed_zero":
            model(reopened, session).complete(8, 'synthetic', 0, 30)
            assert session.posts == 1 and reopened.call_count(8) == 1
        else:
            with pytest.raises(RuntimeError, match="Restored model reservation"):
                model(reopened, session).complete(8, 'synthetic', 0, 30)
            assert session.posts == 0 and reopened.call_count(8) == 0
        row = reopened.db.execute("SELECT id,status,cost FROM calls WHERE id=?", (previous[0][0],)).fetchone()
        assert tuple(row) == previous[0]
    finally:
        reopened.close()
