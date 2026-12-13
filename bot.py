"""
Polski B1 News Bot
==================
Два режима, бот выбирает сам по времени запуска:
  • сбор (каждые 3 часа): прочитать RSS и сохранить новые статьи в базу
    (таблица candidates). Claude не вызывается, ключи не нужны;
  • выпуск (пятница, 19:00 по Варшаве) — лучшие новости недели: собрать ещё
    раз, взять все статьи, накопленные с прошлого выпуска → сгруппировать в
    истории → оценить популярность и важность → короткий список → Claude
    выбирает топ-5 (POSTS_PER_DIGEST_MAX) на разные темы → переписать в B1 →
    пост-оглавление «Top 5 tygodnia» + посты 1/5…5/5 →
    опубликовать в Telegram (или напечатать в лог при DRY_RUN=1).

Env vars:
  ANTHROPIC_API_KEY     обязателен для боевого режима
  TELEGRAM_BOT_TOKEN    обязателен для боевого режима
  TELEGRAM_CHANNEL_ID   обязателен для боевого режима
  DRY_RUN=1             печатать посты в лог, ничего не отправлять и не помечать
                        опубликованным (сбор статей в базу работает как обычно).
                        Без ANTHROPIC_API_KEY — только список историй по
                        популярности (проверка RSS, без затрат на API)
  FORCE_RUN=1           сделать выпуск сейчас: не проверять день и час и то,
                        был ли уже выпуск сегодня
  FEED_CHECK=1          только проверить ленты: статистика длины текстов и
                        примеры записей. Claude не вызывается, база не меняется
  WYKOP_KEY, WYKOP_SECRET  необязательны, включают сигнал Wykop
"""

import calendar
import hashlib
import html
import json
import logging
import os
import re
import sqlite3
import time
from datetime import date as date_cls, datetime, timedelta, timezone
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

# Анонсы телепередач, а не новости: «Oglądaj od 19:15 w Polsacie…», «… [OGLĄDAJ]».
# Ищутся в заголовке и тексте. Узкие признаки, чтобы не задеть обычные новости
# («w programie Czyste Powietrze», «powiedział na antenie RMF FM»).
PROMO_PATTERNS = [
    re.compile(r"\bogl[aą]daj(cie)?\b", re.I),            # Oglądaj od 19:15 / [OGLĄDAJ]
    re.compile(r"\bzapraszamy do ogl[aą]dania\b", re.I),
    re.compile(r"\bgo(ść|ścia|ściem|ściu)\s+wydarze[ńn]\b", re.I),  # программа «Gość Wydarzeń»
]

# Платные материалы (Onet Premium, TVN24+). Признаки эвристические и
# НЕ проверены на живых лентах — уточнить по реальным URL и тегам.
PREMIUM_URL_MARKERS   = ["/premium/", "premium.onet.pl", "tvn24.pl/plus/", "/tvn24-plus/"]
PREMIUM_TITLE_MARKERS = ["tvn24+", "onet premium", "[premium]", "(premium)"]
PREMIUM_TAG_MARKERS   = ["premium", "tvn24+", "tvn24 plus"]

# RSS отдаёт только лид (~200–400 символов, RMF24 — только заголовок), поэтому
# короткие записи не выбрасываются: они считаются в популярности истории, а
# порог применяется к суммарному тексту всех статей истории.
MIN_STORY_TEXT_LENGTH  = 300   # символов фактов на историю, иначе честно не пересказать
MAX_SOURCES_TEXT       = 6000  # предел текста источников в промпте B1
POST_LEN_MIN           = 250   # гибкая длина поста: ≈ объём фактов, в этих границах
POST_LEN_MAX           = 700
MIN_RELEVANCE_SCORE    = 6   # важность из 10 — основной порог
MIN_RELEVANCE_FALLBACK = 4   # если сильных историй меньше топ-N, добор из 4–5; ниже — никогда
POSTS_PER_DIGEST_MAX   = 5   # топ-N недели; для топ-10 поменять здесь
SHORTLIST_MIN_SIZE     = 20  # короткий список для финального выбора: max(20, 3 × топ-N)
DELAY_BETWEEN_POSTS    = 20  # секунды между постами в Telegram

TIMEZONE             = ZoneInfo("Europe/Warsaw")
PUBLISH_WEEKDAYS     = {4}  # пятница (понедельник = 0)
PUBLISH_HOUR         = 19    # по Варшаве
PUBLISH_WINDOW_HOURS = 2     # cron в GitHub Actions может опаздывать: 19:00–20:59

# Накопление между выпусками
CANDIDATE_MAX_AGE_DAYS = 8    # статьи с прошлого выпуска, но не старше (неделя + запас)
CANDIDATE_KEEP_DAYS    = 10   # потом удаляются из базы (база едет в кеш GitHub на каждом запуске)
MAX_STORIES_TO_SCORE   = 1000 # предохранитель расходов на Haiku (~$0.13 за 1000): лишние отсекаются по популярности

B1_MODEL     = "claude-sonnet-5-5"
EDITOR_MODEL = "claude-sonnet-5-5"   # финальный выбор топа недели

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
Piszesz dla dorosłych, którzy uczą się języka polskiego.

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
- Długość jest podana w wiadomości (BEZ tytułu i słowniczka) – zależy od tego, ile faktów jest w źródłach
- 1-3 akapity, każdy 2-3 zdania

FAKTY:
- Używaj TYLKO faktów ze źródeł. Nie dodawaj faktów, liczb, nazwisk, dat, przyczyn ani tła, których nie ma w źródłach
- Lepiej krótszy tekst niż wymyślone szczegóły
- Źródła to ta sama sprawa z różnych redakcji. Połącz fakty. Jeśli źródła się różnią, napisz, które źródło co podaje
- Pisz własnymi słowami, nie kopiuj zdań ze źródeł

## Format odpowiedzi – TYLKO JSON, zero tekstu poza JSON:
{
  "tytul": "prosty tytuł, max 8 słów, bez skrótów",
  "tekst": "1-3 akapity oddzielone \\n\\n. Długość jak w wiadomości.",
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
            run_date     TEXT,      -- дата по Варшаве, YYYY-MM-DD
            dry_run      INTEGER,   -- 1 = пробный выпуск
            created_at   TEXT,      -- UTC ISO
            PRIMARY KEY (run_date, dry_run)
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS candidates (
            url_hash     TEXT PRIMARY KEY,
            url          TEXT,
            source       TEXT,
            title        TEXT,
            body         TEXT,
            author       TEXT,
            published_ts REAL,      -- время публикации из RSS (UTC, epoch), может быть NULL
            first_seen   TEXT       -- когда бот впервые увидел статью (UTC ISO)
        )
    """)
    conn.commit()
    return conn


def _now_iso(now: Optional[datetime] = None) -> str:
    return (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat()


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
         _now_iso())
    )
    conn.commit()


def _digest_filter(dry_run: bool) -> str:
    # Боевой режим смотрит только на боевые выпуски, пробный — на любые
    return "" if dry_run else " AND dry_run = 0"


def digest_done(conn: sqlite3.Connection, run_date: str, dry_run: bool = False) -> bool:
    return conn.execute(
        "SELECT 1 FROM digests WHERE run_date = ?" + _digest_filter(dry_run), (run_date,)
    ).fetchone() is not None


def mark_digest_done(conn: sqlite3.Connection, run_date: str, dry_run: bool = False,
                     now: Optional[datetime] = None) -> None:
    conn.execute(
        "INSERT OR IGNORE INTO digests VALUES (?, ?, ?)",
        (run_date, int(dry_run), _now_iso(now)),
    )
    conn.commit()


def last_digest_at(conn: sqlite3.Connection, dry_run: bool = False) -> Optional[str]:
    row = conn.execute(
        "SELECT MAX(created_at) FROM digests WHERE 1=1" + _digest_filter(dry_run)
    ).fetchone()
    return row[0] if row else None


def save_candidates(conn: sqlite3.Connection, articles: list[dict],
                    now: Optional[datetime] = None) -> int:
    """Сохраняет новые статьи. Уже известные (по URL) не трогает. Возвращает число новых."""
    seen = _now_iso(now)
    before = conn.total_changes
    for a in articles:
        pub = a.get("published_parsed")
        pub_ts = float(calendar.timegm(pub)) if pub else None
        conn.execute(
            "INSERT OR IGNORE INTO candidates VALUES (?,?,?,?,?,?,?,?)",
            (_url_hash(a["url"]), a["url"], a["source"], a["title"], a["body"],
             a.get("author", ""), pub_ts, seen),
        )
    conn.commit()
    return conn.total_changes - before


def load_candidates(conn: sqlite3.Connection, since_iso: str) -> list[dict]:
    """Статьи, впервые увиденные после since_iso и ещё не опубликованные."""
    rows = conn.execute(
        "SELECT c.url, c.source, c.title, c.body, c.author, c.published_ts FROM candidates c "
        "WHERE c.first_seen > ? AND c.url_hash NOT IN (SELECT url_hash FROM published) "
        "ORDER BY c.first_seen",
        (since_iso,),
    ).fetchall()
    return [{
        "url": url, "source": source, "title": title, "body": body, "author": author or "",
        "published_parsed": time.gmtime(ts) if ts else None,
    } for url, source, title, body, author, ts in rows]


def prune_candidates(conn: sqlite3.Connection, now: Optional[datetime] = None) -> None:
    cutoff = _now_iso((now or datetime.now(timezone.utc)) - timedelta(days=CANDIDATE_KEEP_DAYS))
    conn.execute("DELETE FROM candidates WHERE first_seen < ?", (cutoff,))
    conn.commit()


def candidates_since(conn: sqlite3.Connection, dry_run: bool,
                     now: Optional[datetime] = None) -> str:
    """С какого момента брать статьи: с прошлого выпуска, но не дальше CANDIDATE_MAX_AGE_DAYS."""
    floor = _now_iso((now or datetime.now(timezone.utc)) - timedelta(days=CANDIDATE_MAX_AGE_DAYS))
    last = last_digest_at(conn, dry_run)
    return max(floor, last) if last else floor

# ─────────────────────────────────────────────
# Время публикации
# ─────────────────────────────────────────────

def in_publish_window(now: Optional[datetime] = None) -> bool:
    """True, если в Варшаве сейчас день выпуска (пятница), 19:00–20:59 (с учётом летнего времени)."""
    now = now or datetime.now(timezone.utc)
    local = now.astimezone(TIMEZONE)
    return (local.weekday() in PUBLISH_WEEKDAYS
            and PUBLISH_HOUR <= local.hour < PUBLISH_HOUR + PUBLISH_WINDOW_HOURS)


def warsaw_date(now: Optional[datetime] = None) -> str:
    now = now or datetime.now(timezone.utc)
    return now.astimezone(TIMEZONE).date().isoformat()

# ─────────────────────────────────────────────
# RSS парсинг
# ─────────────────────────────────────────────

def is_promo(title: str, body: str) -> bool:
    """Анонс телепередачи (а не новость)."""
    text = f"{title}\n{body}"
    return any(p.search(text) for p in PROMO_PATTERNS)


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


FEED_TIMEOUT = 30  # секунд на ленту: без таймаута зависшая лента держала запуск 4,5 минуты


def parse_feed(url: str):
    """Скачивает ленту с таймаутом и разбирает её. Ошибка сети → пустая лента с bozo_exception."""
    try:
        resp = httpx.get(url, timeout=FEED_TIMEOUT, follow_redirects=True,
                         headers={"User-Agent": "Mozilla/5.0 (compatible; rss-reader)"})
        feed = feedparser.parse(resp.content)
        feed["status"] = resp.status_code
        return feed
    except Exception as e:
        return feedparser.FeedParserDict(entries=[], bozo=1, bozo_exception=e)


def _entry_body(entry) -> tuple[str, str]:
    """Текст записи без HTML и поле, из которого он взят (content / summary / —)."""
    raw, field = "", "—"
    if entry.get("content"):
        raw, field = entry["content"][0].get("value", ""), "content"
    elif entry.get("summary"):
        raw, field = entry.get("summary", ""), "summary"
    text = BeautifulSoup(raw, "html.parser").get_text(separator=" ")
    return " ".join(text.split()), field


FEED_CHECK_THRESHOLDS = (200, 300, 500, 700)


def feed_check(feeds: list[dict]) -> None:
    """
    FEED_CHECK=1: проверка лент без Claude и без базы. Печатает, сколько текста
    дают записи каждого источника, чтобы проверять пороги длины по данным.
    """
    def pct(sorted_vals: list[int], q: float) -> int:
        return sorted_vals[min(len(sorted_vals) - 1, int(q * len(sorted_vals)))]

    for feed_cfg in feeds:
        name = feed_cfg["name"]
        print(f"\n{'═' * 70}\n{name}  {feed_cfg['url']}")
        try:
            feed = parse_feed(feed_cfg["url"])
        except Exception as e:
            print(f"  ОШИБКА: {e}")
            continue
        entries = feed.entries
        print(f"  HTTP: {feed.get('status', '?')}  записей: {len(entries)}"
              + (f"  ОШИБКА РАЗБОРА: {feed.get('bozo_exception')}" if feed.get("bozo") else ""))
        if not entries:
            continue

        print(f"  поля первой записи: {', '.join(sorted(entries[0].keys()))}")
        rows = []
        for e in entries:
            body, field = _entry_body(e)
            url, title = e.get("link", ""), e.get("title", "")
            rows.append({"len": len(body), "field": field, "body": body, "title": title, "url": url,
                         "premium": is_premium(e, url, title),
                         "promo": is_promo(title, body),
                         "has_date": bool(e.get("published_parsed")),
                         "has_author": bool(e.get("author") or e.get("dc_creator") or e.get("authors"))})

        lens = sorted(r["len"] for r in rows)
        fields = {f: sum(r["field"] == f for r in rows) for f in ("content", "summary", "—")}
        print(f"  поле текста: content={fields['content']} summary={fields['summary']} нет={fields['—']}")
        print(f"  длина текста: мин {lens[0]} | 25% {pct(lens, .25)} | медиана {pct(lens, .5)}"
              f" | 75% {pct(lens, .75)} | макс {lens[-1]}")
        passing = "  ".join(f">={t}: {sum(l >= t for l in lens)}/{len(lens)}" for t in FEED_CHECK_THRESHOLDS)
        print(f"  проходят порог: {passing}")
        promos = [r for r in rows if r["promo"]]
        print(f"  анонсов передач: {len(promos)}")
        for r in promos:
            print(f"    − {r['title']}  «{r['body'][:120]}»")
        print(f"  платных (по нашим признакам): {sum(r['premium'] for r in rows)}"
              f" | с датой: {sum(r['has_date'] for r in rows)} | с автором: {sum(r['has_author'] for r in rows)}")

        # Примеры: самая короткая, медианная и самая длинная запись
        by_len = sorted(rows, key=lambda r: r["len"])
        for label, r in (("короткая", by_len[0]), ("медиана", by_len[len(by_len) // 2]), ("длинная", by_len[-1])):
            tail = f" … {r['body'][-80:]}" if r["len"] > 300 else ""
            print(f"\n  [{label}, {r['len']} симв., {r['field']}]{' [ПЛАТНАЯ]' if r['premium'] else ''}"
                  f"\n    {r['title']}\n    {r['url']}\n    «{r['body'][:220]}{tail}»")
    print(f"\n{'═' * 70}\nПорог текста истории MIN_STORY_TEXT_LENGTH = {MIN_STORY_TEXT_LENGTH} "
          f"(сумма текстов всех статей истории), берутся все записи ленты.")


def fetch_articles(feeds: list[dict]) -> list[dict]:
    """Собирает статьи со всех фидов."""
    articles = []
    for feed_cfg in feeds:
        try:
            feed = parse_feed(feed_cfg["url"])
            log.info(f"[{feed_cfg['name']}] {len(feed.entries)} записей")
            if not feed.entries and feed.get("bozo"):
                # feedparser не бросает исключений: без этого сбой ленты выглядит как «0 записей»
                log.warning(f"[{feed_cfg['name']}] Лента не прочитана: {feed.get('bozo_exception')}")
            skipped_premium = skipped_promo = 0
            for entry in feed.entries:
                title = entry.get("title", "").strip()
                url   = entry.get("link", "").strip()
                body, _ = _entry_body(entry)

                if not url or not title:
                    continue
                if is_premium(entry, url, title):
                    skipped_premium += 1
                    continue
                if is_promo(title, body):
                    skipped_promo += 1
                    continue
                if any(kw in title.lower() for kw in SKIP_KEYWORDS):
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
            if skipped_premium or skipped_promo:
                log.info(f"[{feed_cfg['name']}] пропущено платных: {skipped_premium}, "
                         f"анонсов передач: {skipped_promo}")
        except Exception as e:
            log.warning(f"[{feed_cfg['name']}] Ошибка: {e}")
    return articles

# ─────────────────────────────────────────────
# Истории, скоринг и ранжирование
# ─────────────────────────────────────────────

def story_sources(story: list[dict], rep: Optional[dict] = None) -> list[dict]:
    """
    Тексты статей истории для пересказа: без повторов (одинаковый текст,
    текст = заголовок, как у RMF24), сначала основная статья, затем по длине,
    в пределах MAX_SOURCES_TEXT. У записи без своего текста остаётся заголовок.
    """
    def norm(t: str) -> str:
        return " ".join(t.lower().split())

    ordered = sorted(story, key=lambda a: (a is not rep, -len(a.get("body", ""))))
    pieces, seen_bodies, total = [], [], 0
    for a in ordered:
        body = a.get("body", "")
        nb = norm(body)
        if not nb or nb == norm(a["title"]) or any(nb in sb for sb in seen_bodies):
            body = ""          # только заголовок
        if body and total + len(body) > MAX_SOURCES_TEXT:
            continue
        if body:
            seen_bodies.append(nb)
            total += len(body)
        pieces.append({"source": a["source"], "url": a["url"], "title": a["title"],
                       "body": body, "published_parsed": a.get("published_parsed")})
    return pieces


def facts_length(pieces: list[dict]) -> int:
    """Сколько символов фактов в истории: сумма неповторяющихся текстов статей."""
    return sum(len(p["body"]) for p in pieces)


def target_length(facts_len: int) -> tuple[int, int]:
    """Гибкая длина поста: верх ≈ объём фактов (250–700), низ на 150 меньше."""
    hi = min(POST_LEN_MAX, max(POST_LEN_MIN + 100, round(facts_len, -1)))
    return max(POST_LEN_MIN, hi - 150), hi


def build_stories(articles: list[dict]) -> list[dict]:
    """
    Группирует статьи в истории и возвращает по одной статье на историю
    (_story — все статьи истории, _sources — тексты для пересказа,
    _pop — популярность). Истории, где фактов меньше MIN_STORY_TEXT_LENGTH,
    отбрасываются: из одного заголовка честно пост не написать.
    """
    stories = group_stories(articles)
    reps, too_short = [], 0
    for story in stories:
        rep = pick_representative(story)
        pieces = story_sources(story, rep)
        if facts_length(pieces) < MIN_STORY_TEXT_LENGTH:
            too_short += 1
            continue
        pop = score_story(rep, story)
        rep["_story"]   = story
        rep["_sources"] = pieces
        rep["_pop"]     = pop["total"]
        reps.append(rep)
    log.info(f"Статей: {len(articles)} → историй: {len(stories)}, "
             f"из них мало текста (< {MIN_STORY_TEXT_LENGTH}): {too_short}, в работе: {len(reps)}")
    return reps


def limit_stories(stories: list[dict]) -> list[dict]:
    """Не больше MAX_STORIES_TO_SCORE историй: при переборе отсекаются наименее популярные."""
    if len(stories) <= MAX_STORIES_TO_SCORE:
        return stories
    log.warning(f"Историй {len(stories)} > {MAX_STORIES_TO_SCORE}: оцениваю только самые популярные")
    ordered = sorted(stories, key=lambda a: (a["_pop"], len(a["_story"])), reverse=True)
    return ordered[:MAX_STORIES_TO_SCORE]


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


def build_shortlist(ranked: list[dict]) -> list[dict]:
    """
    Короткий список для финального выбора: сильные истории (важность >= 6) по
    убыванию total. Средние (4–5) добавляются, только если сильных меньше топ-N.
    """
    size   = max(SHORTLIST_MIN_SIZE, 3 * POSTS_PER_DIGEST_MAX)
    strong = [a for a in ranked if a["_rel"] >= MIN_RELEVANCE_SCORE]
    weak   = [a for a in ranked if MIN_RELEVANCE_FALLBACK <= a["_rel"] < MIN_RELEVANCE_SCORE]
    shortlist = strong[:size]
    if len(strong) < POSTS_PER_DIGEST_MAX:
        shortlist += weak[:size - len(shortlist)]
    log.info(f"Короткий список: {len(shortlist)} (сильных {len(strong)}, средних {len(weak)})")
    return shortlist


EDITOR_SYSTEM = """Jesteś redaktorem tygodniowego przeglądu najważniejszych wiadomości z Polski.
Czytelnicy to dorośli, którzy uczą się języka polskiego.

Dostajesz listę kandydatów z ostatniego tygodnia. Wybierz {n} NAJWAŻNIEJSZYCH wiadomości tygodnia.

Zasady:
- Ważność = jak bardzo wydarzenie wpływa na Polskę i życie ludzi, którzy tu mieszkają, i jak dużo się o nim mówi.
- Każda wybrana wiadomość musi być o INNEJ sprawie. Jeśli kilka pozycji dotyczy tej samej sprawy
  (także kolejnych etapów, np. „Sejm uchwalił” i „prezydent podpisał”), wybierz najwyżej jedną – najpełniejszą.
- Ułóż wybrane od najważniejszej do mniej ważnej.
- Wybierz dokładnie {n} pozycji (mniej tylko wtedy, gdy na liście jest mniej różnych spraw).

Odpowiedz TYLKO jako JSON:
{{"wybrane": [3, 1, 7], "uzasadnienie": "krótko po rosyjsku, dlaczego te"}}"""


def _editor_item(i: int, a: dict) -> str:
    story = a.get("_story") or [a]
    sources = ", ".join(sorted({x["source"] for x in story}))
    pub = a.get("published_parsed")
    date = (datetime.fromtimestamp(calendar.timegm(pub), timezone.utc)
            .astimezone(TIMEZONE).strftime("%d.%m") if pub else "?")
    other_titles = [x["title"] for x in story if x is not a][:2]
    snippet = " ".join(a.get("body", "")[:300].split())
    lines = [f"[{i}] {a['title']}",
             f"    data: {date} | źródła: {sources} | artykułów: {len(story)} | ocena wagi: {a.get('_rel', '?')}/10"]
    if other_titles:
        lines.append("    inne tytuły: " + " / ".join(other_titles))
    lines.append(f"    {snippet}")
    return "\n".join(lines)


def select_top(client: anthropic.Anthropic, shortlist: list[dict], n: int) -> list[dict]:
    """
    Финальный выбор топ-N недели: Claude сравнивает истории между собой,
    выбирает самые важные на разные темы и упорядочивает их.
    При любой ошибке — первые N по total (выпуск не срывается).
    """
    if len(shortlist) <= 1:
        return shortlist[:n]
    fallback = shortlist[:n]
    prompt = "Kandydaci:\n\n" + "\n\n".join(_editor_item(i, a) for i, a in enumerate(shortlist, 1))
    try:
        response = client.beta.messages.create(
            model=EDITOR_MODEL,
            max_tokens=4000,
            system=EDITOR_SYSTEM.format(n=n),
            messages=[{"role": "user", "content": prompt}],
            betas=["server-side-fallback-2026-07-01"],
            fallbacks="default",
        )
        if response.stop_reason in ("refusal", "max_tokens"):
            raise ValueError(f"stop_reason={response.stop_reason}")
        raw = "".join(b.text for b in response.content if b.type == "text").strip()
        raw = raw.removeprefix("```json").removeprefix("```").removesuffix("```").strip()
        data = json.loads(raw)
        picked, seen = [], set()
        for idx in data.get("wybrane", []):
            if isinstance(idx, int) and 1 <= idx <= len(shortlist) and idx not in seen:
                seen.add(idx)
                picked.append(shortlist[idx - 1])
        if not picked:
            raise ValueError("пустой выбор")
        log.info(f"Редактор выбрал {len(picked)}: {data.get('uzasadnienie', '')}")
        return picked[:n]
    except Exception as e:
        log.warning(f"Финальный выбор не удался ({e}), беру первые {n} по баллам")
        return fallback


def prepare_digest(
    selected: list[dict],
    backups: list[dict],
    rewrite: Callable[[dict], Optional[dict]],
) -> list[tuple[dict, dict]]:
    """
    Переписывает выбранные истории в B1. Если переписать не удалось, берёт
    следующую из запасных (по баллам). Возвращает до POSTS_PER_DIGEST_MAX пар
    (статья, B1-текст) в порядке топа.
    """
    ready: list[tuple[dict, dict]] = []
    for article in selected + backups:
        if len(ready) >= POSTS_PER_DIGEST_MAX:
            break
        if article not in selected:
            log.info(f"Замена из запасных (rel={article['_rel']}): {article['title'][:50]}")
        b1 = rewrite(article)
        if b1:
            ready.append((article, b1))
        else:
            log.warning(f"Пропуск (ошибка B1): {article['title'][:50]}")
    if len(ready) < POSTS_PER_DIGEST_MAX:
        log.warning(f"Готово {len(ready)} из {POSTS_PER_DIGEST_MAX}: мало подходящих историй")
    return ready

# ─────────────────────────────────────────────
# B1 rewrite
# ─────────────────────────────────────────────

def _fmt_date(pub) -> str:
    if not pub:
        return "data nieznana"
    return (datetime.fromtimestamp(calendar.timegm(pub), timezone.utc)
            .astimezone(TIMEZONE).strftime("%d.%m.%Y"))


def build_b1_prompt(article: dict) -> str:
    pieces = article.get("_sources") or story_sources([article], article)
    lo, hi = target_length(facts_length(pieces))
    blocks = []
    for i, pc in enumerate(pieces, 1):
        block = f"[{i}] {pc['source']}, {_fmt_date(pc['published_parsed'])}\nTytuł: {pc['title']}"
        if pc["body"]:
            block += f"\n{pc['body']}"
        blocks.append(block)
    return (
        f"Post ukaże się: {datetime.now(TIMEZONE):%d.%m.%Y}. Przy źródłach są daty publikacji. "
        "Nie używaj słów „dziś”, „wczoraj”, „jutro” w znaczeniu ze źródeł – podaj dzień tygodnia albo datę.\n"
        f"Długość tekstu: {lo}-{hi} znaków (bez tytułu i słowniczka).\n\n"
        f"Przepisz na B1. Źródła ({len(pieces)}) – ta sama sprawa z różnych redakcji:\n\n"
        + "\n\n".join(blocks)
    )


def rewrite_to_b1(client: anthropic.Anthropic, article: dict) -> Optional[dict]:
    prompt = build_b1_prompt(article)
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


def format_post(b1: dict, sources: list[tuple[str, str]], pop_score: int = 0, author: str = "",
                position: Optional[tuple[int, int]] = None) -> str:
    """sources — [(название, url)], первым основной источник; повторы по названию убираются."""
    emoji     = b1.get("emoji") or "📰"
    number    = f"<b>{position[0]}/{position[1]}</b> · " if position else ""
    hot_badge = " 🔥" if pop_score >= 7 else (" 📈" if pop_score >= 5 else "")

    words = [s for s in (b1.get("slowniczek") or [])
             if isinstance(s, dict) and s.get("slowo") and s.get("znaczenie")][:5]
    slowniczek = "\n".join(
        f"• <b>{_e(s['slowo'])}</b> — {_e(s['znaczenie'])}" for s in words
    )

    return (
        f"{number}{_e(emoji)} <b>{_e(b1['tytul'])}</b>{hot_badge}\n\n"
        f"{_e(b1['tekst'])}\n\n"
        + (f"📖 <b>Słowniczek:</b>\n{slowniczek}\n\n" if slowniczek else "")
        + _sources_line(sources)
        + (f"✍️ Autor: {_e(author)}\n" if author else "")
        + "\n#polskiB1 #nauka_polskiego"
    )

MAX_SOURCE_LINKS = 4


def _sources_line(sources: list[tuple[str, str]]) -> str:
    uniq, seen = [], set()
    for name, url in sources:
        if name not in seen:
            seen.add(name)
            uniq.append((name, url))
    uniq = uniq[:MAX_SOURCE_LINKS]
    if len(uniq) == 1:
        name, url = uniq[0]
        return f'🔗 <a href="{_e(url)}">Przeczytaj oryginał — {_e(name)}</a>\n'
    links = " · ".join(f'<a href="{_e(url)}">{_e(name)}</a>' for name, url in uniq)
    return f"🔗 Źródła: {links}\n"


def format_header(items: list[dict], today: date_cls) -> str:
    """Пост-оглавление выпуска: «Top 5 tygodnia» и B1-заголовки по порядку."""
    week_start = today - timedelta(days=6)
    lines = "\n".join(
        f"{i}. {_e(b1.get('emoji') or '📰')} {_e(b1['tytul'])}"
        for i, b1 in enumerate(items, 1)
    )
    return (
        f"🗞 <b>Top {len(items)} tygodnia</b>\n"
        f"<i>Najważniejsze wiadomości: {week_start:%d.%m}–{today:%d.%m.%Y}</i>\n\n"
        f"{lines}\n\n"
        "Każda wiadomość – w osobnym poście poniżej, ze słowniczkiem.\n\n"
        "#polskiB1 #nauka_polskiego"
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
    if _env_flag("FEED_CHECK"):
        log.info("── FEED_CHECK: проверка лент (без Claude, без базы) ──")
        feed_check(RSS_FEEDS)
        return

    dry_run   = _env_flag("DRY_RUN")
    force_run = _env_flag("FORCE_RUN")

    anthropic_key = os.environ.get("ANTHROPIC_API_KEY", "")
    tg_token      = os.environ.get("TELEGRAM_BOT_TOKEN", "")
    tg_channel    = os.environ.get("TELEGRAM_CHANNEL_ID", "")

    publish_now = force_run or in_publish_window()
    mode = "выпуск" if publish_now else "сбор"
    log.info(f"── Polski B1 Bot: {mode}{' [DRY_RUN]' if dry_run else ''} ──")

    if publish_now and not dry_run and not all([anthropic_key, tg_token, tg_channel]):
        log.error("Не заданы переменные окружения (или используйте DRY_RUN=1)")
        raise SystemExit(1)

    db    = init_db(DB_PATH)
    today = warsaw_date()

    # 1. Сбор: при каждом запуске, без вызовов Claude
    fetched = fetch_articles(RSS_FEEDS)
    added = save_candidates(db, fetched)
    prune_candidates(db)
    total = db.execute("SELECT COUNT(*) FROM candidates").fetchone()[0]
    log.info(f"Из лент: {len(fetched)}, новых в базе: {added}, всего в базе: {total}")

    if not publish_now:
        return

    # 2. Выпуск
    if not force_run and digest_done(db, today, dry_run):
        log.info(f"Выпуск за {today} уже был. Пропуск.")
        return

    since = candidates_since(db, dry_run)
    # Фильтр анонсов и для уже накопленных статей (собранных до появления фильтра)
    articles = [a for a in load_candidates(db, since) if not is_promo(a["title"], a["body"])]
    log.info(f"Кандидатов с {since[:16]} UTC: {len(articles)}")
    if not articles:
        log.info("Нет новых статей. Завершение.")
        return

    if os.environ.get("TMP_STEM_DUMP", "1") == "1" and not anthropic_key:  # TEMP: tuning, revert
        import json as _j, popularity as _p, re as _re
        for a in articles:
            bs = sorted({w[:5] for w in _re.findall(r"\b\w{4,}\b", (a["body"] or "").lower())})
            print("STEMS\t" + _j.dumps({"s": a["source"], "t": a["title"], "ts": a["published_parsed"] and time.mktime(a["published_parsed"]), "b": bs}, ensure_ascii=False))

    stories = build_stories(articles)

    if not anthropic_key:
        # DRY_RUN без ключа: только проверка лент, без вызовов API
        log.info("DRY_RUN без ANTHROPIC_API_KEY: истории по популярности (без оценки ИИ)")
        for i, s in enumerate(sorted(stories, key=lambda a: a["_pop"], reverse=True), 1):
            sources = ", ".join(sorted({a["source"] for a in s["_story"]}))
            facts = facts_length(s["_sources"])
            lo, hi = target_length(facts)
            print(f"{i:>3}. pop={s['_pop']} [{sources}] {s['title']}\n     {s['url']}"
                  f"\n     фактов: {facts} симв. из {len(s['_sources'])} статей → пост {lo}–{hi} симв.")
            if len(s["_story"]) > 1:
                for a in s["_story"]:
                    if a is not s:
                        print(f"       · [{a['source']}] {a['title']}")
        return

    claude = anthropic.Anthropic(api_key=anthropic_key)

    # 3. Оцениваем важность и выбираем топ недели
    ranked = rank_stories(claude, limit_stories(stories))
    shortlist = build_shortlist(ranked)
    if not shortlist:
        log.info("Нет историй, прошедших порог важности.")
        return
    selected = select_top(claude, shortlist, POSTS_PER_DIGEST_MAX)
    backups  = [a for a in shortlist if a not in selected]

    # 4. Переписываем в B1 (до отправки: оглавлению нужны готовые заголовки)
    ready = prepare_digest(selected, backups, lambda a: rewrite_to_b1(claude, a))
    if not ready:
        log.error("Ни одну историю не удалось переписать. Выпуск отменён.")
        return

    n = len(ready)
    header = format_header([b1 for _, b1 in ready], datetime.now(TIMEZONE).date())
    posts = [
        (article, format_post(b1, [(pc["source"], pc["url"]) for pc in article["_sources"]],
                              pop_score=article["_pop"],
                              author=article.get("author", ""),
                              position=(i, n)))
        for i, (article, b1) in enumerate(ready, 1)
    ]

    # 5. Публикуем: оглавление, затем посты 1/N…N/N
    if dry_run:
        print(f"\n{'═' * 60}\n[DRY_RUN] Оглавление\n{'─' * 60}\n{header}\n{'═' * 60}")
        for article, post in posts:
            print(f"\n{'═' * 60}\n[DRY_RUN] score={article['_total_score']} "
                  f"rel={article['_rel']} pop={article['_pop']} | {article['_rel_reason']}\n"
                  f"{'─' * 60}\n{post}\n{'═' * 60}")
        # Пробный выпуск по расписанию тоже отмечаем: иначе второй запуск в окне
        # повторит его (и расходы), а следующий выпуск не сдвинет окно кандидатов.
        # Ручной пробный запуск (FORCE_RUN) расписание не трогает.
        if not force_run:
            mark_digest_done(db, today, dry_run=True)
        log.info(f"── Готово. Подготовлено (DRY_RUN): оглавление + {n} ──")
        return

    if send_to_telegram(tg_token, tg_channel, header):
        mark_digest_done(db, today)
    else:
        log.warning("Оглавление не отправлено, публикую посты без него")

    sent = 0
    for article, post in posts:
        log.info(f"Пауза {DELAY_BETWEEN_POSTS}с…")
        time.sleep(DELAY_BETWEEN_POSTS)
        if not send_to_telegram(tg_token, tg_channel, post):
            continue
        sent += 1
        mark_digest_done(db, today)  # повторная отметка безопасна (INSERT OR IGNORE)
        # Помечаем все статьи истории, чтобы копии из других источников не вышли позже
        for a in article["_story"]:
            mark_published(db, a["url"], a["title"],
                           relevance=article["_rel"], popularity=article["_pop"])
    log.info(f"── Готово. Опубликовано: {sent}/{n} ──")


if __name__ == "__main__":
    main()
