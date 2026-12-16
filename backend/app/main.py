import sys
import os

# Inference uses small feature batches. Avoid reserving a BLAS workspace
# for every CPU thread, while respecting deployments with their own setting.
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")

# Ensure backend root is in sys.path so 'from app import ...' works from any directory
backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if backend_dir not in sys.path:
    sys.path.insert(0, backend_dir)

from fastapi import FastAPI, HTTPException, Depends, Response
from pydantic import BaseModel
from typing import List, Optional
from sqlalchemy.orm import Session
from app import database
from fastapi.middleware.cors import CORSMiddleware

app = FastAPI(title="SmartWeatherDash API")

_cors_origins_env = os.getenv("CORS_ORIGINS", "")
_cors_origins = [o.strip() for o in _cors_origins_env.split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origin_regex=r"https?://(localhost|127\.0\.0\.1|\[::1\])(:(55\d{2}|517\d|417\d|300\d|808\d))?",
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

from app.accounts import router as accounts_router
app.include_router(accounts_router)

class SensorData(BaseModel):
    temperature: float
    humidity: float
    pressure: float
    air_quality: float
    sunlight: Optional[str] = None
    rain: Optional[str] = None
    device_time: Optional[str] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    tz_offset: Optional[int] = None
    location_name: Optional[str] = None
    device_name: Optional[str] = None

class StationConfigPayload(BaseModel):
    device_name: Optional[str] = None
    location_name: Optional[str] = None
    latitude: Optional[float] = None
    longitude: Optional[float] = None
    tz_offset: Optional[int] = None


@app.get("/api/health")
async def health_check():
    return {"status": "healthy"}


@app.get("/api/station/config")
async def get_station_config_endpoint():
    return database.get_station_config()


@app.post("/api/station/config")
async def update_station_config_endpoint(payload: StationConfigPayload):
    return database.update_station_config(
        lat=payload.latitude,
        lng=payload.longitude,
        tz_offset=payload.tz_offset,
        location_name=payload.location_name,
        device_name=payload.device_name,
        source="dashboard",
    )

@app.post("/api/ingest")
async def ingest_data(data: SensorData, db: Session = Depends(database.get_db)):
    database.insert_reading(db, data.model_dump())
    if (
        (data.latitude is not None and data.longitude is not None)
        or data.tz_offset is not None
        or data.location_name is not None
        or data.device_name is not None
    ):
        database.update_station_config(
            lat=data.latitude,
            lng=data.longitude,
            tz_offset=data.tz_offset,
            location_name=data.location_name,
            device_name=data.device_name,
        )
    return {"status": "success", "recorded": True}

def _serialize_reading(reading) -> dict:
    return {
        "id": reading.id,
        "timestamp": database.to_utc_iso(reading.timestamp),
        "temperature": reading.temperature,
        "humidity": reading.humidity,
        "pressure": reading.pressure,
        "air_quality": reading.air_quality,
        "sunlight": reading.sunlight,
        "rain": reading.rain,
    }


@app.get("/api/weather/current")
async def get_current_weather(db: Session = Depends(database.get_db)):
    latest = database.get_latest_reading(db)
    if not latest:
        raise HTTPException(status_code=404, detail="No weather data found")
    return _serialize_reading(latest)

@app.get("/api/weather/history")
async def get_weather_history(
    response: Response,
    limit: int = 24,
    range: Optional[str] = None,
    db: Session = Depends(database.get_db),
):
    from datetime import timedelta
    total_count = database.get_total_readings_count(db)
    response.headers["X-Total-Readings"] = str(total_count)

    range_hours = {
        "1h": 1,
        "6h": 6,
        "12h": 12,
        "24h": 24,
        "7d": 24 * 7,
        "30d": 24 * 30,
    }
    if range and range in range_hours:
        since = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=range_hours[range])
        rows = database.get_history_since(db, since, limit=max(limit, 240))
        return [_serialize_reading(r) for r in rows]

    history = database.get_history(db, limit)
    return [_serialize_reading(r) for r in history]

from app.ml_model import predictor

@app.get("/api/weather/predict")
async def predict_weather(db: Session = Depends(database.get_db)):
    latest = database.get_latest_reading(db)
    if latest:
        recent_data = {
            "temperature": latest.temperature if latest.temperature is not None else 25.0,
            "humidity": latest.humidity if latest.humidity is not None else 60.0,
            "pressure": latest.pressure if (latest.pressure is not None and latest.pressure > 500) else 1013.25,
            "air_quality": latest.air_quality if latest.air_quality is not None else 45.0
        }
        based_on_live = True
    else:
        # Default baseline if no sensor readings have been ingested yet
        recent_data = {
            "temperature": 25.0,
            "humidity": 60.0,
            "pressure": 1013.25,
            "air_quality": 45.0
        }
        based_on_live = False

    station = database.get_station_config()
    prediction = predictor.predict(
        recent_data,
        lat=station.get("lat", 22.738318),
        lon=station.get("lng", 88.479709),
    )
    if isinstance(prediction, dict):
        prediction["based_on_live_data"] = based_on_live
    return prediction

from app.analytics import calculate_weather_score, calculate_device_health, detect_anomalies
from datetime import datetime, timezone
from fastapi import Body

def _resolve_score(payload: dict, db: Session):
    if payload and any(payload.values()):
        score_data = payload
    else:
        latest = database.get_latest_reading(db)
        if latest:
            score_data = {
                "temperature": latest.temperature,
                "humidity": latest.humidity,
                "air_quality": latest.air_quality,
                "pressure": latest.pressure,
                "rain": latest.rain,
                "sunlight": latest.sunlight,
            }
        else:
            score_data = {
                "temperature": 25.0,
                "humidity": 60.0,
                "air_quality": 45.0,
                "pressure": 1013.25,
            }
    return calculate_weather_score(score_data)

@app.get("/api/analytics/score")
@app.get("/api/v1/analytics/score")
async def get_weather_score_get(db: Session = Depends(database.get_db)):
    return _resolve_score(None, db)

@app.post("/api/analytics/score")
@app.post("/api/v1/analytics/score")
async def get_weather_score_post(payload: dict = Body(default=None), db: Session = Depends(database.get_db)):
    return _resolve_score(payload, db)

@app.get("/api/iot/health")
@app.get("/api/v1/iot/health")
async def get_device_health_endpoint(db: Session = Depends(database.get_db)):
    latest = database.get_latest_reading(db)
    now = datetime.now(timezone.utc)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=None)
    count_today = database.get_readings_count_since(db, today_start)
    first_reading = database.get_first_reading(db)
    station = database.get_station_config()
    return calculate_device_health(latest, count_today, first_reading, location=station)

def _resolve_anomalies(payload: dict, db: Session):
    history_data = []
    current_data = {}
    if payload and ("history" in payload or "current" in payload):
        history_data = payload.get("history", [])
        current_data = payload.get("current", {})

    if not history_data or not current_data:
        latest = database.get_latest_reading(db)
        readings = database.get_history(db, limit=24)
        if latest:
            current_data = {
                "temperature": latest.temperature,
                "humidity": latest.humidity,
                "air_quality": latest.air_quality,
                "pressure": latest.pressure,
            }
        if readings:
            history_data = [
                {
                    "temperature": r.temperature,
                    "humidity": r.humidity,
                    "air_quality": r.air_quality,
                    "pressure": r.pressure,
                    "timestamp": r.timestamp.isoformat() if r.timestamp else None,
                }
                for r in reversed(readings)
            ]
    return detect_anomalies(history_data, current_data)

@app.get("/api/analytics/anomalies")
@app.get("/api/v1/analytics/anomalies")
async def get_anomalies_get(db: Session = Depends(database.get_db)):
    return _resolve_anomalies(None, db)

@app.post("/api/analytics/anomalies")
@app.post("/api/v1/analytics/anomalies")
async def get_anomalies_post(payload: dict = Body(default=None), db: Session = Depends(database.get_db)):
    return _resolve_anomalies(payload, db)

from app.new_endpoints import register_new_endpoints
register_new_endpoints(app)

# Keep the dashboard and API on the same origin.
from fastapi.staticfiles import StaticFiles

frontend_dir = os.path.join(os.path.dirname(backend_dir), "Weather-IQ-")
if os.path.isdir(frontend_dir):
    # Register last so API routes take priority over static files.
    app.mount("/", StaticFiles(directory=frontend_dir, html=True), name="dashboard")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("app.main:app", host="0.0.0.0", port=8000, reload=True, app_dir=backend_dir)
