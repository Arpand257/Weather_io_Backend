"""
WeatherIQ AI Assistant Engine

Supports two real intelligence layers (no hardcoded keyword mock):
1. Generative LLM layer (Google Gemini, OpenAI, Groq, or local Ollama) grounded
   with live IoT telemetry, 24h database history, Random Forest forecasts,
   XAI feature importances, comfort/activity scores, and anomaly detections.
2. Local NLU + ML Analytics layer using scikit-learn TF-IDF (word + char n-grams)
   cosine similarity + RapidFuzz fuzzy matching + multi-intent synthesis +
   multi-turn conversation context resolution.
"""

from __future__ import annotations

import math
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

from app import database
from app.analytics import calculate_device_health, calculate_weather_score, detect_anomalies
from app.ml_model import predictor

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

try:
    import httpx
except ImportError:
    httpx = None

try:
    from rapidfuzz import fuzz as _rapidfuzz
except ImportError:
    _rapidfuzz = None
    from difflib import SequenceMatcher


# ── Category helpers ──────────────────────────────────────────────────────────

def _aqi_category(val: float) -> Dict[str, str]:
    if val <= 50:
        return {"label": "Good", "color": "#10B981"}
    if val <= 100:
        return {"label": "Moderate", "color": "#F59E0B"}
    if val <= 150:
        return {"label": "Unhealthy (Sensitive)", "color": "#F97316"}
    if val <= 200:
        return {"label": "Unhealthy", "color": "#EF4444"}
    if val <= 300:
        return {"label": "Very Unhealthy", "color": "#7C3AED"}
    return {"label": "Hazardous", "color": "#991B1B"}


def _uv_category(val: float) -> Dict[str, str]:
    if val <= 2:
        return {"label": "Low", "color": "#10B981"}
    if val <= 5:
        return {"label": "Moderate", "color": "#F59E0B"}
    if val <= 7:
        return {"label": "High", "color": "#F97316"}
    if val <= 10:
        return {"label": "Very High", "color": "#EF4444"}
    return {"label": "Extreme", "color": "#7C3AED"}


def _estimate_uv(sunlight: Optional[str], hour: int) -> int:
    if sunlight == "Bright" and 10 <= hour <= 16:
        return 6
    if sunlight == "Bright":
        return 3
    return 0


def _compute_feels_like_and_dew(temp: float, humidity: float) -> Tuple[float, float]:
    e = (humidity / 100.0) * 6.105 * math.exp((17.27 * temp) / (237.7 + temp))
    feels_like = round(temp + 0.33 * e - 4.0, 1)
    # Magnus-Tetens dew point approximation
    gamma = math.log(max(humidity, 1.0) / 100.0) + (17.27 * temp) / (237.7 + temp)
    dew_point = round((237.7 * gamma) / (17.27 - gamma), 1)
    return feels_like, dew_point


def _compute_activity_scores(current: Dict[str, Any]) -> List[Dict[str, Any]]:
    temp = float(current.get("temperature", 25.0))
    hum = float(current.get("humidity", 60.0))
    aqi = float(current.get("air_quality", 50.0))
    uv = float(current.get("uv_index", 3.0))
    wind = float(current.get("wind_speed", 10.0))
    rain_prob = float(current.get("rain_prob_pct", 10.0))

    def score_activity(opt_lo: float, opt_hi: float) -> int:
        s = 100.0
        if temp < opt_lo - 5 or temp > opt_hi + 8:
            s -= 30
        elif temp < opt_lo or temp > opt_hi:
            s -= 15
        if hum > 80:
            s -= 20
        elif hum > 70:
            s -= 10
        if aqi > 150:
            s -= 30
        elif aqi > 100:
            s -= 15
        elif aqi > 50:
            s -= 5
        if uv > 8:
            s -= 25
        elif uv > 6:
            s -= 10
        if wind > 40:
            s -= 25
        elif wind > 25:
            s -= 10
        if rain_prob > 70:
            s -= 30
        elif rain_prob > 40:
            s -= 15
        elif rain_prob > 20:
            s -= 5
        return max(0, min(100, round(s)))

    activities = [
        {"id": "running", "label": "Running", "score": score_activity(16, 22)},
        {"id": "cycling", "label": "Cycling", "score": score_activity(16, 25)},
        {"id": "walking", "label": "Walking", "score": score_activity(15, 28)},
        {"id": "sports", "label": "Outdoor Sports", "score": score_activity(16, 24)},
        {"id": "picnic", "label": "Picnic", "score": score_activity(20, 30)},
        {"id": "outdoor_work", "label": "Outdoor Work", "score": score_activity(18, 28)},
        {"id": "travel", "label": "Travel / Commute", "score": score_activity(15, 30)},
    ]
    return sorted(activities, key=lambda x: x["score"], reverse=True)


# ── Grounded Context Builder ──────────────────────────────────────────────────

def build_weather_context(db_session, payload_context: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Assemble live IoT, DB history trends, ML predictions, XAI, anomalies, and external data."""
    payload_context = payload_context or {}
    now = datetime.now(timezone.utc)

    latest = database.get_latest_reading(db_session)
    readings = database.get_history(db_session, limit=24) or []
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    readings_today = database.get_readings_count_since(db_session, today_start)
    first_reading = database.get_first_reading(db_session)

    device_health = calculate_device_health(latest, readings_today, first_reading)

    # Allow fallback to frontend iotData if DB is empty
    fe_current = (payload_context.get("iotData") or {}).get("current") or {}

    has_live_db = latest is not None
    if latest:
        temp = float(latest.temperature if latest.temperature is not None else 25.0)
        humidity = float(latest.humidity if latest.humidity is not None else 60.0)
        pressure = float(latest.pressure if (latest.pressure is not None and latest.pressure > 500) else 1013.25)
        aqi = float(latest.air_quality if latest.air_quality is not None else 50.0)
        rain_status = latest.rain or "No Rain"
        sunlight = latest.sunlight or "Bright"
        ts = latest.timestamp if latest.timestamp else now
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        data_age_mins = round((now - ts).total_seconds() / 60.0, 1)
    elif fe_current:
        def _as_float(val, default: float) -> float:
            try:
                return float(val) if val is not None else default
            except (TypeError, ValueError):
                return default

        temp = _as_float(fe_current.get("temperature"), 25.0)
        humidity = _as_float(fe_current.get("humidity"), 60.0)
        raw_press = _as_float(fe_current.get("pressure"), 1013.25)
        pressure = raw_press if raw_press > 500 else 1013.25
        aqi = _as_float(
            fe_current.get("aqi") if fe_current.get("aqi") is not None else fe_current.get("air_quality"),
            50.0,
        )
        rain_val = fe_current.get("rain")
        if isinstance(rain_val, bool):
            rain_status = "Raining" if rain_val else (fe_current.get("rainStatus") or "No Rain")
        elif isinstance(rain_val, str):
            rain_status = "Raining" if rain_val.strip().lower() in ("raining", "wet", "rain", "true", "yes", "1") else "No Rain"
        else:
            rain_status = fe_current.get("rainStatus") or "No Rain"
        sunlight = fe_current.get("sunlight") or "Bright"
        data_age_mins = 0.0
    else:
        return {"available": False, "device_health": device_health}

    hour_local = datetime.now().hour
    uv_index = float(fe_current.get("uvIndex") if fe_current.get("uvIndex") is not None else _estimate_uv(sunlight, hour_local))
    wind_speed = float(fe_current.get("windSpeed", 10.0))
    feels_like, dew_point = _compute_feels_like_and_dew(temp, humidity)

    # Historical summary (readings come newest-first from database.get_history)
    history_chron = list(reversed(readings))
    temps = [float(r.temperature) for r in history_chron if r.temperature is not None]
    hums = [float(r.humidity) for r in history_chron if r.humidity is not None]
    aqis = [float(r.air_quality) for r in history_chron if r.air_quality is not None]
    pressures = [float(r.pressure) for r in history_chron if r.pressure is not None and r.pressure > 500]

    pressure_trend = "stable"
    pressure_delta = 0.0
    if len(pressures) >= 3:
        pressure_delta = round(pressures[-1] - pressures[0], 1)
        if pressure_delta > 1.0:
            pressure_trend = "rising"
        elif pressure_delta < -1.0:
            pressure_trend = "falling"

    temp_trend = "stable"
    temp_delta = 0.0
    if len(temps) >= 3:
        temp_delta = round(temps[-1] - temps[0], 1)
        if temp_delta > 1.0:
            temp_trend = "warming"
        elif temp_delta < -1.0:
            temp_trend = "cooling"

    # ML Prediction + probability + feature importances
    ml_input = {
        "temperature": temp,
        "humidity": humidity,
        "pressure": pressure,
        "air_quality": aqi,
    }
    prediction = predictor.predict(ml_input)
    rain_prob_pct = 80.0 if prediction.get("rain_tomorrow") else 15.0
    feature_importance: Dict[str, Any] = {}

    if predictor.is_loaded:
        try:
            df = pd.DataFrame([ml_input])
            scaled = predictor.scaler.transform(df)
            proba = predictor.rain_model.predict_proba(scaled)[0]
            rain_prob_pct = round(float(proba[1]) * 100.0, 1)
            fnames = ["temperature", "humidity", "pressure", "air_quality"]
            feature_importance = {
                "rain": {fnames[i]: round(float(predictor.rain_model.feature_importances_[i]) * 100, 1) for i in range(4)},
                "temperature": {fnames[i]: round(float(predictor.temp_model.feature_importances_[i]) * 100, 1) for i in range(4)},
            }
        except Exception:
            pass

    if rain_status == "Raining":
        effective_rain_prob = max(rain_prob_pct, 90.0)
    else:
        effective_rain_prob = rain_prob_pct

    # Comfort Score
    score_data = calculate_weather_score({
        "temperature": temp,
        "humidity": humidity,
        "air_quality": aqi,
        "uvIndex": uv_index,
        "pressure": pressure,
        "rain": rain_status,
        "rainProbability": effective_rain_prob,
        "windSpeed": wind_speed,
    })

    # Anomalies
    history_dicts = [
        {
            "temperature": r.temperature,
            "humidity": r.humidity,
            "air_quality": r.air_quality,
            "pressure": r.pressure,
            "timestamp": r.timestamp.isoformat() if r.timestamp else None,
        }
        for r in history_chron
    ]
    anomalies = detect_anomalies(history_dicts, ml_input)

    current_summary = {
        "temperature": round(temp, 1),
        "feels_like": feels_like,
        "dew_point": dew_point,
        "humidity": round(humidity, 1),
        "pressure": round(pressure, 1),
        "air_quality": round(aqi),
        "aqi_info": _aqi_category(aqi),
        "uv_index": round(uv_index, 1),
        "uv_info": _uv_category(uv_index),
        "rain_status": rain_status,
        "sunlight": sunlight,
        "wind_speed": round(wind_speed, 1),
        "rain_prob_pct": rain_prob_pct,
        "data_age_mins": data_age_mins,
        "source_type": "LIVE IoT" if has_live_db else "FRONTEND CONTEXT",
    }

    activities = _compute_activity_scores(current_summary)
    external = payload_context.get("externalWeather")

    return {
        "available": True,
        "has_live_db": has_live_db,
        "current": current_summary,
        "history": {
            "count": len(history_chron),
            "temp_min": round(min(temps), 1) if temps else None,
            "temp_max": round(max(temps), 1) if temps else None,
            "temp_avg": round(sum(temps) / len(temps), 1) if temps else None,
            "temp_delta": temp_delta,
            "temp_trend": temp_trend,
            "humidity_avg": round(sum(hums) / len(hums), 1) if hums else None,
            "aqi_avg": round(sum(aqis) / len(aqis), 1) if aqis else None,
            "pressure_delta": pressure_delta,
            "pressure_trend": pressure_trend,
        },
        "prediction": {
            **prediction,
            "rain_probability_pct": rain_prob_pct,
        },
        "feature_importance": feature_importance,
        "weather_score": score_data,
        "activities": activities,
        "anomalies": anomalies,
        "device_health": device_health,
        "external": external,
    }


# ── Local NLU Engine (TF-IDF + RapidFuzz + Multi-Intent Synthesis) ────────────

_INTENT_EXAMPLES: Dict[str, List[str]] = {
    "outdoor_activity": [
        "can i go running now",
        "is it good for jogging outside",
        "safe for cycling or biking",
        "best activity outdoors right now",
        "should i go for a walk or picnic",
        "can i play outdoor sports or exercise",
        "good weather for workout or outdoor work",
    ],
    "rain_precipitation": [
        "is it going to rain tomorrow",
        "will it rain today or tomorrow",
        "do i need an umbrella right now",
        "rain probability and precipitation chance",
        "is it raining outside or wet weather",
        "chance of showers or thunderstorm",
    ],
    "temperature_feels": [
        "what is the temperature right now",
        "how hot or cold does it feel outside",
        "predicted max temperature tomorrow tonight",
        "feels like temperature and dew point",
        "warm chilly heatwave cold weather",
    ],
    "air_quality": [
        "what is the air quality index aqi",
        "is the air polluted or smoky outside",
        "should i wear a mask for pollution",
        "safe to breathe clean air mq135",
    ],
    "uv_sun": [
        "what is the uv index right now",
        "do i need sunscreen or sunglasses",
        "sunlight ldr brightness and sun protection",
        "where is the sun azimuth and elevation",
        "sunrise sunset solar position",
    ],
    "pressure_wind": [
        "what is the barometric pressure trend",
        "is pressure falling or rising storm warning",
        "weather front wind speed breezy conditions",
    ],
    "comfort_score": [
        "what is the overall weather comfort score",
        "how pleasant nice comfortable is the weather",
        "weather score breakdown and limiting factor",
        "rate the current weather conditions",
    ],
    "explainability_xai": [
        "why do you predict rain or high temperature",
        "explain the ai prediction and feature importance",
        "how did the random forest model decide this",
        "what factors drive the forecast",
    ],
    "anomalies_alerts": [
        "are there any weather anomalies or sensor spikes",
        "any safety alerts warnings or unusual readings",
        "is anything abnormal or dangerous right now",
    ],
    "device_health": [
        "is my iot weather station online and healthy",
        "esp8266 nodemcu sensor status and uptime",
        "how many readings today wifi signal battery",
        "are all sensors dht11 bmp180 mq135 working",
    ],
    "history_trends": [
        "how has weather changed over the last hours",
        "show recent 24h trends and history",
        "temperature and pressure history trend",
        "min max average readings recently past 24 hours",
        "getting warmer or cooler historical data",
    ],
    "clothing_advice": [
        "what should i wear today outfit advice",
        "should i take a jacket coat or light clothes",
        "travel packing clothing tips for this weather",
    ],
    "external_compare": [
        "compare local iot sensor with searched external city",
        "how does my station compare with external weather api",
        "difference between local reading and selected city",
    ],
    "summary_briefing": [
        "give me a full weather summary and briefing",
        "what is the weather like right now",
        "hello hi status overview report",
        "tell me everything about today weather",
    ],
}


class WeatherIQNLU:
    """TF-IDF (utterance + intent centroid) + fuzzy semantic intent classifier."""

    def __init__(self) -> None:
        self._labels: List[str] = []
        self._intents: List[str] = list(_INTENT_EXAMPLES.keys())
        corpus: List[str] = []
        intent_docs: List[str] = []
        for intent, phrases in _INTENT_EXAMPLES.items():
            intent_docs.append(" ".join(phrases))
            for p in phrases:
                self._labels.append(intent)
                corpus.append(p)

        self._word_vec = TfidfVectorizer(ngram_range=(1, 2), lowercase=True, sublinear_tf=True)
        self._char_vec = TfidfVectorizer(analyzer="char_wb", ngram_range=(3, 5), lowercase=True, sublinear_tf=True)
        self._word_mat = self._word_vec.fit_transform(corpus + intent_docs)
        self._char_mat = self._char_vec.fit_transform(corpus + intent_docs)
        self._n_phrases = len(corpus)
        self._corpus = corpus

    def score_intents(self, query: str) -> List[Tuple[str, float]]:
        q_clean = re.sub(r"[^\w\s]", " ", query.lower()).strip()
        if not q_clean:
            return [("summary_briefing", 1.0)]

        q_word = self._word_vec.transform([q_clean])
        q_char = self._char_vec.transform([q_clean])

        word_sims = cosine_similarity(q_word, self._word_mat)[0]
        char_sims = cosine_similarity(q_char, self._char_mat)[0]

        intent_scores: Dict[str, float] = {k: 0.0 for k in _INTENT_EXAMPLES}
        # Utterance-level max + fuzzy match
        for idx, intent in enumerate(self._labels):
            if _rapidfuzz is not None:
                fuzz_sim = _rapidfuzz.token_set_ratio(q_clean, self._corpus[idx]) / 100.0
            else:
                fuzz_sim = SequenceMatcher(None, q_clean, self._corpus[idx]).ratio()

            combined = 0.45 * float(word_sims[idx]) + 0.30 * float(char_sims[idx]) + 0.25 * fuzz_sim
            if combined > intent_scores[intent]:
                intent_scores[intent] = combined

        # Intent-centroid similarity (catches queries spanning terms across different example phrases)
        for i, intent in enumerate(self._intents):
            c_idx = self._n_phrases + i
            centroid_score = 0.55 * float(word_sims[c_idx]) + 0.45 * float(char_sims[c_idx])
            if centroid_score > intent_scores[intent]:
                intent_scores[intent] = centroid_score

        ranked = sorted(intent_scores.items(), key=lambda x: x[1], reverse=True)
        return ranked


_NLU = WeatherIQNLU()


def _infer_previous_topic(history: List[Dict[str, Any]]) -> Optional[str]:
    if not history:
        return None
    for msg in reversed(history):
        if msg.get("topic"):
            return msg["topic"]
        content = (msg.get("content") or "").lower()
        if not content:
            continue
        ranked = _NLU.score_intents(content)
        if ranked and ranked[0][1] >= 0.30:
            return ranked[0][0]
    return None


def _is_followup_query(query: str) -> bool:
    q = query.lower().strip()
    tokens = q.split()
    followup_cues = {
        "why", "how", "explain", "more", "details", "really", "sure",
        "tomorrow", "later", "tonight", "compare", "else", "reason",
    }
    return len(tokens) <= 4 and any(t.strip("?.!,") in followup_cues for t in tokens)


def _generate_local_nlu_response(
    query: str,
    ctx: Dict[str, Any],
    history: List[Dict[str, Any]],
) -> Dict[str, Any]:
    if not ctx.get("available"):
        return {
            "answer": "No live sensor data is available in the database yet. Connect your ESP8266 weather station or ingest a reading via `/api/ingest` so I can analyze real conditions.",
            "sources": [{"label": "IoT Station", "value": "No readings yet", "source": "LIVE IoT"}],
            "confidence": 65,
            "engine": "WeatherIQ NLU + ML",
            "topic": "device_health",
            "suggestedFollowUps": ["Is my IoT station online?", "How does the AI model work?"],
        }

    c = ctx["current"]
    h = ctx["history"]
    pred = ctx["prediction"]
    score_info = ctx["weather_score"]
    activities = ctx["activities"]
    anomalies = ctx["anomalies"]
    device = ctx["device_health"]["device"]
    fi = ctx.get("feature_importance") or {}
    ext = ctx.get("external")

    q_lower = query.lower()
    ranked = _NLU.score_intents(query)
    top_intent, top_score = ranked[0]
    if re.search(r"\b(compare|comparison|versus|vs)\b", q_lower):
        top_intent, top_score = "external_compare", 1.0

    # Follow-up resolution using conversation history
    if _is_followup_query(query):
        prev_topic = _infer_previous_topic(history)
        if any(w in q_lower for w in ["why", "how", "reason", "explain"]):
            top_intent = "explainability_xai"
            top_score = max(top_score, 0.72)
        elif prev_topic and top_score < 0.48:
            top_intent = prev_topic
            top_score = 0.68

    # Pick multi-intent set (primary + any strong secondary intents)
    selected_intents = [top_intent]
    for intent_name, sc in ranked[1:4]:
        if sc >= 0.44 and (top_score - sc) <= 0.16 and intent_name not in selected_intents:
            selected_intents.append(intent_name)

    # Weak semantic match -> provide holistic briefing
    if top_score < 0.22:
        selected_intents = ["summary_briefing"]

    parts: List[str] = []
    sources: List[Dict[str, str]] = []
    seen_sources = set()

    def add_source(label: str, value: str, source: str) -> None:
        key = (label, source)
        if key not in seen_sources:
            seen_sources.add(key)
            sources.append({"label": label, "value": value, "source": source})

    for intent in selected_intents:
        if intent == "outdoor_activity":
            requested_id = None
            for kw, act_id in [
                ("run", "running"), ("jog", "running"), ("cycl", "cycling"), ("bike", "cycling"),
                ("walk", "walking"), ("sport", "sports"), ("picnic", "picnic"),
                ("work", "outdoor_work"), ("travel", "travel"), ("commute", "travel"),
            ]:
                if kw in q_lower:
                    requested_id = act_id
                    break
            target_act = next((a for a in activities if a["id"] == requested_id), activities[0])
            best_act = activities[0]
            reasons = []
            if c["temperature"] >= 32:
                reasons.append(f"warm temperature ({c['temperature']}°C)")
            elif c["temperature"] < 14:
                reasons.append(f"cool temperature ({c['temperature']}°C)")
            if c["humidity"] >= 75:
                reasons.append(f"high humidity ({c['humidity']}%)")
            if c["uv_index"] >= 7:
                reasons.append(f"elevated UV ({c['uv_index']})")
            if c["air_quality"] >= 100:
                reasons.append(f"poor air quality (AQI {c['air_quality']})")
            if c["rain_status"] == "Raining" or pred.get("rain_probability_pct", 0) >= 60:
                reasons.append("rain risk")

            verdict = (
                "great right now" if target_act["score"] >= 80
                else "moderate right now" if target_act["score"] >= 55
                else "not ideal right now"
            )
            reason_txt = f" Limiting factors: {', '.join(reasons)}." if reasons else " All measured parameters are in comfortable ranges."
            best_note = (
                f" Best option currently: {best_act['label']} ({best_act['score']}/100)."
                if best_act["id"] != target_act["id"] else ""
            )
            parts.append(
                f"{target_act['label']} conditions are {verdict} (suitability: {target_act['score']}/100, overall Weather Score: {score_info['score']}/100).{reason_txt}{best_note}"
            )
            add_source("Temperature", f"{c['temperature']}°C (feels {c['feels_like']}°C)", c["source_type"])
            add_source("Humidity & AQI", f"{c['humidity']}% • AQI {c['air_quality']}", c["source_type"])
            add_source(f"{target_act['label']} Score", f"{target_act['score']}/100", "ANALYTICS")

        elif intent == "rain_precipitation":
            rain_pct = pred.get("rain_probability_pct", 15.0)
            rain_tomorrow = pred.get("rain_tomorrow", False)
            advice = (
                "Carry an umbrella — precipitation is active or likely."
                if c["rain_status"] == "Raining" or rain_tomorrow or rain_pct >= 50
                else "Umbrella is unlikely to be needed based on current telemetry."
            )
            parts.append(
                f"Rain sensor currently reads **{c['rain_status']}** (humidity {c['humidity']}%, pressure {c['pressure']} hPa, {h['pressure_trend']}). "
                f"Our Random Forest classifier estimates a **{rain_pct}%** chance of rain tomorrow ({'Rain expected' if rain_tomorrow else 'No rain predicted'}). {advice}"
            )
            add_source("Rain Sensor", c["rain_status"], c["source_type"])
            add_source("Pressure Trend", f"{c['pressure']} hPa ({h['pressure_trend']})", c["source_type"])
            add_source("Tomorrow Rain Prob", f"{rain_pct}%", "AI PREDICTED")

        elif intent == "temperature_feels":
            pred_max = pred.get("predicted_max_temp")
            range_str = (
                f" Recent 24-reading range: {h['temp_min']}°C–{h['temp_max']}°C (avg {h['temp_avg']}°C, trend: {h['temp_trend']})."
                if h["temp_min"] is not None else ""
            )
            pred_str = f" ML model predicts a max temperature of **{pred_max}°C**." if pred_max is not None else ""
            parts.append(
                f"Current temperature is **{c['temperature']}°C** (feels like **{c['feels_like']}°C**, dew point {c['dew_point']}°C) with {c['humidity']}% humidity.{range_str}{pred_str}"
            )
            add_source("Temperature", f"{c['temperature']}°C", c["source_type"])
            add_source("Feels Like / Dew Pt", f"{c['feels_like']}°C / {c['dew_point']}°C", "ANALYTICS")
            if pred_max is not None:
                add_source("Predicted Max", f"{pred_max}°C", "AI PREDICTED")

        elif intent == "air_quality":
            aqi_lbl = c["aqi_info"]["label"]
            avg_txt = f" Recent average AQI is {h['aqi_avg']}." if h["aqi_avg"] is not None else ""
            guidance = (
                "Air is clean and safe for all outdoor activities." if c["air_quality"] <= 50
                else "Acceptable for most people; sensitive groups should monitor prolonged exertion." if c["air_quality"] <= 100
                else "Elevated pollution — consider an N95 mask and limit strenuous outdoor activity."
            )
            parts.append(f"Air quality is **{aqi_lbl}** at **AQI {c['air_quality']}** (MQ-135 sensor).{avg_txt} {guidance}")
            add_source("Air Quality (MQ-135)", f"AQI {c['air_quality']} ({aqi_lbl})", c["source_type"])

        elif intent == "uv_sun":
            az = pred.get("sun_azimuth", "—")
            el = pred.get("sun_elevation", "—")
            uv_lbl = c["uv_info"]["label"]
            prot = (
                "No sun protection needed." if c["uv_index"] <= 2
                else "Light protection advised during midday." if c["uv_index"] <= 5
                else "Apply SPF 50+ sunscreen and wear sunglasses."
            )
            parts.append(
                f"Sunlight LDR reads **{c['sunlight']}**, giving an estimated UV Index of **{c['uv_index']} ({uv_lbl})**. "
                f"Solar position is Azimuth **{az}°**, Elevation **{el}°** ({'above horizon' if isinstance(el, (int, float)) and el > 0 else 'below horizon'}). {prot}"
            )
            add_source("Sunlight & UV", f"{c['sunlight']} • UV {c['uv_index']} ({uv_lbl})", c["source_type"])
            add_source("Solar Position", f"Az {az}° / El {el}°", "ANALYTICS")

        elif intent == "pressure_wind":
            interpretation = (
                "Falling pressure often precedes clouds, gusty wind, or rain." if h["pressure_trend"] == "falling"
                else "Rising pressure typically indicates clearing, stable skies." if h["pressure_trend"] == "rising"
                else "Steady pressure indicates stable atmospheric conditions."
            )
            parts.append(
                f"Barometric pressure is **{c['pressure']} hPa** (change: {h['pressure_delta']:+.1f} hPa, trend: **{h['pressure_trend']}**). {interpretation}"
            )
            add_source("Barometer (BMP180)", f"{c['pressure']} hPa ({h['pressure_trend']})", c["source_type"])

        elif intent == "comfort_score":
            top_factor = min(score_info["factors"], key=lambda f: f["value"])
            parts.append(
                f"Current Weather Comfort Score is **{score_info['score']}/100 ({score_info['label']})**. "
                f"The main factor pulling the score down is **{top_factor['name']}** ({top_factor['detail']}, factor score {top_factor['value']}/100). "
                f"Top outdoor activity right now: **{activities[0]['label']}** ({activities[0]['score']}/100)."
            )
            add_source("Weather Comfort Score", f"{score_info['score']}/100 ({score_info['label']})", "ANALYTICS")
            add_source("Top Activity", f"{activities[0]['label']} ({activities[0]['score']}/100)", "ANALYTICS")

        elif intent == "explainability_xai":
            rain_pct = pred.get("rain_probability_pct", 15.0)
            pred_max = pred.get("predicted_max_temp", c["temperature"])
            if fi.get("rain"):
                top_rain = sorted(fi["rain"].items(), key=lambda x: x[1], reverse=True)
                top_temp = sorted(fi["temperature"].items(), key=lambda x: x[1], reverse=True)
                rain_drivers = ", ".join(f"{k.replace('_', ' ')} ({v}%)" for k, v in top_rain[:2])
                temp_drivers = ", ".join(f"{k.replace('_', ' ')} ({v}%)" for k, v in top_temp[:2])
                parts.append(
                    f"The Random Forest models base today's forecast (**{rain_pct}%** rain tomorrow, **{pred_max}°C** max temp) on learned feature weights: "
                    f"rain prediction relies primarily on {rain_drivers}, while max temperature relies primarily on {temp_drivers}. "
                    f"Current inputs: {c['temperature']}°C, {c['humidity']}% humidity, {c['pressure']} hPa ({h['pressure_trend']}), AQI {c['air_quality']}."
                )
            else:
                parts.append(
                    f"Predictions ({rain_pct}% rain chance, {pred_max}°C max) combine current temperature ({c['temperature']}°C), humidity ({c['humidity']}%), pressure ({c['pressure']} hPa), and AQI ({c['air_quality']})."
                )
            add_source("Rain Model Drivers", "Random Forest Importances", "AI PREDICTED")
            add_source("Live Inputs", f"{c['temperature']}°C • {c['humidity']}% • {c['pressure']} hPa", c["source_type"])

        elif intent == "anomalies_alerts":
            if anomalies:
                desc = "; ".join(f"{a['title']} ({a['current']}, expected {a['expected']}, Z={a['zScore']})" for a in anomalies)
                parts.append(f"⚠️ **{len(anomalies)} anomaly alert(s) detected:** {desc}.")
                add_source("Anomaly Detector", f"{len(anomalies)} active alert(s)", "ANALYTICS")
            else:
                parts.append(
                    f"✅ No statistical anomalies detected across recent sensor readings (checked temperature Z-score, AQI jumps, and barometric pressure shifts)."
                )
                add_source("Anomaly Detector", "All readings normal", "ANALYTICS")

        elif intent == "device_health":
            online_cnt = sum(1 for s in ctx["device_health"]["sensors"] if s["online"])
            total_cnt = len(ctx["device_health"]["sensors"])
            parts.append(
                f"IoT station **{device['name']}** (`{device['id']}`) is **{device['status'].upper()}** "
                f"({online_cnt}/{total_cnt} sensors online, uptime ~{device['uptime']}h, {ctx['device_health']['totalReadingsToday']} readings today, last reading {c['data_age_mins']} min ago)."
            )
            add_source("IoT Hardware", f"{device['status'].title()} • {online_cnt}/{total_cnt} sensors", c["source_type"])

        elif intent == "history_trends":
            if h["count"] > 0 and h["temp_avg"] is not None:
                parts.append(
                    f"Over the last **{h['count']}** recorded readings: temperature averaged **{h['temp_avg']}°C** "
                    f"(range {h['temp_min']}°C–{h['temp_max']}°C, trend: **{h['temp_trend']}** {h['temp_delta']:+.1f}°C), "
                    f"average humidity **{h['humidity_avg']}%**, average AQI **{h['aqi_avg']}**, and pressure trend is **{h['pressure_trend']}** ({h['pressure_delta']:+.1f} hPa)."
                )
                add_source("24h History", f"{h['count']} readings analyzed", "ANALYTICS")
            else:
                parts.append("No historical database readings are available yet to compute multi-hour trends.")
                add_source("24h History", "No DB history yet", "ANALYTICS")

        elif intent == "clothing_advice":
            tips = []
            if c["temperature"] >= 30 or c["feels_like"] >= 32:
                tips.append("light, breathable cotton clothing")
            elif c["temperature"] >= 20:
                tips.append("comfortable casual layers")
            elif c["temperature"] >= 12:
                tips.append("a light jacket or sweater")
            else:
                tips.append("warm layered clothing and a coat")
            if c["rain_status"] == "Raining" or pred.get("rain_probability_pct", 0) >= 50:
                tips.append("an umbrella or waterproof shell")
            if c["uv_index"] >= 5:
                tips.append("sunglasses & SPF 50+ sunscreen")
            if c["air_quality"] > 100:
                tips.append("an N95 mask")
            parts.append(
                f"At **{c['temperature']}°C** (feels like **{c['feels_like']}°C**, {c['rain_status']}, AQI {c['air_quality']}, UV {c['uv_index']}), wear {', '.join(tips)}."
            )
            add_source("Conditions", f"{c['temperature']}°C • {c['rain_status']}", c["source_type"])

        elif intent == "external_compare":
            if ext and ext.get("current"):
                ec = ext["current"]
                city_name = ec.get("city") or (ext.get("location") or {}).get("city") or "Selected City"
                ext_temp = ec.get("temperature") if ec.get("temperature") is not None else c["temperature"]
                ext_hum = ec.get("humidity") if ec.get("humidity") is not None else c["humidity"]
                tdiff = round(c["temperature"] - float(ext_temp), 1)
                hdiff = round(c["humidity"] - float(ext_hum), 1)
                source = "The station" if ctx["has_live_db"] else "The sample reading"
                temperature = f"{abs(tdiff)}°C {'warmer' if tdiff > 0 else 'cooler'}" if tdiff else "at the same temperature"
                humidity = f"{abs(hdiff)} percentage points {'higher' if hdiff > 0 else 'lower'}" if hdiff else "unchanged"
                temp_display = f"{ec.get('temperature')}°C" if ec.get("temperature") is not None else "--"
                hum_display = f"{ec.get('humidity')}% humidity" if ec.get("humidity") is not None else "humidity unavailable"
                parts.append(
                    f"{city_name} has {temp_display} and {hum_display}. "
                    f"{source} is {temperature} ({c['temperature']}°C), with humidity {humidity} ({c['humidity']}%)."
                )
                add_source(city_name, f"{temp_display} • {hum_display}", "EXTERNAL")
                add_source("Local IoT", f"{c['temperature']}°C • {c['humidity']}%", c["source_type"])
            else:
                parts.append("Open Compare and select a city or your device location, then ask me to compare again.")

        else:  # summary_briefing
            rain_pct = pred.get("rain_probability_pct", 15.0)
            pred_max = pred.get("predicted_max_temp", c["temperature"])
            anom_note = f" ⚠️ {len(anomalies)} anomaly alert(s) active." if anomalies else " No anomalies detected."
            parts.append(
                f"**Weather briefing:** {c['temperature']}°C (feels {c['feels_like']}°C), {c['humidity']}% humidity, "
                f"pressure {c['pressure']} hPa ({h['pressure_trend']}), AQI {c['air_quality']} ({c['aqi_info']['label']}), "
                f"UV {c['uv_index']} ({c['uv_info']['label']}), rain status: {c['rain_status']}. "
                f"Weather Score: **{score_info['score']}/100 ({score_info['label']})**. "
                f"AI predicts max **{pred_max}°C** and **{rain_pct}%** rain chance tomorrow.{anom_note}"
            )
            add_source("Live Telemetry", f"{c['temperature']}°C • {c['humidity']}% • AQI {c['air_quality']}", c["source_type"])
            add_source("AI Forecast", f"Max {pred_max}°C • {rain_pct}% rain", "AI PREDICTED")
            add_source("Weather Score", f"{score_info['score']}/100", "ANALYTICS")

    # Calibrate confidence dynamically using semantic similarity + data freshness
    freshness_penalty = 10 if c["data_age_mins"] > 30 else 0
    calibrated_conf = int(max(62, min(97, round(68 + top_score * 30 - freshness_penalty))))

    # Contextual follow-up suggestions
    followups_map = {
        "outdoor_activity": ["Will it rain tomorrow?", "What is the Weather Score?"],
        "rain_precipitation": ["Why do you predict that?", "What should I wear today?"],
        "temperature_feels": ["Show recent 24h trends", "Can I go running now?"],
        "air_quality": ["Any sensor anomalies?", "What is the Weather Score?"],
        "explainability_xai": ["Give me a full briefing", "Are my IoT sensors healthy?"],
        "device_health": ["Any sensor anomalies?", "Show recent 24h trends"],
    }
    followups = followups_map.get(top_intent, ["Can I go running now?", "Why do you predict that?"])

    return {
        "answer": "\n\n".join(parts),
        "sources": sources,
        "confidence": calibrated_conf,
        "engine": "WeatherIQ NLU + ML",
        "topic": top_intent,
        "suggestedFollowUps": followups,
    }


# ── Generative LLM Caller (Optional — Gemini / OpenAI / Groq / Ollama) ───────

def _resolve_llm_config(llm_config: Optional[Dict[str, Any]]) -> Optional[Dict[str, str]]:
    cfg = llm_config or {}
    provider = (cfg.get("provider") or os.getenv("LLM_PROVIDER") or "").strip().lower()
    api_key = (cfg.get("apiKey") or "").strip()
    model = (cfg.get("model") or "").strip()
    # Only server configuration may choose where model credentials are sent.

    # Auto-detect from environment if provider is auto/unset
    if provider in ("", "auto"):
        if os.getenv("GEMINI_API_KEY"):
            provider = "gemini"
            api_key = os.getenv("GEMINI_API_KEY", "")
        elif os.getenv("GOOGLE_API_KEY"):
            provider = "gemini"
            api_key = os.getenv("GOOGLE_API_KEY", "")
        elif os.getenv("OPENAI_API_KEY"):
            provider = "openai"
            api_key = os.getenv("OPENAI_API_KEY", "")
        elif os.getenv("GROQ_API_KEY"):
            provider = "groq"
            api_key = os.getenv("GROQ_API_KEY", "")
        elif os.getenv("OLLAMA_URL"):
            provider = "ollama"
        else:
            return None

    if provider == "gemini":
        key = api_key or os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or ""
        if not key:
            return None
        return {"provider": "gemini", "api_key": key, "model": model or os.getenv("GEMINI_MODEL", "gemini-2.5-flash")}

    if provider == "openai":
        key = api_key or os.getenv("OPENAI_API_KEY") or ""
        if not key:
            return None
        return {
            "provider": "openai",
            "api_key": key,
            "model": model or os.getenv("OPENAI_MODEL", "gpt-4o-mini"),
            "base_url": (os.getenv("OPENAI_BASE_URL") or "https://api.openai.com/v1").rstrip("/"),
        }

    if provider == "groq":
        key = api_key or os.getenv("GROQ_API_KEY") or ""
        if not key:
            return None
        return {
            "provider": "groq",
            "api_key": key,
            "model": model or os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile"),
            "base_url": "https://api.groq.com/openai/v1",
        }

    if provider == "ollama":
        url = (os.getenv("OLLAMA_URL") or "http://localhost:11434").rstrip("/")
        return {"provider": "ollama", "api_key": "", "model": model or os.getenv("OLLAMA_MODEL", "llama3.2"), "base_url": url}

    return None


def _build_system_prompt(ctx: Dict[str, Any]) -> str:
    if not ctx.get("available"):
        return (
            "You are WeatherIQ, a concise IoT weather station assistant. "
            "There are currently no live readings in the database. Inform the user clearly and do not invent measurements."
        )

    c = ctx["current"]
    h = ctx["history"]
    pred = ctx["prediction"]
    score = ctx["weather_score"]
    acts = ", ".join(f"{a['label']}={a['score']}/100" for a in ctx["activities"][:4])
    anoms = ", ".join(a["title"] for a in ctx["anomalies"]) if ctx["anomalies"] else "None"
    dev = ctx["device_health"]["device"]
    ext = ctx.get("external")
    ext_line = ""
    if ext and ext.get("current"):
        ec = ext["current"]
        city = ec.get("city") or (ext.get("location") or {}).get("city") or "Selected City"
        ext_line = f"\n- External Selected City ({city}): {ec.get('temperature')}°C, {ec.get('humidity')}% humidity, pressure {ec.get('pressure')} hPa"

    return (
        "You are WeatherIQ, an intelligent weather & IoT station assistant.\n"
        "Answer clearly, concisely (2-5 sentences max unless asked for detail), and strictly ground every number in the live telemetry below.\n"
        "LIVE TELEMETRY & ANALYTICS:\n"
        f"- Current Sensors ({c['source_type']}, {c['data_age_mins']}m ago): Temp {c['temperature']}°C (feels {c['feels_like']}°C, dew point {c['dew_point']}°C), "
        f"Humidity {c['humidity']}%, Pressure {c['pressure']} hPa ({h['pressure_trend']} {h['pressure_delta']:+.1f}), "
        f"AQI {c['air_quality']} ({c['aqi_info']['label']}), Sunlight {c['sunlight']}, UV ~{c['uv_index']}, Rain {c['rain_status']}\n"
        f"- 24-Reading History ({h['count']} pts): Temp avg {h['temp_avg']}°C ({h['temp_min']}–{h['temp_max']}°C, trend {h['temp_trend']}), Avg Humidity {h['humidity_avg']}%, Avg AQI {h['aqi_avg']}\n"
        f"- Random Forest ML Forecast: Rain tomorrow={pred.get('rain_tomorrow')} ({pred.get('rain_probability_pct')}% prob), Predicted Max Temp={pred.get('predicted_max_temp')}°C, Solar Az={pred.get('sun_azimuth')}°, El={pred.get('sun_elevation')}°\n"
        f"- Weather Comfort Score: {score['score']}/100 ({score['label']}) — {score['explanation']}\n"
        f"- Top Activity Scores: {acts}\n"
        f"- Active Anomalies: {anoms}\n"
        f"- IoT Station: {dev['name']} ({dev['id']}) status={dev['status']}, uptime={dev['uptime']}h, readings today={ctx['device_health']['totalReadingsToday']}"
        f"{ext_line}"
    )


async def _call_llm(
    cfg: Dict[str, str],
    system_prompt: str,
    query: str,
    history: List[Dict[str, Any]],
) -> Optional[str]:
    if httpx is None:
        return None

    recent_history = [m for m in history[-6:] if m.get("content") and m.get("role") in ("user", "assistant")]
    provider = cfg["provider"]

    async with httpx.AsyncClient(timeout=15.0) as client:
        if provider == "gemini":
            contents = [
                {
                    "role": "model" if m["role"] == "assistant" else "user",
                    "parts": [{"text": str(m["content"])}],
                }
                for m in recent_history
            ]
            contents.append({"role": "user", "parts": [{"text": query}]})
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{cfg['model']}:generateContent?key={cfg['api_key']}"
            res = await client.post(
                url,
                json={
                    "systemInstruction": {"parts": [{"text": system_prompt}]},
                    "contents": contents,
                    "generationConfig": {"temperature": 0.3, "maxOutputTokens": 350},
                },
            )
            if res.status_code != 200:
                return None
            data = res.json()
            candidates = data.get("candidates") or []
            if candidates:
                parts = (candidates[0].get("content") or {}).get("parts") or []
                text = "".join(p.get("text", "") for p in parts).strip()
                return text or None

        elif provider in ("openai", "groq"):
            messages = [{"role": "system", "content": system_prompt}]
            for m in recent_history:
                messages.append({"role": m["role"], "content": str(m["content"])})
            messages.append({"role": "user", "content": query})
            res = await client.post(
                f"{cfg['base_url']}/chat/completions",
                headers={"Authorization": f"Bearer {cfg['api_key']}"},
                json={"model": cfg["model"], "messages": messages, "temperature": 0.3, "max_tokens": 350},
            )
            if res.status_code != 200:
                return None
            data = res.json()
            choices = data.get("choices") or []
            if choices:
                return ((choices[0].get("message") or {}).get("content") or "").strip() or None

        elif provider == "ollama":
            messages = [{"role": "system", "content": system_prompt}]
            for m in recent_history:
                messages.append({"role": m["role"], "content": str(m["content"])})
            messages.append({"role": "user", "content": query})
            res = await client.post(
                f"{cfg['base_url']}/api/chat",
                json={"model": cfg["model"], "messages": messages, "stream": False},
            )
            if res.status_code != 200:
                return None
            data = res.json()
            return ((data.get("message") or {}).get("content") or "").strip() or None

    return None


# ── Public Entry Point ────────────────────────────────────────────────────────

async def handle_assistant_query(
    query: str,
    db_session,
    history: Optional[List[Dict[str, Any]]] = None,
    payload_context: Optional[Dict[str, Any]] = None,
    llm_config: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Process an assistant chat turn using LLM (if configured) or local NLU + ML."""
    q = (query or "").strip()
    if not q:
        return {
            "answer": "Please ask a question about current weather, forecasts, air quality, or your IoT station!",
            "sources": [],
            "confidence": 100,
            "engine": "WeatherIQ NLU + ML",
        }

    history = history or []
    ctx = build_weather_context(db_session, payload_context)

    # Compute local NLU analysis first so we always have calibrated sources, topic, and fallback
    local_result = _generate_local_nlu_response(q, ctx, history)

    resolved_llm = _resolve_llm_config(llm_config)
    if resolved_llm is not None:
        try:
            system_prompt = _build_system_prompt(ctx)
            llm_answer = await _call_llm(resolved_llm, system_prompt, q, history)
            if llm_answer:
                local_result["answer"] = llm_answer
                local_result["engine"] = f"{resolved_llm['provider'].title()} ({resolved_llm['model']})"
                local_result["confidence"] = min(98, max(local_result["confidence"], 90))
                return local_result
        except Exception:
            pass

    return local_result
