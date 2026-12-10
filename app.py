"""Образовательная файловая платформа: REST API (Flask) + SQLite + облачное хранилище."""
import hashlib
from datetime import date
import io
import mimetypes
import os
import sqlite3
from functools import wraps

from flask import Flask, g, jsonify, request, send_file, send_from_directory
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from werkzeug.security import check_password_hash, generate_password_hash
import hmac
import re
import secrets

from storage import Storage, make_storage

ALLOWED_EXT = {"pdf", "doc", "docx", "ppt", "pptx", "xls", "xlsx", "txt", "md",
               "png", "jpg", "jpeg", "zip", "csv"}
TOKEN_TTL = 8 * 3600


def clean_filename(name: str) -> str:
    """Безопасное имя файла с сохранением кириллицы (secure_filename её удаляет)."""
    name = name.replace("\\", "/").split("/")[-1]                  # убираем путь
    name = re.sub(r"[\x00-\x1f<>:\"|?*]", "", name).strip(" .")
    return name[:150]


def create_app(db_path="platform.db", storage: Storage | None = None, secret=None):
    app = Flask(__name__, static_folder="static")
    app.config["MAX_CONTENT_LENGTH"] = 20 * 1024 * 1024        # 20 МБ
    app.config["DB_PATH"] = db_path
    app.config["SECRET_KEY"] = secret or os.environ.get("SECRET_KEY") or os.urandom(32)
    store = storage or make_storage()
    signer = URLSafeTimedSerializer(app.config["SECRET_KEY"])

    # ---------- БД ----------
    def db():
        if "db" not in g:
            g.db = sqlite3.connect(app.config["DB_PATH"])
            g.db.row_factory = sqlite3.Row
            g.db.execute("PRAGMA foreign_keys = ON")
        return g.db

    @app.teardown_appcontext
    def close_db(_):
        c = g.pop("db", None)
        if c:
            c.close()

    def init_db():
        c = sqlite3.connect(app.config["DB_PATH"])
        with open(os.path.join(os.path.dirname(__file__), "schema.sql"), encoding="utf-8") as f:
            c.executescript(f.read())
        first_user = not c.execute("SELECT 1 FROM users LIMIT 1").fetchone()
        reset_admin = os.environ.get("RESET_ADMIN_PASSWORD") == "1"
        admin_exists = c.execute("SELECT id FROM users WHERE username = ?", ("admin",)).fetchone()
        if first_user or reset_admin:
            pw = os.environ.get("ADMIN_PASSWORD")
            if not pw or len(pw) < 12:
                raise RuntimeError("Set ADMIN_PASSWORD (at least 12 characters) before first start")
            if first_user:
                c.execute("INSERT INTO users(username, full_name, password_hash, role_id) "
                          "VALUES ('admin', 'Администратор', ?, (SELECT id FROM roles WHERE name='admin'))",
                          (generate_password_hash(pw),))
            elif admin_exists:
                c.execute("UPDATE users SET password_hash = ? WHERE username = ?",
                          (generate_password_hash(pw), "admin"))
        c.commit()
        c.close()

    init_db()

    # ---------- журнал ----------
    def log(action, file_id=None, details=None, user_id=None):
        uid = user_id if user_id is not None else (g.user["id"] if g.get("user") else None)
        db().execute("INSERT INTO access_logs(user_id, file_id, action, ip, details) VALUES (?,?,?,?,?)",
                     (uid, file_id, action, request.remote_addr, details))
        db().commit()

    def notify_user(user_id, message):
        chats=[r["tg_id"] for r in db().execute("SELECT tg_id FROM telegram_links WHERE user_id=?",(user_id,))]
        db().executemany("INSERT INTO bot_notifications(chat_id,message) VALUES (?,?)",[(chat,message) for chat in chats])
        db().commit()

    def notify_role(role, message, exclude_user_id=None):
        rows=db().execute("SELECT DISTINCT t.tg_id FROM telegram_links t JOIN users u ON u.id=t.user_id "
                          "JOIN roles r ON r.id=u.role_id WHERE r.name=? AND (? IS NULL OR u.id<>?)",
                          (role,exclude_user_id,exclude_user_id)).fetchall()
        db().executemany("INSERT INTO bot_notifications(chat_id,message) VALUES (?,?)",
                         [(r["tg_id"],message) for r in rows])
        db().commit()

    # ---------- авторизация и роли ----------
    def auth(permission=None):
        def deco(fn):
            @wraps(fn)
            def wrapper(*a, **kw):
                header = request.headers.get("Authorization", "")
                token = header[7:] if header.startswith("Bearer ") else request.args.get("token", "")
                try:
                    uid = signer.loads(token, max_age=TOKEN_TTL)["uid"]
                except (BadSignature, SignatureExpired):
                    return jsonify(error="unauthorized"), 401
                row = db().execute("SELECT u.id, u.username, u.full_name, u.email, r.name AS role FROM users u "
                                   "JOIN roles r ON r.id=u.role_id WHERE u.id=?", (uid,)).fetchone()
                if not row:
                    return jsonify(error="unauthorized"), 401
                g.user = dict(row)
                g.perms = perms_of(g.user["role"])
                if permission and permission not in g.perms:
                    log("denied", details=f"{request.method} {request.path} needs {permission}")
                    return jsonify(error="forbidden"), 403
                return fn(*a, **kw)
            return wrapper
        return deco

    def perms_of(role):
        r = db().execute("SELECT permissions FROM roles WHERE name=?", (role,)).fetchone()
        return set(filter(None, (r["permissions"] if r else "").split(",")))

    def can(permission):
        return permission in g.perms

    def file_row(fid):
        return db().execute(
            "SELECT f.*, m.title, m.subject, m.description, m.tags, u.full_name AS owner_name, "
            "fo.name AS folder_name FROM files f "
            "LEFT JOIN file_metadata m ON m.file_id=f.id "
            "JOIN users u ON u.id=f.owner_id "
            "LEFT JOIN folders fo ON fo.id=f.folder_id WHERE f.id=?", (fid,)).fetchone()

    def file_json(r):
        d = {k: r[k] for k in ("id", "original_name", "folder_id", "folder_name", "owner_id",
                               "owner_name", "size_bytes", "mime_type", "uploaded_at",
                               "title", "subject", "description", "tags", "sha256")}
        d["roles"] = sorted(allowed_roles(r["id"]))              # [] = доступно всем
        d["can_edit"] = can_edit_file(r)
        d["can_manage_collaborators"] = can_manage_collaborators(r)
        d["can_delete"] = (can("delete_any") or (can("delete_own") and r["owner_id"] == g.user["id"]))
        return d

    # ---------- доступ к файлам по ролям ----------
    VISIBLE_ROLES = ("teacher", "student")

    def allowed_roles(fid):
        return {r["name"] for r in db().execute(
            "SELECT ro.name FROM file_access a JOIN roles ro ON ro.id=a.role_id WHERE a.file_id=?", (fid,))}

    def is_collaborator(fid):
        return bool(db().execute("SELECT 1 FROM file_collaborators WHERE file_id=? AND user_id=?",
                                 (fid, g.user["id"])).fetchone())

    def can_edit_file(r):
        return (can("edit_any") or
                (can("edit_own") and r["owner_id"] == g.user["id"]) or
                is_collaborator(r["id"]))

    def can_manage_collaborators(r):
        return can("edit_any") or (can("edit_own") and r["owner_id"] == g.user["id"])

    def can_see(r):
        """Файл без ограничений виден всем; иначе — администратору, владельцу и указанным ролям."""
        ar = allowed_roles(r["id"])
        return ((not ar) or g.user["role"] == "admin" or g.user["role"] in ar
                or r["owner_id"] == g.user["id"] or is_collaborator(r["id"]))

    def parse_roles(raw):
        items = raw if isinstance(raw, list) else [x.strip() for x in str(raw or "").split(",") if x.strip()]
        return items if all(x in VISIBLE_ROLES for x in items) else None

    def set_file_roles(fid, roles):
        db().execute("DELETE FROM file_access WHERE file_id=?", (fid,))
        if 0 < len(set(roles)) < len(VISIBLE_ROLES):          # обе роли сразу = без ограничений
            for name in set(roles):
                db().execute("INSERT INTO file_access(file_id, role_id) SELECT ?, id FROM roles WHERE name=?", (fid, name))

    # ---------- маршруты ----------
    @app.get("/")
    def index():
        return send_from_directory(app.static_folder, "index.html")

    @app.get("/guide")
    def student_guide():
        return send_from_directory(app.static_folder, "guide.html")

    @app.post("/api/login")
    def login():
        data = request.get_json(silent=True) or {}
        row = db().execute("SELECT u.*, r.name AS role FROM users u JOIN roles r ON r.id=u.role_id "
                           "WHERE username=?", (data.get("username", ""),)).fetchone()
        if not row or not check_password_hash(row["password_hash"], data.get("password", "")):
            log("login_failed", details=data.get("username", "")[:50], user_id=row["id"] if row else None)
            return jsonify(error="invalid credentials"), 401
        log("login", user_id=row["id"])
        return jsonify(token=signer.dumps({"uid": row["id"]}), role=row["role"],
                       full_name=row["full_name"], username=row["username"])

    @app.get("/api/me")
    @auth()
    def me():
        return jsonify(**g.user, permissions=sorted(g.perms))

    # --- тесты и сдача ответов ---
    def quiz_authorized():
        return g.user["role"] in ("teacher", "admin")

    @app.get("/api/quizzes")
    @auth("view")
    def list_quizzes():
        rows = db().execute(
            "SELECT q.id,q.title,q.subject,u.full_name AS author, "
            "(SELECT COUNT(*) FROM quiz_questions x WHERE x.quiz_id=q.id) AS question_count, "
            "(SELECT COUNT(*) FROM quiz_attempts a WHERE a.quiz_id=q.id AND a.user_id=?) AS attempts, "
            "(SELECT MAX(CAST(a.score*100.0/a.total AS INTEGER)) FROM quiz_attempts a "
            "WHERE a.quiz_id=q.id AND a.user_id=?) AS best_score "
            "FROM quizzes q JOIN users u ON u.id=q.created_by ORDER BY q.created_at DESC,q.id DESC",
            (g.user["id"],g.user["id"])).fetchall()
        return jsonify([dict(r) for r in rows])

    @app.post("/api/quizzes")
    @auth("upload")
    def create_quiz():
        if not quiz_authorized():
            return jsonify(error="only teachers can create tests"),403
        data=request.get_json(silent=True) or {}; title=(data.get("title") or "").strip(); subject=(data.get("subject") or "").strip()
        questions=data.get("questions")
        if not title or len(title)>160 or not isinstance(questions,list) or not 1<=len(questions)<=30:
            return jsonify(error="title and 1–30 questions are required"),400
        normalized=[]
        for q in questions:
            prompt=(q.get("prompt") or "").strip() if isinstance(q,dict) else ""
            options=q.get("options") if isinstance(q,dict) else None
            correct=q.get("correct") if isinstance(q,dict) else None
            if not prompt or len(prompt)>500 or not isinstance(options,list) or not 2<=len(options)<=8 or type(correct) is not int or not 0<=correct<len(options):
                return jsonify(error="each question needs text, 2–8 options and a valid correct answer"),400
            options=[str(x).strip() for x in options]
            if any(not x or len(x)>250 for x in options):
                return jsonify(error="answer options must contain 1–250 characters"),400
            normalized.append((prompt,options,correct))
        c=db(); cur=c.execute("INSERT INTO quizzes(title,subject,created_by) VALUES (?,?,?)",(title,subject or None,g.user["id"]))
        qid=cur.lastrowid
        for pos,(prompt,options,correct) in enumerate(normalized):
            question_id=c.execute("INSERT INTO quiz_questions(quiz_id,prompt,position) VALUES (?,?,?)",(qid,prompt,pos)).lastrowid
            c.executemany("INSERT INTO quiz_options(question_id,text,is_correct) VALUES (?,?,?)",
                          [(question_id,opt,int(i==correct)) for i,opt in enumerate(options)])
        c.commit();log("quiz_create",details=f"quiz {qid}: {title}")
        notify_role("student",f"📝 Опубликован новый тест: {title}" + (f" · {subject}" if subject else ""))
        return jsonify(id=qid,title=title),201

    @app.get("/api/quizzes/<int:qid>")
    @auth("view")
    def get_quiz(qid):
        quiz=db().execute("SELECT id,title,subject FROM quizzes WHERE id=?",(qid,)).fetchone()
        if not quiz:return jsonify(error="not found"),404
        questions=[]
        for q in db().execute("SELECT id,prompt FROM quiz_questions WHERE quiz_id=? ORDER BY position,id",(qid,)):
            options=db().execute("SELECT id,text FROM quiz_options WHERE question_id=? ORDER BY id",(q["id"],)).fetchall()
            questions.append({"id":q["id"],"prompt":q["prompt"],"options":[dict(o) for o in options]})
        return jsonify(**dict(quiz),questions=questions)

    @app.post("/api/quizzes/<int:qid>/submit")
    @auth("view")
    def submit_quiz(qid):
        quiz=db().execute("SELECT id,title FROM quizzes WHERE id=?",(qid,)).fetchone()
        if not quiz:return jsonify(error="not found"),404
        data=request.get_json(silent=True) or {}; answers=data.get("answers")
        if not isinstance(answers,dict):return jsonify(error="answers must be an object"),400
        questions=db().execute("SELECT id FROM quiz_questions WHERE quiz_id=? ORDER BY position,id",(qid,)).fetchall()
        if not questions:return jsonify(error="quiz has no questions"),400
        qids={q["id"] for q in questions}; parsed={}
        for key,value in answers.items():
            try: question_id=int(key)
            except (ValueError,TypeError):return jsonify(error="invalid question id"),400
            if question_id not in qids or type(value) is not int:return jsonify(error="invalid answer"),400
            parsed[question_id]=value
        score=0
        for question_id,option_id in parsed.items():
            correct=db().execute("SELECT 1 FROM quiz_options WHERE id=? AND question_id=? AND is_correct=1",(option_id,question_id)).fetchone()
            if correct:score+=1
            elif not db().execute("SELECT 1 FROM quiz_options WHERE id=? AND question_id=?",(option_id,question_id)).fetchone():
                return jsonify(error="answer does not belong to question"),400
        cur=db().execute("INSERT INTO quiz_attempts(quiz_id,user_id,score,total) VALUES (?,?,?,?)",
                         (qid,g.user["id"],score,len(questions))); attempt_id=cur.lastrowid
        db().executemany("INSERT INTO quiz_answers(attempt_id,question_id,option_id) VALUES (?,?,?)",
                         [(attempt_id,qid_,parsed.get(qid_)) for qid_ in qids])
        db().commit();log("quiz_submit",details=f"quiz {qid}: {score}/{len(questions)}")
        notify_user(g.user["id"],f"✅ Тест «{quiz['title']}» сдан: {score}/{len(questions)} ({round(score*100/len(questions))}%).")
        author=db().execute("SELECT created_by FROM quizzes WHERE id=?",(qid,)).fetchone()["created_by"]
        if author!=g.user["id"]:
            notify_user(author,f"📨 {g.user['full_name']} сдал(а) тест «{quiz['title']}»: {score}/{len(questions)}.")
        return jsonify(attempt_id=attempt_id,score=score,total=len(questions),percent=round(score*100/len(questions)))

    @app.get("/api/quizzes/<int:qid>/results")
    @auth("view")
    def quiz_results(qid):
        quiz=db().execute("SELECT id,created_by FROM quizzes WHERE id=?",(qid,)).fetchone()
        if not quiz:return jsonify(error="not found"),404
        if not quiz_authorized() or (quiz["created_by"]!=g.user["id"] and g.user["role"]!="admin"):
            return jsonify(error="forbidden"),403
        rows=db().execute("SELECT a.id,a.score,a.total,a.submitted_at,u.username,u.full_name FROM quiz_attempts a "
                          "JOIN users u ON u.id=a.user_id WHERE a.quiz_id=? ORDER BY a.submitted_at DESC,a.id DESC",(qid,)).fetchall()
        return jsonify([dict(r) for r in rows])

    # --- журнал оценок и посещаемости ---
    def journal_admin():
        return g.user["role"] in ("teacher", "admin")

    @app.get("/api/journal")
    @auth("view")
    def get_journal():
        owner_filter = "" if journal_admin() else " WHERE student_id=?"
        args = () if journal_admin() else (g.user["id"],)
        manual = db().execute(
            "SELECT g.id,g.student_id,u.full_name AS student,g.subject,g.title,g.score,g.max_score, "
            "g.created_at AS date,'manual' AS source FROM manual_grades g "
            "JOIN users u ON u.id=g.student_id" + owner_filter + " ORDER BY g.created_at DESC,g.id DESC",args).fetchall()
        quiz_filter = "" if journal_admin() else " AND a.user_id=?"
        quiz_args = () if journal_admin() else (g.user["id"],)
        automatic = db().execute(
            "SELECT a.id,a.user_id AS student_id,u.full_name AS student,q.subject,q.title AS title, "
            "a.score,a.total AS max_score,a.submitted_at AS date,'quiz' AS source "
            "FROM quiz_attempts a JOIN quizzes q ON q.id=a.quiz_id JOIN users u ON u.id=a.user_id "
            "WHERE 1=1" + quiz_filter + " ORDER BY a.submitted_at DESC,a.id DESC",quiz_args).fetchall()
        grades=sorted([dict(r) for r in manual]+[dict(r) for r in automatic],key=lambda r:(r["date"],r["id"]),reverse=True)
        attendance_filter = "" if journal_admin() else " WHERE a.student_id=?"
        attend=db().execute(
            "SELECT a.id,a.student_id,u.full_name AS student,a.subject,a.class_date,a.status,a.note,a.updated_at "
            "FROM attendance a JOIN users u ON u.id=a.student_id" + attendance_filter +
            " ORDER BY a.class_date DESC,a.subject,u.full_name",args).fetchall()
        students=[]
        if journal_admin():
            students=[dict(r) for r in db().execute("SELECT u.id,u.full_name,u.username FROM users u "
                "JOIN roles r ON r.id=u.role_id WHERE r.name='student' ORDER BY u.full_name,u.username")]
        return jsonify(grades=grades,attendance=[dict(r) for r in attend],students=students,
                       can_manage=journal_admin())

    @app.post("/api/journal/grades")
    @auth("view")
    def add_journal_grade():
        if not journal_admin():return jsonify(error="forbidden"),403
        d=request.get_json(silent=True) or {}
        try:
            student_id=int(d.get("student_id")); score=float(d.get("score")); maximum=float(d.get("max_score"))
        except (TypeError,ValueError):return jsonify(error="choose a student and enter valid scores"),400
        subject=(d.get("subject") or "").strip(); title=(d.get("title") or "").strip()
        if not subject or not title or len(subject)>120 or len(title)>160 or maximum<=0 or score<0 or score>maximum:
            return jsonify(error="subject, work title and score between 0 and maximum are required"),400
        exists=db().execute("SELECT u.id FROM users u JOIN roles r ON r.id=u.role_id WHERE u.id=? AND r.name='student'",(student_id,)).fetchone()
        if not exists:return jsonify(error="student not found"),404
        cur=db().execute("INSERT INTO manual_grades(student_id,teacher_id,subject,title,score,max_score) VALUES (?,?,?,?,?,?)",
                         (student_id,g.user["id"],subject,title,score,maximum))
        db().commit();log("grade_add",details=f"student={student_id} {subject}: {score}/{maximum}")
        notify_user(student_id,f"📊 Новая оценка по предмету «{subject}», работа «{title}»: {score:g}/{maximum:g}.")
        return jsonify(id=cur.lastrowid),201

    @app.post("/api/journal/attendance")
    @auth("view")
    def mark_attendance():
        if not journal_admin():return jsonify(error="forbidden"),403
        d=request.get_json(silent=True) or {}; subject=(d.get("subject") or "").strip(); status=d.get("status")
        try:
            student_id=int(d.get("student_id")); class_date=date.fromisoformat(d.get("date","" )).isoformat()
        except (TypeError,ValueError):return jsonify(error="choose a student and valid class date"),400
        if not subject or len(subject)>120 or status not in ("present","absent","late"):
            return jsonify(error="subject and status present/absent/late are required"),400
        exists=db().execute("SELECT u.id FROM users u JOIN roles r ON r.id=u.role_id WHERE u.id=? AND r.name='student'",(student_id,)).fetchone()
        if not exists:return jsonify(error="student not found"),404
        db().execute("INSERT INTO attendance(student_id,marked_by,subject,class_date,status,note,updated_at) VALUES (?,?,?,?,?,?,CURRENT_TIMESTAMP) "
                     "ON CONFLICT(student_id,subject,class_date) DO UPDATE SET marked_by=excluded.marked_by,status=excluded.status,note=excluded.note,updated_at=CURRENT_TIMESTAMP",
                     (student_id,g.user["id"],subject,class_date,status,(d.get("note") or "").strip()[:300] or None))
        db().commit();log("attendance_mark",details=f"student={student_id} {subject} {class_date}: {status}")
        label={"present":"присутствовал(а)","absent":"отсутствовал(а)","late":"опоздал(а)"}[status]
        notify_user(student_id,f"📅 Посещаемость · {subject}, {class_date}: {label}.")
        return jsonify(ok=True),201

    # --- папки ---
    @app.get("/api/folders")
    @auth("view")
    def folders():
        rows = db().execute("SELECT id, name, parent_id FROM folders ORDER BY name").fetchall()
        return jsonify([dict(r) for r in rows])

    @app.post("/api/folders")
    @auth("manage_folders")
    def make_folder():
        d = request.get_json(silent=True) or {}
        name = (d.get("name") or "").strip()
        if not name or len(name) > 100:
            return jsonify(error="name required"), 400
        try:
            cur = db().execute("INSERT INTO folders(name, parent_id, created_by) VALUES (?,?,?)",
                               (name, d.get("parent_id"), g.user["id"]))
            db().commit()
        except sqlite3.IntegrityError:
            return jsonify(error="folder exists or parent invalid"), 409
        return jsonify(id=cur.lastrowid, name=name), 201

    # --- файлы ---
    @app.get("/api/files")
    @auth("view")
    def list_files():
        q, subject, folder = request.args.get("q", "").strip(), request.args.get("subject"), request.args.get("folder_id")
        sql = ("SELECT f.id FROM files f LEFT JOIN file_metadata m ON m.file_id=f.id WHERE 1=1")
        args = []
        if q:
            sql += (" AND (f.original_name LIKE ? ESCAPE '\\' OR m.title LIKE ? ESCAPE '\\' "
                    "OR m.tags LIKE ? ESCAPE '\\' OR m.description LIKE ? ESCAPE '\\')")
            like = "%" + q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            args += [like] * 4
        if request.args.get("mine") == "1":
            sql += " AND f.owner_id = ?"; args.append(g.user["id"])
        if subject:
            sql += " AND m.subject = ?"; args.append(subject)
        if folder:
            sql += " AND f.folder_id = ?"; args.append(folder)
        sql += " ORDER BY f.uploaded_at DESC, f.id DESC"
        ids = [r["id"] for r in db().execute(sql, args)]
        rows = [file_row(i) for i in ids]
        return jsonify([file_json(r) for r in rows if can_see(r)])

    @app.post("/api/files")
    @auth("upload")
    def upload():
        f = request.files.get("file")
        if not f or not f.filename:
            return jsonify(error="file required"), 400
        name = clean_filename(f.filename) or "file"
        ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
        if ext not in ALLOWED_EXT:
            return jsonify(error=f"extension .{ext} not allowed"), 415
        roles = parse_roles(request.form.get("roles"))
        if roles is None:
            return jsonify(error="roles must be teacher and/or student"), 400
        folder_id = request.form.get("folder_id") or None
        if folder_id and not db().execute("SELECT 1 FROM folders WHERE id=?", (folder_id,)).fetchone():
            return jsonify(error="folder not found"), 404
        data = f.read()
        key = store.put(data, name)
        try:
            cur = db().execute(
                "INSERT INTO files(original_name, storage_key, folder_id, owner_id, size_bytes, mime_type, sha256) "
                "VALUES (?,?,?,?,?,?,?)",
                (name, key, folder_id, g.user["id"], len(data),
                 mimetypes.guess_type(name)[0] or "application/octet-stream",
                 hashlib.sha256(data).hexdigest()))
            fid = cur.lastrowid
            db().execute("INSERT INTO file_metadata(file_id, title, subject, description, tags) VALUES (?,?,?,?,?)",
                         (fid, request.form.get("title") or name, request.form.get("subject"),
                          request.form.get("description"), request.form.get("tags")))
            set_file_roles(fid, roles)
            db().commit()
        except Exception:
            db().rollback(); store.delete(key); raise      # не оставляем «осиротевший» объект в облаке
        log("upload", fid, name)
        return jsonify(file_json(file_row(fid))), 201

    @app.get("/api/files/<int:fid>")
    @auth("view")
    def get_file(fid):
        r = file_row(fid)
        if not r:
            return jsonify(error="not found"), 404
        if not can_see(r):
            return jsonify(error="not found"), 404
        log("view", fid)
        return jsonify(file_json(r))

    @app.get("/api/files/<int:fid>/download")
    @auth("download")
    def download(fid):
        r = file_row(fid)
        if not r:
            return jsonify(error="not found"), 404
        if not can_see(r):
            log("denied", fid, "download"); return jsonify(error="not found"), 404
        data = store.get(r["storage_key"])
        log("download", fid, r["original_name"])
        return send_file(io.BytesIO(data), mimetype=r["mime_type"], as_attachment=True,
                         download_name=r["original_name"])

    def owner_check(r, own_perm, any_perm):
        if own_perm == "edit_own":
            return can_edit_file(r)
        return can(any_perm) or (can(own_perm) and r["owner_id"] == g.user["id"])

    @app.get("/api/files/<int:fid>/collaborators")
    @auth("view")
    def get_collaborators(fid):
        fr = file_row(fid)
        if not fr or not can_see(fr):
            return jsonify(error="not found"), 404
        if not can_manage_collaborators(fr):
            return jsonify(error="forbidden"), 403
        users = db().execute("SELECT id, username, full_name FROM users WHERE id<>? ORDER BY full_name, username",
                             (fr["owner_id"],)).fetchall()
        ids = [r["user_id"] for r in db().execute(
            "SELECT user_id FROM file_collaborators WHERE file_id=? ORDER BY user_id", (fid,))]
        return jsonify(users=[dict(u) for u in users], collaborator_ids=ids)

    @app.put("/api/files/<int:fid>/collaborators")
    @auth("view")
    def set_collaborators(fid):
        fr = file_row(fid)
        if not fr or not can_see(fr):
            return jsonify(error="not found"), 404
        if not can_manage_collaborators(fr):
            return jsonify(error="forbidden"), 403
        data = request.get_json(silent=True) or {}
        ids = data.get("user_ids")
        if not isinstance(ids, list) or any(type(uid) is not int for uid in ids):
            return jsonify(error="user_ids must be a list of user IDs"), 400
        ids = sorted(set(ids) - {fr["owner_id"]})
        if ids:
            marks = ",".join("?" for _ in ids)
            found = {r["id"] for r in db().execute(f"SELECT id FROM users WHERE id IN ({marks})", ids)}
            if found != set(ids):
                return jsonify(error="unknown user"), 400
        db().execute("DELETE FROM file_collaborators WHERE file_id=?", (fid,))
        db().executemany("INSERT INTO file_collaborators(file_id,user_id,added_by) VALUES (?,?,?)",
                         [(fid, uid, g.user["id"]) for uid in ids])
        db().commit()
        log("collaborators_update", fid, f"users={len(ids)}")
        return jsonify(collaborator_ids=ids)

    @app.put("/api/files/<int:fid>")
    @auth()
    def update_meta(fid):
        r = file_row(fid)
        if not r:
            return jsonify(error="not found"), 404
        if not owner_check(r, "edit_own", "edit_any"):
            log("denied", fid, "update"); return jsonify(error="forbidden"), 403
        d = request.get_json(silent=True) or {}
        roles = parse_roles(d["roles"]) if "roles" in d else None
        if "roles" in d and roles is None:
            return jsonify(error="roles must be teacher and/or student"), 400
        if roles is not None:
            set_file_roles(fid, roles)
        db().execute("UPDATE file_metadata SET title=?, subject=?, description=?, tags=? WHERE file_id=?",
                     tuple(d.get(k, r[k]) for k in ("title", "subject", "description", "tags")) + (fid,))
        if "folder_id" in d:
            db().execute("UPDATE files SET folder_id=? WHERE id=?", (d["folder_id"], fid))
        db().commit()
        log("update", fid)
        return jsonify(file_json(file_row(fid)))

    @app.delete("/api/files/<int:fid>")
    @auth()
    def delete_file(fid):
        r = file_row(fid)
        if not r:
            return jsonify(error="not found"), 404
        if not owner_check(r, "delete_own", "delete_any"):
            log("denied", fid, "delete"); return jsonify(error="forbidden"), 403
        store.delete(r["storage_key"])
        db().execute("DELETE FROM files WHERE id=?", (fid,))
        db().commit()
        log("delete", fid, r["original_name"])
        return jsonify(ok=True)

    @app.put("/api/files/<int:fid>/content")
    @auth()
    def replace_content(fid):
        """Заменить файл новой версией (имя, метаданные и ссылки сохраняются)."""
        r = file_row(fid)
        if not r:
            return jsonify(error="not found"), 404
        if not owner_check(r, "edit_own", "edit_any"):
            log("denied", fid, "replace"); return jsonify(error="forbidden"), 403
        f = request.files.get("file")
        if not f:
            return jsonify(error="file required"), 400
        data = f.read()
        new_key = store.put(data, r["original_name"])
        db().execute("UPDATE files SET storage_key=?, size_bytes=?, sha256=?, uploaded_at=CURRENT_TIMESTAMP WHERE id=?",
                     (new_key, len(data), hashlib.sha256(data).hexdigest(), fid))
        db().commit()
        store.delete(r["storage_key"])
        log("replace", fid, r["original_name"])
        return jsonify(file_json(file_row(fid)))

    # --- общий доступ по ссылке ---
    @app.post("/api/files/<int:fid>/share")
    @auth("share")
    def share(fid):
        fr = file_row(fid)
        if not fr or not can_see(fr):
            return jsonify(error="not found"), 404
        days = min(max(int((request.get_json(silent=True) or {}).get("days", 7)), 1), 30)
        token = secrets.token_urlsafe(24)
        db().execute("INSERT INTO share_links(token, file_id, created_by, expires_at) "
                     "VALUES (?,?,?, datetime('now', ?))", (token, fid, g.user["id"], f"+{days} days"))
        db().commit()
        log("share_create", fid, f"{days} дн.")
        return jsonify(url=request.host_url + "s/" + token, expires_in_days=days), 201

    @app.get("/s/<token>")
    def shared_download(token):
        r = db().execute("SELECT file_id FROM share_links WHERE token=? AND expires_at > datetime('now')",
                         (token,)).fetchone()
        fr = file_row(r["file_id"]) if r else None
        if not fr:
            return jsonify(error="link expired or invalid"), 404
        log("share_download", fr["id"], token[:6] + "…", user_id=None)
        return send_file(io.BytesIO(store.get(fr["storage_key"])), mimetype=fr["mime_type"],
                         as_attachment=True, download_name=fr["original_name"])

    # --- Telegram-бот ---
    def bot_only(fn):
        """Служебные запросы бота: заголовок X-Bot-Secret должен совпасть с переменной BOT_SECRET."""
        @wraps(fn)
        def wrapper(*a, **kw):
            secret = os.environ.get("BOT_SECRET", "")
            given = request.headers.get("X-Bot-Secret", "")
            if not secret or not hmac.compare_digest(given.encode(), secret.encode()):
                return jsonify(error="forbidden"), 403
            return fn(*a, **kw)
        return wrapper

    @app.post("/api/telegram/code")
    @auth()
    def telegram_code():
        """Одноразовый код (10 минут): пользователь отправляет его боту командой /link."""
        db().execute("DELETE FROM link_codes WHERE user_id=? OR expires_at < datetime('now')", (g.user["id"],))
        for _ in range(5):
            code = f"{secrets.randbelow(10 ** 6):06d}"
            try:
                db().execute("INSERT INTO link_codes(code, user_id, expires_at) "
                             "VALUES (?,?, datetime('now','+10 minutes'))", (code, g.user["id"]))
                db().commit()
                return jsonify(code=code, expires_in_minutes=10), 201
            except sqlite3.IntegrityError:
                continue
        return jsonify(error="try again"), 503

    @app.post("/api/bot/link")
    @bot_only
    def bot_link():
        d = request.get_json(silent=True) or {}
        row = db().execute("SELECT c.user_id, u.username, u.full_name, r.name AS role FROM link_codes c "
                           "JOIN users u ON u.id=c.user_id JOIN roles r ON r.id=u.role_id "
                           "WHERE c.code=? AND c.expires_at > datetime('now')", (str(d.get("code", "")),)).fetchone()
        if not row or not isinstance(d.get("tg_id"), int):
            return jsonify(error="invalid or expired code"), 400
        db().execute("INSERT OR REPLACE INTO telegram_links(tg_id, user_id) VALUES (?,?)", (d["tg_id"], row["user_id"]))
        db().execute("DELETE FROM link_codes WHERE code=?", (d["code"],))       # код одноразовый
        db().commit()
        log("tg_link", user_id=row["user_id"], details=f"tg {d['tg_id']}")
        return jsonify(username=row["username"], full_name=row["full_name"], role=row["role"])

    @app.post("/api/bot/unlink")
    @bot_only
    def bot_unlink():
        tg = (request.get_json(silent=True) or {}).get("tg_id")
        row = db().execute("SELECT user_id FROM telegram_links WHERE tg_id=?", (tg,)).fetchone()
        if row:
            db().execute("DELETE FROM telegram_links WHERE tg_id=?", (tg,)); db().commit()
            log("tg_unlink", user_id=row["user_id"], details=f"tg {tg}")
        return jsonify(ok=bool(row))

    @app.post("/api/bot/token")
    @bot_only
    def bot_token():
        """Токен привязанного пользователя: бот действует с его ролью и правами."""
        tg = (request.get_json(silent=True) or {}).get("tg_id")
        row = db().execute("SELECT user_id FROM telegram_links WHERE tg_id=?", (tg,)).fetchone()
        if not row:
            return jsonify(error="not linked"), 404
        return jsonify(token=signer.dumps({"uid": row["user_id"]}))

    @app.get("/api/bot/notifications")
    @bot_only
    def bot_notifications():
        rows=db().execute("SELECT id,chat_id,message FROM bot_notifications WHERE sent_at IS NULL ORDER BY id LIMIT 100").fetchall()
        return jsonify(notifications=[dict(r) for r in rows])

    @app.post("/api/bot/notifications/ack")
    @bot_only
    def bot_notifications_ack():
        ids=(request.get_json(silent=True) or {}).get("ids")
        if not isinstance(ids,list) or any(type(item) is not int for item in ids):
            return jsonify(error="ids must be a list of integers"),400
        if ids:
            marks=",".join("?" for _ in ids)
            db().execute(f"UPDATE bot_notifications SET sent_at=CURRENT_TIMESTAMP WHERE id IN ({marks})",ids)
            db().commit()
        return jsonify(ok=True)

    @app.get("/api/bot/new_files")
    @bot_only
    def bot_new_files():
        """Новые материалы для уведомлений. Без параметра after возвращает только текущий максимум."""
        mx = db().execute("SELECT COALESCE(MAX(id),0) AS m FROM files").fetchone()["m"]
        after = request.args.get("after", type=int)
        if after is None:
            return jsonify(files=[], max_id=mx)
        out = []
        for f in db().execute("SELECT f.id, f.owner_id, COALESCE(m.title, f.original_name) AS title, m.subject "
                              "FROM files f LEFT JOIN file_metadata m ON m.file_id=f.id WHERE f.id>? ORDER BY f.id",
                              (after,)):
            rec = [r["tg_id"] for r in db().execute(
                "SELECT t.tg_id FROM telegram_links t JOIN users u ON u.id=t.user_id JOIN roles ro ON ro.id=u.role_id "
                "WHERE t.user_id != ? AND (NOT EXISTS (SELECT 1 FROM file_access a WHERE a.file_id=?) "
                "OR ro.name='admin' OR EXISTS (SELECT 1 FROM file_access a WHERE a.file_id=? AND a.role_id=u.role_id))",
                (f["owner_id"], f["id"], f["id"]))]
            out.append({"id": f["id"], "title": f["title"], "subject": f["subject"], "recipients": rec})
        return jsonify(files=out, max_id=max(mx, after))

    # --- администрирование ---
    @app.put("/api/users/<int:uid>/role")
    @auth("manage_users")
    def set_role(uid):
        role = db().execute("SELECT id FROM roles WHERE name=?", ((request.get_json(silent=True) or {}).get("role"),)).fetchone()
        if not role:
            return jsonify(error="unknown role"), 400
        if uid == g.user["id"]:
            return jsonify(error="cannot change own role"), 400
        cur = db().execute("UPDATE users SET role_id=? WHERE id=?", (role["id"], uid))
        db().commit()
        if not cur.rowcount:
            return jsonify(error="not found"), 404
        log("role_change", details=f"user {uid} -> {request.get_json()['role']}")
        return jsonify(ok=True)

    @app.get("/api/users")
    @auth("manage_users")
    def users():
        rows = db().execute("SELECT u.id, u.username, u.full_name, u.email, r.name AS role, u.created_at "
                            "FROM users u JOIN roles r ON r.id=u.role_id ORDER BY u.id").fetchall()
        return jsonify([dict(r) for r in rows])

    @app.post("/api/users")
    @auth("manage_users")
    def add_user():
        d = request.get_json(silent=True) or {}
        role = db().execute("SELECT id FROM roles WHERE name=?", (d.get("role"),)).fetchone()
        if not (d.get("username") and d.get("full_name") and len(d.get("password", "")) >= 6 and role):
            return jsonify(error="username, full_name, role, password(>=6) required"), 400
        try:
            cur = db().execute("INSERT INTO users(username, full_name, email, password_hash, role_id) VALUES (?,?,?,?,?)",
                               (d["username"], d["full_name"], d.get("email"), generate_password_hash(d["password"]), role["id"]))
            db().commit()
        except sqlite3.IntegrityError:
            return jsonify(error="username exists"), 409
        log("user_create", details=d["username"])
        return jsonify(id=cur.lastrowid), 201

    @app.get("/api/logs")
    @auth("view_logs")
    def logs():
        rows = db().execute("SELECT l.id, l.at, u.username, l.action, l.file_id, l.ip, l.details "
                            "FROM access_logs l LEFT JOIN users u ON u.id=l.user_id "
                            "ORDER BY l.id DESC LIMIT ?", (min(int(request.args.get("limit", 100)), 500),)).fetchall()
        return jsonify([dict(r) for r in rows])

    return app


if __name__ == "__main__":
    create_app().run(host="127.0.0.1", port=int(os.environ.get("PORT", 5000)))
