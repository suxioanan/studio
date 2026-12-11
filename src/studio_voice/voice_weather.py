"""Public city forecast only. Never forwards audio, the full transcript or an API URL."""
import asyncio
from collections import OrderedDict
from datetime import date, datetime, timedelta
import json
from math import isfinite
import os
import re
from time import monotonic
import unicodedata
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import httpx

_CITY_CHARS = re.compile(r"[\u3400-\u9fffA-Za-zÀ-ÖØ-öø-ÿ -]{2,32}")
_CONDITIONS = {
    0: "晴", 1: "大致晴朗", 2: "局部多云", 3: "阴", 45: "有雾", 48: "有雾",
    51: "毛毛雨", 53: "毛毛雨", 55: "毛毛雨", 56: "冻毛毛雨", 57: "冻毛毛雨",
    61: "小雨", 63: "中雨", 65: "大雨", 66: "冻雨", 67: "冻雨",
    71: "小雪", 73: "中雪", 75: "大雪", 77: "有雪粒", 80: "小阵雨", 81: "阵雨",
    82: "强阵雨", 85: "阵雪", 86: "强阵雪", 95: "雷雨", 96: "雷雨伴冰雹", 99: "雷雨伴冰雹",
}
_CACHE = OrderedDict()
_SOURCE = "open_meteo"


class WeatherUnavailable(Exception):
    pass


def normalize_city(value):
    if not isinstance(value, str) or len(value) > 96:
        return None
    city = " ".join(unicodedata.normalize("NFKC", value).strip().split())
    return city if _CITY_CHARS.fullmatch(city) and any(char.isalpha() for char in city) else None


def _city_key(value):
    return re.sub(r"市$", "", (normalize_city(value) or "").casefold())


# Common alternate names produced by Mandarin recognition. Match these to one city,
# never use an ambiguous name as an arbitrary country or coordinates.
_CITY_ALIASES = {"漢城": "首尔", "汉城": "首尔", "首爾": "首尔", "廣州": "广州",
                 "臺北": "台北", "臺中": "台中", "高雄市": "高雄"}


async def _get(client, url, params):
    async with client.stream("GET", url, params=params) as response:
        response.raise_for_status()
        raw = bytearray()
        async for chunk in response.aiter_bytes(chunk_size=16384):
            raw.extend(chunk)
            if len(raw) > 128 * 1024:
                raise WeatherUnavailable()
    output = json.loads(raw)
    if not isinstance(output, dict) or output.get("error"):
        raise WeatherUnavailable()
    return output


def _select_city(rows, city):
    key = _city_key(city)
    # Use exact matches instead of the provider's fuzzy ordering. Prefer a populated
    # city over its same-named administrative area; do not guess between cities.
    cities = {}
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or not isinstance(row.get("feature_code"), str):
            continue
        if not row["feature_code"].startswith("PPL") or row["feature_code"] in {"PPLX", "PPLQ", "PPLH"}:
            continue
        if key != _city_key(row.get("name")):
            continue
        lat, lon = row.get("latitude"), row.get("longitude")
        if (type(lat) not in (float, int) or type(lon) not in (float, int)
                or not (-90 <= lat <= 90 and -180 <= lon <= 180)):
            continue
        cities[(round(lat, 2), round(lon, 2))] = normalize_city(row["name"])
    if len(cities) != 1:
        return None, "没找到这个城市。请检查城市名，或用天气设置中的默认城市。" if not cities else "有多个同名城市，暂不自动猜测。请换一个明确的城市名。"
    ((lat, lon), name), = cities.items()
    return (lat, lon, name), None


def _degrees(value):
    rounded = round(value)
    return f"零下{-rounded}度" if rounded < 0 else f"{rounded}度"


def _forecast(payload, index, name):
    daily = payload["daily"]
    day = date.fromisoformat(daily["time"][index])
    code = daily["weather_code"][index]
    low, high = daily["temperature_2m_min"][index], daily["temperature_2m_max"][index]
    if (type(low) not in (float, int) or type(high) not in (float, int)
            or not all(isfinite(value) and -120 < value < 80 for value in (low, high)) or high < low):
        raise WeatherUnavailable()
    conditions = _CONDITIONS.get(code, "") if type(code) is int else ""
    label = "今天" if index == 0 else "明天"
    text = f"{name}{label}（{day.month}月{day.day}日）"
    if conditions:
        text += f"{conditions}，"
    else:
        text += "的天气预报："
    text += f"最低{_degrees(low)}，最高{_degrees(high)}"
    chances = daily.get("precipitation_probability_max")
    if isinstance(chances, list) and len(chances) > index:
        chance = chances[index]
        if type(chance) is int and 0 <= chance <= 100:
            text += f"，最高降水概率百分之{chance}"
    return text + "。", day


async def lookup_weather(command, *, default_city=None, demo=False):
    city = normalize_city(command.get("city") or default_city)
    if not city:
        return "请说出要查的城市，例如「北京今天天气怎么样」，或在天气设置填写默认城市。", None
    api_key = os.environ.get("STUDIO_WEATHER_OPEN_METEO_KEY", "").strip()
    if not api_key and not demo:
        return "天气数据源尚未启用。个人非商用可在天气设置启用试用，商用需配置数据源密钥。", None
    city = _CITY_ALIASES.get(city, city)
    # Administrative suffixes aren't part of many localized city names.
    search = re.sub(r"市$", "", city)
    index = 1 if command.get("day") == "tomorrow" else 0
    cache_key = (bool(api_key), search.casefold(), index)
    cached = _CACHE.get(cache_key)
    if cached and cached[0] > monotonic() and cached[2] == datetime.now(cached[3]).date() + timedelta(days=index):
        _CACHE.move_to_end(cache_key)
        return cached[1], _SOURCE
    geo_host = "customer-geocoding-api" if api_key else "geocoding-api"
    api_host = "customer-api" if api_key else "api"
    auth = {"apikey": api_key} if api_key else {}
    try:
        async with asyncio.timeout(6):
            async with httpx.AsyncClient(timeout=4.0, follow_redirects=False) as client:
                data = await _get(client, f"https://{geo_host}.open-meteo.com/v1/search",
                                  {"name": search, "count": 10, "language": "zh", **auth})
                loc, problem = _select_city(data.get("results"), search)
                if problem:
                    return problem, None
                lat, lon, name = loc
                forecast = await _get(client, f"https://{api_host}.open-meteo.com/v1/forecast", {
                    "latitude": lat, "longitude": lon, "timezone": "auto",
                    "temperature_unit": "celsius", "forecast_days": 2,
                    "daily": "weather_code,temperature_2m_min,temperature_2m_max,precipitation_probability_max",
                    **auth,
                })
                answer, day = _forecast(forecast, index, name)
                tz = ZoneInfo(forecast["timezone"])
                if day != datetime.now(tz).date() + timedelta(days=index):
                    raise WeatherUnavailable()
    except (WeatherUnavailable, TimeoutError, httpx.HTTPError, ValueError, KeyError, TypeError, IndexError, ZoneInfoNotFoundError):
        return "暂时无法获取天气预报，请检查网络或稍后再试。", None
    _CACHE[cache_key] = (monotonic() + 300, answer, day, tz)
    _CACHE.move_to_end(cache_key)
    if len(_CACHE) > 128:
        _CACHE.popitem(last=False)
    return answer, _SOURCE
