"""Offline checks for fetcher parsing, retries, and deterministic CSV exports."""
import csv
import io
import json
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError

from backend import fetch_data


class Response:
    def __init__(self, payload):
        self.payload = json.dumps(payload).encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def read(self, *_):
        return self.payload


def test_request_json_unwraps_data_payload():
    with patch.object(fetch_data.urllib.request, "urlopen", return_value=Response({"data": [{"ok": True}]})):
        assert fetch_data.request_json("https://example.invalid/data", {}) == [{"ok": True}]


def test_request_json_retries_temporary_http_error_with_retry_after():
    error = HTTPError("https://example.invalid/data", 503, "temporary", {"Retry-After": "3"}, io.BytesIO())
    with patch.object(fetch_data.urllib.request, "urlopen", side_effect=[error, Response([{"ok": True}])]), patch.object(fetch_data.time_module, "sleep") as sleep:
        assert fetch_data.request_json("https://example.invalid/data", {}) == [{"ok": True}]
    sleep.assert_called_once_with(3.0)


def test_export_csvs_writes_matching_hourly_comparison(tmp_path, monkeypatch):
    monkeypatch.setattr(fetch_data, "DATA_DIR", tmp_path)
    payload = {
        "actuals": [
            {"startTime": "2026-01-02T00:00:00Z", "generation": 10},
            {"startTime": "2026-01-02T00:30:00Z", "generation": 14},
        ],
        "forecasts": [
            {"startTime": "2026-01-02T00:00:00Z", "publishTime": "2026-01-01T10:00:00Z", "generation": 12},
            {"startTime": "2026-01-02T00:00:00Z", "publishTime": "2026-01-01T11:00:00Z", "generation": 16},
        ],
    }
    fetch_data.export_csvs(payload)
    with (tmp_path / "day_ahead_comparison_jan_decisions.csv").open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 1
    assert rows[0]["forecast_mw"] == "16.0"
    assert rows[0]["actual_mw"] == "12.0"
    assert rows[0]["error_mw"] == "4.0"
    assert (tmp_path / "wind_actuals_jan_decisions.csv").is_file()
    assert (tmp_path / "wind_forecast_history_jan_decisions.csv").is_file()
