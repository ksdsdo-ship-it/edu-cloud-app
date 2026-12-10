"""Слой облачного хранилища.

Платформа не зависит от конкретного облака: достаточно реализовать
интерфейс Storage (put / get / delete).

LocalStorage        – хранилище на диске сервера (VPS / Nextcloud-папка). Бесплатно.
GoogleDriveStorage  – Google Drive API v3 (бесплатно, 15 ГБ на аккаунт).
"""
import os
import uuid
from abc import ABC, abstractmethod


class Storage(ABC):
    @abstractmethod
    def put(self, data: bytes, filename: str) -> str:
        """Сохраняет файл, возвращает storage_key."""

    @abstractmethod
    def get(self, key: str) -> bytes: ...

    @abstractmethod
    def delete(self, key: str) -> None: ...


class LocalStorage(Storage):
    def __init__(self, root: str):
        self.root = os.path.abspath(root)
        os.makedirs(self.root, exist_ok=True)

    def _path(self, key: str) -> str:
        path = os.path.abspath(os.path.join(self.root, key))
        if not path.startswith(self.root + os.sep):      # защита от path traversal
            raise ValueError("bad key")
        return path

    def put(self, data, filename):
        key = uuid.uuid4().hex                           # имя на диске не зависит от пользователя
        with open(self._path(key), "wb") as f:
            f.write(data)
        return key

    def get(self, key):
        with open(self._path(key), "rb") as f:
            return f.read()

    def delete(self, key):
        try:
            os.remove(self._path(key))
        except FileNotFoundError:
            pass


class GoogleDriveStorage(Storage):
    """Хранилище в Google Drive от имени вашего Google-аккаунта (OAuth). Бесплатно, 15 ГБ.

    Почему не сервисный аккаунт: у него нет собственной квоты, и в обычном (не Workspace)
    Drive загрузка завершается ошибкой storageQuotaExceeded.

    Установка:
        pip install google-api-python-client google-auth google-auth-oauthlib
    Однократная авторизация:  python gdrive_auth.py   (создаёт token.json)
    Запуск:                   GDRIVE_TOKEN=token.json python app.py
    Права drive.file: приложение видит только созданные им файлы; папка «EduPlatform»
    создаётся автоматически при первом запуске.
    """
    SCOPES = ["https://www.googleapis.com/auth/drive.file"]
    FOLDER_NAME = "EduPlatform"

    def __init__(self, token_path: str, folder_id: str | None = None):
        from google.auth.transport.requests import Request
        from google.oauth2.credentials import Credentials
        from googleapiclient.discovery import build
        creds = Credentials.from_authorized_user_file(token_path, self.SCOPES)
        if not creds.valid and creds.refresh_token:
            creds.refresh(Request())                       # токен доступа живёт ~1 час
            with open(token_path, "w") as f:
                f.write(creds.to_json())
        self.svc = build("drive", "v3", credentials=creds)
        self.folder_id = folder_id or self._ensure_folder()

    def _ensure_folder(self) -> str:
        q = (f"name='{self.FOLDER_NAME}' and mimeType='application/vnd.google-apps.folder' "
             "and trashed=false")
        found = self.svc.files().list(q=q, fields="files(id)", pageSize=1).execute().get("files")
        if found:
            return found[0]["id"]
        meta = {"name": self.FOLDER_NAME, "mimeType": "application/vnd.google-apps.folder"}
        return self.svc.files().create(body=meta, fields="id").execute()["id"]

    def put(self, data, filename):
        import io
        from googleapiclient.http import MediaIoBaseUpload
        media = MediaIoBaseUpload(io.BytesIO(data), mimetype="application/octet-stream")
        meta = {"name": uuid.uuid4().hex, "parents": [self.folder_id]}
        return self.svc.files().create(body=meta, media_body=media, fields="id").execute()["id"]

    def get(self, key):
        return self.svc.files().get_media(fileId=key).execute()

    def delete(self, key):
        self.svc.files().delete(fileId=key).execute()


def make_storage() -> Storage:
    """Выбор облака по переменным окружения."""
    if os.environ.get("GDRIVE_TOKEN"):
        return GoogleDriveStorage(os.environ["GDRIVE_TOKEN"], os.environ.get("GDRIVE_FOLDER_ID"))
    return LocalStorage(os.environ.get("STORAGE_DIR", "cloud_storage"))
