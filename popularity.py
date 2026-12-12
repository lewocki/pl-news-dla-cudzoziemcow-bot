"""
popularity.py — модуль скоринга популярности новостей
======================================================
Три сигнала:
  1. Cross-source  — сколько разных RSS-источников освещают ту же тему
  2. Wykop.pl      — польский Reddit, бесплатное API v3
  3. Google Trends — неофициальный pytrends

Установка:
  pip install pytrends thefuzz

Использование в bot.py:
  from popularity import score_article
  article["score"] = score_article(article, all_articles)
  # Публикуем только с score >= 5
"""

import time
import logging
import re
from typing import Optional

log = logging.getLogger("b1bot.popularity")

# ─────────────────────────────────────────────
# 1. Cross-source scoring
#    Если одна и та же история появляется в 2+ источниках — она важная.
#    Сравниваем ключевые слова заголовков (без стоп-слов).
# ─────────────────────────────────────────────

PL_STOPWORDS = {
    "w", "i", "z", "na", "do", "o", "się", "że", "to", "po",
    "nie", "jak", "jest", "są", "przez", "za", "już", "ale",
    "dla", "jego", "jej", "ich", "co", "czy", "który", "która",
    "przy", "oraz", "ten", "ta", "te", "tego", "tej", "we", "ze"
}

def _keywords(title: str) -> set[str]:
    """Извлекает ключевые слова из заголовка."""
    words = re.findall(r'\b\w{4,}\b', title.lower())
    return {w for w in words if w not in PL_STOPWORDS}


def cross_source_score(article: dict, all_articles: list[dict]) -> int:
    """
    Считает, сколько других источников освещают похожую тему.
    Возвращает 0-3.
    """
    my_kw = _keywords(article["title"])
    if not my_kw:
        return 0

    matching_sources = set()
    for other in all_articles:
        if other["url"] == article["url"]:
            continue
        if other["source"] == article["source"]:
            continue
        other_kw = _keywords(other["title"])
        overlap = len(my_kw & other_kw)
        # Минимум 2 общих значимых слова = та же история
        if overlap >= 2:
            matching_sources.add(other["source"])

    count = len(matching_sources)
    if count >= 3:
        return 3
    return count  # 0, 1, 2 или 3

# ─────────────────────────────────────────────
# 2. Wykop.pl API v3
#    Wykop — польский аналог Reddit.
#    Проверяем, есть ли ссылка на статью в топе хотов (горячих ссылок).
#    Документация: https://www.wykop.pl/dla-programistow/apiv3
# ─────────────────────────────────────────────

_wykop_hot_cache: Optional[list] = None
_wykop_cache_ts: float = 0
WYKOP_CACHE_TTL = 30 * 60  # 30 минут


def _get_wykop_hot() -> list[dict]:
    """Возвращает список горячих ссылок с Wykop (кешируется 30 мин)."""
    global _wykop_hot_cache, _wykop_cache_ts

    now = time.time()
    if _wykop_hot_cache and (now - _wykop_cache_ts) < WYKOP_CACHE_TTL:
        return _wykop_hot_cache

    try:
        import httpx
        # Публичный эндпоинт, без авторизации
        resp = httpx.get(
            "https://wykop.pl/api/v3/links/hot",
            params={"type": "hour", "limit": 50},
            headers={"Accept": "application/json"},
            timeout=10,
        )
        data = resp.json()
        items = data.get("data", [])
        _wykop_hot_cache = items
        _wykop_cache_ts = now
        log.info(f"[Wykop] Загружено {len(items)} горячих ссылок")
        return items
    except Exception as e:
        log.warning(f"[Wykop] Ошибка: {e}")
        return []


def wykop_score(article: dict) -> int:
    """
    Проверяет, есть ли URL статьи на Wykop.
    Возвращает 0, 1 или 3.
    """
    hot = _get_wykop_hot()
    if not hot:
        return 0

    article_url = article["url"].rstrip("/")

    # Точное совпадение по URL
    for item in hot:
        source_url = (item.get("source_url") or "").rstrip("/")
        if source_url and source_url in article_url:
            votes = item.get("votes", {}).get("count", 0)
            log.info(f"[Wykop] Найдено: '{article['title'][:40]}' ({votes} голосов)")
            return 3 if votes > 50 else 1

    # Мягкое совпадение по ключевым словам заголовка
    my_kw = _keywords(article["title"])
    for item in hot:
        item_title = item.get("title", "")
        item_kw = _keywords(item_title)
        if len(my_kw & item_kw) >= 3:
            return 1

    return 0

# ─────────────────────────────────────────────
# 3. Google Trends (pytrends)
#    Проверяем, растёт ли интерес к теме в Польше прямо сейчас.
#    ВНИМАНИЕ: неофициальный API, иногда блокирует — используем с осторожностью.
# ─────────────────────────────────────────────

_trends_cache: dict[str, tuple[int, float]] = {}
TRENDS_CACHE_TTL = 60 * 60  # 1 час


def _extract_query(title: str) -> str:
    """Берёт 2-3 ключевых слова из заголовка для запроса в Trends."""
    kw = list(_keywords(title))
    # Берём самые длинные слова — они более специфичны
    kw.sort(key=len, reverse=True)
    return " ".join(kw[:3])


def trends_score(article: dict) -> int:
    """
    Проверяет Google Trends для ключевых слов статьи (Польша, последние 4 часа).
    Возвращает 0, 1 или 3.
    Возвращает 0 при любой ошибке — не блокирует пайплайн.
    """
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
        pytrends.build_payload(
            kw_list=[query],
            geo="PL",
            timeframe="now 4-H",  # последние 4 часа
        )
        df = pytrends.interest_over_time()

        if df.empty:
            result = 0
        else:
            max_val = int(df[query].max())
            log.info(f"[Trends] '{query}' → {max_val}")
            if max_val >= 70:
                result = 3
            elif max_val >= 40:
                result = 1
            else:
                result = 0

        _trends_cache[query] = (result, now)
        time.sleep(1.5)  # уважаем rate limit Google
        return result

    except Exception as e:
        log.warning(f"[Trends] Ошибка для '{query}': {e}")
        _trends_cache[query] = (0, now)
        return 0

# ─────────────────────────────────────────────
# Бонус: свежесть
# ─────────────────────────────────────────────

def freshness_score(article: dict) -> int:
    """
    +1 балл если статья опубликована менее 2 часов назад.
    Использует поле published_parsed из feedparser (если есть).
    """
    import calendar
    published = article.get("published_parsed")
    if not published:
        return 0
    try:
        pub_ts = calendar.timegm(published)
        age_hours = (time.time() - pub_ts) / 3600
        return 1 if age_hours < 2 else 0
    except Exception:
        return 0

# ─────────────────────────────────────────────
# Главная функция: итоговый скор
# ─────────────────────────────────────────────

def score_article(
    article: dict,
    all_articles: list[dict],
    use_wykop: bool = True,
    use_trends: bool = True,
) -> dict:
    """
    Считает итоговый score статьи (0–10).

    Возвращает dict:
      {
        "total": 7,
        "cross_source": 2,
        "wykop": 3,
        "trends": 1,
        "freshness": 1,
      }

    Рекомендуемый порог для публикации: total >= 4
    """
    s_cross   = cross_source_score(article, all_articles)
    s_wykop   = wykop_score(article) if use_wykop else 0
    s_trends  = trends_score(article) if use_trends else 0
    s_fresh   = freshness_score(article)

    total = s_cross + s_wykop + s_trends + s_fresh

    result = {
        "total":        total,
        "cross_source": s_cross,
        "wykop":        s_wykop,
        "trends":       s_trends,
        "freshness":    s_fresh,
    }

    log.info(
        f"Score {total}/10 | "
        f"cross={s_cross} wykop={s_wykop} trends={s_trends} fresh={s_fresh} | "
        f"{article['title'][:50]}"
    )
    return result
