# Границы безопасности

Контейнер UID 10001, read-only filesystem, cap_drop ALL, no-new-privileges, tmpfs /tmp, без опубликованных портов, RAM/CPU/PID/log limits. База, WAL, models и пользовательские файлы остаются в /app/data. .dockerignore разрешает только код и lockfile; .env и media не копируются. .gitignore запрещает новые SQLite, backup, отчёты (`reports/`), ключи и env.

Updater использует root для Docker: доступ к Docker эквивалентен root. Конфиги, код, approvals, credentials и backup доступны только root; не включайте deploy-пользователя в docker group. systemd sandbox уменьшает поверхность, но не является защитой от скомпрометированного Docker daemon. Не разрешайте контейнеру доступ к socket или deploy-root. Доступ data UID 10001 изолирован от approval. Разные инсталляции одного токена на разных volumes не блокируются файловым lock: единственность BOT_TOKEN между серверами обеспечивает оператор. На одном volume второй процесс не стартует благодаря flock.

Подписывание Cosign бесплатное keyless OIDC; проверьте публичность metadata в Sigstore до первого выпуска. TLS и проверка подписи обязательны. Образ должен иметь identity из вашего repository/workflow; компрометация workflow/maintainer остаётся доверенной границей, поэтому нужны protected branches/tags и review. Deploy-скрипты обновляются вручную после review, не автоматически из релиза.

Не размещайте токены в аргументах CLI, отчётах и Git. CI использует тесты без .env; updater уведомляет только статусом, raw diagnostics сохраняет в root-only backup. Не выдавайте сервису SSH-ключи. Автоматического удаления backup/media нет.
