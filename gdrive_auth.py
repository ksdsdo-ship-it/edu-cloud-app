"""Однократная авторизация в Google Drive. Запуск: python gdrive_auth.py
Нужен файл client_secret.json (OAuth-клиент типа «Приложение для компьютера»).
Откроется браузер: войдите в аккаунт и разрешите доступ -> появится token.json."""
from google_auth_oauthlib.flow import InstalledAppFlow
from storage import GoogleDriveStorage

flow = InstalledAppFlow.from_client_secrets_file("client_secret.json", GoogleDriveStorage.SCOPES)
creds = flow.run_local_server(port=0)
with open("token.json", "w") as f:
    f.write(creds.to_json())
print("Готово: token.json создан. Запуск: GDRIVE_TOKEN=token.json python app.py")
