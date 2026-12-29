# Photo → Telegram Premium Custom Emoji

Асинхронный Telegram-бот на Python 3.12–3.13 и aiogram 3.x. Создаёт Custom Emoji из фото, GIF, видео и стикеров, собирает фото-мозаики и импортирует обычные стикерпаки (`WEBP`, `TGS`, `WEBM`) через официальный Bot API.

## Возможности

- **Фото и документы (`PNG`, `JPEG`, `WEBP`)** — автоматическое вписывание в 100×100 с сохранением пропорций, опциональное локальное удаление фона (`rembg`), редактор (масштаб 0.5–1.5×, отступы 0–20 px, обводка 0–5 px, крупный план лица для мемов) и пакетная обработка альбомов до 10 фото.
- **GIF и видео (`GIF`, `MP4`, `MOV`, `WEBM`)** — конвертация через FFmpeg в VP9 WEBM 100×100, без звука, до 3 секунд и 256 КиБ, с выбором нужного фрагмента.
- **Импорт стикерпаков** — конвертация наборов по ссылке `https://t.me/addstickers/<name>` (статичные `WEBP`, векторные `TGS` 512×512 до 64 КиБ, видео `WEBM`) с контрольными точками, отменой и восстановлением после перезапуска.
- **Мозаика из фото** — нарезка изображения в сетку Custom Emoji (от 2×2 до 10×10, до 100 ячеек) с дедупликацией одинаковых фрагментов. Подробнее: [docs/mosaic.md](docs/mosaic.md).
- **Управление наборами** — создание, пополнение, переименование, выборочное удаление эмодзи, очистка и удаление наборов, история обработок.
- **Очередь задач** — персистентная SQLite-очередь с изоляцией CPU-операций в дочерних процессах, отменой, лимитами RAM/диска и админ-командами (`/queue_stats`, `/queue_pause`, `/queue_resume`).

## Быстрый запуск

### Локально

1. Создайте бота через [@BotFather](https://t.me/BotFather) и получите токен.
2. Установите FFmpeg (с кодеком `libvpx-vp9`) и FFprobe в `PATH`, либо укажите `FFMPEG_PATH` и `FFPROBE_PATH` в `.env`.
3. Скопируйте `.env.example` в `.env` и заполните `BOT_TOKEN`.
4. Установите зависимости и запустите бота:

Linux / macOS:

```bash
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.lock
cp .env.example .env
.venv/bin/python -m bot
```

Windows (PowerShell):

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.lock
Copy-Item .env.example .env
.\.venv\Scripts\python.exe -m bot
```

Бот работает через long polling, публичный сервер и webhook не требуются. Не запускайте несколько экземпляров с одним токеном и одной SQLite-базой.

### Docker

```bash
cp .env.example .env
# Заполните BOT_TOKEN в .env
docker compose up -d --build
docker compose logs -f bot
```

- Образ уже включает FFmpeg и работает от непривилегированного пользователя (`UID 10001`), без открытых портов наружу.
- SQLite, кэш и модели хранятся в именованном томе `bot-data` (`/app/data`). Остановка через `docker compose down` сохраняет том (не используйте `-v`, если данные нужны).
- При первом удалении фона `rembg` скачивает ONNX-модель в `DATA_DIR/models` (`u2net` ~176 МБ). Для `u2net` рекомендуется 2–3 ГБ RAM; при нехватке памяти уменьшите `MAX_CONCURRENT_JOBS=1` или выберите более лёгкую модель `REMBG_MODEL=u2netp`.

Для прогрева модели перед запуском:

```bash
U2NET_HOME="$PWD/data/models" .venv/bin/python -c "from rembg import new_session; new_session('u2net')"
```

## Как пользоваться

1. Откройте бота в личном чате и нажмите `/start`.
2. Нажмите **«Создать набор»**, введите название и выберите источник (фото, GIF/видео, стикеры, мозаика). Набор создаётся в Telegram после обработки первого элемента.
3. Для пополнения выберите **«Мои наборы» → набор → «Добавить»** и отправляйте фото, файлы (`PNG`/`JPEG`/`WEBP`), GIF, видео, стикеры или альбомы.
4. Для удаления выберите **«Удалить»**, отправьте нужные Custom Emoji и подтвердите удаление.
5. **«Очистить набор»** удаляет элементы последовательно, оставляя последний (Telegram не хранит пустые наборы); удаление самого набора выполняется через отдельное подтверждение.

Настройки очереди и лимитов задаются в `.env` (см. `.env.example`). Для админ-команд (`/queue_stats`, `/queue_pause`, `/queue_resume`) укажите `ADMIN_IDS=[ваш_Telegram_ID]`.

## Ограничения Telegram

- Новый набор создаётся с 1–50 элементами; максимум в emoji-наборе — 200 элементов.
- Статические эмодзи: `PNG`/`WEBP` 100×100 px, RGBA; видеоэмодзи: `VP9 WEBM` 100×100 px, без звука, до 3 с и 256 КиБ; векторные: `TGS` 512×512, до 3 с и 64 КиБ.
- Бот редактирует только созданные им наборы с проверкой владельца и ID бота.
- Создание и скачивание PNG доступны без подписки, но добавление и использование Custom Emoji в Telegram требует Telegram Premium у пользователя.
- Для отображения Custom Emoji в сообщениях самого бота требуется дополнительный username через Fragment либо Telegram Premium у владельца бота. При отказе API бот автоматически переключается на чистую типографику.

Настройки оформления интерфейса в `.env`:

```dotenv
CUSTOM_EMOJI_ENABLED=true
CUSTOM_EMOJI_SET_NAME=
COLORED_BUTTONS=true
```

Официальная документация: [Bot API: наборы](https://core.telegram.org/bots/api#createnewstickerset), [InputSticker](https://core.telegram.org/bots/api#inputsticker), [требования к стикерам и эмодзи](https://core.telegram.org/stickers#static-stickers-and-emoji), [aiogram](https://docs.aiogram.dev/en/latest/).

## Архитектура

```text
bot/handlers/          Команды, callback-кнопки, сценарии загрузки, мозаики и наборов
bot/keyboards/         Inline-клавиатуры
bot/emoji.py           Каталог адаптивных Custom Emoji для интерфейса и проверка через API
bot/templates.py       HTML-шаблоны экранов и уведомлений
bot/states/            FSM и постоянное хранилище FSM в SQLite
bot/middleware.py      Ограничения и обработка Flood Control (429)
bot/queue.py           Приём обновлений в очередь и обновление прогресса
services/              Обработка фото (Pillow/OpenCV/rembg), FFmpeg, TGS, мозаики, очередь, Telegram API
database/repository.py SQLite (WAL), схема и транзакционные запросы
config/settings.py     Валидируемая конфигурация из .env (pydantic-settings)
utils/                 Утилиты загрузки файлов и кодировки текста
deploy/                Конфиги и updater для production-деплоя на VPS
tests/                 Автоматические тесты без токена
```

## Хранение данных

- Секреты хранятся только в `.env` (исключён из git и Docker context).
- SQLite хранит метаданные пользователей, настройки, историю, наборы, FSM и очередь.
- Временные файлы CPU/FFmpeg/импорта создаются в `DATA_DIR/scratch-v2` и удаляются после обработки, ошибки или отмены.
- Кэш результатов хранится в `DATA_DIR/images-v2` с автоматической очисткой по TTL и лимиту объёма; срок хранения истории задаётся параметром `RETENTION_DAYS` (по умолчанию 30 дней).

## Разработка и тесты

```bash
.venv/bin/pip install -r requirements.lock -r requirements-dev.txt
.venv/bin/python -m pytest -q
.venv/bin/python -m ruff check .
.venv/bin/python -m ruff format --check .
```

Дополнительные скрипты:
- `python scripts/check_telegram.py` — проверка токена через `getMe` без публикации.
- `python -m scripts.smoke_image` — локальная проверка ONNX/rembg на тестовом изображении (сохраняет результаты в `data/smoke/`).
- `python scripts/integration_telegram.py --user-id <ID>` — интеграционная проверка публикации с реальным токеном.
- `python -m scripts.register_commands` — регистрация команд бота в Telegram.

## Документация

- [docs/mosaic.md](docs/mosaic.md) — мозаика из фото
- [docs/CI_CD.md](docs/CI_CD.md) — GitHub Actions, сборка и подпись образов (Cosign)
- [docs/SERVER_SETUP.md](docs/SERVER_SETUP.md) — первичная настройка Ubuntu VPS
- [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md) — подтверждение digest и обновление на сервере
- [docs/BACKUP_RESTORE.md](docs/BACKUP_RESTORE.md) — резервные копии и восстановление
- [docs/ROLLBACK.md](docs/ROLLBACK.md) — откат и действия при авариях
- [docs/SECURITY.md](docs/SECURITY.md) — границы безопасности
- [docs/THIRD_PARTY.md](docs/THIRD_PARTY.md) — базовый образ и лицензии сторонних компонентов
