"""Result/Failure/ErrorKind: the typed-result foundation (phase 1)."""

import pytest

from vibectl.config import ConfigError
from vibectl.errors import CommandError, Diagnosis
from vibectl.result import ErrorKind, Failure, Result


def test_error_kind_values():
    expected = {
        "NOT_AUTHENTICATED", "APP_NOT_FOUND", "MACHINE_NOT_FOUND",
        "MACHINE_STOPPED", "MACHINE_DEGRADED", "PROXY_UNAVAILABLE",
        "API_UNAUTHORIZED", "SESSION_NOT_FOUND", "RATE_LIMITED",
        "SERVER_ERROR", "PERMISSION_DENIED", "BUILD_FAILED", "TRANSIENT",
        "NOT_INSTALLED", "BAD_INPUT", "INTERRUPTED", "UNKNOWN",
    }
    assert {k.name for k in ErrorKind} == expected
    # no duplicate values
    values = [k.value for k in ErrorKind]
    assert len(values) == len(set(values))


def _failure(**kw) -> Failure:
    base = dict(
        kind=ErrorKind.APP_NOT_FOUND,
        title="Fly app not found",
        summary="`fly apps list` failed",
        causes=("FLY_APP is stale",),
        suggestions=("source the env file",),
        raw="redacted raw",
        cmd="fly apps list",
        rc=1,
    )
    base.update(kw)
    return Failure(**base)


def test_result_ok_and_unwrap():
    res = Result.Ok("value")
    assert res.is_ok and not res.is_err
    assert res.unwrap() == "value"
    assert res.error is None


def test_result_fail_and_error_or_raise():
    f = _failure()
    res = Result.Fail(f)
    assert res.is_err and not res.is_ok
    assert res.error_or_raise() is f
    with pytest.raises(ValueError):
        res.unwrap()


def test_result_unwrap_valueless_ok_raises():
    with pytest.raises(ValueError):
        Result.Ok(None).unwrap()


def test_failure_is_frozen():
    f = _failure()
    with pytest.raises(Exception):
        f.rc = 3  # type: ignore[misc]


def test_diagnosis_alias_is_failure():
    assert Diagnosis is Failure


def test_command_error_takes_failure_and_is_config_error():
    f = _failure(rc=3, summary="`fly machine start` failed")
    exc = CommandError(f)
    assert isinstance(exc, ConfigError)
    assert exc.failure is f
    assert exc.diagnosis is f  # backwards-compatible alias
    assert exc.rc == 3
    assert str(exc) == f.summary


def test_command_error_importable_from_both_modules():
    import vibectl.errors as errors
    import vibectl.result as result

    assert errors.CommandError is result.CommandError
    assert issubclass(errors.CommandError, ConfigError)


def test_failure_optional_fields():
    f = _failure()
    assert f.log_path is None
    assert f.app is None
    f2 = _failure(log_path="/tmp/x.log", app="my-vm")
    assert f2.log_path == "/tmp/x.log" and f2.app == "my-vm"