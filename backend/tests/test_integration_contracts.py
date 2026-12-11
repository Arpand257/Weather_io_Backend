import os
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import database, main as main_module, new_endpoints  # noqa: E402
from app.main import app  # noqa: E402


def _override_get_db():
    yield None


@pytest.fixture(autouse=True)
def isolated_db_override():
    prev = app.dependency_overrides.get(database.get_db)
    app.dependency_overrides[database.get_db] = _override_get_db
    try:
        yield
    finally:
        if prev is None:
            app.dependency_overrides.pop(database.get_db, None)
        else:
            app.dependency_overrides[database.get_db] = prev


def _patch_db_fn(monkeypatch, name, fn):
    for mod in (database, main_module, new_endpoints):
        if hasattr(mod, name):
            monkeypatch.setattr(mod, name, fn)


def _make_reading(minutes_ago=0, temp=29.0, humidity=70.0, pressure=1011.0, rain=False, aqi=55.0):
    ts = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(minutes=minutes_ago)
    return SimpleNamespace(
        id=minutes_ago + 1,
        timestamp=ts,
        temperature=temp,
        humidity=humidity,
        pressure=pressure,
        sunlight="Bright",
        air_quality=aqi,
        rain=rain,
    )


client = TestClient(app)


def test_history_range_sets_header_and_chronological_order(monkeypatch):
    captured = []
    r_old = _make_reading(minutes_ago=90, temp=27.5)
    r_new = _make_reading(minutes_ago=10, temp=30.0)

    def fake_get_history_since(db, since, limit=500):
        captured.append(("since", since, limit))
        if (datetime.now(timezone.utc).replace(tzinfo=None) - since) <= timedelta(hours=2):
            return []
        return [r_old, r_new]

    _patch_db_fn(monkeypatch, "get_history_since", fake_get_history_since)
    _patch_db_fn(monkeypatch, "get_total_readings_count", lambda db: 42)

    resp_24h = client.get("/api/weather/history?range=24h&limit=100")
    assert resp_24h.status_code == 200
    assert resp_24h.headers.get("X-Total-Readings") == "42"
    rows_24h = resp_24h.json()
    assert len(rows_24h) == 2
    assert rows_24h[0]["temperature"] == 27.5
    assert rows_24h[1]["temperature"] == 30.0

    resp_1h = client.get("/api/weather/history?range=1h&limit=100")
    assert resp_1h.status_code == 200
    assert resp_1h.headers.get("X-Total-Readings") == "42"
    assert resp_1h.json() == []

    assert len(captured) == 2
    assert captured[1][1] > captured[0][1]


def test_history_without_range_uses_get_history(monkeypatch):
    called = []
    r1 = _make_reading(minutes_ago=5, temp=28.0)

    def fake_get_history(db, limit=24):
        called.append(limit)
        return [r1]

    _patch_db_fn(monkeypatch, "get_history", fake_get_history)
    _patch_db_fn(monkeypatch, "get_total_readings_count", lambda db: 15)

    resp = client.get("/api/weather/history?limit=12")
    assert resp.status_code == 200
    assert resp.headers.get("X-Total-Readings") == "15"
    assert called == [12]
    assert len(resp.json()) == 1


def test_ai_validation_includes_null_humidity_accuracy_and_handles_sparse_data(monkeypatch):
    _patch_db_fn(monkeypatch, "get_history", lambda db, limit=24: [_make_reading(10), _make_reading(5)])
    sparse_resp = client.post("/api/ai/validation")
    assert sparse_resp.status_code == 200
    assert "error" in sparse_resp.json()

    readings = [
        _make_reading(minutes_ago=i * 15, temp=28.0 + (i % 3) * 0.5)
        for i in range(6)
    ]
    _patch_db_fn(monkeypatch, "get_history", lambda db, limit=24: readings)

    resp = client.post("/api/ai/validation")
    assert resp.status_code == 200
    body = resp.json()
    assert "error" not in body
    assert len(body["validations"]) > 0
    for item in body["validations"]:
        assert "humidity" in item["accuracies"]
        assert item["accuracies"]["humidity"] is None
    assert body["summary"]["humidityAccuracy"] is None
    assert isinstance(body["summary"]["temperatureAccuracy"], (int, float))
    assert body["summary"]["dataPoints"] == len(body["validations"])


def test_ai_explanation_accepts_aqi_alias():
    resp = client.post(
        "/api/ai/explanation",
        json={
            "current": {
                "temperature": 30.0,
                "humidity": 75.0,
                "pressure": 1008.0,
                "aqi": 120.0,
            }
        },
    )
    assert resp.status_code == 200
    serialized = str(resp.json())
    assert "120" in serialized


def test_weather_intelligence_handles_boolean_rain_and_alerts():
    resp = client.post(
        "/api/weather/intelligence",
        json={
            "current": {
                "temperature": 31.0,
                "humidity": 88.0,
                "aqi": 160.0,
                "rain": True,
                "rainStatus": "Raining",
                "sunlight": "Dark",
            }
        },
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["condition"] == "rainy"
    assert body["basedOnLiveData"] is True
    assert body.get("recommendations")
    alerts_text = str(body.get("safetyAlerts", [])).lower()
    assert "rain" in alerts_text
    assert "air" in alerts_text or "aqi" in alerts_text


def test_weather_forecast_returns_seven_days(monkeypatch):
    _patch_db_fn(monkeypatch, "get_latest_reading", lambda db: _make_reading(minutes_ago=1))
    resp = client.get("/api/weather/forecast")
    assert resp.status_code == 200
    body = resp.json()
    forecast = body["forecast"] if isinstance(body, dict) and "forecast" in body else body
    assert isinstance(forecast, list)
    assert len(forecast) == 7
    required_keys = {"date", "day", "condition", "high", "low", "rainProbability", "humidity", "wind"}
    for day_entry in forecast:
        assert required_keys.issubset(day_entry.keys())


def test_ingest_persists_custom_coordinates_for_iot_health_and_solar_predict(monkeypatch, tmp_path):
    cfg_file = tmp_path / "station_config.json"
    monkeypatch.setenv("STATION_CONFIG_PATH", str(cfg_file))

    recorded_payloads = []
    monkeypatch.setattr(main_module.database, "insert_reading", lambda db, data: recorded_payloads.append(data))
    monkeypatch.setattr(main_module.database, "get_latest_reading", lambda db: _make_reading(minutes_ago=1))
    monkeypatch.setattr(main_module.database, "get_readings_count_since", lambda db, since: 10)
    monkeypatch.setattr(main_module.database, "get_first_reading", lambda db: _make_reading(minutes_ago=60))

    ingest_resp = client.post(
        "/api/ingest",
        json={
            "temperature": 18.4,
            "humidity": 64.0,
            "pressure": 1015.2,
            "air_quality": 38.0,
            "sunlight": "Bright",
            "rain": "No Rain",
            "device_time": "2026-12-11 10:00:00",
            "latitude": 51.507351,
            "longitude": -0.127758,
            "tz_offset": 0,
        },
    )
    assert ingest_resp.status_code == 200
    assert ingest_resp.json() == {"status": "success", "recorded": True}
    assert recorded_payloads[-1]["latitude"] == pytest.approx(51.507351)
    assert recorded_payloads[-1]["longitude"] == pytest.approx(-0.127758)
    assert recorded_payloads[-1]["tz_offset"] == 0

    health_resp = client.get("/api/iot/health")
    assert health_resp.status_code == 200
    loc = health_resp.json()["device"]["location"]
    assert loc["lat"] == pytest.approx(51.507351, abs=1e-6)
    assert loc["lng"] == pytest.approx(-0.127758, abs=1e-6)
    assert loc["city"] == "Custom Station"
    assert "51.5074°N" in loc["state"]

    captured_predict_coords = {}

    def fake_predict(recent_data, lat=None, lon=None):
        captured_predict_coords["lat"] = lat
        captured_predict_coords["lon"] = lon
        return {"rain_tomorrow": False, "predicted_max_temp": 19.0, "sun_azimuth": 170.0, "sun_elevation": 15.0}

    monkeypatch.setattr(main_module.predictor, "predict", fake_predict)
    predict_resp = client.get("/api/weather/predict")
    assert predict_resp.status_code == 200
    assert captured_predict_coords["lat"] == pytest.approx(51.507351, abs=1e-6)
    assert captured_predict_coords["lon"] == pytest.approx(-0.127758, abs=1e-6)


def test_insert_reading_converts_local_device_time_using_tz_offset():
    added = []

    class DummyDB:
        def add(self, obj):
            added.append(obj)

        def commit(self):
            pass

        def refresh(self, obj):
            pass

    database.insert_reading(
        DummyDB(),
        {
            "temperature": 27.0,
            "humidity": 65.0,
            "pressure": 1010.0,
            "air_quality": 50.0,
            "device_time": "2026-12-11 15:30:00",
            "tz_offset": 330,
        },
    )
    assert len(added) == 1
    assert added[0].timestamp.replace(tzinfo=None) == datetime(2026, 12, 11, 10, 0, 0)
