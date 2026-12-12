"""
Polski B1 News Bot
==================
Запускается по вторникам и пятницам в 19:00 по варшавскому времени
(дни задаются в cron, .github/workflows/publish.yml).
Логика: собрать свежие новости → сгруппировать в истории (одна статья на историю)
→ оценить популярность и релевантность → отсортировать → взять 3–5 лучших
→ переписать в B1 → опубликовать в Telegram (или напечатать в лог при DRY_RUN=1).

Env vars:
  ANTHROPIC_API_KEY     обязателен для боевого режима
  TELEGRAM_BOT_TOKEN    обязателен для боевого режима
  TELEGRAM_CHANNEL_ID   обязателен для боевого режима
  DRY_RUN=1             печатать посты в лог, ничего не отправлять и не помечать
                        опубликованным. Без ANTHROPIC_API_KEY — только список
                        историй по популярности (проверка RSS, без затрат на API)
  FORCE_RUN=1           не проверять, что в Варшаве сейчас 19 часов, и не
                        проверять, был ли уже дайджест сегодня
  WYKOP_KEY, WYKOP_SECRET  необязательны, включают сигнал Wykop
"""

import hashlib
import html
import json
import logging
import os
import sqlite3
import time
from datetime import datetime, timezone
from typing import Callable, Optional
from zoneinfo import ZoneInfo

import anthropic
import feedparser
import httpx
from bs4 import BeautifulSoup

from popularity import group_stories, pick_representative, score_story
from relevance import relevance_score

# ─────────────────────────────────────────────
# Конфигурация
# ─────────────────────────────────────────────

RSS_FEEDS = [
    # PAP usunięte — wymaga płatnej licencji (ustawa o PAP, 1997)
    # Wyborcza usunięta — serwis płatny
    {"url": "https://wiadomosci.onet.pl/.feed",           "name": "Onet"},
    {"url": "https://tvn24.pl/najnowsze.xml",              "name": "TVN24"},
    {"url": "https://www.rmf24.pl/feed",                   "name": "RMF24"},
    {"url": "https://www.polsatnews.pl/rss/wszystkie.xml", "name": "Polsat News"},
]

SKIP_KEYWORDS = ["reklama", "konkurs", "wygraj", "sponsored", "#"]

# Платные материалы (Onet Premium, TVN24+). Признаки эвристические и
# НЕ проверены на живых лентах — уточнить по реальным URL и тегам.
PREMIUM_URL_MARKERS   = ["/premium/", "premium.onet.pl", "tvn24.pl/plus/", "/tvn24-plus/"]
PREMIUM_TITLE_MARKERS = ["tvn24+", "onet premium", "[premium]", "(premium)"]
PREMIUM_TAG_MARKERS   = ["premium", "tvn24+", "tvn24 plus"]

MIN_TEXT_LENGTH        = 200
MIN_RELEVANCE_SCORE    = 6   # из 10 — основной порог
MIN_RELEVANCE_FALLBACK = 4   # добор до минимума в тихие дни; ниже — не публикуем никогда
POSTS_PER_DAY_MIN      = 3
POSTS_PER_DAY_MAX      = 5
DELAY_BETWEEN_POSTS    = 20  # секунды между постами в Telegram

TIMEZONE             = ZoneInfo("Europe/Warsaw")
PUBLISH_HOUR         = 19    # по Варшаве
PUBLISH_WINDOW_HOURS = 2     # cron в GitHub Actions может опаздывать: 19:00–20:59

B1_MODEL = "claude-sonnet-5-5"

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
    conn.execute("""
        CREATE TABLE IF NOT EXISTS digests (
            run_date     TEXT PRIMARY KEY,   -- дата по Варшаве, YYYY-MM-DD
            created_at   TEXT
        )
    """)
    conn.commit()
    return conn


def _url_hash(url: str) -> str:
    return hashlib.sha256(url.encode()).hexdigest()


def is_published(conn: sqlite3.Connection, url: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM published WHERE url_hash = ?", (_url_hash(url),)
    ).fetchone() is not None


def mark_published(conn, url, title, relevance=0, popularity=0):
    conn.execute(
        "INSERT OR IGNORE INTO published VALUES (?,?,?,?,?,?)",
        (_url_hash(url), url, title, relevance, popularity,
         datetime.now(timezone.utc).isoformat())
    )
    conn.commit()


def digest_done(conn: sqlite3.Connection, run_date: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM digests WHERE run_date = ?", (run_date,)
    ).fetchone() is not None


def mark_digest_done(conn: sqlite3.Connection, run_date: str) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO digests VALUES (?, ?)",
        (run_date, datetime.now(timezone.utc).isoformat()),
    )
    conn.commit()

# ─────────────────────────────────────────────
# Время публикации
# ─────────────────────────────────────────────

def in_publish_window(now: Optional[datetime] = None) -> bool:
    """True, если в Варшаве сейчас 19:00–20:59 (с учётом летнего/зимнего времени)."""
    now = now or datetime.now(timezone.utc)
    local = now.astimezone(TIMEZONE)
    return PUBLISH_HOUR <= local.hour < PUBLISH_HOUR + PUBLISH_WINDOW_HOURS


def warsaw_date(now: Optional[datetime] = None) -> str:
    now = now or datetime.now(timezone.utc)
    return now.astimezone(TIMEZONE).date().isoformat()

# ─────────────────────────────────────────────
# RSS парсинг
# ─────────────────────────────────────────────

def is_premium(entry, url: str, title: str) -> bool:
    url_l, title_l = url.lower(), title.lower()
    if any(m in url_l for m in PREMIUM_URL_MARKERS):
        return True
    if any(m in title_l for m in PREMIUM_TITLE_MARKERS):
        return True
    for tag in entry.get("tags", []) or []:
        term = (tag.get("term") or tag.get("label") or "").lower()
        if any(m in term for m in PREMIUM_TAG_MARKERS):
            return True
    return False


def fetch_articles(feeds: list[dict]) -> list[dict]:
    """Собирает статьи со всех фидов."""
    articles = []
    for feed_cfg in feeds:
        try:
            feed = feedparser.parse(feed_cfg["url"])
            log.info(f"[{feed_cfg['name']}] {len(feed.entries)} записей")
            if not feed.entries and feed.get("bozo"):
                # feedparser не бросает исключений: без этого сбой ленты выглядит как «0 записей»
                log.warning(f"[{feed_cfg['name']}] Лента не прочитана: {feed.get('bozo_exception')}")
            skipped_premium = 0
            for entry in feed.entries[:20]:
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
                if is_premium(entry, url, title):
                    skipped_premium += 1
                    continue
                if any(kw in title.lower() for kw in SKIP_KEYWORDS):
                    continue
                if len(body) < MIN_TEXT_LENGTH:
                    continue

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
            if skipped_premium:
                log.info(f"[{feed_cfg['name']}] пропущено платных: {skipped_premium}")
        except Exception as e:
            log.warning(f"[{feed_cfg['name']}] Ошибка: {e}")
    return articles

# ─────────────────────────────────────────────
# Истории, скоринг и ранжирование
# ─────────────────────────────────────────────

def build_stories(articles: list[dict]) -> list[dict]:
    """
    Группирует статьи в истории и возвращает по одной статье на историю
    (поле _story — все статьи истории, _pop — популярность истории).
    """
    stories = group_stories(articles)
    reps = []
    for story in stories:
        rep = pick_representative(story)
        pop = score_story(rep, story)
        rep["_story"] = story
        rep["_pop"]   = pop["total"]
        reps.append(rep)
    log.info(f"Статей: {len(articles)} → историй: {len(reps)}")
    return reps


def rank_stories(claude: anthropic.Anthropic, stories: list[dict]) -> list[dict]:
    """Оценивает релевантность и сортирует по total = rel*2 + pop (максимум 30)."""
    log.info(f"Оцениваю релевантность {len(stories)} историй...")
    for i, article in enumerate(stories):
        rel = relevance_score(claude, article)
        article["_rel"]         = rel["score"]
        article["_rel_reason"]  = rel["reason"]
        article["_total_score"] = rel["score"] * 2 + article["_pop"]
        log.info(
            f"  [{i+1}/{len(stories)}] pop={article['_pop']} rel={rel['score']} "
            f"total={article['_total_score']} | {article['title'][:55]}"
        )
    return sorted(stories, key=lambda a: a["_total_score"], reverse=True)


def split_candidates(ranked: list[dict]) -> tuple[list[dict], list[dict]]:
    """Основные кандидаты (rel >= 6) и запасные для добора до минимума (4 <= rel < 6)."""
    primary  = [a for a in ranked if a["_rel"] >= MIN_RELEVANCE_SCORE]
    fallback = [a for a in ranked
                if MIN_RELEVANCE_FALLBACK <= a["_rel"] < MIN_RELEVANCE_SCORE]
    log.info(f"Основных кандидатов: {len(primary)}, запасных: {len(fallback)}")
    return primary, fallback


def publish_digest(
    primary: list[dict],
    fallback: list[dict],
    publish_one: Callable[[dict], bool],
) -> int:
    """
    Публикует до POSTS_PER_DAY_MAX основных кандидатов. Если вышло меньше
    POSTS_PER_DAY_MIN, добирает из запасных. Неудачный кандидат (ошибка B1
    или Telegram) заменяется следующим. Возвращает число опубликованных.
    """
    count = 0
    for article in primary:
        if count >= POSTS_PER_DAY_MAX:
            break
        if publish_one(article):
            count += 1
    for article in fallback:
        if count >= POSTS_PER_DAY_MIN:
            break
        log.info(f"Добор до минимума (rel={article['_rel']}): {article['title'][:50]}")
        if publish_one(article):
            count += 1
    if count < POSTS_PER_DAY_MIN:
        log.warning(f"Опубликовано {count} < {POSTS_PER_DAY_MIN}: мало подходящих историй")
    return count

# ─────────────────────────────────────────────
# B1 rewrite
# ─────────────────────────────────────────────

def rewrite_to_b1(client: anthropic.Anthropic, article: dict) -> Optional[dict]:
    prompt = f"Przepisz na B1:\n\nTytuł: {article['title']}\n\n{article['body']}"
    try:
        response = client.beta.messages.create(
            model=B1_MODEL,
            max_tokens=4000,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": prompt}],
            # при отказе модели запрос повторяется на резервной модели
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        if response.stop_reason in ("refusal", "max_tokens"):
            log.error(f"Claude B1: stop_reason={response.stop_reason}")
            return None
        raw = "".join(b.text for b in response.content if b.type == "text").strip()
        raw = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        data = json.loads(raw)
        if not isinstance(data, dict) or not data.get("tytul") or not data.get("tekst"):
            raise ValueError("нет полей tytul/tekst")
        return data
    except Exception as e:
        log.error(f"Claude B1 error: {e}")
    return None

# ─────────────────────────────────────────────
# Форматирование поста (Telegram HTML)
# ─────────────────────────────────────────────

def _e(text) -> str:
    return html.escape(str(text), quote=True)


def format_post(b1: dict, source: str, url: str, pop_score: int = 0, author: str = "") -> str:
    emoji     = b1.get("emoji") or "📰"
    hot_badge = " 🔥" if pop_score >= 7 else (" 📈" if pop_score >= 5 else "")

    words = [s for s in (b1.get("slowniczek") or [])
             if isinstance(s, dict) and s.get("slowo") and s.get("znaczenie")][:5]
    slowniczek = "\n".join(
        f"• <b>{_e(s['slowo'])}</b> — {_e(s['znaczenie'])}" for s in words
    )

    return (
        f"{_e(emoji)} <b>{_e(b1['tytul'])}</b>{hot_badge}\n\n"
        f"{_e(b1['tekst'])}\n\n"
        + (f"📖 <b>Słowniczek:</b>\n{slowniczek}\n\n" if slowniczek else "")
        + f'🔗 <a href="{_e(url)}">Przeczytaj oryginał — {_e(source)}</a>\n'
        + (f"✍️ Autor: {_e(author)}\n" if author else "")
        + "\n#polskiB1 #nauka_polskiego"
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
                "parse_mode": "HTML",
                # без превью: не показываем фото и заголовок оригинала
                "link_preview_options": {"is_disabled": True},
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

def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes")


def main():
    dry_run   = _env_flag("DRY_RUN")
    force_run = _env_flag("FORCE_RUN")

    anthropic_key = os.environ.get("ANTHROPIC_API_KEY", "")
    tg_token      = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    tg_channel    = os.environ.get("TELEGRAM_CHANNEL_ID", "")

    log.info(f"── Запуск Polski B1 Bot (дайджест){' [DRY_RUN]' if dry_run else ''} ──")

    if not force_run and not in_publish_window():
        local = datetime.now(timezone.utc).astimezone(TIMEZONE)
        log.info(f"В Варшаве {local:%H:%M}, публикация в {PUBLISH_HOUR}:00. Пропуск.")
        return

    if not dry_run and not all([anthropic_key, tg_token, tg_channel]):
        log.error("Не заданы переменные окружения (или используйте DRY_RUN=1)")
        raise SystemExit(1)

    db    = init_db(DB_PATH)
    today = warsaw_date()

    if not dry_run and not force_run and digest_done(db, today):
        log.info(f"Дайджест за {today} уже опубликован. Пропуск.")
        return

    # 1. Собираем статьи и группируем в истории
    all_articles = fetch_articles(RSS_FEEDS)
    new_articles = [a for a in all_articles if not is_published(db, a["url"])]
    log.info(f"Всего: {len(all_articles)}, новых: {len(new_articles)}")
    if not new_articles:
        log.info("Нет новых статей. Завершение.")
        return

    stories = build_stories(new_articles)

    if not anthropic_key:
        # DRY_RUN без ключа: только проверка лент, без вызовов API
        log.info("DRY_RUN без ANTHROPIC_API_KEY: истории по популярности (без оценки ИИ)")
        for i, s in enumerate(sorted(stories, key=lambda a: a["_pop"], reverse=True), 1):
            sources = ", ".join(sorted({a["source"] for a in s["_story"]}))
            print(f"{i:>3}. pop={s['_pop']} [{sources}] {s['title']}\n     {s['url']}"
                  f"\n     текст: {len(s['body'])} симв.")
        return

    claude = anthropic.Anthropic(api_key=anthropic_key)

    # 2. Оцениваем и сортируем
    ranked = rank_stories(claude, stories)
    primary, fallback = split_candidates(ranked)
    if not primary and not fallback:
        log.info("Нет историй, прошедших фильтр релевантности.")
        return

    # 3. Переписываем и публикуем
    state = {"sent": 0}

    def publish_one(article: dict) -> bool:
        b1 = rewrite_to_b1(claude, article)
        if not b1:
            log.warning(f"Пропуск (ошибка B1): {article['title'][:50]}")
            return False
        post = format_post(b1, article["source"], article["url"],
                           pop_score=article["_pop"],
                           author=article.get("author", ""))

        if dry_run:
            print(f"\n{'═' * 60}\n[DRY_RUN] score={article['_total_score']} "
                  f"rel={article['_rel']} pop={article['_pop']} | {article['_rel_reason']}\n"
                  f"{'─' * 60}\n{post}\n{'═' * 60}")
            return True

        if state["sent"]:
            log.info(f"Пауза {DELAY_BETWEEN_POSTS}с…")
            time.sleep(DELAY_BETWEEN_POSTS)
        if not send_to_telegram(tg_token, tg_channel, post):
            return False

        state["sent"] += 1
        if state["sent"] == 1:
            mark_digest_done(db, today)
        # Помечаем все статьи истории, чтобы копии из других источников не вышли завтра
        for a in article["_story"]:
            mark_published(db, a["url"], a["title"],
                           relevance=article["_rel"], popularity=article["_pop"])
        return True

    count = publish_digest(primary, fallback, publish_one)
    log.info(f"── Готово. {'Подготовлено (DRY_RUN)' if dry_run else 'Опубликовано'}: {count} ──")


if __name__ == "__main__":
    main()
