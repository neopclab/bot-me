from http.client import BadStatusLine
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from app import healthcheck


@pytest.mark.parametrize(("status", "body", "expected"), [
    (200, b'{"ok":true}', True),
    (200, b'{"ok":true,"ready":false,"online":false,"enabled":false}', True),
    (200, b'{"ok":false}', False),
    (200, b'{"ok":"false"}', False),
    (200, b'not JSON', False),
    (200, b'[]', False),
    (302, b'{"ok":true}', False),
    (503, b'{"ok":true}', False),
])
def test_probe_only_checks_local_liveness(monkeypatch, status, body, expected):
    factory = Mock()
    monkeypatch.setattr(healthcheck, "HTTPConnection", factory)
    connection = factory.return_value
    response = connection.getresponse.return_value
    response.status = status
    response.read.return_value = body
    assert healthcheck.healthy() is expected
    factory.assert_called_once_with("127.0.0.1", 8765, timeout=2)
    connection.request.assert_called_once_with("GET", "/health")
    connection.close.assert_called_once()


@pytest.mark.parametrize("failure", [TimeoutError(), ConnectionRefusedError(), BadStatusLine("")])
def test_probe_handles_broken_http(monkeypatch, failure):
    factory = Mock()
    monkeypatch.setattr(healthcheck, "HTTPConnection", factory)
    factory.return_value.getresponse.side_effect = failure
    assert not healthcheck.healthy()
    factory.return_value.close.assert_called_once()


def test_one_success_resets_failure_streak(monkeypatch):
    child = Mock()
    child.wait.side_effect = subprocess.TimeoutExpired("fake", 1)
    probe = Mock(side_effect=[False] * 5 + [True] + [False] * 6)
    monkeypatch.setattr(healthcheck, "healthy", probe)
    assert healthcheck.monitor(child) == 1
    assert probe.call_count == 12
    assert child.wait.call_args_list == [call(timeout=30)] + [call(timeout=10)] * 11


@pytest.fixture
def supervisor(monkeypatch):
    # Never install handlers, start a real process or signal any real PID.
    process = Mock()
    process.return_value.poll.return_value = None
    monkeypatch.setattr(healthcheck, "subprocess", SimpleNamespace(
        Popen=process, TimeoutExpired=subprocess.TimeoutExpired))
    monkeypatch.setattr(healthcheck, "signal", Mock())
    monkeypatch.setattr(healthcheck, "os", SimpleNamespace(getpid=lambda: 1))
    monkeypatch.setattr(healthcheck, "healthy", Mock(return_value=False))
    return process


def test_hung_panel_stops_only_its_own_child(supervisor):
    child = supervisor.return_value
    child.wait.side_effect = [subprocess.TimeoutExpired("fake", 1)] * 7 + [-9]
    assert healthcheck.supervise() == 1
    supervisor.assert_called_once()
    assert "app.web:app" in supervisor.call_args.args[0]
    assert child.method_calls[-5:] == [
        call.poll(), call.terminate(), call.wait(timeout=5), call.kill(), call.wait(),
    ]


def test_worker_crash_exits_immediately(supervisor):
    child = supervisor.return_value
    child.wait.return_value = child.poll.return_value = 3
    assert healthcheck.supervise() == 3
    healthcheck.healthy.assert_not_called()
    child.terminate.assert_not_called()
    child.kill.assert_not_called()


def test_operator_stop_allows_graceful_shutdown(supervisor):
    child = supervisor.return_value

    def manual_stop(timeout):
        if timeout == 5:
            return 0
        handler = healthcheck.signal.signal.call_args_list[0].args[1]
        handler(healthcheck.signal.SIGTERM, None)

    child.wait.side_effect = manual_stop
    with pytest.raises(SystemExit) as stopped:
        healthcheck.supervise()
    assert stopped.value.code == 0
    child.terminate.assert_called_once()
    child.kill.assert_not_called()


def test_supervisor_is_not_a_host_command(monkeypatch, supervisor):
    monkeypatch.setattr(healthcheck, "os", SimpleNamespace(getpid=lambda: 42, getenv=lambda key: None))
    with pytest.raises(SystemExit):
        healthcheck.supervise()
    supervisor.assert_not_called()
