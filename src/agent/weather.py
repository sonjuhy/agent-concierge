"""날씨·미세먼지 (Open-Meteo, 키 없이 쓰는 공개 API). 아침 브리핑에 싣고, 단순한 날씨 질문에는 바로 답한다. AI 호출 없음.

AGENT_WEATHER_PLACE 에 지역 이름(예: 서울)을 적으면 켜진다. 좌표는 처음 한 번만 찾는다.
"""

from __future__ import annotations

import json
import logging
import re
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import timedelta

log = logging.getLogger(__name__)

GEOCODE = "https://geocoding-api.open-meteo.com/v1/search"
FORECAST = "https://api.open-meteo.com/v1/forecast"
AIR = "https://air-quality-api.open-meteo.com/v1/air-quality"
RAIN_ALERT = 50  # 강수확률이 이 이상이면 우산 안내
# 한국 환경부 등급 기준 (㎍/㎥): 좋음 / 보통 / 나쁨 / 매우 나쁨
PM10_GRADES = ((30, "좋음"), (80, "보통"), (150, "나쁨"))
PM25_GRADES = ((15, "좋음"), (35, "보통"), (75, "나쁨"))
# WMO 날씨 코드 → (이모지, 설명)
CODES = {0: ("☀️", "맑음"), 1: ("🌤️", "대체로 맑음"), 2: ("⛅", "구름 조금"), 3: ("☁️", "흐림"), 45: ("🌫️", "안개"),
         48: ("🌫️", "안개"), 51: ("🌦️", "이슬비"), 53: ("🌦️", "이슬비"), 55: ("🌦️", "이슬비"), 61: ("🌧️", "비"),
         63: ("🌧️", "비"), 65: ("🌧️", "강한 비"), 66: ("🌧️", "어는 비"), 67: ("🌧️", "어는 비"), 71: ("🌨️", "눈"),
         73: ("🌨️", "눈"), 75: ("🌨️", "많은 눈"), 77: ("🌨️", "싸락눈"), 80: ("🌦️", "소나기"), 81: ("🌦️", "소나기"),
         82: ("⛈️", "강한 소나기"), 85: ("🌨️", "눈 소나기"), 86: ("🌨️", "눈 소나기"), 95: ("⛈️", "뇌우"),
         96: ("⛈️", "뇌우·우박"), 99: ("⛈️", "뇌우·우박")}

_places: dict[str, tuple[float, float, str]] = {}


@dataclass(frozen=True)
class Weather:
    place: str
    code: int
    t_min: float
    t_max: float
    rain: int | None  # 강수확률 최댓값(%)
    pm10: float | None  # 오늘 중 가장 높은 값
    pm25: float | None


def _get(url: str, timeout: float = 10, **params) -> dict:
    with urllib.request.urlopen(f"{url}?{urllib.parse.urlencode(params)}", timeout=timeout) as resp:
        return json.load(resp)


def grade(value: float | None, grades) -> str:
    if value is None:
        return ""
    return next((name for limit, name in grades if value <= limit), "매우 나쁨")


SUFFIXES = ("시", "광역시", "특별시", "군", "구")


def locate(place: str) -> tuple[float, float, str]:
    """지역 이름 → 좌표. 한글 이름 그대로 찾으면 같은 이름의 작은 마을이 먼저 나오므로("수원" → 다른 지방의 마을),
    행정구역 접미사를 붙인 이름도 함께 찾아 인구가 가장 많은 곳을 고른다."""
    if place not in _places:
        names = [place] if place.endswith(SUFFIXES) or place.isascii() else [place, *(place + x for x in SUFFIXES)]

        def search(name: str) -> list[dict]:
            try:
                return _get(GEOCODE, name=name, count=5, language="ko", countryCode="KR").get("results") or []
            except Exception as e:
                log.warning("geocode failed (%s): %s", name, e)
                return []

        with ThreadPoolExecutor(len(names)) as pool:
            hits = [h for found in pool.map(search, names) for h in found]
        hits = [h for h in hits if h.get("population")]  # 인구 정보가 없는 곳은 같은 이름의 작은 마을·산이다
        if not hits:
            raise ValueError(f"지역을 찾지 못했습니다 (시·군 이름으로 적어 주세요): {place}")
        best = max(hits, key=lambda h: h["population"])
        _places[place] = (best["latitude"], best["longitude"], place)  # 표시는 사용자가 적은 이름으로
    return _places[place]


MAX_DAY = 4  # 대기질 예보가 닿는 범위 (오늘 포함 5일)


def fetch(place: str, day: int = 0, timeout: float = 10) -> Weather:
    """day: 0=오늘, 1=내일 …"""
    lat, lon, name = locate(place)
    daily = _get(FORECAST, timeout, latitude=lat, longitude=lon, timezone="Asia/Seoul", forecast_days=day + 1,
                 daily="weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max")["daily"]
    try:
        air = _get(AIR, timeout, latitude=lat, longitude=lon, timezone="Asia/Seoul", forecast_days=day + 1,
                   hourly="pm10,pm2_5")["hourly"]
        peak = lambda key: max((v for v in (air.get(key) or [])[day * 24:(day + 1) * 24] if v is not None),  # noqa: E731
                               default=None)
        pm10, pm25 = peak("pm10"), peak("pm2_5")
    except Exception as e:  # 대기질만 실패해도 날씨는 보여 준다
        log.warning("air quality failed: %s", e)
        pm10 = pm25 = None
    rain = (daily.get("precipitation_probability_max") or [None] * (day + 1))[day]
    return Weather(name, int(daily["weather_code"][day]), daily["temperature_2m_min"][day],
                   daily["temperature_2m_max"][day], int(rain) if rain is not None else None, pm10, pm25)


def format_weather(w: Weather, when: str = "") -> str:
    icon, label = CODES.get(w.code, ("🌡️", "날씨"))
    line = f"{icon} {label} · {w.t_min:.0f}° / {w.t_max:.0f}°"
    if w.rain is not None:
        line += f" · 강수확률 {w.rain}%"
    notes = []
    if w.rain is not None and w.rain >= RAIN_ALERT:
        notes.append("☔ 우산 챙기세요")
    dust = [f"{name} {grade(v, g)}({v:.0f})" for name, v, g in
            (("미세먼지", w.pm10, PM10_GRADES), ("초미세먼지", w.pm25, PM25_GRADES)) if v is not None]
    if dust:
        line += "\n" + " · ".join(dust)
    if any(grade(v, g) in ("나쁨", "매우 나쁨") for v, g in ((w.pm10, PM10_GRADES), (w.pm25, PM25_GRADES))):
        notes.append("😷 마스크 챙기세요")
    return f"### {when + ' ' if when else ''}날씨 ({w.place})\n{line}" + ("\n" + " · ".join(notes) if notes else "")


def section(place: str) -> str | None:
    """브리핑용. 꺼져 있거나 실패하면 None (브리핑은 계속된다)."""
    if not place:
        return None
    try:
        return format_weather(fetch(place))
    except Exception as e:
        log.warning("weather failed: %s", e)
        return None


# ---- 대화에서 바로 답하기 ("내일 창원 날씨 알려줘") — AI·웹 검색 없이 1~2초 ----
ANSWER_TIMEOUT = 4
ASK_RE = re.compile(r"날씨|미세\s*먼지|기온")
DAYS = (("오늘", 0), ("지금", 0), ("내일", 1), ("모레", 2), ("글피", 3))
# 이런 말이 섞이면 단순한 날씨 질문이 아니다 (설정·예약·지난 날씨·기간·비교 등) → 평소 경로로
NOT_SIMPLE_RE = re.compile(
    r"지역|브리핑|설정|매일|매주|마다|\d\s*시|\d:\d|기억|일정|어제|그제|지난|작년|이번\s*주|다음\s*주|주말|주간"
    r"|\d+\s*[월일]|[월화수목금토일]요일|비교|왜|때문|옷|입|추천|해외|여행|랑|이랑|하고|,")
FILLER_RE = re.compile(
    r"날씨|미세\s*먼지|기온|오늘|지금|내일|모레|글피|알려\s*줘|알려\s*주세요|알려\s*줄래|어때요?|어떄|어떤가요?|어떨까요?"
    r"|보여\s*줘|말해\s*줘|확인해\s*줘|궁금해요?|뭐야|어떻게\s*돼|좀|요즘|현재|예보|[?!.~]")


def parse_ask(text: str) -> tuple[str, int] | None:
    """단순한 날씨 질문이면 (지역 이름 또는 빈 문자열, 며칠 뒤). 아니면 None."""
    text = " ".join(text.split())
    if len(text) > 30 or not ASK_RE.search(text) or NOT_SIMPLE_RE.search(text):
        return None
    day = max((n for word, n in DAYS if word in text), default=0)
    rest = FILLER_RE.sub(" ", text).split()
    if len(rest) > 1 or (rest and len(rest[0]) > 10):
        return None
    return (rest[0] if rest else ""), day


def answer(text: str, default_place: str, today) -> str | None:
    """날씨 질문에 대한 답. 단순한 질문이 아니거나 지역을 못 찾거나 실패하면 None (평소 경로가 답한다)."""
    ask = parse_ask(text)
    if ask is None:
        return None
    place, day = ask
    names = [place, re.sub(r"(의|에|은|는|에서)$", "", place)] if place else [default_place]
    for name in dict.fromkeys(n for n in names if n):
        try:
            w = fetch(name, day, timeout=ANSWER_TIMEOUT)  # 날씨 서버가 느리면 오래 붙잡지 않고 평소 경로로
        except ValueError:  # 모르는 지역 → 다음 후보
            continue
        except Exception as e:
            log.warning("weather answer failed: %s", e)
            return None
        d = today + timedelta(days=day)
        label = next(word for word, n in DAYS if n == day)
        return format_weather(w, f"{label} {d:%m/%d}({'월화수목금토일'[d.weekday()]})")
    return None
