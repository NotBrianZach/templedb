#!/usr/bin/env python3
"""Unit tests for the DNS retry around `deploy health-check`'s probes.

templedb-deploy-verify-bza failed 21 of its 54 firings between
2026-12-14 and 2026-12-16. Twenty of those were not about bza:

    NameResolutionError("Failed to resolve 'aireadalong.com'
                        ([Errno -2] Name or service not known)")

while the identical check run by hand answered 200 in 171ms. The unit is
`Wants/After=network-online.target`, which is satisfied before DNS is
actually usable, so a timer firing into that window reports the site as
unreachable.

Two of the twenty-one WERE real -- `live 6C69EB2BF2E8FFC7, graph
C1917BB64C81D31C` -- which is the whole problem: a unit that is red most
of the time for a reason that is not the deployment trains everyone to
ignore the day it is red for the right one. See the same observation in
test_deploy_verify_exit_codes.py, which split the exit codes apart for
the same unit.

The retry is deliberately narrow, and half of these tests are about what
must NOT be retried. A timeout or a refused connection is a real answer
about the deployment; retrying those would mask a fault and multiply the
check's worst-case duration.
"""
import socket
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent / 'src'))

import pytest

# requests is an optional dependency of the service under test
# (HAS_REQUESTS guards every probe), so this module has to be skippable on
# an interpreter without it rather than failing collection for the whole
# suite -- which is what it did when run under a bare nixpkgs pytest.
requests = pytest.importorskip('requests')

import services.deployment_tracking_service as dts
from services.deployment_tracking_service import (
    DNS_RETRY_ATTEMPTS,
    _get_with_dns_retry,
    _is_name_resolution_error,
)


@pytest.fixture(autouse=True)
def _no_sleeping(monkeypatch):
    """The backoff is real in production and pointless here."""
    monkeypatch.setattr(dts, 'DNS_RETRY_BACKOFF_SECONDS', 0)


class _Response:
    status_code = 200


def _gaierror_connection_error():
    """How requests actually surfaces a resolution failure.

    Matched by type rather than message: urllib3 is free to reword
    NameResolutionError, and deploy_ops.classify_verify_result already
    carries a note about not parsing that text.
    """
    return requests.ConnectionError(
        socket.gaierror(-2, 'Name or service not known'))


# --------------------------------------------------------------------
# What counts as DNS
# --------------------------------------------------------------------

def test_wrapped_gaierror_is_dns():
    assert _is_name_resolution_error(_gaierror_connection_error())


def test_bare_gaierror_is_dns():
    assert _is_name_resolution_error(socket.gaierror(-2, 'nope'))


def test_cause_chain_is_walked():
    inner = socket.gaierror(-2, 'nope')
    outer = requests.ConnectionError('wrapper')
    outer.__cause__ = inner
    assert _is_name_resolution_error(outer)


def test_timeout_is_not_dns():
    assert not _is_name_resolution_error(requests.Timeout('too slow'))


def test_refused_connection_is_not_dns():
    assert not _is_name_resolution_error(
        requests.ConnectionError(ConnectionRefusedError(111, 'refused')))


def test_unrelated_exception_is_not_dns():
    assert not _is_name_resolution_error(ValueError('nothing to do with dns'))


# --------------------------------------------------------------------
# What the retry does with it
# --------------------------------------------------------------------

def test_retries_dns_up_to_the_limit_then_reraises(monkeypatch):
    calls = []

    def always_dns(url, timeout=None):
        calls.append(url)
        raise _gaierror_connection_error()

    monkeypatch.setattr(dts.requests, 'get', always_dns)

    with pytest.raises(requests.ConnectionError):
        _get_with_dns_retry('https://aireadalong.com', 10)

    # Re-raising matters beyond tidiness: classify_verify_result keys
    # reachability off status_code being None, which only happens when the
    # caller still sees an exception rather than a synthesised result.
    assert len(calls) == DNS_RETRY_ATTEMPTS


def test_recovers_when_a_later_attempt_resolves(monkeypatch):
    calls = []

    def flaky(url, timeout=None):
        calls.append(url)
        if len(calls) < DNS_RETRY_ATTEMPTS:
            raise _gaierror_connection_error()
        return _Response()

    monkeypatch.setattr(dts.requests, 'get', flaky)

    assert _get_with_dns_retry('https://aireadalong.com', 10).status_code == 200
    assert len(calls) == DNS_RETRY_ATTEMPTS


def test_does_not_retry_a_timeout(monkeypatch):
    """The failure mode the retry must stay out of.

    A timeout is the site being slow or down, which is exactly what this
    check exists to report. Retrying it would turn one 10s probe into
    three and still report the same thing, 20s later.
    """
    calls = []

    def always_timeout(url, timeout=None):
        calls.append(url)
        raise requests.Timeout('too slow')

    monkeypatch.setattr(dts.requests, 'get', always_timeout)

    with pytest.raises(requests.Timeout):
        _get_with_dns_retry('https://aireadalong.com', 10)
    assert len(calls) == 1


def test_does_not_retry_a_refused_connection(monkeypatch):
    calls = []

    def refused(url, timeout=None):
        calls.append(url)
        raise requests.ConnectionError(ConnectionRefusedError(111, 'refused'))

    monkeypatch.setattr(dts.requests, 'get', refused)

    with pytest.raises(requests.ConnectionError):
        _get_with_dns_retry('https://aireadalong.com', 10)
    assert len(calls) == 1


def test_a_good_host_is_fetched_once(monkeypatch):
    calls = []

    def ok(url, timeout=None):
        calls.append(url)
        return _Response()

    monkeypatch.setattr(dts.requests, 'get', ok)

    assert _get_with_dns_retry('https://aireadalong.com', 10).status_code == 200
    assert len(calls) == 1
