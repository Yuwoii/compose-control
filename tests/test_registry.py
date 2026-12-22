import os
from pathlib import Path

import pytest

from compose_control.errors import ConfigError
from compose_control.registry import load_registry

ROOT = Path(__file__).parent.parent


@pytest.fixture
def load(tmp_path):
    def load(text):
        path = tmp_path / "services.yaml"
        path.write_text(text)
        return load_registry(path)

    return load


@pytest.fixture
def problems(load):
    def problems(text):
        with pytest.raises(ConfigError) as caught:
            load(text)
        return caught.value.problems

    return problems


def test_example_file_loads():
    entries = load_registry(ROOT / "services.example.yaml")
    assert [(entry.name, entry.ref) for entry in entries] == [("web", "web"), ("database", "web-db")]


def test_defaults_and_order(load):
    first, second = load(
        "- {name: web, kind: docker, ref: My_web.1}\n- {name: a, kind: k8s, ref: apps/api.v2, group: x}"
    )
    assert (first.name, first.ref, first.label, first.group) == ("web", "My_web.1", "web", "other")
    assert (second.name, second.kind, second.ref, second.group) == ("a", "k8s", "apps/api.v2", "x")


@pytest.mark.parametrize("name", ["Web", "-web", "web-", "we_b", "a/b", "x" * 64, '"web\\n"', '""', "5", "null"])
def test_bad_name(problems, name):
    [problem] = problems(f"- {{name: {name}, kind: docker, ref: web}}")
    assert "entry 1" in problem and "name: must be" in problem


@pytest.mark.parametrize("ref", ["w", "/web", "-web", "we b", '"web\\n"', "apps/web"])
def test_bad_docker_ref(problems, ref):
    assert problems(f"- {{name: web, kind: docker, ref: {ref}}}") == [
        "services.yaml: entry 1 (web): ref: must be a container name"
    ]


@pytest.mark.parametrize(
    "ref",
    [
        *("web", "/web", "apps/", "a/b/c", "Apps/web", "apps/Web", "a.b/web", "apps/a..b", "apps/we_b"),
        '"apps/web\\n"',
        "x" * 64 + "/web",
        "apps/" + ".".join(["x" * 60] * 5),
    ],
)
def test_bad_k8s_ref(problems, ref):
    assert problems(f"- {{name: web, kind: k8s, ref: {ref}}}") == [
        "services.yaml: entry 1 (web): ref: must be namespace/deployment"
    ]


def test_longest_k8s_ref(load):
    name = ".".join(["x" * 63] * 3 + ["x" * 61])
    assert len(name) == 253
    [entry] = load(f"- {{name: web, kind: k8s, ref: {'n' * 63}/{name}}}")
    assert entry.ref.endswith(name)


@pytest.mark.parametrize("field", ["label", "group"])
@pytest.mark.parametrize("value", ['""', '" "', "null", "5", "[a]"])
def test_label_and_group_are_non_empty_text(problems, field, value):
    [problem] = problems(f"- {{name: web, kind: docker, ref: web, {field}: {value}}}")
    assert problem.startswith(f"services.yaml: entry 1 (web): {field}: must ")


def test_every_problem_is_reported_at_once(problems):
    assert problems(
        """
        - {name: web, kind: docker, ref: web}
        - {name: api, kind: docker, ref: api, lable: x}
        - {name: grafana, kind: dokcer, ref: grafana}
        - {kind: docker}
        - web
        - {name: web, kind: docker, ref: other}
        """
    ) == [
        "services.yaml: entry 2 (api): lable: unknown field",
        'services.yaml: entry 3 (grafana): kind: must be "docker" or "k8s"',
        "services.yaml: entry 4: name: is missing",
        "services.yaml: entry 4: ref: is missing",
        "services.yaml: entry 5: must be a mapping with name, kind and ref",
        "services.yaml: entry 6 (web): name: already used by entry 1",
    ]


def test_a_name_cannot_add_lines_to_the_output(problems):
    assert all("\n" not in problem for problem in problems('- {name: "a\\nb", kind: docker, ref: web, "x\\ny": 1}'))


@pytest.mark.parametrize("text", ["", "[]", "{}", "web", "{name: web, kind: docker, ref: web}"])
def test_not_a_list(problems, text):
    assert problems(text) == ["services.yaml: must be a list with at least one entry"]


@pytest.mark.parametrize("text", ["- {name: web", "- 2026-13-01", "- !!python/name:os.system", "\x00"])
def test_broken_yaml(problems, text):
    [problem] = problems(text)
    assert problem.startswith("services.yaml: is not valid YAML")


def test_unreadable_files(tmp_path):
    def problem(path):
        with pytest.raises(ConfigError) as caught:
            load_registry(path)
        [text] = caught.value.problems
        return text

    assert "No such file" in problem(tmp_path / "missing.yaml")
    assert "Docker creates one" in problem(tmp_path)
    locked = tmp_path / "locked.yaml"
    locked.touch(0o000)
    if os.geteuid() != 0:
        assert "Permission denied" in problem(locked)
