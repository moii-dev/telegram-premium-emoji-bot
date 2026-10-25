# Резервные копии

Updater перед запуском нового кода останавливает единственного writer, проверяет свободное место (двойной размер data + 1 GiB), копирует SQLite через Backup API с integrity_check и foreign_key_check. В /opt/premium/production/backups/<UTC>/ находятся bot.sqlite3 и data.tar (вся data, включая WAL, files, pending queue, models). При первой пустой установке базы в backup ещё нет. Backup не содержит app.env: храните секреты отдельно зашифрованно.

Проверка копии без изменения оригинала:

```bash
sudo python3 - /opt/premium/production/backups/ВРЕМЯ/bot.sqlite3 <<'PY'
import sqlite3,sys
from contextlib import closing
with closing(sqlite3.connect('file:'+sys.argv[1]+'?mode=ro',uri=True)) as c:
    assert c.execute('pragma integrity_check').fetchall()==[('ok',)]
    assert not c.execute('pragma foreign_key_check').fetchall()
print('OK')
PY
sudo tar -tf /opt/premium/production/backups/ВРЕМЯ/data.tar
```

Политика: сохранять все копии до отдельного разрешения владельца. Рекомендация: минимум 7 дневных и 4 недельных, зашифрованная внешняя копия; удаление не реализовано. Контролируйте `df -h /opt/premium`, при нехватке места обновление остановится.

Восстановление только вручную в maintenance: остановите timer и бот; сохраните текущие data отдельной новой копией, распакуйте архив в НОВУЮ директорию, проверьте SQLite и media, назначьте UID 10001. Для согласованного SQLite используйте backup/bot.sqlite3; старые -wal/-shm из архива не подмешивайте к этой базе. Сначала запустите проверку на отдельном staging-токене. Переключение каталога данных и принятие потери изменений после backup требуют явного решения владельца. Автоматически база никогда не заменяется.
