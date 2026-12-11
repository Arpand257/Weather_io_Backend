from sqlalchemy import create_engine, Column, Integer, Float, DateTime, String
from sqlalchemy.orm import declarative_base, sessionmaker, Session
from datetime import datetime, timedelta, timezone
import json
import math
import os
# You can change these credentials or load from environment variables later
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql+psycopg2://postgres:arpan123@localhost:5432/weather_db")

engine = create_engine(DATABASE_URL)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

class Reading(Base):
    __tablename__ = "readings"
    
    id = Column(Integer, primary_key=True, index=True)
    timestamp = Column(DateTime, default=lambda: datetime.now(timezone.utc))
    temperature = Column(Float)
    humidity = Column(Float)
    pressure = Column(Float)
    air_quality = Column(Float)
    sunlight = Column(String, nullable=True)
    rain = Column(String, nullable=True)

# Create tables
Base.metadata.create_all(bind=engine)

def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()

def _default_station_config_path() -> str:
    backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return os.getenv("STATION_CONFIG_PATH", os.path.join(backend_dir, "station_config.json"))


DEFAULT_STATION_CONFIG = {
    "lat": 22.738318,
    "lng": 88.479709,
    "tz_offset": 330,
    "city": "Barrackpore",
    "state": "West Bengal",
}


def _format_coord_state(lat: float, lng: float) -> str:
    ns = "N" if lat >= 0 else "S"
    ew = "E" if lng >= 0 else "W"
    return f"{abs(lat):.4f}°{ns}, {abs(lng):.4f}°{ew}"


def _valid_lat_lng(lat, lng) -> bool:
    try:
        la = float(lat)
        ln = float(lng)
    except (TypeError, ValueError):
        return False
    return math.isfinite(la) and math.isfinite(ln) and -90.0 <= la <= 90.0 and -180.0 <= ln <= 180.0


def get_station_config() -> dict:
    """Return active station coordinates and timezone offset (falls back to Barrackpore defaults)."""
    cfg = dict(DEFAULT_STATION_CONFIG)
    path = _default_station_config_path()
    try:
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                saved = json.load(f)
            if isinstance(saved, dict):
                if _valid_lat_lng(saved.get("lat"), saved.get("lng")):
                    cfg["lat"] = round(float(saved["lat"]), 6)
                    cfg["lng"] = round(float(saved["lng"]), 6)
                    if saved.get("city"):
                        cfg["city"] = str(saved["city"])
                    if saved.get("state"):
                        cfg["state"] = str(saved["state"])
                if saved.get("tz_offset") is not None:
                    tz = int(saved["tz_offset"])
                    if -720 <= tz <= 840:
                        cfg["tz_offset"] = tz
    except (OSError, ValueError, TypeError):
        pass
    return cfg


def update_station_config(lat: float = None, lng: float = None, tz_offset: int = None) -> dict:
    """Persist configured station coordinates and/or timezone offset to JSON sidecar."""
    cfg = get_station_config()
    changed = False

    if lat is not None and lng is not None and _valid_lat_lng(lat, lng):
        la = round(float(lat), 6)
        ln = round(float(lng), 6)
        cfg["lat"] = la
        cfg["lng"] = ln
        if abs(la - DEFAULT_STATION_CONFIG["lat"]) <= 0.05 and abs(ln - DEFAULT_STATION_CONFIG["lng"]) <= 0.05:
            cfg["city"] = DEFAULT_STATION_CONFIG["city"]
            cfg["state"] = DEFAULT_STATION_CONFIG["state"]
        else:
            cfg["city"] = "Custom Station"
            cfg["state"] = _format_coord_state(la, ln)
        changed = True

    if tz_offset is not None:
        try:
            tz = int(tz_offset)
            if -720 <= tz <= 840:
                cfg["tz_offset"] = tz
                changed = True
        except (TypeError, ValueError):
            pass

    if changed:
        cfg["updated_at"] = datetime.now(timezone.utc).isoformat()
        path = _default_station_config_path()
        try:
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(cfg, f, indent=2)
        except OSError:
            pass

    return cfg


def insert_reading(db, data: dict):
    # Use device time if provided, otherwise use current time
    timestamp_val = datetime.now(timezone.utc)
    if data.get("device_time"):
        try:
            parsed_dt = datetime.strptime(data.get("device_time"), "%Y-%m-%d %H:%M:%S")
            tz_min = data.get("tz_offset")
            if tz_min is not None:
                timestamp_val = (parsed_dt - timedelta(minutes=int(tz_min))).replace(tzinfo=timezone.utc)
            else:
                timestamp_val = parsed_dt
        except (ValueError, TypeError):
            pass

    db_reading = Reading(
        timestamp=timestamp_val,
        temperature=data.get("temperature"),
        humidity=data.get("humidity"),
        pressure=data.get("pressure"),
        air_quality=data.get("air_quality"),
        sunlight=data.get("sunlight"),
        rain=data.get("rain")
    )
    db.add(db_reading)
    db.commit()
    db.refresh(db_reading)
    return db_reading
def get_latest_reading(db: Session):
    return db.query(Reading).order_by(Reading.timestamp.desc()).first()

def get_history(db: Session, limit: int = 24):
    return db.query(Reading).order_by(Reading.timestamp.desc()).limit(limit).all()

def get_history_since(db: Session, since: datetime, limit: int = 500):
    return (
        db.query(Reading)
        .filter(Reading.timestamp >= since)
        .order_by(Reading.timestamp.asc())
        .limit(limit)
        .all()
    )

def get_total_readings_count(db: Session) -> int:
    return db.query(Reading).count()

def get_readings_count_since(db: Session, since: datetime) -> int:
    return db.query(Reading).filter(Reading.timestamp >= since).count()

def get_first_reading(db: Session):
    return db.query(Reading).order_by(Reading.timestamp.asc()).first()
