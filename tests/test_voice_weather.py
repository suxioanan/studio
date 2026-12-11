from datetime import datetime, timedelta, timezone
import os
import unittest
from unittest.mock import AsyncMock, patch

import httpx

from studio_voice.voice_commands import match_command
from studio_voice import voice_weather as weather


class WeatherTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        weather._CACHE.clear()
        self.addCleanup(weather._CACHE.clear)
        env = patch.dict(os.environ, {"STUDIO_WEATHER_OPEN_METEO_KEY": ""})
        env.start()
        self.addCleanup(env.stop)

    def test_strict_mandarin_commands(self):
        for phrase, city, day in (
            ("今天天气怎么样？", None, "today"),
            ("北京的天气", "北京", "today"),
            ("查一下广州市明天的天气！", "广州市", "tomorrow"),
            ("上海明天天氣如何", "上海", "tomorrow"),
        ):
            self.assertEqual(match_command(phrase), {"action": "weather", "city": city, "day": day})
        for phrase in ("不要查询今天天气", "别查北京天气", "北京天气，再播放第二段", "我想删除系统数据", "查一下今天天气和明天天气"):
            self.assertIsNone(match_command(phrase), phrase)

    async def test_opt_in_and_city_required(self):
        with patch.object(weather, "_get", new_callable=AsyncMock) as request:
            answer, source = await weather.lookup_weather({"city": None, "day": "today"}, demo=True)
            self.assertIn("默认城市", answer)
            self.assertIsNone(source)
            answer, source = await weather.lookup_weather({"city": "北京", "day": "today"})
            self.assertIn("尚未启用", answer)
            request.assert_not_awaited()
            self.assertIsNone(source)

    async def test_lookup_coordinates_and_query_cache(self):
        today = datetime.now(timezone.utc).date()
        forecast = {"timezone": "UTC", "daily": {
            "time": [today.isoformat(), (today + timedelta(days=1)).isoformat()],
            "weather_code": [0, 61], "temperature_2m_min": [-1, 3], "temperature_2m_max": [7, 8],
            "precipitation_probability_max": [0, 75],
        }}
        routes = []
        def respond(request):
            routes.append(request.url)
            if request.url.path == "/v1/search":
                self.assertEqual(request.url.host, "geocoding-api.open-meteo.com")
                self.assertEqual(request.url.params["name"], "北京")
                return httpx.Response(200, json={"results": [
                    {"name": "北京市", "latitude": 39.905, "longitude": 116.405, "feature_code": "PPLC"},
                    {"name": "北京市", "latitude": 39.85, "longitude": 116, "feature_code": "ADM1"},
                    {"name": "北京东站", "latitude": 1, "longitude": 2, "feature_code": "PPL"},
                ]})
            self.assertEqual(request.url.host, "api.open-meteo.com")
            self.assertEqual(request.url.params["timezone"], "auto")
            self.assertNotIn("name", request.url.params)
            self.assertNotIn("apikey", request.url.params)
            return httpx.Response(200, json=forecast)

        original_client = httpx.AsyncClient
        with patch.object(weather.httpx, "AsyncClient", side_effect=lambda **kwargs: original_client(
                transport=httpx.MockTransport(respond), **kwargs)):
            command = {"city": "北京市", "day": "tomorrow"}
            answer, source = await weather.lookup_weather(command, demo=True, default_city="上海")
            self.assertEqual(source, "open_meteo")
            self.assertIn("小雨，最低3度，最高8度，最高降水概率百分之75", answer)
            self.assertEqual(await weather.lookup_weather(command, demo=True), (answer, source))
            self.assertEqual(len(routes), 2)
            today_answer, _ = await weather.lookup_weather({"city": "北京", "day": "today"}, demo=True)
            self.assertIn("最低零下1度", today_answer)

    async def test_ambiguous_disabled_network_and_timed_out(self):
        rows = [{"name": "北京", "latitude": i, "longitude": i, "feature_code": "PPL"} for i in (2, 5)]
        with patch.object(weather, "_get", new_callable=AsyncMock, return_value={"results":rows}) as request:
            answer, source = await weather.lookup_weather({"city": None}, demo=True, default_city="北京")
            self.assertIn("同名城市", answer)
            self.assertIsNone(source)
            self.assertEqual(request.await_count, 1)
        with patch.object(weather, "_get", new_callable=AsyncMock, side_effect=TimeoutError):
            answer, source = await weather.lookup_weather({"city":"北京"}, demo=True)
            self.assertIn("暂时无法", answer)
            self.assertIsNone(source)

    async def test_commercial_credential_uses_commercial_hosts(self):
        with patch.dict(os.environ, {"STUDIO_WEATHER_OPEN_METEO_KEY":"test-key"}), \
                patch.object(weather, "_get", new_callable=AsyncMock, return_value={"results":[]}) as get:
            await weather.lookup_weather({"city":"北京"})
            _, url, params = get.await_args.args
            self.assertEqual(url, "https://customer-geocoding-api.open-meteo.com/v1/search")
            self.assertEqual(params["apikey"], "test-key")
