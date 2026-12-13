"""
popularity.py — группировка историй и скоринг популярности
==========================================================
Сначала статьи группируются в «истории» (одна новость в разных источниках),
затем считается популярность истории (0–10):
  1. Cross-source  — сколько разных источников освещают историю (0–3)
  2. Wykop.pl      — только если заданы WYKOP_KEY и WYKOP_SECRET (0–3)
  3. Google Trends — неофициальный pytrends, по умолчанию выключен (0–3)
  4. Охват         — 3 и больше статей в истории, тема «держится» (0–1).
     Свежесть не учитывается: выпуск — лучшее за неделю, а не за последний день.

Использование в bot.py:
  from popularity import group_stories, pick_representative, score_story
  for story in group_stories(articles):
      rep = pick_representative(story)
      pop = score_story(rep, story)
"""

import calendar
import logging
import math
import os
import re
import time
from typing import Optional

log = logging.getLogger("b1bot.popularity")

# ─────────────────────────────────────────────
# Ключевые слова заголовка
# ─────────────────────────────────────────────

PL_STOPWORDS = {
    "w", "i", "z", "na", "do", "o", "się", "że", "to", "po",
    "nie", "jak", "jest", "są", "przez", "za", "już", "ale",
    "dla", "jego", "jej", "ich", "co", "czy", "który", "która",
    "przy", "oraz", "ten", "ta", "te", "tego", "tej", "we", "ze",
    # частые слова, которые не говорят о теме и дают ложные совпадения
    "będzie", "może", "został", "została", "zostało", "było", "była",
    "tylko", "roku", "dziś", "ponad", "jeszcze", "wszystko", "mamy",
    "polska", "polski", "polsce", "polskie", "polskich", "nowy", "nowe",
    "nowa", "teraz", "wideo", "relacja", "nasz", "nasza",
}

STEM_LEN = 5  # грубый «стемминг»: podatek/podatku/podatki → "podat"


def _keywords(title: str) -> set[str]:
    """Значимые слова заголовка, обрезанные до STEM_LEN (польская флексия)."""
    words = re.findall(r"\b\w{4,}\b", title.lower())
    return {w[:STEM_LEN] for w in words if w not in PL_STOPWORDS}


# ─────────────────────────────────────────────
# 1. Группировка историй
#    Сходство статей — косинус TF-IDF по основам слов заголовка и текста
#    (основы заголовка весят вдвое). IDF считается по всем статьям выпуска,
#    поэтому частые имена (Trump, Tusk, Zełenski) почти ничего не весят,
#    а редкие детали события (Sarmat, Flixbus, Czarzasty) весят много.
#    Статья входит в историю, если её среднее сходство со ВСЕМИ статьями
#    истории ≥ STORY_SIMILARITY; иначе начинает новую историю.
#    Порог подобран на живых лентах (декабрь 2026, 165 статей): при 0.30
#    ложных склеек нет, при 0.25 склеились два разных ДТП автобусов.
#    Ошибка в сторону дробления безопаснее: тексты статей истории идут
#    в B1-промпт вместе, а дробные части одной темы убирает редактор.
# ─────────────────────────────────────────────

STORY_SIMILARITY = 0.30
TITLE_WEIGHT = 2.0


def _stems(text: str) -> set[str]:
    words = re.findall(r"\b\w{4,}\b", (text or "").lower())
    return {w[:STEM_LEN] for w in words if w not in PL_STOPWORDS}


def _vectors(articles: list[dict]) -> list[dict[str, float]]:
    docs = []
    for a in articles:
        title = _stems(a.get("title", ""))
        docs.append((title, title | _stems(a.get("body", ""))))
    df: dict[str, int] = {}
    for _, words in docs:
        for w in words:
            df[w] = df.get(w, 0) + 1
    n = len(docs)
    vectors = []
    for title, words in docs:
        v = {w: math.log(1 + n / df[w]) * (TITLE_WEIGHT if w in title else 1.0) for w in words}
        norm = math.sqrt(sum(x * x for x in v.values())) or 1.0
        vectors.append({w: x / norm for w, x in v.items()})
    return vectors


def _cosine(a: dict[str, float], b: dict[str, float]) -> float:
    if len(a) > len(b):
        a, b = b, a
    return sum(x * b.get(w, 0.0) for w, x in a.items())


def group_stories(articles: list[dict]) -> list[list[dict]]:
    vectors = _vectors(articles)
    stories: list[list[int]] = []
    for i, v in enumerate(vectors):
        best, best_sim = None, STORY_SIMILARITY
        for story in stories:
            sim = sum(_cosine(v, vectors[j]) for j in story) / len(story)
            if sim >= best_sim:
                best, best_sim = story, sim
        if best is None:
            stories.append([i])
        else:
            best.append(i)
    return [[articles[j] for j in story] for story in stories]


def _pub_ts(article: dict) -> float:
    published = article.get("published_parsed")
    if not published:
        return 0.0
    try:
        return float(calendar.timegm(published))
    except Exception:
        return 0.0


def pick_representative(story: list[dict]) -> dict:
    """Одна статья на историю: самый длинный текст (больше фактов), затем самая свежая."""
    return max(story, key=lambda a: (len(a.get("body", "")), _pub_ts(a)))


def cross_source_score(story: list[dict]) -> int:
    """Сколько ДРУГИХ источников освещают историю. 0–3."""
    return min(3, len({a["source"] for a in story}) - 1)


# ─────────────────────────────────────────────
# 2. Wykop.pl API v3
#    API v3 требует ключ приложения: POST /auth {key, secret} → токен.
#    Без WYKOP_KEY / WYKOP_SECRET сигнал выключен (0 баллов, без запросов).
#    ВНИМАНИЕ: эндпоинты и поля ответа не проверены на живом API.
#    Документация: https://doc.wykop.pl/
# ─────────────────────────────────────────────

WYKOP_API = "https://wykop.pl/api/v3"
WYKOP_CACHE_TTL = 30 * 60  # 30 минут

_wykop_hot_cache: Optional[list] = None
_wykop_cache_ts: float = 0
_wykop_disabled_logged = False


def wykop_enabled() -> bool:
    return bool(os.environ.get("WYKOP_KEY") and os.environ.get("WYKOP_SECRET"))


def _get_wykop_hot() -> list[dict]:
    """Горячие ссылки Wykop (кешируется 30 мин). Пустой список при любой ошибке."""
    global _wykop_hot_cache, _wykop_cache_ts

    now = time.time()
    if _wykop_hot_cache is not None and (now - _wykop_cache_ts) < WYKOP_CACHE_TTL:
        return _wykop_hot_cache

    items: list[dict] = []
    try:
        import httpx
        auth = httpx.post(
            f"{WYKOP_API}/auth",
            json={"data": {"key": os.environ["WYKOP_KEY"],
                           "secret": os.environ["WYKOP_SECRET"]}},
            timeout=10,
        )
        auth.raise_for_status()
        token = auth.json()["data"]["token"]
        resp = httpx.get(
            f"{WYKOP_API}/hits/links",
            headers={"Accept": "application/json", "Authorization": f"Bearer {token}"},
            timeout=10,
        )
        resp.raise_for_status()
        items = resp.json().get("data", []) or []
        log.info(f"[Wykop] Загружено {len(items)} горячих ссылок")
    except Exception as e:
        log.warning(f"[Wykop] Ошибка, сигнал пропущен: {e}")

    # Кешируем и пустой результат, чтобы не повторять неудачный запрос на каждую статью
    _wykop_hot_cache = items
    _wykop_cache_ts = now
    return items


def _norm_url(url: str) -> str:
    url = re.sub(r"^https?://(www\.)?", "", url.strip().lower())
    return url.split("?")[0].split("#")[0].rstrip("/")


def wykop_score(story: list[dict]) -> int:
    """3 — ссылка из истории в хотах с >50 голосами, 1 — найдена/похожий заголовок, 0 — нет."""
    global _wykop_disabled_logged
    if not wykop_enabled():
        if not _wykop_disabled_logged:
            log.info("[Wykop] WYKOP_KEY/WYKOP_SECRET не заданы — сигнал выключен")
            _wykop_disabled_logged = True
        return 0

    hot = _get_wykop_hot()
    if not hot:
        return 0

    story_urls = {_norm_url(a["url"]) for a in story}
    for item in hot:
        source_url = item.get("source", {}).get("url") or item.get("source_url") or ""
        if source_url and _norm_url(source_url) in story_urls:
            votes = (item.get("votes") or {}).get("up", 0) or 0
            return 3 if votes > 50 else 1

    story_kw = set().union(*(_keywords(a["title"]) for a in story))
    for item in hot:
        if len(story_kw & _keywords(item.get("title", ""))) >= 3:
            return 1
    return 0


# ─────────────────────────────────────────────
# 3. Google Trends (pytrends) — по умолчанию выключен
# ─────────────────────────────────────────────

_trends_cache: dict[str, tuple[int, float]] = {}
TRENDS_CACHE_TTL = 60 * 60  # 1 час


def _extract_query(title: str) -> str:
    kw = re.findall(r"\b\w{4,}\b", title.lower())
    kw = [w for w in kw if w not in PL_STOPWORDS]
    kw.sort(key=len, reverse=True)
    return " ".join(kw[:3])


def trends_score(article: dict) -> int:
    """Google Trends (Польша, 4 часа). 0, 1 или 3; 0 при любой ошибке."""
    query = _extract_query(article["title"])
    if not query:
        return 0

    now = time.time()
    if query in _trends_cache:
        cached_val, cached_ts = _trends_cache[query]
        if (now - cached_ts) < TRENDS_CACHE_TTL:
            return cached_val

    try:
        from pytrends.request import TrendReq

        pytrends = TrendReq(hl="pl-PL", tz=120, timeout=(5, 15))
        pytrends.build_payload(kw_list=[query], geo="PL", timeframe="now 4-H")
        df = pytrends.interest_over_time()

        if df.empty:
            result = 0
        else:
            max_val = int(df[query].max())
            result = 3 if max_val >= 70 else (1 if max_val >= 40 else 0)

        _trends_cache[query] = (result, now)
        time.sleep(1.5)
        return result
    except Exception as e:
        log.warning(f"[Trends] Ошибка для '{query}': {e}")
        _trends_cache[query] = (0, now)
        return 0


# ─────────────────────────────────────────────
# 4. Охват: сколько статей набрала история за неделю
# ─────────────────────────────────────────────

COVERAGE_MIN_ARTICLES = 3


def coverage_score(story: list[dict]) -> int:
    return 1 if len(story) >= COVERAGE_MIN_ARTICLES else 0


# ─────────────────────────────────────────────
# Итоговый скор истории
# ─────────────────────────────────────────────

def score_story(
    representative: dict,
    story: list[dict],
    use_wykop: bool = True,
    use_trends: bool = False,
) -> dict:
    """Популярность истории 0–10."""
    s_cross  = cross_source_score(story)
    s_wykop  = wykop_score(story) if use_wykop else 0
    s_trends = trends_score(representative) if use_trends else 0
    s_cover  = coverage_score(story)

    total = s_cross + s_wykop + s_trends + s_cover
    log.info(
        f"Pop {total}/10 | cross={s_cross} wykop={s_wykop} trends={s_trends} "
        f"cover={s_cover} | {len(story)} шт. | {representative['title'][:50]}"
    )
    return {
        "total":        total,
        "cross_source": s_cross,
        "wykop":        s_wykop,
        "trends":       s_trends,
        "coverage":     s_cover,
    }
