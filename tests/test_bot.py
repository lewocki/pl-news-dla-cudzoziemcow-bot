"""Тесты без сети и без ключей: Claude, RSS и Telegram подменяются."""

import html
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import bot          # noqa: E402
import popularity   # noqa: E402

BODY = "Treść artykułu. " * 20  # 320 символов > MIN_STORY_TEXT_LENGTH


def art(title, source, url=None, body=BODY):
    return {"title": title, "source": source, "url": url or f"https://{source}.pl/{abs(hash(title + source))}",
            "body": body, "author": "", "published_parsed": None}


# ── п.1: одна история из разных источников = один кандидат ──

def test_same_story_grouped_and_distinct_topics_kept():
    articles = [
        art("Nowe zasady karty pobytu dla cudzoziemców od stycznia", "Onet"),
        art("Karta pobytu: nowe zasady dla cudzoziemców", "TVN24"),
        art("Rząd zmienia zasady karty pobytu cudzoziemców", "RMF24", body=BODY * 2),
        art("Strajk w PKP Intercity. Pociągi stoją w całym kraju", "Onet"),
        art("Kurs złotego rośnie, euro tanieje", "Polsat News"),
    ]
    stories = popularity.group_stories(articles)
    assert len(stories) == 3
    sizes = sorted(len(s) for s in stories)
    assert sizes == [1, 1, 3]
    big = max(stories, key=len)
    assert popularity.cross_source_score(big) == 2
    assert popularity.pick_representative(big)["source"] == "RMF24"  # самый длинный текст


def test_polish_inflection_matches():
    a = art("Podatek od mieszkań wzrośnie w Warszawie", "Onet")
    b = art("Podatku od mieszkań nie będzie? Warszawa protestuje", "TVN24")
    assert len(popularity.group_stories([a, b])) == 1


def test_no_chaining_into_one_blob():
    # A~B (2 общих основы), B~C (2 общих), но A и C — разные темы и не должны слиться через B
    a = art("Ceny prądu rosną od lipca", "Onet")
    b = art("Ceny prądu i gazu w lipcu, rachunki gazowe", "TVN24")
    c = art("Rachunki gazowe: dostawca gazu zmienia umowy", "RMF24")
    stories = popularity.group_stories([a, b, c])
    assert not any(a in s and c in s for s in stories)


# ── п.2: HTML-экранирование ──

def test_format_post_escapes_html_and_markdown_chars():
    b1 = {"tytul": "Zmiany w <ZUS> & NFZ_*[test]", "tekst": "Tekst z _podkreśleniem_ i *gwiazdką* (nawias) [x]",
          "slowniczek": [{"slowo": "a<b", "znaczenie": "x & y"}] * 5 + [{"slowo": "szósty", "znaczenie": "nie"}],
          "emoji": "🏛"}
    url = 'https://example.pl/a_b(c)?x=1&y="2"'
    post = bot.format_post(b1, [("Onet", url)], pop_score=8, author="Jan <Kowalski>")
    assert "<ZUS>" not in post and "&lt;ZUS&gt;" in post
    assert 'href="https://example.pl/a_b(c)?x=1&amp;y=&quot;2&quot;"' in post
    assert post.count("• <b>") == 5 and "szósty" not in post
    assert "#nauka_polskiego" in post and "\\_" not in post
    # Только разрешённые Telegram теги
    tags = set(re.findall(r"</?([a-z]+)", post))
    assert tags <= {"b", "a"}
    # Текст восстанавливается без потерь
    assert html.unescape(post).count("_podkreśleniem_") == 1


def test_format_post_survives_bad_slowniczek():
    post = bot.format_post({"tytul": "T", "tekst": "X", "slowniczek": [{"slowo": "a"}, "zle", None]}, [("Onet", "https://x.pl")])
    assert "Słowniczek" not in post


def test_send_uses_html_and_no_preview(monkeypatch):
    sent = {}

    def fake_post(url, json, timeout):
        sent.update(json)
        return SimpleNamespace(json=lambda: {"ok": True})

    monkeypatch.setattr(bot.httpx, "post", fake_post)
    assert bot.send_to_telegram("TOKEN", "@chan", "<b>x</b>")
    assert sent["parse_mode"] == "HTML"
    assert sent["link_preview_options"] == {"is_disabled": True}


# ── п.3: время по Варшаве ──

@pytest.mark.parametrize("utc, expected", [
    ("2026-07-03T17:00:00", True),   # пятница, лето: 17 UTC = 19 Варшава
    ("2026-07-03T18:05:00", True),   # пятница, лето, опоздавший cron: 20:05
    ("2026-12-11T17:00:00", False),  # пятница, зима: 17 UTC = 18 Варшава
    ("2026-12-11T18:00:00", True),   # пятница, зима: 18 UTC = 19 Варшава
    ("2026-12-15T18:00:00", False),  # вторник — не день выпуска
    ("2026-12-11T20:00:00", False),  # 21:00 — поздно
    ("2026-07-01T17:00:00", False),  # среда — не день выпуска
    ("2026-12-12T18:00:00", False),  # суббота
])
def test_publish_window(utc, expected):
    now = datetime.fromisoformat(utc).replace(tzinfo=timezone.utc)
    assert bot.in_publish_window(now) is expected


def test_digest_guard(tmp_path):
    db = bot.init_db(str(tmp_path / "p.db"))
    assert not bot.digest_done(db, "2026-12-12")
    bot.mark_digest_done(db, "2026-12-12")
    assert bot.digest_done(db, "2026-12-12")


# ── Отбор топа недели: короткий список, редактор, замены ──

def _cands(rels):
    return [{"_rel": r, "_total_score": r * 2, "_pop": 0, "title": f"t{i}", "body": "",
             "source": "Onet", "published_parsed": None} for i, r in enumerate(rels)]


def test_shortlist_strong_only_when_enough():
    sl = bot.build_shortlist(_cands([9, 8, 8, 7, 7, 6, 5, 4]))
    assert [a["_rel"] for a in sl] == [9, 8, 8, 7, 7, 6]


def test_shortlist_adds_medium_when_few_strong():
    sl = bot.build_shortlist(_cands([9, 7, 5, 5, 4, 3, 2]))
    assert [a["_rel"] for a in sl] == [9, 7, 5, 5, 4]   # 3 и ниже — никогда


def test_shortlist_size(monkeypatch):
    assert len(bot.build_shortlist(_cands([9] * 50))) == 20
    monkeypatch.setattr(bot, "POSTS_PER_DIGEST_MAX", 10)
    assert len(bot.build_shortlist(_cands([9] * 50))) == 30


def test_prepare_digest_replaces_failed_rewrite():
    c = _cands([10, 9, 9, 8, 8, 7, 7, 6])
    selected, backups = c[:5], c[5:]
    ready = bot.prepare_digest(selected, backups,
                               lambda a: None if a["title"] == "t1" else {"tytul": a["title"]})
    assert [a["title"] for a, _ in ready] == ["t0", "t2", "t3", "t4", "t5"]


def test_prepare_digest_nothing_below_threshold():
    assert bot.build_shortlist(_cands([3, 2, 1])) == []


# ── п.5: платные материалы ──

@pytest.mark.parametrize("url, title, tags, expected", [
    ("https://tvn24.pl/premium/cos-ra123", "Tytuł", [], True),
    ("https://www.onet.pl/premium/x", "Tytuł", [], True),
    ("https://tvn24.pl/polska/x", "Raport TVN24+: kto zyska", [], True),
    ("https://wiadomosci.onet.pl/kraj/x", "Tytuł", [{"term": "Onet Premium"}], True),
    ("https://www.rmf24.pl/fakty/x", "Zwykła wiadomość", [{"term": "Polska"}], False),
])
def test_premium_filter(url, title, tags, expected):
    assert bot.is_premium({"tags": tags}, url, title) is expected


def test_wyborcza_removed():
    assert not any("wyborcza" in f["url"] for f in bot.RSS_FEEDS)


# ── п.9: Wykop без ключа не делает запросов ──

def test_wykop_disabled_without_key(monkeypatch):
    monkeypatch.delenv("WYKOP_KEY", raising=False)
    monkeypatch.delenv("WYKOP_SECRET", raising=False)
    monkeypatch.setattr(popularity, "_get_wykop_hot", lambda: pytest.fail("не должно быть запроса"))
    assert popularity.wykop_score([art("x y z", "Onet")]) == 0


def test_wykop_url_match_is_exact(monkeypatch):
    monkeypatch.setenv("WYKOP_KEY", "k")
    monkeypatch.setenv("WYKOP_SECRET", "s")
    hot = [{"title": "inne", "source": {"url": "https://www.onet.pl"}, "votes": {"up": 100}},
           {"title": "inne", "source": {"url": "https://tvn24.pl/a/b?utm=1"}, "votes": {"up": 100}}]
    monkeypatch.setattr(popularity, "_get_wykop_hot", lambda: hot)
    assert popularity.wykop_score([art("x", "Onet", url="https://www.onet.pl/kraj/1")]) == 0
    assert popularity.wykop_score([art("x", "TVN24", url="https://tvn24.pl/a/b")]) == 3


# ── DRY_RUN: полный прогон без отправки ──

class FakeClaude:
    """Подменяет anthropic.Anthropic: Haiku → оценка; Sonnet (beta) → выбор редактора или B1-пост.
    Редактор возвращает кандидатов в ОБРАТНОМ порядке, чтобы проверить, что порядок берётся от него."""

    def __init__(self, *a, **kw):
        self.calls = []
        self.messages = SimpleNamespace(create=self._relevance)
        self.beta = SimpleNamespace(messages=SimpleNamespace(create=self._rewrite))

    @staticmethod
    def _resp(text):
        return SimpleNamespace(stop_reason="end_turn",
                               content=[SimpleNamespace(type="thinking", thinking=""),
                                        SimpleNamespace(type="text", text=text)])

    def _relevance(self, **kw):
        self.calls.append(kw["model"])
        title = kw["messages"][0]["content"]
        score = 9 if "pobytu" in title else (7 if "PKP" in title else 2)
        return self._resp(json.dumps({"score": score, "reason": "test"}))

    def _rewrite(self, **kw):
        self.calls.append(kw["model"])
        content = kw["messages"][0]["content"]
        if content.startswith("Kandydaci:"):
            self.calls.append("editor")
            n = content.count("\n[") + 1
            return self._resp(json.dumps({"wybrane": list(range(n, 0, -1)), "uzasadnienie": "test"}))
        title = content.split("Tytuł: ", 1)[1].split("\n", 1)[0]
        return self._resp("```json\n" + json.dumps({
            "tytul": f"B1: {title} _*", "tekst": "Akapit [1] (test).",
            "slowniczek": [{"slowo": f"s{i}", "znaczenie": "z"} for i in range(5)], "emoji": "🏛"}) + "\n```")


def test_dry_run_end_to_end(monkeypatch, tmp_path, capsys):
    entries = {
        "Onet":  [("Nowe zasady karty pobytu dla cudzoziemców", "https://onet.pl/1"),
                  ("Strajk w PKP: pociągi stoją", "https://onet.pl/2"),
                  ("Plotki o celebrytach z wakacji", "https://onet.pl/3")],
        "TVN24": [("Karta pobytu: nowe zasady dla cudzoziemców", "https://tvn24.pl/1"),
                  ("Raport TVN24+: tajemnice", "https://tvn24.pl/premium/2")],
    }

    def fake_parse(url):
        name = next(f["name"] for f in bot.RSS_FEEDS if f["url"] == url)
        return SimpleNamespace(entries=[
            {"title": t, "link": l, "summary": BODY, "published_parsed": time.gmtime()}
            for t, l in entries.get(name, [])])

    fake = FakeClaude()
    monkeypatch.setattr(bot, "parse_feed", fake_parse)
    monkeypatch.setattr(bot.anthropic, "Anthropic", lambda **kw: fake)
    monkeypatch.setattr(bot.httpx, "post", lambda *a, **k: pytest.fail("Telegram в DRY_RUN"))
    monkeypatch.setattr(bot.time, "sleep", lambda s: None)
    monkeypatch.setattr(bot, "DB_PATH", str(tmp_path / "p.db"))
    monkeypatch.setenv("DRY_RUN", "1")
    monkeypatch.setenv("FORCE_RUN", "1")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake-key-for-tests")
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("WYKOP_KEY", raising=False)

    bot.main()
    out = capsys.readouterr().out

    # оглавление + 2 поста (rel=9 и rel=7; rel=2 ниже порога)
    assert out.count("[DRY_RUN]") == 3
    assert "Top 2 tygodnia" in out
    assert "B1: Strajk w PKP: pociągi stoją _*" in out  # спецсимволы не ломают пост
    # порядок — от редактора (обратный): PKP первым, в оглавлении и в постах
    assert out.index("1. 🏛 B1: Strajk") < out.index("2. 🏛 B1:")
    assert out.index("<b>1/2</b> · 🏛 <b>B1: Strajk") < out.index("<b>2/2</b>")
    assert fake.calls.count("editor") == 1
    assert "premium" not in out
    assert fake.calls.count("claude-haiku-5-5") == 3   # 3 истории, а не 4 статьи
    db = bot.init_db(bot.DB_PATH)
    assert db.execute("SELECT COUNT(*) FROM published").fetchone()[0] == 0
    assert not db.execute("SELECT COUNT(*) FROM digests").fetchone()[0]


def test_dry_run_without_key_lists_stories(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(bot, "parse_feed", lambda url: SimpleNamespace(entries=[
        {"title": "Kurs złotego rośnie", "link": url + "/1", "summary": BODY}]))
    monkeypatch.setattr(bot.anthropic, "Anthropic", lambda **kw: pytest.fail("нет ключа — нет API"))
    monkeypatch.setattr(bot, "DB_PATH", str(tmp_path / "p.db"))
    for k in ("ANTHROPIC_API_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHANNEL_ID"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("DRY_RUN", "1")
    monkeypatch.setenv("FORCE_RUN", "1")
    bot.main()
    assert "Kurs złotego rośnie" in capsys.readouterr().out


def test_live_mode_requires_keys(monkeypatch):
    for k in ("ANTHROPIC_API_KEY", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHANNEL_ID", "DRY_RUN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("FORCE_RUN", "1")
    with pytest.raises(SystemExit):
        bot.main()


# ── Накопление между выпусками ──

def _dt(iso):
    return datetime.fromisoformat(iso).replace(tzinfo=timezone.utc)


def test_candidates_accumulate_between_digests(tmp_path):
    db = bot.init_db(str(tmp_path / "p.db"))
    a1 = art("Stara wiadomość z soboty", "Onet", url="https://onet.pl/old")
    a2 = art("Wiadomość z poniedziałku", "TVN24", url="https://tvn24.pl/mon")
    assert bot.save_candidates(db, [a1], now=_dt("2026-12-12T10:00:00")) == 1
    assert bot.save_candidates(db, [a1], now=_dt("2026-12-12T13:00:00")) == 0  # повтор из ленты
    # выпуск в пятницу 11.12 вечером — статьи после него идут в следующий
    bot.mark_digest_done(db, "2026-12-11", now=_dt("2026-12-11T18:10:00"))
    bot.save_candidates(db, [a2], now=_dt("2026-12-14T09:00:00"))
    since = bot.candidates_since(db, dry_run=False, now=_dt("2026-12-15T18:00:00"))
    assert sorted(a["url"] for a in bot.load_candidates(db, since)) == ["https://onet.pl/old", "https://tvn24.pl/mon"]
    # опубликованные не возвращаются
    bot.mark_published(db, "https://onet.pl/old", "x")
    assert [a["url"] for a in bot.load_candidates(db, since)] == ["https://tvn24.pl/mon"]


def test_candidates_before_last_digest_excluded(tmp_path):
    db = bot.init_db(str(tmp_path / "p.db"))
    bot.save_candidates(db, [art("Przed wydaniem", "Onet", url="https://onet.pl/1")], now=_dt("2026-12-15T15:00:00"))
    bot.mark_digest_done(db, "2026-12-15", now=_dt("2026-12-15T18:05:00"))
    bot.save_candidates(db, [art("Po wydaniu", "Onet", url="https://onet.pl/2")], now=_dt("2026-12-16T09:00:00"))
    since = bot.candidates_since(db, dry_run=False, now=_dt("2026-12-18T18:00:00"))
    assert [a["url"] for a in bot.load_candidates(db, since)] == ["https://onet.pl/2"]


def test_candidate_age_limit_and_prune(tmp_path):
    db = bot.init_db(str(tmp_path / "p.db"))
    bot.save_candidates(db, [art("Bardzo stara", "Onet", url="https://onet.pl/old")], now=_dt("2026-12-01T10:00:00"))
    since = bot.candidates_since(db, dry_run=False, now=_dt("2026-12-15T18:00:00"))  # выпусков не было
    assert bot.load_candidates(db, since) == []
    bot.prune_candidates(db, now=_dt("2026-12-20T00:00:00"))
    assert db.execute("SELECT COUNT(*) FROM candidates").fetchone()[0] == 0


def test_dry_run_digests_do_not_block_live(tmp_path):
    db = bot.init_db(str(tmp_path / "p.db"))
    bot.mark_digest_done(db, "2026-12-15", dry_run=True)
    assert bot.digest_done(db, "2026-12-15", dry_run=True)
    assert not bot.digest_done(db, "2026-12-15", dry_run=False)
    assert bot.last_digest_at(db, dry_run=False) is None


def test_published_parsed_roundtrip(tmp_path):
    db = bot.init_db(str(tmp_path / "p.db"))
    a = art("Z datą", "Onet", url="https://onet.pl/d")
    a["published_parsed"] = time.gmtime(1765800000)
    bot.save_candidates(db, [a])
    loaded = bot.load_candidates(db, "2000-01-01")[0]
    assert time.mktime(loaded["published_parsed"]) == time.mktime(a["published_parsed"])


def test_limit_stories_keeps_most_popular(monkeypatch):
    monkeypatch.setattr(bot, "MAX_STORIES_TO_SCORE", 2)
    stories = [{"_pop": p, "_story": [1]} for p in (0, 3, 1)]
    assert [s["_pop"] for s in bot.limit_stories(stories)] == [3, 1]


_ORIG_WINDOW = bot.in_publish_window


def _run_main(monkeypatch, tmp_path, now_iso, entries, fake=None):
    """main() «в момент now_iso» (для проверки дня/часа) с подменённой лентой и Claude."""
    monkeypatch.setattr(bot, "in_publish_window", lambda now=None: _ORIG_WINDOW(_dt(now_iso)))
    monkeypatch.setattr(bot, "warsaw_date",
                        lambda now=None: _dt(now_iso).astimezone(bot.TIMEZONE).date().isoformat())
    first_feed = bot.RSS_FEEDS[0]["url"]
    monkeypatch.setattr(bot, "parse_feed", lambda url: SimpleNamespace(entries=[
        {"title": t, "link": l, "summary": BODY} for t, l in entries] if url == first_feed else []))
    monkeypatch.setattr(bot.anthropic, "Anthropic",
                        lambda **kw: fake if fake else pytest.fail("Claude не должен вызываться"))
    monkeypatch.setattr(bot.httpx, "post", lambda *a, **k: pytest.fail("Telegram в DRY_RUN"))
    monkeypatch.setattr(bot, "DB_PATH", str(tmp_path / "p.db"))
    for k in ("FORCE_RUN", "TELEGRAM_BOT_TOKEN", "TELEGRAM_CHANNEL_ID", "WYKOP_KEY"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("DRY_RUN", "1")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake-key-for-tests")
    bot.main()


def test_collect_then_publish_then_skip(monkeypatch, tmp_path, capsys):
    # Среда: только сбор, Claude не вызывается
    _run_main(monkeypatch, tmp_path, "2026-12-16T10:00:00",
              [("Nowe zasady karty pobytu dla cudzoziemców", "https://onet.pl/1")])
    assert "[DRY_RUN]" not in capsys.readouterr().out
    # Четверг: ещё сбор
    _run_main(monkeypatch, tmp_path, "2026-12-17T10:00:00",
              [("Strajk w PKP: pociągi stoją", "https://onet.pl/2")])
    # Пятница 19:00: выпуск из накопленного за неделю (лента уже пустая)
    fake = FakeClaude()
    _run_main(monkeypatch, tmp_path, "2026-12-18T18:00:00", [], fake=fake)
    out = capsys.readouterr().out
    assert out.count("[DRY_RUN]") == 3  # оглавление + 2 поста
    assert fake.calls.count("claude-haiku-5-5") == 2
    # Пятница 19:30: повторный запуск в окне выпуск не повторяет
    fake2 = FakeClaude()
    _run_main(monkeypatch, tmp_path, "2026-12-18T18:30:00", [], fake=fake2)
    assert fake2.calls == [] and "[DRY_RUN]" not in capsys.readouterr().out


def test_rewrite_prompt_has_original_date():
    fake = FakeClaude()
    captured = {}
    orig = fake._rewrite
    fake.beta.messages.create = lambda **kw: captured.update(kw) or orig(**kw)
    a = art("Tytuł", "Onet")
    a["published_parsed"] = time.gmtime(datetime(2026, 12, 12, 10, tzinfo=timezone.utc).timestamp())
    assert bot.rewrite_to_b1(fake, a)["tytul"]
    prompt = captured["messages"][0]["content"]
    assert "[1] Onet, 12.12.2026" in prompt and "dziś" in prompt


def test_coverage_replaces_freshness():
    story = [art("Karta pobytu zmiany zasad", s) for s in ("Onet", "TVN24", "RMF24")]
    pop = popularity.score_story(story[0], story, use_wykop=False)
    assert pop["coverage"] == 1 and pop["cross_source"] == 2 and pop["total"] == 3
    assert "freshness" not in pop


def test_top10_setting(monkeypatch):
    monkeypatch.setattr(bot, "POSTS_PER_DIGEST_MAX", 10)
    c = _cands([9] * 30)
    ready = bot.prepare_digest(c[:10], c[10:], lambda a: {"tytul": a["title"]})
    assert len(ready) == 10


def test_select_top_falls_back_on_bad_answer():
    class Bad(FakeClaude):
        def _rewrite(self, **kw):
            return self._resp("nie wiem")
    c = _cands([9, 8, 7, 6, 6, 6])
    assert bot.select_top(Bad(), c, 3) == c[:3]


def test_select_top_ignores_invalid_ids():
    class Odd(FakeClaude):
        def _rewrite(self, **kw):
            return self._resp(json.dumps({"wybrane": [99, 2, 2, "x", 4]}))
    c = _cands([9, 8, 7, 6, 6, 6])
    assert [a["title"] for a in bot.select_top(Odd(), c, 3)] == ["t1", "t3"]


def test_header_format():
    from datetime import date
    h = bot.format_header([{"tytul": "A <b>", "emoji": "🏛"}, {"tytul": "B"}], date(2026, 12, 18))
    assert "Top 2 tygodnia" in h and "12.12–18.12.2026" in h
    assert "1. 🏛 A &lt;b&gt;" in h and "2. 📰 B" in h


def test_live_publish_order_and_marks(monkeypatch, tmp_path):
    sent = []
    monkeypatch.setattr(bot.httpx, "post", lambda url, json, timeout:
                        sent.append(json["text"]) or SimpleNamespace(json=lambda: {"ok": True}))
    monkeypatch.setattr(bot.time, "sleep", lambda s: None)
    monkeypatch.setattr(bot, "parse_feed", lambda url: SimpleNamespace(entries=[
        {"title": "Nowe zasady karty pobytu", "link": "https://onet.pl/1", "summary": BODY},
        {"title": "Strajk w PKP: pociągi stoją", "link": "https://onet.pl/2", "summary": BODY},
    ] if url == bot.RSS_FEEDS[0]["url"] else []))
    fake = FakeClaude()
    monkeypatch.setattr(bot.anthropic, "Anthropic", lambda **kw: fake)
    monkeypatch.setattr(bot, "DB_PATH", str(tmp_path / "p.db"))
    monkeypatch.delenv("DRY_RUN", raising=False)
    monkeypatch.setenv("FORCE_RUN", "1")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake")
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "fake")
    monkeypatch.setenv("TELEGRAM_CHANNEL_ID", "@fake")
    bot.main()
    assert len(sent) == 3 and sent[0].startswith("🗞 <b>Top 2 tygodnia</b>")
    assert sent[1].startswith("<b>1/2</b>") and sent[2].startswith("<b>2/2</b>")
    db = bot.init_db(bot.DB_PATH)
    assert db.execute("SELECT COUNT(*) FROM published").fetchone()[0] == 2
    assert db.execute("SELECT COUNT(*) FROM digests WHERE dry_run = 0").fetchone()[0] == 1


def test_feed_check_stats_no_claude_no_db(monkeypatch, tmp_path, capsys):
    entries = [{"title": f"T{i}", "link": f"https://onet.pl/{i}", "summary": "x" * n}
               for i, n in enumerate((150, 250, 450, 800))]
    entries.append({"title": "P", "link": "https://tvn24.pl/premium/1",
                    "content": [{"value": "<p>" + "y" * 600 + "</p>"}]})
    monkeypatch.setattr(bot, "parse_feed", lambda url: SimpleNamespace(
        entries=entries if url == bot.RSS_FEEDS[0]["url"] else [], get=lambda k, d=None: d))
    monkeypatch.setattr(bot.anthropic, "Anthropic", lambda **kw: pytest.fail("Claude в FEED_CHECK"))
    monkeypatch.setattr(bot, "DB_PATH", str(tmp_path / "p.db"))
    monkeypatch.setenv("FEED_CHECK", "1")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "fake")
    bot.main()
    out = capsys.readouterr().out
    assert "записей: 5" in out and "content=1 summary=4" in out
    assert ">=200: 4/5" in out and ">=500: 2/5" in out
    assert "платных (по нашим признакам): 1" in out
    assert not (tmp_path / "p.db").exists()


# ── Анонсы телепередач ──

@pytest.mark.parametrize("title, body", [
    ('Prof. Antoni Dudek "Gościu Wydarzeń". Oglądaj od godz. 19:15',
     "W programie Gość Wydarzeń Marek Tejchman porozmawia z politologiem prof. Antonim Dudkiem. "
     "Oglądaj od 19:15 w Polsacie, Polsat News, polsatnews.pl lub Interii."),
    ('Dr Łukasz Adamski w programie "Najważniejsze pytania" [OGLĄDAJ]', "Rozmowa o Ukrainie."),
    ("Debata o budżecie", "Zapraszamy do oglądania transmisji."),
])
def test_promo_detected(title, body):
    assert bot.is_promo(title, body)


@pytest.mark.parametrize("title, body", [
    ("Zmiany w programie Czyste Powietrze", "Rząd zmienia zasady dotacji od stycznia."),
    ("Minister w rozmowie na antenie RMF FM", "Minister zapowiedział nowe przepisy od godz. 6:00."),
    ("Rekordowa oglądalność finału", "Mecz oglądało 10 mln widzów."),
])
def test_regular_news_not_promo(title, body):
    assert not bot.is_promo(title, body)


def test_promo_skipped_in_fetch(monkeypatch):
    promo = ('Prof. Antoni Dudek "Gościu Wydarzeń". Oglądaj od godz. 19:15', "https://polsatnews.pl/p")
    monkeypatch.setattr(bot, "parse_feed", lambda url: SimpleNamespace(entries=[
        {"title": promo[0], "link": promo[1], "summary": BODY},
        {"title": "Strajk w PKP", "link": "https://polsatnews.pl/n", "summary": BODY},
    ] if url == bot.RSS_FEEDS[0]["url"] else []))
    assert [a["title"] for a in bot.fetch_articles(bot.RSS_FEEDS)] == ["Strajk w PKP"]


# ── Объединение статей истории и гибкая длина поста ──

ONET_ATAK = ("W sobotę wieczorem Rosja ponownie zaatakowała Ukrainę. \"Sytuacja jest monitorowana. "
             "Podniesiono gotowość Systemu Obrony Powietrznej RP\" — głosi komunikat Rządowego Centrum Bezpieczeństwa.")
POLSAT_ATAK = ("Dowództwo Operacyjne Rodzajów Sił Zbrojnych poinformowało o uruchomieniu sił w związku z aktywnością "
               "lotnictwa dalekiego zasięgu Federacji Rosyjskiej. Działania mają charakter prewencyjny i są ukierunkowane "
               "na zabezpieczenie polskiej przestrzeni powietrznej, zwłaszcza w rejonach przygranicznych. "
               "Po około godzinie wojsko zakończyło działania.")


def _atak_story():
    return [
        art('Atak Rosji na Ukrainę. Polska uruchomiła "niezbędne siły i środki"', "Onet",
            url="https://onet.pl/atak", body=ONET_ATAK),
        art("Atak Rosji na Ukrainę. Pilny komunikat DORSZ, wojsko uruchomiło siły", "Polsat News",
            url="https://polsatnews.pl/atak", body=POLSAT_ATAK),
        art("Atak Rosji na Ukrainę. Polska poderwała myśliwce", "RMF24",
            url="https://rmf24.pl/atak", body="Atak Rosji na Ukrainę. Polska poderwała myśliwce"),
    ]


@pytest.fixture
def loose_grouping(monkeypatch):
    # Эти тесты проверяют объединение текстов истории, а не порог группировки
    monkeypatch.setattr(popularity, "STORY_SIMILARITY", 0.1)


def test_real_story_merged_from_short_leads(loose_grouping):
    articles = _atak_story()
    assert len(popularity.group_stories(articles)) == 1
    [rep] = bot.build_stories(articles)
    assert len(ONET_ATAK) < bot.MIN_STORY_TEXT_LENGTH          # по отдельности Onet бы не прошёл
    assert bot.facts_length(rep["_sources"]) == len(ONET_ATAK) + len(POLSAT_ATAK)
    assert [p["source"] for p in rep["_sources"]] == ["Polsat News", "Onet", "RMF24"]
    assert rep["_sources"][2]["body"] == ""                    # у RMF24 только заголовок
    assert rep["_pop"] >= 3                                    # RMF24 считается в популярности


def test_title_only_story_dropped():
    rmf = art("Polska poderwała myśliwce. Komunikat DORSZ", "RMF24", body="Polska poderwała myśliwce. Komunikat DORSZ")
    assert bot.build_stories([rmf]) == []


def test_story_sources_dedupe_and_cap(monkeypatch):
    same = art("Kurs złotego rośnie mocno", "Onet", url="https://onet.pl/z", body="x" * 400)
    copy = art("Kurs złotego rośnie mocno dziś", "TVN24", url="https://tvn24.pl/z", body="x" * 400)
    other = art("Złoty rośnie mocno kurs", "Polsat News", url="https://p.pl/z", body="y" * 400)
    pieces = bot.story_sources([same, copy, other], same)
    assert [p["body"] != "" for p in pieces] == [True, False, True]  # одинаковый текст TVN24 не дублируется
    monkeypatch.setattr(bot, "MAX_SOURCES_TEXT", 500)
    assert bot.facts_length(bot.story_sources([same, other], same)) == 400


@pytest.mark.parametrize("facts, expected", [
    (300, (250, 350)), (580, (430, 580)), (650, (500, 650)), (2000, (550, 700)),
])
def test_target_length(facts, expected):
    assert bot.target_length(facts) == expected


def test_b1_prompt_has_all_sources_and_length(loose_grouping):
    [rep] = bot.build_stories(_atak_story())
    prompt = bot.build_b1_prompt(rep)
    assert "Źródła (3)" in prompt and "[1] Polsat News" in prompt and "[2] Onet" in prompt
    assert "Długość tekstu: 380-530 znaków" in prompt   # фактов 187 + 343 = 530
    assert ONET_ATAK in prompt and POLSAT_ATAK in prompt
    assert "Nie dodawaj faktów" in bot.SYSTEM_PROMPT and "500-700" not in bot.SYSTEM_PROMPT


def test_post_links_all_sources():
    b1 = {"tytul": "T", "tekst": "X"}
    multi = bot.format_post(b1, [("Polsat News", "https://p.pl/1"), ("Onet", "https://o.pl/1"),
                                 ("Onet", "https://o.pl/2")])
    assert '🔗 Źródła: <a href="https://p.pl/1">Polsat News</a> · <a href="https://o.pl/1">Onet</a>\n' in multi
    single = bot.format_post(b1, [("Onet", "https://o.pl/1")])
    assert '🔗 <a href="https://o.pl/1">Przeczytaj oryginał — Onet</a>' in single


def test_fetch_keeps_short_entries_and_all_of_them(monkeypatch):
    entries = [{"title": f"Krótka wiadomość {i}", "link": f"https://rmf24.pl/{i}", "summary": f"Krótka wiadomość {i}"}
               for i in range(50)]
    monkeypatch.setattr(bot, "parse_feed", lambda url: SimpleNamespace(
        entries=entries if url == bot.RSS_FEEDS[0]["url"] else []))
    assert len(bot.fetch_articles(bot.RSS_FEEDS)) == 50


def test_parse_feed_timeout_and_errors(monkeypatch):
    seen = {}

    def slow(url, timeout, **kw):
        seen["timeout"] = timeout
        raise bot.httpx.ConnectTimeout("timed out")

    monkeypatch.setattr(bot.httpx, "get", slow)
    feed = bot.parse_feed("https://www.polsatnews.pl/rss/wszystkie.xml")
    assert seen["timeout"] == bot.FEED_TIMEOUT and feed.entries == [] and feed.get("bozo")

    rss = b"""<?xml version="1.0"?><rss version="2.0"><channel><title>T</title>
      <item><title>Wiadomosc</title><link>https://x.pl/1</link><description>Tekst</description></item>
    </channel></rss>"""
    monkeypatch.setattr(bot.httpx, "get", lambda url, timeout, **kw: SimpleNamespace(content=rss, status_code=200))
    feed = bot.parse_feed("https://x.pl/rss")
    assert feed["status"] == 200 and feed.entries[0].title == "Wiadomosc"


# ── Группировка по TF-IDF: одни и те же люди ≠ одна история ──

def _week_batch():
    return [
        art("Media ujawniają szczegóły rozmowy Donalda Trumpa z Wołodymyrem Zełenskim", "Onet",
            body="Prezydent USA miał podnieść głos podczas napiętej rozmowy telefonicznej. Chodziło o plan pokojowy i terytoria."),
        art("Napięta rozmowa prezydentów USA i Ukrainy. Trump miał podnieść głos", "RMF24",
            body="Podczas rozmowy telefonicznej Trump podniósł głos na Zełenskiego. Spór dotyczył planu pokojowego i terytoriów."),
        art("Wołodymyr Zełenski rozmawiał z Donaldem Tuskiem", "Onet",
            body="Premier i prezydent Ukrainy omówili akcesję Ukrainy do Unii Europejskiej oraz dostawy energii."),
        art("Donald Trump podpisał prowizorium budżetowe. USA uniknęły shutdownu", "Onet",
            body="Kongres przyjął ustawę o tymczasowym finansowaniu rządu federalnego. Shutdown nie nastąpi."),
        art("Tragiczny wypadek autokaru w Niemczech. Polskie MSZ o ofiarach", "Onet",
            body="Autokar Flixbus przewrócił się na autostradzie w Bawarii. Nie żyją dwie osoby, wśród ofiar nie ma Polaków."),
        art("Wypadek Flixbusa w Niemczech. Ofiary śmiertelne", "RMF24",
            body="W Bawarii przewrócił się autokar Flixbus jadący przez Polskę. Dwie osoby nie żyją, kilkanaście jest rannych."),
        art("Tragiczny wypadek na Podlasiu. Zderzenie autokaru z osobówką", "Polsat News",
            body="Pod Białymstokiem samochód osobowy zderzył się z autokarem. Kierowca osobówki zginął na miejscu."),
        art("Putin: wprowadziliśmy do służby pocisk nuklearny Sarmat", "RMF24",
            body="Rosja wprowadziła do służby międzykontynentalny pocisk Sarmat, ogłosił Władimir Putin."),
        art("Nowy pocisk w arsenale Rosji. Putin o Sarmacie", "Polsat News",
            body="Władimir Putin ogłosił, że pocisk nuklearny Sarmat wszedł do służby w rosyjskiej armii."),
        art("Kurs złotego rośnie, euro tanieje", "TVN24", body="Złoty umacnia się wobec euro i dolara po decyzji RPP."),
    ]


def _together(stories, *titles):
    return any(all(any(a["title"].startswith(t) for a in s) for t in titles) for s in stories)


def test_grouping_same_people_different_events_not_merged():
    stories = popularity.group_stories(_week_batch())
    assert not _together(stories, "Media ujawniają", "Wołodymyr Zełenski rozmawiał")  # Trump≠Tusk
    assert not _together(stories, "Media ujawniają", "Donald Trump podpisał")        # Trump: разговор≠бюджет
    assert not _together(stories, "Tragiczny wypadek autokaru", "Tragiczny wypadek na Podlasiu")


def test_grouping_same_event_from_different_outlets_merged():
    stories = popularity.group_stories(_week_batch())
    assert _together(stories, "Media ujawniają", "Napięta rozmowa")
    assert _together(stories, "Tragiczny wypadek autokaru", "Wypadek Flixbusa")
    assert _together(stories, "Putin: wprowadziliśmy", "Nowy pocisk")
