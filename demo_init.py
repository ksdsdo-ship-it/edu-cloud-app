"""Seed only synthetic accounts and supplied demo course materials using Flask's test client."""
import os
from pathlib import Path
ALL, TEACHERS = "", "teacher"
MATERIALS = [
    ("Лекция 1. Реляционная модель данных.pdf", "Базы данных", "БД", "реляционная модель,ключи,нормализация", ALL),
    ("Лабораторная работа 1. Запросы SELECT.docx", "Базы данных", "БД", "sql,лабораторная,select", ALL),
    ("Тестовые вопросы по SQL с ответами.docx", "Базы данных", "БД", "sql,тест,ответы", TEACHERS),
    ("Лекция 2. Модель OSI.pdf", "Сети", "Сети", "osi,tcp/ip,лекция", ALL),
    ("Основы Python. Конспект.pdf", "Программирование", "Программирование", "python,конспект", ALL),
    ("Критерии оценивания проектов.docx", "Программирование", "Программирование", "критерии,оценивание", TEACHERS),
]
USERS = [("ivanova", "Иванова А.С.", "teacher"), ("petrov", "Петров Б.К.", "teacher"),
         ("student1", "Сериков Д.", "student"), ("student2", "Омарова А.", "student")]

def seed(app):
    password = os.environ["DEMO_PASSWORD"]
    if len(password) < 12: raise RuntimeError("DEMO_PASSWORD must be at least 12 characters")
    c = app.test_client()
    def login(username, pwd):
        r = c.post('/api/login', json={'username': username, 'password': pwd})
        if r.status_code != 200: raise RuntimeError(f"Cannot log in as {username}")
        return {'Authorization': 'Bearer ' + r.get_json()['token']}
    a = login('admin', os.environ['ADMIN_PASSWORD'])
    existing_users = {u['username'] for u in c.get('/api/users', headers=a).get_json()}
    for u,n,role in USERS:
        if u not in existing_users:
            r = c.post('/api/users', headers=a, json={'username':u,'full_name':n,'role':role,'password':password,'email':u+'@university.example'})
            if r.status_code != 201: raise RuntimeError(f"Could not add demo user {u}: {r.status_code}")
    t = login('ivanova', password)
    folders = {f['name']:f['id'] for f in c.get('/api/folders',headers=t).get_json()}
    existing = {f['original_name'] for f in c.get('/api/files',headers=t).get_json()}
    for name, folder, subject, tags, roles in MATERIALS:
        if folder not in folders:
            r = c.post('/api/folders', headers=t, json={'name':folder})
            if r.status_code != 201: raise RuntimeError(f"Cannot add folder {folder}: {r.status_code}")
            folders[folder] = r.get_json()['id']
        if name in existing: continue
        with (Path(__file__).parent/'materials'/name).open('rb') as f:
            r = c.post('/api/files',headers=t,content_type='multipart/form-data',data={'file':(f,name),'folder_id':str(folders[folder]),'title':Path(name).stem,'subject':subject,'tags':tags,'roles':roles})
            if r.status_code != 201: raise RuntimeError(f"Cannot add material {name}: {r.status_code}")


def seed_materials(app):
    """Load the supplied course materials without creating shared demo accounts."""
    c = app.test_client()
    login = c.post('/api/login', json={
        'username': 'admin', 'password': os.environ['ADMIN_PASSWORD']
    })
    if login.status_code != 200:
        raise RuntimeError('Cannot log in as admin to load materials')
    headers = {'Authorization': 'Bearer ' + login.get_json()['token']}
    folders = {f['name']: f['id'] for f in c.get('/api/folders', headers=headers).get_json()}
    existing = {f['original_name'] for f in c.get('/api/files', headers=headers).get_json()}
    for name, folder, subject, tags, roles in MATERIALS:
        if folder not in folders:
            response = c.post('/api/folders', headers=headers, json={'name': folder})
            if response.status_code != 201:
                raise RuntimeError(f'Cannot add folder {folder}: {response.status_code}')
            folders[folder] = response.get_json()['id']
        if name in existing:
            continue
        with (Path(__file__).parent / 'materials' / name).open('rb') as f:
            response = c.post(
                '/api/files', headers=headers, content_type='multipart/form-data',
                data={'file': (f, name), 'folder_id': str(folders[folder]),
                      'title': Path(name).stem, 'subject': subject,
                      'tags': tags, 'roles': roles})
        if response.status_code != 201:
            raise RuntimeError(f'Cannot add material {name}: {response.status_code}')
        existing.add(name)
