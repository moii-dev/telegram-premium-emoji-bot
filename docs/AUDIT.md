# Аудит исходного состояния

25 октября 2026. Git: main, origin https://github.com/moii-dev/premium-bot.git, HEAD 130c6eb, рабочее дерево до начала изменений чистое. Последние изменения: ChatUI, PackWorkspace, privacy/source migration tests, CPU subprocess management. История не изменялась, push не выполнялся.

Архитектура: aiogram async polling, bot/handlers, services обработки изображений/Pillow/rembg/ONNX и GIF/video/FFmpeg; CPU workers — отдельные процессы. Settings — pydantic-settings; зависимости закреплены requirements.lock; Python >=3.12,<3.14. Реальная точка входа python -m bot (main.py в корне отсутствует). Docker запускает тот же entrypoint, UID 10001. Development Compose хранит /app/data в bot-data.

Database.open включает WAL и foreign_keys, содержит встроенные SQL миграции и pre-privacy/source backups через aiosqlite backup. Постоянная очередь processing_tasks хранит payload, Telegram file_id, результаты и mutation fence. Recovery возвращает допустимые interrupted jobs в pending и не повторяет неопределённые Telegram mutations. Существующий shutdown отменял scheduler/jobs с сохранением состояния; добавлен 30-секундный период завершения активных jobs перед существующей cancellation/recovery логикой. Compose даёт 90 секунд общему shutdown. Новые миграции в рамках CI/CD не добавлены.

Пользовательская история, SQLite, task files, модели и media остаются в существующем data; updater сохраняет каталог целиком. Никаких cleanup/prune/retention deletions не добавлено. Полный набор исходных тестов сохранён.

Пробелы до изменений: нет workflows, production approval/update/rollback service, runtime healthcheck, отдельного hardened Compose и deployment документации. .dockerignore был blacklist; заменён allowlist. В истории уже есть reports/load-test/audit/*.sqlite3: не удалены и не объявляются безопасными без отдельного исследования. Новые data/env/backup исключены из Git и image.

Результаты реализации и фактически выполненные проверки — CI_CD_REPORT.md. Проверка production и настоящий Telegram rollout не выполнялись.
