"""Live weather provider using Open-Meteo (zero API key required)."""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime

import requests

from ryujin_dash.models import WeatherDaily, WeatherData, WeatherHourly

log = logging.getLogger("ryujin_dash.weather")

# Default fallback if IP geolocation is unreachable
DEFAULT_LAT = 52.6049
DEFAULT_LON = -1.1488
DEFAULT_CITY = "Leicester"
DEFAULT_REGION = "England"

WMO_MAP: dict[int, tuple[str, str]] = {
    0: ("Clear", "clear"),
    1: ("Mostly Clear", "clear"),
    2: ("Partly Cloudy", "cloudy"),
    3: ("Overcast", "cloudy"),
    45: ("Fog", "fog"),
    48: ("Rime Fog", "fog"),
    51: ("Light Drizzle", "rain"),
    53: ("Drizzle", "rain"),
    55: ("Dense Drizzle", "rain"),
    56: ("Freezing Drizzle", "rain"),
    57: ("Freezing Drizzle", "rain"),
    61: ("Light Rain", "rain"),
    63: ("Rain", "rain"),
    65: ("Heavy Rain", "rain"),
    66: ("Freezing Rain", "rain"),
    67: ("Freezing Rain", "rain"),
    71: ("Light Snow", "snow"),
    73: ("Snow", "snow"),
    75: ("Heavy Snow", "snow"),
    77: ("Snow Grains", "snow"),
    80: ("Light Showers", "rain"),
    81: ("Showers", "rain"),
    82: ("Heavy Showers", "rain"),
    85: ("Snow Showers", "snow"),
    86: ("Snow Showers", "snow"),
    95: ("Thunderstorm", "storm"),
    96: ("Storm + Hail", "storm"),
    99: ("Severe Storm", "storm"),
}


def weather_condition(code: int) -> str:
    return WMO_MAP.get(int(code), ("Cloudy", "cloudy"))[0]


def weather_category(code: int, is_day: bool = True) -> str:
    cat = WMO_MAP.get(int(code), ("Cloudy", "cloudy"))[1]
    if cat == "clear":
        return "clear_day" if is_day else "clear_night"
    return cat


class WeatherProvider:
    """Polls Open-Meteo on a background thread and maintains the latest WeatherData."""

    def __init__(self, city: str = "", refresh_seconds: float = 300.0) -> None:
        self.configured_city = city.strip()
        self.refresh_seconds = max(60.0, float(refresh_seconds))
        self._lock = threading.Lock()
        self._data = WeatherData()
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._lat: float | None = None
        self._lon: float | None = None
        self._city_name = ""
        self._region = ""

    def get(self) -> WeatherData:
        with self._lock:
            return self._data

    def trigger_refresh(self) -> None:
        self._wake.set()

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="WeatherProvider", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=2.0)

    def fetch_once(self) -> WeatherData:
        try:
            if self._lat is None or self._lon is None:
                self._resolve_location()

            url = "https://api.open-meteo.com/v1/forecast"
            params = {
                "latitude": self._lat,
                "longitude": self._lon,
                "current": (
                    "temperature_2m,apparent_temperature,relative_humidity_2m,"
                    "weather_code,wind_speed_10m,is_day,precipitation_probability,uv_index"
                ),
                "hourly": "temperature_2m,weather_code,precipitation_probability",
                "forecast_hours": 12,
                "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max,uv_index_max",
                "forecast_days": 4,
                "timezone": "auto",
            }
            resp = requests.get(url, params=params, timeout=10)
            resp.raise_for_status()
            payload = resp.json()

            cur = payload.get("current", {})
            code = int(cur.get("weather_code", 0) or 0)
            is_day = bool(cur.get("is_day", 1))

            hourly_list: list[WeatherHourly] = []
            h_obj = payload.get("hourly", {})
            h_times = h_obj.get("time", []) or []
            h_temps = h_obj.get("temperature_2m", []) or []
            h_codes = h_obj.get("weather_code", []) or []
            h_pops = h_obj.get("precipitation_probability", []) or []
            for i in range(min(len(h_times), 12)):
                t_raw = str(h_times[i])
                label = t_raw.split("T", 1)[1][:5] if "T" in t_raw else t_raw[-5:]
                hourly_list.append(
                    WeatherHourly(
                        time_label=label,
                        temp_c=float(h_temps[i]) if i < len(h_temps) and h_temps[i] is not None else 0.0,
                        weather_code=int(h_codes[i]) if i < len(h_codes) and h_codes[i] is not None else 0,
                        precip_prob=int(h_pops[i]) if i < len(h_pops) and h_pops[i] is not None else 0,
                    )
                )

            daily_list: list[WeatherDaily] = []
            d_obj = payload.get("daily", {})
            d_times = d_obj.get("time", []) or []
            d_max = d_obj.get("temperature_2m_max", []) or []
            d_min = d_obj.get("temperature_2m_min", []) or []
            d_codes = d_obj.get("weather_code", []) or []
            d_pops = d_obj.get("precipitation_probability_max", []) or []
            d_uv = d_obj.get("uv_index_max", []) or []
            for i in range(min(len(d_times), 4)):
                try:
                    dt = datetime.strptime(str(d_times[i]), "%Y-%m-%d")
                    day_lbl = "Today" if i == 0 else dt.strftime("%a")
                except ValueError:
                    day_lbl = str(d_times[i])[:3]
                daily_list.append(
                    WeatherDaily(
                        day_label=day_lbl,
                        temp_max_c=float(d_max[i]) if i < len(d_max) and d_max[i] is not None else 0.0,
                        temp_min_c=float(d_min[i]) if i < len(d_min) and d_min[i] is not None else 0.0,
                        weather_code=int(d_codes[i]) if i < len(d_codes) and d_codes[i] is not None else 0,
                        precip_prob=int(d_pops[i]) if i < len(d_pops) and d_pops[i] is not None else 0,
                    )
                )

            cur_uv = cur.get("uv_index")
            if cur_uv is not None:
                uv_val = float(cur_uv)
            else:
                uv_val = float(d_uv[0]) if d_uv and d_uv[0] is not None else 0.0
            cur_pop = cur.get("precipitation_probability")
            if cur_pop is None and hourly_list:
                cur_pop = hourly_list[0].precip_prob

            data = WeatherData(
                city=self._city_name or DEFAULT_CITY,
                region=self._region,
                temp_c=float(cur.get("temperature_2m", 0.0) or 0.0),
                feels_like_c=float(cur.get("apparent_temperature", 0.0) or 0.0),
                humidity_pct=int(cur.get("relative_humidity_2m", 0) or 0),
                wind_kph=float(cur.get("wind_speed_10m", 0.0) or 0.0),
                weather_code=code,
                condition=weather_condition(code),
                is_day=is_day,
                precip_prob=int(cur_pop or 0),
                uv_index=uv_val,
                hourly=hourly_list,
                daily=daily_list,
                updated_at=time.time(),
                status="ok",
            )
            with self._lock:
                self._data = data
            return data
        except Exception as exc:
            log.warning("Weather fetch failed: %s", exc)
            with self._lock:
                self._data.status = f"error: {type(exc).__name__}"
                return self._data

    def _resolve_location(self) -> None:
        if self.configured_city:
            try:
                r = requests.get(
                    "https://geocoding-api.open-meteo.com/v1/search",
                    params={"name": self.configured_city, "count": 1, "language": "en"},
                    timeout=8,
                )
                r.raise_for_status()
                results = r.json().get("results") or []
                if results:
                    top = results[0]
                    self._lat = float(top["latitude"])
                    self._lon = float(top["longitude"])
                    self._city_name = str(top.get("name", self.configured_city))
                    self._region = str(top.get("admin1", top.get("country_code", "")))
                    return
            except Exception as exc:
                log.warning("Geocoding '%s' failed: %s", self.configured_city, exc)

        try:
            r = requests.get(
                "http://ip-api.com/json/?fields=status,city,regionName,countryCode,lat,lon,timezone",
                timeout=6,
            )
            r.raise_for_status()
            j = r.json()
            if j.get("status") == "success":
                self._lat = float(j["lat"])
                self._lon = float(j["lon"])
                self._city_name = str(j.get("city", DEFAULT_CITY))
                self._region = str(j.get("regionName", j.get("countryCode", "")))
                return
        except Exception as exc:
            log.warning("IP geolocation failed: %s", exc)

        self._lat = DEFAULT_LAT
        self._lon = DEFAULT_LON
        self._city_name = self.configured_city or DEFAULT_CITY
        self._region = DEFAULT_REGION

    def _run(self) -> None:
        while not self._stop.is_set():
            self.fetch_once()
            self._wake.wait(timeout=self.refresh_seconds)
            self._wake.clear()
