"""Small pytest plugin that reports real collection and test outcomes as JSON."""
from __future__ import annotations

import json
import re

_collected: list[str] = []
_reports: list[dict] = []
_collection_errors: list[str] = []
_internal_errors: list[str] = []


def pytest_collection_finish(session):
    _collected[:] = [item.nodeid for item in session.items]


def pytest_collectreport(report):
    if report.failed:
        _collection_errors.append(f"{report.nodeid}: {report.longrepr}")


def pytest_internalerror(excrepr, excinfo):
    _internal_errors.append(str(excrepr))


def pytest_runtest_logreport(report):
    if report.when not in {"setup", "call", "teardown"}:
        return
    exception_type = None
    detail = ""
    if report.failed:
        detail = str(report.longrepr)
        match = re.search(r"\b([A-Za-z_][A-Za-z_0-9]*(?:Error|Exception|Failure))\b", detail)
        if match:
            exception_type = match.group(1)
    _reports.append({"nodeid": report.nodeid, "when": report.when, "outcome": report.outcome, "exception_type": exception_type, "detail": detail})


def pytest_sessionfinish(session, exitstatus):
    payload = {
        "exitstatus": int(exitstatus),
        "collected_nodeids": sorted(_collected),
        "collection_errors": _collection_errors,
        "internal_errors": _internal_errors,
        "test_reports": _reports,
    }
    reporter = session.config.pluginmanager.getplugin("terminalreporter")
    line = "__RL_AUDIT_JSON__" + json.dumps(payload, sort_keys=True, separators=(",", ":"))
    if reporter:
        reporter.write_line(line)
    else:
        print(line)
