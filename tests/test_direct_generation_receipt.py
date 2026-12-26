from contextlib import closing
from io import BytesIO
import json
from urllib.parse import urlsplit

import pytest
import requests

from futureeval_bot import api
from futureeval_bot.core import Config, State


class ReceiptAdapter(requests.adapters.BaseAdapter):
    def __init__(self, status, location, receipt_id, cost):
        self.status = status
        self.location = location
        self.body = {"data": {"id": receipt_id, "total_cost": cost}}
        self.trace = []

    def send(self, request, **kwargs):
        url = urlsplit(request.url)
        assert url.scheme == "https" and url.netloc == "fixture.invalid"
        self.trace.append((request.method, url.path))
        response = requests.Response()
        response.request = request
        response.url = request.url
        if url.path == "/chat/completions":
            assert request.method == "POST"
            status, body = 200, {"id": "fixture-generation"}
        elif url.path == "/generation":
            assert request.method == "GET" and url.query == "id=fixture-generation"
            status, body = self.status, self.body
            if self.location:
                response.headers["Location"] = "/fixture-receipt"
        else:
            assert url.path == "/fixture-receipt" and request.method == "GET" and self.location
            status, body = 200, self.body
        response.status_code = status
        response.raw = BytesIO(json.dumps(body).encode())
        return response

    def close(self):
        pass


@pytest.mark.parametrize(("status", "location", "receipt_id", "cost", "expected"), [
    pytest.param(200, False, "fixture-generation", 0, ("done", 0, True), id="direct-zero"),
    pytest.param(302, False, "fixture-generation", 0, ("started", None, False), id="bare-redirect"),
    pytest.param(302, True, "fixture-generation", 0, ("started", None, False), id="redirect-chain"),
    pytest.param(200, False, "other-generation", 0, ("started", None, False), id="wrong-id"),
    pytest.param(200, False, "fixture-generation", .01, ("done", .01, False), id="direct-positive"),
])
def test_direct_generation_receipt(tmp_path, monkeypatch, status, location, receipt_id, cost, expected):
    config = Config()
    adapter = ReceiptAdapter(status, location, receipt_id, cost)
    monkeypatch.setattr(api, "check_readiness", lambda *_: None)
    with closing(State(tmp_path / "fixture.db")) as state, requests.Session() as session:
        session.trust_env = False
        session.adapters.clear()
        session.mount("https://fixture.invalid/", adapter)
        model = object.__new__(api.FreeModel)
        model.BASE = "https://fixture.invalid"
        model.config, model.state, model.session = config, state, session
        model.catalog = {config.models[0]: {"id": config.models[0], "pricing": {"prompt": "0", "completion": "0"}}}
        model._rate_limited_models = set()
        accepted = True
        try:
            model.complete(1, "synthetic", 0, 60)
        except api.ServiceError as error:
            assert "Zero-cost receipt was not confirmed" in str(error)
            accepted = False
        row = tuple(state.db.execute("SELECT status,cost FROM calls").fetchone())
    with closing(State(tmp_path / "fixture.db")) as reopened:
        another_reservation = True
        try:
            reopened.reserve_call(2, config.models[0], config, cost_receipt_guard=True)
        except RuntimeError as error:
            assert "Cost receipt guard is halted" in str(error)
            another_reservation = False

    actual = (*row, another_reservation)
    print(f"{status=}, {location=}, {receipt_id=}, {cost=}, {accepted=}, {actual=}, trace={adapter.trace}")
    assert actual == expected
    assert accepted == expected[2]
    assert adapter.trace == [("POST", "/chat/completions"), ("GET", "/generation")]
