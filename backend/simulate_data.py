import argparse
import json
import math
import os
import random
import time
import urllib.request
from datetime import datetime, timedelta, timezone


DEFAULT_URL = "http://127.0.0.1:8000/api/ingest"


def _station_tz_offset() -> int:
    """Read station timezone offset (minutes from UTC) without modifying config."""
    cfg_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "station_config.json")
    try:
        with open(cfg_path, "r", encoding="utf-8") as f:
            tz = int(json.load(f).get("tz_offset", 330))
            if -720 <= tz <= 840:
                return tz
    except (OSError, ValueError, TypeError):
        pass
    return 330


def _sunlight_for_hour(hour: float, rainy: bool) -> str:
    if hour < 5.75 or hour >= 18.25:
        return "Dark"
    if rainy:
        return "Low"
    if hour < 7.5 or hour >= 16.75:
        return "Low"
    if hour < 10.0 or hour >= 15.0:
        return "Moderate"
    return "Bright"


def _build_reading(utc_dt: datetime, tz_offset: int, drift: dict, force_rain: bool = False) -> dict:
    local_dt = utc_dt + timedelta(minutes=tz_offset)
    hour = local_dt.hour + local_dt.minute / 60.0
    # Smooth diurnal curve peaking near 14:30 and cooling toward 04:30.
    diurnal = math.cos((hour - 14.5) * math.pi / 12.0)

    drift["temp"] = max(-2.2, min(2.2, drift["temp"] + random.uniform(-0.35, 0.35)))
    drift["hum"] = max(-6.0, min(6.0, drift["hum"] + random.uniform(-1.1, 1.1)))
    drift["pres"] = max(-3.5, min(3.5, drift["pres"] + random.uniform(-0.25, 0.25)))
    drift["air"] = max(-25.0, min(35.0, drift["air"] + random.uniform(-4.5, 4.5)))

    temp = round(21.8 + 4.4 * diurnal + drift["temp"], 1)
    hum = round(max(35.0, min(95.0, 62.0 - 11.5 * diurnal + drift["hum"])), 1)
    pres = round(1016.2 + 0.8 * math.cos((hour - 10.0) * math.pi / 6.0) + drift["pres"], 2)
    air = round(max(25.0, min(280.0, 108.0 + drift["air"])), 1)

    rainy = force_rain or (hum >= 86.0 and pres < 1012.5)
    rain = "Raining" if rainy else "No Rain"
    sunlight = _sunlight_for_hour(hour, rainy)

    return {
        "temperature": temp,
        "humidity": hum,
        "pressure": pres,
        "air_quality": air,
        "sunlight": sunlight,
        "rain": rain,
    }


def _post_reading(url: str, payload: dict) -> None:
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=8) as resp:
        resp.read()


def simulate(
    url: str = DEFAULT_URL,
    interval: float = 5.0,
    seed: int = 0,
    step_minutes: int = 15,
    count: int = 0,
) -> None:
    tz_offset = _station_tz_offset()
    drift = {"temp": 0.0, "hum": 0.0, "pres": 0.0, "air": 0.0}
    now_utc = datetime.now(timezone.utc)

    if seed > 0:
        print(f"Seeding {seed} historical readings ({step_minutes}m intervals)...")
        for idx in range(seed, 0, -1):
            point_utc = now_utc - timedelta(minutes=idx * step_minutes)
            payload = _build_reading(point_utc, tz_offset, drift)
            local_point = point_utc + timedelta(minutes=tz_offset)
            payload["device_time"] = local_point.strftime("%Y-%m-%d %H:%M:%S")
            try:
                _post_reading(url, payload)
                print(f"Seeded [{payload['device_time']}]: {payload}")
            except Exception as exc:
                print(f"Failed to seed reading: {exc}")
                break

    print(f"Starting simulated live data feed -> {url} (every {interval}s)...")
    sent = 0
    while count <= 0 or sent < count:
        payload = _build_reading(datetime.now(timezone.utc), tz_offset, drift)
        try:
            _post_reading(url, payload)
            print(f"Sent live data: {payload}")
        except Exception as exc:
            print(f"Failed to send data: {exc}")

        sent += 1
        if count > 0 and sent >= count:
            break
        time.sleep(interval)


def main() -> None:
    parser = argparse.ArgumentParser(description="Simulate live ESP8266 weather readings for SmartWeatherDash.")
    parser.add_argument("--url", default=DEFAULT_URL, help=f"Ingest endpoint URL (default: {DEFAULT_URL})")
    parser.add_argument("--interval", type=float, default=5.0, help="Seconds between live readings (default: 5)")
    parser.add_argument("--seed", type=int, default=0, help="Number of historical readings to seed first")
    parser.add_argument("--step-minutes", type=int, default=15, help="Minutes between seeded readings (default: 15)")
    parser.add_argument("--count", type=int, default=0, help="Stop after sending N live readings (0 = run continuously)")
    args = parser.parse_args()
    try:
        simulate(
            url=args.url,
            interval=max(1.0, args.interval),
            seed=max(0, args.seed),
            step_minutes=max(1, args.step_minutes),
            count=max(0, args.count),
        )
    except KeyboardInterrupt:
        print("Simulator stopped.")


if __name__ == "__main__":
    main()
