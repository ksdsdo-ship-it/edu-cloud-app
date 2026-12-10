# Образовательная файловая платформа (СРМ 3)
Flask + SQLite + облачное хранилище (LocalStorage / Google Drive) + Telegram-бот. Всё бесплатно.

    pip install flask
    SECRET_KEY=<random 32+ chars> ADMIN_PASSWORD=<unique 12+ chars> PORT=5001 python app.py  # http://127.0.0.1:5001
    python load_materials.py             # в другом окне: пользователи, папки, 6 материалов с доступом по ролям
    python -m pytest -q                  # 33 теста

Google Drive: `python gdrive_auth.py`, затем `GDRIVE_TOKEN=token.json ...` (см. Приложение Б отчёта).
Telegram-бот: запустите веб-сервер с `BOT_SECRET=... PORT=5001 python app.py`, затем в другом окне `TELEGRAM_BOT_TOKEN=... BOT_SECRET=... API_URL=http://127.0.0.1:5001 python bot.py`. Значение `BOT_SECRET` должно совпадать в обоих окнах. Привязанные аккаунты получают уведомления о новых тестах, сдаче ответов, оценках и посещаемости (Приложение В). После обновления `bot.py` перезапустите и бота.
Переменные: SECRET_KEY, ADMIN_PASSWORD, STORAGE_DIR, PORT, GDRIVE_TOKEN, BOT_SECRET, TELEGRAM_BOT_TOKEN, API_URL.

Доступ к файлам: «всем» или «только преподавателям» (поле roles при загрузке и редактировании). Демо-пользователей можно включить через отдельную переменную окружения; не публикуйте пароль в репозитории.
