"""Quiz-Börse: Server mit Nutzerverwaltung, Einladungen, Passkeys, Authenticator-App (TOTP) und E-Mail-Codes.

Läuft hinter nginx (127.0.0.1:8090). Konfiguration: /etc/sanquiz/sanquiz.conf (KEY=VALUE).
"""
import base64
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shutil
import smtplib
import socket
import sqlite3
import ssl
import subprocess
import threading
import time
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid
from functools import wraps
from urllib.parse import quote, urlparse
from zoneinfo import ZoneInfo

import cbor2
import pyotp
import segno
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHash as InvalidHashError, VerificationError, VerifyMismatchError
from cryptography.exceptions import InvalidSignature
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa
from flask import (Blueprint, Flask, abort, flash, g, get_flashed_messages, jsonify, make_response, redirect,
                   render_template, request, send_from_directory)
from markupsafe import Markup

BASE = os.path.dirname(os.path.abspath(__file__))
APP_NAME = "Quiz-Börse"            # die Plattform; einzelne Quizze haben eigene Titel (Tabelle quizzes)
TZ = ZoneInfo("Europe/Berlin")


def read_conf(path):
    conf = {}
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line and not line.startswith("#") and "=" in line:
                    k, v = line.split("=", 1)
                    conf[k.strip()] = v.strip().strip('"')
    except FileNotFoundError:
        pass
    return conf


CONF = read_conf(os.environ.get("SANQUIZ_CONFIG", "/etc/sanquiz/sanquiz.conf"))
DATA_DIR = CONF.get("DATA_DIR", "/var/lib/sanquiz")
DB_PATH = os.path.join(DATA_DIR, "sanquiz.db")
SETUP_TOKEN_FILE = os.path.join(DATA_DIR, "setup-token")
BASE_URL = CONF.get("BASE_URL", "").rstrip("/")
_u = urlparse(BASE_URL) if BASE_URL else None
RP_ID = _u.hostname if _u else ""
ORIGIN = f"{_u.scheme}://{_u.netloc}" if _u else ""
# Optionaler Domainwechsel: LEGACY_HOSTS kann alte Hosts einem Quiz-Kürzel zuordnen.
LEGACY_HOSTS = {h.strip().lower(): s.strip().lower() for h, _, s in
                (x.partition("=") for x in CONF.get("LEGACY_HOSTS", "").split(",")) if h.strip() and s.strip()}
LEGACY_QUIZ = CONF.get("LEGACY_QUIZ", "").strip().lower()

SESSION_DAYS = 30
PRE_AUTH_MINUTES = 15
INVITE_DAYS = (1, 7, 14, 30)
MIN_PW = 10
AVATAR_UPLOAD_MAX = 100 * 1024 * 1024  # Rohdatei vom Handy (auch Videos); gespeichert werden ein kleines JPEG und MP4
AVATAR_IMAGE_MAX = 20 * 1024 * 1024    # Fotos und GIFs
AVATAR_VIDEO_MAX = 95 * 1024 * 1024    # Videos (Cloudflare nimmt höchstens 100 MB pro Anfrage an)
AVATAR_SIZE = 384                      # Standbild (auch Vorschaubild des Videos)
AVATAR_VIDEO_SIZE = 240                # Videos und GIFs: 240 × 240 Pixel, 15 Bilder/s, ohne Ton
AVATAR_VIDEO_SECONDS = 30
AVATAR_VIDEO_FPS = 15
AVATAR_JOB_TIMEOUT = 300               # länger dauert keine Umwandlung; danach gilt sie als abgebrochen
UPLOAD_TMP = os.path.join(DATA_DIR, "upload-tmp")


def _secret_key():
    p = os.path.join(DATA_DIR, "secret-key")
    try:
        with open(p, "rb") as f:
            k = f.read()
        if len(k) >= 32:
            return k
    except FileNotFoundError:
        pass
    k = secrets.token_bytes(48)
    old = os.umask(0o077)
    try:
        with open(p, "wb") as f:
            f.write(k)
    finally:
        os.umask(old)
    return k


app = Flask(__name__, static_folder=os.path.join(BASE, "static"), template_folder=os.path.join(BASE, "templates"))
app.config.update(SESSION_COOKIE_NAME="sq_flash", SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  MAX_CONTENT_LENGTH=256 * 1024)
app.secret_key = _secret_key()
ph = PasswordHasher()

# Eingebaute Fragen und Themen stehen in private/quiz.js. Der Server liest sie hier ein und liefert dem Browser
# die zusammengeführte Fragenliste aus: eingebaute Fragen mit Änderungen der Verwaltung, ohne ausgeblendete,
# dazu freigegebene eingereichte Fragen (siehe bank()).
with open(os.path.join(BASE, "private", "quiz.js"), encoding="utf-8") as _f:
    QUIZ_SRC = _f.read()
_QM = re.search(r'^const Q = (\[.*\]);$', QUIZ_SRC, re.M)
BUILTIN_Q = json.loads(_QM.group(1))
BUILTIN_BY_ID = {q["id"]: q for q in BUILTIN_Q}
TOPICS = json.loads(re.search(r'^const TOPICS = (\[.*\]);$', QUIZ_SRC, re.M).group(1))
TOPIC_NAMES = {t["id"]: t["name"] for t in TOPICS}
QUESTION_COUNT = len(BUILTIN_Q)
_QZM = re.search(r'^const QZ = (\{.*\});$', QUIZ_SRC, re.M)          # Quiz-Rahmen (Pfad, Namen), pro Quiz ersetzt
_TM = re.search(r'^const TOPICS = (\[.*\]);$', QUIZ_SRC, re.M)

# Quiz-Pakete: Quizze, deren Fragen und Lernstoff als Dateien mit der Anwendung kommen (Werkzeuge in quellcode/werkzeuge).
# Alle anderen Quizze legen Nutzer in der Quiz-Börse an; deren Fragen, Themen und Fachliteratur stehen in der Datenbank.
PACKS = {}  # No quiz data is bundled with the platform.
ROLES = {"user": "Nutzer", "creator": "Quiz-Creator", "admin": "Plattform-Verwaltung"}
QROLES = {"mitglied": "Mitglied", "autor": "Autor", "admin": "Quiz-Admin"}
QROLE_RANK = {"mitglied": 1, "autor": 2, "admin": 3}
QSTATES = {"entwurf": "Entwurf", "beantragt": "Freischaltung beantragt", "frei": "Freigeschaltet", "archiviert": "Archiviert"}
ACCENTS = {"blau": "Blau", "petrol": "Petrol", "gruen": "Grün", "violett": "Violett", "orange": "Orange", "rot": "Rot", "grau": "Graphit"}
# Pfade auf oberster Ebene, die kein Quiz-Kürzel sein dürfen
RESERVED = {"anmelden", "abmelden", "einladung", "einrichten", "setup", "konto", "verwaltung", "api", "app", "static", "fonts",
            "profilbild", "datenschutz", "healthz", "quiz", "quizze", "entdecken", "kompass", "rangliste", "fragen", "neu",
            "hilfe", "impressum", "admin", "login", "logout", "favicon.ico", "robots.txt", "literatur", "boerse"}
SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{1,30}[a-z0-9]$")
REASONS = {"fachlich": "Fachlich falsch", "antwort": "Falsche Antwort als richtig markiert",
           "relevanz": "Für unseren Kurs nicht relevant", "anderes": "Etwas anderes"}

# ------------------------------------------------------------------ Datenbank
SCHEMA = """
PRAGMA journal_mode=WAL;
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS users(
  id INTEGER PRIMARY KEY,
  username TEXT NOT NULL UNIQUE COLLATE NOCASE,
  first_name TEXT NOT NULL, last_name TEXT NOT NULL,
  pw_hash TEXT, totp_secret TEXT, totp_last INTEGER NOT NULL DEFAULT 0,
  webauthn_id BLOB NOT NULL,
  role TEXT NOT NULL DEFAULT 'user', grp TEXT,
  active INTEGER NOT NULL DEFAULT 1,
  invited_by INTEGER, created_at INTEGER NOT NULL, last_login INTEGER, privacy_accepted_at INTEGER);
CREATE TABLE IF NOT EXISTS passkeys(
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  cred_id BLOB NOT NULL UNIQUE, public_key BLOB NOT NULL, sign_count INTEGER NOT NULL DEFAULT 0,
  name TEXT NOT NULL, created_at INTEGER NOT NULL, last_used INTEGER, rp_id TEXT);
CREATE TABLE IF NOT EXISTS recovery_codes(
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  code_hash TEXT NOT NULL, used_at INTEGER);
CREATE TABLE IF NOT EXISTS sessions(
  token_hash TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  stage TEXT NOT NULL, created_at INTEGER NOT NULL, expires_at INTEGER NOT NULL, last_seen INTEGER NOT NULL,
  mfa_tries INTEGER NOT NULL DEFAULT 0, data TEXT NOT NULL DEFAULT '{}');
CREATE TABLE IF NOT EXISTS invites(
  id INTEGER PRIMARY KEY, token TEXT NOT NULL UNIQUE, kind TEXT NOT NULL,
  label TEXT, grp TEXT, role TEXT NOT NULL DEFAULT 'user',
  max_uses INTEGER, uses INTEGER NOT NULL DEFAULT 0, expires_at INTEGER NOT NULL, revoked INTEGER NOT NULL DEFAULT 0,
  created_by INTEGER REFERENCES users(id) ON DELETE SET NULL, created_at INTEGER NOT NULL,
  user_id INTEGER REFERENCES users(id) ON DELETE CASCADE, quiz_id INTEGER, qrole TEXT);
CREATE TABLE IF NOT EXISTS challenges(
  id TEXT PRIMARY KEY, purpose TEXT NOT NULL, user_id INTEGER, challenge BLOB NOT NULL, expires_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS quizzes(
  id INTEGER PRIMARY KEY, slug TEXT NOT NULL UNIQUE COLLATE NOCASE, pack TEXT,
  title TEXT NOT NULL, subtitle TEXT, descr TEXT, theme TEXT NOT NULL DEFAULT 'standard', accent TEXT NOT NULL DEFAULT 'blau',
  status TEXT NOT NULL DEFAULT 'entwurf', visibility TEXT NOT NULL DEFAULT 'privat', lit_name TEXT,
  board_on INTEGER NOT NULL DEFAULT 1, submit_on INTEGER NOT NULL DEFAULT 1, lit_rev INTEGER NOT NULL DEFAULT 0,
  owner_id INTEGER REFERENCES users(id) ON DELETE SET NULL, created_at INTEGER NOT NULL,
  requested_at INTEGER, request_note TEXT, published_at INTEGER, published_by INTEGER REFERENCES users(id) ON DELETE SET NULL);
CREATE TABLE IF NOT EXISTS quiz_members(
  quiz_id INTEGER NOT NULL REFERENCES quizzes(id) ON DELETE CASCADE,
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
  role TEXT NOT NULL DEFAULT 'mitglied', grp TEXT, board INTEGER, board_at INTEGER, lit_seen INTEGER,
  answered INTEGER NOT NULL DEFAULT 0, joined_at INTEGER NOT NULL, invited_by INTEGER,
  PRIMARY KEY(quiz_id, user_id));
CREATE INDEX IF NOT EXISTS quiz_members_user ON quiz_members(user_id);
CREATE TABLE IF NOT EXISTS quiz_topics(
  quiz_id INTEGER NOT NULL REFERENCES quizzes(id) ON DELETE CASCADE, tid TEXT NOT NULL, name TEXT NOT NULL,
  sort INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(quiz_id, tid));
CREATE TABLE IF NOT EXISTS progress(
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, quiz_id INTEGER NOT NULL, qid TEXT NOT NULL,
  result INTEGER NOT NULL, updated_at INTEGER NOT NULL, PRIMARY KEY(user_id, quiz_id, qid));
CREATE TABLE IF NOT EXISTS questions(
  id INTEGER PRIMARY KEY, qid TEXT UNIQUE, quiz_id INTEGER, status TEXT NOT NULL DEFAULT 'offen',
  topic TEXT NOT NULL, q TEXT NOT NULL, a TEXT NOT NULL, m INTEGER, e TEXT NOT NULL, source TEXT, k TEXT, p INTEGER,
  author_id INTEGER REFERENCES users(id) ON DELETE SET NULL, created_at INTEGER NOT NULL,
  reviewed_by INTEGER REFERENCES users(id) ON DELETE SET NULL, reviewed_at INTEGER, note TEXT);
CREATE TABLE IF NOT EXISTS qedits(
  quiz_id INTEGER NOT NULL, qid TEXT NOT NULL, topic TEXT, q TEXT, a TEXT, m INTEGER, e TEXT, hidden INTEGER NOT NULL DEFAULT 0,
  updated_by INTEGER REFERENCES users(id) ON DELETE SET NULL, updated_at INTEGER NOT NULL, PRIMARY KEY(quiz_id, qid));
CREATE TABLE IF NOT EXISTS reports(
  id INTEGER PRIMARY KEY, quiz_id INTEGER, qid TEXT NOT NULL, user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
  reason TEXT NOT NULL, details TEXT, q_text TEXT, created_at INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'offen',
  resolved_by INTEGER REFERENCES users(id) ON DELETE SET NULL, resolved_at INTEGER, note TEXT);
CREATE TABLE IF NOT EXISTS avatar_videos(
  user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE, mp4 BLOB NOT NULL, created_at INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS quizstate(
  user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE, quiz_id INTEGER NOT NULL, data TEXT NOT NULL,
  updated_at INTEGER NOT NULL, PRIMARY KEY(user_id, quiz_id));
CREATE TABLE IF NOT EXISTS lit_sources(
  id INTEGER PRIMARY KEY, quiz_id INTEGER NOT NULL REFERENCES quizzes(id) ON DELETE CASCADE, sort INTEGER NOT NULL DEFAULT 0,
  title TEXT NOT NULL, authors TEXT, publisher TEXT, edition TEXT, year TEXT, isbn TEXT, url TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS lit_sections(
  id INTEGER PRIMARY KEY, quiz_id INTEGER NOT NULL REFERENCES quizzes(id) ON DELETE CASCADE, slug TEXT NOT NULL,
  chapter TEXT, number TEXT, title TEXT NOT NULL, pages TEXT, source_id INTEGER REFERENCES lit_sources(id) ON DELETE SET NULL,
  topics TEXT, short TEXT, body TEXT NOT NULL DEFAULT '', sort INTEGER NOT NULL DEFAULT 0,
  updated_at INTEGER, updated_by INTEGER REFERENCES users(id) ON DELETE SET NULL, UNIQUE(quiz_id, slug));
CREATE TABLE IF NOT EXISTS lit_images(
  id INTEGER PRIMARY KEY, quiz_id INTEGER NOT NULL REFERENCES quizzes(id) ON DELETE CASCADE, name TEXT NOT NULL,
  data BLOB NOT NULL, w INTEGER, h INTEGER, created_at INTEGER NOT NULL, UNIQUE(quiz_id, name));
"""


def db():
    if "db" not in g:
        con = sqlite3.connect(DB_PATH, timeout=10)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA foreign_keys=ON")
        g.db = con
    return g.db


@app.teardown_appcontext
def _close_db(_exc):
    con = g.pop("db", None)
    if con is not None:
        con.close()


# Spalten, die nach der ersten Version dazugekommen sind (Rangliste, Profilbild, Antwortzähler)
USER_COLUMNS = (("board", "INTEGER"), ("board_at", "INTEGER"), ("avatar", "BLOB"), ("avatar_at", "INTEGER"),
                ("avatar_ok_at", "INTEGER"), ("answered", "INTEGER NOT NULL DEFAULT 0"),
                ("mfa_email", "TEXT"), ("mfa_email_at", "INTEGER"),
                ("avatar_anim", "INTEGER"), ("avatar_job", "TEXT"), ("avatar_job_at", "INTEGER"),
                ("kompass_seen", "INTEGER"))


def _cols(con, table):
    return {r[1] for r in con.execute(f"PRAGMA table_info({table})")}


def _ddl(table):
    return re.search(r"CREATE TABLE IF NOT EXISTS %s\(.*?\);" % table, SCHEMA, re.S).group(0)


def _rebuild(con, table, copy_sql, args=()):
    """Tabelle auf das neue Schema umbauen (SQLite kann Primärschlüssel nicht ändern): umbenennen, neu anlegen, kopieren."""
    con.execute(f"ALTER TABLE {table} RENAME TO {table}_alt")
    con.execute(_ddl(table))
    con.execute(copy_sql, args)
    con.execute(f"DROP TABLE {table}_alt")


def migrate_boerse(con):
    """Umbau zur Quiz-Börse. Läuft bei jedem Start und ergänzt die aktuelle Datenbankstruktur."""
    con.commit()
    con.execute("BEGIN IMMEDIATE")
    try:
        for slug, p in PACKS.items():
            if not con.execute("SELECT 1 FROM quizzes WHERE pack=?", (slug,)).fetchone():
                con.execute("INSERT INTO quizzes(slug,pack,title,subtitle,descr,theme,accent,status,visibility,lit_name,created_at,"
                            "published_at) VALUES(?,?,?,?,?,?,?,'frei','privat',?,?,?)",
                            (slug, slug, p["title"], p["subtitle"], p["descr"], p["theme"], p["accent"], p["lit_name"],
                             int(time.time()), int(time.time())))
        row = con.execute("SELECT id FROM quizzes WHERE pack='san'").fetchone()
        sid = row[0] if row else None
        if sid is not None and "quiz_id" not in _cols(con, "progress"):
            _rebuild(con, "progress", "INSERT INTO progress(user_id,quiz_id,qid,result,updated_at) "
                                      "SELECT user_id,?,qid,result,updated_at FROM progress_alt", (sid,))
        if sid is not None and "quiz_id" not in _cols(con, "quizstate"):
            _rebuild(con, "quizstate", "INSERT INTO quizstate(user_id,quiz_id,data,updated_at) "
                                       "SELECT user_id,?,data,updated_at FROM quizstate_alt", (sid,))
        if sid is not None and "quiz_id" not in _cols(con, "qedits"):
            _rebuild(con, "qedits", "INSERT INTO qedits(quiz_id,qid,topic,q,a,m,e,hidden,updated_by,updated_at) "
                                    "SELECT ?,qid,topic,q,a,m,e,hidden,updated_by,updated_at FROM qedits_alt", (sid,))
        for table, cols in (("questions", (("quiz_id", "INTEGER"), ("k", "TEXT"), ("p", "INTEGER"))),
                            ("passkeys", (("rp_id", "TEXT"),)),
                            ("quizzes", (("lit_rev", "INTEGER NOT NULL DEFAULT 0"),)),
                            ("reports", (("quiz_id", "INTEGER"),)),
                            ("invites", (("quiz_id", "INTEGER"), ("qrole", "TEXT")))):
            have = _cols(con, table)
            for name, typ in cols:
                if name not in have:
                    con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {typ}")
        if sid is not None:
            con.execute("UPDATE questions SET quiz_id=? WHERE quiz_id IS NULL", (sid,))
            con.execute("UPDATE reports SET quiz_id=? WHERE quiz_id IS NULL", (sid,))
        # Vorhandene Passkeys behalten bei einer Migration ihre gespeicherte RP-ID.
        old_rp = next((h for h, q in LEGACY_HOSTS.items() if q == LEGACY_QUIZ), RP_ID)
        con.execute("UPDATE passkeys SET rp_id=? WHERE rp_id IS NULL", (old_rp,))
        done = con.execute("SELECT value FROM settings WHERE key='boerse'").fetchone()
        if not done and sid is not None:
            # Einmalige Übernahme vorhandener Konten und Einladungen in ein bereitgestelltes Quiz.
            con.execute("INSERT OR IGNORE INTO quiz_members(quiz_id,user_id,role,grp,board,board_at,lit_seen,answered,joined_at,"
                        "invited_by) SELECT ?, id, CASE WHEN role='admin' THEN 'admin' ELSE 'mitglied' END, grp, board, board_at, "
                        "kompass_seen, answered, created_at, invited_by FROM users", (sid,))
            con.execute("UPDATE quizzes SET owner_id=(SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1) "
                        "WHERE id=? AND owner_id IS NULL", (sid,))
            con.execute("UPDATE invites SET quiz_id=?, qrole='mitglied' WHERE kind<>'reset' AND quiz_id IS NULL", (sid,))
            con.execute("INSERT INTO settings(key,value) VALUES('boerse',?)", (str(int(time.time())),))
        con.commit()
    except Exception:
        con.rollback()
        raise


def init_db():
    os.makedirs(DATA_DIR, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.executescript(SCHEMA)
    for table in ("questions", "qedits"):
        if "m" not in {r[1] for r in con.execute(f"PRAGMA table_info({table})")}:
            con.execute(f"ALTER TABLE {table} ADD COLUMN m INTEGER")   # Mehrfachauswahl: Zahl der richtigen Antworten
    have = {r[1] for r in con.execute("PRAGMA table_info(users)")}
    for name, typ in USER_COLUMNS:
        if name not in have:
            con.execute(f"ALTER TABLE users ADD COLUMN {name} {typ}")
            if name == "answered":
                # Startwert für bestehende Konten: so viele Fragen, wie schon beantwortet wurden
                con.execute("UPDATE users SET answered=(SELECT COUNT(*) FROM progress p WHERE p.user_id=users.id)")
    migrate_boerse(con)
    con.commit()
    con.close()
    # Reste abgebrochener Video-Umwandlungen (z. B. nach einem Neustart) entfernen
    shutil.rmtree(UPLOAD_TMP, ignore_errors=True)
    os.makedirs(UPLOAD_TMP, mode=0o700, exist_ok=True)


def setting(key, default=""):
    row = db().execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_setting(key, value):
    db().execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def site_active():
    return setting("active") == "1"


now = lambda: int(time.time())
sha = lambda s: hashlib.sha256(s.encode() if isinstance(s, str) else s).hexdigest()


def b64u(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def unb64u(s):
    if not isinstance(s, str):
        raise ValueError("base64url erwartet")
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


@app.template_filter("dt")
def fmt_dt(ts, with_time=True):
    if not ts:
        return "–"
    d = datetime.fromtimestamp(ts, TZ)
    return d.strftime("%d.%m.%Y, %H:%M") if with_time else d.strftime("%d.%m.%Y")


# ------------------------------------------------------------------ Sitzungen, CSRF, Header
def is_https():
    return request.is_secure or request.headers.get("X-Forwarded-Proto", "").lower() == "https"


_API_RE = re.compile(r"^/(?:[a-z0-9-]+/)?(?:api|app)/")


def is_api_path(path):
    """Schnittstellen und Skripte (global /api/… oder im Quiz /<kürzel>/api/…, /<kürzel>/app/…) antworten mit JSON statt Umleitung."""
    return bool(_API_RE.match(path))


_BIG_UPLOAD_RE = re.compile(r"^/[a-z0-9-]+/verwaltung/(?:literatur/bild|fragen/import)$")
LIT_UPLOAD_MAX = 12 * 1024 * 1024        # Bilder der Fachliteratur und Fragen-Import (nginx erlaubt hier 12 MB)


def set_cookie(resp, name, value, max_age):
    resp.set_cookie(name, value, max_age=max_age, httponly=True, samesite="Lax", secure=is_https(), path="/")


@app.before_request
def load_session():
    if request.method == "POST" and request.path == "/konto/profilbild":
        request.max_content_length = AVATAR_UPLOAD_MAX
    elif request.method == "POST" and _BIG_UPLOAD_RE.match(request.path):
        request.max_content_length = LIT_UPLOAD_MAX
    g.user = None
    g.stage = None
    g.sess = None
    g.new_session = None
    g.csrf = request.cookies.get("sq_csrf") or ""
    if not re.fullmatch(r"[A-Za-z0-9_-]{32,64}", g.csrf):
        g.csrf = secrets.token_urlsafe(32)
        g.set_csrf = True
    tok = request.cookies.get("sq_s")
    if tok:
        row = db().execute(
            "SELECT s.*, u.active FROM sessions s JOIN users u ON u.id=s.user_id WHERE s.token_hash=?", (sha(tok),)).fetchone()
        if row and row["expires_at"] > now() and row["active"]:
            g.sess = row
            g.stage = row["stage"]
            g.user = db().execute("SELECT * FROM users WHERE id=?", (row["user_id"],)).fetchone()
            if row["stage"] == "full" and now() - row["last_seen"] > 300:
                db().execute("UPDATE sessions SET last_seen=?, expires_at=? WHERE token_hash=?",
                             (now(), now() + SESSION_DAYS * 86400, row["token_hash"]))
                db().commit()
        elif row:
            db().execute("DELETE FROM sessions WHERE token_hash=?", (row["token_hash"],))
            db().commit()
    if request.method == "POST" and request.endpoint not in ("static",):
        sent = request.headers.get("X-CSRF") or request.form.get("csrf", "")
        if not (request.cookies.get("sq_csrf") and hmac.compare_digest(sent, request.cookies.get("sq_csrf", ""))):
            if is_api_path(request.path):
                return jsonify(error="Sicherheitsprüfung fehlgeschlagen. Bitte Seite neu laden."), 403
            flash("Sicherheitsprüfung fehlgeschlagen. Bitte noch einmal versuchen.", "err")
            return redirect(request.path)


# ------------------------------------------------------------------ Alte Adressen: Umleitung und Anmelde-Brücke
# Kompatibilität für alte Pfade und Einladungen nach einer Migration.
_OLD_QUIZ_PATHS = ("/rangliste", "/fragen", "/verwaltung/fragen", "/app/quiz.js", "/api/progress", "/api/answer", "/api/import",
                   "/api/state", "/api/reset", "/api/melden")
# Auf einer alten Domain bleibt nur die Anmeldung erreichbar (dort gelten die alten Passkeys), alles andere geht zur neuen Domain.
_LEGACY_LOGIN = ("/anmelden", "/anmelden/code", "/abmelden", "/api/passkey/login/options", "/api/passkey/login/verify", "/healthz")
_LEGACY_DIRECT = ("/einladung/", "/datenschutz", "/setup")     # gehen ohne Anmeldung direkt zur neuen Adresse
BRIDGE_SECONDS = 120


def legacy_target(path, slug):
    """Neuer Pfad für einen Pfad aus der Zeit vor der Quiz-Börse, oder None."""
    if path == "/kompass" or path.startswith("/kompass/"):
        return f"/{slug}/literatur" + path[len("/kompass"):]
    if path == "/api/kompass-gesehen":
        return f"/{slug}/api/literatur-gesehen"
    for p in _OLD_QUIZ_PATHS:
        if path == p or path.startswith(p + "/"):
            return f"/{slug}{p}" + path[len(p):]
    return None


def _qs():
    qs = request.query_string.decode("latin-1")
    return "?" + qs if qs else ""


def bridge_to(target):
    """Angemeldet auf der alten Domain: Einmal-Token, mit dem die neue Domain eine eigene Sitzung startet.
    Die Sitzung auf der alten Domain endet dabei: sie ist nur Anmeldeseite. Sonst wäre man nach dem Abmelden
    auf der neuen Domain über die alte sofort wieder angemeldet."""
    tok = secrets.token_urlsafe(32)
    db().execute("INSERT INTO challenges(id,purpose,user_id,challenge,expires_at) VALUES(?,?,?,?,?)",
                 (sha(tok), "bridge", g.user["id"], b"", now() + BRIDGE_SECONDS))
    db().commit()
    end_session()
    return redirect(f"{BASE_URL}/anmelden/weiter?t={tok}&ziel={quote(target, safe='/')}")


@app.before_request
def legacy_gate():
    path = request.path
    if on_legacy_host() and BASE_URL:
        slug = LEGACY_HOSTS[(request.host or "").split(":")[0].lower()]
        target = (f"/{slug}/" if path == "/" else legacy_target(path, slug) or path)
        if path.startswith(("/static/", "/fonts/")) or path == "/healthz":
            return None
        if path.startswith(_LEGACY_DIRECT):
            return redirect(BASE_URL + path + _qs(), 301 if request.method in ("GET", "HEAD") else 307)
        if g.stage in ("enroll", "mfa") and path.startswith("/einrichten/"):
            return None                                   # Einrichtung des zweiten Faktors nach Zurücksetzen
        if g.stage == "full":
            if request.method in ("GET", "HEAD") and not is_api_path(path):
                want = safe_next(request.args.get("weiter"), "") if path == "/anmelden" else ""
                return bridge_to(want or (f"/{slug}/" if path in _LEGACY_LOGIN else target + _qs()))
            if path in _LEGACY_LOGIN:
                return None
            return redirect(BASE_URL + target + _qs(), 307)
        if path in _LEGACY_LOGIN:
            return None
        if request.method in ("GET", "HEAD") and not is_api_path(path):
            return redirect("/anmelden?weiter=" + quote(target + _qs(), safe="/"))
        return redirect(BASE_URL + target + _qs(), 307)
    if path == "/" and (request.args.get("thema") or request.args.get("abschnitt")):
        return redirect(f"/{LEGACY_QUIZ}/" + _qs(), 301)
    t = legacy_target(path, LEGACY_QUIZ)
    if t:
        return redirect(t + _qs(), 301 if request.method in ("GET", "HEAD") else 307)
    return None


@app.get("/anmelden/weiter")
def bridge_in():
    """Zielseite der Anmelde-Brücke auf der neuen Domain."""
    tok = request.args.get("t", "")
    ziel = safe_next(request.args.get("ziel"), "/")
    row = db().execute("SELECT * FROM challenges WHERE id=? AND purpose='bridge'", (sha(tok),)).fetchone() if tok else None
    if row:
        db().execute("DELETE FROM challenges WHERE id=?", (row["id"],))
        db().commit()
    u = db().execute("SELECT * FROM users WHERE id=?", (row["user_id"],)).fetchone() if row and row["expires_at"] >= now() else None
    if not u or not u["active"] or not mfa_ready(u):
        flash("Die Weiterleitung ist abgelaufen. Bitte melde dich hier an.", "warn")
        return redirect("/anmelden?weiter=" + quote(ziel, safe="/"))
    if g.stage != "full" or g.user["id"] != u["id"]:
        start_session(u["id"], "full")
    if not db().execute("SELECT 1 FROM passkeys WHERE user_id=? AND rp_id=?", (u["id"], RP_ID)).fetchone() and \
            db().execute("SELECT 1 FROM passkeys WHERE user_id=?", (u["id"],)).fetchone():
        flash(f"Willkommen auf der neuen Adresse {RP_ID}! Dein bisheriger Passkey gilt nur auf der alten Adresse. "
              "Unter „Konto“ kannst du hier einen neuen anlegen.", "ok")
    return redirect(ziel)


CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; media-src 'self' blob:; font-src 'self'; "
       "connect-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'; manifest-src 'self'")


@app.after_request
def headers(resp):
    if getattr(g, "set_csrf", False):
        set_cookie(resp, "sq_csrf", g.csrf, 365 * 86400)
    if g.get("new_session") is not None:
        tok = g.new_session
        if tok:
            set_cookie(resp, "sq_s", tok, SESSION_DAYS * 86400)
        else:
            resp.delete_cookie("sq_s", path="/")
    resp.headers["Content-Security-Policy"] = CSP
    resp.headers["X-Content-Type-Options"] = "nosniff"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=()"
    if (request.endpoint in ("avatar_img", "avatar_video") or (request.endpoint == "qz.lit_bild" and request.args.get("v"))) \
            and resp.status_code in (200, 206):
        resp.headers["Cache-Control"] = "private, max-age=31536000, immutable"
    elif request.endpoint != "static":
        resp.headers["Cache-Control"] = "no-store"
    return resp


@app.context_processor
def ctx():
    quiz = g.get("quiz")
    full = g.user is not None and g.stage == "full"
    member = g.get("member")
    lit_neu = bool(full and quiz is not None and quiz["pack"] == "san" and member is not None and not member["lit_seen"]
                   and request.method == "GET" and not request.path.startswith((qurl("literatur"), qurl("rangliste/frage"))))
    rp_id, origin = rp() if request else (RP_ID, ORIGIN)
    d = {"user": g.user, "stage": g.stage, "csrf": g.csrf, "rp_id": rp_id, "base_url": origin, "app_name": APP_NAME,
         "mail_ready": mail_ready(), "passkey_possible": bool(rp_id), "review_count": review_total() if full else 0,
         "quiz": quiz, "member": member, "qrole": qrole() if quiz is not None else None, "lit_neu": lit_neu,
         "is_padmin": full and is_padmin(), "is_creator": full and is_creator(), "on_legacy": on_legacy_host(),
         "ROLES": ROLES, "QROLES": QROLES, "QSTATES": QSTATES, "ACCENTS": ACCENTS}
    if quiz is not None:
        d.update(qbase=qurl("").rstrip("/"), qcount=question_count(), tcount=len(quiz_topics()), lit_label=lit_label(),
                 pk=PACKS.get(quiz["pack"] or "", {}), theme=quiz["theme"], accent=quiz["accent"])
    else:
        d.update(theme="portal", accent="blau")
    return d


def start_session(user_id, stage, data=None):
    """Neue Sitzung; vorhandene Sitzung dieses Browsers wird ersetzt (Schutz vor Session-Fixation)."""
    if g.sess:
        db().execute("DELETE FROM sessions WHERE token_hash=?", (g.sess["token_hash"],))
    tok = secrets.token_urlsafe(32)
    life = SESSION_DAYS * 86400 if stage == "full" else PRE_AUTH_MINUTES * 60 if stage == "mfa" else 3600
    db().execute("INSERT INTO sessions(token_hash,user_id,stage,created_at,expires_at,last_seen,data) VALUES(?,?,?,?,?,?,?)",
                 (sha(tok), user_id, stage, now(), now() + life, now(), json.dumps(data or {})))
    if stage == "full":
        db().execute("UPDATE users SET last_login=? WHERE id=?", (now(), user_id))
    db().execute("DELETE FROM sessions WHERE expires_at<?", (now(),))
    db().execute("DELETE FROM challenges WHERE expires_at<?", (now(),))
    db().commit()
    g.new_session = tok


def end_session():
    if g.sess:
        db().execute("DELETE FROM sessions WHERE token_hash=?", (g.sess["token_hash"],))
        db().commit()
    g.new_session = ""


def sess_data():
    return json.loads(g.sess["data"]) if g.sess else {}


def set_sess_data(d):
    db().execute("UPDATE sessions SET data=? WHERE token_hash=?", (json.dumps(d), g.sess["token_hash"]))
    db().commit()


def need(stage="full", admin=False):
    def deco(fn):
        @wraps(fn)
        def inner(*a, **kw):
            if not site_active() and stage == "full":
                return redirect("/setup")
            if g.user is None or g.stage is None:
                if is_api_path(request.path):
                    return jsonify(error="Nicht angemeldet"), 401
                weiter = request.full_path.rstrip("?") if request.method == "GET" and request.path != "/" else ""
                return redirect("/anmelden" + ("?weiter=" + quote(weiter, safe="/") if weiter else ""))
            if g.stage != stage:
                if is_api_path(request.path):
                    return jsonify(error="Nicht angemeldet"), 401
                return redirect(home_for_stage())
            if admin and g.user["role"] != "admin":
                abort(403)
            return fn(*a, **kw)
        return inner
    return deco


def home_for_stage():
    if g.stage == "full":
        return "/"
    if g.stage == "mfa":
        return "/anmelden/code"
    if g.stage == "enroll":
        d = sess_data()
        if not mfa_ready(g.user):
            return "/einrichten/email" if d.get("enroll_via") == "email" else "/einrichten/app"
        if d.get("codes"):
            return "/einrichten/codes"
        return "/einrichten/passkey"
    return "/anmelden"


# ------------------------------------------------------------------ Login-Bremse (nur im Speicher)
_fail_lock = threading.Lock()
_fails = {}


def too_many(key, limit=8, window=900):
    with _fail_lock:
        lst = [t for t in _fails.get(key, []) if t > time.time() - window]
        _fails[key] = lst
        return len(lst) >= limit


def add_fail(key):
    with _fail_lock:
        _fails.setdefault(key, []).append(time.time())


def clear_fails(key):
    with _fail_lock:
        _fails.pop(key, None)


# ------------------------------------------------------------------ Validierung
NAME_RE = re.compile(r"^[A-Za-zÀ-ÖØ-öø-ÿĀ-žḀ-ỿ]+(?:[ '\-][A-Za-zÀ-ÖØ-öø-ÿĀ-žḀ-ỿ]+)*$")
USER_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{2,31}$")


def check_name(first, last):
    errs = []
    for label, v in (("Vorname", first), ("Nachname", last)):
        if len(v) < 2:
            errs.append(f"{label}: bitte vollständig ausschreiben, nicht abkürzen.")
        elif len(v) > 60 or not NAME_RE.match(v):
            errs.append(f"{label}: nur Buchstaben, Leerzeichen, Bindestrich oder Apostroph.")
    return errs


def check_password(pw, pw2, username="", first="", last=""):
    if len(pw) < MIN_PW:
        return f"Das Passwort muss mindestens {MIN_PW} Zeichen lang sein."
    if len(pw) > 200:
        return "Das Passwort ist zu lang."
    if pw != pw2:
        return "Die beiden Passwörter stimmen nicht überein."
    low = pw.lower()
    for part in (username, first, last):
        if part and len(part) >= 3 and part.lower() in low:
            return "Das Passwort darf deinen Namen oder Benutzernamen nicht enthalten."
    if len(set(pw)) < 5:
        return "Das Passwort ist zu einfach."
    return None


def clean(s, n=200):
    return " ".join((s or "").split())[:n]


# ------------------------------------------------------------------ WebAuthn (Passkeys)
class WAError(Exception):
    pass


def cose_verifier(cose):
    """Gibt eine Funktion verify(sig, data) für einen COSE-Schlüssel zurück."""
    kty, alg = cose.get(1), cose.get(3)
    if kty == 2 and alg == -7 and cose.get(-1) == 1:
        x, y = cose.get(-2), cose.get(-3)
        if not (isinstance(x, bytes) and isinstance(y, bytes) and len(x) == 32 and len(y) == 32):
            raise WAError("Ungültiger EC-Schlüssel")
        pub = ec.EllipticCurvePublicNumbers(int.from_bytes(x, "big"), int.from_bytes(y, "big"), ec.SECP256R1()).public_key()
        return lambda sig, data: pub.verify(sig, data, ec.ECDSA(hashes.SHA256()))
    if kty == 3 and alg == -257:
        n, e = cose.get(-1), cose.get(-2)
        pub = rsa.RSAPublicNumbers(int.from_bytes(e, "big"), int.from_bytes(n, "big")).public_key()
        if pub.key_size < 2048:
            raise WAError("RSA-Schlüssel zu kurz")
        return lambda sig, data: pub.verify(sig, data, padding.PKCS1v15(), hashes.SHA256())
    if kty == 1 and alg == -8 and cose.get(-1) == 6:
        pub = ed25519.Ed25519PublicKey.from_public_bytes(cose.get(-2))
        return lambda sig, data: pub.verify(sig, data)
    raise WAError("Dieses Passkey-Verfahren wird nicht unterstützt.")


def parse_auth_data(ad):
    if len(ad) < 37:
        raise WAError("authData zu kurz")
    res = {"rp_hash": ad[:32], "flags": ad[32], "count": int.from_bytes(ad[33:37], "big")}
    if res["flags"] & 0x40:
        if len(ad) < 55:
            raise WAError("authData zu kurz")
        ln = int.from_bytes(ad[53:55], "big")
        res["cred_id"] = ad[55:55 + ln]
        bio = io.BytesIO(ad[55 + ln:])
        res["cose"] = cbor2.CBORDecoder(bio).decode()
        res["cose_bytes"] = ad[55 + ln:55 + ln + bio.tell()]
    return res


def rp():
    """(RP-ID, Origin) für Passkeys auf diesem Host. Auf einer alten Domain (LEGACY_HOSTS) gelten deren Passkeys weiter:
    Man meldet sich dort an und wird dann auf die neue Domain durchgereicht (Anmelde-Brücke)."""
    host = (request.host or "").split(":")[0].lower()
    if host in LEGACY_HOSTS:
        return host, f"https://{host}"
    return RP_ID, ORIGIN


def on_legacy_host():
    return (request.host or "").split(":")[0].lower() in LEGACY_HOSTS


def check_client_data(raw, typ, challenge):
    cd = json.loads(raw)
    if cd.get("type") != typ:
        raise WAError("Falscher Typ")
    if not hmac.compare_digest(unb64u(cd.get("challenge", "")), challenge):
        raise WAError("Challenge passt nicht")
    if cd.get("origin") != rp()[1]:
        raise WAError(f"Passkeys gehen nur über {rp()[1]}")
    if cd.get("crossOrigin"):
        raise WAError("crossOrigin nicht erlaubt")


def check_flags(ad):
    if ad["rp_hash"] != hashlib.sha256(rp()[0].encode()).digest():
        raise WAError("Falsche Domain")
    if not ad["flags"] & 0x01:
        raise WAError("Keine Bestätigung am Gerät")
    if not ad["flags"] & 0x04:
        raise WAError("Das Gerät hat dich nicht per PIN, Fingerabdruck oder Gesicht geprüft.")


def new_challenge(purpose, user_id=None):
    cid = secrets.token_urlsafe(16)
    ch = secrets.token_bytes(32)
    db().execute("INSERT INTO challenges(id,purpose,user_id,challenge,expires_at) VALUES(?,?,?,?,?)",
                 (cid, purpose, user_id, ch, now() + 300))
    db().commit()
    return cid, ch


def take_challenge(cid, purpose, user_id=None):
    row = db().execute("SELECT * FROM challenges WHERE id=?", (str(cid),)).fetchone()
    db().execute("DELETE FROM challenges WHERE id=?", (str(cid),))
    db().commit()
    if not row or row["purpose"] != purpose or row["expires_at"] < now() or row["user_id"] != user_id:
        raise WAError("Die Anfrage ist abgelaufen. Bitte noch einmal versuchen.")
    return row["challenge"]


def passkey_user_allowed():
    return g.user is not None and g.stage in ("full", "enroll") and mfa_ready(g.user)


@app.post("/api/passkey/register/options")
def pk_reg_options():
    if not RP_ID:
        return jsonify(error="Passkeys sind nicht eingerichtet (BASE_URL fehlt)."), 400
    if on_legacy_host():
        return jsonify(error=f"Neue Passkeys bitte unter {ORIGIN} anlegen."), 400
    if not passkey_user_allowed():
        return jsonify(error="Nicht angemeldet"), 401
    u = g.user
    cid, ch = new_challenge("reg", u["id"])
    excl = [{"type": "public-key", "id": b64u(r["cred_id"])}
            for r in db().execute("SELECT cred_id FROM passkeys WHERE user_id=?", (u["id"],))]
    return jsonify(challengeId=cid, publicKey={
        "rp": {"id": RP_ID, "name": APP_NAME},
        "user": {"id": b64u(u["webauthn_id"]), "name": u["username"], "displayName": f"{u['first_name']} {u['last_name']}"},
        "challenge": b64u(ch),
        "pubKeyCredParams": [{"type": "public-key", "alg": a} for a in (-7, -8, -257)],
        "timeout": 120000,
        "excludeCredentials": excl,
        "authenticatorSelection": {"residentKey": "required", "requireResidentKey": True, "userVerification": "required"},
        "attestation": "none",
    })


@app.post("/api/passkey/register/verify")
def pk_reg_verify():
    if not passkey_user_allowed():
        return jsonify(error="Nicht angemeldet"), 401
    body = request.get_json(silent=True) or {}
    try:
        ch = take_challenge(body.get("challengeId"), "reg", g.user["id"])
        cred = body.get("credential") or {}
        resp = cred.get("response") or {}
        check_client_data(unb64u(resp.get("clientDataJSON", "")), "webauthn.create", ch)
        att = cbor2.loads(unb64u(resp.get("attestationObject", "")))
        ad = parse_auth_data(att["authData"])
        check_flags(ad)
        if "cred_id" not in ad or ad["cred_id"] != unb64u(cred.get("rawId", "")):
            raise WAError("Schlüssel-ID passt nicht")
        cose_verifier(ad["cose"])
        if db().execute("SELECT 1 FROM passkeys WHERE cred_id=?", (ad["cred_id"],)).fetchone():
            raise WAError("Dieser Passkey ist schon registriert.")
    except (WAError, ValueError, KeyError, TypeError, cbor2.CBORDecodeError, json.JSONDecodeError) as e:
        return jsonify(error=str(e) if isinstance(e, WAError) else "Ungültige Antwort des Geräts."), 400
    name = clean(body.get("name"), 60) or guess_device()
    db().execute("INSERT INTO passkeys(user_id,cred_id,public_key,sign_count,name,created_at,rp_id) VALUES(?,?,?,?,?,?,?)",
                 (g.user["id"], ad["cred_id"], ad["cose_bytes"], ad["count"], name, now(), rp()[0]))
    db().commit()
    return jsonify(ok=True)


def guess_device():
    ua = request.headers.get("User-Agent", "")
    for k, v in (("iPhone", "iPhone"), ("iPad", "iPad"), ("Android", "Android"), ("Macintosh", "Mac"),
                 ("Windows", "Windows"), ("Linux", "Linux")):
        if k in ua:
            return f"Passkey ({v})"
    return "Passkey"


@app.post("/api/passkey/login/options")
def pk_login_options():
    if not RP_ID or not site_active():
        return jsonify(error="Passkeys sind nicht verfügbar."), 400
    if too_many("pk-global", limit=60, window=60):
        return jsonify(error="Zu viele Versuche, bitte kurz warten."), 429
    cid, ch = new_challenge("login")
    return jsonify(challengeId=cid, publicKey={"rpId": rp()[0], "challenge": b64u(ch), "timeout": 120000,
                                               "userVerification": "required", "allowCredentials": []})


@app.post("/api/passkey/login/verify")
def pk_login_verify():
    body = request.get_json(silent=True) or {}
    try:
        ch = take_challenge(body.get("challengeId"), "login")
        cred = body.get("credential") or {}
        resp = cred.get("response") or {}
        row = db().execute("SELECT p.*, u.active, u.webauthn_id, u.totp_secret, u.mfa_email FROM passkeys p JOIN users u ON u.id=p.user_id "
                           "WHERE p.cred_id=?", (unb64u(cred.get("rawId", "")),)).fetchone()
        if not row:
            raise WAError("Dieser Passkey ist hier nicht (mehr) registriert.")
        cdj = unb64u(resp.get("clientDataJSON", ""))
        check_client_data(cdj, "webauthn.get", ch)
        adb = unb64u(resp.get("authenticatorData", ""))
        ad = parse_auth_data(adb)
        check_flags(ad)
        uh = resp.get("userHandle")
        if uh and unb64u(uh) != row["webauthn_id"]:
            raise WAError("Passkey gehört zu einem anderen Konto.")
        try:
            cose_verifier(cbor2.loads(row["public_key"]))(unb64u(resp.get("signature", "")),
                                                         adb + hashlib.sha256(cdj).digest())
        except InvalidSignature:
            raise WAError("Signatur ungültig.")
        if ad["count"] and row["sign_count"] and ad["count"] <= row["sign_count"]:
            raise WAError("Dieser Passkey wurde womöglich kopiert. Bitte an die Verwaltung wenden.")
        if not row["active"] or not mfa_ready(row):
            raise WAError("Dieses Konto ist gesperrt oder noch nicht fertig eingerichtet.")
    except (WAError, ValueError, KeyError, TypeError, cbor2.CBORDecodeError, json.JSONDecodeError) as e:
        add_fail("pk-global")
        return jsonify(error=str(e) if isinstance(e, WAError) else "Ungültige Antwort des Geräts."), 400
    db().execute("UPDATE passkeys SET sign_count=?, last_used=? WHERE id=?", (ad["count"], now(), row["id"]))
    start_session(row["user_id"], "full")
    w = body.get("weiter")
    return jsonify(ok=True, redirect=safe_next(w if isinstance(w, str) else "", "/"))


# ------------------------------------------------------------------ TOTP & Wiederherstellungscodes
def totp_uri(secret, username):
    return pyotp.TOTP(secret).provisioning_uri(name=username, issuer_name=APP_NAME)


def qr_data_uri(text):
    buf = io.BytesIO()
    segno.make(text, error="m").save(buf, kind="svg", scale=5, border=2, dark="#1C1C1C", light="#FFFFFF", xmldecl=False)
    return "data:image/svg+xml;base64," + base64.b64encode(buf.getvalue()).decode()


def verify_totp(user, code):
    """Prüft einen 6-stelligen Code, jeder Code gilt nur einmal."""
    code = re.sub(r"\s", "", code or "")
    if not re.fullmatch(r"\d{6}", code) or not user["totp_secret"]:
        return False
    t = pyotp.TOTP(user["totp_secret"])
    step_now = int(time.time()) // 30
    for off in (-1, 0, 1):
        step = step_now + off
        if step > user["totp_last"] and hmac.compare_digest(t.at(step * 30), code):
            db().execute("UPDATE users SET totp_last=? WHERE id=?", (step, user["id"]))
            db().commit()
            return True
    return False


def match_totp(secret, code):
    """Zeitschritt, zu dem der Code passt (±30 s), sonst None. Für das Einrichten einer App."""
    code = re.sub(r"\s", "", code or "")
    if not re.fullmatch(r"\d{6}", code):
        return None
    t = pyotp.TOTP(secret)
    step_now = int(time.time()) // 30
    return next((st for st in (step_now - 1, step_now, step_now + 1) if hmac.compare_digest(t.at(st * 30), code)), None)


def make_recovery_codes(user_id):
    alphabet = "abcdefghjkmnpqrstuvwxyz23456789"
    codes = ["-".join("".join(secrets.choice(alphabet) for _ in range(5)) for _ in range(2)) for _ in range(10)]
    db().execute("DELETE FROM recovery_codes WHERE user_id=?", (user_id,))
    db().executemany("INSERT INTO recovery_codes(user_id,code_hash) VALUES(?,?)", [(user_id, sha(c)) for c in codes])
    db().commit()
    return codes


def use_recovery_code(user_id, code):
    code = re.sub(r"[^a-z0-9]", "", (code or "").lower())
    if len(code) != 10:
        return False
    h = sha(code[:5] + "-" + code[5:])
    row = db().execute("SELECT id FROM recovery_codes WHERE user_id=? AND code_hash=? AND used_at IS NULL", (user_id, h)).fetchone()
    if not row:
        return False
    db().execute("UPDATE recovery_codes SET used_at=? WHERE id=?", (now(), row["id"]))
    db().commit()
    return True


# ------------------------------------------------------------------ E-Mail-Versand (SMTP) und E-Mail-Codes
SMTP_KEYS = ("smtp_host", "smtp_port", "smtp_security", "smtp_user", "smtp_pass", "smtp_from", "smtp_name")
SMTP_SECURITY = {"starttls": ("STARTTLS", 587), "ssl": ("SSL/TLS", 465), "none": ("Unverschlüsselt", 25)}
PORT_SECURITY = {"465": "ssl", "587": "starttls"}   # Standardports, bei denen nur eine Verschlüsselung funktioniert
MAIL_RE = re.compile(r"^[^@\s<>\"',;]{1,64}@[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?)+$")
EMAIL_CODE_MINUTES = 10


class MailError(Exception):
    pass


def _fernet():
    # Das SMTP-Passwort liegt verschlüsselt in der Datenbank; der Schlüssel steht in DATA_DIR/secret-key.
    return Fernet(base64.urlsafe_b64encode(hashlib.sha256(b"sanquiz-smtp:" + app.secret_key).digest()))


def smtp_conf():
    c = {k: setting(k) for k in SMTP_KEYS}
    if c["smtp_pass"]:
        try:
            c["smtp_pass"] = _fernet().decrypt(c["smtp_pass"].encode()).decode()
        except InvalidToken:
            c["smtp_pass"] = ""
    if c["smtp_security"] not in SMTP_SECURITY:
        c["smtp_security"] = "starttls"
    return c


def mail_ready():
    if "mail_ready" not in g:
        g.mail_ready = bool(setting("smtp_host") and setting("smtp_from"))
    return g.mail_ready


def clean_mail(s):
    s = (s or "").strip()
    if len(s) > 254 or not MAIL_RE.match(s):
        return None
    local, domain = s.rsplit("@", 1)
    return f"{local}@{domain.lower()}"


@app.template_filter("mask")
def mask_mail(addr):
    if not addr or "@" not in addr:
        return addr or ""
    local, domain = addr.rsplit("@", 1)
    return (local[:2] if len(local) > 3 else local[:1]) + "•••@" + domain


def send_mail(to, subject, text, html=None, conf=None):
    c = conf or smtp_conf()
    if not (c["smtp_host"] and c["smtp_from"]):
        raise MailError("Der E-Mail-Versand ist nicht eingerichtet.")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr((c["smtp_name"] or APP_NAME, c["smtp_from"]))
    msg["To"] = to
    msg["Date"] = formatdate(localtime=True)
    msg["Message-ID"] = make_msgid(domain=c["smtp_from"].rsplit("@", 1)[-1])
    msg["Auto-Submitted"] = "auto-generated"
    msg.set_content(text)
    if html:
        msg.add_alternative(html, subtype="html")
    sec = c["smtp_security"]
    port = int(c["smtp_port"]) if str(c["smtp_port"]).isdigit() else SMTP_SECURITY[sec][1]
    sec = PORT_SECURITY.get(str(port), sec)
    tls = ssl.create_default_context()
    try:
        if sec == "ssl":
            s = smtplib.SMTP_SSL(c["smtp_host"], port, timeout=15, context=tls)
        else:
            s = smtplib.SMTP(c["smtp_host"], port, timeout=15)
        with s:
            if sec == "starttls":
                s.starttls(context=tls)
            if c["smtp_user"]:
                s.login(c["smtp_user"], c["smtp_pass"])
            s.send_message(msg)
    except smtplib.SMTPAuthenticationError:
        raise MailError("Der Mailserver hat Benutzername oder Passwort abgelehnt.")
    except smtplib.SMTPRecipientsRefused:
        raise MailError("Der Mailserver hat die Empfängeradresse abgelehnt.")
    except smtplib.SMTPNotSupportedError:
        raise MailError("Der Mailserver unterstützt die gewählte Verschlüsselung oder Anmeldung nicht.")
    except ssl.SSLError as e:
        raise MailError(f"TLS-Fehler beim Mailserver ({e.reason or e}). Stimmen Port und Verschlüsselung?")
    except (TimeoutError, smtplib.SMTPServerDisconnected) as e:
        raise MailError(f"Der Mailserver antwortet nicht (Zeitüberschreitung). Meist passt die Verschlüsselung nicht zum Port: "
                        f"465 = SSL/TLS, 587 = STARTTLS. ({type(e).__name__})")
    except ConnectionRefusedError:
        raise MailError(f"Der Mailserver nimmt auf Port {port} keine Verbindungen an. Stimmt der Port?")
    except socket.gaierror:
        raise MailError(f"Den Mailserver „{c['smtp_host']}“ gibt es nicht. Bitte den Namen prüfen.")
    except (smtplib.SMTPException, OSError) as e:
        raise MailError(f"Der Mailserver ist nicht erreichbar oder hat abgelehnt ({type(e).__name__}: {e}).")


def code_mail(name, code, purpose):
    lead = {"login": "du meldest dich gerade bei der Quiz-Börse an. Dein Anmeldecode lautet:",
            "setup": "du richtest gerade E-Mail-Codes für dein Konto ein. Dein Bestätigungscode lautet:"}[purpose]
    pretty = f"{code[:3]} {code[3:]}"
    text = (f"Hallo {name},\n\n{lead}\n\n    {pretty}\n\nDer Code gilt {EMAIL_CODE_MINUTES} Minuten und nur einmal.\n\n"
            "Warst du das nicht? Dann kennt womöglich jemand dein Passwort. Ändere es bitte unter „Konto“ "
            "und gib der Verwaltung Bescheid. Gib den Code niemandem weiter.\n\n"
            f"{APP_NAME}{chr(10) + BASE_URL if BASE_URL else ''}\n")
    esc = lambda s: str(Markup.escape(s))
    html = f"""<!doctype html><html lang="de"><body style="margin:0;padding:24px;background:#f2f2f5;font-family:-apple-system,Segoe UI,Roboto,Helvetica,Arial,sans-serif;color:#1c1c1e">
<div style="max-width:460px;margin:0 auto;background:#ffffff;border-radius:18px;overflow:hidden;border:1px solid #e5e5ea">
<div style="background:#C8102E;color:#ffffff;padding:18px 24px;font-weight:700;font-size:17px">{esc(APP_NAME)}</div>
<div style="padding:24px">
<p style="margin:0 0 12px;font-size:16px">Hallo {esc(name)},</p>
<p style="margin:0 0 18px;font-size:15px;line-height:1.5">{esc(lead)}</p>
<p style="margin:0 0 18px;text-align:center;font-size:34px;font-weight:700;letter-spacing:6px;font-family:ui-monospace,Menlo,Consolas,monospace;background:#f2f2f5;border-radius:12px;padding:14px 0">{pretty}</p>
<p style="margin:0 0 12px;font-size:14px;color:#3c3c43">Der Code gilt {EMAIL_CODE_MINUTES} Minuten und nur einmal.</p>
<p style="margin:0;font-size:13px;line-height:1.5;color:#6c6c70">Warst du das nicht? Dann kennt womöglich jemand dein Passwort. Ändere es bitte unter „Konto“ und gib der Verwaltung Bescheid. Gib den Code niemandem weiter.</p>
</div></div></body></html>"""
    return f"{pretty} ist dein Code · {APP_NAME}", text, html


def send_email_code(addr, purpose, d):
    """Schickt einen 6-stelligen Code an addr und merkt ihn sich (gehasht) in den Sitzungsdaten d.
    Gibt eine Fehlermeldung zurück oder None. d wird nur bei Erfolg geändert und gespeichert."""
    if not mail_ready():
        return "Der E-Mail-Versand ist zurzeit nicht eingerichtet. Bitte an die Verwaltung wenden."
    wait = d.get("ecode_sent", 0) + 30 - now()
    if wait > 0:
        return f"Bitte warte noch {wait} Sekunden, bevor du einen neuen Code anforderst."
    if d.get("ecode_n", 0) >= 5:
        return "Zu viele Codes angefordert. Bitte melde dich neu an oder wende dich an die Verwaltung."
    if too_many("mail:" + addr.lower(), limit=8, window=3600) or too_many("mail-global", limit=120, window=3600):
        return "Zu viele E-Mails in kurzer Zeit. Bitte später noch einmal versuchen."
    code = f"{secrets.randbelow(10 ** 6):06d}"
    try:
        send_mail(addr, *code_mail(g.user["first_name"], code, purpose))
    except MailError as e:
        app.logger.warning("E-Mail-Code an %s fehlgeschlagen: %s", mask_mail(addr), e)
        return "Die E-Mail konnte nicht verschickt werden. Bitte später noch einmal versuchen oder an die Verwaltung wenden."
    add_fail("mail:" + addr.lower())
    add_fail("mail-global")
    d.update(ecode=sha(f"{g.sess['token_hash']}:{purpose}:{code}"), ecode_for=purpose, ecode_to=addr,
             ecode_exp=now() + EMAIL_CODE_MINUTES * 60, ecode_sent=now(), ecode_n=d.get("ecode_n", 0) + 1)
    set_sess_data(d)
    return None


def take_email_code(d, purpose, code):
    """Prüft einen E-Mail-Code; ein richtiger Code wird sofort verbraucht."""
    code = re.sub(r"\s", "", code or "")
    if not re.fullmatch(r"\d{6}", code) or d.get("ecode_for") != purpose or d.get("ecode_exp", 0) < now():
        return False
    if not hmac.compare_digest(d.get("ecode", ""), sha(f"{g.sess['token_hash']}:{purpose}:{code}")):
        return False
    for k in ("ecode", "ecode_for", "ecode_exp"):
        d.pop(k, None)
    set_sess_data(d)
    return True


def mfa_ready(u):
    """Konto vollständig eingerichtet: mindestens ein zweiter Faktor (App oder E-Mail)."""
    return u["totp_secret"] is not None or u["mfa_email"] is not None


MFA_READY_SQL = "(u.totp_secret IS NOT NULL OR u.mfa_email IS NOT NULL)"


# ------------------------------------------------------------------ Einrichtung der Website
def setup_token():
    try:
        with open(SETUP_TOKEN_FILE, encoding="utf-8") as f:
            return f.read().strip()
    except FileNotFoundError:
        return ""


def create_user(first, last, username, pw, role, grp=None, invited_by=None, board=None):
    cur = db().execute(
        "INSERT INTO users(username,first_name,last_name,pw_hash,webauthn_id,role,grp,invited_by,created_at,privacy_accepted_at,"
        "board,board_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
        (username, first, last, ph.hash(pw), secrets.token_bytes(16), role, grp, invited_by, now(), now(),
         board, now() if board is not None else None))
    return cur.lastrowid


@app.route("/setup", methods=["GET", "POST"])
def setup():
    if site_active():
        return redirect("/")
    form = {}
    errors = []
    if request.method == "POST":
        form = {k: clean(request.form.get(k, ""), 400) for k in ("first", "last", "username", "resp_name", "resp_contact")}
        form["resp_contact"] = (request.form.get("resp_contact") or "").strip()[:600]
        tok = request.form.get("token", "").strip()
        real = setup_token()
        if too_many("setup", limit=10):
            errors.append("Zu viele Versuche. Bitte 15 Minuten warten.")
        elif not real or not hmac.compare_digest(tok, real):
            add_fail("setup")
            errors.append("Der Einrichtungscode stimmt nicht. Er steht in der Ausgabe des Installationsskripts.")
        username = form["username"].lower()
        errors += check_name(form["first"], form["last"])
        if not USER_RE.match(username):
            errors.append("Benutzername: 3 bis 32 Zeichen, nur Kleinbuchstaben, Ziffern, Punkt, Binde- oder Unterstrich.")
        pwerr = check_password(request.form.get("pw", ""), request.form.get("pw2", ""), username, form["first"], form["last"])
        if pwerr:
            errors.append(pwerr)
        if not form["resp_name"] or not form["resp_contact"]:
            errors.append("Bitte Verantwortliche Stelle und Kontakt für die Datenschutzerklärung angeben.")
        if not request.form.get("ok_name") or not request.form.get("ok_privacy"):
            errors.append("Bitte beide Bestätigungen ankreuzen.")
        if not errors:
            # Ein abgebrochener früherer Einrichtungsversuch wird verworfen.
            db().execute("DELETE FROM users")
            uid = create_user(form["first"], form["last"], username, request.form["pw"], "admin")
            db().execute("DELETE FROM quiz_members")
            for row in db().execute("SELECT id FROM quizzes WHERE pack IS NOT NULL").fetchall():
                join_quiz(row["id"], uid, "admin")
                db().execute("UPDATE quizzes SET owner_id=? WHERE id=?", (uid, row["id"]))
            set_setting("resp_name", form["resp_name"])
            set_setting("resp_contact", form["resp_contact"])
            db().commit()
            start_session(uid, "enroll")
            return redirect("/einrichten/app")
    return render_template("setup.html", form=form, errors=errors, has_token=bool(setup_token()))


def enrollment_done():
    """Wird aufgerufen, wenn ein Konto vollständig eingerichtet ist."""
    if not site_active() and g.user["role"] == "admin":
        set_setting("active", "1")
        db().commit()
        try:
            os.remove(SETUP_TOKEN_FILE)
        except FileNotFoundError:
            pass


@app.route("/einrichten/app", methods=["GET", "POST"])
@need("enroll")
def enroll_app():
    if mfa_ready(g.user):
        return redirect(home_for_stage())
    d = sess_data()
    if d.pop("enroll_via", None):
        set_sess_data(d)
    if "totp_pending" not in d:
        d["totp_pending"] = pyotp.random_base32()
        set_sess_data(d)
    secret = d["totp_pending"]
    error = None
    if request.method == "POST":
        hit = match_totp(secret, request.form.get("code"))
        if hit is not None:
            db().execute("UPDATE users SET totp_secret=?, totp_last=? WHERE id=?", (secret, hit, g.user["id"]))
            codes = make_recovery_codes(g.user["id"])
            d.pop("totp_pending", None)
            d["codes"] = codes
            set_sess_data(d)
            return redirect("/einrichten/codes")
        error = "Der Code stimmt nicht. Prüfe, ob die Uhrzeit auf dem Handy stimmt, und nimm den aktuellen Code."
    uri = totp_uri(secret, g.user["username"])
    pretty = " ".join(secret[i:i + 4] for i in range(0, len(secret), 4))
    return render_template("enroll_app.html", qr=qr_data_uri(uri), secret=pretty, uri=uri, error=error, step=1)


@app.route("/einrichten/email", methods=["GET", "POST"])
@need("enroll")
def enroll_email():
    if mfa_ready(g.user):
        return redirect(home_for_stage())
    if not mail_ready():
        return redirect("/einrichten/app")
    d = sess_data()
    if d.get("enroll_via") != "email":
        d["enroll_via"] = "email"
        set_sess_data(d)
    error, addr = None, d.get("email_pending", "")
    if request.method == "POST":
        action = request.form.get("aktion")
        if action == "senden":
            addr = (request.form.get("email") or "").strip()
            ok = clean_mail(addr)
            if not ok:
                error = "Bitte gib eine gültige E-Mail-Adresse ein."
            else:
                addr = ok
                error = send_email_code(ok, "setup", d)
                if not error:
                    d["email_pending"] = ok
                    set_sess_data(d)
                    return redirect("/einrichten/email")
        elif action == "andere":
            for k in ("email_pending", "ecode", "ecode_for", "ecode_exp"):
                d.pop(k, None)
            set_sess_data(d)
            return redirect("/einrichten/email")
        elif action == "pruefen" and addr:
            if g.sess["mfa_tries"] >= 8:
                error = "Zu viele falsche Codes. Bitte fordere einen neuen Code an."
                for k in ("ecode", "ecode_for", "ecode_exp"):
                    d.pop(k, None)
                set_sess_data(d)
                db().execute("UPDATE sessions SET mfa_tries=0 WHERE token_hash=?", (g.sess["token_hash"],))
                db().commit()
            elif take_email_code(d, "setup", request.form.get("code")) and d.get("ecode_to") == addr:
                db().execute("UPDATE users SET mfa_email=?, mfa_email_at=? WHERE id=?", (addr, now(), g.user["id"]))
                db().execute("UPDATE sessions SET mfa_tries=0 WHERE token_hash=?", (g.sess["token_hash"],))
                for k in ("email_pending", "enroll_via", "ecode_to", "ecode_sent", "ecode_n"):
                    d.pop(k, None)
                d["codes"] = make_recovery_codes(g.user["id"])
                set_sess_data(d)
                return redirect("/einrichten/codes")
            else:
                db().execute("UPDATE sessions SET mfa_tries=mfa_tries+1 WHERE token_hash=?", (g.sess["token_hash"],))
                db().commit()
                error = "Der Code stimmt nicht oder ist abgelaufen."
    sent = bool(d.get("email_pending")) and d.get("ecode_for") == "setup"
    return render_template("enroll_email.html", error=error, addr=addr, sent=sent, step=1)


@app.route("/einrichten/codes", methods=["GET", "POST"])
@need("enroll")
def enroll_codes():
    d = sess_data()
    if not d.get("codes"):
        return redirect(home_for_stage())
    if request.method == "POST":
        if not request.form.get("saved"):
            flash("Bitte bestätige, dass du die Codes sicher aufbewahrt hast.", "err")
            return redirect("/einrichten/codes")
        d.pop("codes")
        set_sess_data(d)
        return redirect("/einrichten/passkey")
    return render_template("enroll_codes.html", codes=d["codes"], step=2)


@app.route("/einrichten/passkey", methods=["GET", "POST"])
@need("enroll")
def enroll_passkey():
    if not mfa_ready(g.user) or sess_data().get("codes"):
        return redirect(home_for_stage())
    if request.method == "POST":
        enrollment_done()
        weiter = safe_next(sess_data().get("weiter"), "/")
        start_session(g.user["id"], "full")
        flash("Fertig! Dein Konto ist eingerichtet.", "ok")
        return redirect(weiter)
    keys = db().execute("SELECT name, created_at FROM passkeys WHERE user_id=?", (g.user["id"],)).fetchall()
    return render_template("enroll_passkey.html", keys=keys, step=3)


# ------------------------------------------------------------------ Anmelden
@app.route("/anmelden", methods=["GET", "POST"])
def login():
    if not site_active():
        return redirect("/setup")
    weiter = safe_next(request.values.get("weiter"), "")
    if g.stage == "full":
        return redirect(weiter or "/")
    error = None
    username = ""
    if request.method == "POST":
        username = clean(request.form.get("username"), 64).lower()
        pw = request.form.get("pw", "")
        key = "u:" + username
        if too_many(key) or too_many("global", limit=100, window=60):
            error = "Zu viele Fehlversuche. Bitte 15 Minuten warten oder mit Passkey anmelden."
        else:
            u = db().execute("SELECT * FROM users WHERE username=?", (username,)).fetchone()
            ok = False
            if u and u["pw_hash"]:
                try:
                    ok = ph.verify(u["pw_hash"], pw)
                except (VerifyMismatchError, VerificationError, InvalidHashError):
                    ok = False
            else:
                try:
                    ph.verify("$argon2id$v=19$m=65536,t=3,p=4$c29tZXNhbHRzb21lc2FsdA$RdescudvJCsgt3ub+b+dWRWJTmaaJObG", pw)
                except Exception:
                    pass
            if not ok or not u["active"]:
                add_fail(key)
                add_fail("global")
                error = "Benutzername oder Passwort falsch." if not ok else "Dieses Konto ist gesperrt. Bitte an die Verwaltung wenden."
            else:
                if ph.check_needs_rehash(u["pw_hash"]):
                    db().execute("UPDATE users SET pw_hash=? WHERE id=?", (ph.hash(pw), u["id"]))
                    db().commit()
                if not mfa_ready(u):
                    start_session(u["id"], "enroll", {"weiter": weiter} if weiter else None)
                    return redirect("/einrichten/app")
                start_session(u["id"], "mfa", {"weiter": weiter} if weiter else None)
                return redirect("/anmelden/code")
    return render_template("login.html", error=error, username=username, weiter=weiter,
                           new_url=BASE_URL + (weiter or "/"), new_host=RP_ID)


@app.route("/anmelden/code", methods=["GET", "POST"])
def login_code():
    if g.stage != "mfa":
        return redirect(home_for_stage() if g.stage else "/anmelden")
    u, uid = g.user, g.user["id"]
    has_app, has_mail = u["totp_secret"] is not None, u["mfa_email"] is not None and mail_ready()
    d = sess_data()
    error = notice = None
    if request.method == "GET" and has_mail and not has_app and not d.get("ecode_sent"):
        # Nur E-Mail als zweiter Faktor: Code gleich beim ersten Aufruf verschicken
        error = send_email_code(u["mfa_email"], "login", d)
        if not error:
            notice = f"Wir haben dir einen Code an {mask_mail(u['mfa_email'])} geschickt."
    elif request.method == "POST" and request.form.get("aktion") == "mail":
        if has_mail:
            error = send_email_code(u["mfa_email"], "login", d)
            if not error:
                flash(f"Code an {mask_mail(u['mfa_email'])} geschickt. Er gilt {EMAIL_CODE_MINUTES} Minuten.", "ok")
                return redirect("/anmelden/code")
    elif request.method == "POST":
        code = request.form.get("code", "")
        if g.sess["mfa_tries"] >= 5:
            end_session()
            flash("Zu viele falsche Codes. Bitte neu anmelden.", "err")
            return redirect("/anmelden")
        by_mail = has_mail and take_email_code(d, "login", code)
        if by_mail or verify_totp(u, code) or use_recovery_code(uid, code):
            clear_fails("u:" + u["username"].lower())
            used_recovery = not by_mail and ("-" in code or len(re.sub(r"\s", "", code)) > 6)
            weiter = safe_next(d.get("weiter"), "/")
            start_session(uid, "full")
            if used_recovery:
                left = db().execute("SELECT COUNT(*) FROM recovery_codes WHERE user_id=? AND used_at IS NULL", (uid,)).fetchone()[0]
                flash(f"Mit Notfallcode angemeldet. Es sind noch {left} Codes übrig. "
                      "Unter „Konto“ kannst du neue erzeugen.", "warn")
            return redirect(weiter)
        db().execute("UPDATE sessions SET mfa_tries=mfa_tries+1 WHERE token_hash=?", (g.sess["token_hash"],))
        db().commit()
        error = "Der Code stimmt nicht."
    mail_sent = d.get("ecode_for") == "login" and d.get("ecode_exp", 0) > now()
    return render_template("login_code.html", error=error, notice=notice, has_app=has_app, has_mail=has_mail,
                           mail_sent=mail_sent, mail_to=mask_mail(u["mfa_email"]) if u["mfa_email"] else "",
                           mail_broken=u["mfa_email"] is not None and not mail_ready())


@app.post("/abmelden")
def logout():
    end_session()
    flash("Du bist abgemeldet.", "ok")
    return redirect("/anmelden")


# ------------------------------------------------------------------ Einladungen
def invite_valid(inv):
    return (inv and not inv["revoked"] and inv["expires_at"] > now()
            and (inv["max_uses"] is None or inv["uses"] < inv["max_uses"]))


def invite_link(inv):
    return f"{BASE_URL or request.host_url.rstrip('/')}/einladung/{inv['token']}"


@app.route("/einladung/<token>", methods=["GET", "POST"])
def invite(token):
    if not site_active():
        return redirect("/setup")
    inv = db().execute("SELECT * FROM invites WHERE token=?", (token,)).fetchone()
    if not invite_valid(inv):
        return render_template("message.html", title="Einladung ungültig",
                               text="Dieser Link ist abgelaufen, wurde schon benutzt oder zurückgezogen. "
                                    "Bitte frag nach einem neuen Link."), 404
    if inv["kind"] == "reset":
        return reset_access(inv)
    quiz = db().execute("SELECT * FROM quizzes WHERE id=?", (inv["quiz_id"],)).fetchone() if inv["quiz_id"] else None
    if quiz is not None and quiz["status"] != "frei" and inv["qrole"] == "mitglied":
        return render_template("message.html", title="Quiz nicht freigeschaltet",
                               text="Das Quiz zu dieser Einladung ist gerade nicht freigeschaltet. Bitte versuch es später noch einmal."), 404
    if g.user is not None and g.stage == "full":
        return invite_join(inv, quiz)
    form, errors = {}, []
    if request.method == "POST":
        form = {k: clean(request.form.get(k, ""), 80) for k in ("first", "last", "username")}
        username = form["username"].lower()
        errors += check_name(form["first"], form["last"])
        if not USER_RE.match(username):
            errors.append("Benutzername: 3 bis 32 Zeichen, nur Kleinbuchstaben, Ziffern, Punkt, Binde- oder Unterstrich.")
        elif db().execute("SELECT 1 FROM users WHERE username=?", (username,)).fetchone():
            errors.append("Dieser Benutzername ist schon vergeben.")
        pwerr = check_password(request.form.get("pw", ""), request.form.get("pw2", ""), username, form["first"], form["last"])
        if pwerr:
            errors.append(pwerr)
        if not request.form.get("ok_name") or not request.form.get("ok_privacy"):
            errors.append("Bitte beide Bestätigungen ankreuzen.")
        board = request.form.get("board")
        form["board"] = board if board in ("1", "0") else ""
        if board not in ("1", "0"):
            errors.append("Bitte wähle, ob du auf der Rangliste erscheinen möchtest.")
        if not errors:
            cur = db().execute("UPDATE invites SET uses=uses+1 WHERE id=? AND revoked=0 AND expires_at>? "
                               "AND (max_uses IS NULL OR uses<max_uses)", (inv["id"], now()))
            if cur.rowcount != 1:
                db().rollback()
                errors.append("Die Einladung wurde in der Zwischenzeit aufgebraucht.")
            else:
                uid = create_user(form["first"], form["last"], username, request.form["pw"], inv["role"], inv["grp"],
                                  inv["created_by"], board=int(board))
                if quiz is not None:
                    join_quiz(quiz["id"], uid, inv["qrole"] or "mitglied", inv["grp"], int(board), inv["created_by"])
                db().commit()
                start_session(uid, "enroll", {"weiter": f"/{quiz['slug']}/"} if quiz is not None else None)
                return redirect("/einrichten/app")
    return render_template("register.html", inv=inv, form=form, errors=errors, iquiz=quiz)


def invite_join(inv, quiz):
    """Einladung mit vorhandenem Konto annehmen: dem Quiz beitreten (Gruppe und Rolle aus der Einladung)."""
    if quiz is None:
        flash("Du hast schon ein Konto. Diese Einladung brauchst du nicht.", "ok")
        return redirect("/")
    m = membership(quiz["id"], g.user["id"])
    role = inv["qrole"] or "mitglied"
    if m and QROLE_RANK.get(m["role"], 1) >= QROLE_RANK[role] and (m["grp"] or not inv["grp"]):
        return redirect(f"/{quiz['slug']}/")
    if request.method == "POST":
        cur = db().execute("UPDATE invites SET uses=uses+1 WHERE id=? AND revoked=0 AND expires_at>? "
                           "AND (max_uses IS NULL OR uses<max_uses)", (inv["id"], now()))
        if cur.rowcount != 1:
            db().rollback()
            flash("Die Einladung wurde in der Zwischenzeit aufgebraucht.", "err")
            return redirect("/")
        join_quiz(quiz["id"], g.user["id"], role, inv["grp"], invited_by=inv["created_by"])
        db().commit()
        flash(f"Willkommen im Quiz „{quiz['title']}“!", "ok")
        return redirect(f"/{quiz['slug']}/")
    owner = quiz_owner(quiz)
    return render_template("einladung_beitreten.html", inv=inv, iquiz=quiz, owner=owner, again=m is not None,
                           qroles=QROLES, role=role)


def reset_access(inv):
    u = db().execute("SELECT * FROM users WHERE id=?", (inv["user_id"],)).fetchone()
    if not u:
        abort(404)
    error = None
    if request.method == "POST":
        error = check_password(request.form.get("pw", ""), request.form.get("pw2", ""), u["username"], u["first_name"], u["last_name"])
        if not error:
            db().execute("UPDATE users SET pw_hash=?, totp_secret=NULL, totp_last=0, mfa_email=NULL, mfa_email_at=NULL WHERE id=?", (ph.hash(request.form["pw"]), u["id"]))
            for t in ("passkeys", "recovery_codes", "sessions"):
                db().execute(f"DELETE FROM {t} WHERE user_id=?", (u["id"],))
            db().execute("UPDATE invites SET uses=uses+1, revoked=1 WHERE id=?", (inv["id"],))
            db().commit()
            start_session(u["id"], "enroll")
            return redirect("/einrichten/app")
    return render_template("reset.html", u=u, error=error)


# ------------------------------------------------------------------ Quizze, Rollen, Quiz-Kontext
# Ein Quiz hat ein Kürzel (URL /<kürzel>/…), einen Status (Entwurf → Freischaltung beantragt → freigeschaltet → archiviert),
# eine Sichtbarkeit (privat: nur mit Einladung; gelistet: in der Börse für alle Angemeldeten) und Mitglieder mit Rollen
# (Mitglied < Autor < Quiz-Admin). Die Plattform-Verwaltung hat in jedem Quiz die Rechte eines Quiz-Admins.
def is_padmin(u=None):
    u = g.user if u is None else u
    return u is not None and u["role"] == "admin"


def is_creator(u=None):
    """Quiz-Creator dürfen Quizze freischalten (anlegen darf jeder)."""
    u = g.user if u is None else u
    return u is not None and u["role"] in ("creator", "admin")


def quiz_by_slug(slug):
    return db().execute("SELECT * FROM quizzes WHERE slug=?", (slug,)).fetchone()


def pack_quiz_id(pack=""):
    row = db().execute("SELECT id FROM quizzes WHERE pack=?", (pack,)).fetchone()
    return row["id"] if row else None


def membership(quiz_id, uid):
    return db().execute("SELECT * FROM quiz_members WHERE quiz_id=? AND user_id=?", (quiz_id, uid)).fetchone()


def join_quiz(quiz_id, uid, role="mitglied", grp=None, board=None, invited_by=None):
    """Mitglied werden. Eine vorhandene Mitgliedschaft bleibt; eine höhere Rolle und eine fehlende Gruppe werden übernommen."""
    m = membership(quiz_id, uid)
    if m:
        if QROLE_RANK[role] > QROLE_RANK.get(m["role"], 1):
            db().execute("UPDATE quiz_members SET role=? WHERE quiz_id=? AND user_id=?", (role, quiz_id, uid))
        if grp and not m["grp"]:
            db().execute("UPDATE quiz_members SET grp=? WHERE quiz_id=? AND user_id=?", (grp, quiz_id, uid))
        return False
    db().execute("INSERT INTO quiz_members(quiz_id,user_id,role,grp,board,board_at,joined_at,invited_by) VALUES(?,?,?,?,?,?,?,?)",
                 (quiz_id, uid, role, grp, board, now() if board is not None else None, now(), invited_by))
    return True


def qrole():
    """Rolle im aktuellen Quiz (None = kein Zugang)."""
    if g.user is None or g.get("quiz") is None:
        return None
    if is_padmin():
        return "admin"
    m = g.get("member")
    if g.quiz["status"] == "beantragt" and is_creator() and (not m or m["role"] == "mitglied"):
        return "autor"                                   # Quiz-Creator sehen sich beantragte Quizze vor der Freischaltung an
    return m["role"] if m else None


def qcan(role):
    r = qrole()
    return r is not None and QROLE_RANK[r] >= QROLE_RANK[role]


def qurl(path="", quiz=None):
    q = quiz if quiz is not None else g.quiz
    return f"/{q['slug']}/{path.lstrip('/')}"


def quiz_topics(quiz=None):
    q = quiz if quiz is not None else g.quiz
    if q["pack"] == "san":
        return TOPICS
    return [{"id": r["tid"], "name": r["name"]} for r in
            db().execute("SELECT tid, name FROM quiz_topics WHERE quiz_id=? ORDER BY sort, rowid", (q["id"],))]


def topic_names(quiz=None):
    return {t["id"]: t["name"] for t in quiz_topics(quiz)}


def lit_label(quiz=None):
    q = quiz if quiz is not None else g.quiz
    return q["lit_name"] or "Fachliteratur"


def deny(text, title="Kein Zugang"):
    if is_api_path(request.path):
        return jsonify(error=text), 403
    return render_template("message.html", title=title, text=text), 403


qz = Blueprint("qz", __name__, url_prefix="/<qslug>")


@qz.url_value_preprocessor
def _quiz_slug(_endpoint, values):
    g.qslug = (values or {}).pop("qslug", "").lower()


@qz.before_request
def _quiz_load():
    q = quiz_by_slug(g.qslug) if g.qslug not in RESERVED else None
    if not q:
        abort(404)
    g.quiz = q
    g.member = membership(q["id"], g.user["id"]) if g.user is not None and g.stage == "full" else None


def quiz_gate(role="mitglied", join=False, board_free=False):
    """Zugang zu einer Seite im Quiz: angemeldet, Mitglied mit mindestens dieser Rolle; Entwürfe sehen nur Autoren und Admins.
    join=True: Nicht-Mitglieder sehen bei gelisteten Quizzen die Seite zum Beitreten."""
    def deco(fn):
        @wraps(fn)
        def inner(*a, **kw):
            q, r = g.quiz, qrole()
            if r is None:
                if join and q["status"] == "frei" and q["visibility"] == "gelistet":
                    return render_template("quiz_beitreten.html", owner=quiz_owner(q))
                return deny("Dieses Quiz ist nur mit Einladung zugänglich. Frag die Quiz-Verwaltung nach einem Einladungslink.")
            if QROLE_RANK[r] < QROLE_RANK[role]:
                return deny("Für diese Seite fehlen dir im Quiz die Rechte.")
            if q["status"] != "frei" and QROLE_RANK[r] < QROLE_RANK["autor"]:
                return deny("Dieses Quiz ist gerade nicht freigeschaltet.")
            if (not board_free and q["board_on"] and q["status"] == "frei" and g.member is not None and g.member["board"] is None
                    and request.method == "GET" and not is_api_path(request.path)):
                return redirect(qurl("rangliste/frage") + "?weiter=" + quote(request.full_path.rstrip("?"), safe="/"))
            return fn(*a, **kw)
        return need("full")(inner)
    return deco


def quiz_owner(q):
    return db().execute("SELECT first_name, last_name FROM users WHERE id=?", (q["owner_id"],)).fetchone() if q["owner_id"] else None


# ------------------------------------------------------------------ Quiz und Lernstand
@qz.get("/")
@quiz_gate(join=True)
def quiz():
    counts = {}
    for q in bank():
        counts[q["t"]] = counts.get(q["t"], 0) + 1
    return render_template("quiz.html", topics=quiz_topics(), tcounts=counts,
                           has_prio=any(q.get("p") for q in bank()))


@qz.post("/beitreten")
@need("full")
def quiz_join():
    q = g.quiz
    if q["status"] != "frei" or q["visibility"] != "gelistet":
        return deny("Diesem Quiz kann man nur mit Einladung beitreten.")
    join_quiz(q["id"], g.user["id"])
    db().commit()
    flash(f"Willkommen im Quiz „{q['title']}“!", "ok")
    return redirect(qurl(""))


@qz.post("/verlassen")
@quiz_gate(board_free=True)
def quiz_leave():
    q, m = g.quiz, g.member
    if m is None:
        return redirect("/")
    if m["role"] == "admin" and db().execute("SELECT COUNT(*) FROM quiz_members WHERE quiz_id=? AND role='admin'",
                                             (q["id"],)).fetchone()[0] <= 1:
        flash("Du bist der einzige Quiz-Admin. Ernenne zuerst jemand anderen oder lösche das Quiz.", "err")
        return redirect(qurl("verwaltung"))
    db().execute("DELETE FROM quiz_members WHERE quiz_id=? AND user_id=?", (q["id"], g.user["id"]))
    db().commit()
    flash(f"Du hast das Quiz „{q['title']}“ verlassen. Dein Lernstand bleibt gespeichert, falls du wiederkommst.", "ok")
    return redirect("/")


@qz.get("/app/quiz.js")
@quiz_gate()
def quiz_js():
    cfg = {"base": qurl("").rstrip("/"), "lit": lit_label(), "litOn": bool(literature()["list"])}
    parts = sorted([(_QM.start(1), _QM.end(1), json.dumps(bank(), ensure_ascii=False, separators=(",", ":"))),
                    (_TM.start(1), _TM.end(1), json.dumps(quiz_topics(), ensure_ascii=False, separators=(",", ":"))),
                    (_QZM.start(1), _QZM.end(1), json.dumps(cfg, ensure_ascii=False, separators=(",", ":")))], reverse=True)
    src = QUIZ_SRC
    for a, b, txt in parts:                      # von hinten ersetzen, damit die Positionen stimmen
        src = src[:a] + txt + src[b:]
    resp = make_response(src)
    resp.headers["Content-Type"] = "application/javascript; charset=utf-8"
    return resp


@qz.get("/api/progress")
@quiz_gate()
def api_progress():
    uid, qid = g.user["id"], g.quiz["id"]
    stats = {r["qid"]: r["result"] for r in
             db().execute("SELECT qid,result FROM progress WHERE user_id=? AND quiz_id=?", (uid, qid))}
    row = db().execute("SELECT data FROM quizstate WHERE user_id=? AND quiz_id=?", (uid, qid)).fetchone()
    return jsonify(stats=stats, state=json.loads(row["data"]) if row else None)


QID_RE = re.compile(r"^[a-z]{1,3}\d{2,6}$")


@qz.post("/api/answer")
@quiz_gate()
def api_answer():
    b = request.get_json(silent=True) or {}
    qid, res = b.get("id"), b.get("result")
    if not (isinstance(qid, str) and QID_RE.match(qid)) or res not in (0, 1):
        return jsonify(error="Ungültig"), 400
    db().execute("INSERT INTO progress(user_id,quiz_id,qid,result,updated_at) VALUES(?,?,?,?,?) "
                 "ON CONFLICT(user_id,quiz_id,qid) DO UPDATE SET result=excluded.result, updated_at=excluded.updated_at",
                 (g.user["id"], g.quiz["id"], qid, res, now()))
    db().execute("UPDATE users SET answered=answered+1 WHERE id=?", (g.user["id"],))
    db().execute("UPDATE quiz_members SET answered=answered+1 WHERE quiz_id=? AND user_id=?", (g.quiz["id"], g.user["id"]))
    db().commit()
    return jsonify(ok=True)


@qz.post("/api/import")
@quiz_gate()
def api_import():
    b = request.get_json(silent=True) or {}
    stats = b.get("stats") if isinstance(b.get("stats"), dict) else {}
    rows = [(g.user["id"], g.quiz["id"], k, v, now()) for k, v in list(stats.items())[:500]
            if QID_RE.match(str(k)) and v in (0, 1)]
    db().executemany("INSERT OR IGNORE INTO progress(user_id,quiz_id,qid,result,updated_at) VALUES(?,?,?,?,?)", rows)
    db().commit()
    return jsonify(ok=True, imported=len(rows))


@qz.post("/api/state")
@quiz_gate()
def api_state():
    raw = request.get_data(as_text=True)
    if len(raw) > 100_000:
        return jsonify(error="Zu groß"), 413
    try:
        json.loads(raw)
    except json.JSONDecodeError:
        return jsonify(error="Ungültig"), 400
    db().execute("INSERT INTO quizstate(user_id,quiz_id,data,updated_at) VALUES(?,?,?,?) ON CONFLICT(user_id,quiz_id) "
                 "DO UPDATE SET data=excluded.data, updated_at=excluded.updated_at", (g.user["id"], g.quiz["id"], raw, now()))
    db().commit()
    return jsonify(ok=True)


@qz.post("/api/reset")
@quiz_gate()
def api_reset():
    db().execute("DELETE FROM progress WHERE user_id=? AND quiz_id=?", (g.user["id"], g.quiz["id"]))
    db().commit()
    return jsonify(ok=True)


# ------------------------------------------------------------------ Fachliteratur
# Optionale Lernabschnitte können als Markdown-Dateien in private/kompass/ liegen (Kopf mit titel,
# kapitel, nummer, seiten, quiz, kurz). Andere Quizze: Abschnitte, Quellen und Bilder in der Datenbank (lit_*).
# Beide nutzen denselben kleinen Markdown-Ausschnitt; alles wird vor dem Umwandeln maskiert.
KOMPASS_DIR = os.path.join(BASE, "private", "kompass")
KOMPASS_BOOK = ""
KAPITEL = [  # Schlüssel, Name, Registerbeschriftung, Untertitel
    ("GRUNDLAGEN", "Grundlagen", "G", "Rolle, Aufgaben und Körper"),
    ("SL", "Sicherheit und Lage", "S+L", "Eigenschutz, Überblick, Nachforderung"),
    ("MIN1", "Die 1. Minute", "1. min", "Erster Kontakt, Bewusstsein, kritische Blutung"),
    ("FUNK", "Rückmeldung und Kommunikation", "Funk", "Rückmeldung, Funk, Übergabe"),
    ("A", "A · Atemweg", "A", "Airway"),
    ("B", "B · Belüftung", "B", "Breathing"),
    ("C", "C · Kreislauf", "C", "Circulation"),
    ("D", "D · Neurologie", "D", "Disability"),
    ("E", "E · Exposure und Environment", "E", "Verletzungen, Hitze und Kälte"),
    ("M", "Modulthemen", "M", "Hygiene, Recht, Rettung und Transport, Psyche"),
    ("ZM", "Zusatzmodule", "ZM", "Beckenschlinge, Atemwegshilfen, Blutzuckermessung"),
    ("ANHANG", "Anhang", "Anh.", "Nachschlagen"),
]
KAPITEL_BY = {k[0]: {"key": k[0], "name": k[1], "tab": k[2], "sub": k[3], "css": k[0].lower()} for k in KAPITEL}
BOX_LABEL = {"merke": "Merke", "achtung": "Achtung", "praxis": "Praxistipp", "info": "Hintergrund"}
_kompass_cache = {"sig": None, "data": None}
_lit_cache = {}


def _k_inline(s):
    s = str(Markup.escape(s))
    s = re.sub(r"\{([^{}\n]{1,60})\}", r'<span class="ref">\1</span>', s)
    s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
    s = re.sub(r"(?<![\w*])\*(?=\S)(.+?)(?<=\S)\*(?![\w*])", r"<em>\1</em>", s)
    return s


def _k_plain(s):
    s = re.sub(r"\{[^{}\n]{1,60}\}", "", s)
    return re.sub(r"\s+", " ", s.replace("**", "").replace("*", "")).strip()


def _k_slug(s):
    s = _k_plain(s).lower()
    for a, b in (("ä", "ae"), ("ö", "oe"), ("ü", "ue"), ("ß", "ss")):
        s = s.replace(a, b)
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")[:60] or "abschnitt"


_K_ITEM = re.compile(r"^(\s*)([-*]|\d+[.)])\s+(.*)$")


def _k_list(block):
    items = []
    for ln in block:
        m = _K_ITEM.match(ln)
        if m:
            items.append([len(m.group(1).expandtabs(2)) // 2, m.group(2)[0].isdigit(), m.group(3)])
        elif items:
            items[-1][2] += " " + ln.strip()
    out, stack = [], []
    for ind, ordered, txt in items:
        while stack and stack[-1][0] > ind:
            out.append("</li></%s>" % stack.pop()[1])
        if stack and stack[-1][0] == ind:
            out.append("</li>")
        else:
            tag = "ol" if ordered else "ul"
            out.append("<%s>" % tag)
            stack.append((ind, tag))
        out.append("<li>" + _k_inline(txt))
    while stack:
        out.append("</li></%s>" % stack.pop()[1])
    return "".join(out)


def _k_table(rows):
    cells = [[c.strip() for c in r.strip().strip("|").split("|")] for r in rows]
    sep = [i for i, r in enumerate(cells) if r and all(re.fullmatch(r":?-{2,}:?", c) for c in r)]
    head, body = (cells[0], [r for i, r in enumerate(cells) if i not in sep and i != 0]) if sep else ([], cells)
    h = '<div class="tabwrap"><table>'
    if head:
        h += "<thead><tr>" + "".join("<th>%s</th>" % _k_inline(c) for c in head) + "</tr></thead>"
    h += "<tbody>" + "".join("<tr>" + "".join("<td>%s</td>" % _k_inline(c) for c in r) + "</tr>" for r in body)
    return h + "</tbody></table></div>"


_K_IMG = re.compile(r"^!\[(.*?)\]\(bild:([a-z0-9-]+\.(?:webp|jpg|png))\)$")
_k_img_cache = {}


def _k_img_info(name):
    """(Breite, Höhe, mtime) eines Kompass-Bilds (San-Paket) oder None."""
    path = os.path.join(KOMPASS_DIR, "bilder", name)
    try:
        st = os.stat(path)
    except OSError:
        return None
    key = (path, st.st_mtime_ns)
    if key not in _k_img_cache:
        try:
            from PIL import Image
            with Image.open(path) as im:
                _k_img_cache[key] = (im.width, im.height, int(st.st_mtime))
        except Exception:
            _k_img_cache[key] = (0, 0, int(st.st_mtime))
    return _k_img_cache[key]


def _pack_img(name):
    """Bild des San-Pakets: (Adresse, Breite, Höhe) oder None."""
    info = _k_img_info(name)
    if not info:
        return None
    w, h, mt = info
    return "/san/literatur/bild/%s?v=%d" % (name, mt), w, h


def _k_figure(caption, name, img):
    info = img(name) if img else None
    if not info:
        app.logger.warning("Bild fehlt: %s", name)
        return ""
    src, w, h = info
    size = ' width="%d" height="%d"' % (w, h) if w and h else ""
    alt = Markup.escape(_k_plain(caption))
    cap = '<figcaption>%s</figcaption>' % _k_inline(caption) if caption.strip() else ""
    return ('<figure class="kbild"><a href="%s" class="kzoom" aria-label="Bild groß anzeigen: %s"><img src="%s" alt="%s"%s '
            'loading="lazy" decoding="async"></a>%s</figure>' % (src, alt, src, alt, size, cap))


def _k_blocks(lines, toc=None, ids=None, img=None):
    out, para, i = [], [], 0
    ids = ids if ids is not None else set()

    def flush():
        if para:
            out.append("<p>" + _k_inline(" ".join(para)) + "</p>")
            para.clear()
    while i < len(lines):
        ln = lines[i]
        st = ln.strip()
        if not st:
            flush()
            i += 1
            continue
        m = re.match(r"^(#{2,4})\s+(.+)$", st)
        if m:
            flush()
            level = min(len(m.group(1)), 3)
            hid = base = _k_slug(m.group(2))
            n = 2
            while hid in ids:
                hid, n = "%s-%d" % (base, n), n + 1
            ids.add(hid)
            out.append('<h%d id="%s">%s</h%d>' % (level, hid, _k_inline(m.group(2)), level))
            if toc is not None and level == 2:
                toc.append((hid, _k_plain(m.group(2))))
            i += 1
            continue
        if st.startswith(">"):
            flush()
            block = []
            while i < len(lines) and lines[i].strip().startswith(">"):
                block.append(re.sub(r"^\s*>\s?", "", lines[i]))
                i += 1
            kind = "info"
            m = re.match(r"^\[!(\w+)\]\s*(.*)$", block[0].strip())
            if m:
                kind = m.group(1).lower() if m.group(1).lower() in BOX_LABEL else "info"
                block[0] = m.group(2)
            out.append('<aside class="box %s"><p class="boxt">%s</p>%s</aside>'
                       % (kind, BOX_LABEL[kind], _k_blocks(block, None, ids, img)))
            continue
        if st.startswith("|"):
            flush()
            rows = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                rows.append(lines[i])
                i += 1
            out.append(_k_table(rows))
            continue
        m = _K_IMG.match(st)
        if m:
            flush()
            out.append(_k_figure(m.group(1), m.group(2), img))
            i += 1
            continue
        if _K_ITEM.match(ln):
            flush()
            block = []
            while i < len(lines) and (_K_ITEM.match(lines[i]) or (lines[i][:1] == " " and lines[i].strip()
                                                                  and not lines[i].strip().startswith(("|", ">")))):
                block.append(lines[i])
                i += 1
            out.append(_k_list(block))
            continue
        para.append(st)
        i += 1
    flush()
    return "".join(out)


def _k_first_page(s):
    m = re.search(r"\d+", s or "")
    return int(m.group()) if m else 9999


def _k_plaintext(text):
    plain = re.sub(r"!\[(.*?)\]\(bild:[^)]*\)", r"\1", text)
    return _k_plain(re.sub(r"(?m)^\s*(#+|>|\||[-*]\s|\d+[.)]\s|\[!\w+\])", " ", plain)).replace("|", " ")


def _k_parse(path, slug):
    with open(path, encoding="utf-8") as f:
        text = f.read().replace("\r\n", "\n")
    meta = {}
    m = re.match(r"^---\n(.*?)\n---\n?", text, re.S)
    if m:
        for ln in m.group(1).split("\n"):
            k, sep, v = ln.partition(":")
            if sep:
                meta[k.strip().lower()] = v.strip()
        text = text[m.end():]
    kap = meta.get("kapitel", "").upper()
    if kap not in KAPITEL_BY:
        kap = "ANHANG"
    toc = []
    html = _k_blocks(text.split("\n"), toc, img=_pack_img)
    quiz_t = [t.strip() for t in meta.get("quiz", "").split(",") if t.strip() in TOPIC_NAMES]
    titel = meta.get("titel") or slug
    plain = _k_plaintext(text)
    return {"slug": slug, "titel": titel, "kapitel": kap, "nummer": meta.get("nummer", ""), "seiten": meta.get("seiten", ""),
            "kurz": meta.get("kurz", ""), "quiz": quiz_t, "teil": meta.get("teil", "") in ("anfang", "mitte", "fortsetzung"),
            "html": Markup(html), "toc": toc, "page": _k_first_page(meta.get("seiten")), "source": None,
            "text": plain, "suche": (titel + " " + meta.get("nummer", "") + " " + meta.get("kurz", "") + " " + plain).casefold()}


def kompass():
    """San-Paket: alle Abschnitte, sortiert nach Kapitel und Buchseite. Neu eingelesen, sobald sich eine Datei ändert."""
    try:
        files = sorted((e.name, e.stat().st_mtime_ns, e.stat().st_size) for e in os.scandir(KOMPASS_DIR)
                       if e.is_file() and e.name.endswith(".md") and re.fullmatch(r"[a-z0-9-]+\.md", e.name))
    except FileNotFoundError:
        files = []
    try:
        imgs = sorted((e.name, e.stat().st_mtime_ns) for e in os.scandir(os.path.join(KOMPASS_DIR, "bilder")) if e.is_file())
    except FileNotFoundError:
        imgs = []
    sig = (KOMPASS_DIR, tuple(files), tuple(imgs))
    if _kompass_cache["sig"] != sig:
        order = {k[0]: n for n, k in enumerate(KAPITEL)}
        secs = []
        for name, _, _ in files:
            try:
                secs.append(_k_parse(os.path.join(KOMPASS_DIR, name), name[:-3]))
            except (OSError, UnicodeDecodeError) as e:
                app.logger.warning("Kompass-Datei %s nicht lesbar: %s", name, e)
        secs.sort(key=lambda s: (order[s["kapitel"]], s["page"], s["slug"]))
        _kompass_cache.update(sig=sig, data={"list": secs, "by": {s["slug"]: s for s in secs}})
    return _kompass_cache["data"]


def cite(src):
    """Quellenangabe: Autor/Hrsg.: Titel. Auflage. Verlag, Jahr. ISBN."""
    if not src:
        return ""
    parts = []
    if src.get("authors"):
        parts.append(src["authors"].rstrip(":") + ":")
    parts.append(src["title"].rstrip(".") + ".")
    for k in ("edition",):
        if src.get(k):
            parts.append(src[k].rstrip(".") + ".")
    pub = ", ".join(x for x in (src.get("publisher"), src.get("year")) if x)
    if pub:
        parts.append(pub + ".")
    if src.get("isbn"):
        parts.append("ISBN " + src["isbn"] + ".")
    return " ".join(parts)


def _chap_tab(name):
    m = re.match(r"^\s*(?:Kap(?:itel)?\.?\s*)?([0-9]{1,3}|[A-Z]{1,3})(?:[.:)]|\s|$)", name)
    return m.group(1) if m else name.strip()[:1].upper()


def literature(quiz=None):
    """Lernstoff eines Quiz: Abschnitte (list, by), Kapitel in Reihenfolge, Quellen. Zwischengespeichert bis zur nächsten Änderung."""
    q = quiz if quiz is not None else g.quiz
    if q["pack"] == "san":
        k = kompass()
        return {"list": k["list"], "by": k["by"], "chapters": [KAPITEL_BY[c[0]] for c in KAPITEL], "chap_by": KAPITEL_BY,
                "sources": [], "pack": True, "pages": "S."}
    key = (q["id"], q["slug"], q["lit_rev"])
    if key in _lit_cache:
        return _lit_cache[key]
    srcs = {}
    for r in db().execute("SELECT * FROM lit_sources WHERE quiz_id=? ORDER BY sort, id", (q["id"],)):
        d = dict(r)
        d["cite"] = cite(d)
        srcs[r["id"]] = d
    imgs = {r["name"]: r for r in db().execute("SELECT name, w, h, created_at FROM lit_images WHERE quiz_id=?", (q["id"],))}

    def img(name):
        r = imgs.get(name)
        return ("/%s/literatur/bild/%s?v=%d" % (q["slug"], name, r["created_at"]), r["w"], r["h"]) if r else None
    chapters, chap_by, secs = [], {}, []
    for r in db().execute("SELECT * FROM lit_sections WHERE quiz_id=? ORDER BY sort, id", (q["id"],)):
        ch = (r["chapter"] or "").strip() or "Allgemein"
        ck = _k_slug(ch)
        if ck not in chap_by:
            chap_by[ck] = {"key": ck, "name": ch, "tab": _chap_tab(ch), "sub": "", "css": "c%d" % (len(chapters) % 8)}
            chapters.append(chap_by[ck])
        body = (r["body"] or "").replace("\r\n", "\n")
        toc = []
        html = _k_blocks(body.split("\n"), toc, img=img)
        plain = _k_plaintext(body)
        secs.append({"slug": r["slug"], "id": r["id"], "titel": r["title"], "kapitel": ck, "nummer": r["number"] or "",
                     "seiten": r["pages"] or "", "kurz": r["short"] or "", "teil": False, "sort": r["sort"],
                     "quiz": [t for t in (r["topics"] or "").split(",") if t], "html": Markup(html), "toc": toc,
                     "page": _k_first_page(r["pages"]), "text": plain, "source": srcs.get(r["source_id"]),
                     "suche": (r["title"] + " " + (r["number"] or "") + " " + (r["short"] or "") + " " + plain).casefold()})
    order = {c["key"]: n for n, c in enumerate(chapters)}
    secs.sort(key=lambda s: (order[s["kapitel"]], s["sort"], s["id"]))
    data = {"list": secs, "by": {s["slug"]: s for s in secs}, "chapters": chapters, "chap_by": chap_by,
            "sources": list(srcs.values()), "pack": False, "pages": "S."}
    for k in [k for k in _lit_cache if k[0] == q["id"]]:
        _lit_cache.pop(k, None)
    _lit_cache[key] = data
    return data


def _k_snippet(text, words):
    low = text.casefold()
    pos = min((p for p in (low.find(w) for w in words) if p >= 0), default=0)
    a = max(0, pos - 70)
    a = text.rfind(" ", 0, a) + 1 if a else 0
    piece = text[a:a + 220]
    if a + 220 < len(text):
        piece = piece[:piece.rfind(" ")] + " …"
    src = ("… " if a else "") + piece
    pat = re.compile("|".join(re.escape(w) for w in sorted(set(words), key=len, reverse=True)), re.I) if words else None
    out, last = [], 0
    for m in (pat.finditer(src) if pat else ()):
        out += [str(Markup.escape(src[last:m.start()])), "<mark>%s</mark>" % Markup.escape(m.group())]
        last = m.end()
    h = "".join(out) + str(Markup.escape(src[last:]))
    return Markup(h)


def lit_mark_seen():
    """Lernstoff gesehen: der einmalige Hinweis „Neu: Lern-Kompass“ erscheint danach nicht mehr."""
    if g.member is not None and not g.member["lit_seen"]:
        db().execute("UPDATE quiz_members SET lit_seen=? WHERE quiz_id=? AND user_id=?", (now(), g.quiz["id"], g.user["id"]))
        db().execute("UPDATE users SET kompass_seen=COALESCE(kompass_seen, ?) WHERE id=?", (now(), g.user["id"]))
        db().commit()


@qz.post("/api/literatur-gesehen")
@quiz_gate()
def api_lit_seen():
    lit_mark_seen()
    return jsonify(ok=True)


@qz.get("/literatur")
@quiz_gate()
def lit_index():
    lit_mark_seen()
    k = literature()
    tn = topic_names()
    q = (request.args.get("q") or "").strip()[:80]
    thema = request.args.get("thema", "")
    thema = thema if thema in tn else ""
    results = None
    if q:
        words = [w for w in q.casefold().split() if len(w) >= 2][:6]
        results = []
        for s in k["list"]:
            if words and all(w in s["suche"] for w in words):
                score = sum(3 for w in words if w in s["titel"].casefold()) + sum(1 for w in words if w in s["kurz"].casefold())
                results.append((score, s))
        results.sort(key=lambda x: -x[0])
        results = [{"s": s, "snip": _k_snippet(s["text"], words)} for _, s in results[:40]]
    secs = [s for s in k["list"] if not thema or thema in s["quiz"]]
    groups = []
    for c in k["chapters"]:
        items = [s for s in secs if s["kapitel"] == c["key"]]
        if items:
            groups.append({"kap": c, "secs": items})
    first = [s["page"] for s in k["list"] if s["page"] < 9999]
    last = [int(re.findall(r"\d+", s["seiten"])[-1]) for s in k["list"] if re.search(r"\d", s["seiten"])]
    return render_template("kompass.html", groups=groups, q=q, results=results, thema=thema, total=len(k["list"]),
                           topic_names=tn, lit=k, kap_by=k["chap_by"],
                           span=(min(first), max(last)) if k["pack"] and first and last else None)


@qz.get("/literatur/bild/<name>")
@quiz_gate(board_free=True)
def lit_bild(name):
    if not re.fullmatch(r"[a-z0-9-]+\.(webp|jpg|png)", name):
        abort(404)
    if g.quiz["pack"] == "san":
        return send_from_directory(os.path.join(KOMPASS_DIR, "bilder"), name, max_age=0)
    row = db().execute("SELECT data FROM lit_images WHERE quiz_id=? AND name=?", (g.quiz["id"], name)).fetchone()
    if not row:
        abort(404)
    resp = make_response(bytes(row["data"]))
    resp.headers["Content-Type"] = "image/webp" if name.endswith(".webp") else "image/png" if name.endswith(".png") else "image/jpeg"
    return resp


@qz.get("/literatur/<slug>")
@quiz_gate()
def lit_page(slug):
    lit_mark_seen()
    k = literature()
    s = k["by"].get(slug)
    if not s:
        abort(404)
    lst = k["list"]
    i = lst.index(s)
    tn = topic_names()
    nfragen = sum(1 for q in bank() if q.get("k") == slug)
    return render_template("kompass_seite.html", s=s, kap=k["chap_by"][s["kapitel"]], lit=k, topic_names=tn,
                           themen=[t for t in s["quiz"] if t in tn], nfragen=nfragen,
                           prev=lst[i - 1] if i > 0 else None, next=lst[i + 1] if i + 1 < len(lst) else None,
                           siblings=[x for x in lst if x["kapitel"] == s["kapitel"]])


# ------------------------------------------------------------------ Fachliteratur bearbeiten (eigene Quizze, Autoren)
LIT_IMG_MAX_PX = 1600
LIT_MAX_SECTIONS = 400
LIT_MAX_IMAGES = 300


def lit_changed():
    """Nach jeder Änderung: Zähler hoch, damit literature() neu einliest."""
    db().execute("UPDATE quizzes SET lit_rev=lit_rev+1 WHERE id=?", (g.quiz["id"],))


def lit_guard():
    if g.quiz["pack"]:
        return deny("Die Fachliteratur dieses Quiz kommt aus dem Quiz-Paket und wird dort gepflegt.")
    return None


def read_section_form(f, tn, srcs):
    d = {"title": clean(f.get("title"), 140), "chapter": clean(f.get("chapter"), 80), "number": clean(f.get("number"), 20),
         "pages": clean(f.get("pages"), 30), "short": clean(f.get("short"), 300), "body": (f.get("body") or "").replace("\r\n", "\n")[:40000],
         "topics": [t for t in f.getlist("topics") if t in tn], "source_id": f.get("source_id", type=int),
         "sort": f.get("sort", type=int) or 0}
    if d["source_id"] not in srcs:
        d["source_id"] = None
    errors = []
    if len(d["title"]) < 2:
        errors.append("Bitte einen Titel angeben.")
    if len(d["body"].strip()) < 10:
        errors.append("Der Text ist zu kurz.")
    return d, errors


@qz.get("/verwaltung/literatur")
@quiz_gate("autor", board_free=True)
def lit_admin():
    if lit_guard():
        return lit_guard()
    k = literature()
    imgs = db().execute("SELECT name, w, h, length(data) AS size, created_at FROM lit_images WHERE quiz_id=? ORDER BY name",
                        (g.quiz["id"],)).fetchall()
    used = {}
    for s_ in k["list"]:
        for name in re.findall(r"\(bild:([a-z0-9-]+\.(?:webp|jpg|png))\)", db().execute(
                "SELECT body FROM lit_sections WHERE id=?", (s_["id"],)).fetchone()["body"] or ""):
            used.setdefault(name, []).append(s_["titel"])
    nq = {}
    for q in bank(with_hidden=True):
        if q.get("k"):
            nq[q["k"]] = nq.get(q["k"], 0) + 1
    groups = [{"kap": c, "secs": [s_ for s_ in k["list"] if s_["kapitel"] == c["key"]]} for c in k["chapters"]]
    return render_template("lit_admin.html", lit=k, groups=groups, imgs=imgs, used=used, nq=nq,
                           srcs=db().execute("SELECT * FROM lit_sources WHERE quiz_id=? ORDER BY sort, id", (g.quiz["id"],)).fetchall())


def _section_page(mode, row=None, form=None, errors=()):
    k = literature()
    chapters = [c["name"] for c in k["chapters"]]
    srcs = db().execute("SELECT * FROM lit_sources WHERE quiz_id=? ORDER BY sort, id", (g.quiz["id"],)).fetchall()
    imgs = [r["name"] for r in db().execute("SELECT name FROM lit_images WHERE quiz_id=? ORDER BY name", (g.quiz["id"],))]
    preview = None
    if form and form.get("body"):
        preview = Markup(_k_blocks(form["body"].split("\n"), [], img=lambda n: (
            "/%s/literatur/bild/%s" % (g.quiz["slug"], n), 0, 0) if n in imgs else None))
    return render_template("lit_section.html", mode=mode, row=row, form=form, errors=errors, chapters=chapters, srcs=srcs,
                           imgs=imgs, topics=quiz_topics(), preview=preview)


@qz.route("/verwaltung/literatur/neu", methods=["GET", "POST"])
@quiz_gate("autor", board_free=True)
def lit_new():
    if lit_guard():
        return lit_guard()
    tn = topic_names()
    srcs = {r["id"] for r in db().execute("SELECT id FROM lit_sources WHERE quiz_id=?", (g.quiz["id"],))}
    form = {"title": "", "chapter": request.args.get("kapitel", ""), "number": "", "pages": "", "short": "", "body": "",
            "topics": [], "source_id": None, "sort": 0}
    errors = []
    if request.method == "POST":
        form, errors = read_section_form(request.form, tn, srcs)
        if db().execute("SELECT COUNT(*) FROM lit_sections WHERE quiz_id=?", (g.quiz["id"],)).fetchone()[0] >= LIT_MAX_SECTIONS:
            errors.append(f"Höchstens {LIT_MAX_SECTIONS} Abschnitte pro Quiz.")
        if not errors and request.form.get("aktion") != "vorschau":
            base = _k_slug(form["title"])[:60].strip("-") or "abschnitt"
            slug, n = base, 2
            while db().execute("SELECT 1 FROM lit_sections WHERE quiz_id=? AND slug=?", (g.quiz["id"], slug)).fetchone():
                slug, n = f"{base}-{n}", n + 1
            if not form["sort"]:
                form["sort"] = db().execute("SELECT IFNULL(MAX(sort),0)+10 FROM lit_sections WHERE quiz_id=?", (g.quiz["id"],)).fetchone()[0]
            db().execute("INSERT INTO lit_sections(quiz_id,slug,chapter,number,title,pages,source_id,topics,short,body,sort,updated_at,"
                         "updated_by) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         (g.quiz["id"], slug, form["chapter"] or None, form["number"] or None, form["title"], form["pages"] or None,
                          form["source_id"], ",".join(form["topics"]) or None, form["short"] or None, form["body"], form["sort"],
                          now(), g.user["id"]))
            lit_changed()
            db().commit()
            flash("Abschnitt gespeichert.", "ok")
            return redirect(qurl(f"literatur/{slug}"))
    return _section_page("neu", form=form, errors=errors)


@qz.route("/verwaltung/literatur/abschnitt/<slug>", methods=["GET", "POST"])
@quiz_gate("autor", board_free=True)
def lit_edit(slug):
    if lit_guard():
        return lit_guard()
    row = db().execute("SELECT * FROM lit_sections WHERE quiz_id=? AND slug=?", (g.quiz["id"], slug)).fetchone()
    if not row:
        abort(404)
    tn = topic_names()
    srcs = {r["id"] for r in db().execute("SELECT id FROM lit_sources WHERE quiz_id=?", (g.quiz["id"],))}
    form = {"title": row["title"], "chapter": row["chapter"] or "", "number": row["number"] or "", "pages": row["pages"] or "",
            "short": row["short"] or "", "body": row["body"], "topics": [t for t in (row["topics"] or "").split(",") if t],
            "source_id": row["source_id"], "sort": row["sort"]}
    errors = []
    if request.method == "POST":
        if request.form.get("aktion") == "loeschen":
            n = db().execute("SELECT COUNT(*) FROM questions WHERE quiz_id=? AND k=?", (g.quiz["id"], slug)).fetchone()[0]
            db().execute("UPDATE questions SET k=NULL WHERE quiz_id=? AND k=?", (g.quiz["id"], slug))
            db().execute("DELETE FROM lit_sections WHERE id=?", (row["id"],))
            lit_changed()
            db().commit()
            flash("Abschnitt gelöscht." + (f" {n} {'Frage verweist' if n == 1 else 'Fragen verweisen'} jetzt auf keinen Abschnitt mehr."
                                           if n else ""), "ok")
            return redirect(qurl("verwaltung/literatur"))
        form, errors = read_section_form(request.form, tn, srcs)
        if not errors and request.form.get("aktion") != "vorschau":
            db().execute("UPDATE lit_sections SET chapter=?, number=?, title=?, pages=?, source_id=?, topics=?, short=?, body=?, sort=?, "
                         "updated_at=?, updated_by=? WHERE id=?",
                         (form["chapter"] or None, form["number"] or None, form["title"], form["pages"] or None, form["source_id"],
                          ",".join(form["topics"]) or None, form["short"] or None, form["body"], form["sort"], now(), g.user["id"],
                          row["id"]))
            lit_changed()
            db().commit()
            flash("Abschnitt gespeichert.", "ok")
            return redirect(qurl(f"literatur/{slug}"))
    return _section_page("bearbeiten", row=row, form=form, errors=errors)


@qz.post("/verwaltung/literatur/quelle")
@quiz_gate("autor", board_free=True)
def lit_source():
    if lit_guard():
        return lit_guard()
    f = request.form
    back = redirect(qurl("verwaltung/literatur") + "#quellen")
    sid = f.get("id", type=int)
    if f.get("aktion") == "loeschen" and sid:
        db().execute("UPDATE lit_sections SET source_id=NULL WHERE quiz_id=? AND source_id=?", (g.quiz["id"], sid))
        db().execute("DELETE FROM lit_sources WHERE quiz_id=? AND id=?", (g.quiz["id"], sid))
        lit_changed()
        db().commit()
        flash("Quelle gelöscht.", "ok")
        return back
    d = {k: clean(f.get(k), n) or None for k, n in (("title", 200), ("authors", 200), ("edition", 60), ("publisher", 120),
                                                    ("year", 10), ("isbn", 20), ("note", 200))}
    url = (f.get("url") or "").strip()[:300]
    d["url"] = url if re.match(r"^https?://[^\s<>\"']+$", url) else None
    if url and not d["url"]:
        flash("Der Link muss mit http:// oder https:// beginnen.", "err")
        return back
    if not d["title"]:
        flash("Eine Quelle braucht mindestens einen Titel.", "err")
        return back
    if sid:
        db().execute("UPDATE lit_sources SET title=?, authors=?, edition=?, publisher=?, year=?, isbn=?, url=?, note=? "
                     "WHERE quiz_id=? AND id=?", (d["title"], d["authors"], d["edition"], d["publisher"], d["year"], d["isbn"],
                                                   d["url"], d["note"], g.quiz["id"], sid))
    else:
        srt = db().execute("SELECT IFNULL(MAX(sort),0)+1 FROM lit_sources WHERE quiz_id=?", (g.quiz["id"],)).fetchone()[0]
        db().execute("INSERT INTO lit_sources(quiz_id,sort,title,authors,edition,publisher,year,isbn,url,note) VALUES(?,?,?,?,?,?,?,?,?,?)",
                     (g.quiz["id"], srt, d["title"], d["authors"], d["edition"], d["publisher"], d["year"], d["isbn"], d["url"],
                      d["note"]))
    lit_changed()
    db().commit()
    flash("Quelle gespeichert.", "ok")
    return back


@qz.post("/verwaltung/literatur/bild")
@quiz_gate("autor", board_free=True)
def lit_image():
    """Bild hochladen: wird zu WebP (höchstens 1600 px), ohne Metadaten. Einbinden im Text mit ![Unterschrift](bild:name.webp)."""
    if lit_guard():
        return lit_guard()
    back = redirect(qurl("verwaltung/literatur") + "#bilder")
    if request.form.get("aktion") == "loeschen":
        db().execute("DELETE FROM lit_images WHERE quiz_id=? AND name=?", (g.quiz["id"], request.form.get("name", "")))
        lit_changed()
        db().commit()
        flash("Bild gelöscht. Stellen im Text, die es noch nennen, bleiben leer.", "ok")
        return back
    f = request.files.get("bild")
    if not f or not f.filename:
        flash("Bitte ein Bild auswählen.", "err")
        return back
    if db().execute("SELECT COUNT(*) FROM lit_images WHERE quiz_id=?", (g.quiz["id"],)).fetchone()[0] >= LIT_MAX_IMAGES:
        flash(f"Höchstens {LIT_MAX_IMAGES} Bilder pro Quiz.", "err")
        return back
    try:
        from PIL import Image, ImageOps
        with Image.open(f.stream) as im:
            if im.format not in ("JPEG", "PNG", "WEBP", "GIF"):
                raise ValueError(im.format)
            im.seek(0)
            im = ImageOps.exif_transpose(im)
            has_alpha = im.mode in ("RGBA", "LA", "P")
            im = im.convert("RGBA" if has_alpha else "RGB")
            im.thumbnail((LIT_IMG_MAX_PX, LIT_IMG_MAX_PX))
            buf = io.BytesIO()
            im.save(buf, "WEBP", quality=82, method=5)
            w, h = im.size
    except Exception:
        flash("Das Bild konnte nicht gelesen werden. Erlaubt sind JPEG, PNG, WebP und GIF.", "err")
        return back
    base = _k_slug(request.form.get("name") or os.path.splitext(f.filename)[0])[:50].strip("-") or "bild"
    name, n = f"{base}.webp", 2
    while db().execute("SELECT 1 FROM lit_images WHERE quiz_id=? AND name=?", (g.quiz["id"], name)).fetchone():
        name, n = f"{base}-{n}.webp", n + 1
    db().execute("INSERT INTO lit_images(quiz_id,name,data,w,h,created_at) VALUES(?,?,?,?,?,?)",
                 (g.quiz["id"], name, buf.getvalue(), w, h, now()))
    lit_changed()
    db().commit()
    flash(f"Bild gespeichert. Einbinden mit: ![Bildunterschrift](bild:{name})", "ok")
    return back

# ------------------------------------------------------------------ Eigenes Konto
def check_current_pw(pw):
    try:
        return ph.verify(g.user["pw_hash"], pw or "")
    except (VerifyMismatchError, VerificationError, InvalidHashError):
        return False


@app.get("/konto")
@need("full")
def account():
    uid = g.user["id"]
    keys = db().execute("SELECT * FROM passkeys WHERE user_id=? ORDER BY created_at", (uid,)).fetchall()
    codes_left = db().execute("SELECT COUNT(*) FROM recovery_codes WHERE user_id=? AND used_at IS NULL", (uid,)).fetchone()[0]
    nsess = db().execute("SELECT COUNT(*) FROM sessions WHERE user_id=? AND stage='full' AND expires_at>?", (uid, now())).fetchone()[0]
    boards = db().execute("SELECT q.slug, q.title, m.board FROM quiz_members m JOIN quizzes q ON q.id=m.quiz_id "
                          "WHERE m.user_id=? AND q.status='frei' AND q.board_on=1 ORDER BY q.title COLLATE NOCASE", (uid,)).fetchall()
    codes = sess_data().get("new_codes")
    if codes:
        d = sess_data()
        d.pop("new_codes")
        set_sess_data(d)
    job = avatar_job_state(g.user)
    if job and job[0] == "err":            # Fehlermeldung einer Video-Umwandlung einmal anzeigen
        db().execute("UPDATE users SET avatar_job=NULL, avatar_job_at=NULL WHERE id=?", (uid,))
        db().commit()
    return render_template("account.html", keys=keys, codes_left=codes_left, nsess=nsess, boards=boards, new_codes=codes,
                           avatar_job=job)


@app.template_global()
def initials(first, last):
    return ((first or "?")[:1] + (last or "")[:1]).upper()


@app.post("/konto/passwort")
@need("full")
def account_pw():
    u = g.user
    if not check_current_pw(request.form.get("old")):
        flash("Das aktuelle Passwort stimmt nicht.", "err")
    else:
        err = check_password(request.form.get("pw", ""), request.form.get("pw2", ""), u["username"], u["first_name"], u["last_name"])
        if err:
            flash(err, "err")
        else:
            db().execute("UPDATE users SET pw_hash=? WHERE id=?", (ph.hash(request.form["pw"]), u["id"]))
            db().execute("DELETE FROM sessions WHERE user_id=? AND token_hash<>?", (u["id"], g.sess["token_hash"]))
            db().commit()
            flash("Passwort geändert. Andere Geräte wurden abgemeldet.", "ok")
    return redirect("/konto#passwort")


@app.post("/konto/passkey/<int:pid>/loeschen")
@need("full")
def account_pk_delete(pid):
    db().execute("DELETE FROM passkeys WHERE id=? AND user_id=?", (pid, g.user["id"]))
    db().commit()
    flash("Passkey entfernt.", "ok")
    return redirect("/konto#passkeys")


@app.post("/konto/codes")
@need("full")
def account_codes():
    if not check_current_pw(request.form.get("old")):
        flash("Das Passwort stimmt nicht.", "err")
        return redirect("/konto#codes")
    d = sess_data()
    d["new_codes"] = make_recovery_codes(g.user["id"])
    set_sess_data(d)
    return redirect("/konto#codes")


@app.route("/konto/app", methods=["GET", "POST"])
@need("full")
def account_app():
    """Authenticator-App einrichten oder neu verbinden (z. B. neues Handy). Braucht das aktuelle Passwort."""
    d = sess_data()
    if "totp_pending" not in d or request.args.get("neu"):
        d["totp_pending"] = pyotp.random_base32()
        set_sess_data(d)
        if request.args.get("neu"):
            return redirect("/konto/app")
    secret = d["totp_pending"]
    error = None
    if request.method == "POST":
        hit = match_totp(secret, request.form.get("code"))
        if not check_current_pw(request.form.get("old")):
            error = "Das Passwort stimmt nicht."
        elif hit is None:
            error = "Der Code stimmt nicht. Prüfe, ob die Uhrzeit auf dem Handy stimmt, und nimm den aktuellen Code."
        else:
            renew = g.user["totp_secret"] is not None
            db().execute("UPDATE users SET totp_secret=?, totp_last=? WHERE id=?", (secret, hit, g.user["id"]))
            d.pop("totp_pending", None)
            set_sess_data(d)
            flash("Authenticator-App neu verbunden. Der alte Eintrag in der App funktioniert nicht mehr." if renew
                  else "Authenticator-App eingerichtet. Du kannst sie ab jetzt bei der Anmeldung nutzen.", "ok")
            return redirect("/konto#faktoren")
    uri = totp_uri(secret, g.user["username"])
    pretty = " ".join(secret[i:i + 4] for i in range(0, len(secret), 4))
    return render_template("account_app.html", qr=qr_data_uri(uri), secret=pretty, uri=uri, error=error)


@app.route("/konto/email", methods=["GET", "POST"])
@need("full")
def account_email():
    """E-Mail-Adresse für Anmeldecodes hinzufügen oder ändern: Passwort, dann Code an die neue Adresse."""
    if not mail_ready():
        flash("Der E-Mail-Versand ist nicht eingerichtet. Bitte an die Verwaltung wenden.", "err")
        return redirect("/konto#faktoren")
    d = sess_data()
    error, addr = None, d.get("email_pending", "")
    if request.method == "POST":
        action = request.form.get("aktion")
        if action == "senden":
            addr = (request.form.get("email") or "").strip()
            ok = clean_mail(addr)
            if not check_current_pw(request.form.get("old")):
                error = "Das Passwort stimmt nicht."
            elif not ok:
                error = "Bitte gib eine gültige E-Mail-Adresse ein."
            else:
                addr = ok
                error = send_email_code(ok, "setup", d)
                if not error:
                    d["email_pending"] = ok
                    d["email_tries"] = 0
                    set_sess_data(d)
                    return redirect("/konto/email")
        elif action == "abbrechen":
            for k in ("email_pending", "email_tries", "ecode", "ecode_for", "ecode_exp"):
                d.pop(k, None)
            set_sess_data(d)
            return redirect("/konto#faktoren")
        elif action == "pruefen" and addr:
            if d.get("email_tries", 0) >= 5:
                for k in ("ecode", "ecode_for", "ecode_exp"):
                    d.pop(k, None)
                d["email_tries"] = 0
                set_sess_data(d)
                error = "Zu viele falsche Codes. Bitte fordere einen neuen Code an."
            elif take_email_code(d, "setup", request.form.get("code")) and d.get("ecode_to") == addr:
                db().execute("UPDATE users SET mfa_email=?, mfa_email_at=? WHERE id=?", (addr, now(), g.user["id"]))
                db().commit()
                for k in ("email_pending", "email_tries", "ecode_to"):
                    d.pop(k, None)
                set_sess_data(d)
                flash(f"E-Mail-Codes eingerichtet. Codes gehen ab jetzt an {mask_mail(addr)}.", "ok")
                return redirect("/konto#faktoren")
            else:
                d["email_tries"] = d.get("email_tries", 0) + 1
                set_sess_data(d)
                error = "Der Code stimmt nicht oder ist abgelaufen."
    sent = bool(d.get("email_pending")) and d.get("ecode_for") == "setup"
    return render_template("account_email.html", error=error, addr=addr, sent=sent)


@app.post("/konto/faktor/<art>/entfernen")
@need("full")
def account_factor_remove(art):
    u = g.user
    if art not in ("app", "email"):
        abort(404)
    anchor = redirect("/konto#faktoren")
    if not check_current_pw(request.form.get("old")):
        flash("Das Passwort stimmt nicht. Nichts wurde geändert.", "err")
        return anchor
    other = u["mfa_email"] is not None if art == "app" else u["totp_secret"] is not None
    if not other:
        flash("Das ist dein einziger zweiter Faktor. Richte zuerst den anderen ein, dann kannst du diesen entfernen.", "err")
        return anchor
    if art == "app":
        db().execute("UPDATE users SET totp_secret=NULL, totp_last=0 WHERE id=?", (u["id"],))
        flash("Authenticator-App entfernt. Codes kommen ab jetzt per E-Mail.", "ok")
    else:
        db().execute("UPDATE users SET mfa_email=NULL, mfa_email_at=NULL WHERE id=?", (u["id"],))
        flash("E-Mail-Codes entfernt. Die Adresse ist gelöscht.", "ok")
    db().commit()
    return anchor


@app.post("/konto/ueberall-abmelden")
@need("full")
def account_logout_all():
    db().execute("DELETE FROM sessions WHERE user_id=?", (g.user["id"],))
    db().commit()
    g.new_session = ""
    flash("Du wurdest auf allen Geräten abgemeldet.", "ok")
    return redirect("/anmelden")


def user_export(uid):
    u = db().execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    return {
        "erstellt": datetime.now(TZ).isoformat(timespec="seconds"),
        "konto": {"vorname": u["first_name"], "nachname": u["last_name"], "benutzername": u["username"],
                  "rolle": u["role"], "gruppe": u["grp"], "aktiv": bool(u["active"]),
                  "angelegt": fmt_dt(u["created_at"]), "letzte_anmeldung": fmt_dt(u["last_login"]),
                  "datenschutz_bestaetigt": fmt_dt(u["privacy_accepted_at"]),
                  "authenticator_app_eingerichtet": u["totp_secret"] is not None,
                  "email_fuer_anmeldecodes": u["mfa_email"], "email_eingerichtet": fmt_dt(u["mfa_email_at"])},
        "passkeys": [{"name": r["name"], "angelegt": fmt_dt(r["created_at"]), "zuletzt_genutzt": fmt_dt(r["last_used"])}
                     for r in db().execute("SELECT * FROM passkeys WHERE user_id=?", (uid,))],
        "wiederherstellungscodes_unbenutzt": db().execute(
            "SELECT COUNT(*) FROM recovery_codes WHERE user_id=? AND used_at IS NULL", (uid,)).fetchone()[0],
        "angemeldete_geraete": db().execute(
            "SELECT COUNT(*) FROM sessions WHERE user_id=? AND expires_at>?", (uid, now())).fetchone()[0],
        "rangliste": {"teilnahme": {1: "ja", 0: "nein"}.get(u["board"], "noch nicht entschieden"),
                      "entschieden_am": fmt_dt(u["board_at"]), "antworten_insgesamt": u["answered"]},
        "profilbild": ({"hochgeladen": fmt_dt(u["avatar_at"]), "rechte_bestaetigt": fmt_dt(u["avatar_ok_at"]),
                        "jpeg_base64": base64.b64encode(u["avatar"]).decode(),
                        "video_mp4_base64": (lambda v: base64.b64encode(v["mp4"]).decode() if v else None)(
                            db().execute("SELECT mp4 FROM avatar_videos WHERE user_id=?", (uid,)).fetchone())}
                       if u["avatar"] else None),
        "eingereichte_fragen": [{"frage": r["q"], "antworten": json.loads(r["a"]), "richtige_antworten": r["m"] or 1,
                                 "erklaerung": r["e"], "quelle": r["source"],
                                 "status": QSTATUS.get(r["status"], r["status"]), "eingereicht": fmt_dt(r["created_at"]),
                                 "hinweis_der_verwaltung": r["note"]}
                                for r in db().execute("SELECT * FROM questions WHERE author_id=? ORDER BY id", (uid,))],
        "meldungen": [{"frage_id": r["qid"], "frage": r["q_text"], "grund": REASONS.get(r["reason"], r["reason"]),
                       "weitere_infos": r["details"], "gemeldet": fmt_dt(r["created_at"]), "status": r["status"]}
                      for r in db().execute("SELECT * FROM reports WHERE user_id=? ORDER BY id", (uid,))],
        "quizze": [{"quiz": q["title"], "kuerzel": q["slug"], "rolle": QROLES.get(q["role"], q["role"]), "gruppe": q["grp"],
                    "beigetreten": fmt_dt(q["joined_at"]), "rangliste": {1: "ja", 0: "nein"}.get(q["board"], "noch nicht entschieden"),
                    "antworten": q["answered"],
                    "lernstand": {r["qid"]: ("richtig" if r["result"] else "falsch") + ", " + fmt_dt(r["updated_at"])
                                  for r in db().execute("SELECT * FROM progress WHERE user_id=? AND quiz_id=? ORDER BY qid",
                                                        (uid, q["quiz_id"]))}}
                   for q in db().execute("SELECT m.*, q.title, q.slug FROM quiz_members m JOIN quizzes q ON q.id=m.quiz_id "
                                         "WHERE m.user_id=? ORDER BY q.title", (uid,))],
        "lernstand": {r["qid"]: ("richtig" if r["result"] else "falsch") + ", " + fmt_dt(r["updated_at"])
                      for r in db().execute("SELECT * FROM progress WHERE user_id=? ORDER BY quiz_id, qid", (uid,))},
        "angelegte_quizze": [{"quiz": r["title"], "kuerzel": r["slug"], "status": QSTATES.get(r["status"], r["status"]),
                              "angelegt": fmt_dt(r["created_at"])}
                             for r in db().execute("SELECT * FROM quizzes WHERE owner_id=? ORDER BY id", (uid,))],
    }


@app.get("/konto/export")
@need("full")
def account_export():
    data = json.dumps(user_export(g.user["id"]), ensure_ascii=False, indent=2)
    resp = make_response(data)
    resp.headers["Content-Type"] = "application/json; charset=utf-8"
    resp.headers["Content-Disposition"] = f'attachment; filename="meine-daten-{g.user["username"]}.json"'
    return resp


def admin_count():
    return db().execute("SELECT COUNT(*) FROM users WHERE role='admin' AND active=1").fetchone()[0]


@app.post("/konto/loeschen")
@need("full")
def account_delete():
    if not check_current_pw(request.form.get("old")):
        flash("Das Passwort stimmt nicht. Konto wurde nicht gelöscht.", "err")
        return redirect("/konto#loeschen")
    if g.user["role"] == "admin" and admin_count() <= 1:
        flash("Du bist die einzige Verwaltung. Ernenne zuerst jemand anderen zur Verwaltung.", "err")
        return redirect("/konto#loeschen")
    db().execute("DELETE FROM users WHERE id=?", (g.user["id"],))
    db().commit()
    g.new_session = ""
    return render_template("message.html", title="Konto gelöscht",
                           text="Dein Konto und alle zugehörigen Daten wurden gelöscht.", user=None, stage=None)


# ------------------------------------------------------------------ Verwaltung
@app.get("/verwaltung")
@need("full", admin=True)
def admin():
    grp = request.args.get("gruppe", "")
    q = ("SELECT u.*, (SELECT COUNT(*) FROM passkeys p WHERE p.user_id=u.id) AS npk, "
         "(SELECT COUNT(*) FROM progress r WHERE r.user_id=u.id AND r.result=1) AS done, "
         "(SELECT COUNT(*) FROM quiz_members m WHERE m.user_id=u.id) AS nquiz, "
         "(SELECT COUNT(*) FROM progress r WHERE r.user_id=u.id) AS seen FROM users u")
    args = ()
    if grp:
        q += " WHERE EXISTS (SELECT 1 FROM quiz_members m WHERE m.user_id=u.id AND m.grp=?)"
        args = (grp,)
    users = db().execute(q + " ORDER BY u.last_name COLLATE NOCASE, u.first_name COLLATE NOCASE", args).fetchall()
    groups = [r[0] for r in db().execute("SELECT DISTINCT grp FROM quiz_members WHERE grp IS NOT NULL AND grp<>'' ORDER BY grp")]
    invites = db().execute("SELECT i.*, q.title AS qtitle FROM invites i LEFT JOIN quizzes q ON q.id=i.quiz_id "
                           "WHERE i.kind<>'reset' AND i.revoked=0 AND i.expires_at>? "
                           "AND (i.max_uses IS NULL OR i.uses<i.max_uses) ORDER BY i.created_at DESC", (now(),)).fetchall()
    resets = db().execute("SELECT i.*, u.first_name, u.last_name FROM invites i JOIN users u ON u.id=i.user_id "
                          "WHERE i.kind='reset' AND i.revoked=0 AND i.expires_at>? ORDER BY i.created_at DESC", (now(),)).fetchall()
    new_id = request.args.get("neu", type=int)
    links = {i["id"]: invite_link(i) for i in list(invites) + list(resets)}
    qrs = {i["id"]: qr_data_uri(links[i["id"]]) for i in invites if i["kind"] == "group"}
    quizzes = db().execute("SELECT q.*, u.first_name, u.last_name, (SELECT COUNT(*) FROM quiz_members m WHERE m.quiz_id=q.id) "
                           "AS nmem FROM quizzes q LEFT JOIN users u ON u.id=q.owner_id "
                           "ORDER BY q.status='beantragt' DESC, q.pack IS NULL, q.title COLLATE NOCASE").fetchall()
    return render_template("admin.html", users=users, groups=groups, grp=grp, invites=invites, resets=resets,
                           links=links, qrs=qrs, new_id=new_id, days=INVITE_DAYS, quizzes=quizzes,
                           invite_quizzes=[x for x in quizzes if x["status"] == "frei"],
                           resp_name=setting("resp_name"), resp_contact=setting("resp_contact"),
                           smtp={k: setting(k) for k in SMTP_KEYS if k != "smtp_pass"}, smtp_has_pass=bool(setting("smtp_pass")),
                           smtp_sec=SMTP_SECURITY, smtp_test_at=int(setting("smtp_test_at") or 0),
                           smtp_test_ok=setting("smtp_test_ok") == "1", mail_users=db().execute(
                               "SELECT COUNT(*) FROM users WHERE mfa_email IS NOT NULL").fetchone()[0],
                           mail_only=mail_only_users())


@app.post("/verwaltung/einladung")
@need("full", admin=True)
def admin_invite():
    kind = request.form.get("kind")
    label = clean(request.form.get("label"), 80) or None
    grp = clean(request.form.get("grp"), 60) or None
    role = request.form.get("role") if request.form.get("role") in ROLES and kind == "single" else "user"
    quiz = db().execute("SELECT * FROM quizzes WHERE id=? AND status='frei'", (request.form.get("quiz", type=int),)).fetchone() \
        if request.form.get("quiz") else None
    if request.form.get("quiz") is None:              # ältere Formulare ohne Quizauswahl
        quiz = db().execute("SELECT * FROM quizzes WHERE id=?", (pack_quiz_id(LEGACY_QUIZ),)).fetchone()
    try:
        days = int(request.form.get("days", 7))
    except ValueError:
        days = 7
    days = days if days in INVITE_DAYS else 7
    if kind == "single":
        max_uses = 1
    elif kind == "group":
        if not grp:
            flash("Für einen Gruppenlink bitte einen Gruppennamen angeben, z. B. den Lehrgang.", "err")
            return redirect("/verwaltung#einladen")
        mu = request.form.get("max_uses", "").strip()
        max_uses = int(mu) if mu.isdigit() and 0 < int(mu) <= 500 else None
    else:
        abort(400)
    cur = db().execute("INSERT INTO invites(token,kind,label,grp,role,max_uses,expires_at,created_by,created_at,quiz_id,qrole) "
                       "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (secrets.token_urlsafe(24), kind, label, grp, role, max_uses, now() + days * 86400, g.user["id"], now(),
                        quiz["id"] if quiz else None, "mitglied" if quiz else None))
    db().commit()
    return redirect(f"/verwaltung?neu={cur.lastrowid}#einladungen")


@app.post("/verwaltung/einladung/<int:iid>/zurueckziehen")
@need("full", admin=True)
def admin_invite_revoke(iid):
    db().execute("UPDATE invites SET revoked=1 WHERE id=?", (iid,))
    db().commit()
    flash("Link zurückgezogen, er funktioniert nicht mehr.", "ok")
    return redirect("/verwaltung#einladungen")


def get_user_or_404(uid):
    u = db().execute("SELECT * FROM users WHERE id=?", (uid,)).fetchone()
    if not u:
        abort(404)
    return u


@app.route("/verwaltung/nutzer/<int:uid>", methods=["GET", "POST"])
@need("full", admin=True)
def admin_user(uid):
    u = get_user_or_404(uid)
    errors = []
    if request.method == "POST":
        first, last = clean(request.form.get("first"), 60), clean(request.form.get("last"), 60)
        role = request.form.get("role") if request.form.get("role") in ROLES else u["role"]
        active = 1 if request.form.get("active") else 0
        errors = check_name(first, last)
        if u["id"] == g.user["id"] and (role != "admin" or not active):
            errors.append("Du kannst dir selbst die Verwaltung nicht entziehen oder dich sperren.")
        if not errors:
            db().execute("UPDATE users SET first_name=?, last_name=?, role=?, active=? WHERE id=?",
                         (first, last, role, active, uid))
            if "grp" in request.form:                       # ältere Formulare mit Gruppenauswahl
                db().execute("UPDATE quiz_members SET grp=? WHERE user_id=? AND quiz_id=?",
                             (clean(request.form.get("grp"), 60) or None, uid, pack_quiz_id(LEGACY_QUIZ)))
            if not active:
                db().execute("DELETE FROM sessions WHERE user_id=?", (uid,))
            db().commit()
            flash("Gespeichert.", "ok")
            return redirect("/verwaltung#nutzer")
    keys = db().execute("SELECT * FROM passkeys WHERE user_id=?", (uid,)).fetchall()
    quizzes = []
    for q in db().execute("SELECT q.*, m.role AS mrole, m.grp AS mgrp, m.board AS mboard FROM quiz_members m "
                          "JOIN quizzes q ON q.id=m.quiz_id WHERE m.user_id=? ORDER BY q.title COLLATE NOCASE", (uid,)).fetchall():
        aq = active_qids(q)
        rows = db().execute("SELECT qid, result FROM progress WHERE user_id=? AND quiz_id=?", (uid, q["id"])).fetchall()
        quizzes.append({"q": q, "total": len(aq), "done": sum(1 for r in rows if r["result"] == 1 and r["qid"] in aq),
                        "wrong": sum(1 for r in rows if r["result"] == 0 and r["qid"] in aq)})
    inviter = db().execute("SELECT first_name, last_name FROM users WHERE id=?", (u["invited_by"],)).fetchone() if u["invited_by"] else None
    return render_template("admin_user.html", u=u, keys=keys, quizzes=quizzes, errors=errors, inviter=inviter)


@app.post("/verwaltung/nutzer/<int:uid>/profilbild/loeschen")
@need("full", admin=True)
def admin_avatar_delete(uid):
    u = get_user_or_404(uid)
    clear_avatar(uid)
    db().commit()
    flash(f"Profilbild von {u['first_name']} {u['last_name']} entfernt.", "ok")
    return redirect(f"/verwaltung/nutzer/{uid}")


@app.post("/verwaltung/nutzer/<int:uid>/animation/loeschen")
@need("full", admin=True)
def admin_animation_delete(uid):
    u = get_user_or_404(uid)
    clear_animation(uid)
    db().commit()
    flash(f"Animation von {u['first_name']} {u['last_name']} entfernt, das Foto bleibt.", "ok")
    return redirect(f"/verwaltung/nutzer/{uid}")


@app.post("/verwaltung/nutzer/<int:uid>/zuruecksetzen")
@need("full", admin=True)
def admin_user_reset(uid):
    u = get_user_or_404(uid)
    db().execute("UPDATE invites SET revoked=1 WHERE kind='reset' AND user_id=?", (uid,))
    db().execute("DELETE FROM sessions WHERE user_id=?", (uid,))
    cur = db().execute("INSERT INTO invites(token,kind,label,role,max_uses,expires_at,created_by,created_at,user_id) "
                       "VALUES(?,?,?,?,?,?,?,?,?)",  # Zugang zurücksetzen: Konto bleibt, nur Anmeldedaten neu
                       (secrets.token_urlsafe(24), "reset", f"{u['first_name']} {u['last_name']}", u["role"], 1,
                        now() + 2 * 86400, g.user["id"], now(), uid))
    db().commit()
    return redirect(f"/verwaltung?neu={cur.lastrowid}#zuruecksetzen")


@app.post("/verwaltung/nutzer/<int:uid>/loeschen")
@need("full", admin=True)
def admin_user_delete(uid):
    u = get_user_or_404(uid)
    if u["id"] == g.user["id"]:
        flash("Dein eigenes Konto löschst du unter „Konto“.", "err")
    else:
        db().execute("DELETE FROM users WHERE id=?", (uid,))
        db().commit()
        flash(f"{u['first_name']} {u['last_name']} wurde gelöscht.", "ok")
    return redirect("/verwaltung#nutzer")


@app.post("/verwaltung/einstellungen")
@need("full", admin=True)
def admin_settings():
    name = clean(request.form.get("resp_name"), 200)
    contact = (request.form.get("resp_contact") or "").strip()[:600]
    if not name or not contact:
        flash("Bitte Name und Kontakt ausfüllen.", "err")
    else:
        set_setting("resp_name", name)
        set_setting("resp_contact", contact)
        db().commit()
        flash("Angaben für die Datenschutzerklärung gespeichert.", "ok")
    return redirect("/verwaltung#datenschutz")


def mail_only_users():
    """Konten, die sich nur per E-Mail-Code anmelden können."""
    return db().execute("SELECT COUNT(*) FROM users WHERE mfa_email IS NOT NULL AND totp_secret IS NULL").fetchone()[0]


@app.post("/verwaltung/email")
@need("full", admin=True)
def admin_mail():
    action = request.form.get("aktion")
    back = redirect("/verwaltung#email")
    if action == "loeschen":
        for k in SMTP_KEYS + ("smtp_test_at", "smtp_test_ok"):
            db().execute("DELETE FROM settings WHERE key=?", (k,))
        db().commit()
        n = mail_only_users()
        flash("E-Mail-Versand ausgeschaltet." + (f" Achtung: {n} {'Konto meldet' if n == 1 else 'Konten melden'} sich nur per "
              "E-Mail-Code an und {'braucht' if n == 1 else 'brauchen'} jetzt einen Passkey, einen Notfallcode oder einen "
              "Link zum Zurücksetzen." if n else ""), "warn" if n else "ok")
        return back
    if action == "test":
        to = clean_mail(request.form.get("to"))
        if not to:
            flash("Bitte eine gültige Adresse für die Testmail angeben.", "err")
            return back
        if too_many("mail-test", limit=10, window=600):
            flash("Zu viele Testmails. Bitte ein paar Minuten warten.", "err")
            return back
        add_fail("mail-test")
        try:
            send_mail(to, f"Testmail · {APP_NAME}",
                      f"Hallo {g.user['first_name']},\n\ndiese Testmail zeigt: Der E-Mail-Versand des {APP_NAME} funktioniert. "
                      "Anmeldecodes per E-Mail können jetzt verschickt werden.\n\n"
                      f"{APP_NAME}{chr(10) + BASE_URL if BASE_URL else ''}\n")
        except MailError as e:
            set_setting("smtp_test_at", str(now()))
            set_setting("smtp_test_ok", "0")
            db().commit()
            flash(f"Testmail fehlgeschlagen: {e}", "err")
            return back
        set_setting("smtp_test_at", str(now()))
        set_setting("smtp_test_ok", "1")
        db().commit()
        flash(f"Testmail an {to} verschickt. Schau auch im Spam-Ordner nach.", "ok")
        return back
    f = {k: (request.form.get(k) or "").strip() for k in SMTP_KEYS}
    errors = []
    if not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", f["smtp_host"]):
        errors.append("Bitte den Mailserver angeben, z. B. smtp.example.de.")
    if f["smtp_security"] not in SMTP_SECURITY:
        errors.append("Bitte eine Verschlüsselung wählen.")
    if f["smtp_port"] and not (f["smtp_port"].isdigit() and 0 < int(f["smtp_port"]) < 65536):
        errors.append("Der Port muss eine Zahl zwischen 1 und 65535 sein.")
    if not clean_mail(f["smtp_from"]):
        errors.append("Bitte eine gültige Absenderadresse angeben.")
    if errors:
        for e in errors:
            flash(e, "err")
        return back
    fixed = PORT_SECURITY.get(f["smtp_port"])
    if fixed and fixed != f["smtp_security"]:
        flash(f"Port {f['smtp_port']} verlangt {SMTP_SECURITY[fixed][0]}, die Verschlüsselung wurde darauf umgestellt.", "warn")
        f["smtp_security"] = fixed
    set_setting("smtp_host", f["smtp_host"].lower())
    set_setting("smtp_port", f["smtp_port"] or str(SMTP_SECURITY[f["smtp_security"]][1]))
    set_setting("smtp_security", f["smtp_security"])
    set_setting("smtp_user", f["smtp_user"][:200])
    set_setting("smtp_from", clean_mail(f["smtp_from"]))
    set_setting("smtp_name", clean(f["smtp_name"], 80))
    if request.form.get("smtp_pass"):
        set_setting("smtp_pass", _fernet().encrypt(request.form["smtp_pass"][:500].encode()).decode())
    elif not f["smtp_user"]:
        db().execute("DELETE FROM settings WHERE key='smtp_pass'")
    db().execute("DELETE FROM settings WHERE key IN ('smtp_test_at','smtp_test_ok')")
    db().commit()
    flash("E-Mail-Einstellungen gespeichert. Schick zur Kontrolle eine Testmail.", "ok")
    return back


# ------------------------------------------------------------------ Fragenbank: eingebaut (Paket) + Änderungen + Datenbank
QSTATUS = {"offen": "in Prüfung", "frei": "freigegeben", "abgelehnt": "abgelehnt", "versteckt": "ausgeblendet"}
PRIO = {1: "Kernwissen", 2: "Wichtig", 3: "Vertiefung"}


def bank(with_hidden=False, quiz=None):
    """Alle Fragen eines Quiz, wie das Quiz sie zeigt. Die richtigen Antworten stehen vorn (a[0..m-1])."""
    q0 = quiz if quiz is not None else g.quiz
    cache = g.setdefault("_banks", {})
    key = (q0["id"], with_hidden)
    if key in cache:
        return cache[key]
    out = []
    if q0["pack"] == "san":
        edits = {r["qid"]: r for r in db().execute("SELECT * FROM qedits WHERE quiz_id=?", (q0["id"],))}
        for q in BUILTIN_Q:
            ed = edits.get(q["id"])
            if ed and ed["hidden"] and not with_hidden:
                continue
            if ed and ed["q"]:
                q = {**q, "t": ed["topic"], "q": ed["q"], "a": json.loads(ed["a"]), "e": ed["e"]}
                q.pop("m", None)
                if (ed["m"] or 1) > 1:
                    q["m"] = ed["m"]
            if ed and ed["hidden"]:
                q = {**q, "hidden": 1}
            out.append(q)
    states = "('frei','versteckt')" if with_hidden else "('frei')"
    for r in db().execute(f"SELECT * FROM questions WHERE quiz_id=? AND status IN {states} ORDER BY id", (q0["id"],)):
        item = {"id": r["qid"], "t": r["topic"], "q": r["q"], "a": json.loads(r["a"]), "e": r["e"]}
        if q0["pack"] or r["reviewed_by"] is not None:
            item["u"] = 1                                   # von einem Mitglied eingereicht
        if (r["m"] or 1) > 1:
            item["m"] = r["m"]
        if r["k"]:
            item["k"] = r["k"]
        if r["p"]:
            item["p"] = r["p"]
        if r["status"] == "versteckt":
            item["hidden"] = 1
        out.append(item)
    cache[key] = out
    return out


def bank_changed():
    g.pop("_banks", None)
    g.pop("_aq", None)


def active_qids(quiz=None):
    q0 = quiz if quiz is not None else g.quiz
    cache = g.setdefault("_aq", {})
    if q0["id"] not in cache:
        cache[q0["id"]] = {q["id"] for q in bank(quiz=q0)}
    return cache[q0["id"]]


def question_count(quiz=None):
    return len(active_qids(quiz))


def done_count(uid, quiz=None):
    q0 = quiz if quiz is not None else g.quiz
    aq = active_qids(q0)
    return sum(1 for r in db().execute("SELECT qid FROM progress WHERE user_id=? AND quiz_id=? AND result=1", (uid, q0["id"]))
               if r["qid"] in aq)


def review_count(quiz=None):
    q0 = quiz if quiz is not None else g.quiz
    return db().execute("SELECT (SELECT COUNT(*) FROM questions WHERE quiz_id=? AND status='offen') + "
                        "(SELECT COUNT(DISTINCT qid) FROM reports WHERE quiz_id=? AND status='offen')",
                        (q0["id"], q0["id"])).fetchone()[0]


def review_total():
    """Zahl am Profilbild: Einreichungen und Meldungen in eigenen Quizzen, für die Verwaltung auch Freischaltungsanträge."""
    if "_rt" in g:
        return g._rt
    if is_padmin():
        ids = [r[0] for r in db().execute("SELECT id FROM quizzes")]
        extra = db().execute("SELECT COUNT(*) FROM quizzes WHERE status='beantragt'").fetchone()[0]
    else:
        ids = [r[0] for r in db().execute("SELECT quiz_id FROM quiz_members WHERE user_id=? AND role IN ('autor','admin')",
                                          (g.user["id"],))]
        extra = 0
    n = extra
    if ids:
        marks = ",".join("?" * len(ids))
        n += db().execute(f"SELECT (SELECT COUNT(*) FROM questions WHERE status='offen' AND quiz_id IN ({marks})) + "
                          f"(SELECT COUNT(*) FROM (SELECT DISTINCT quiz_id, qid FROM reports WHERE status='offen' "
                          f"AND quiz_id IN ({marks})))", ids + ids).fetchone()[0]
    g._rt = n
    return n


def find_question(qid, quiz=None):
    """(Frage, Art, Datenbankzeile, ausgeblendet) für eine eingebaute oder in der Datenbank gespeicherte Frage."""
    q0 = quiz if quiz is not None else g.quiz
    if q0["pack"] == "san" and qid in BUILTIN_BY_ID:
        ed = db().execute("SELECT * FROM qedits WHERE quiz_id=? AND qid=?", (q0["id"], qid)).fetchone()
        q = dict(BUILTIN_BY_ID[qid])
        if ed and ed["q"]:
            q.update(t=ed["topic"], q=ed["q"], a=json.loads(ed["a"]), e=ed["e"], m=ed["m"] or 1)
        return q, "builtin", ed, bool(ed and ed["hidden"])
    row = db().execute("SELECT * FROM questions WHERE qid=? AND quiz_id=?", (qid, q0["id"])).fetchone()
    if row:
        return ({"id": qid, "t": row["topic"], "q": row["q"], "a": json.loads(row["a"]), "e": row["e"], "u": 1,
                 "m": row["m"] or 1, "k": row["k"] or "", "p": row["p"], "source": row["source"] or ""},
                "custom", row, row["status"] == "versteckt")
    return None, None, None, False


def read_question_form(f, tnames, lit=None):
    d = {"topic": f.get("topic", ""), "q": clean(f.get("q"), 400),
         "a": [clean(f.get(f"a{i}"), 200) for i in range(4)],
         "e": clean(f.get("e"), 900), "source": clean(f.get("source"), 200),
         "k": (f.get("k") or "").strip()[:80], "p": f.get("p") or ""}
    # Haken „richtig“ je Antwort; ohne das neue Formularfeld (ältere Formulare, Tests) ist Antwort 1 die richtige
    d["ok"] = [bool(f.get(f"ok{i}")) for i in range(4)] if f.get("okform") else [True, False, False, False]
    d["p"] = int(d["p"]) if str(d["p"]) in ("1", "2", "3") else None
    errors = []
    if not any(d["ok"]):
        errors.append("Bitte mindestens eine Antwort als richtig ankreuzen.")
    elif all(d["ok"]):
        errors.append("Mindestens eine Antwort muss falsch sein.")
    if d["topic"] not in tnames:
        errors.append("Bitte ein Thema wählen.")
    if len(d["q"]) < 10:
        errors.append("Die Frage ist zu kurz.")
    if not all(d["a"]):
        errors.append("Bitte die richtige und drei falsche Antworten ausfüllen.")
    elif len({x.lower() for x in d["a"]}) < 4:
        errors.append("Die vier Antworten müssen sich unterscheiden.")
    if len(d["e"]) < 15:
        errors.append("Bitte erkläre in mindestens einem Satz, warum die richtige Antwort stimmt.")
    if d["k"] and lit is not None and d["k"] not in lit["by"]:
        errors.append("Diesen Literatur-Abschnitt gibt es nicht.")
    return d, errors


def empty_question_form(q=None):
    if q:
        m = q.get("m") or 1
        return {"topic": q["t"], "q": q["q"], "a": list(q["a"]), "e": q["e"], "source": q.get("source", ""),
                "ok": [i < m for i in range(4)], "k": q.get("k") or "", "p": q.get("p")}
    return {"topic": "", "q": "", "a": ["", "", "", ""], "e": "", "source": "", "ok": [True, False, False, False], "k": "", "p": None}


def stored_answers(d):
    """Richtige Antworten nach vorn; zurück: (JSON der Antworten, m oder None bei genau einer richtigen)."""
    right = [a for a, ok in zip(d["a"], d["ok"]) if ok]
    wrong = [a for a, ok in zip(d["a"], d["ok"]) if not ok]
    return json.dumps(right + wrong, ensure_ascii=False), (len(right) if len(right) > 1 else None)


def resolve_reports(qid, note):
    db().execute("UPDATE reports SET status='erledigt', resolved_by=?, resolved_at=?, note=? WHERE quiz_id=? AND qid=? "
                 "AND status='offen'", (g.user["id"], now(), note, g.quiz["id"], qid))


def new_qid(row_id=None):
    """Erzeugt eine eindeutige ID für eine neu angelegte Frage."""
    if g.quiz["pack"] == "san":
        n = db().execute("SELECT COUNT(*) FROM questions WHERE qid IS NOT NULL").fetchone()[0] + 1
        while db().execute("SELECT 1 FROM questions WHERE qid=?", (f"ein{n:02d}",)).fetchone() or f"ein{n:02d}" in BUILTIN_BY_ID:
            n += 1
        return f"ein{n:02d}"
    return f"q{row_id:04d}"


def lit_choices():
    """Abschnitte für die Auswahl „Literatur-Abschnitt“ einer Frage."""
    return [(s["slug"], (s["nummer"] + " " if s["nummer"] else "") + s["titel"]) for s in literature()["list"]]


@qz.route("/fragen", methods=["GET", "POST"])
@quiz_gate()
def my_questions():
    uid, q0 = g.user["id"], g.quiz
    if not q0["submit_on"] and not qcan("autor"):
        return deny("In diesem Quiz können keine eigenen Fragen eingereicht werden.")
    tn = topic_names()
    form, errors = empty_question_form(), []
    if request.method == "POST":
        form, errors = read_question_form(request.form, tn)
        if db().execute("SELECT COUNT(*) FROM questions WHERE author_id=? AND quiz_id=? AND status='offen'",
                        (uid, q0["id"])).fetchone()[0] >= 20:
            errors.append("Du hast schon 20 Fragen in Prüfung. Warte bitte, bis die Quiz-Verwaltung sie angesehen hat.")
        if not errors:
            a, m = stored_answers(form)
            db().execute("INSERT INTO questions(quiz_id,status,topic,q,a,m,e,source,author_id,created_at) "
                         "VALUES(?,'offen',?,?,?,?,?,?,?,?)",
                         (q0["id"], form["topic"], form["q"], a, m, form["e"], form["source"] or None, uid, now()))
            db().commit()
            flash("Danke! Deine Frage ist eingereicht. Die Quiz-Verwaltung prüft sie und gibt sie dann frei.", "ok")
            return redirect(qurl("fragen") + "#meine")
    mine = db().execute("SELECT * FROM questions WHERE author_id=? AND quiz_id=? ORDER BY created_at DESC", (uid, q0["id"])).fetchall()
    reports = db().execute("SELECT * FROM reports WHERE user_id=? AND quiz_id=? ORDER BY created_at DESC LIMIT 50",
                           (uid, q0["id"])).fetchall()
    return render_template("fragen.html", form=form, errors=errors, mine=mine, reports=reports, topics=quiz_topics(),
                           tnames=tn, reasons=REASONS, qstatus=QSTATUS)


@qz.post("/api/melden")
@quiz_gate()
def api_report():
    b = request.get_json(silent=True) or {}
    qid, reason, details = b.get("id"), b.get("reason"), b.get("details") or ""
    if not isinstance(qid, str) or qid not in active_qids() or reason not in REASONS or not isinstance(details, str):
        return jsonify(error="Ungültige Meldung"), 400
    details = clean(details, 1000)
    if reason == "anderes" and len(details) < 5:
        return jsonify(error="Bitte beschreibe im Feld „Weitere Infos“ kurz, was nicht stimmt."), 400
    q = find_question(qid)[0]
    old = db().execute("SELECT id FROM reports WHERE quiz_id=? AND qid=? AND user_id=? AND status='offen'",
                       (g.quiz["id"], qid, g.user["id"])).fetchone()
    if old:
        db().execute("UPDATE reports SET reason=?, details=?, q_text=?, created_at=? WHERE id=?",
                     (reason, details or None, q["q"], now(), old["id"]))
    else:
        db().execute("INSERT INTO reports(quiz_id,qid,user_id,reason,details,q_text,created_at) VALUES(?,?,?,?,?,?,?)",
                     (g.quiz["id"], qid, g.user["id"], reason, details or None, q["q"], now()))
    db().commit()
    return jsonify(ok=True)


@qz.get("/verwaltung/fragen")
@quiz_gate("autor", board_free=True)
def admin_questions():
    q0 = g.quiz
    tn = topic_names()
    subs = db().execute("SELECT q.*, u.first_name, u.last_name FROM questions q LEFT JOIN users u ON u.id=q.author_id "
                        "WHERE q.quiz_id=? AND q.status='offen' ORDER BY q.created_at", (q0["id"],)).fetchall()
    groups = {}
    for r in db().execute("SELECT r.*, u.first_name, u.last_name FROM reports r LEFT JOIN users u ON u.id=r.user_id "
                          "WHERE r.quiz_id=? AND r.status='offen' ORDER BY r.created_at", (q0["id"],)):
        grp = groups.setdefault(r["qid"], {"qid": r["qid"], "q": find_question(r["qid"])[0], "items": []})
        grp["items"].append(r)
    reported = sorted([x for x in groups.values() if x["q"]], key=lambda x: -len(x["items"]))
    allq = bank(with_hidden=True)
    hidden = [q for q in allq if q.get("hidden")]
    edited = {r["qid"] for r in db().execute("SELECT qid FROM qedits WHERE quiz_id=? AND q IS NOT NULL", (q0["id"],))}
    custom = db().execute("SELECT q.*, u.first_name, u.last_name FROM questions q LEFT JOIN users u ON u.id=q.author_id "
                          "WHERE q.quiz_id=? AND q.reviewed_by IS NOT NULL AND q.status IN ('frei','abgelehnt') "
                          "ORDER BY q.reviewed_at DESC LIMIT 50", (q0["id"],)).fetchall()
    term = clean(request.args.get("suche"), 80).lower()
    found = [q for q in allq if term in (q["q"] + " " + " ".join(q["a"])).lower()][:40] if len(term) >= 3 else []
    thema = request.args.get("thema", "")
    own = [] if q0["pack"] else [q for q in allq if not thema or q["t"] == thema]
    return render_template("admin_fragen.html", subs=subs, reported=reported, hidden=hidden, edited=edited, custom=custom,
                           found=found, term=term, tnames=tn, reasons=REASONS, qstatus=QSTATUS, own=own, thema=thema,
                           topics=quiz_topics(), prio=PRIO)


def _save_custom(qid, form):
    a, m = stored_answers(form)
    db().execute("UPDATE questions SET topic=?, q=?, a=?, m=?, e=?, source=?, k=?, p=? WHERE qid=? AND quiz_id=?",
                 (form["topic"], form["q"], a, m, form["e"], form["source"] or None, form["k"] or None, form["p"],
                  qid, g.quiz["id"]))


@qz.route("/verwaltung/fragen/neu", methods=["GET", "POST"])
@quiz_gate("autor", board_free=True)
def admin_question_new():
    tn, lit = topic_names(), literature()
    if not tn:
        flash("Lege zuerst mindestens ein Thema an.", "err")
        return redirect(qurl("verwaltung") + "#themen")
    form, errors = empty_question_form(), []
    if request.args.get("thema") in tn:
        form["topic"] = request.args["thema"]
    if request.method == "POST":
        form, errors = read_question_form(request.form, tn, lit)
        if not errors:
            a, m = stored_answers(form)
            cur = db().execute("INSERT INTO questions(quiz_id,status,topic,q,a,m,e,source,k,p,author_id,created_at) "
                               "VALUES(?,'frei',?,?,?,?,?,?,?,?,?,?)",
                               (g.quiz["id"], form["topic"], form["q"], a, m, form["e"], form["source"] or None,
                                form["k"] or None, form["p"], g.user["id"], now()))
            db().execute("UPDATE questions SET qid=? WHERE id=?", (new_qid(cur.lastrowid), cur.lastrowid))
            db().commit()
            flash("Frage gespeichert. Sie kommt ab dem nächsten Fragebogen vor.", "ok")
            if request.form.get("weitere"):
                return redirect(qurl("verwaltung/fragen/neu") + "?thema=" + quote(form["topic"]))
            return redirect(qurl("verwaltung/fragen") + "#alle")
    return render_template("admin_frage.html", mode="neu", qid=None, kind="custom", hidden=False, edited=False, form=form,
                           errors=errors, reports=[], topics=quiz_topics(), reasons=REASONS, author=None, sub=None,
                           lits=lit_choices(), prio=PRIO)


@qz.route("/verwaltung/fragen/frage/<qid>", methods=["GET", "POST"])
@quiz_gate("autor", board_free=True)
def admin_question_edit(qid):
    q, kind, row, hidden = find_question(qid)
    if not q:
        abort(404)
    tn, lit = topic_names(), literature()
    form, errors = empty_question_form(q), []
    back = redirect(qurl("verwaltung/fragen"))
    if request.method == "POST":
        action = request.form.get("aktion")
        note = clean(request.form.get("note"), 300) or None
        if action == "speichern":
            form, errors = read_question_form(request.form, tn, lit)
            if not errors:
                a, m = stored_answers(form)
                if kind == "builtin":
                    db().execute("INSERT INTO qedits(quiz_id,qid,topic,q,a,m,e,hidden,updated_by,updated_at) "
                                 "VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(quiz_id,qid) DO UPDATE SET topic=excluded.topic, "
                                 "q=excluded.q, a=excluded.a, m=excluded.m, e=excluded.e, updated_by=excluded.updated_by, "
                                 "updated_at=excluded.updated_at",
                                 (g.quiz["id"], qid, form["topic"], form["q"], a, m, form["e"], int(hidden), g.user["id"], now()))
                else:
                    _save_custom(qid, form)
                if request.form.get("meldungen"):
                    resolve_reports(qid, note or "Frage überarbeitet")
                db().commit()
                flash("Frage gespeichert. Sie gilt ab dem nächsten Fragebogen.", "ok")
                return back
        elif action in ("ausblenden", "einblenden"):
            hide = action == "ausblenden"
            if kind == "builtin":
                db().execute("INSERT INTO qedits(quiz_id,qid,hidden,updated_by,updated_at) VALUES(?,?,?,?,?) "
                             "ON CONFLICT(quiz_id,qid) DO UPDATE SET hidden=excluded.hidden, updated_by=excluded.updated_by, "
                             "updated_at=excluded.updated_at", (g.quiz["id"], qid, int(hide), g.user["id"], now()))
            else:
                db().execute("UPDATE questions SET status=? WHERE qid=? AND quiz_id=?", ("versteckt" if hide else "frei", qid,
                                                                                       g.quiz["id"]))
            if hide:
                resolve_reports(qid, note or "Frage ausgeblendet")
            db().commit()
            flash("Frage ausgeblendet. Sie kommt in keinem Fragebogen mehr vor." if hide else "Frage wieder eingeblendet.", "ok")
            return back
        elif action == "loeschen" and kind == "custom" and not g.quiz["pack"]:
            resolve_reports(qid, "Frage gelöscht")
            db().execute("DELETE FROM questions WHERE qid=? AND quiz_id=?", (qid, g.quiz["id"]))
            db().commit()
            flash("Frage gelöscht.", "ok")
            return back
        elif action == "original" and kind == "builtin":
            db().execute("UPDATE qedits SET topic=NULL, q=NULL, a=NULL, m=NULL, e=NULL, updated_by=?, updated_at=? "
                         "WHERE quiz_id=? AND qid=?", (g.user["id"], now(), g.quiz["id"], qid))
            db().execute("DELETE FROM qedits WHERE quiz_id=? AND qid=? AND hidden=0", (g.quiz["id"], qid))
            db().commit()
            flash("Originalfassung wiederhergestellt.", "ok")
            return redirect(qurl(f"verwaltung/fragen/frage/{qid}"))
    reports = db().execute("SELECT r.*, u.first_name, u.last_name FROM reports r LEFT JOIN users u ON u.id=r.user_id "
                           "WHERE r.quiz_id=? AND r.qid=? ORDER BY r.status='offen' DESC, r.created_at DESC LIMIT 30",
                           (g.quiz["id"], qid)).fetchall()
    edited = kind == "builtin" and row is not None and row["q"] is not None
    author = None
    if kind == "custom" and row["author_id"]:
        author = db().execute("SELECT first_name, last_name FROM users WHERE id=?", (row["author_id"],)).fetchone()
    return render_template("admin_frage.html", mode="frage", qid=qid, kind=kind, hidden=hidden, edited=edited, form=form,
                           errors=errors, reports=reports, topics=quiz_topics(), reasons=REASONS, author=author, sub=None,
                           lits=lit_choices() if kind == "custom" else [], prio=PRIO)


@qz.route("/verwaltung/fragen/einreichung/<int:sid>", methods=["GET", "POST"])
@quiz_gate("autor", board_free=True)
def admin_submission(sid):
    row = db().execute("SELECT * FROM questions WHERE id=? AND quiz_id=?", (sid, g.quiz["id"])).fetchone()
    if not row:
        abort(404)
    if row["status"] != "offen":
        return redirect(qurl(f"verwaltung/fragen/frage/{row['qid']}") if row["qid"] else qurl("verwaltung/fragen"))
    tn, lit = topic_names(), literature()
    form = {"topic": row["topic"], "q": row["q"], "a": json.loads(row["a"]), "e": row["e"], "source": row["source"] or "",
            "ok": [i < (row["m"] or 1) for i in range(4)], "k": row["k"] or "", "p": row["p"]}
    errors = []
    if request.method == "POST":
        action = request.form.get("aktion")
        note = clean(request.form.get("note"), 300) or None
        if action == "ablehnen":
            db().execute("UPDATE questions SET status='abgelehnt', note=?, reviewed_by=?, reviewed_at=? WHERE id=?",
                         (note, g.user["id"], now(), sid))
            db().commit()
            flash("Frage abgelehnt.", "ok")
            return redirect(qurl("verwaltung/fragen"))
        form, errors = read_question_form(request.form, tn, lit)
        if not errors:
            a, m = stored_answers(form)
            if action == "freigeben":
                db().execute("UPDATE questions SET topic=?, q=?, a=?, m=?, e=?, source=?, k=?, p=?, status='frei', qid=?, note=?, "
                             "reviewed_by=?, reviewed_at=? WHERE id=?",
                             (form["topic"], form["q"], a, m, form["e"], form["source"] or None, form["k"] or None, form["p"],
                              new_qid(sid), note, g.user["id"], now(), sid))
                flash("Frage freigegeben. Sie kommt ab jetzt im Quiz vor.", "ok")
            else:
                db().execute("UPDATE questions SET topic=?, q=?, a=?, m=?, e=?, source=?, k=?, p=? WHERE id=?",
                             (form["topic"], form["q"], a, m, form["e"], form["source"] or None, form["k"] or None, form["p"], sid))
                flash("Änderungen gespeichert, die Frage ist noch nicht freigegeben.", "ok")
            db().commit()
            return redirect(qurl("verwaltung/fragen") if action == "freigeben" else qurl(f"verwaltung/fragen/einreichung/{sid}"))
    author = db().execute("SELECT u.first_name, u.last_name, m.grp FROM users u LEFT JOIN quiz_members m ON m.user_id=u.id "
                          "AND m.quiz_id=? WHERE u.id=?", (g.quiz["id"], row["author_id"])).fetchone() if row["author_id"] else None
    return render_template("admin_frage.html", mode="einreichung", sub=row, form=form, errors=errors, topics=quiz_topics(),
                           reasons=REASONS, author=author, qid=None, kind="custom", hidden=False, edited=False, reports=[],
                           lits=lit_choices(), prio=PRIO)


@qz.post("/verwaltung/fragen/meldungen/<qid>/erledigt")
@quiz_gate("autor", board_free=True)
def admin_reports_done(qid):
    resolve_reports(qid, clean(request.form.get("note"), 300) or "ohne Änderung erledigt")
    db().commit()
    flash("Meldungen als erledigt markiert.", "ok")
    return redirect(qurl("verwaltung/fragen") + "#meldungen")


IMPORT_MAX = 500


@qz.post("/verwaltung/fragen/import")
@quiz_gate("autor", board_free=True)
def admin_questions_import():
    """Fragen aus JSON übernehmen (Format wie in quiz.js: t, q, a, m, e, k, p). Unbekannte Themen werden angelegt."""
    back = redirect(qurl("verwaltung/fragen") + "#import")
    if g.quiz["pack"]:
        flash("Die eingebauten Fragen dieses Quiz kommen aus dem Quiz-Paket.", "err")
        return back
    raw = request.form.get("json") or ""
    f = request.files.get("datei")
    if f and f.filename:
        raw = f.read(2_000_000).decode("utf-8", "replace")
    try:
        items = json.loads(raw)
    except json.JSONDecodeError as e:
        flash(f"Das ist kein gültiges JSON (Zeile {e.lineno}): {e.msg}", "err")
        return back
    if isinstance(items, dict):
        items = items.get("fragen") or items.get("questions") or []
    if not isinstance(items, list) or not items:
        flash("Erwartet wird eine Liste von Fragen, z. B. [{\"t\": \"Thema\", \"q\": \"…\", \"a\": [\"richtig\", \"falsch\", "
              "\"falsch\", \"falsch\"], \"e\": \"Erklärung\"}].", "err")
        return back
    if len(items) > IMPORT_MAX:
        flash(f"Höchstens {IMPORT_MAX} Fragen auf einmal.", "err")
        return back
    tn = topic_names()
    by_name = {v.casefold(): k for k, v in tn.items()}
    lit = literature()
    new_topics, rows, errors = {}, [], []
    for n, it in enumerate(items, 1):
        if not isinstance(it, dict):
            errors.append(f"Frage {n}: kein Objekt")
            continue
        t = clean(str(it.get("t") or it.get("topic") or it.get("thema") or ""), 60)
        tid = t if t in tn else by_name.get(t.casefold()) or new_topics.get(t.casefold())
        if not tid and t:
            tid = topic_id(t, set(tn) | set(new_topics.values()))
            new_topics[t.casefold()] = tid
            tn[tid] = t
        a = it.get("a")
        m = it.get("m") or 1
        form = {"topic": tid or "", "q": str(it.get("q") or ""), "e": str(it.get("e") or ""), "source": str(it.get("source") or ""),
                "k": str(it.get("k") or ""), "p": str(it.get("p") or ""), "okform": "1"}
        if isinstance(a, list) and len(a) == 4 and isinstance(m, int) and 1 <= m <= 3:
            for i in range(4):
                form[f"a{i}"] = str(a[i])
                if i < m:
                    form[f"ok{i}"] = "1"
        else:
            errors.append(f"Frage {n}: „a“ muss genau 4 Antworten haben, die richtige(n) zuerst; „m“ = Zahl der richtigen (1–3).")
            continue
        d, errs = read_question_form(form, tn, lit)
        if errs:
            errors.append(f"Frage {n}: " + " ".join(errs))
        else:
            rows.append(d)
    if errors:
        flash("Nichts importiert. " + " · ".join(errors[:8]) + (f" · (und {len(errors) - 8} weitere)" if len(errors) > 8 else ""), "err")
        return back
    base_sort = db().execute("SELECT IFNULL(MAX(sort),0) FROM quiz_topics WHERE quiz_id=?", (g.quiz["id"],)).fetchone()[0]
    for i, (name_cf, tid) in enumerate(new_topics.items(), 1):
        db().execute("INSERT INTO quiz_topics(quiz_id,tid,name,sort) VALUES(?,?,?,?)", (g.quiz["id"], tid, tn[tid], base_sort + i))
    for d in rows:
        a, m = stored_answers(d)
        cur = db().execute("INSERT INTO questions(quiz_id,status,topic,q,a,m,e,source,k,p,author_id,created_at) "
                           "VALUES(?,'frei',?,?,?,?,?,?,?,?,?,?)",
                           (g.quiz["id"], d["topic"], d["q"], a, m, d["e"], d["source"] or None, d["k"] or None, d["p"],
                            g.user["id"], now()))
        db().execute("UPDATE questions SET qid=? WHERE id=?", (new_qid(cur.lastrowid), cur.lastrowid))
    db().commit()
    flash(f"{len(rows)} {'Frage' if len(rows) == 1 else 'Fragen'} importiert" +
          (f", {len(new_topics)} neue Themen angelegt." if new_topics else "."), "ok")
    return redirect(qurl("verwaltung/fragen") + "#alle")


@qz.get("/verwaltung/fragen/export")
@quiz_gate("autor", board_free=True)
def admin_questions_export():
    tn = topic_names()
    out = []
    for q in bank(with_hidden=True):
        item = {"id": q["id"], "t": tn.get(q["t"], q["t"]), "q": q["q"], "a": q["a"], "e": q["e"]}
        for k in ("m", "k", "p"):
            if q.get(k):
                item[k] = q[k]
        if q.get("hidden"):
            item["ausgeblendet"] = True
        out.append(item)
    resp = make_response(json.dumps(out, ensure_ascii=False, indent=1))
    resp.headers["Content-Type"] = "application/json; charset=utf-8"
    resp.headers["Content-Disposition"] = f'attachment; filename="fragen-{g.quiz["slug"]}.json"'
    return resp


# ------------------------------------------------------------------ Rangliste (pro Quiz, freiwillig)
def safe_next(target, default="/"):
    t = target or ""
    return t if t.startswith("/") and not t.startswith("//") and "\\" not in t else default


def set_board(choice):
    db().execute("UPDATE quiz_members SET board=?, board_at=? WHERE quiz_id=? AND user_id=?",
                 (choice, now(), g.quiz["id"], g.user["id"]))
    db().execute("UPDATE users SET board=?, board_at=? WHERE id=?", (choice, now(), g.user["id"]))
    db().commit()


@qz.route("/rangliste/frage", methods=["GET", "POST"])
@quiz_gate(board_free=True)
def board_ask():
    nxt = safe_next(request.values.get("weiter"), qurl(""))
    if g.member is None or not g.quiz["board_on"]:
        return redirect(nxt)
    if request.method == "POST":
        choice = request.form.get("board")
        if choice in ("1", "0"):
            set_board(int(choice))
            if choice == "1":
                flash("Du bist jetzt auf der Rangliste. Wenn du magst, lade hier noch ein Profilbild hoch.", "ok")
                return redirect("/konto#profilbild")
            flash("Alles klar, du bist nicht auf der Rangliste. Das kannst du jederzeit ändern.", "ok")
            return redirect(nxt)
    return render_template("rangliste_frage.html", weiter=nxt, again=g.member["board"] is not None)


@qz.post("/rangliste/teilnahme")
@quiz_gate(board_free=True)
def board_toggle():
    choice = request.form.get("board")
    if choice in ("1", "0") and g.member is not None:
        set_board(int(choice))
        flash("Du bist jetzt auf der Rangliste." if choice == "1" else "Du bist nicht mehr auf der Rangliste.", "ok")
    return redirect(safe_next(request.form.get("weiter"), qurl("rangliste")))


def short_name(first, last):
    return f"{first.split()[0]} {last.strip()[:1]}." if last else first


def board_rows(grp=None):
    q = ("SELECT u.id, u.first_name, u.last_name, m.grp, m.answered, u.avatar_at, u.avatar_anim "
         "FROM quiz_members m JOIN users u ON u.id=m.user_id WHERE m.quiz_id=? AND m.board=1 AND u.active=1 AND " + MFA_READY_SQL)
    args = [g.quiz["id"]]
    if grp:
        q += " AND m.grp=?"
        args.append(grp)
    rows = [dict(r) for r in db().execute(q, args)]
    total = question_count()
    for r in rows:
        r["done"] = done_count(r["id"])
    rows.sort(key=lambda r: (-r["done"], -r["answered"], r["first_name"].lower(), r["last_name"].lower()))
    rank, prev = 0, None
    for i, r in enumerate(rows):
        key = (r["done"], r["answered"])
        if key != prev:
            rank, prev = i + 1, key
        r["rank"] = rank
        r["name"] = short_name(r["first_name"], r["last_name"])
        r["pct"] = round(100 * min(r["done"], total) / total) if total else 0
    return rows


@qz.get("/rangliste")
@quiz_gate()
def board():
    if not g.quiz["board_on"]:
        return deny("Dieses Quiz hat keine Rangliste.", "Keine Rangliste")
    count = db().execute("SELECT COUNT(*) FROM quiz_members m JOIN users u ON u.id=m.user_id WHERE m.quiz_id=? AND m.board=1 "
                         "AND u.active=1 AND " + MFA_READY_SQL, (g.quiz["id"],)).fetchone()[0]
    if g.member is None or g.member["board"] != 1:
        return render_template("rangliste.html", locked=True, count=count)
    mine = g.member["grp"] or ""
    grp = request.args.get("gruppe", "")
    grp = mine if grp and grp == mine else ""
    rows = board_rows(grp or None)
    top = rows[:3]
    for i, r in enumerate(top):
        r["place"] = i + 1
    podium = [top[i] for i in (1, 0, 2) if i < len(top)]   # Treppchen: 2 – 1 – 3
    me = next((r for r in rows if r["id"] == g.user["id"]), None)
    return render_template("rangliste.html", locked=False, rows=rows, podium=podium, me=me, grp=grp, mine=mine, count=count)


# ------------------------------------------------------------------ Quiz-Verwaltung (Quiz-Admins; Autoren nur Fragen/Literatur)
TOPIC_ID_RE = re.compile(r"^[a-z][a-z0-9]{0,23}$")


def topic_id(name, taken):
    base = re.sub(r"[^a-z0-9]", "", _k_slug(name).replace("-", ""))[:20] or "thema"
    base = base if base[0].isalpha() else "t" + base
    tid, n = base, 2
    while tid in taken:
        tid, n = f"{base}{n}", n + 1
    return tid


def quiz_invites():
    return db().execute("SELECT * FROM invites WHERE quiz_id=? AND kind<>'reset' AND revoked=0 AND expires_at>? "
                        "AND (max_uses IS NULL OR uses<max_uses) ORDER BY created_at DESC", (g.quiz["id"], now())).fetchall()


@qz.get("/verwaltung")
@quiz_gate("autor", board_free=True)
def quiz_admin():
    q0 = g.quiz
    members = db().execute(
        "SELECT m.*, u.first_name, u.last_name, u.username, u.active, u.avatar_at, u.avatar_anim, u.last_login, "
        "(SELECT COUNT(*) FROM progress p WHERE p.user_id=m.user_id AND p.quiz_id=m.quiz_id AND p.result=1) AS done "
        "FROM quiz_members m JOIN users u ON u.id=m.user_id WHERE m.quiz_id=? "
        "ORDER BY CASE m.role WHEN 'admin' THEN 0 WHEN 'autor' THEN 1 ELSE 2 END, u.last_name COLLATE NOCASE, "
        "u.first_name COLLATE NOCASE", (q0["id"],)).fetchall()
    invites = quiz_invites() if qcan("admin") else []
    new_id = request.args.get("neu", type=int)
    links = {i["id"]: invite_link(i) for i in invites}
    qrs = {i["id"]: qr_data_uri(links[i["id"]]) for i in invites if i["kind"] == "group"}
    groups = sorted({m["grp"] for m in members if m["grp"]})
    tcount = {}
    for q in bank():
        tcount[q["t"]] = tcount.get(q["t"], 0) + 1
    lit = literature()
    return render_template("quiz_admin.html", members=members, invites=invites, links=links, qrs=qrs, new_id=new_id,
                           days=INVITE_DAYS, groups=groups, topics=quiz_topics(), tcount=tcount, nq=question_count(),
                           nreview=review_count(), nlit=len(lit["list"]), owner=quiz_owner(q0),
                           admins=sum(1 for m in members if m["role"] == "admin"))


@qz.post("/verwaltung/einstellungen")
@quiz_gate("admin", board_free=True)
def quiz_settings():
    q0, f = g.quiz, request.form
    title = clean(f.get("title"), 80)
    if len(title) < 3:
        flash("Der Titel braucht mindestens 3 Zeichen.", "err")
        return redirect(qurl("verwaltung") + "#einstellungen")
    accent = f.get("accent") if f.get("accent") in ACCENTS else q0["accent"]
    vis = "gelistet" if f.get("visibility") == "gelistet" and not q0["pack"] else "privat"
    db().execute("UPDATE quizzes SET title=?, subtitle=?, descr=?, accent=?, visibility=?, lit_name=?, board_on=?, submit_on=? "
                 "WHERE id=?", (title, clean(f.get("subtitle"), 120) or None, (f.get("descr") or "").strip()[:600] or None,
                                accent, vis, clean(f.get("lit_name"), 40) or None, 1 if f.get("board_on") else 0,
                                1 if f.get("submit_on") else 0, q0["id"]))
    db().commit()
    flash("Einstellungen gespeichert.", "ok")
    return redirect(qurl("verwaltung") + "#einstellungen")


@qz.post("/verwaltung/themen")
@quiz_gate("autor", board_free=True)
def quiz_topics_edit():
    q0 = g.quiz
    back = redirect(qurl("verwaltung") + "#themen")
    if q0["pack"]:
        flash("Die Themen dieses Quiz kommen aus dem Quiz-Paket.", "err")
        return back
    action = request.form.get("aktion")
    tn = topic_names()
    if action == "neu":
        name = clean(request.form.get("name"), 60)
        if len(name) < 2:
            flash("Bitte einen Namen für das Thema angeben.", "err")
        elif name.casefold() in {v.casefold() for v in tn.values()}:
            flash("Dieses Thema gibt es schon.", "err")
        elif len(tn) >= 40:
            flash("Höchstens 40 Themen pro Quiz.", "err")
        else:
            srt = db().execute("SELECT IFNULL(MAX(sort),0)+1 FROM quiz_topics WHERE quiz_id=?", (q0["id"],)).fetchone()[0]
            db().execute("INSERT INTO quiz_topics(quiz_id,tid,name,sort) VALUES(?,?,?,?)", (q0["id"], topic_id(name, set(tn)), name, srt))
            db().commit()
            flash(f"Thema „{name}“ angelegt.", "ok")
        return back
    tid = request.form.get("tid", "")
    if tid not in tn:
        abort(404)
    if action == "umbenennen":
        name = clean(request.form.get("name"), 60)
        if len(name) >= 2:
            db().execute("UPDATE quiz_topics SET name=? WHERE quiz_id=? AND tid=?", (name, q0["id"], tid))
            db().commit()
            flash("Thema umbenannt.", "ok")
    elif action in ("hoch", "runter"):
        ids = [t["id"] for t in quiz_topics()]
        i = ids.index(tid)
        j = i - 1 if action == "hoch" else i + 1
        if 0 <= j < len(ids):
            ids[i], ids[j] = ids[j], ids[i]
            for n, x in enumerate(ids):
                db().execute("UPDATE quiz_topics SET sort=? WHERE quiz_id=? AND tid=?", (n, q0["id"], x))
            db().commit()
    elif action == "loeschen":
        used = db().execute("SELECT COUNT(*) FROM questions WHERE quiz_id=? AND topic=? AND status<>'abgelehnt'",
                            (q0["id"], tid)).fetchone()[0]
        if used:
            flash(f"Das Thema hat noch {used} {'Frage' if used == 1 else 'Fragen'}. Verschiebe oder lösche sie zuerst.", "err")
        else:
            db().execute("DELETE FROM quiz_topics WHERE quiz_id=? AND tid=?", (q0["id"], tid))
            db().commit()
            flash("Thema gelöscht.", "ok")
    return back


@qz.post("/verwaltung/status")
@quiz_gate("admin", board_free=True)
def quiz_status():
    q0, action = g.quiz, request.form.get("aktion")
    back = redirect(qurl("verwaltung"))
    if q0["pack"] and action in ("entwurf", "archivieren"):
        flash("Ein Quiz aus einem Quiz-Paket bleibt freigeschaltet.", "err")
        return back
    if action == "freischalten":
        if not is_creator():
            flash("Freischalten dürfen nur Quiz-Creator. Beantrage die Freischaltung.", "err")
        elif not quiz_topics() or not question_count():
            flash("Lege vor dem Freischalten mindestens ein Thema und eine Frage an.", "err")
        else:
            db().execute("UPDATE quizzes SET status='frei', published_at=?, published_by=?, requested_at=NULL WHERE id=?",
                         (now(), g.user["id"], q0["id"]))
            db().commit()
            flash("Das Quiz ist freigeschaltet. Jetzt kannst du Leute einladen.", "ok")
            return redirect(qurl("verwaltung") + "#einladen")
    elif action == "beantragen" and q0["status"] in ("entwurf", "archiviert"):
        if not quiz_topics() or not question_count():
            flash("Lege vor dem Antrag mindestens ein Thema und eine Frage an.", "err")
        else:
            db().execute("UPDATE quizzes SET status='beantragt', requested_at=?, request_note=? WHERE id=?",
                         (now(), (request.form.get("note") or "").strip()[:500] or None, q0["id"]))
            db().commit()
            flash("Freischaltung beantragt. Ein Quiz-Creator oder die Verwaltung schaut es sich an.", "ok")
    elif action == "antrag_zurueck" and q0["status"] == "beantragt":
        db().execute("UPDATE quizzes SET status='entwurf', requested_at=NULL WHERE id=?", (q0["id"],))
        db().commit()
        flash("Antrag zurückgezogen.", "ok")
    elif action == "entwurf" and q0["status"] in ("frei", "archiviert", "beantragt"):
        db().execute("UPDATE quizzes SET status='entwurf' WHERE id=?", (q0["id"],))
        db().commit()
        flash("Das Quiz ist wieder ein Entwurf. Mitglieder sehen es erst nach erneuter Freischaltung.", "ok")
    elif action == "archivieren" and q0["status"] == "frei":
        db().execute("UPDATE quizzes SET status='archiviert' WHERE id=?", (q0["id"],))
        db().commit()
        flash("Quiz archiviert. Mitglieder sehen es nicht mehr; Fragen und Lernstände bleiben erhalten.", "ok")
    return back


@qz.post("/verwaltung/einladung")
@quiz_gate("admin", board_free=True)
def quiz_invite():
    q0 = g.quiz
    back = redirect(qurl("verwaltung") + "#einladen")
    if q0["status"] != "frei":
        flash("Einladen geht erst, wenn das Quiz freigeschaltet ist.", "err")
        return back
    kind = request.form.get("kind")
    label = clean(request.form.get("label"), 80) or None
    grp = clean(request.form.get("grp"), 60) or None
    role = "autor" if request.form.get("qrole") == "autor" else "mitglied"
    try:
        days = int(request.form.get("days", 7))
    except ValueError:
        days = 7
    days = days if days in INVITE_DAYS else 7
    if kind == "single":
        max_uses = 1
    elif kind == "group":
        if not grp:
            flash("Für einen Gruppenlink bitte einen Gruppennamen angeben, z. B. den Lehrgang.", "err")
            return back
        mu = request.form.get("max_uses", "").strip()
        max_uses = int(mu) if mu.isdigit() and 0 < int(mu) <= 500 else None
    else:
        abort(400)
    cur = db().execute("INSERT INTO invites(token,kind,label,grp,role,max_uses,expires_at,created_by,created_at,quiz_id,qrole) "
                       "VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                       (secrets.token_urlsafe(24), kind, label, grp, "user", max_uses, now() + days * 86400, g.user["id"], now(),
                        q0["id"], role))
    db().commit()
    return redirect(qurl("verwaltung") + f"?neu={cur.lastrowid}#einladungen")


@qz.post("/verwaltung/einladung/<int:iid>/zurueckziehen")
@quiz_gate("admin", board_free=True)
def quiz_invite_revoke(iid):
    db().execute("UPDATE invites SET revoked=1 WHERE id=? AND quiz_id=?", (iid, g.quiz["id"]))
    db().commit()
    flash("Link zurückgezogen, er funktioniert nicht mehr.", "ok")
    return redirect(qurl("verwaltung") + "#einladungen")


@qz.post("/verwaltung/mitglied")
@quiz_gate("admin", board_free=True)
def quiz_member():
    q0, f = g.quiz, request.form
    back = redirect(qurl("verwaltung") + "#mitglieder")
    if f.get("aktion") == "hinzufuegen":
        u = db().execute("SELECT * FROM users WHERE username=?", (clean(f.get("username"), 64).lower(),)).fetchone()
        role = f.get("qrole") if f.get("qrole") in QROLES else "mitglied"
        if not u or not u["active"]:
            flash("Kein aktives Konto mit diesem Benutzernamen gefunden.", "err")
        elif q0["status"] != "frei" and role == "mitglied":
            flash("Solange das Quiz ein Entwurf ist, kannst du nur Autoren oder Admins hinzufügen.", "err")
        elif membership(q0["id"], u["id"]):
            flash(f"{u['first_name']} {u['last_name']} ist schon dabei.", "warn")
        else:
            join_quiz(q0["id"], u["id"], role, clean(f.get("grp"), 60) or None, invited_by=g.user["id"])
            db().commit()
            flash(f"{u['first_name']} {u['last_name']} ist jetzt {QROLES[role]}.", "ok")
        return back
    uid = f.get("uid", type=int)
    m = membership(q0["id"], uid) if uid else None
    if not m:
        abort(404)
    admins = db().execute("SELECT COUNT(*) FROM quiz_members WHERE quiz_id=? AND role='admin'", (q0["id"],)).fetchone()[0]
    if f.get("aktion") == "entfernen":
        if m["role"] == "admin" and admins <= 1:
            flash("Der letzte Quiz-Admin kann nicht entfernt werden.", "err")
        else:
            db().execute("DELETE FROM quiz_members WHERE quiz_id=? AND user_id=?", (q0["id"], uid))
            db().commit()
            flash("Aus dem Quiz entfernt. Das Konto selbst bleibt bestehen.", "ok")
        return back
    role = f.get("qrole") if f.get("qrole") in QROLES else m["role"]
    if m["role"] == "admin" and role != "admin" and admins <= 1:
        flash("Das Quiz braucht mindestens einen Quiz-Admin.", "err")
        return back
    db().execute("UPDATE quiz_members SET role=?, grp=? WHERE quiz_id=? AND user_id=?",
                 (role, clean(f.get("grp"), 60) or None, q0["id"], uid))
    db().commit()
    flash("Gespeichert.", "ok")
    return back


@qz.post("/verwaltung/loeschen")
@quiz_gate("admin", board_free=True)
def quiz_delete():
    q0 = g.quiz
    if q0["pack"]:
        flash("Ein Quiz aus einem Quiz-Paket kann nicht gelöscht werden.", "err")
        return redirect(qurl("verwaltung"))
    if (request.form.get("bestaetigung") or "").strip().lower() != q0["slug"]:
        flash(f"Zum Löschen bitte das Kürzel „{q0['slug']}“ eintippen.", "err")
        return redirect(qurl("verwaltung") + "#loeschen")
    for t in ("progress", "quizstate", "qedits", "reports", "questions", "invites"):
        db().execute(f"DELETE FROM {t} WHERE quiz_id=?", (q0["id"],))
    db().execute("DELETE FROM quizzes WHERE id=?", (q0["id"],))
    db().commit()
    _lit_cache.clear()
    flash(f"Das Quiz „{q0['title']}“ wurde gelöscht.", "ok")
    return redirect("/")


# ------------------------------------------------------------------ Freischaltung (Quiz-Creator und Verwaltung)
@app.get("/freischaltung")
@need("full")
def creator_requests():
    if not is_creator():
        return deny("Freischalten dürfen nur Quiz-Creator. Die Plattform-Verwaltung kann dir dieses Recht geben.")
    rows = db().execute("SELECT q.*, u.first_name, u.last_name, (SELECT COUNT(*) FROM quiz_topics t WHERE t.quiz_id=q.id) AS ntop, "
                        "(SELECT COUNT(*) FROM lit_sections s WHERE s.quiz_id=q.id) AS nlit FROM quizzes q "
                        "LEFT JOIN users u ON u.id=q.owner_id WHERE q.status='beantragt' ORDER BY q.requested_at").fetchall()
    items = [{"q": r, "nq": question_count(r)} for r in rows]
    return render_template("freischaltung.html", items=items)


@app.post("/freischaltung/<int:qid>")
@need("full")
def creator_decide(qid):
    if not is_creator():
        return deny("Freischalten dürfen nur Quiz-Creator.")
    q = db().execute("SELECT * FROM quizzes WHERE id=? AND status='beantragt'", (qid,)).fetchone()
    if not q:
        flash("Dieser Antrag ist schon erledigt.", "warn")
        return redirect("/freischaltung")
    if request.form.get("aktion") == "freischalten":
        db().execute("UPDATE quizzes SET status='frei', published_at=?, published_by=?, requested_at=NULL, request_note=? "
                     "WHERE id=?", (now(), g.user["id"], clean(request.form.get("note"), 300) or None, qid))
        flash(f"„{q['title']}“ ist freigeschaltet.", "ok")
    else:
        db().execute("UPDATE quizzes SET status='entwurf', requested_at=NULL, request_note=? WHERE id=?",
                     ("Zurückgegeben: " + (clean(request.form.get("note"), 300) or "ohne Begründung"), qid))
        flash(f"„{q['title']}“ geht als Entwurf zurück an die Quiz-Admins.", "ok")
    db().commit()
    return redirect("/freischaltung")


# ------------------------------------------------------------------ Quiz-Börse: Startseite und Quiz anlegen
def portal_cards(rows):
    out = []
    for q in rows:
        d = dict(q)
        d["nq"] = question_count(q)
        d["done"] = done_count(g.user["id"], q) if d["nq"] else 0
        d["pct"] = round(100 * min(d["done"], d["nq"]) / d["nq"]) if d["nq"] else 0
        out.append(d)
    return out


@app.get("/")
@need("full")
def portal():
    uid = g.user["id"]
    mine = db().execute("SELECT q.*, m.role AS mrole, m.grp AS mgrp FROM quiz_members m JOIN quizzes q ON q.id=m.quiz_id "
                        "WHERE m.user_id=? AND (q.status='frei' OR m.role IN ('autor','admin')) "
                        "ORDER BY q.status<>'frei', q.title COLLATE NOCASE", (uid,)).fetchall()
    found = db().execute("SELECT q.*, (SELECT COUNT(*) FROM quiz_members x WHERE x.quiz_id=q.id) AS nmem FROM quizzes q "
                         "WHERE q.status='frei' AND q.visibility='gelistet' AND NOT EXISTS (SELECT 1 FROM quiz_members m "
                         "WHERE m.quiz_id=q.id AND m.user_id=?) ORDER BY q.published_at DESC", (uid,)).fetchall()
    requests_n = db().execute("SELECT COUNT(*) FROM quizzes WHERE status='beantragt'").fetchone()[0] if is_creator() else 0
    return render_template("portal.html", mine=portal_cards(mine), found=portal_cards(found), requests_n=requests_n)


@app.route("/quiz/neu", methods=["GET", "POST"])
@need("full")
def quiz_new():
    form, errors = {"accent": "blau", "topics": ""}, []
    if request.method == "POST":
        f = request.form
        form = {"title": clean(f.get("title"), 80), "subtitle": clean(f.get("subtitle"), 120),
                "descr": (f.get("descr") or "").strip()[:600], "slug": clean(f.get("slug"), 40).lower(),
                "accent": f.get("accent") if f.get("accent") in ACCENTS else "blau", "topics": (f.get("topics") or "")[:2000]}
        if len(form["title"]) < 3:
            errors.append("Der Titel braucht mindestens 3 Zeichen.")
        slug = form["slug"] or _k_slug(form["title"])[:32].strip("-")
        if not SLUG_RE.match(slug) or slug in RESERVED:
            errors.append("Kürzel für die Adresse: 3 bis 32 Zeichen, Kleinbuchstaben, Ziffern und Bindestrich, am Anfang ein Buchstabe.")
        elif quiz_by_slug(slug):
            errors.append(f"Das Kürzel „{slug}“ ist schon vergeben.")
        form["slug"] = slug
        names = []
        for ln in form["topics"].splitlines():
            n = clean(ln, 60)
            if len(n) >= 2 and n.casefold() not in {x.casefold() for x in names}:
                names.append(n)
        if len(names) > 40:
            errors.append("Höchstens 40 Themen.")
        drafts = db().execute("SELECT COUNT(*) FROM quizzes WHERE owner_id=? AND status IN ('entwurf','beantragt')",
                              (g.user["id"],)).fetchone()[0]
        if drafts >= 20 and not is_padmin():
            errors.append("Du hast schon 20 Entwürfe. Schalte zuerst welche frei oder lösche sie.")
        if not errors:
            cur = db().execute("INSERT INTO quizzes(slug,title,subtitle,descr,theme,accent,status,visibility,lit_name,owner_id,"
                               "created_at) VALUES(?,?,?,?,'standard',?,'entwurf','privat','Fachliteratur',?,?)",
                               (slug, form["title"], form["subtitle"] or None, form["descr"] or None, form["accent"],
                                g.user["id"], now()))
            qid = cur.lastrowid
            taken = set()
            for i, n in enumerate(names or ["Allgemein"]):
                tid = topic_id(n, taken)
                taken.add(tid)
                db().execute("INSERT INTO quiz_topics(quiz_id,tid,name,sort) VALUES(?,?,?,?)", (qid, tid, n, i))
            join_quiz(qid, g.user["id"], "admin")
            db().commit()
            flash("Dein Quiz ist angelegt, noch als Entwurf. Jetzt Fragen und Fachliteratur hinzufügen.", "ok")
            return redirect(f"/{slug}/verwaltung")
    return render_template("quiz_neu.html", form=form, errors=errors)


# ------------------------------------------------------------------ Profilbild
def make_avatar(data):
    """Bild prüfen und neu als kleines quadratisches JPEG speichern (ohne Metadaten wie GPS)."""
    try:
        from PIL import Image, ImageOps
    except ImportError:
        return None, "Bildverarbeitung fehlt auf dem Server (python3-pil)."
    Image.MAX_IMAGE_PIXELS = 50_000_000
    try:
        im = Image.open(io.BytesIO(data))
        if im.format not in ("JPEG", "PNG", "WEBP", "GIF", "MPO"):
            return None, "Bitte ein JPEG-, PNG- oder WebP-Bild hochladen."
        im.load()
        im = ImageOps.exif_transpose(im)
        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGBA")
            bg = Image.new("RGB", im.size, (255, 255, 255))
            bg.paste(im, mask=im.split()[-1])
            im = bg
        else:
            im = im.convert("RGB")
        im = ImageOps.fit(im, (AVATAR_SIZE, AVATAR_SIZE), Image.LANCZOS, centering=(0.5, 0.42))
        out = io.BytesIO()
        im.save(out, "JPEG", quality=86, optimize=True, progressive=True)
        return out.getvalue(), None
    except Exception:
        return None, "Das Bild lässt sich nicht lesen. Bitte ein anderes Foto versuchen."


class AvatarError(Exception):
    pass


def media_kind(head):
    """Dateityp an den ersten Bytes erkennen (nicht an Endung oder Browser-Angabe)."""
    if head[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if head[4:8] in (b"ftyp", b"moov", b"mdat", b"wide", b"free", b"skip"):
        return "mov"                         # MP4, MOV (iPhone), 3GP
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "matroska"                    # WebM, MKV
    return None


def _ff(args, timeout=AVATAR_JOB_TIMEOUT, **kw):
    """ffmpeg/ffprobe mit niedriger Priorität, nur lokale Dateien, ohne Tastatureingabe."""
    tool = shutil.which(args[0])
    if not tool:
        raise AvatarError("Videos können auf dem Server gerade nicht verarbeitet werden (ffmpeg fehlt).")
    cmd = ["nice", "-n", "10", tool, "-hide_banner", "-v", "error"] + args[1:]
    try:
        return subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=timeout, check=True, **kw)
    except subprocess.TimeoutExpired:
        raise AvatarError("Das Video ist zu aufwendig. Bitte ein kürzeres oder kleineres versuchen.")
    except subprocess.CalledProcessError as e:
        app.logger.warning("ffmpeg fehlgeschlagen: %s", (e.stderr or b"")[-500:].decode("utf-8", "replace"))
        raise AvatarError("Das Video lässt sich nicht lesen. Bitte ein anderes versuchen.")


def convert_video(path, demuxer):
    """Video oder GIF → MP4: quadratisch, 240 px, 15 Bilder/s, höchstens 30 s, ohne Ton und Metadaten.
    Ein Standbild entsteht hier nicht: Vorschau- und Ruhebild der Animation ist immer das hochgeladene Foto."""
    src = ["-protocol_whitelist", "file", "-f", demuxer, "-i", path]
    info = json.loads(_ff(["ffprobe"] + src[:4] + ["-show_entries", "stream=codec_type,width,height",
                                                   "-of", "json", path], timeout=60).stdout or b"{}")
    vs = [st for st in info.get("streams", []) if st.get("codec_type") == "video"]
    if not vs:
        raise AvatarError("In der Datei ist kein Video zu finden.")
    w, h = int(vs[0].get("width") or 0), int(vs[0].get("height") or 0)
    if not (16 <= w <= 8192 and 16 <= h <= 8192):
        raise AvatarError("Das Video hat ein ungewöhnliches Format. Bitte ein anderes versuchen.")
    side = "min(iw\\,ih)"
    crop = f"crop={side}:{side}:(iw-{side})/2:(ih-{side})*0.42"
    os.makedirs(UPLOAD_TMP, mode=0o700, exist_ok=True)
    out = os.path.join(UPLOAD_TMP, secrets.token_hex(8) + ".mp4")
    try:
        _ff(["ffmpeg", "-nostdin", "-threads", FF_THREADS, "-filter_threads", FF_THREADS] + src + [
            "-t", str(AVATAR_VIDEO_SECONDS), "-map", "0:v:0", "-an", "-sn", "-dn",
            "-vf", f"{crop},fps={AVATAR_VIDEO_FPS},scale={AVATAR_VIDEO_SIZE}:{AVATAR_VIDEO_SIZE}:flags=bicubic,format=yuv420p",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "31", "-maxrate", "320k", "-bufsize", "640k",
            "-profile:v", "main", "-movflags", "+faststart", "-map_metadata", "-1", "-map_chapters", "-1",
            "-f", "mp4", "-y", out])
        with open(out, "rb") as fh:
            mp4 = fh.read()
    finally:
        try:
            os.remove(out)
        except OSError:
            pass
    if not mp4 or len(mp4) > 4 * 1024 * 1024:
        raise AvatarError("Das Video lässt sich nicht verkleinern. Bitte ein anderes versuchen.")
    return mp4


try:
    CPUS = len(os.sched_getaffinity(0))
except (AttributeError, OSError):
    CPUS = os.cpu_count() or 1
FF_THREADS = str(max(1, min(4, CPUS)))                      # Kerne pro Umwandlung
_avatar_slot = threading.Semaphore(2 if CPUS >= 4 else 1)   # gleichzeitige Umwandlungen


def start_avatar_job(uid, path, demuxer, ok_at):
    def run():
        res, err = None, None
        try:
            with _avatar_slot:
                res = convert_video(path, demuxer)
        except AvatarError as e:
            err = str(e)
        except Exception:
            app.logger.exception("Profilvideo für Konto %s fehlgeschlagen", uid)
            err = "Das Video ließ sich nicht verarbeiten. Bitte ein anderes versuchen."
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
        con = sqlite3.connect(DB_PATH, timeout=30)
        try:
            con.execute("PRAGMA foreign_keys=ON")
            with con:
                row = con.execute("SELECT avatar_job, avatar FROM users WHERE id=?", (uid,)).fetchone()
                if not row or row[0] != "busy":
                    return                      # inzwischen gelöscht oder ersetzt
                if row[1] is None:              # Foto inzwischen gelöscht: Animation verwerfen
                    con.execute("UPDATE users SET avatar_job=NULL, avatar_job_at=NULL WHERE id=?", (uid,))
                    return
                if err:
                    app.logger.info("Profilvideo abgelehnt (Konto %s): %s", uid, err)
                    con.execute("UPDATE users SET avatar_job=?, avatar_job_at=? WHERE id=?", ("err:" + err, now(), uid))
                else:
                    con.execute("UPDATE users SET avatar_at=?, avatar_anim=1, avatar_job=NULL, avatar_job_at=NULL "
                                "WHERE id=?", (now(), uid))     # avatar_at neu: Browser holen die neue Animation
                    con.execute("INSERT INTO avatar_videos(user_id, mp4, created_at) VALUES(?,?,?) ON CONFLICT(user_id) "
                                "DO UPDATE SET mp4=excluded.mp4, created_at=excluded.created_at", (uid, res, ok_at))
        finally:
            con.close()
    threading.Thread(target=run, name=f"avatar-{uid}", daemon=True).start()


def avatar_job_state(u):
    """None, ("busy", None) oder ("err", Meldung). Hängt ein Auftrag zu lange (Neustart), gilt er als abgebrochen."""
    job = u["avatar_job"]
    if not job:
        return None
    if job == "busy":
        if (u["avatar_job_at"] or 0) < now() - AVATAR_JOB_TIMEOUT - 60:
            return ("err", "Die Umwandlung wurde abgebrochen. Bitte lade das Video noch einmal hoch.")
        return ("busy", None)
    return ("err", job[4:] if job.startswith("err:") else job)


def clear_avatar(uid):
    db().execute("UPDATE users SET avatar=NULL, avatar_at=NULL, avatar_ok_at=NULL, avatar_anim=NULL, avatar_job=NULL, "
                 "avatar_job_at=NULL WHERE id=?", (uid,))
    db().execute("DELETE FROM avatar_videos WHERE user_id=?", (uid,))


@app.post("/konto/profilbild")
@need("full")
def avatar_upload():
    """Feld „bild“: das Profilbild (Foto, Pflicht für alles Weitere).
    Feld „animation“: optional ein GIF oder Video, das einmal abläuft und dann wieder das Foto zeigt."""
    uid = g.user["id"]
    anim = bool(request.files.get("animation") and request.files["animation"].filename)
    f = request.files.get("animation" if anim else "bild")
    err, msg = None, None
    state = avatar_job_state(g.user)
    if not request.form.get("ok_rights"):
        err = "Bitte bestätige, dass du die Rechte daran hast und dafür haftest."
    elif not f or not f.filename:
        err = "Bitte eine Datei auswählen."
    elif anim and not g.user["avatar"]:
        err = "Lade zuerst ein Foto als Profilbild hoch. Die Animation kommt optional dazu."
    elif anim and state and state[0] == "busy":
        err = "Deine letzte Animation wird noch verarbeitet. Einen Moment bitte."
    elif too_many(f"avatar:{uid}", 20, 3600):
        err = "Zu viele Uploads in kurzer Zeit. Bitte versuch es später noch einmal."
    else:
        add_fail(f"avatar:{uid}")
        head = f.stream.read(16)
        f.stream.seek(0)
        kind = media_kind(head)
        if not anim:
            if kind in ("mov", "matroska"):
                err = "Als Profilbild bitte ein Foto wählen. Ein Video kannst du darunter als Animation hinzufügen."
            else:
                data = f.read(AVATAR_IMAGE_MAX + 1)
                if len(data) > AVATAR_IMAGE_MAX:
                    err = "Das Bild ist zu groß (höchstens 20 MB)."
                else:
                    jpg, err = make_avatar(data)       # bei einem GIF zählt das erste Bild
                    if not err:
                        # eine vorhandene Animation bleibt; avatar_at neu, damit überall das neue Foto erscheint
                        db().execute("UPDATE users SET avatar=?, avatar_at=?, avatar_ok_at=? WHERE id=?",
                                     (jpg, now(), now(), uid))
                        db().commit()
                        msg = "Profilbild gespeichert."
        elif kind not in ("gif", "mov", "matroska"):
            err = "Als Animation bitte ein GIF oder ein Video (MP4, MOV, WebM) wählen."
        else:
            os.makedirs(UPLOAD_TMP, mode=0o700, exist_ok=True)
            path = os.path.join(UPLOAD_TMP, f"u{uid}-{secrets.token_hex(8)}")
            f.save(path)
            limit = AVATAR_IMAGE_MAX if kind == "gif" else AVATAR_VIDEO_MAX
            if os.path.getsize(path) > limit:
                os.remove(path)
                err = ("Das GIF ist zu groß (höchstens 20 MB)." if kind == "gif" else
                       "Das Video ist zu groß (höchstens 95 MB). Kürze es oder nimm es in geringerer Auflösung auf.")
            elif kind == "gif" and not gif_animated(path):
                os.remove(path)
                err = "Das GIF ist nicht animiert. Lade es oben als Foto hoch."
            else:
                db().execute("UPDATE users SET avatar_job='busy', avatar_job_at=? WHERE id=?", (now(), uid))
                db().commit()
                start_avatar_job(uid, path, kind, now())
                msg = "Animation hochgeladen. Sie wird jetzt verkleinert, das dauert nur einen Moment."
    if err:
        app.logger.info("Profilbild abgelehnt (Konto %s, %s, %s): %s", uid, "Animation" if anim else "Foto",
                        (f.mimetype if f else "-"), err)
        flash(err, "err")
    else:
        flash(msg, "ok")
    if request.headers.get("X-Upload") == "1":       # Upload per Skript mit Fortschrittsanzeige
        return jsonify(next="/konto#profilbild", ok=not err)
    return redirect("/konto#profilbild")


def gif_animated(path):
    try:
        from PIL import Image
        with Image.open(path) as im:
            return getattr(im, "n_frames", 1) > 1
    except Exception:
        return True          # ffmpeg entscheidet, ob es lesbar ist


def clear_animation(uid):
    db().execute("UPDATE users SET avatar_anim=0, avatar_job=NULL, avatar_job_at=NULL, avatar_at=? "
                 "WHERE id=? AND avatar IS NOT NULL", (now(), uid))
    db().execute("DELETE FROM avatar_videos WHERE user_id=?", (uid,))


@app.post("/konto/animation/loeschen")
@need("full")
def animation_delete():
    clear_animation(g.user["id"])
    db().commit()
    flash("Animation entfernt. Dein Foto bleibt.", "ok")
    return redirect("/konto#profilbild")


@app.get("/konto/profilbild/status")
@need("full")
def avatar_status():
    st = avatar_job_state(g.user)
    return jsonify(state=st[0] if st else "done")


@app.post("/konto/profilbild/loeschen")
@need("full")
def avatar_delete():
    clear_avatar(g.user["id"])
    db().commit()
    flash("Profilbild gelöscht.", "ok")
    return redirect("/konto#profilbild")


def avatar_visible(u):
    # sichtbar für die Person selbst, die Verwaltung und für alle, die mit ihr in einem Quiz auf der Rangliste stehen
    me = g.user
    if u["id"] == me["id"] or me["role"] == "admin":
        return True
    return bool(u["active"]) and db().execute(
        "SELECT 1 FROM quiz_members a JOIN quiz_members b ON b.quiz_id=a.quiz_id JOIN quizzes q ON q.id=a.quiz_id "
        "WHERE a.user_id=? AND b.user_id=? AND a.board=1 AND b.board=1 AND q.board_on=1", (u["id"], me["id"])).fetchone() is not None


@app.get("/profilbild/<int:uid>")
@need("full")
def avatar_img(uid):
    u = db().execute("SELECT id, avatar, board, active FROM users WHERE id=?", (uid,)).fetchone()
    if not u or not u["avatar"] or not avatar_visible(u):
        abort(404)
    resp = make_response(bytes(u["avatar"]))
    resp.headers["Content-Type"] = "image/jpeg"
    return resp


@app.get("/profilbild/<int:uid>.mp4")
@need("full")
def avatar_video(uid):
    u = db().execute("SELECT u.id, u.board, u.active, v.mp4 FROM users u JOIN avatar_videos v ON v.user_id=u.id "
                     "WHERE u.id=? AND u.avatar_anim=1", (uid,)).fetchone()
    if not u or not avatar_visible(u):
        abort(404)
    data = bytes(u["mp4"])
    resp = make_response(data)
    resp.headers["Content-Type"] = "video/mp4"
    resp.headers["Accept-Ranges"] = "bytes"
    # Safari spielt Videos nur mit Teilabrufen (Range) ab
    return resp.make_conditional(request, accept_ranges=True, complete_length=len(data))


@app.errorhandler(413)
def e413(_e):
    if request.path == "/konto/profilbild":
        flash("Die Datei ist zu groß (Videos höchstens 95 MB, Bilder höchstens 20 MB).", "err")
        return redirect("/konto#profilbild")
    return render_template("message.html", title="Zu groß", text="Die gesendeten Daten sind zu groß."), 413


# ------------------------------------------------------------------ Öffentliche Seiten
@app.get("/datenschutz")
def privacy():
    return render_template("datenschutz.html", resp_name=setting("resp_name"), resp_contact=setting("resp_contact"),
                           session_days=SESSION_DAYS, smtp_host=setting("smtp_host"))


@app.get("/healthz")
def healthz():
    return "ok", 200, {"Content-Type": "text/plain"}


@app.errorhandler(403)
def e403(_e):
    return render_template("message.html", title="Kein Zugriff", text="Für diese Seite fehlen dir die Rechte."), 403


@app.errorhandler(404)
def e404(_e):
    return render_template("message.html", title="Nicht gefunden", text="Diese Seite gibt es nicht."), 404


def flashes():
    return get_flashed_messages(with_categories=True)


app.jinja_env.globals["flashes"] = flashes
app.register_blueprint(qz)            # zuletzt: /<kürzel>/… darf keine festen Pfade wie /konto überdecken

init_db()

if __name__ == "__main__":
    from waitress import serve
    serve(app, host=CONF.get("LISTEN_HOST", "127.0.0.1"), port=int(CONF.get("LISTEN_PORT", "8090")), threads=8,
          trusted_proxy="127.0.0.1", trusted_proxy_headers={"x-forwarded-proto"}, clear_untrusted_proxy_headers=True)
