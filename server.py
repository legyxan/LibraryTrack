#!/usr/bin/env python3
"""LibraryTrack — бэкенд. База данных: MySQL (по умолчанию, см. config.json) или SQLite.
Для MySQL нужен драйвер PyMySQL:  pip install -r requirements.txt

Запуск:            python3 server.py            -> http://127.0.0.1:8000
Другой порт:       python3 server.py --port 8080 --host 0.0.0.0
Новый пароль:      python3 server.py --set-password НОВЫЙ_ПАРОЛЬ
Восстановление:    python3 server.py --restore data/backups/library-XXXX.db
"""
import argparse, hashlib, hmac, json, os, re, secrets, shutil, sqlite3, sys, threading, time
from datetime import date, datetime, timedelta
from decimal import Decimal
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlparse

import reports

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
DB_PATH = DATA / "library.db"
BACKUPS = DATA / "backups"
PUBLIC = ROOT / "public"
SEED = ROOT / "seed.json"
STATUSES = ("В библиотеке", "Выдан", "Утерян", "Списан")
LIT_KINDS = ("Художественная", "Учебная")
READER_KINDS = ("Студент", "Преподаватель")
SESSION_TTL = 12 * 3600
LOCK = threading.RLock()  # одна запись за раз: выдача/возврат целостны

SCHEMA = """
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, login TEXT UNIQUE NOT NULL, name TEXT NOT NULL, salt TEXT NOT NULL, hash TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id), expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS books(id INTEGER PRIMARY KEY, title TEXT NOT NULL, authors TEXT NOT NULL, publisher TEXT NOT NULL DEFAULT '',
  year INTEGER, isbn TEXT NOT NULL DEFAULT '', category TEXT NOT NULL, description TEXT NOT NULL DEFAULT '', archived INTEGER NOT NULL DEFAULT 0,
  lit TEXT NOT NULL DEFAULT 'Учебная');
CREATE TABLE IF NOT EXISTS copies(id INTEGER PRIMARY KEY, inv TEXT NOT NULL UNIQUE COLLATE NOCASE, book_id INTEGER NOT NULL REFERENCES books(id),
  status TEXT NOT NULL CHECK(status IN ('В библиотеке','Выдан','Утерян','Списан')), price REAL, reg_date TEXT NOT NULL, checked TEXT NOT NULL DEFAULT '',
  wo_date TEXT NOT NULL DEFAULT '', wo_reason TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS readers(id INTEGER PRIMARY KEY, ticket TEXT NOT NULL UNIQUE COLLATE NOCASE, fio TEXT NOT NULL, student TEXT UNIQUE COLLATE NOCASE,
  grp TEXT NOT NULL DEFAULT '', reg_date TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('Активен','Неактивен')),
  birth_year TEXT NOT NULL DEFAULT '', nationality TEXT NOT NULL DEFAULT '', education TEXT NOT NULL DEFAULT '', profession TEXT NOT NULL DEFAULT '',
  school TEXT NOT NULL DEFAULT '', address TEXT NOT NULL DEFAULT '', phone TEXT NOT NULL DEFAULT '', passport TEXT NOT NULL DEFAULT '',
  passport_issued TEXT NOT NULL DEFAULT '', reader_since TEXT NOT NULL DEFAULT '',
  kind TEXT NOT NULL DEFAULT 'Студент', reg_years TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS loans(id INTEGER PRIMARY KEY, copy_id INTEGER NOT NULL REFERENCES copies(id), reader_id INTEGER NOT NULL REFERENCES readers(id),
  issued TEXT NOT NULL, due TEXT NOT NULL, returned TEXT NOT NULL DEFAULT '', user_name TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS one_active_loan ON loans(copy_id) WHERE returned='';
CREATE TABLE IF NOT EXISTS journal(id INTEGER PRIMARY KEY, user_name TEXT NOT NULL, action TEXT NOT NULL, at TEXT NOT NULL, type TEXT NOT NULL, ref_id INTEGER, note TEXT NOT NULL DEFAULT '');
CREATE TABLE IF NOT EXISTS writeoff_items(id INTEGER PRIMARY KEY AUTOINCREMENT, batch_id INTEGER NOT NULL, copy_id INTEGER NOT NULL,
  old_status TEXT NOT NULL, old_date TEXT NOT NULL DEFAULT '', old_reason TEXT NOT NULL DEFAULT '',
  new_status TEXT NOT NULL, new_date TEXT NOT NULL DEFAULT '', new_reason TEXT NOT NULL DEFAULT '');
"""
TRIGGERS = """
CREATE TRIGGER IF NOT EXISTS journal_no_update BEFORE UPDATE ON journal BEGIN SELECT RAISE(ABORT,'journal is append-only'); END;
CREATE TRIGGER IF NOT EXISTS journal_no_delete BEFORE DELETE ON journal BEGIN SELECT RAISE(ABORT,'journal is append-only'); END;
CREATE TRIGGER IF NOT EXISTS loans_no_delete BEFORE DELETE ON loans BEGIN SELECT RAISE(ABORT,'loan history cannot be deleted'); END;
"""
DROP_TRIGGERS = "DROP TRIGGER IF EXISTS journal_no_update; DROP TRIGGER IF EXISTS journal_no_delete; DROP TRIGGER IF EXISTS loans_no_delete;"

READER_EXTRA = ("birthYear", "nationality", "education", "profession", "school", "address", "phone", "passport", "passportIssued", "readerSince")
COL = {"birthYear": "birth_year", "passportIssued": "passport_issued", "readerSince": "reader_since"}


def today(): return date.today().isoformat()
def now(): return datetime.now().strftime("%Y-%m-%dT%H:%M:%S")
def col(k): return COL.get(k, k)


# ---------- настройки подключения к базе ----------
def load_config():
    cfg = {"report": {}, "db": "sqlite", "mysql": {"host": "127.0.0.1", "port": 3306, "user": "root", "password": "", "database": "library_db"}}
    f = ROOT / "config.json"
    if f.exists():
        try: u = json.loads(f.read_text("utf-8-sig"))
        except ValueError as e: sys.exit(f"config.json: ошибка формата JSON: {e}")
        cfg["db"] = u.get("db", cfg["db"]); cfg["mysql"].update(u.get("mysql", {})); cfg["report"] = u.get("report", {})
    env = os.environ
    cfg["db"] = str(env.get("LT_DB", cfg["db"])).lower()
    for k, e in (("host", "LT_MYSQL_HOST"), ("port", "LT_MYSQL_PORT"), ("user", "LT_MYSQL_USER"), ("password", "LT_MYSQL_PASSWORD"), ("database", "LT_MYSQL_DB")):
        if e in env: cfg["mysql"][k] = env[e]
    cfg["mysql"]["port"] = int(cfg["mysql"]["port"])
    if cfg["db"] not in ("mysql", "sqlite"): sys.exit("config.json: поле db должно быть \"mysql\" или \"sqlite\".")
    return cfg


CONFIG = load_config()
MYSQL = CONFIG["db"] == "mysql"
MYSQL_SCHEMA = ROOT / "sql" / "mysql_schema.sql"
BACKUP_EXT = ".sql" if MYSQL else ".db"
pymysql = None
if MYSQL:
    try: import pymysql, pymysql.cursors
    except ImportError: sys.exit("Для работы с MySQL установите драйвер:  pip install -r requirements.txt   (или: pip install pymysql cryptography)")
INTEGRITY_ERRORS = (sqlite3.IntegrityError,) + ((pymysql.err.IntegrityError,) if MYSQL else ())

TABLE_COLS = dict(
    users=("id", "login", "name", "salt", "hash"),
    books=("id", "title", "authors", "publisher", "year", "isbn", "category", "description", "archived", "lit"),
    readers=("id", "ticket", "fio", "student", "grp", "reg_date", "status", "birth_year", "nationality", "education", "profession", "school", "address", "phone", "passport", "passport_issued", "reader_since", "kind", "reg_years"),
    copies=("id", "inv", "book_id", "status", "price", "reg_date", "checked", "wo_date", "wo_reason"),
    loans=("id", "copy_id", "reader_id", "issued", "due", "returned", "user_name"),
    journal=("id", "user_name", "action", "at", "type", "ref_id", "note"),
    writeoff_items=("id", "batch_id", "copy_id", "old_status", "old_date", "old_reason", "new_status", "new_date", "new_reason"))


# ---------- MySQL: тонкая обёртка с тем же интерфейсом, что у sqlite3 ----------
def my_sql(sql):
    """Перевод запросов, написанных в стиле SQLite, на диалект MySQL."""
    sql = re.sub(r"\s+COLLATE\s+NOCASE", "", sql, flags=re.I)             # utf8mb4_unicode_ci и так регистронезависима
    sql = re.sub(r"([\w.]*\breturned)\s*!=\s*''", r"\1 IS NOT NULL", sql)  # в MySQL «не возвращена» = returned IS NULL
    sql = re.sub(r"([\w.]*\breturned)\s*=\s*''", r"\1 IS NULL", sql)
    sql = sql.replace("id IS NOT ?", "NOT (id <=> ?)")
    if sql.strip().upper() == "BEGIN IMMEDIATE": return "START TRANSACTION"
    return sql.replace("?", "%s")


def my_row(row):
    """NULL -> '', даты -> строки ISO, Decimal -> float (интерфейс сервера работает со строками)."""
    if row is None: return None
    out = {}
    for k, v in row.items():
        if v is None: v = ""
        elif isinstance(v, datetime): v = v.strftime("%Y-%m-%dT%H:%M:%S")
        elif isinstance(v, date): v = v.isoformat()
        elif isinstance(v, Decimal): v = float(v)
        out[k] = v
    return out


class MyCur:
    def __init__(self, cur): self.cur = cur
    lastrowid = property(lambda self: self.cur.lastrowid)
    def fetchone(self): return my_row(self.cur.fetchone())
    def fetchall(self): return [my_row(r) for r in self.cur.fetchall()]
    def __iter__(self): return iter(self.fetchall())


class MyDb:
    def __init__(self, conn): self.conn = conn
    def execute(self, sql, params=()):
        cur = self.conn.cursor()
        cur.execute(my_sql(sql), tuple(None if p == "" else p for p in params) or None)  # пустая строка -> NULL (даты, числа)
        return MyCur(cur)
    def raw(self, sql): self.conn.cursor().execute(sql)  # как есть: без перевода диалекта и подстановки параметров
    def script(self, text):
        for st in sql_statements(text): self.raw(st)
    def raw_rows(self, table):
        cur = self.conn.cursor(); cur.execute(f"SELECT {','.join(TABLE_COLS[table])} FROM {table} ORDER BY id"); return cur.fetchall()
    def close(self): self.conn.close()


def sql_statements(text):
    """Делит SQL-файл на команды (каждая заканчивается ';' в конце строки). Команды выбора БД пропускаются."""
    buf = []
    for line in text.splitlines():
        if not buf and (not line.strip() or line.lstrip().startswith("--")): continue
        buf.append(line)
        if line.rstrip().endswith(";"):
            st = "\n".join(buf).strip().rstrip(";"); buf = []
            if re.match(r"(USE|CREATE\s+DATABASE)\b", st, re.I): continue
            yield st


def mysql_connect(database=True):
    c = CONFIG["mysql"]
    kw = dict(host=c["host"], port=c["port"], user=c["user"], password=c["password"], charset="utf8mb4", autocommit=True,
              cursorclass=pymysql.cursors.DictCursor, connect_timeout=10)
    if database: kw["database"] = c["database"]
    return pymysql.connect(**kw)


def mysql_ensure_database():
    conn = mysql_connect(database=False)
    try: conn.cursor().execute(f"CREATE DATABASE IF NOT EXISTS `{CONFIG['mysql']['database']}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
    finally: conn.close()


def connect():
    if MYSQL: return MyDb(mysql_connect())
    c = sqlite3.connect(DB_PATH, timeout=10, isolation_level=None, check_same_thread=False)
    c.row_factory = sqlite3.Row
    c.execute("PRAGMA foreign_keys=ON"); c.execute("PRAGMA journal_mode=WAL")
    return c


def triggers(db, on):
    """Выключает/включает защиту журнала и истории выдач (нужно только для сброса демо-данных и восстановления)."""
    if not MYSQL:  # execute по одной команде (executescript завершил бы текущую транзакцию)
        for name in ("journal_no_update", "journal_no_delete", "loans_no_delete"): db.execute(f"DROP TRIGGER IF EXISTS {name}")
        if on:
            for st in re.findall(r"CREATE TRIGGER.*?END;", TRIGGERS, re.S): db.execute(st)
        return
    stmts = list(sql_statements(MYSQL_SCHEMA.read_text("utf8")))
    for st in stmts:
        if re.match(r"DROP\s+TRIGGER", st, re.I): db.raw(st)
    if on:
        for st in stmts:
            if re.match(r"CREATE\s+TRIGGER", st, re.I): db.raw(st)


def hash_pw(pw, salt): return hashlib.pbkdf2_hmac("sha256", pw.encode(), bytes.fromhex(salt), 200_000).hex()


def set_user(db, login, password, name="Сотрудник библиотеки"):
    salt = secrets.token_hex(16)
    upsert = ("ON DUPLICATE KEY UPDATE salt=VALUES(salt),hash=VALUES(hash)" if MYSQL else "ON CONFLICT(login) DO UPDATE SET salt=excluded.salt,hash=excluded.hash")
    db.execute("INSERT INTO users(login,name,salt,hash) VALUES(?,?,?,?) " + upsert, (login, name, salt, hash_pw(password, salt)))


def shift(s, delta):
    if not s: return s
    return (date.fromisoformat(s[:10]) + timedelta(days=delta)).isoformat() + s[10:]


def ins(db, table, values):
    cols = TABLE_COLS[table]
    db.execute(f"INSERT INTO {table}({','.join(cols)}) VALUES({','.join('?' * len(cols))})", values)


def load_seed(db):
    """Демо-данные; все даты сдвигаются так, чтобы просрочки были актуальны на сегодня.
    Возвращает False, если файла seed.json нет (тогда база остаётся пустой)."""
    if not SEED.exists(): return False
    seed = json.loads(SEED.read_text("utf8"))
    delta = (date.today() - date.fromisoformat(seed["base"])).days
    for b in seed["books"]:
        ins(db, "books", (b["id"], b["title"], json.dumps(b["authors"], ensure_ascii=False), b["publisher"],
                          b["year"] or None, b["isbn"], b["category"], b["description"], int(b["archived"]),
                          b.get("lit") or ("Художественная" if b["category"].lower() in FICTION_CATS else "Учебная")))
    for r in seed["readers"]:
        ins(db, "readers", (r["id"], r["ticket"], r["fio"], r["student"], r["group"], shift(r["regDate"], delta), r["status"], *[r.get(k, "") for k in READER_EXTRA],
                           r.get("kind", "Студент"), r.get("years") or str(shift(r["regDate"], delta))[:4]))
    for c in seed["copies"]:
        ins(db, "copies", (c["id"], c["inv"], c["bookId"], c["status"], c["price"], shift(c["regDate"], delta), shift(c["checked"], delta),
                         shift(c["checked"] or c["regDate"], delta) if c["status"] == "Списан" else "", "Списан по результатам проверки" if c["status"] == "Списан" else ""))
    for l in seed["loans"]:
        ins(db, "loans", (l["id"], l["copyId"], l["readerId"], shift(l["issued"], delta), shift(l["due"], delta), shift(l["returned"], delta), l["user"]))
    for g in seed["log"]:
        ins(db, "journal", (g["id"], g["user"], g["action"], shift(g["at"], delta), g["type"], g["refId"], g["note"]))
    return True


# ---------- миграция существующей базы (версия 2) ----------
FICTION_CATS = ("литература", "художественная литература", "художественная", "проза", "поэзия", "фантастика", "детектив", "классика")
V2_COLUMNS = (  # таблица, столбец, определение для SQLite, определение для MySQL
    ("books", "lit", "TEXT NOT NULL DEFAULT 'Учебная'", "VARCHAR(20) NOT NULL DEFAULT 'Учебная'"),
    ("readers", "kind", "TEXT NOT NULL DEFAULT 'Студент'", "VARCHAR(20) NOT NULL DEFAULT 'Студент'"),
    ("readers", "reg_years", "TEXT NOT NULL DEFAULT ''", "VARCHAR(50) DEFAULT NULL"),
    ("copies", "wo_date", "TEXT NOT NULL DEFAULT ''", "DATE DEFAULT NULL"),
    ("copies", "wo_reason", "TEXT NOT NULL DEFAULT ''", "VARCHAR(255) DEFAULT NULL"),
)


def ddl(db, sql):
    if MYSQL: db.raw(sql)
    else: db.execute(sql)


def table_info(db, table):
    """{столбец: допускает ли NULL}"""
    if MYSQL:
        return {r["n"]: r["nl"] == "YES" for r in db.execute("SELECT COLUMN_NAME AS n, IS_NULLABLE AS nl FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() AND TABLE_NAME=?", (table,))}
    return {r["name"]: not r["notnull"] for r in db.execute(f"PRAGMA table_info({table})")}


def migrate(db):
    """Добавляет недостающие столбцы в уже созданную базу и переносит старые данные. Безопасно запускать при каждом старте."""
    added = set()
    for table, column, d_sqlite, d_mysql in V2_COLUMNS:
        if column not in table_info(db, table):
            ddl(db, f"ALTER TABLE {table} ADD COLUMN {column} {d_mysql if MYSQL else d_sqlite}"); added.add(column)
    if "lit" in added:
        for b in db.execute("SELECT id, category FROM books").fetchall():  # сравнение в Python: LOWER() в SQLite не понимает кириллицу
            if str(b["category"]).strip().lower() in FICTION_CATS: db.execute("UPDATE books SET lit='Художественная' WHERE id=?", (b["id"],))
    if "reg_years" in added:
        ddl(db, "UPDATE readers SET reg_years=" + ("CAST(YEAR(reg_date) AS CHAR)" if MYSQL else "substr(reg_date,1,4)"))
    info = table_info(db, "readers")
    if MYSQL:  # у преподавателя нет студенческого билета и группы
        if not info["student"]: ddl(db, "ALTER TABLE readers MODIFY student VARCHAR(50) DEFAULT NULL")
        if not info["grp"]: ddl(db, "ALTER TABLE readers MODIFY grp VARCHAR(50) DEFAULT NULL")
    elif not info["student"]:  # SQLite не умеет менять ограничения: пересоздаём таблицу
        cols = ",".join(TABLE_COLS["readers"])
        create = re.search(r"CREATE TABLE IF NOT EXISTS readers\(.*?\);", SCHEMA, re.S).group(0).replace("readers(", "readers_new(", 1)
        db.execute("PRAGMA foreign_keys=OFF"); db.execute("BEGIN")
        try:
            db.execute(create)
            db.execute(f"INSERT INTO readers_new({cols}) SELECT " + cols.replace("student", "NULLIF(student,'')", 1) + " FROM readers")
            db.execute("DROP TABLE readers"); db.execute("ALTER TABLE readers_new RENAME TO readers"); db.execute("COMMIT")
        except Exception: db.execute("ROLLBACK"); raise
        finally: db.execute("PRAGMA foreign_keys=ON")


def init_db():
    DATA.mkdir(exist_ok=True); BACKUPS.mkdir(exist_ok=True)
    if MYSQL: mysql_ensure_database()
    db = connect()
    if MYSQL: db.script(MYSQL_SCHEMA.read_text("utf8"))  # идемпотентно: таблицы IF NOT EXISTS, триггеры пересоздаются
    else: db.executescript(SCHEMA)
    migrate(db)
    where = (f"MySQL {CONFIG['mysql']['host']}:{CONFIG['mysql']['port']}, БД {CONFIG['mysql']['database']}" if MYSQL else str(DB_PATH))
    if not db.execute("SELECT 1 FROM users").fetchone():
        pw = os.environ.get("LT_PASSWORD", "library")
        set_user(db, os.environ.get("LT_LOGIN", "librarian"), pw)
        if os.environ.get("LT_NO_DEMO") != "1" and not load_seed(db):
            print("[warn] файл seed.json не найден: база создана пустой (демо-данные не загружены)")
        triggers(db, True)
        print(f"[init] создана база {where}; логин: {os.environ.get('LT_LOGIN','librarian')}, пароль: {'из LT_PASSWORD' if 'LT_PASSWORD' in os.environ else 'library (смените: --set-password)'}")
    else:
        triggers(db, True)
        print(f"[init] база: {where}")
    db.close()


# ---------- резервные копии ----------
def sql_lit(v):
    if v is None: return "NULL"
    if isinstance(v, bool): return str(int(v))
    if isinstance(v, (int, float, Decimal)): return str(v)
    return "'" + str(v).replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n").replace("\r", "\\r").replace("\0", "\\0") + "'"


def mysql_dump(db):
    """Резервная копия MySQL: самодостаточный .sql со всеми данными (каждая команда в одной строке).
    Восстановление: python3 server.py --restore файл.sql  или  mysql библиотека_бд < файл.sql"""
    stmts = list(sql_statements(MYSQL_SCHEMA.read_text("utf8")))
    out = [f"-- LibraryTrack: резервная копия {now()}", "SET FOREIGN_KEY_CHECKS=0;"]
    out += [x + ";" for x in stmts if re.match(r"DROP\s+TRIGGER", x, re.I)]
    out += [f"DELETE FROM {tb};" for tb in ("sessions", "writeoff_items", "loans", "copies", "readers", "books", "journal", "users")]
    for tb in ("users", "books", "readers", "copies", "loans", "journal", "writeoff_items"):
        for r in db.raw_rows(tb):
            out.append(f"INSERT INTO {tb}({','.join(TABLE_COLS[tb])}) VALUES({','.join(sql_lit(r[c]) for c in TABLE_COLS[tb])});")
    out += [x + ";" for x in stmts if re.match(r"CREATE\s+TRIGGER", x, re.I)]
    out.append("SET FOREIGN_KEY_CHECKS=1;")
    return "\n".join(out) + "\n"


def make_backup(tag="auto"):
    BACKUPS.mkdir(exist_ok=True)
    dst = BACKUPS / f"library-{datetime.now():%Y%m%d-%H%M%S}-{tag}{BACKUP_EXT}"
    with LOCK:
        if MYSQL:
            src = connect()
            try: dst.write_text(mysql_dump(src), "utf8")
            finally: src.close()
        else:
            src = connect(); out = sqlite3.connect(dst); src.backup(out); out.close(); src.close()
    files = sorted(BACKUPS.glob(f"library-*{BACKUP_EXT}"))
    for f in files[:-30]: f.unlink(missing_ok=True)
    return dst


def restore_mysql(path):
    db = connect()
    try: db.script(Path(path).read_text("utf8"))
    finally: db.close()


def backup_loop():
    while True:
        time.sleep(24 * 3600)
        try: make_backup("daily")
        except Exception as e: print("[backup] ошибка:", e)


# ---------- сериализация ----------
def j_book(r): return dict(id=r["id"], title=r["title"], authors=json.loads(r["authors"]), publisher=r["publisher"], year=r["year"] or "", isbn=r["isbn"],
                           category=r["category"], description=r["description"], archived=bool(r["archived"]), lit=r["lit"] or "Учебная")
def j_copy(r): return dict(id=r["id"], inv=r["inv"], bookId=r["book_id"], status=r["status"], price=r["price"], regDate=r["reg_date"], checked=r["checked"], woDate=r["wo_date"] or "", woReason=r["wo_reason"] or "")
def j_reader(r):
    d = dict(id=r["id"], ticket=r["ticket"], fio=r["fio"], student=r["student"] or "", group=r["grp"] or "", regDate=r["reg_date"], status=r["status"],
             kind=r["kind"] or "Студент")
    for k in READER_EXTRA: d[k] = str(r[col(k)] if r[col(k)] is not None else "")
    yrs = (r["reg_years"] or "").split(",")[:4]; d["years"] = yrs + [""] * (4 - len(yrs))
    return d
def j_loan(r): return dict(id=r["id"], copyId=r["copy_id"], readerId=r["reader_id"], issued=r["issued"], due=r["due"], returned=r["returned"], user=r["user_name"])
def j_log(r): return dict(id=r["id"], user=r["user_name"], action=r["action"], at=r["at"], type=r["type"], refId=r["ref_id"], note=r["note"])


def state(db):
    return dict(books=[j_book(r) for r in db.execute("SELECT * FROM books ORDER BY id")], copies=[j_copy(r) for r in db.execute("SELECT * FROM copies ORDER BY id")],
                readers=[j_reader(r) for r in db.execute("SELECT * FROM readers ORDER BY id")], loans=[j_loan(r) for r in db.execute("SELECT * FROM loans ORDER BY id")],
                log=[j_log(r) for r in db.execute("SELECT * FROM journal ORDER BY id")], serverDate=today())


class ApiError(Exception):
    def __init__(self, status, message, fields=None, errors=None):
        self.status, self.message, self.fields, self.errors = status, message, fields, errors


def log(db, user, action, typ, ref, note=""):
    cur = db.execute("INSERT INTO journal(user_name,action,at,type,ref_id,note) VALUES(?,?,?,?,?,?)", (user, action, now(), typ, ref, note))
    return cur.lastrowid


def norm_isbn(s): return "".join(ch for ch in str(s) if ch not in "- ").upper()
def s(v): return str(v).strip() if v is not None else ""

# Предельные длины текстовых полей (символов); проверяются на сервере, в формах те же значения стоят в maxlength
LIMITS = dict(title=200, publisher=150, category=100, description=2000, author=150, authors=20,
              fio=150, ticket=30, student=30, grp=30, extra=200, inv=50, reason=250)
def too_long(value, key): return len(value) > LIMITS[key]
def msg_len(key): return f"Не длиннее {LIMITS[key]} символов."


# ---------- бизнес-логика ----------
def clean_book(db, p, bid=None):
    f = {}
    v = dict(title=s(p.get("title")), publisher=s(p.get("publisher")), isbn=s(p.get("isbn")), category=s(p.get("category")), description=s(p.get("description")),
             lit=s(p.get("lit")) or "Учебная")
    if v["lit"] not in LIT_KINDS: f["lit"] = "Выберите вид литературы: художественная или учебная."
    au = p.get("authors") or []
    if isinstance(au, str): au = [a.strip() for a in au.replace(";", ",").split(",")]
    if not isinstance(au, list): au = []
    v["authors"] = [s(a) for a in au if s(a)]
    yr = s(p.get("year"))
    if not v["title"]: f["title"] = "Введите название."
    if not v["authors"]: f["authors"] = "Укажите хотя бы одного автора."
    if yr and (not yr.isdigit() or len(yr) != 4 or not 1400 <= int(yr) <= date.today().year + 1): f["year"] = f"Введите год в формате ГГГГ, не позже {date.today().year + 1}."
    if v["isbn"]:
        n = norm_isbn(v["isbn"])
        ok = (len(n) == 10 and n[:9].isdigit() and (n[9].isdigit() or n[9] == "X")) or (len(n) == 13 and n.isdigit())
        if not ok: f["isbn"] = "ISBN должен содержать 10 или 13 цифр."
    if not v["category"]: f["category"] = "Укажите категорию."
    for k in ("title", "publisher", "category", "description"):
        if too_long(v[k], k): f.setdefault(k, msg_len(k))
    if any(too_long(a, "author") for a in v["authors"]): f.setdefault("authors", f"Имя автора — не длиннее {LIMITS['author']} символов.")
    if len(v["authors"]) > LIMITS["authors"]: f.setdefault("authors", f"Не более {LIMITS['authors']} авторов.")
    if f: raise ApiError(400, "Проверьте форму.", fields=f)
    v["year"] = int(yr) if yr else None
    return v


def clean_reader(db, p, rid=None):
    f = {}
    v = dict(fio=s(p.get("fio")), ticket=s(p.get("ticket")), student=s(p.get("student")), grp=s(p.get("group")), reg_date=s(p.get("regDate")), status=s(p.get("status")) or "Активен",
             kind=s(p.get("kind")) or "Студент")
    for k in READER_EXTRA: v[col(k)] = s(p.get(k))
    if v["kind"] not in READER_KINDS: f["kind"] = "Выберите: студент или преподаватель."
    teacher = v["kind"] == "Преподаватель"
    if teacher: v["student"] = ""  # у преподавателя студенческого билета нет
    if not v["fio"]: f["fio"] = "Введите ФИО."
    elif len(v["fio"].split()) < 2: f["fio"] = "Укажите фамилию и имя."
    if not v["ticket"]: f["ticket"] = "Введите номер формуляра."
    elif db.execute("SELECT 1 FROM readers WHERE ticket=? COLLATE NOCASE AND id IS NOT ?", (v["ticket"], rid)).fetchone(): f["ticket"] = "Формуляр с таким номером уже есть."
    if not teacher:
        if not v["student"]: f["student"] = "Введите номер студенческого билета."
        elif db.execute("SELECT 1 FROM readers WHERE student=? COLLATE NOCASE AND id IS NOT ?", (v["student"], rid)).fetchone(): f["student"] = "Такой номер студенческого билета уже есть."
        if not v["grp"]: f["group"] = "Укажите группу."
    if not v["reg_date"]: f["regDate"] = "Укажите дату."
    if v["status"] not in ("Активен", "Неактивен"): f["status"] = "Недопустимый статус."
    if v["birth_year"] and not (v["birth_year"].isdigit() and 1900 <= int(v["birth_year"]) <= date.today().year): f["birthYear"] = "Год рождения: ГГГГ."
    # четыре клетки «Год» в формуляре: каждый год хранится отдельно
    yrs = p.get("years") or []
    if not isinstance(yrs, list): yrs = []
    yrs = ([s(y) for y in yrs] + [""] * 4)[:4]
    for y in yrs:
        if y and not (y.isdigit() and len(y) == 4 and 1900 <= int(y) <= date.today().year + 10): f["years"] = "Каждый год — четыре цифры (ГГГГ), например 2026."; break
    if not any(yrs) and v["reg_date"][:4].isdigit(): yrs[0] = v["reg_date"][:4]
    v["reg_years"] = ",".join(yrs) if any(yrs) else ""
    for k, field in (("fio", "fio"), ("ticket", "ticket"), ("student", "student"), ("grp", "group")):
        if too_long(v[k], k): f[field] = msg_len(k)
    for k in READER_EXTRA:
        if too_long(v[col(k)], "extra"): f.setdefault(k, msg_len("extra"))
    if f: raise ApiError(400, "Проверьте форму.", fields=f)
    if not v["student"]: v["student"] = None  # NULL, чтобы у нескольких преподавателей не конфликтовал UNIQUE
    return v


def op_book_save(db, user, p, bid=None):
    v = clean_book(db, p, bid); a = json.dumps(v["authors"], ensure_ascii=False)
    if bid is None:
        cur = db.execute("INSERT INTO books(title,authors,publisher,year,isbn,category,description,lit) VALUES(?,?,?,?,?,?,?,?)", (v["title"], a, v["publisher"], v["year"], v["isbn"], v["category"], v["description"], v["lit"]))
        bid = cur.lastrowid; log(db, user, "Создание записи", "book", bid, v["title"])
    else:
        if not db.execute("SELECT 1 FROM books WHERE id=?", (bid,)).fetchone(): raise ApiError(404, "Книга не найдена.")
        db.execute("UPDATE books SET title=?,authors=?,publisher=?,year=?,isbn=?,category=?,description=?,lit=? WHERE id=?", (v["title"], a, v["publisher"], v["year"], v["isbn"], v["category"], v["description"], v["lit"], bid))
        log(db, user, "Редактирование записи", "book", bid, v["title"])
    return {"id": bid}


def op_book_archive(db, user, bid):
    b = db.execute("SELECT * FROM books WHERE id=?", (bid,)).fetchone()
    if not b: raise ApiError(404, "Книга не найдена.")
    n = 0 if b["archived"] else 1
    db.execute("UPDATE books SET archived=? WHERE id=?", (n, bid))
    log(db, user, "Архивирование записи" if n else "Возврат из архива", "book", bid, b["title"])
    return {"id": bid}


def op_book_delete(db, user, bid):
    b = db.execute("SELECT * FROM books WHERE id=?", (bid,)).fetchone()
    if not b: raise ApiError(404, "Книга не найдена.")
    if db.execute("SELECT 1 FROM copies WHERE book_id=?", (bid,)).fetchone():
        raise ApiError(409, "Нельзя удалить книгу, на которую ссылаются экземпляры или история выдач. Используйте архив.")
    db.execute("DELETE FROM books WHERE id=?", (bid,)); log(db, user, "Удаление записи", "book", bid, b["title"])
    return {}


def op_copies_add(db, user, bid, p):
    b = db.execute("SELECT * FROM books WHERE id=?", (bid,)).fetchone()
    if not b: raise ApiError(404, "Книга не найдена.")
    invs = p.get("invs") or []
    if isinstance(invs, str):
        import re; invs = re.split(r"[\n,;]+", invs)
    if not isinstance(invs, list): invs = []
    invs = [s(x) for x in invs if s(x)]
    price, reg, chk = s(p.get("price")).replace(",", "."), s(p.get("regDate")), s(p.get("checked"))
    f = {}
    if not invs: f["invs"] = "Введите хотя бы один инвентарный номер."
    else:
        seen = set()
        for n in invs:
            if too_long(n, "inv"): f["invs"] = f"Инвентарный номер «{n[:20]}…» длиннее {LIMITS['inv']} символов."; break
            if n.lower() in seen: f["invs"] = f"Номер «{n}» указан в списке дважды."; break
            seen.add(n.lower())
            if db.execute("SELECT 1 FROM copies WHERE inv=?", (n,)).fetchone(): f["invs"] = f"Инвентарный номер «{n}» уже используется."; break
    try:
        if price and float(price) < 0: raise ValueError
    except ValueError: f["price"] = "Цена должна быть неотрицательным числом."
    if not reg: f["regDate"] = "Укажите дату."
    elif reg > today(): f["regDate"] = "Дата не может быть в будущем."
    if chk and chk > today(): f["checked"] = "Дата не может быть в будущем."
    if f: raise ApiError(400, "Проверьте форму.", fields=f)
    for n in invs:
        cur = db.execute("INSERT INTO copies(inv,book_id,status,price,reg_date,checked) VALUES(?,?,'В библиотеке',?,?,?)", (n, bid, float(price) if price else None, reg, chk))
        log(db, user, "Создание записи", "copy", cur.lastrowid, f"{n} · {b['title']}")
    return {"count": len(invs)}


def op_copy_edit(db, user, cid, p):
    c = db.execute("SELECT * FROM copies WHERE id=?", (cid,)).fetchone()
    if not c: raise ApiError(404, "Экземпляр не найден.")
    inv, price, reg, chk, st = s(p.get("inv")), s(p.get("price")).replace(",", "."), s(p.get("regDate")), s(p.get("checked")), s(p.get("status")) or c["status"]
    f = {}
    if not inv: f["inv"] = "Введите инвентарный номер."
    elif too_long(inv, "inv"): f["inv"] = f"Инвентарный номер — не длиннее {LIMITS['inv']} символов."
    elif db.execute("SELECT 1 FROM copies WHERE inv=? AND id!=?", (inv, cid)).fetchone(): f["inv"] = f"Инвентарный номер «{inv}» уже используется."
    try:
        if price and float(price) < 0: raise ValueError
    except ValueError: f["price"] = "Цена должна быть неотрицательным числом."
    if not reg: f["regDate"] = "Укажите дату."
    elif reg > today(): f["regDate"] = "Дата не может быть в будущем."
    if chk and chk > today(): f["checked"] = "Дата не может быть в будущем."
    active = db.execute("SELECT 1 FROM loans WHERE copy_id=? AND returned=''", (cid,)).fetchone()
    if st not in STATUSES: f["status"] = "Недопустимый статус."
    elif active and st != "Выдан": f["status"] = "Экземпляр выдан: статус изменится после оформления возврата."
    elif not active and st == "Выдан": f["status"] = "Статус «Выдан» ставится только оформлением выдачи."

    # Дату списания можно корректировать в карточке уже списанного экземпляра.
    current_wo = c["wo_date"] or ""
    if st == "Списан":
        if c["status"] == "Списан":
            wo = s(p.get("woDate", current_wo)) or current_wo
            try:
                if not wo or date.fromisoformat(wo).isoformat() != wo: raise ValueError
            except (TypeError, ValueError):
                f["woDate"] = "Укажите корректную дату списания."
            else:
                if wo > today(): f["woDate"] = "Дата списания не может быть в будущем."
            wr = c["wo_reason"] or ""
        else:
            wo, wr = today(), "Списан вручную"
    else:
        wo, wr = "", ""
    if f: raise ApiError(400, "Проверьте форму.", fields=f)
    db.execute("UPDATE copies SET inv=?,price=?,reg_date=?,checked=?,status=?,wo_date=?,wo_reason=? WHERE id=?", (inv, float(price) if price else None, reg, chk, st, wo, wr, cid))
    if st != c["status"]: log(db, user, "Изменение статуса экземпляра", "copy", cid, f"{inv}: {c['status']} → {st}")
    if st == "Списан" and wo != current_wo:
        log(db, user, "Изменение даты списания", "copy", cid, f"{inv}: {current_wo or 'не указана'} → {wo}")
    log(db, user, "Редактирование записи", "copy", cid, inv)
    return {}


def op_copy_restore(db, user, cid):
    """Возвращает утерянный или списанный экземпляр в доступный библиотечный фонд."""
    c = db.execute("SELECT c.*, b.title FROM copies c JOIN books b ON b.id=c.book_id WHERE c.id=?", (cid,)).fetchone()
    if not c: raise ApiError(404, "Экземпляр не найден.")
    if c["status"] not in ("Списан", "Утерян"):
        raise ApiError(409, "В фонд можно вернуть только утерянный или списанный экземпляр.")
    if db.execute("SELECT 1 FROM loans WHERE copy_id=? AND returned=''", (cid,)).fetchone():
        raise ApiError(409, "У экземпляра есть активная выдача. Сначала оформите возврат.")
    old_status = c["status"]
    # Empty string parameters become NULL in MySQL (DATE columns reject the literal '').
    # SQLite keeps the historical empty-string representation through its adapter.
    db.execute("UPDATE copies SET status=?,wo_date=?,wo_reason=? WHERE id=?", ("В библиотеке", "", "", cid))
    log(db, user, "Возврат в библиотечный фонд", "copy", cid,
        f"{c['inv']} · {c['title']}: {old_status} → В библиотеке")
    return {"id": cid, "status": "В библиотеке"}


def op_copy_delete(db, user, cid):
    c = db.execute("SELECT c.*, b.title FROM copies c JOIN books b ON b.id=c.book_id WHERE c.id=?", (cid,)).fetchone()
    if not c: raise ApiError(404, "Экземпляр не найден.")
    if db.execute("SELECT 1 FROM loans WHERE copy_id=?", (cid,)).fetchone():
        raise ApiError(409, "Экземпляр уже выдавался: история выдач сохраняется, поэтому удалить его нельзя. Установите статус «Списан».")
    db.execute("DELETE FROM copies WHERE id=?", (cid,))
    log(db, user, "Удаление записи", "copy", cid, f"{c['inv']} · {c['title']}")
    return {}


# ---------- гостевой доступ студента (только чтение) ----------
GUEST = "Гость (студент)"
GUEST_HIDDEN = ("address", "phone", "passport", "passportIssued")  # персональные данные студенту по номеру билета не отдаём


def guest_catalog(db):
    """Каталог без читателей и выдач: книги и их экземпляры (только «В библиотеке» и «Выдан»)."""
    copies = {}
    for r in db.execute("SELECT c.id,c.inv,c.book_id,c.status,(SELECT due FROM loans l WHERE l.copy_id=c.id AND l.returned='') AS due "
                        "FROM copies c WHERE c.status IN ('В библиотеке','Выдан') ORDER BY c.inv"):
        copies.setdefault(r["book_id"], []).append(dict(inv=r["inv"], status=r["status"], due=r["due"] if r["status"] == "Выдан" else ""))
    out = []
    for r in db.execute("SELECT * FROM books WHERE archived=0 ORDER BY title COLLATE NOCASE"):
        b = j_book(r); b.pop("archived"); b["copies"] = copies.get(r["id"], []); out.append(b)
    return dict(books=out, serverDate=today())


def norm_fio(x): return " ".join(str(x).lower().replace("ё", "е").split())


def guest_reader(db, ticket, fio):
    """Формуляр отдаётся только если совпали И номер формуляра, И ФИО."""
    r = db.execute("SELECT * FROM readers WHERE ticket=? COLLATE NOCASE", (ticket,)).fetchone()
    if not r or norm_fio(r["fio"]) != norm_fio(fio): return None
    rd = j_reader(r)
    for k in GUEST_HIDDEN: rd.pop(k, None)
    loans = []
    for l in db.execute("SELECT l.*, c.inv, b.title, b.authors FROM loans l JOIN copies c ON c.id=l.copy_id JOIN books b ON b.id=c.book_id "
                        "WHERE l.reader_id=? ORDER BY l.issued DESC, l.id DESC", (r["id"],)):
        loans.append(dict(inv=l["inv"], title=l["title"], authors=json.loads(l["authors"]), issued=l["issued"], due=l["due"], returned=l["returned"]))
    log(db, GUEST, "Просмотр формуляра студентом", "reader", r["id"], r["fio"])
    return dict(reader=rd, loans=loans, serverDate=today())


def op_reader_save(db, user, p, rid=None):
    v = clean_reader(db, p, rid); keys = list(v)
    if rid is None:
        cur = db.execute(f"INSERT INTO readers({','.join(keys)}) VALUES({','.join('?'*len(keys))})", [v[k] for k in keys])
        rid = cur.lastrowid; log(db, user, "Создание записи", "reader", rid, v["fio"])
    else:
        if not db.execute("SELECT 1 FROM readers WHERE id=?", (rid,)).fetchone(): raise ApiError(404, "Читатель не найден.")
        db.execute(f"UPDATE readers SET {','.join(k+'=?' for k in keys)} WHERE id=?", [v[k] for k in keys] + [rid])
        log(db, user, "Редактирование записи", "reader", rid, v["fio"])
    return {"id": rid}


def op_issue(db, user, p):
    errs = []
    r = db.execute("SELECT * FROM readers WHERE id=?", (p.get("readerId"),)).fetchone()
    c = db.execute("SELECT * FROM copies WHERE id=?", (p.get("copyId"),)).fetchone()
    issued, due = s(p.get("issued")), s(p.get("due"))
    if not r: errs.append("Выберите читателя.")
    elif r["status"] != "Активен": errs.append(f"Читатель «{r['fio']}» неактивен — выдача невозможна.")
    if not c: errs.append("Выберите экземпляр.")
    elif c["status"] in ("Утерян", "Списан"): errs.append(f"Экземпляр {c['inv']} имеет статус «{c['status']}» и не выдаётся.")
    elif c["status"] == "Выдан" or db.execute("SELECT 1 FROM loans WHERE copy_id=? AND returned=''", (c["id"],)).fetchone():
        errs.append(f"Экземпляр {c['inv']} уже выдан. Вторая активная выдача невозможна.")
    if not issued: errs.append("Укажите дату выдачи.")
    elif issued > today(): errs.append("Дата выдачи не может быть в будущем.")
    if not due: errs.append("Укажите плановую дату возврата.")
    elif issued and due <= issued: errs.append("Плановая дата возврата должна быть позже даты выдачи.")
    if errs: raise ApiError(409, errs[0], errors=errs)
    cur = db.execute("INSERT INTO loans(copy_id,reader_id,issued,due,user_name) VALUES(?,?,?,?,?)", (c["id"], r["id"], issued, due, user))
    db.execute("UPDATE copies SET status='Выдан' WHERE id=?", (c["id"],))
    log(db, user, "Выдача", "loan", cur.lastrowid, f"{c['inv']} → {r['fio']}")
    log(db, user, "Изменение статуса экземпляра", "copy", c["id"], f"{c['inv']}: В библиотеке → Выдан")
    return {"id": cur.lastrowid}


def op_return(db, user, lid, p):
    l = db.execute("SELECT * FROM loans WHERE id=?", (lid,)).fetchone()
    if not l: raise ApiError(404, "Выдача не найдена.", errors=["Выдача не найдена."])
    d, outcome = s(p.get("date")), s(p.get("outcome")) or "ok"
    errs = []
    if l["returned"]: errs.append("Эта выдача уже закрыта.")
    if not d: errs.append("Укажите дату возврата.")
    elif d < l["issued"]: errs.append("Дата возврата раньше даты выдачи.")
    elif d > today(): errs.append("Дата возврата не может быть в будущем.")
    if outcome not in ("ok", "damaged", "lost"): errs.append("Недопустимое состояние экземпляра.")
    if errs: raise ApiError(409, errs[0], errors=errs)
    c = db.execute("SELECT * FROM copies WHERE id=?", (l["copy_id"],)).fetchone()
    ns = {"ok": "В библиотеке", "damaged": "Списан", "lost": "Утерян"}[outcome]
    db.execute("UPDATE loans SET returned=? WHERE id=?", (d, lid))
    if ns == "Списан": db.execute("UPDATE copies SET status=?,wo_date=?,wo_reason=? WHERE id=?", (ns, d, "Повреждён (при возврате от читателя)", c["id"]))
    else: db.execute("UPDATE copies SET status=? WHERE id=?", (ns, c["id"]))
    log(db, user, "Возврат", "loan", lid, f"{c['inv']}, состояние: " + {"ok": "в порядке", "damaged": "повреждён, списан", "lost": "утерян"}[outcome])
    if ns != "В библиотеке": log(db, user, "Изменение статуса экземпляра", "copy", c["id"], f"{c['inv']}: Выдан → {ns}")
    return {}


def op_writeoff(db, user, p):
    """Массовое списание с сохранением снимка для безопасной отмены всей операции."""
    ids = p.get("ids")
    if not isinstance(ids, list) or not ids: raise ApiError(400, "Выберите хотя бы один экземпляр.", errors=["Выберите хотя бы один экземпляр."])
    if len(ids) > 5000: raise ApiError(400, "За один раз можно списать не более 5000 экземпляров.")
    d, reason = s(p.get("date")) or today(), s(p.get("reason")) or "Устарела по содержанию и пришла в негодность"
    errs = []
    try: date.fromisoformat(d)
    except ValueError: errs.append("Дата списания должна быть в формате ГГГГ-ММ-ДД.")
    if d > today(): errs.append("Дата списания не может быть в будущем.")
    if too_long(reason, "reason"): errs.append(f"Причина списания — не длиннее {LIMITS['reason']} символов.")
    rows, seen = [], set()
    for x in ids:
        try: cid = int(x)
        except (TypeError, ValueError): errs.append("Некорректный номер экземпляра."); continue
        if cid in seen: continue
        seen.add(cid)
        c = db.execute("SELECT c.*, b.title FROM copies c JOIN books b ON b.id=c.book_id WHERE c.id=?", (cid,)).fetchone()
        if not c: errs.append(f"Экземпляр #{cid} не найден.")
        elif c["status"] == "Выдан": errs.append(f"Экземпляр {c['inv']} сейчас на руках у читателя — сначала оформите возврат.")
        elif c["status"] == "Списан": errs.append(f"Экземпляр {c['inv']} уже списан.")
        else: rows.append(c)
    if errs: raise ApiError(409, errs[0], errors=errs[:30])
    batch_id = log(db, user, "Пакетное списание", "writeoff_batch", None,
                   json.dumps({"date": d, "count": len(rows)}, ensure_ascii=False))
    for c in rows:
        db.execute("INSERT INTO writeoff_items(batch_id,copy_id,old_status,old_date,old_reason,new_status,new_date,new_reason) VALUES(?,?,?,?,?,?,?,?)",
                   (batch_id, c["id"], c["status"], c["wo_date"] or "", c["wo_reason"] or "", "Списан", d, reason))
        db.execute("UPDATE copies SET status='Списан',wo_date=?,wo_reason=? WHERE id=?", (d, reason, c["id"]))
        log(db, user, "Списание", "copy", c["id"], f"{c['inv']} · {c['title']}: {c['status']} → Списан ({reason})")
    return {"count": len(rows), "date": d, "batchId": batch_id}


def op_writeoff_undo(db, user, p):
    """Отменяет последнее пакетное списание или возврат, только если экземпляры не менялись после него."""
    batch = db.execute("""SELECT j.* FROM journal j
        WHERE j.type='writeoff_batch' AND j.action IN ('Пакетное списание','Пакетный возврат в фонд')
          AND NOT EXISTS (SELECT 1 FROM journal u WHERE u.type='writeoff_undo' AND u.ref_id=j.id)
        ORDER BY j.id DESC LIMIT 1""").fetchone()
    if not batch: raise ApiError(409, "Нет пакетных действий, которые можно отменить.")
    requested = s(p.get("batchId"))
    if requested and requested != str(batch["id"]):
        raise ApiError(409, "Список операций изменился. Обновите страницу и повторите отмену.")
    items = db.execute("SELECT * FROM writeoff_items WHERE batch_id=? ORDER BY id", (batch["id"],)).fetchall()
    if not items: raise ApiError(409, "Для последнего пакетного действия не найдены данные отмены.")
    errs, current_rows = [], []
    for item in items:
        c = db.execute("SELECT * FROM copies WHERE id=?", (item["copy_id"],)).fetchone()
        if not c:
            errs.append(f"Экземпляр #{item['copy_id']} больше не найден."); continue
        if (c["status"] != item["new_status"] or (c["wo_date"] or "") != (item["new_date"] or "")
                or (c["wo_reason"] or "") != (item["new_reason"] or "")):
            errs.append(f"Экземпляр {c['inv']} изменён после операции. Сначала проверьте его карточку."); continue
        current_rows.append((c, item))
    if errs: raise ApiError(409, "Отмена не выполнена: после операции часть экземпляров была изменена.", errors=errs[:30])
    for c, item in current_rows:
        db.execute("UPDATE copies SET status=?,wo_date=?,wo_reason=? WHERE id=?",
                   (item["old_status"], item["old_date"] or "", item["old_reason"] or "", c["id"]))
        log(db, user, "Отмена действия со списанием", "copy", c["id"],
            f"{c['inv']}: {item['new_status']} → {item['old_status']}")
    try: payload = json.loads(batch["note"] or "{}")
    except (TypeError, ValueError): payload = {}
    log(db, user, "Отмена пакетного действия", "writeoff_undo", batch["id"],
        f"Отменено экземпляров: {len(current_rows)}; операция: {batch['action']}; дата: {payload.get('date', '')}")
    return {"count": len(current_rows), "date": payload.get("date", "")}


def op_writeoff_restore(db, user, p):
    """Возвращает выбранные списанные экземпляры в библиотечный фонд одной операцией."""
    ids = p.get("ids")
    if not isinstance(ids, list) or not ids: raise ApiError(400, "Выберите хотя бы один списанный экземпляр.")
    if len(ids) > 5000: raise ApiError(400, "За один раз можно вернуть не более 5000 экземпляров.")
    rows, errs, seen = [], [], set()
    for x in ids:
        try: cid = int(x)
        except (TypeError, ValueError): errs.append("Некорректный номер экземпляра."); continue
        if cid in seen: continue
        seen.add(cid)
        c = db.execute("SELECT c.*, b.title FROM copies c JOIN books b ON b.id=c.book_id WHERE c.id=?", (cid,)).fetchone()
        if not c: errs.append(f"Экземпляр #{cid} не найден.")
        elif c["status"] != "Списан": errs.append(f"Экземпляр {c['inv']} уже не имеет статуса «Списан».")
        elif db.execute("SELECT 1 FROM loans WHERE copy_id=? AND returned=''", (cid,)).fetchone(): errs.append(f"У экземпляра {c['inv']} есть активная выдача.")
        else: rows.append(c)
    if errs: raise ApiError(409, errs[0], errors=errs[:30])
    batch_id = log(db, user, "Пакетный возврат в фонд", "writeoff_batch", None,
                   json.dumps({"date": today(), "count": len(rows)}, ensure_ascii=False))
    for c in rows:
        db.execute("INSERT INTO writeoff_items(batch_id,copy_id,old_status,old_date,old_reason,new_status,new_date,new_reason) VALUES(?,?,?,?,?,?,?,?)",
                   (batch_id, c["id"], c["status"], c["wo_date"] or "", c["wo_reason"] or "", "В библиотеке", "", ""))
        # Parameterized empty values are adapted to NULL by MyDb for MySQL DATE columns,
        # while remaining empty strings in SQLite.
        db.execute("UPDATE copies SET status=?,wo_date=?,wo_reason=? WHERE id=?", ("В библиотеке", "", "", c["id"]))
        log(db, user, "Возврат в библиотечный фонд", "copy", c["id"], f"{c['inv']} · {c['title']}: Списан → В библиотеке")
    return {"count": len(rows), "batchId": batch_id}


def op_reset(db, user):
    if not SEED.exists(): raise ApiError(409, "Файл seed.json не найден: демо-данные восстановить нельзя, база не изменена.")
    make_backup("before-reset")
    triggers(db, False)  # (в MySQL DDL завершает транзакцию — копия базы сделана выше)
    for t in ("writeoff_items", "loans", "copies", "readers", "books", "journal"): db.execute(f"DELETE FROM {t}")
    load_seed(db); triggers(db, True)
    log(db, user, "Сброс демо-данных", "account", 1, "")
    return {}


# ---------- HTTP ----------
SESSIONS_FAIL = {}  # ip -> [timestamps]
GUEST_HITS, GUEST_MISS = {}, {}  # ip -> [timestamps] запросы формуляра / неверные номера


class Handler(BaseHTTPRequestHandler):
    server_version = "LibraryTrack/1.0"
    def log_message(self, fmt, *a): pass

    def _send(self, status, body=b"", ctype="application/json; charset=utf-8", headers=None, head=False):
        if isinstance(body, (dict, list)): body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", ctype); self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store"); self.send_header("X-Content-Type-Options", "nosniff"); self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "default-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; script-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'")
        for k, v in (headers or {}).items(): self.send_header(k, v)
        self.end_headers()
        if not head: self.wfile.write(body)  # на HEAD заголовки как у GET, но без тела

    def _user(self, db):
        ck = cookies.SimpleCookie(self.headers.get("Cookie", ""))
        if "lt_session" not in ck: return None
        r = db.execute("SELECT u.* FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token=? AND s.expires>?", (ck["lt_session"].value, time.time())).fetchone()
        return r

    def _body(self):
        try: n = int(self.headers.get("Content-Length") or 0)
        except ValueError: raise ApiError(400, "Некорректный заголовок Content-Length.")
        if n < 0: raise ApiError(400, "Некорректный заголовок Content-Length.")
        if n > 1_000_000:
            self.close_connection = True  # тело не читаем, соединение закрываем после ответа
            raise ApiError(413, "Слишком большой запрос.")
        if n == 0: return {}
        if "application/json" not in (self.headers.get("Content-Type") or ""): raise ApiError(415, "Ожидается JSON.")
        try: data = json.loads(self.rfile.read(n).decode("utf8"))
        except ValueError: raise ApiError(400, "Некорректный JSON.")
        if not isinstance(data, dict): raise ApiError(400, "Тело запроса должно быть JSON-объектом.")
        return data

    def do_HEAD(self):
        path = self.path.split("?")[0].rstrip("/") or "/"
        if path in ("/", "/index.html"):
            return self._send(200, (PUBLIC / "index.html").read_bytes(), "text/html; charset=utf-8", head=True)
        if path.startswith("/api/"): return self._send(405, b"", headers={"Allow": "GET, POST, PUT, DELETE"}, head=True)
        return self._send(404, b"", head=True)

    def do_GET(self): self._route("GET")
    def do_POST(self): self._route("POST")
    def do_PUT(self): self._route("PUT")
    def do_DELETE(self): self._route("DELETE")

    def _route(self, method):
        path = self.path.split("?")[0].rstrip("/") or "/"
        self.query = {k: v[0] for k, v in parse_qs(urlparse(self.path).query).items()}
        try:
            if method == "GET" and path in ("/", "/index.html"):
                return self._send(200, (PUBLIC / "index.html").read_bytes(), "text/html; charset=utf-8")
            if not path.startswith("/api/"): return self._send(404, {"error": "Не найдено."})
            body = self._body() if method in ("POST", "PUT") else {}
            with LOCK:
                db = connect()
                try: self._api(db, method, path, body)
                finally: db.close()
        except ApiError as e:
            self._send(e.status, {"error": e.message, "fields": e.fields, "errors": e.errors or [e.message]})
        except INTEGRITY_ERRORS as e:
            self._send(409, {"error": "Конфликт данных: запись с такими значениями уже существует.", "errors": ["Конфликт данных."]})
        except Exception as e:
            print("[error]", repr(e)); self._send(500, {"error": "Внутренняя ошибка сервера.", "errors": ["Внутренняя ошибка сервера."]})

    REPORT_FILES = dict(books="Книги", copies="Экземпляры", current="Текущие_выдачи", overdue="Просроченные", history="История_читателя",
                        receipt="Поступление", writeoff="Списание", fund="Фонд_сумма")
    MIME = dict(docx="application/vnd.openxmlformats-officedocument.wordprocessingml.document", xlsx="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")

    def _report(self, db, user, name):
        fmt = self.query.get("fmt", "json")
        if fmt not in ("json", "docx", "xlsx"): raise ApiError(400, "Формат: json, docx или xlsx.")
        mode = self.query.get("mode", "combined")
        if mode not in ("combined", "individual"): raise ApiError(400, "Режим документа: combined или individual.")
        if mode == "individual" and fmt == "docx" and name not in ("receipt", "writeoff"):
            raise ApiError(400, "Отдельные документы доступны для поступлений и списаний в формате Word.")
        try: rep = reports.build(db, name, self.query)
        except reports.ReportError as e: raise ApiError(e.status, e.message)
        if fmt == "json": return self._send(200, rep)
        try:
            if mode == "individual" and fmt == "docx":
                data = reports.to_docx_zip(rep, CONFIG.get("report"))
                out_fmt, out_mime = "zip", "application/zip"
            else:
                data = reports.to_xlsx(rep) if fmt == "xlsx" else reports.to_docx(rep, CONFIG.get("report"))
                out_fmt, out_mime = fmt, self.MIME[fmt]
        except ImportError as e:
            raise ApiError(500, "Для выгрузки в Word/Excel установите пакеты: pip install python-docx openpyxl (" + e.name + ").")
        log(db, user, "Выгрузка отчёта", "account", 0, f"{rep['title']} ({out_fmt.upper()}) {rep['period']}")
        fname = self.REPORT_FILES.get(name, name) + "_" + date.today().isoformat() + "." + out_fmt
        return self._send(200, data, out_mime, {"Content-Disposition": f"attachment; filename=\"report.{out_fmt}\"; filename*=UTF-8''{quote(fname)}"})

    def _api(self, db, method, path, p):
        parts = path.split("/")[2:]  # после /api
        ip = self.client_address[0]
        if (method, parts) == ("POST", ["login"]):
            fails = [t for t in SESSIONS_FAIL.get(ip, []) if t > time.time() - 300]
            if len(fails) >= 5: raise ApiError(429, "Слишком много попыток входа. Подождите несколько минут.")
            u = db.execute("SELECT * FROM users WHERE login=?", (s(p.get("login")),)).fetchone()
            ok = u and hmac.compare_digest(hash_pw(s(p.get("password")) if p.get("password") is not None else "", u["salt"]), u["hash"])
            if not ok:
                SESSIONS_FAIL[ip] = fails + [time.time()]
                raise ApiError(401, "Неверный логин или пароль. Проверьте раскладку и регистр.")
            SESSIONS_FAIL.pop(ip, None)
            tok = secrets.token_urlsafe(32)
            db.execute("DELETE FROM sessions WHERE expires<?", (time.time(),)); db.execute("INSERT INTO sessions VALUES(?,?,?)", (tok, u["id"], time.time() + SESSION_TTL))
            log(db, u["name"], "Вход в систему", "account", u["id"], "")
            return self._send(200, {"ok": True, "user": u["name"]}, headers={"Set-Cookie": f"lt_session={tok}; HttpOnly; SameSite=Strict; Path=/; Max-Age={SESSION_TTL}"})
        if parts[:1] == ["guest"]:  # публичный режим студента: только чтение, без входа
            if (method, parts) == ("GET", ["guest", "catalog"]): return self._send(200, guest_catalog(db))
            if (method, parts) == ("POST", ["guest", "reader"]):
                t0 = time.time()
                hits = [t for t in GUEST_HITS.get(ip, []) if t > t0 - 300]; miss = [t for t in GUEST_MISS.get(ip, []) if t > t0 - 300]
                if len(hits) >= 30 or len(miss) >= 6: raise ApiError(429, "Слишком много запросов. Подождите несколько минут.")
                GUEST_HITS[ip] = hits + [t0]
                num, fio = s(p.get("ticket")), s(p.get("fio"))
                res = guest_reader(db, num, fio) if num and fio else None
                if not res:
                    GUEST_MISS[ip] = miss + [t0]
                    raise ApiError(404, "Формуляр с таким ФИО и номером не найден. Проверьте данные или обратитесь к библиотекарю.")
                return self._send(200, res)
            raise ApiError(404, "Не найдено.")
        u = self._user(db)
        if not u: raise ApiError(401, "Требуется вход в систему.")
        user = u["name"]
        if (method, parts) == ("GET", ["me"]): return self._send(200, {"user": user})
        if (method, parts) == ("POST", ["logout"]):
            log(db, user, "Выход из системы", "account", u["id"], "")
            ck = cookies.SimpleCookie(self.headers.get("Cookie", "")); db.execute("DELETE FROM sessions WHERE token=?", (ck["lt_session"].value,))
            return self._send(200, {"ok": True}, headers={"Set-Cookie": "lt_session=; HttpOnly; SameSite=Strict; Path=/; Max-Age=0"})
        if (method, parts) == ("GET", ["state"]): return self._send(200, state(db))
        if method == "GET" and n_is(parts, "report", 2):
            return self._report(db, user, parts[1])
        if (method, parts) == ("GET", ["backup"]):
            f = make_backup("download")
            return self._send(200, f.read_bytes(), "application/octet-stream", {"Content-Disposition": f'attachment; filename="{f.name}"'})
        if (method, parts) == ("POST", ["reset"]):
            db.execute("BEGIN IMMEDIATE")
            try: op_reset(db, user); db.execute("COMMIT")
            except Exception: db.execute("ROLLBACK"); raise
            return self._send(200, {"ok": True})

        def tx(fn, *a):
            db.execute("BEGIN IMMEDIATE")
            try: r = fn(db, user, *a); db.execute("COMMIT"); return self._send(200, r)
            except Exception: db.execute("ROLLBACK"); raise
        iid = lambda x: int(x) if x.isdigit() else (_ for _ in ()).throw(ApiError(404, "Не найдено."))
        n = len(parts)
        if parts[:1] == ["books"]:
            if n == 1 and method == "POST": return tx(lambda d, u_, : op_book_save(d, u_, p))
            if n == 2 and method == "PUT": return tx(lambda d, u_: op_book_save(d, u_, p, iid(parts[1])))
            if n == 2 and method == "DELETE": return tx(lambda d, u_: op_book_delete(d, u_, iid(parts[1])))
            if n == 3 and parts[2] == "archive" and method == "POST": return tx(lambda d, u_: op_book_archive(d, u_, iid(parts[1])))
            if n == 3 and parts[2] == "copies" and method == "POST": return tx(lambda d, u_: op_copies_add(d, u_, iid(parts[1]), p))
        if parts[:1] == ["copies"] and n == 2 and method == "PUT": return tx(lambda d, u_: op_copy_edit(d, u_, iid(parts[1]), p))
        if parts[:1] == ["copies"] and n == 3 and parts[2] == "restore" and method == "POST": return tx(lambda d, u_: op_copy_restore(d, u_, iid(parts[1])))
        if parts[:1] == ["copies"] and n == 2 and method == "DELETE": return tx(lambda d, u_: op_copy_delete(d, u_, iid(parts[1])))
        if (method, parts) == ("POST", ["writeoff"]): return tx(lambda d, u_: op_writeoff(d, u_, p))
        if (method, parts) == ("POST", ["writeoff", "undo"]): return tx(lambda d, u_: op_writeoff_undo(d, u_, p))
        if (method, parts) == ("POST", ["writeoff", "restore"]): return tx(lambda d, u_: op_writeoff_restore(d, u_, p))
        if parts[:1] == ["readers"]:
            if n == 1 and method == "POST": return tx(lambda d, u_: op_reader_save(d, u_, p))
            if n == 2 and method == "PUT": return tx(lambda d, u_: op_reader_save(d, u_, p, iid(parts[1])))
        if parts[:1] == ["loans"]:
            if n == 1 and method == "POST": return tx(lambda d, u_: op_issue(d, u_, p))
            if n == 3 and parts[2] == "return" and method == "POST": return tx(lambda d, u_: op_return(d, u_, iid(parts[1]), p))
        raise ApiError(404, "Не найдено.")


def n_is(parts, first, n): return len(parts) == n and parts[0] == first


def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--host", default="127.0.0.1"); ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--set-password"); ap.add_argument("--restore")
    a = ap.parse_args()
    try:
        if a.restore:
            src = Path(a.restore)
            if not src.exists(): sys.exit("Файл копии не найден.")
            if MYSQL:
                init_db(); restore_mysql(src)
            else:
                DATA.mkdir(exist_ok=True)
                if DB_PATH.exists(): shutil.copy(DB_PATH, DATA / f"before-restore-{datetime.now():%Y%m%d-%H%M%S}.db")
                for ext in ("-wal", "-shm"): Path(str(DB_PATH) + ext).unlink(missing_ok=True)
                shutil.copy(src, DB_PATH)
            print("База восстановлена из", src); return
        init_db()
        if a.set_password:
            db = connect(); u = db.execute("SELECT login FROM users LIMIT 1").fetchone(); set_user(db, u["login"], a.set_password); db.execute("DELETE FROM sessions"); db.close()
            print("Пароль изменён для", u["login"]); return
        if not list(BACKUPS.glob(f"library-{datetime.now():%Y%m%d}-*{BACKUP_EXT}")): make_backup("start")
    except Exception as e:
        if not MYSQL: raise
        c = CONFIG["mysql"]
        sys.exit(f"Не удалось работать с MySQL ({c['user']}@{c['host']}:{c['port']}, БД «{c['database']}»): {e}\n"
                 "Проверьте, что сервер MySQL запущен, а host/user/password указаны верно в config.json.")
    threading.Thread(target=backup_loop, daemon=True).start()
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    print(f"LibraryTrack: http://{a.host}:{a.port}  (Ctrl+C — остановить)")
    try: srv.serve_forever()
    except KeyboardInterrupt: print("\nОстановлено.")


if __name__ == "__main__":
    main()
