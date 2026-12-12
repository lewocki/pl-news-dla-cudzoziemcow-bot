"""
relevance.py — оценка полезности новости для IT-экспата в Польше
================================================================
Использует Claude API для оценки релевантности от 1 до 10.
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
- Ważne wydarzenia polityczne wpływające na diasporę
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
