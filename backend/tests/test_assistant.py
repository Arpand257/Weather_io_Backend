import os
import sys
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app import assistant, database
from app.main import app


def _override_get_db():
    yield None


@pytest.fixture(autouse=True)
def isolated_assistant_db(monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, database.get_db, _override_get_db)


def test_nlu_typo_and_multi_intent():
    ranked = assistant._NLU.score_intents("shuld i go joging and is it going to rain tmrw?")
    top_intents = {name for name, sc in ranked[:3] if sc > 0.35}
    assert "outdoor_activity" in top_intents or "rain_precipitation" in top_intents


def test_assistant_comparison_uses_sample_without_claiming_live_data(monkeypatch):
    monkeypatch.setattr(assistant.database, "get_latest_reading", lambda db: None)
    monkeypatch.setattr(assistant.database, "get_history", lambda db, limit: [])
    monkeypatch.setattr(assistant.database, "get_readings_count_since", lambda db, since: 0)
    monkeypatch.setattr(assistant.database, "get_first_reading", lambda db: None)
    monkeypatch.setattr(assistant, "_resolve_llm_config", lambda config: None)
    response = TestClient(app).post("/api/ai/assistant", json={
        "query": "Compare my station with the selected city",
        "context": {
            "iotData": {"current": {"temperature": 25, "humidity": 55, "air_quality": 67}},
            "externalWeather": {"current": {"city": "London", "temperature": 25, "humidity": 60}},
        },
    }).json()
    assert response["topic"] == "external_compare"
    assert "sample reading" in response["answer"]
    assert "same temperature" in response["answer"]
    assert "5.0 percentage points lower" in response["answer"]


def test_assistant_api_with_live_context_and_followup(monkeypatch):
    now = datetime.now(timezone.utc)
    fake_readings = [
        SimpleNamespace(
            temperature=27.5, humidity=64.0, pressure=1012.4,
            air_quality=42.0, rain="No Rain", sunlight="Bright", timestamp=now,
        ),
        SimpleNamespace(
            temperature=26.2, humidity=66.0, pressure=1013.8,
            air_quality=44.0, rain="No Rain", sunlight="Bright", timestamp=now,
        ),
    ]
    monkeypatch.setattr(assistant.database, "get_latest_reading", lambda db: fake_readings[0])
    monkeypatch.setattr(assistant.database, "get_history", lambda db, limit=24: fake_readings)
    monkeypatch.setattr(assistant.database, "get_readings_count_since", lambda db, since: 12)
    monkeypatch.setattr(assistant.database, "get_first_reading", lambda db: fake_readings[-1])

    client = TestClient(app)

    # Status check
    st = client.get("/api/ai/assistant/status")
    assert st.status_code == 200
    assert "mode" in st.json()

    # Multi-intent query with typo
    res1 = client.post("/api/ai/assistant", json={
        "query": "Can I go joging and will it rain tomorow?",
        "history": [],
        "context": {},
    })
    assert res1.status_code == 200
    data1 = res1.json()
    assert data1["engine"] == "WeatherIQ NLU + ML"
    assert len(data1["sources"]) >= 2
    assert 60 <= data1["confidence"] <= 98
    assert isinstance(data1.get("suggestedFollowUps"), list)

    # Conversational follow-up ("why?")
    res2 = client.post("/api/ai/assistant", json={
        "query": "why?",
        "history": [
            {"role": "user", "content": "Will it rain tomorrow?", "topic": "rain_precipitation"},
            {"role": "assistant", "content": data1["answer"], "topic": "rain_precipitation"},
        ],
        "context": {},
    })
    assert res2.status_code == 200
    data2 = res2.json()
    assert data2["topic"] == "explainability_xai"
    assert "Random Forest" in data2["answer"] or "temperature" in data2["answer"].lower()


def test_assistant_external_city_comparison(monkeypatch):
    now = datetime.now(timezone.utc)
    fake_latest = SimpleNamespace(
        temperature=29.0, humidity=70.0, pressure=1010.0,
        air_quality=55.0, rain="No Rain", sunlight="Bright", timestamp=now,
    )
    monkeypatch.setattr(assistant.database, "get_latest_reading", lambda db: fake_latest)
    monkeypatch.setattr(assistant.database, "get_history", lambda db, limit=24: [fake_latest])
    monkeypatch.setattr(assistant.database, "get_readings_count_since", lambda db, since: 1)
    monkeypatch.setattr(assistant.database, "get_first_reading", lambda db: fake_latest)

    client = TestClient(app)
    res = client.post("/api/ai/assistant", json={
        "query": "Compare my local sensor with the external city weather",
        "context": {
            "externalWeather": {
                "current": {"city": "Kolkata", "temperature": 31.5, "humidity": 78, "pressure": 1008}
            }
        },
    })
    assert res.status_code == 200
    body = res.json()
    assert "Kolkata" in body["answer"]
    assert any(s["source"] == "EXTERNAL" for s in body["sources"])


def test_assistant_llm_provider_and_fallback(monkeypatch):
    now = datetime.now(timezone.utc)
    fake_latest = SimpleNamespace(
        temperature=24.0, humidity=55.0, pressure=1015.0,
        air_quality=35.0, rain="No Rain", sunlight="Bright", timestamp=now,
    )
    monkeypatch.setattr(assistant.database, "get_latest_reading", lambda db: fake_latest)
    monkeypatch.setattr(assistant.database, "get_history", lambda db, limit=24: [fake_latest])
    monkeypatch.setattr(assistant.database, "get_readings_count_since", lambda db, since: 5)
    monkeypatch.setattr(assistant.database, "get_first_reading", lambda db: fake_latest)

    async def fake_llm(cfg, system_prompt, query, history):
        assert "24.0°C" in system_prompt
        return f"Grounded LLM reply via {cfg['provider']}: great 24°C weather!"

    monkeypatch.setattr(assistant, "_call_llm", fake_llm)

    client = TestClient(app)
    res = client.post("/api/ai/assistant", json={
        "query": "Give me a weather briefing",
        "llmConfig": {"provider": "gemini", "apiKey": "test-key", "model": "gemini-2.5-flash"},
    })
    assert res.status_code == 200
    body = res.json()
    assert body["engine"] == "Gemini (gemini-2.5-flash)"
    assert "Grounded LLM reply via gemini" in body["answer"]

    # When LLM call fails, it should fall back cleanly to local NLU + ML
    async def failing_llm(cfg, system_prompt, query, history):
        raise RuntimeError("network down")

    monkeypatch.setattr(assistant, "_call_llm", failing_llm)
    res2 = client.post("/api/ai/assistant", json={
        "query": "Show history trends",
        "llmConfig": {"provider": "openai", "apiKey": "test-key", "model": "gpt-4o-mini"},
    })
    assert res2.status_code == 200
    body2 = res2.json()
    assert body2["engine"] == "WeatherIQ NLU + ML"
    assert "24.0" in body2["answer"]


def test_assistant_empty_db_uses_frontend_context(monkeypatch):
    monkeypatch.setattr(assistant.database, "get_latest_reading", lambda db: None)
    monkeypatch.setattr(assistant.database, "get_history", lambda db, limit=24: [])
    monkeypatch.setattr(assistant.database, "get_readings_count_since", lambda db, since: 0)
    monkeypatch.setattr(assistant.database, "get_first_reading", lambda db: None)

    client = TestClient(app)
    res = client.post("/api/ai/assistant", json={
        "query": "Show recent 24h trends",
        "context": {
            "iotData": {
                "current": {
                    "temperature": 30.2,
                    "humidity": 62,
                    "pressure": 1009.5,
                    "aqi": 48,
                    "rain": False,
                    "sunlight": "Bright",
                }
            }
        },
    })
    assert res.status_code == 200
    body = res.json()
    assert "None°C" not in body["answer"]
    assert "No historical database readings" in body["answer"]
