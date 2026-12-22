from pathlib import Path

import pytest

from compose_control.errors import ConfigError
from compose_control.settings import load_settings

TOKEN = "s3cret-" + "x" * 25  # exactly 32 characters


def load(**env):
    return load_settings({"CONTROL_API_TOKEN": TOKEN, **env})


def problems(**env):
    with pytest.raises(ConfigError) as caught:
        load(**env)
    return caught.value.problems


def test_defaults():
    settings = load()
    assert settings.token == TOKEN
    assert settings.services_file == Path("/config/services.yaml")
    assert (settings.bind_host, settings.bind_port) == ("127.0.0.1", 9700)
    assert settings.adguard is settings.prometheus_url is settings.prometheus_instance is settings.power_url is None
    assert settings.prometheus_disk_mount == "/"


def test_all_values():
    settings = load(
        SERVICES_FILE="/x.yaml",
        BIND_HOST="0.0.0.0",
        BIND_PORT="65535",
        ADGUARD_URL="http://192.0.2.1:3000",
        ADGUARD_USERNAME="admin",
        ADGUARD_PASSWORD="pw",
        PROMETHEUS_URL="https://prometheus.example.com/sub",
        PROMETHEUS_INSTANCE="host-a:9100",
        PROMETHEUS_DISK_MOUNT="/srv",
        POWER_URL="http://192.0.2.1/?a=b",
    )
    assert settings.services_file == Path("/x.yaml")
    assert (settings.bind_host, settings.bind_port) == ("0.0.0.0", 65535)
    assert (settings.adguard.url, settings.adguard.username, settings.adguard.password) == (
        "http://192.0.2.1:3000",
        "admin",
        "pw",
    )
    assert settings.prometheus_url == "https://prometheus.example.com/sub"
    assert (settings.prometheus_instance, settings.prometheus_disk_mount) == ("host-a:9100", "/srv")
    assert settings.power_url == "http://192.0.2.1/?a=b"


def test_empty_counts_as_not_set():
    names = "SERVICES_FILE BIND_HOST BIND_PORT ADGUARD_URL ADGUARD_USERNAME ADGUARD_PASSWORD PROMETHEUS_URL"
    names += " PROMETHEUS_INSTANCE PROMETHEUS_DISK_MOUNT POWER_URL"
    assert load(**dict.fromkeys(names.split(), "")) == load()
    assert problems(CONTROL_API_TOKEN="") == ["CONTROL_API_TOKEN: is not set"]


@pytest.mark.parametrize("token", ["x" * 31, "x" * 32 + " ", "x" * 32 + "\n", "x" * 32 + "é"])
def test_weak_token(token):
    assert len(problems(CONTROL_API_TOKEN=token)) == 1


@pytest.mark.parametrize("port", ["0", "65536", "-1", "http", "9700\n", "٣٣٣"])
def test_bad_port(port):
    assert problems(BIND_PORT=port) == ["BIND_PORT: must be a number from 1 to 65535"]


@pytest.mark.parametrize("name", ["ADGUARD_URL", "PROMETHEUS_URL", "POWER_URL"])
@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("ftp://hunter2.example.com", "must start with"),
        ("hunter2.example.com:80", "must start with"),
        ("http:///hunter2", "must start with"),
        ("http://user:hunter2@example.com", "must not contain a user name"),
        ("http://hunter2.example.com:x", "is not a valid URL"),
        ("http://hunter2.example.com:99999", "must have a port"),
    ],
)
def test_bad_url_is_reported_without_its_value(name, url, expected):
    found = problems(**{"ADGUARD_USERNAME": "a", "ADGUARD_PASSWORD": "b", "ADGUARD_URL": "http://ok", name: url})
    assert len(found) == 1
    assert found[0].startswith(f"{name}: {expected}")
    assert "hunter2" not in found[0]


def test_incomplete_adguard_names_what_is_missing():
    [problem] = problems(ADGUARD_URL="http://192.0.2.1")
    assert problem.endswith("not set: ADGUARD_USERNAME, ADGUARD_PASSWORD")


@pytest.mark.parametrize("name", ["PROMETHEUS_INSTANCE", "PROMETHEUS_DISK_MOUNT"])
@pytest.mark.parametrize("value", ['a"b', "a\\b", "a\nb"])
def test_values_that_would_change_a_query(name, value):
    [problem] = problems(**{name: value})
    assert problem.startswith(f"{name}: must not contain")


def test_every_problem_is_reported_at_once_without_secrets():
    env = {"CONTROL_API_TOKEN": "hunter2", "BIND_PORT": "x", "ADGUARD_PASSWORD": "hunter2", "POWER_URL": "x"}
    found = problems(**env)
    assert [text.partition(":")[0].split()[0] for text in found] == [
        "CONTROL_API_TOKEN",
        "BIND_PORT",
        "POWER_URL",
        "AdGuard",
    ]
    assert "hunter2" not in str(found)


def test_repr_hides_secrets():
    text = repr(load(ADGUARD_URL="http://192.0.2.1", ADGUARD_USERNAME="admin", ADGUARD_PASSWORD="hunter2"))
    assert "admin" in text
    assert TOKEN not in text and "hunter2" not in text
