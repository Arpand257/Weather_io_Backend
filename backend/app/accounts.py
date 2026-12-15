"""Local accounts for private saved places. Public station endpoints stay public."""
import hashlib
import secrets
import time
from collections import deque
from threading import Lock

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field, SecretStr
from sqlalchemy import Column, ForeignKey, Integer, String, Float
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database import Base, engine, get_db


class User(Base):
    __tablename__ = "weather_users"
    id = Column(Integer, primary_key=True)
    username = Column(String(32), nullable=False, unique=True)
    password_hash = Column(String(97), nullable=False)


class Login(Base):
    __tablename__ = "weather_sessions"
    digest = Column(String(64), primary_key=True)
    user_id = Column(Integer, ForeignKey("weather_users.id"), nullable=False)
    expires = Column(Float, index=True, nullable=False)


class Place(Base):
    __tablename__ = "weather_places"
    user_id = Column(Integer, ForeignKey("weather_users.id"), primary_key=True)
    city_id = Column(Integer, primary_key=True)
    name = Column(String(150), nullable=False)
    lat = Column(Float, nullable=False)
    lng = Column(Float, nullable=False)


Base.metadata.create_all(engine, tables=[User.__table__, Login.__table__, Place.__table__])
COOKIE = "weather_session"
TTL = 7 * 24 * 3600
attempts = deque(maxlen=2048)
lock = Lock()


class Credentials(BaseModel):
    username: str = Field(pattern=r"^[A-Za-z0-9_.-]{3,32}$")
    password: SecretStr = Field(min_length=10, max_length=128)


class City(BaseModel):
    city_id: int = Field(gt=0, le=2147483647)
    name: str = Field(min_length=1, max_length=150)
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


def protect(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    # Cross-origin scripts must pass the CORS preflight before sending the header.
    if request.headers.get("x-weather-client") != "dashboard":
        raise HTTPException(403, "Open this action in the dashboard.")


router = APIRouter(prefix="/api/account", dependencies=[Depends(protect)])


def password_hash(password, salt):
    value = hashlib.scrypt(password.get_secret_value().encode(), salt=bytes.fromhex(salt),
                           n=32768, r=8, p=3, maxmem=64*1024*1024, dklen=32)
    return salt + ":" + value.hex()


def limit_attempts(request: Request):
    now = time.monotonic()
    host = request.client.host if request.client else "unknown"
    with lock:
        while attempts and attempts[0][0] < now - 60:
            attempts.popleft()
        if sum(ip == host for _, ip in attempts) >= 12:
            raise HTTPException(429, "Too many attempts. Try again in a minute.")
        attempts.append((now, host))


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def current_user(request: Request, db: Session = Depends(get_db)):
    session = db.get(Login, digest(request.cookies.get(COOKIE, "")))
    if session and session.expires > time.time():
        return db.get(User, session.user_id)
    return None


def signed_in(user=Depends(current_user)):
    if not user:
        raise HTTPException(401, "Sign in to save places.")
    return user


def profile(db, user):
    if not user:
        return {"username": None, "places": []}
    places = db.query(Place).filter_by(user_id=user.id).order_by(Place.name)
    return {"username": user.username, "places": [
        {"city_id": p.city_id, "name": p.name, "lat": p.lat, "lng": p.lng}
        for p in places
    ]}


def start_session(request, response, db, user):
    token = secrets.token_urlsafe(32)
    now = time.time()
    db.query(Login).filter(Login.expires <= now).delete()
    db.query(Login).filter_by(digest=digest(request.cookies.get(COOKIE, ""))).delete()
    db.add(Login(digest=digest(token), user_id=user.id, expires=now+TTL))
    db.commit()
    response.set_cookie(COOKIE, token, max_age=TTL, path="/api/account",
                        httponly=True, secure=request.url.scheme == "https", samesite="strict")
    return profile(db, user)


@router.get("/me")
def me(user=Depends(current_user), db: Session = Depends(get_db)):
    return profile(db, user)


@router.post("/register")
def register(data: Credentials, request: Request, response: Response, db: Session = Depends(get_db)):
    limit_attempts(request)
    user = User(username=data.username.lower(),
                password_hash=password_hash(data.password, secrets.token_hex(16)))
    db.add(user)
    try:
        db.flush()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "That username is taken.")
    return start_session(request, response, db, user)


@router.post("/login")
def login(data: Credentials, request: Request, response: Response, db: Session = Depends(get_db)):
    limit_attempts(request)
    user = db.query(User).filter_by(username=data.username.lower()).first()
    salt = user.password_hash.split(":")[0] if user else secrets.token_hex(16)
    candidate = password_hash(data.password, salt)
    if not user or not secrets.compare_digest(candidate, user.password_hash):
        raise HTTPException(401, "Incorrect username or password.")
    return start_session(request, response, db, user)


@router.post("/logout")
def logout(request: Request, response: Response, db: Session = Depends(get_db)):
    db.query(Login).filter_by(digest=digest(request.cookies.get(COOKIE, ""))).delete()
    db.commit()
    response.delete_cookie(COOKIE, path="/api/account", httponly=True, samesite="strict")
    return profile(db, None)


@router.post("/places")
def save_place(city: City, user=Depends(signed_in), db: Session = Depends(get_db)):
    if not db.get(Place, (user.id, city.city_id)):
        if db.query(Place).filter_by(user_id=user.id).count() >= 12:
            raise HTTPException(400, "Remove a saved city before adding another.")
        db.add(Place(user_id=user.id, **city.model_dump()))
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
    return profile(db, user)


@router.delete("/places/{city_id}")
def remove_place(city_id: int, user=Depends(signed_in), db: Session = Depends(get_db)):
    db.query(Place).filter_by(user_id=user.id, city_id=city_id).delete()
    db.commit()
    return profile(db, user)
