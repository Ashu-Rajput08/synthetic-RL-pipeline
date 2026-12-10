"""Independent behavioral checks; the supplied tests remain read-only inputs."""
from datetime import time

from backend import app


def sample_data():
    return {
        "period": "contract fixture",
        "actuals": [
            {"startTime": "2026-01-02T00:00:00Z", "generation": 10},
            {"startTime": "2026-01-02T00:30:00Z", "generation": 14},
        ],
        "forecasts": [
            {"startTime": "2026-01-02T00:00:00Z", "publishTime": "2026-01-01T10:59:00Z", "generation": 12},
            {"startTime": "2026-01-02T00:00:00Z", "publishTime": "2026-01-01T11:00:00Z", "generation": 16},
        ],
    }


def test_analysis_includes_forecast_published_exactly_at_london_cutoff(monkeypatch):
    monkeypatch.setattr(app, "read_data", sample_data)
    result = app.analyze(time(11, 0))
    assert result["count"] == 1
    point = result["points"][0]
    assert point["forecast"] == 16.0
    assert point["actual"] == 12.0
    assert point["error"] == 4.0


def test_analysis_excludes_forecast_after_cutoff_and_incomplete_hour(monkeypatch):
    data = sample_data()
    data["forecasts"] = [
        {"startTime": "2026-01-02T00:00:00Z", "publishTime": "2026-01-01T11:01:00Z", "generation": 90}
    ]
    monkeypatch.setattr(app, "read_data", lambda: data)
    result = app.analyze(time(11, 0))
    assert result["count"] == 0
    assert result["metrics"]["maeMw"] is None
