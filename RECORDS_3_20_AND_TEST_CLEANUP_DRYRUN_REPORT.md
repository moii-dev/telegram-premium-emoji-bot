# Отчёт: миграция записей 3 и 20 и dry-run удаления тестовых записей 6–19

Дата: 2026-10-25, Europe/Moscow.

## 1. Миграция записей 3 и 20 (выполнено)

### Предварительные проверки
- **Проверка пилота записей 1 и 2:** обе строки в `emoji_source_media` подтверждены (`verified_at IS NOT NULL`), общий `file_id` (`BQACAgIA...`, `file_unique_id = AgADbqwAAuoa6Eo`) успешно скачивается из Telegram (`320 562` байт, SHA-256 `ccaa88f325614d7f7db0ac7e543b9d96a8df29f5bd2aa0a808a20e63c400aa15`).
- **Проверка служебного чата:** `bot.get_chat(5295398165)` подтвердил `{"id": 5295398165, "type": "private"}` — личный чат владельца с ботом.
- **Резервные копии SQLite:**
  - до миграции 3 и 20: `reports/docker-backup/pre-records-3-20-migration-20261024-235947/bot.sqlite3` (SHA-256: `9C4DFA07...6068EE104`, `integrity_check = ok`, `foreign_key_check = []`);
  - после миграции 3 и 20 (перед удалением тестов 6–19): `reports/docker-backup/pre-test-records-6-19-cleanup-20261025-000302/bot.sqlite3` (SHA-256: `F4B80D29...33051886F`, `integrity_check = ok`, `foreign_key_check = []`).

### Техническое уточнение для видео `.mp4` (запись 20)
При первой попытке загрузки `.mp4` через `send_document` без `disable_content_type_detection=True` Telegram автоматически классифицировал файл как `message.video` (`message.document = None`). Сработала встроенная защита: сервисное сообщение было автоматически удалено, в `emoji_source_media` не создалось ни одной записи. В [`services/source_migration.py`](file:///c:/Users/moiiu/Desktop/Project/premium%20bot/services/source_migration.py) добавлен флаг `disable_content_type_detection=True` (и резервное чтение `message.video`/`message.animation`), после чего запись 20 прошла миграцию и проверку с первой попытки.

### Результаты миграции и проверок SHA-256 (`emoji_source_media`)

| `emoji_id` | Владелец | Тип / суффикс | Размер (байт) | SHA-256 оригинала (диск == Telegram) | `file_unique_id` | Статус |
|---|---|---|---|---|---|---|
| `1`, `2` | `5295398165` | фото (`.source`) | `320 562` | `ccaa88f325614d7f7db0ac7e543b9d96a8df29f5bd2aa0a808a20e63c400aa15` | `AgADbqwAAuoa6Eo` | `verified = 1`, повторно проверен |
| `3` | `5295398165` | фото (`.source`) | `249 506` | `52b2395a4440e9965ec27fe9126f48a89b9017d2d560c1618e8d77e982055c86` | `AgADcawAAuoa6Eo` | `verified = 1`, сервисное сообщение удалено и `file_id` перепроверен |
| `20` | `5295398165` | видео (`.mp4`) | `839 024` | `9b8861a8929ed454ede379df6880b4fa760a313dce7372976d31818ff370d6cb` | `AgADfKwAAuoa6Eo` | `verified = 1`, сервисное сообщение удалено и `file_id` перепроверен |

- Повторный запуск CLI для записей `3` и `20` вернул `"status": "already_migrated"`, `"pending_ids": []`.
- **Повторное редактирование через Telegram (при отсутствии локального файла):** проверено на изолированной временной копии БД в `/tmp`, где пути `source` у записей `3` и `20` были заменены на несуществующие:
  - **Запись 3 (фото):** `EmojiService.source_bytes` скачал из Telegram `249 506` байт (побайтово совпали с диском, SHA-256 проверен), `ImageProcessor.process(..., Options(layout="crop"))` успешно собрал PNG (`17 745` байт).
  - **Запись 20 (видео):** `EmojiService.source_bytes` скачал из Telegram `839 024` байт (побайтово совпали с диском, SHA-256 проверен, `source_suffix = ".mp4"`), `VideoEmoji.convert(..., start=1.0, duration=2.0)` успешно собрал WEBM (`9 086` байт).
- **Сохранность файлов на диске:** все `13` файлов в `/app/data/images` (и локальной `data/images`) и `9` файлов в `/app/data/integration` остались на месте.

---

## 2. Dry-run удаления тестовых записей 6–19 (ничего не удалено)

### Проверка отсутствия внешних связей
Проверено для `emoji_id IN (6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19)`:
- `publications`: `0` строк (ни одна запись не опубликована ни в одном наборе);
- `emoji_media`: `0` строк;
- `emoji_source_media`: `0` строк;
- `task_results`: `0` строк;
- пересечение по файлам (`source` и `result`) с остальными записями (`1, 2, 3, 4, 5, 20, 21`): **`0` общих файлов** (`shared_with_keep_records = []`).

### Точный список кандидатов на удаление (требует вашего подтверждения)

#### А. Записи в таблице `emojis` (14 строк, все `user_id = 5295398165`):
- **Фото-тесты (6 строк):** `id` **6, 7, 8, 11, 14, 17** (`source = /app/data/images/3d9284fc8d218b70a9df84e2e43d098c95fbaca9067863fb9877febb4e9f7d0d.source`, `result = /app/data/images/b3bf02dec8eda591aa21bd8ab3220bc3b5cb33f9ebeb385c73927846454250c3.png`).
- **GIF-тесты (4 строки):** `id` **9, 12, 15, 18** (`source = /app/data/integration/source.gif`, `result = /app/data/integration/gif.webm`).
- **MP4-тесты (4 строки):** `id` **10, 13, 16, 19** (`source = /app/data/integration/source.mp4`, `result = /app/data/integration/mp4.webm`).

#### Б. Файлы тестовых записей (в Docker `/app/data/...` и локальной `data/...`):
1. В каталоге `images` (**2 файла, 10 782 байт**):
   - `images/3d9284fc8d218b70a9df84e2e43d098c95fbaca9067863fb9877febb4e9f7d0d.source` (`3 378` байт, копия `integration/photo.jpg`);
   - `images/b3bf02dec8eda591aa21bd8ab3220bc3b5cb33f9ebeb385c73927846454250c3.png` (`7 404` байт, результат тестового фото).
2. В каталоге `integration` (**9 файлов, 126 998 байт**, плюс сам пустой каталог `integration` через `rmdir`):
   - `integration/photo.jpg` (`3 378` байт)
   - `integration/source.gif` (`417` байт)
   - `integration/gif.webm` (`2 057` байт)
   - `integration/source.mp4` (`84 095` байт)
   - `integration/mp4.webm` (`24 729` байт)
   - `integration/sticker.tgs` (`247` байт)
   - `integration/sticker.webm` (`1 536` байт)
   - `integration/sticker.webp` (`9 746` байт)
   - `integration/telegram-report.json` (`793` байт)

---

## 3. Состояние записей других пользователей (4, 5 и 21)

- Оригиналы **не загружались** в Telegram (`in_source_media = None`).
- Записи в `emojis`, локальные оригиналы и готовые результаты полностью сохранены.
- Проверено чтение и доступность локальных оригиналов через `EmojiService.source_bytes`:
  - `emoji_id = 4` (`user_id = 1142564382`): `170 312` байт (`6cfb0f13...source`) — `OK`;
  - `emoji_id = 5` (`user_id = 1142564382`): `170 312` байт (`6cfb0f13...source`) — `OK`;
  - `emoji_id = 21` (`user_id = 8816104430`, опубликован в наборе `38`): `99 331` байт (`ced4166a...source`) — `OK`.

---

## 4. Полный перечень всех оригиналов в `/app/data/images` на текущий момент

| Файл оригинала | Размер (байт) | Записи `emojis` | Статус |
|---|---|---|---|
| `ccaa88f325614d7f7db0ac7e543b9d96a8df29f5bd2aa0a808a20e63c400aa15.source` | `320 562` | `1, 2` (владелец) | **Мигрирован в `emoji_source_media` (`verified`)**, готов к удалению с диска по подтверждению |
| `52b2395a4440e9965ec27fe9126f48a89b9017d2d560c1618e8d77e982055c86.source` | `249 506` | `3` (владелец) | **Мигрирован в `emoji_source_media` (`verified`)**, готов к удалению с диска по подтверждению |
| `9b8861a8929ed454ede379df6880b4fa760a313dce7372976d31818ff370d6cb.mp4` | `839 024` | `20` (владелец) | **Мигрирован в `emoji_source_media` (`verified`)**, готов к удалению с диска по подтверждению |
| `3d9284fc8d218b70a9df84e2e43d098c95fbaca9067863fb9877febb4e9f7d0d.source` | `3 378` | `6, 7, 8, 11, 14, 17` (тест) | Кандидат на удаление вместе с тестовыми записями `6–19` |
| `6cfb0f1378b1c83a6254c2124957270f4ece994bef6c8d13104539ce5d08df0f.source` | `170 312` | `4, 5` (`1142564382`) | **Хранится локально (не удалять)** |
| `ced4166aa202b7d1c10bdfd2c0cab7436f7d3f872b342199a09055243e40e6d5.source` | `99 331` | `21` (`8816104430`) | **Хранится локально (не удалять)** |

