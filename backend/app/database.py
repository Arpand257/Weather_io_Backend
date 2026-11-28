from sqlalchemy import create_engine, Column, Integer, Float, DateTime, String
from sqlalchemy.orm import declarative_base, sessionmaker, Session
from datetime import datetime, timezone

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

def insert_reading(db, data: dict):
    # Use device time if provided, otherwise use current time
    timestamp_val = datetime.now(timezone.utc)
    if data.get("device_time"):
        try:
            timestamp_val = datetime.strptime(data.get("device_time"), "%Y-%m-%d %H:%M:%S")
        except ValueError:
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
