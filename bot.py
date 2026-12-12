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
