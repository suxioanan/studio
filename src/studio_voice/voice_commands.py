"""Parse only explicit, single Chinese commands from final local ASR text."""
from datetime import datetime
import re
from subprocess import TimeoutExpired
import unicodedata

import numpy as np

from .engines import AudioDurationError, detect_pcm_regions
from .speaker import VoiceprintError

ROUTE = "/api/voice-command"
MAX_COMMAND_BYTES = 3 * 1024 * 1024
_NUMERIC = "零一二三四五六七八九"
_PLAY = re.compile(r"(?:播放|试听|听)第?([0-9零一二三四五六七八九十百千两]{1,8})段")
_PAUSE = {"暂停配音", "暂停长文配音", "暂停配音队列", "暂停长文配音队列"}
_PROGRESS = {
    "查转录进度", "查询转录进度", "查一下转录进度", "查看转录进度", "查询转录任务进度", "查询最近转录进度",
    "查一下最近的转录任务", "查询最近的转录任务", "查看最近的转录任务", "查询最近转录任务",
    "查询转路进度",  # Exact observed ASR homophone for this read-only command.
}


_CLOCK_GROUPS = {
    "local_date": {"今天几号", "今天是几号", "今天几月几号", "今天是几月几号", "今天什么日期", "今天是什么日期",
                   "查询日期", "查询本地日期", "查询今天的日期", "查询当前日期", "告诉我今天几号"},
    "local_time": {"现在几点", "现在几点了", "现在是几点", "现在是几点了", "几点了", "现在什么时间", "现在是什么时间",
                   "查询时间", "查询本地时间", "查询当前时间", "报时", "告诉我现在几点"},
    "local_weekday": {"今天星期几", "今天是星期几", "今天周几", "今天是周几", "查询星期", "查询今天星期几",
                      "查询今天是星期几", "告诉我今天星期几"},
}
_CLOCK_ACTIONS = {phrase: action for action, phrases in _CLOCK_GROUPS.items() for phrase in phrases}
_CLOCK_SCRIPT = str.maketrans("幾號點時間現週詢訴", "几号点时间现周询诉")
_WEATHER_SCRIPT = str.maketrans("氣麼樣詢預報", "气么样询预报")
_WEATHER = re.compile(
    r"(?:问一下|问|查一下|查询|查|看看)?"
    r"(?P<city>(?:(?!今天|明天)[\u3400-\u9fff]){2,16}?)?"
    r"(?P<day>今天|明天)?(?:的)?天气(?:怎么样|如何|预报)?"
)
_WEATHER_UNSAFE_CITY = re.compile(r"不|别|別|没有|沒有|不是|查|天气|天氣|今天|明天|昨天|后天|後天|现在|目前|周末|告诉我|告訴我")


def match_weather(cleaned):
    match = _WEATHER.fullmatch(cleaned.translate(_WEATHER_SCRIPT))
    if not match:
        return None
    city = match["city"]
    if city and _WEATHER_UNSAFE_CITY.search(city):
        return None
    return {"action": "weather", "city": city, "day": "tomorrow" if match["day"] == "明天" else "today"}


def local_clock_answer(action, now=None):
    if action not in _CLOCK_GROUPS:
        return None
    now = datetime.now().astimezone() if now is None else now
    if action == "local_date":
        return f"今天是{now.year}年{now.month}月{now.day}日。"
    if action == "local_time":
        return f"现在是{now.hour}点整。" if now.minute == 0 else f"现在是{now.hour}点{now.minute:02d}分。"
    return f"今天是星期{'一二三四五六日'[now.weekday()]}。"


def _canonical(value):
    parts = []
    zero_needed = False
    for div, unit in ((1000, "千"), (100, "百"), (10, "十"), (1, "")):
        digit, value = divmod(value, div)
        if digit:
            if zero_needed:
                parts.append("零")
                zero_needed = False
            if not (div == 10 and digit == 1 and not parts):
                parts.append(_NUMERIC[digit])
            parts.append(unit)
        elif parts and value:
            zero_needed = True
    return "".join(parts)


def _number(value):
    if value.isdecimal():
        result = int(value)
        return result if 1 <= result <= 2000 else None
    value = value.replace("两", "二")
    total, last = 0, 0
    for char in value:
        if char in _NUMERIC:
            last = _NUMERIC.index(char)
        elif char in "十百千":
            total += (last or 1) * {"十": 10, "百": 100, "千": 1000}[char]
            last = 0
        else:
            return None
    total += last
    if not 1 <= total <= 2000:
        return None
    clean = _canonical(total)
    if value == clean or clean.startswith("十") and value == "一" + clean:
        return total
    return None


def match_command(text):
    cleaned = "".join(unicodedata.normalize("NFKC", text).split()).strip()
    # Permit ASR punctuation only at the end, not inside a sequence of commands.
    cleaned = cleaned.rstrip("。.!！?？")
    for prefix in ("请帮我", "帮我", "请"):
        if cleaned.startswith(prefix):
            cleaned = cleaned[len(prefix):]
            break
    if cleaned in _PAUSE:
        return {"action": "pause_narration"}
    if cleaned in _PROGRESS:
        return {"action": "transcription_progress"}
    if action := _CLOCK_ACTIONS.get(cleaned.translate(_CLOCK_SCRIPT)):
        return {"action": action}
    match = _PLAY.fullmatch(cleaned)
    if match and (index := _number(match[1])):
        return {"action": "play_segment", "index": index}
    return match_weather(cleaned)


def prepare_command_audio(samples, vad):
    if samples.size < 4000 or not np.all(np.isfinite(samples)):
        raise VoiceprintError(400, "voice_command_too_quiet")
    # Measure short windows, not the entire press: silence before/after a word
    # should not cause an otherwise intelligible recording to be rejected.
    window = 1600  # 100 ms at 16 kHz
    frames = samples[:samples.size // window * window].reshape(-1, window)
    rms = np.sqrt(np.mean(frames**2, axis=1))
    loudest = float(np.max(rms))
    if loudest < .0008 or np.count_nonzero(rms >= max(.00075, loudest * .17)) < 2:
        raise VoiceprintError(400, "voice_command_too_quiet")
    if loudest < .03:
        samples = np.clip(samples * min(24, .03 / loudest), -1, 1)
    if vad is not None:
        regions = detect_pcm_regions(vad, samples)
        if sum(region["end"] - region["start"] for region in regions) >= .16:
            start = max(0, int((regions[0]["start"] - .28) * 16000))
            end = min(samples.size, int((regions[-1]["end"] + .32) * 16000))
            samples = samples[start:end]
        elif loudest < .004:
            # Weak recordings still need evidence of speech after amplification.
            raise VoiceprintError(400, "voice_command_too_quiet")
    return samples


def transcribe(engines, raw):
    try:
        samples = engines.decode(raw, max_seconds=8)
    except AudioDurationError:
        raise VoiceprintError(400, "voice_command_too_long") from None
    except (ValueError, OSError, TimeoutExpired):
        raise VoiceprintError(400, "voice_command_invalid_audio") from None
    samples = prepare_command_audio(samples, getattr(engines, "vad", None))
    text = engines.transcribe_samples(samples, "zh", 0).strip()
    # Bound display and avoid matching a clipped prefix of a long/ambiguous instruction.
    command = match_command(text) if len(text) <= 100 else None
    return {"transcript": text[:100], "command": command}
