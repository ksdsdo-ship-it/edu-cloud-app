"""Telegram-бот образовательной платформы.

Запуск:   TELEGRAM_BOT_TOKEN=... BOT_SECRET=... python bot.py
Переменные окружения:
  TELEGRAM_BOT_TOKEN  токен от @BotFather
  BOT_SECRET          общий секрет бота и сервера (на сервере задаётся такой же)
  API_URL             адрес платформы, по умолчанию http://127.0.0.1:5001

Бот — обычный клиент REST API платформы: он получает токен привязанного пользователя,
поэтому действует с его ролью, а все действия попадают в журнал доступа.
Работает через long polling: публичный сервер и HTTPS не нужны.
"""
import os
import sys
import time

import requests

HELP = ("Я бот образовательной платформы.\\n\\n"
        "/link КОД — привязать аккаунт (код: в веб-интерфейсе кнопка «Привязать Telegram»)\\n"
        "/search слово — поиск материалов (без слова — последние)\\n"
        "/get номер — получить файл\\n"
        "/share номер — ссылка для общего доступа (преподаватель, администратор)\\n"
        "/me — кто я\\n/unlink — отвязать аккаунт\\n\\n"
        "Преподаватель может прислать файл боту — он загрузится на платформу (подпись станет названием).").replace("\\n", "\n")


class Telegram:
    """Тонкая обёртка над Telegram Bot API."""
    def __init__(self, token):
        self.base = f"https://api.telegram.org/bot{token}"
        self.fbase = f"https://api.telegram.org/file/bot{token}"

    def call(self, method, **params):
        return requests.post(f"{self.base}/{method}", data=params, timeout=40).json()

    def send_document(self, chat_id, name, data, caption=""):
        requests.post(f"{self.base}/sendDocument", data={"chat_id": chat_id, "caption": caption},
                      files={"document": (name, data)}, timeout=120)

    def download(self, file_id):
        info = self.call("getFile", file_id=file_id)["result"]
        return requests.get(f"{self.fbase}/{info['file_path']}", timeout=120).content


class Api:
    """HTTP-клиент платформы."""
    def __init__(self, base, secret):
        self.base, self.secret = base.rstrip("/"), secret

    def req(self, method, path, token=None, bot=False, **kw):
        headers = {}
        if token:
            headers["Authorization"] = "Bearer " + token
        if bot:
            headers["X-Bot-Secret"] = self.secret
        return requests.request(method, self.base + path, headers=headers, timeout=60, **kw)


class Bot:
    def __init__(self, tg, api):
        self.tg, self.api = tg, api
        self.offset, self.last_file_id = 0, None

    # ---- вспомогательное
    def say(self, chat, text):
        self.tg.call("sendMessage", chat_id=chat, text=text)

    def token_for(self, tg_id):
        r = self.api.req("POST", "/api/bot/token", bot=True, json={"tg_id": tg_id})
        return r.json()["token"] if r.status_code == 200 else None

    # ---- обработка сообщения
    def handle(self, msg):
        chat, tg_id = msg["chat"]["id"], msg["from"]["id"]
        text = (msg.get("text") or "").strip()
        cmd, _, arg = text.partition(" ")
        cmd, arg = cmd.split("@")[0].lower(), arg.strip()

        if cmd in ("/start", "/help"):
            return self.say(chat, HELP)
        if cmd == "/link":
            r = self.api.req("POST", "/api/bot/link", bot=True, json={"code": arg, "tg_id": tg_id})
            if r.status_code == 200:
                u = r.json()
                return self.say(chat, f"Готово! Аккаунт привязан: {u['full_name']} ({u['role']}). /help — команды.")
            return self.say(chat, "Код неверный или устарел. Получите новый в веб-интерфейсе: «Привязать Telegram».")
        if cmd == "/unlink":
            r = self.api.req("POST", "/api/bot/unlink", bot=True, json={"tg_id": tg_id})
            return self.say(chat, "Аккаунт отвязан." if r.json().get("ok") else "Аккаунт не был привязан.")

        token = self.token_for(tg_id)
        if not token:
            return self.say(chat, "Сначала привяжите аккаунт: в веб-интерфейсе нажмите «Привязать Telegram» "
                                  "и отправьте мне /link КОД.")
        if msg.get("document"):
            return self.upload(chat, token, msg)
        if cmd == "/me":
            r = self.api.req("GET", "/api/me", token=token).json()
            return self.say(chat, f"{r['full_name']} ({r['username']}), роль: {r['role']}")
        if cmd == "/search":
            r = self.api.req("GET", "/api/files", token=token, params={"q": arg})
            files = r.json()[:10]
            if not files:
                return self.say(chat, "Ничего не найдено.")
            lines = [f"#{f['id']} {f['title'] or f['original_name']}" + (f" [{f['subject']}]" if f["subject"] else "")
                     for f in files]
            return self.say(chat, "\n".join(lines) + "\n\nПолучить файл: /get номер")
        if cmd in ("/get", "/share"):
            if not arg.isdigit():
                return self.say(chat, f"Укажите номер: {cmd} 3")
            return self.get(chat, token, int(arg)) if cmd == "/get" else self.share(chat, token, int(arg))
        return self.say(chat, "Не понял команду. /help — список команд.")

    def get(self, chat, token, fid):
        info = self.api.req("GET", f"/api/files/{fid}", token=token)
        if info.status_code != 200:
            return self.say(chat, "Файл не найден.")
        r = self.api.req("GET", f"/api/files/{fid}/download", token=token)
        if r.status_code == 403:
            return self.say(chat, "Нет прав на скачивание.")
        j = info.json()
        self.tg.send_document(chat, j["original_name"], r.content, caption=j["title"] or "")

    def share(self, chat, token, fid):
        r = self.api.req("POST", f"/api/files/{fid}/share", token=token, json={"days": 7})
        if r.status_code == 201:
            return self.say(chat, f"Ссылка (7 дней): {r.json()['url']}")
        self.say(chat, "Нет прав или файл не найден.")

    def upload(self, chat, token, msg):
        doc = msg["document"]
        if doc.get("file_size", 0) > 20 * 1024 * 1024:
            return self.say(chat, "Файл больше 20 МБ — загрузите через веб-интерфейс.")
        data = self.tg.download(doc["file_id"])
        name = doc.get("file_name") or "file"
        r = self.api.req("POST", "/api/files", token=token, files={"file": (name, data)},
                         data={"title": msg.get("caption") or name})
        if r.status_code == 201:
            return self.say(chat, f"Загружено: #{r.json()['id']} {r.json()['title']}")
        if r.status_code == 403:
            return self.say(chat, "У вашей роли нет права загружать файлы.")
        self.say(chat, "Не удалось загрузить: " + str(r.json().get("error", r.status_code)))

    # ---- уведомления о новых материалах
    def notify_new_files(self):
        params = {} if self.last_file_id is None else {"after": self.last_file_id}
        response = self.api.req("GET", "/api/bot/new_files", bot=True, params=params)
        if response.status_code != 200:
            print("Не удалось проверить новые материалы:", response.status_code)
            return
        try:
            data = response.json()
        except ValueError:
            print("API новых материалов вернул не JSON")
            return
        if not isinstance(data, dict) or "max_id" not in data:
            print("API новых материалов вернул неожиданный ответ:", data)
            return
        if self.last_file_id is None:                      # при старте запоминаем текущее состояние
            self.last_file_id = data["max_id"]
            return
        if "files" not in data:
            print("В ответе API нет списка новых материалов:", data)
            return
        for f in data["files"]:
            for chat in f.get("recipients", []):
                subj = f" [{f['subject']}]" if f.get("subject") else ""
                self.say(chat, f"📚 Новый материал: {f['title']}{subj}\nПолучить: /get {f['id']}")
        self.last_file_id = data["max_id"]

    def notify_events(self):
        r = self.api.req("GET", "/api/bot/notifications", bot=True)
        if r.status_code != 200:
            if r.status_code != 403:
                print("Не удалось получить уведомления:", r.status_code)
            return
        delivered = []
        try:
            data = r.json()
        except ValueError:
            print("API уведомлений вернул не JSON")
            return
        for item in data.get("notifications", []):
            result = self.tg.call("sendMessage", chat_id=item["chat_id"], text=item["message"])
            if result.get("ok"):
                delivered.append(item["id"])
        if delivered:
            ack = self.api.req("POST", "/api/bot/notifications/ack", bot=True, json={"ids": delivered})
            if ack.status_code != 200:
                print("Не удалось подтвердить доставку уведомлений:", ack.status_code)

    def run(self):
        print("Бот запущен. Остановка: Ctrl+C")
        last_poll = 0
        while True:
            try:
                for u in self.tg.call("getUpdates", offset=self.offset, timeout=25).get("result", []):
                    self.offset = u["update_id"] + 1
                    if u.get("message"):
                        try:
                            self.handle(u["message"])
                        except Exception as e:                  # ошибка одного сообщения не останавливает бота
                            print("Ошибка обработки:", e)
                if time.time() - last_poll > 10:
                    self.notify_new_files(); self.notify_events(); last_poll = time.time()
            except requests.RequestException as e:
                print("Сеть недоступна, повтор через 5 с:", e); time.sleep(5)


if __name__ == "__main__":
    token, secret = os.environ.get("TELEGRAM_BOT_TOKEN"), os.environ.get("BOT_SECRET")
    if not token or not secret:
        sys.exit("Задайте TELEGRAM_BOT_TOKEN и BOT_SECRET (см. Приложение В отчёта).")
    Bot(Telegram(token), Api(os.environ.get("API_URL", "http://127.0.0.1:5001"), secret)).run()
