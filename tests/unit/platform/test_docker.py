import os

import pytest

from orbit.platform.docker import container_user, docker_endpoint


@pytest.mark.parametrize(
    "windows,value,expected",
    [
        (True, None, "npipe:////./pipe/docker_engine"),
        (True, "npipe:////./pipe/custom-engine", "npipe:////./pipe/custom-engine"),
        (False, "unix:///run/docker.sock", "unix:///run/docker.sock"),
    ],
)
def test_docker_endpoint_accepts_local_transport(windows, value, expected):
    assert docker_endpoint(value, windows=windows) == expected


@pytest.mark.parametrize("windows", [False, True])
@pytest.mark.parametrize(
    "value",
    [
        "tcp://localhost:2375",
        "ssh://localhost",
        "npipe:////server/pipe/docker_engine",
        "npipe:////./pipe/docker_engine\n",
        "unix:///run/docker.sock\x00",
    ],
)
def test_docker_endpoint_rejects_remote_or_invalid_transport(windows, value):
    with pytest.raises(ValueError):
        docker_endpoint(value, windows=windows)


def test_docker_endpoint_default_posix_socket(tmp_path, monkeypatch):
    monkeypatch.setattr("orbit.platform.docker.Path.home", lambda: tmp_path)
    assert docker_endpoint(windows=False) == "unix:///var/run/docker.sock"
    socket = tmp_path / ".docker/run/docker.sock"
    socket.parent.mkdir(parents=True)
    socket.touch()
    assert docker_endpoint(windows=False) == "unix://" + str(socket)


def test_container_user_is_non_root_on_each_platform(monkeypatch):
    assert container_user(windows=True) == "65534:65534"
    monkeypatch.setattr(os, "getuid", lambda: 1001, raising=False)
    monkeypatch.setattr(os, "getgid", lambda: 1002, raising=False)
    assert container_user(windows=False) == "1001:1002"
    monkeypatch.setattr(os, "getuid", lambda: 0)
    monkeypatch.setattr(os, "getgid", lambda: 0)
    assert container_user(windows=False) == "65534:65534"
