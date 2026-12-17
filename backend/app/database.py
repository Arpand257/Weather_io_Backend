from sqlalchemy import create_engine, Column, Integer, Float, DateTime, String
from sqlalchemy.orm import declarative_base, sessionmaker, Session
from datetime import datetime, timedelta, timezone
import json
import math
import os


def _load_backend_env() -> None:
    """Load key=value pairs from backend/.env without overriding explicit env vars."""
    backend_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env_path = os.path.join(backend_dir, ".env")
    if not os.path.exists(env_path):
        return
    try:
        with open(env_path, "r", encoding="utf-8") as f:
            for raw_line in f:
                line = raw_line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = val
    except OSError:
        pass


_load_backend_env()
DATABASE_URL = os.getenv("DATABASE_URL", "postgresql+psycopg2://postgres@localhost:5432/weather_db")

engine = create_engine(DATABASE_URL)
SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
Base = declarative_base()

class Reading(Base):
    __tablename__ = "readings"
    
    id = Column(Integer, primary_key=True, index=True)
    timestamp = Column(DateTime, default=lambda: datetime.now(timezone.utc).replace(tzinfo=None))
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
    "device_name": "SmartWeather Station NodeMCU",
    "location_name": "",
    "custom_location_name": False,
    "dashboard_locked": False,
    "esp_device_name": "",
    "esp_location_name": "",
}


def _clean_label(value, max_len: int) -> str:
    if value is None:
        return ""
    return " ".join(str(value).split())[:max_len]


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
    """Return active station coordinates, labels, and timezone offset (falls back to Barrackpore defaults)."""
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
                    cfg["state"] = str(saved["state"]) if saved.get("state") is not None else ""
                if saved.get("location_name"):
                    cfg["location_name"] = str(saved["location_name"])
                if saved.get("custom_location_name") is not None:
                    cfg["custom_location_name"] = bool(saved["custom_location_name"])
                if saved.get("device_name"):
                    cfg["device_name"] = str(saved["device_name"])
                if saved.get("dashboard_locked") is not None:
                    cfg["dashboard_locked"] = bool(saved["dashboard_locked"])
                if saved.get("esp_device_name"):
                    cfg["esp_device_name"] = str(saved["esp_device_name"])
                if saved.get("esp_location_name"):
                    cfg["esp_location_name"] = str(saved["esp_location_name"])
                if saved.get("esp_lat") is not None and saved.get("esp_lng") is not None:
                    cfg["esp_lat"] = saved.get("esp_lat")
                    cfg["esp_lng"] = saved.get("esp_lng")
                if saved.get("tz_offset") is not None:
                    tz = int(saved["tz_offset"])
                    if -720 <= tz <= 840:
                        cfg["tz_offset"] = tz
    except (OSError, ValueError, TypeError):
        pass
    return cfg


def update_station_config(
    lat: float = None,
    lng: float = None,
    tz_offset: int = None,
    location_name: str = None,
    device_name: str = None,
    source: str = "esp",
) -> dict:
    """Persist configured station coordinates, custom labels, and/or timezone offset to JSON sidecar."""
    cfg = get_station_config()
    changed = False

    clean_loc = _clean_label(location_name, 80)
    clean_dev = _clean_label(device_name, 64)
    has_coords = lat is not None and lng is not None and _valid_lat_lng(lat, lng)

    if source == "dashboard":
        if not cfg.get("dashboard_locked"):
            cfg["esp_location_name"] = cfg.get("location_name") or f"{cfg.get('city', '')}, {cfg.get('state', '')}".strip(", ")
            cfg["esp_device_name"] = cfg.get("device_name") or DEFAULT_STATION_CONFIG["device_name"]
            cfg["esp_lat"] = cfg.get("lat")
            cfg["esp_lng"] = cfg.get("lng")
        cfg["dashboard_locked"] = True
        changed = True
    elif cfg.get("dashboard_locked"):
        esp_changed = False
        if clean_loc and clean_loc != cfg.get("esp_location_name", ""):
            esp_changed = True
        if clean_dev and clean_dev != cfg.get("esp_device_name", ""):
            esp_changed = True
        if esp_changed:
            cfg["dashboard_locked"] = False
            changed = True
        else:
            clean_loc = ""
            clean_dev = ""
            has_coords = False

    if clean_loc:
        parts = [p.strip() for p in clean_loc.split(",", 1)]
        cfg["city"] = parts[0] or clean_loc
        cfg["state"] = parts[1] if len(parts) == 2 and parts[1] else ""
        cfg["location_name"] = clean_loc
        cfg["custom_location_name"] = True
        if source != "dashboard":
            cfg["esp_location_name"] = clean_loc
        changed = True

    if clean_dev:
        cfg["device_name"] = clean_dev
        if source != "dashboard":
            cfg["esp_device_name"] = clean_dev
        changed = True

    if has_coords:
        la = round(float(lat), 6)
        ln = round(float(lng), 6)
        cfg["lat"] = la
        cfg["lng"] = ln
        if source != "dashboard":
            cfg["esp_lat"] = la
            cfg["esp_lng"] = ln
        if not cfg.get("custom_location_name"):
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


def to_utc_iso(dt: datetime | None) -> str | None:
    """Serialize naive-UTC or aware datetime as an explicit UTC ISO-8601 Z string."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.isoformat().replace("+00:00", "Z")


def insert_reading(db, data: dict):
    # Store naive UTC timestamps so PostgreSQL TIMESTAMP columns in local timezones do not shift them.
    timestamp_val = datetime.now(timezone.utc).replace(tzinfo=None)
    if data.get("device_time"):
        try:
            parsed_dt = datetime.strptime(data.get("device_time"), "%Y-%m-%d %H:%M:%S")
            tz_min = data.get("tz_offset")
            if tz_min is None:
                tz_min = get_station_config().get("tz_offset", 0)
            tz_int = int(tz_min)
            if -720 <= tz_int <= 840:
                timestamp_val = (parsed_dt - timedelta(minutes=tz_int)).replace(tzinfo=None)
            else:
                timestamp_val = parsed_dt.replace(tzinfo=None)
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
