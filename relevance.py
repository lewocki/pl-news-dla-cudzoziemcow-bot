"""
relevance.py — оценка важности новости
=======================================
Claude оценивает, насколько новость важна для Польши и людей, которые там
живут (1–10). Не «польза для экспата», а общая значимость: выпуск — главное
за неделю для тех, кто учит польский.
Это дешевле и умнее keyword-фильтров: Claude понимает контекст.

Модель: Claude Haiku 5.5 (самая дешёвая, задача простая). Оценивается только
заголовок + начало текста, одна статья на историю.

Использование в bot.py:
  from relevance import relevance_score
  score = relevance_score(client, article)
  if score < RELEVANCE_THRESHOLD:
      continue
"""

import logging
import json

RELEVANCE_MODEL = "claude-haiku-5-5"

log = logging.getLogger("b1bot.relevance")

# ─────────────────────────────────────────────
# Промпт оценки важности
# ─────────────────────────────────────────────

RELEVANCE_SYSTEM = """Jesteś redaktorem tygodniowego przeglądu najważniejszych wiadomości z Polski.
Czytelnicy to dorośli, którzy uczą się języka polskiego i chcą wiedzieć, co ważnego dzieje się w Polsce.

Oceń WAGĘ wiadomości w skali 1-10: jak bardzo ta wiadomość jest ważna dla Polski i ludzi, którzy tu mieszkają.

WYSOKA WAGA (7-10):
- Decyzje, które zmieniają życie wielu ludzi: nowe prawo, podatki, ceny, zdrowie, szkoły, transport, praca
- Najważniejsze wydarzenia polityczne w kraju: wybory, rząd, Sejm, prezydent (decyzje, nie kłótnie)
- Gospodarka: inflacja, kurs złotego, stopy procentowe, duże firmy i rynek pracy
- Ważne wydarzenia na świecie, które dotyczą Polski: wojna w Ukrainie, Unia Europejska, NATO, sąsiedzi
- Katastrofy, ostrzeżenia, zagrożenia dla zdrowia i bezpieczeństwa
- Wydarzenia, o których mówi cała Polska (także kultura, nauka, sport – tylko naprawdę wielkie)

NISKA WAGA (1-3):
- Kłótnie polityków bez skutków, plotki, sensacje, celebryci
- Zwykłe wyniki sportowe
- Drobne wiadomości lokalne
- Reklamy, promocje, poradniki, horoskopy
- Wypadki bez szerszego znaczenia

ŚREDNIA WAGA (4-6): wszystko pomiędzy

Odpowiedz TYLKO jako JSON:
{"score": 7, "reason": "krótkie uzasadnienie po rosyjsku (1 zdanie)"}"""


def relevance_score(client, article: dict) -> dict:
    """
    Оценивает важность новости (1–10).

    Принимает:
      client   — anthropic.Anthropic instance
      article  — dict с полями title, body, source

    Возвращает:
      {"score": 7, "reason": "Сейм принял закон о ..."}
    """
    # Используем только заголовок + начало текста — дешевле
    snippet = article.get("body", "")[:300].strip()
    prompt = f"Tytuł: {article['title']}\n\nFragment: {snippet}"

    try:
        response = client.messages.create(
            model=RELEVANCE_MODEL,
            max_tokens=300,
            # Классификация: размышления не нужны (на Haiku 5.5 они включены по умолчанию)
            thinking={"type": "disabled"},
            system=RELEVANCE_SYSTEM,
            messages=[{"role": "user", "content": prompt}],
        )
        if response.stop_reason == "refusal":
            log.warning(f"[Relevance] Модель отказалась оценивать: {article['title'][:50]}")
            return {"score": 5, "reason": "отказ модели"}
        raw = "".join(b.text for b in response.content if b.type == "text").strip()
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
