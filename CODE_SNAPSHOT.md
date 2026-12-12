# Снимок кода b1_bot (версия до исправлений из ревью)

Это состояние кода на 2026-12-12. Известные проблемы перечислены в PROJECT_BRIEF.md, раздел 5.

## bot.py

~~~~
"""
Polski B1 News Bot
==================
Запускается раз в день в 19:00 по варшавскому времени.
Логика: собрать все свежие новости → оценить популярность и релевантность
→ отсортировать → взять топ-5 → переписать в B1 → опубликовать в Telegram.

Env vars:
  ANTHROPIC_API_KEY
  TELEGRAM_BOT_TOKEN
  TELEGRAM_CHANNEL_ID
"""

import os
import json
import sqlite3
import hashlib
import logging
import time
from datetime import datetime, timezone
from typing import Optional

import feedparser
import anthropic
import httpx
from bs4 import BeautifulSoup

from popularity import score_article
from relevance import relevance_score

# ─────────────────────────────────────────────
# Конфигурация
# ─────────────────────────────────────────────

RSS_FEEDS = [
    # PAP usunięte — wymaga płatnej licencji (ustawa o PAP, 1997)
    {"url": "https://wiadomosci.onet.pl/.feed",        "name": "Onet"},
    {"url": "https://tvn24.pl/najnowsze.xml",           "name": "TVN24"},
    {"url": "https://www.rmf24.pl/feed",                "name": "RMF24"},
    {"url": "https://www.polsatnews.pl/rss/wszystkie.xml", "name": "Polsat News"},
    {"url": "https://wyborcza.pl/rss/wyborcza",        "name": "Wyborcza"},
]

SKIP_KEYWORDS        = ["reklama", "konkurs", "wygraj", "sponsored", "#"]
MIN_TEXT_LENGTH      = 200
MIN_RELEVANCE_SCORE  = 6     # из 10 — статьи ниже этого порога не публикуем
POSTS_PER_DAY_MIN    = 3     # минимум постов
POSTS_PER_DAY_MAX    = 5     # максимум постов
DELAY_BETWEEN_POSTS  = 20    # секунды между постами в Telegram

DB_PATH = "published.db"

# ─────────────────────────────────────────────
# Логгер
# ─────────────────────────────────────────────

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("b1bot")

# ─────────────────────────────────────────────
# B1 промпт
# ─────────────────────────────────────────────

SYSTEM_PROMPT = """Jesteś redaktorem językowym dla uczących się języka polskiego na poziomie B1.
Piszesz dla obcokrajowców mieszkających w Polsce (głównie IT ekspatów).

## Wymagania poziomu B1 (CEFR) – stosuj je ściśle:

LEKSYKA:
- Używaj tylko słów z zakresu ~2000-2500 najpopularniejszych słów polskich
- Tematy: praca, codzienne życie, zakupy, transport, zdrowie, urzędy, miasto
- Unikaj: żargonu, skrótów, archaizmów, słów specjalistycznych bez wyjaśnienia
- Skróty zawsze rozwijaj: ZUS → Zakład Ubezpieczeń Społecznych, NFZ → Narodowy Fundusz Zdrowia

GRAMATYKA (dozwolone na B1):
- Czasy: teraźniejszy, przeszły, przyszły prosty
- Strona czynna (NIE bierna: „ustawa została uchwalona" → „Sejm uchwalił ustawę")
- Zdania proste i złożone ze spójnikami: bo, że, ale, więc, dlatego, kiedy, jeśli
- Tryb warunkowy tylko w prostej formie: „Jeśli masz kartę, możesz..."
- Czasowniki modalne: trzeba, można, warto, musieć, chcieć

STYL:
- Maksymalnie 15-18 słów w zdaniu
- Jeden fakt = jedno zdanie
- Bez metafor, idiomów, przenośni

DŁUGOŚĆ TEKSTU:
- Łącznie 500-700 znaków (BEZ tytułu i słowniczka)
- 2-3 akapity, każdy 2-3 zdania

## Format odpowiedzi – TYLKO JSON, zero tekstu poza JSON:
{
  "tytul": "prosty tytuł, max 8 słów, bez skrótów",
  "tekst": "2-3 akapity oddzielone \\n\\n. Łącznie 500-700 znaków.",
  "slowniczek": [
    {"slowo": "słowo z oryginału", "znaczenie": "proste wyjaśnienie po polsku, 1 zdanie"},
    {"slowo": "...", "znaczenie": "..."},
    {"slowo": "...", "znaczenie": "..."},
    {"slowo": "...", "znaczenie": "..."},
    {"slowo": "...", "znaczenie": "..."}
  ],
  "emoji": "1 emoji pasujące do tematu"
}

WAŻNE: słowniczek musi zawierać DOKŁADNIE 5 słów."""

# ─────────────────────────────────────────────
# База данных
# ─────────────────────────────────────────────

def init_db(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS published (
            url_hash     TEXT PRIMARY KEY,
            url          TEXT,
            title        TEXT,
            relevance    INTEGER,
            popularity   INTEGER,
            published_at TEXT
        )
    """)
    conn.commit()
    return conn


def is_published(conn: sqlite3.Connection, url: str) -> bool:
    h = hashlib.sha256(url.encode()).hexdigest()
    return conn.execute(
        "SELECT 1 FROM published WHERE url_hash = ?", (h,)
    ).fetchone() is not None


def mark_published(conn, url, title, relevance=0, popularity=0):
    h = hashlib.sha256(url.encode()).hexdigest()
    conn.execute(
        "INSERT OR IGNORE INTO published VALUES (?,?,?,?,?,?)",
        (h, url, title, relevance, popularity,
         datetime.now(timezone.utc).isoformat())
    )
    conn.commit()

# ─────────────────────────────────────────────
# RSS парсинг
# ─────────────────────────────────────────────

def fetch_articles(feeds: list[dict]) -> list[dict]:
    """Собирает статьи со всех фидов."""
    articles = []
    for feed_cfg in feeds:
        try:
            feed = feedparser.parse(feed_cfg["url"])
            log.info(f"[{feed_cfg['name']}] {len(feed.entries)} записей")
            for entry in feed.entries[:20]:   # берём больше — сортировка всё отфильтрует
                title = entry.get("title", "").strip()
                url   = entry.get("link", "").strip()
                body  = ""
                if "content" in entry:
                    body = entry.content[0].get("value", "")
                elif "summary" in entry:
                    body = entry.get("summary", "")
                body = BeautifulSoup(body, "html.parser").get_text(separator=" ").strip()

                if not url or not title:
                    continue
                if any(kw in title.lower() for kw in SKIP_KEYWORDS):
                    continue
                if len(body) < MIN_TEXT_LENGTH:
                    continue

                # Извлекаем автора из RSS если есть
                author = (
                    entry.get("author")
                    or entry.get("dc_creator")
                    or (entry.get("authors") or [{}])[0].get("name", "")
                    or ""
                ).strip()

                articles.append({
                    "source":           feed_cfg["name"],
                    "title":            title,
                    "url":              url,
                    "body":             body[:3000],
                    "author":           author,
                    "published_parsed": entry.get("published_parsed"),
                })
        except Exception as e:
            log.warning(f"[{feed_cfg['name']}] Ошибка: {e}")
    return articles

# ─────────────────────────────────────────────
# Скоринг и ранжирование
# ─────────────────────────────────────────────

def rank_articles(
    claude: anthropic.Anthropic,
    articles: list[dict],
) -> list[dict]:
    """
    Оценивает каждую статью по популярности и релевантности.
    Возвращает отсортированный список с полем _total_score.
    """
    log.info(f"Оцениваю {len(articles)} статей...")
    scored = []

    for i, article in enumerate(articles):
        log.info(f"  [{i+1}/{len(articles)}] {article['title'][:55]}…")

        # Популярность (без внешних API — быстро)
        pop = score_article(article, articles, use_wykop=True, use_trends=False)

        # Релевантность (Claude Haiku — дёшево)
        rel = relevance_score(claude, article)

        # Итоговый скор: релевантность важнее популярности
        # rel(1-10) × 2  +  pop(0-10) × 1  → максимум 30
        total = rel["score"] * 2 + pop["total"]

        article["_pop"]         = pop["total"]
        article["_rel"]         = rel["score"]
        article["_rel_reason"]  = rel["reason"]
        article["_total_score"] = total

        log.info(
            f"     pop={pop['total']} rel={rel['score']} total={total}"
            f" | {rel['reason']}"
        )

    # Сортируем по убыванию, возвращаем только прошедшие порог релевантности
    filtered = [a for a in articles if a["_rel"] >= MIN_RELEVANCE_SCORE]
    filtered.sort(key=lambda a: a["_total_score"], reverse=True)

    log.info(f"Прошли фильтр релевантности: {len(filtered)}/{len(articles)}")
    return filtered

# ─────────────────────────────────────────────
# B1 rewrite
# ─────────────────────────────────────────────

def rewrite_to_b1(client: anthropic.Anthropic, article: dict) -> Optional[dict]:
    prompt = f"Przepisz na B1:\n\nTytuł: {article['title']}\n\n{article['body']}"
    try:
        response = client.messages.create(
            model="claude-sonnet-4-20250514",
            max_tokens=1000,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": prompt}],
        )
        raw = response.content[0].text.strip()
        raw = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        data = json.loads(raw)
        assert "tytul" in data and "tekst" in data
        return data
    except Exception as e:
        log.error(f"Claude B1 error: {e}")
    return None

# ─────────────────────────────────────────────
# Форматирование поста
# ─────────────────────────────────────────────

def format_post(b1: dict, source: str, url: str, pop_score: int = 0, author: str = "") -> str:
    emoji     = b1.get("emoji", "📰")
    hot_badge = " 🔥" if pop_score >= 7 else (" 📈" if pop_score >= 5 else "")

    words = b1.get("slowniczek", [])[:5]
    slowniczek = "\n".join(
        f"• *{s['slowo']}* — {s['znaczenie']}"
        for s in words
    )

    return (
        f"{emoji} *{b1['tytul']}*{hot_badge}\n\n"
        f"{b1['tekst']}\n\n"
        f"📖 *Słowniczek:*\n{slowniczek}\n\n"
        f"🔗 [Przeczytaj oryginał — {source}]({url})\n"
        + (f"✍️ Autor: {author}\n" if author else "")
        + "\n"
        f"#polskiB1 #nauka\\_polskiego"
    )

# ─────────────────────────────────────────────
# Telegram
# ─────────────────────────────────────────────

def send_to_telegram(token: str, channel_id: str, text: str) -> bool:
    try:
        resp = httpx.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={
                "chat_id":    channel_id,
                "text":       text,
                "parse_mode": "Markdown",
                "disable_web_page_preview": False,
            },
            timeout=15,
        )
        data = resp.json()
        if data.get("ok"):
            log.info("✅ Пост отправлен")
            return True
        log.error(f"Telegram: {data.get('description')}")
        return False
    except Exception as e:
        log.error(f"Telegram failed: {e}")
        return False

# ─────────────────────────────────────────────
# Main
# ─────────────────────────────────────────────

def main():
    anthropic_key = os.environ.get("ANTHROPIC_API_KEY", "")
    tg_token      = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    tg_channel    = os.environ.get("TELEGRAM_CHANNEL_ID", "")

    if not all([anthropic_key, tg_token, tg_channel]):
        log.error("Не заданы переменные окружения")
        raise SystemExit(1)

    claude = anthropic.Anthropic(api_key=anthropic_key)
    db     = init_db(DB_PATH)

    log.info("── Запуск Polski B1 Bot (дневной дайджест) ──")

    # 1. Собираем все свежие статьи
    all_articles  = fetch_articles(RSS_FEEDS)
    new_articles  = [a for a in all_articles if not is_published(db, a["url"])]
    log.info(f"Всего: {len(all_articles)}, новых: {len(new_articles)}")

    if not new_articles:
        log.info("Нет новых статей. Завершение.")
        return

    # 2. Оцениваем и сортируем — берём лучшие
    ranked = rank_articles(claude, new_articles)

    if not ranked:
        log.info("Нет статей, прошедших фильтр релевантности.")
        return

    # Берём от 3 до 5 лучших статей
    top_articles = ranked[:POSTS_PER_DAY_MAX]
    to_publish   = top_articles[:max(POSTS_PER_DAY_MIN, len(top_articles))]

    log.info(f"Публикую топ-{len(to_publish)} статей из {len(ranked)} прошедших фильтр:")
    for i, a in enumerate(to_publish, 1):
        log.info(f"  {i}. [score={a['_total_score']}] {a['title'][:55]}")

    # 3. Переписываем и публикуем
    published_count = 0
    for article in to_publish:
        b1 = rewrite_to_b1(claude, article)
        if not b1:
            log.warning(f"Пропуск (ошибка B1): {article['title'][:50]}")
            continue

        success = send_to_telegram(
            tg_token, tg_channel,
            format_post(b1, article["source"], article["url"],
                        pop_score=article["_pop"],
                        author=article.get("author", ""))
        )

        if success:
            mark_published(
                db, article["url"], article["title"],
                relevance=article["_rel"],
                popularity=article["_pop"],
            )
            published_count += 1
            if published_count < len(to_publish):
                log.info(f"Пауза {DELAY_BETWEEN_POSTS}с…")
                time.sleep(DELAY_BETWEEN_POSTS)

    log.info(f"── Готово. Опубликовано: {published_count}/{len(to_publish)} ──")


if __name__ == "__main__":
    main()
~~~~

## popularity.py

~~~~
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
~~~~

## relevance.py

~~~~
"""
relevance.py — оценка полезности новости для IT-экспата в Польше
================================================================
Использует Claude API для оценки релевантности от 1 до 10.
Это дешевле и умнее keyword-фильтров: Claude понимает контекст.

Стоимость: ~$0.001 за статью (claude-haiku, только заголовок + 200 символов)

Использование в bot.py:
  from relevance import relevance_score
  score = relevance_score(client, article)
  if score < RELEVANCE_THRESHOLD:
      continue
"""

import logging
import json

log = logging.getLogger("b1bot.relevance")

# ─────────────────────────────────────────────
# Промпт оценки релевантности
# ─────────────────────────────────────────────

RELEVANCE_SYSTEM = """Jesteś filtrem wiadomości dla IT ekspatów mieszkających w Polsce (głównie Białorusini, Ukraińcy, Rosjanie).

Oceń przydatność wiadomości w skali 1-10.

WYSOKI PRIORYTET (7-10):
Prawo i legalizacja:
- Zmiany w przepisach dotyczących pobytu, wiz, Karta Pobytu, legalizacja pracy
- Zmiany podatkowe: PIT, VAT, podatek od kryptowalut, B2B, umowy o pracę
- Zmiany w prawie pracy, ubezpieczenia społeczne (ZUS), NFZ

Finanse i koszty życia:
- Kursy walut (PLN/EUR/USD), inflacja, zmiany cen
- Zmiany cen energii, gazu, czynszu, transportu
- Zmiany opłat bankowych, limity przelewów

Rynek IT:
- Nowe biura dużych firm IT w Polsce (wrocław, kraków, warszawa, gdańsk, poznań)
- Zmiany warunków pracy zdalnej, kontraktów B2B
- Dotacje i programy dla startupów, AI, rynek pracy w IT
- Cyberbezpieczeństwo wpływające na użytkowników końcowych

Życie w mieście:
- Duże imprezy miejskie, festiwale, koncerty, wystawy
- Zmiany w komunikacji miejskiej (ZTM, PKP) — strajki, opóźnienia, nowe linie
- Zamknięcia dróg, remonty wpływające na codzienne życie
- Nowe restauracje / miejsca kulturalne (duże otwarcia)

Zdrowie i bezpieczeństwo:
- Zmiany w NFZ, dostępność lekarzy, refundacje leków
- Ostrzeżenia pogodowe, klęski żywiołowe
- Epidemie, zagrożenia zdrowotne

Wiadomości z Białorusi i Ukrainy:
- Ważne события polityczne wpływające na diasporę
- Zmiany w możliwości przekazów pieniężnych do Białorusi/Ukrainy
- Zmiany w dokumentach podróży, wizy

NISKI PRIORYTET (1-3):
- Polityka krajowa bez wpływu na codzienne życie (spory partyjne)
- Sport (mecze, wyniki) — chyba że wielkie wydarzenie
- Sensacje i plotki celebrytów
- Wiadomości lokalne bez znaczenia dla ekspata
- Reklamy, promocje sklepów
- Wypadki drogowe bez ofiar

ŚREDNI PRIORYTET (4-6): wszystko pomiędzy

Odpowiedz TYLKO jako JSON:
{"score": 7, "reason": "krótkie uzasadnienie po rosyjsku (1 zdanie)"}"""


def relevance_score(client, article: dict) -> dict:
    """
    Оценивает релевантность статьи для IT-экспата.

    Принимает:
      client   — anthropic.Anthropic instance
      article  — dict с полями title, body, source

    Возвращает:
      {"score": 7, "reason": "Изменения в правилах ВНЖ..."}
    """
    # Используем только заголовок + начало текста — дешевле
    snippet = article.get("body", "")[:300].strip()
    prompt = f"Tytuł: {article['title']}\n\nFragment: {snippet}"

    try:
        response = client.messages.create(
            model="claude-haiku-4-5-20251001",  # самая дешёвая модель, задача простая
            max_tokens=100,
            system=RELEVANCE_SYSTEM,
            messages=[{"role": "user", "content": prompt}],
        )
        raw = response.content[0].text.strip()
        raw = raw.replace("```json", "").replace("```", "").strip()
        data = json.loads(raw)

        score = int(data.get("score", 5))
        reason = data.get("reason", "")
        score = max(1, min(10, score))  # clamp 1-10

        log.info(f"[Relevance] {score}/10 — {reason} | {article['title'][:50]}")
        return {"score": score, "reason": reason}

    except json.JSONDecodeError as e:
        log.warning(f"[Relevance] JSON error: {e}")
        return {"score": 5, "reason": "ошибка парсинга"}
    except Exception as e:
        log.warning(f"[Relevance] API error: {e}")
        return {"score": 5, "reason": "ошибка API"}
~~~~

## requirements.txt

~~~~
feedparser==6.0.11
anthropic>=0.30.0
httpx>=0.27.0
beautifulsoup4>=4.12.0
pytrends>=4.9.2
~~~~

## .github/workflows/publish.yml

~~~~
name: Polski B1 Bot

on:
  schedule:
    # 19:00 по варшавскому времени
    # Лето (CEST, UTC+2): 17:00 UTC
    # Зима (CET,  UTC+1): 18:00 UTC — в зимнее время выйдет в 18:00, тоже ок
    - cron: "0 17 * * *"
  workflow_dispatch:

jobs:
  publish:
    runs-on: ubuntu-latest

    steps:
      - name: Checkout repo
        uses: actions/checkout@v4

      - name: Restore DB cache
        uses: actions/cache@v4
        with:
          path: published.db
          key: published-db-${{ github.run_number }}
          restore-keys: |
            published-db-

      - name: Set up Python
        uses: actions/setup-python@v5
        with:
          python-version: "3.12"
          cache: "pip"

      - name: Install dependencies
        run: pip install -r requirements.txt

      - name: Run bot
        env:
          ANTHROPIC_API_KEY:     ${{ secrets.ANTHROPIC_API_KEY }}
          TELEGRAM_BOT_TOKEN:    ${{ secrets.TELEGRAM_BOT_TOKEN }}
          TELEGRAM_CHANNEL_ID:   ${{ secrets.TELEGRAM_CHANNEL_ID }}
        run: python bot.py
~~~~

## README.md

~~~~
# Polski B1 News Bot 🇵🇱

Автоматически берёт польские новости → переписывает их на уровень B1 → публикует в Telegram-канал.

## Быстрый старт

### 1. Создай Telegram-бота
1. Открой [@BotFather](https://t.me/botfather) → `/newbot`
2. Сохрани `TELEGRAM_BOT_TOKEN`
3. Добавь бота как **администратора** в свой канал
4. Узнай `TELEGRAM_CHANNEL_ID`: напиши в канал любое сообщение, потом открой  
   `https://api.telegram.org/bot<TOKEN>/getUpdates` и найди `"chat":{"id":...}`  
   (для публичных каналов можно использовать `@username`)

### 2. Получи Anthropic API Key
[console.anthropic.com](https://console.anthropic.com) → API Keys → Create Key

### 3. Настрой GitHub Actions (бесплатно)
```
GitHub repo → Settings → Secrets → Actions → New secret
```
Добавь три секрета:
- `ANTHROPIC_API_KEY`
- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_CHANNEL_ID`

### 4. Запусти
Запушь код → GitHub Actions автоматически запустится по расписанию.  
Для ручного теста: `Actions → Polski B1 Bot → Run workflow`

## Локальный запуск (для теста)
```bash
pip install -r requirements.txt

export ANTHROPIC_API_KEY="sk-ant-..."
export TELEGRAM_BOT_TOKEN="123456:ABC..."
export TELEGRAM_CHANNEL_ID="@twoj_kanal"

python bot.py
```

## Настройка в bot.py

| Параметр | По умолчанию | Описание |
|---|---|---|
| `RSS_FEEDS` | 4 источника | Добавь/убери RSS-фиды |
| `MAX_ARTICLES_PER_RUN` | 3 | Постов за один запуск |
| `DELAY_BETWEEN_POSTS` | 30 сек | Пауза между постами |
| `MIN_TEXT_LENGTH` | 200 символов | Минимум текста в статье |
| `SKIP_KEYWORDS` | реклама, конкурсы | Пропускать заголовки с этими словами |

## Расписание

В `.github/workflows/publish.yml`:
```yaml
- cron: "0 6 * * *"    # 08:00 Warsaw (UTC+2)
- cron: "0 16 * * *"   # 18:00 Warsaw
```

## Структура поста

```
🏛 *Nowy premier ogłosił zmiany w rządzie*

Wczoraj premier Polski ogłosił ważne zmiany...

📖 *Słowniczek:*
• *ogłosił* — powiedział publicznie, poinformował
• *zmiany* — coś jest inne niż wcześniej

🔗 Źródło: [PAP](https://pap.pl/...)

#polskiB1 #nauka_polskiego
```
~~~~
