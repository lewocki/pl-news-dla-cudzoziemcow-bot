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
