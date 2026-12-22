import logging

import httpx
import pytest
from conftest import AUTH
from fastapi.testclient import TestClient

from compose_control.metrics import PowerClient, PrometheusClient

EMPTY = {"used_percent": None, "total_gb": None, "used_gb": None}
MEMORY = {"used_percent": 75.0, "total_gb": 16.0, "used_gb": 12.0}
DISK = {"used_percent": 33.3, "total_gb": 900.0, "used_gb": 300.0}


class Prometheus:
    def __init__(self):
        self.values = {
            "node_memory_MemAvailable_bytes": ["4e9"],
            "node_memory_MemTotal_bytes": ["16e9"],
            "node_filesystem_avail_bytes": ["6e11"],
            "node_filesystem_size_bytes": ["9e11"],
        }
        self.queries = []
        self.failures = {}  # number of the query -> response or exception

    def __call__(self, request):
        assert request.url.path == "/prom/api/v1/query"
        assert set(request.extensions["timeout"].values()) == {3}
        query = request.url.params["query"]
        self.queries.append(query)
        failure = self.failures.get(len(self.queries))
        if isinstance(failure, Exception):
            raise failure
        if failure:
            return failure
        result = [{"metric": {}, "value": [1, value]} for value in self.values[query.partition("{")[0]]]
        return httpx.Response(200, json={"status": "success", "data": {"resultType": "vector", "result": result}})


@pytest.fixture
def prometheus():
    return Prometheus()


@pytest.fixture
def overview(make_app, prometheus):
    def overview(instance=None, mount="/"):
        client = PrometheusClient("http://192.0.2.1/prom", instance, mount, httpx.MockTransport(prometheus))
        answer = TestClient(make_app(prometheus=client), headers=AUTH).get("/api/overview")
        assert answer.status_code == 200
        assert answer.json()["services"] == {"up": 2, "down": 0, "total": 2}
        return answer.json()["memory"], answer.json()["disk_data"]

    return overview


def test_usage(overview, prometheus):
    assert overview() == (MEMORY, DISK)
    assert prometheus.queries == [
        "node_memory_MemAvailable_bytes{}",
        "node_memory_MemTotal_bytes{}",
        'node_filesystem_avail_bytes{mountpoint="/"}',
        'node_filesystem_size_bytes{mountpoint="/"}',
    ]


def test_selectors(overview, prometheus):
    overview("host-a:9100", "/srv")
    assert prometheus.queries[1:3] == [
        'node_memory_MemTotal_bytes{instance="host-a:9100"}',
        'node_filesystem_avail_bytes{instance="host-a:9100",mountpoint="/srv"}',
    ]


@pytest.mark.parametrize("values", [[], ["NaN"], ["+Inf"]])
@pytest.mark.parametrize("metric", ["node_memory_MemAvailable_bytes", "node_memory_MemTotal_bytes"])
def test_no_value(overview, prometheus, metric, values):
    prometheus.values[metric] = values
    assert overview() == (EMPTY, DISK)


def test_total_of_zero(overview, prometheus):
    prometheus.values["node_filesystem_size_bytes"] = ["0"]
    assert overview() == (MEMORY, EMPTY)


def test_several_machines(overview, prometheus, caplog):
    prometheus.values["node_memory_MemTotal_bytes"] = ["16e9", "32e9"]
    assert overview() == (EMPTY, DISK)
    assert "set PROMETHEUS_INSTANCE" in caplog.text


@pytest.mark.parametrize(
    "failure",
    [
        httpx.ConnectError("down"),
        httpx.ReadTimeout("slow"),
        httpx.Response(500),
        httpx.Response(200, text="<html>"),
        httpx.Response(200, json=[]),
        httpx.Response(200, json={"status": "error"}),
        httpx.Response(200, json={"data": {"result": [{"value": None}]}}),
    ],
)
def test_the_first_failure_ends_the_queries(overview, prometheus, failure):
    prometheus.failures = {1: failure}
    assert overview() == (EMPTY, EMPTY)
    assert len(prometheus.queries) == 1


def test_a_later_failure_keeps_what_is_known(overview, prometheus):
    prometheus.failures = {3: httpx.ReadTimeout("slow")}
    assert overview() == (MEMORY, EMPTY)
    assert len(prometheus.queries) == 3


@pytest.mark.parametrize(
    ("answer", "watts"),
    [
        (httpx.Response(200, json={"watts": 12.34}), 12.34),
        (httpx.Response(200, json={"watts": 0}), 0),
        (httpx.Response(200, json={"watts": "12"}), None),
        (httpx.Response(200, json={"watts": True}), None),
        (httpx.Response(200, json={"watts": None}), None),
        (httpx.Response(200, text='{"watts": NaN}'), None),
        (httpx.Response(200, json={}), None),
        (httpx.Response(200, json=[1]), None),
        (httpx.Response(200, text="12"), None),
        (httpx.Response(200, text="<html>"), None),
        (httpx.Response(500, json={"watts": 5}), None),
        (httpx.ConnectError("down"), None),
    ],
)
def test_power(make_app, caplog, answer, watts):
    def handle(request):
        assert str(request.url) == "http://192.0.2.1/?key=hunter2"
        assert set(request.extensions["timeout"].values()) == {3}
        if isinstance(answer, Exception):
            raise answer
        return answer

    caplog.set_level(logging.WARNING)
    power = PowerClient("http://192.0.2.1/?key=hunter2", httpx.MockTransport(handle))
    response = TestClient(make_app(power=power), headers=AUTH).get("/api/overview")
    assert (response.status_code, response.json()["cpu_watts"]) == (200, watts)
    assert ("power meter" in caplog.text) == (watts is None)
    assert "hunter2" not in caplog.text
