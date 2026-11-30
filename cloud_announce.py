from flask import (Flask, request, render_template_string, send_from_directory, jsonify,
                   session, redirect, url_for, flash, send_file, abort, g, has_request_context)
from pathlib import Path
import os
import subprocess
import json
import time
import uuid
import re
import hashlib
import threading
import sqlite3
try:
    import psycopg
except ImportError:
    psycopg = None
import csv
import io
import shutil
import sys
from importlib.metadata import version as package_version, PackageNotFoundError
from urllib.request import Request as UrlRequest, urlopen
from urllib.error import HTTPError, URLError
from datetime import datetime, date, time as dt_time, timedelta
from functools import wraps
from zoneinfo import ZoneInfo
from werkzeug.security import generate_password_hash, check_password_hash
from concurrent.futures import ThreadPoolExecutor

app = Flask(__name__)
BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("STATION_DATA_DIR", str(BASE_DIR)))
DATA_DIR.mkdir(parents=True, exist_ok=True)

# รหัสลับของ session ต้องคงเดิมข้ามการพักระบบ / รีสตาร์ต / Deploy
# บน Render ควรกำหนด SECRET_KEY ใน Environment เสมอ
_SECRET_FILE = DATA_DIR / ".station_session_secret"
_ENV_DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
if os.environ.get("SECRET_KEY"):
    app.secret_key = os.environ["SECRET_KEY"]
elif os.environ.get("RENDER") and _ENV_DATABASE_URL:
    # Fallback ที่คงที่สำหรับ Render กรณียังไม่ได้ตั้ง SECRET_KEY
    # ใช้ค่า DATABASE_URL ซึ่งเป็นความลับใน Environment มาสร้างลายเซ็นแบบคงที่
    app.secret_key = hashlib.sha256(
        (_ENV_DATABASE_URL + "|bangphra-station-session-v3").encode("utf-8")
    ).hexdigest()
elif _SECRET_FILE.exists():
    app.secret_key = _SECRET_FILE.read_text(encoding="utf-8").strip()
else:
    app.secret_key = uuid.uuid4().hex + uuid.uuid4().hex
    try:
        _SECRET_FILE.write_text(app.secret_key, encoding="utf-8")
    except OSError:
        pass

SESSION_HOURS = max(1, int(os.environ.get("SESSION_HOURS", "24")))
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=str(os.environ.get("RENDER", "")).lower() == "true",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=SESSION_HOURS),
    SESSION_REFRESH_EACH_REQUEST=True,
)

BANGKOK_TZ = ZoneInfo("Asia/Bangkok")
DB_PATH = DATA_DIR / "station_system.db"
DATABASE_URL = _ENV_DATABASE_URL
USE_POSTGRES = bool(DATABASE_URL)
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = "postgresql://" + DATABASE_URL[len("postgres://"):]
# Supabase requires encrypted PostgreSQL connections. Add sslmode only when absent.
if USE_POSTGRES and "supabase" in DATABASE_URL and "sslmode=" not in DATABASE_URL:
    DATABASE_URL += ("&" if "?" in DATABASE_URL else "?") + "sslmode=require"

# ค่าความเสถียรฐานข้อมูล: ใช้ connection เดียวกันภายใน request แล้วปิดอย่างถูกต้อง
# ไม่ซ้อน application pool ทับ Supabase Supavisor เพื่อลด PoolTimeout
POSTGRES_CONNECT_TIMEOUT = max(5, int(os.environ.get("POSTGRES_CONNECT_TIMEOUT", "15")))
POSTGRES_CONNECT_RETRIES = max(1, int(os.environ.get("POSTGRES_CONNECT_RETRIES", "3")))
USER_SESSION_CACHE_SECONDS = max(15, int(os.environ.get("USER_SESSION_CACHE_SECONDS", "90")))
TRAIN_CACHE_SECONDS = max(0, int(os.environ.get("TRAIN_CACHE_SECONDS", "30")))

AUDIO_DIR = DATA_DIR / "audio_generated"
AUDIO_DIR.mkdir(exist_ok=True)

THAI_VOICE_OPTIONS = {
    "th-TH-PremwadeeNeural": "เสียงหญิง — ชัดเจน เป็นธรรมชาติ",
    "th-TH-NiwatNeural": "เสียงชาย — สุภาพ เป็นทางการ",
}
VOICE_NAME = os.environ.get("TTS_VOICE", "th-TH-NiwatNeural")
if VOICE_NAME not in THAI_VOICE_OPTIONS:
    VOICE_NAME = "th-TH-NiwatNeural"

# ไม่เร่งความดังหรือกดระดับเสียงมากเกินไป เพราะจะทำให้เสียงแตกและคำเพี้ยน
TTS_RATE = os.environ.get("TTS_RATE", "-10%")
TTS_VOLUME = os.environ.get("TTS_VOLUME", "+0%")
TTS_PITCH = os.environ.get("TTS_PITCH", "+0Hz")
ENGLISH_VOICE_OPTIONS = {
    "female": os.environ.get("TTS_EN_FEMALE_VOICE", "en-US-JennyNeural"),
    "male": os.environ.get("TTS_EN_MALE_VOICE", "en-US-GuyNeural"),
}
TTS_EN_RATE = os.environ.get("TTS_EN_RATE", "-8%")
TTS_EN_VOLUME = os.environ.get("TTS_EN_VOLUME", "+0%")
TTS_EN_PITCH = os.environ.get("TTS_EN_PITCH", "+0Hz")
STATION_NAME = "คลองบางพระ"
CHIME_FILENAME = "chime.mp3"

# แคชไฟล์เสียงและล็อกสำหรับป้องกันการสร้างเสียงซ้ำพร้อมกัน
_AUDIO_CACHE_LOCKS = {}
_AUDIO_CACHE_LOCKS_GUARD = threading.Lock()
_AUDIO_CLEANUP_LOCK = threading.Lock()
_LAST_AUDIO_CLEANUP = 0.0
AUDIO_CACHE_MAX_AGE = int(os.environ.get("AUDIO_CACHE_MAX_AGE", 7 * 24 * 60 * 60))
# A separate size budget for persistent MP3 files stored in Supabase (not Render disk).
# Keep this conservative on the Supabase Free database's 500 MB quota.
AUDIO_DB_CACHE_MAX_MB = max(10, min(200, int(os.environ.get("AUDIO_DB_CACHE_MAX_MB", "80"))))

# Windows Edge TTS bridge: does not alter voices, text or speed.
STATION_AGENT_TOKEN = os.environ.get("STATION_AGENT_TOKEN", "").strip()
WINDOWS_TTS_MODE = bool(STATION_AGENT_TOKEN)

# Optional Cloudflare voice generator, enabled only when both variables are set on Render.
# All pronunciation, politeness, numbers, voice and cadence preparation still happen here.
CLOUDFLARE_TTS_URL = os.environ.get("CLOUDFLARE_TTS_URL", "").strip()
TTS_SHARED_SECRET = os.environ.get("TTS_SHARED_SECRET", "").strip()
CLOUDFLARE_TTS_MODE = bool(CLOUDFLARE_TTS_URL and TTS_SHARED_SECRET)

# Leave time for a direct synthesis attempt within a normal web request.
CLOUDFLARE_TTS_TIMEOUT = max(1, float(os.environ.get("CLOUDFLARE_TTS_TIMEOUT", "8")))
DIRECT_TTS_TIMEOUT = max(1, float(os.environ.get("DIRECT_TTS_TIMEOUT", "18")))
_CLOUDFLARE_RETRY_AT = 0.0
_CLOUDFLARE_LAST_ERROR = ""
_CLOUDFLARE_RECOVERY_LOCK = threading.Lock()



# ------------------------------------------------------------
# ฐานข้อมูลตารางเดินรถ สถานีคลองบางพระ
# ------------------------------------------------------------
INBOUND_TRAINS = [
    {"label": "384 (05:30) ฉะเชิงเทรา - กรุงเทพ", "num": "384", "origin": "ชุมทางฉะเชิงเทรา", "dest": "กรุงเทพ", "time": "5 นาฬิกา 30 นาที", "next": "ป้ายหยุดรถคลองแขวงกลั่น และ สถานีคลองเปรง"},
    {"label": "380 (05:55) ฉะเชิงเทรา - กรุงเทพ", "num": "380", "origin": "ชุมทางฉะเชิงเทรา", "dest": "กรุงเทพ", "time": "5 นาฬิกา 55 นาที", "next": "ป้ายหยุดรถคลองแขวงกลั่น และ สถานีคลองเปรง"},
    {"label": "372 (06:30) ปราจีนบุรี - กรุงเทพ", "num": "372", "origin": "ปราจีนบุรี", "dest": "กรุงเทพ", "time": "6 นาฬิกา 30 นาที", "next": "ป้ายหยุดรถคลองแขวงกลั่น และ สถานีคลองเปรง"},
    {"label": "388 (07:12) ฉะเชิงเทรา - กรุงเทพ", "num": "388", "origin": "ชุมทางฉะเชิงเทรา", "dest": "กรุงเทพ", "time": "7 นาฬิกา 12 นาที", "next": "ป้ายหยุดรถคลองแขวงกลั่น และ สถานีคลองเปรง"},
    {"label": "278 (08:41) กบินทร์บุรี - กรุงเทพ", "num": "278", "origin": "กบินทร์บุรี", "dest": "กรุงเทพ", "time": "8 นาฬิกา 41 นาที", "next": "ป้ายหยุดรถคลองแขวงกลั่น และ สถานีคลองเปรง"},
    {"label": "280 (10:33) คลองลึก - กรุงเทพ", "num": "280", "origin": "ด่านพรมแดนบ้านคลองลึก", "dest": "กรุงเทพ", "time": "10 นาฬิกา 33 นาที", "next": "ป้ายหยุดรถคลองแขวงกลั่น และ สถานีคลองเปรง"},
    {"label": "368 (12:44) ฉะเชิงเทรา - กรุงเทพ", "num": "368", "origin": "ชุมทางฉะเชิงเทรา", "dest": "กรุงเทพ", "time": "12 นาฬิกา 44 นาที", "next": "ป้ายหยุดรถคลองแขวงกลั่น และ สถานีคลองเปรง"},
    {"label": "390 (14:12) ฉะเชิงเทรา - กรุงเทพ", "num": "390", "origin": "ชุมทางฉะเชิงเทรา", "dest": "กรุงเทพ", "time": "14 นาฬิกา 12 นาที", "next": "ป้ายหยุดรถคลองแขวงกลั่น และ สถานีคลองเปรง"},
    {"label": "282 (15:42) กบินทร์บุรี - กรุงเทพ", "num": "282", "origin": "กบินทร์บุรี", "dest": "กรุงเทพ", "time": "15 นาฬิกา 42 นาที", "next": "ป้ายหยุดรถคลองแขวงกลั่น และ สถานีคลองเปรง"},
    {"label": "284 (16:33) จุกเสม็ด - กรุงเทพ", "num": "284", "origin": "จุกเสม็ด", "dest": "กรุงเทพ", "time": "16 นาฬิกา 33 นาที", "next": "ป้ายหยุดรถคลองแขวงกลั่น และ สถานีคลองเปรง"},
    {"label": "276 (19:00) คลองลึก - กรุงเทพ", "num": "276", "origin": "ด่านพรมแดนบ้านคลองลึก", "dest": "กรุงเทพ", "time": "19 นาฬิกา", "next": "ป้ายหยุดรถคลองแขวงกลั่น และ สถานีคลองเปรง"},
]

OUTBOUND_TRAINS = [
    {"label": "275 (07:28) กรุงเทพ - คลองลึก", "num": "275", "origin": "กรุงเทพ", "dest": "ด่านพรมแดนบ้านคลองลึก", "time": "7 นาฬิกา 28 นาที", "next": "ป้ายหยุดรถบางเตย และ สถานีชุมทางฉะเชิงเทรา"},
    {"label": "283 (08:46) กรุงเทพ - จุกเสม็ด", "num": "283", "origin": "กรุงเทพ", "dest": "จุกเสม็ด", "time": "8 นาฬิกา 46 นาที", "next": "ป้ายหยุดรถบางเตย และ สถานีชุมทางฉะเชิงเทรา"},
    {"label": "281 (09:23) กรุงเทพ - กบินทร์บุรี", "num": "281", "origin": "กรุงเทพ", "dest": "กบินทร์บุรี", "time": "9 นาฬิกา 23 นาที", "next": "สถานีชุมทางฉะเชิงเทรา"},
    {"label": "367 (11:35) กรุงเทพ - ฉะเชิงเทรา", "num": "367", "origin": "กรุงเทพ", "dest": "ชุมทางฉะเชิงเทรา", "time": "11 นาฬิกา 35 นาที", "next": "ป้ายหยุดรถบางเตย และ สถานีชุมทางฉะเชิงเทรา"},
    {"label": "389 (13:23) กรุงเทพ - ฉะเชิงเทรา", "num": "389", "origin": "กรุงเทพ", "dest": "ชุมทางฉะเชิงเทรา", "time": "13 นาฬิกา 23 นาที", "next": "ป้ายหยุดรถบางเตย และ สถานีชุมทางฉะเชิงเทรา"},
    {"label": "279 (14:08) กรุงเทพ - คลองลึก", "num": "279", "origin": "กรุงเทพ", "dest": "ด่านพรมแดนบ้านคลองลึก", "time": "14 นาฬิกา 8 นาที", "next": "สถานีชุมทางฉะเชิงเทรา"},
    {"label": "277 (16:37) กรุงเทพ - กบินทร์บุรี", "num": "277", "origin": "กรุงเทพ", "dest": "กบินทร์บุรี", "time": "16 นาฬิกา 37 นาที", "next": "ป้ายหยุดรถบางเตย และ สถานีชุมทางฉะเชิงเทรา"},
    {"label": "379 (17:57) กรุงเทพ - ฉะเชิงเทรา", "num": "379", "origin": "กรุงเทพ", "dest": "ชุมทางฉะเชิงเทรา", "time": "17 นาฬิกา 57 นาที", "next": "ป้ายหยุดรถบางเตย และ สถานีชุมทางฉะเชิงเทรา"},
    {"label": "391 (18:17) กรุงเทพ - ฉะเชิงเทรา", "num": "391", "origin": "กรุงเทพ", "dest": "ชุมทางฉะเชิงเทรา", "time": "18 นาฬิกา 17 นาที", "next": "ป้ายหยุดรถบางเตย และ สถานีชุมทางฉะเชิงเทรา"},
    {"label": "371 (19:11) กรุงเทพ - ปราจีนบุรี", "num": "371", "origin": "กรุงเทพ", "dest": "ปราจีนบุรี", "time": "19 นาฬิกา 11 นาที", "next": "ป้ายหยุดรถบางเตย และ สถานีชุมทางฉะเชิงเทรา"},
    {"label": "383 (20:25) กรุงเทพ - ฉะเชิงเทรา", "num": "383", "origin": "กรุงเทพ", "dest": "ชุมทางฉะเชิงเทรา", "time": "20 นาฬิกา 25 นาที", "next": "ป้ายหยุดรถบางเตย และ สถานีชุมทางฉะเชิงเทรา"},
]

TRAIN_DATA = {train["label"]: train for train in INBOUND_TRAINS + OUTBOUND_TRAINS}

ANNOUNCEMENT_BUTTONS = [
    {"idx": 4, "title": "จอดรับส่งปกติ", "hint": "ประกาศตอนรถจอดและแจ้งสถานีถัดไปจนถึงปลายทางในครั้งเดียว", "group": "รถเข้า-ออก"},
    {"idx": 9, "title": "รถผ่าน / สินค้า–พิเศษ", "hint": "เลือกประเภทรถและชานชาลาได้ในเมนูเดียว · ประกาศอัตโนมัติ 2 รอบ", "group": "รถเข้า-ออก"},
    {"idx": 0, "title": "ขอทาง / ขายตั๋ว", "hint": "รองรับขบวนที่เลือกพร้อมกัน 1–3 ขบวน", "group": "ก่อนรถเข้า"},
    {"idx": 1, "title": "รอรับโดยสาร", "hint": "แจ้งชานชาลาของขบวนที่เลือกทั้งหมด", "group": "ก่อนรถเข้า"},
    {"idx": 2, "title": "รถกำลังเข้าเทียบ", "hint": "เตือนยืนหลังเส้นสีเหลือง", "group": "รถเข้า-ออก"},
    {"idx": 5, "title": "รถล่าช้า", "hint": "กำหนดเวลาถึงแยกแต่ละขบวนได้", "group": "เหตุการณ์พิเศษ"},
    {"idx": 6, "title": "ระวังคนลงรถ", "hint": "เตือนผู้โดยสารขณะรถเข้า", "group": "ความปลอดภัย"},
    {"idx": 7, "title": "ห้ามสูบบุหรี่", "hint": "ประกาศขอความร่วมมือ", "group": "ความปลอดภัย"},
    {"idx": 8, "title": "ประกาศเอง", "hint": "อ่านข้อความที่พิมพ์เอง", "group": "ประกาศทั่วไป"},
    {"idx": 10, "title": "รถเข้าพร้อมกัน 2–3 ขบวน", "hint": "ใช้ข้อมูลขบวนที่ 1, 2 และขบวนที่ 3 ถ้ามี", "group": "เหตุการณ์พิเศษ"},
    {"idx": 11, "title": "จอดรอเวลาออก", "hint": "ประกาศข้อมูลรถตอนจอด แล้วหยุดรอจนกว่าจะถึงเวลาออก", "group": "รถเข้า-ออก"},
    {"idx": 12, "title": "รถออก (หลังรอเวลา)", "hint": "กดเมื่อขบวนที่จอดรอเวลาเริ่มเคลื่อนออกจากสถานี", "group": "รถเข้า-ออก"},
    {"idx": 13, "title": "งดเดินขบวนรถ", "hint": "ประกาศงดให้บริการหลายขบวนได้ พร้อมระบุวันที่หรือสาเหตุได้ถ้ามี", "group": "เหตุการณ์พิเศษ"},
    {"idx": 14, "title": "ปรับต้นทาง–ปลายทาง", "hint": "แจ้งเส้นทางเดิมและเส้นทางที่ให้บริการจริงของแต่ละขบวน โดยวันที่มีผลไม่บังคับ", "group": "เหตุการณ์พิเศษ"},
]

# ------------------------------------------------------------
# ระบบฐานข้อมูล / ผู้ใช้ / ตารางรถ / ประวัติ / ตรวจสุขภาพ
# เพิ่มแยกจากระบบ TTS เดิม เพื่อไม่เปลี่ยนจังหวะ เสียง หรือความเร็ว
# ------------------------------------------------------------
ROLE_LABELS = {
    "announcer": "เจ้าหน้าที่ประกาศ",
    "admin": "ผู้ดูแลระบบ",
    "auditor": "ผู้ตรวจสอบประวัติ",
}
SERVICE_LABELS = {
    "daily": "ทุกวัน",
    "weekday": "วันธรรมดา (จันทร์–ศุกร์)",
    "weekend": "วันเสาร์–อาทิตย์",
    "holiday": "วันหยุดตามวันที่ระบุ",
    "custom": "เฉพาะวันที่ระบุ",
}
DIRECTION_LABELS = {"inbound": "ขาเข้า กรุงเทพ", "outbound": "ขาออก ไปทางตะวันออก"}


def now_bangkok():
    return datetime.now(BANGKOK_TZ)


def now_iso():
    return now_bangkok().isoformat(timespec="seconds")


class CompatRow(dict):
    """แถวข้อมูลที่อ่านได้ทั้ง row["column"] และ row[0] เหมือน sqlite3.Row"""

    def __getitem__(self, key):
        if isinstance(key, int):
            return tuple(self.values())[key]
        return super().__getitem__(key)


class PostgresCursor:
    def __init__(self, cursor, lastrowid=None):
        self._cursor = cursor
        self.lastrowid = lastrowid

    def _wrap(self, row):
        if row is None:
            return None
        columns = [item.name if hasattr(item, "name") else item[0] for item in self._cursor.description]
        return CompatRow(zip(columns, row))

    def fetchone(self):
        return self._wrap(self._cursor.fetchone())

    def fetchall(self):
        rows = self._cursor.fetchall()
        if not rows:
            return []
        columns = [item.name if hasattr(item, "name") else item[0] for item in self._cursor.description]
        return [CompatRow(zip(columns, row)) for row in rows]


def _open_postgres_connection(database_url):
    """เปิด PostgreSQL โดยลองใหม่เมื่อ Supabase เพิ่งตื่นหรือเครือข่ายสะดุด"""
    if psycopg is None:
        raise RuntimeError("ยังไม่มี psycopg กรุณาติดตั้ง psycopg[binary]")

    last_error = None
    for attempt in range(POSTGRES_CONNECT_RETRIES):
        try:
            return psycopg.connect(
                database_url,
                connect_timeout=POSTGRES_CONNECT_TIMEOUT,
                prepare_threshold=None,
                application_name="bangphra-station",
                keepalives=1,
                keepalives_idle=30,
                keepalives_interval=10,
                keepalives_count=3,
            )
        except Exception as exc:
            last_error = exc
            if attempt + 1 < POSTGRES_CONNECT_RETRIES:
                time.sleep(min(1.5 * (attempt + 1), 4.0))
    raise last_error


def _acquire_postgres_connection(database_url):
    """ใช้ connection เดียวกันตลอด request เพื่อลดการเชื่อมซ้ำ แต่ไม่เก็บ connection ค้างข้าม request"""
    if has_request_context():
        conn = getattr(g, "_station_postgres_conn", None)
        if conn is not None and not conn.closed:
            return conn, False
        conn = _open_postgres_connection(database_url)
        g._station_postgres_conn = conn
        return conn, False
    return _open_postgres_connection(database_url), True


@app.teardown_appcontext
def _close_request_postgres_connection(_error=None):
    conn = getattr(g, "_station_postgres_conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception:
            pass
        try:
            delattr(g, "_station_postgres_conn")
        except Exception:
            pass


class PostgresConnection:
    """ตัวแปลงคำสั่ง SQLite เดิมให้ทำงานกับ PostgreSQL โดยไม่แตะระบบเสียง"""

    def __init__(self, database_url):
        self._database_url = database_url
        self._conn = None
        self._owned = False

    def __enter__(self):
        self._conn, self._owned = _acquire_postgres_connection(self._database_url)
        return self

    def __exit__(self, exc_type, exc, traceback):
        if self._conn is None:
            return False
        try:
            if exc_type is None:
                self._conn.commit()
            else:
                self._conn.rollback()
        finally:
            if self._owned:
                try:
                    self._conn.close()
                except Exception:
                    pass
            elif self._conn.closed and has_request_context():
                try:
                    delattr(g, "_station_postgres_conn")
                except Exception:
                    pass
            self._conn = None
        return False

    @staticmethod
    def _convert_sql(sql):
        # SQLite ใช้ ? แต่ psycopg ใช้ %s
        sql = re.sub(
            r"username\s*=\s*\?\s+COLLATE\s+NOCASE",
            "LOWER(username)=LOWER(%s)",
            sql,
            flags=re.IGNORECASE,
        )
        sql = re.sub(r"\s+COLLATE\s+NOCASE", "", sql, flags=re.IGNORECASE)
        return sql.replace("?", "%s")

    def execute(self, sql, params=()):
        if self._conn is None:
            raise RuntimeError("ยังไม่ได้เปิดการเชื่อมต่อฐานข้อมูล")
        converted = self._convert_sql(sql)
        cursor = self._conn.cursor()
        # เฉพาะ INSERT ที่โค้ดเดิมอ่าน lastrowid
        insert_match = re.match(r"\s*INSERT\s+INTO\s+(schedule_versions|announcement_history)\b", converted, re.I)
        needs_id = bool(insert_match and " returning " not in converted.lower() and " select " not in converted.lower())
        if needs_id:
            converted = converted.rstrip().rstrip(";") + " RETURNING id"
        cursor.execute(converted, tuple(params or ()))
        lastrowid = None
        if needs_id:
            returned = cursor.fetchone()
            lastrowid = returned[0] if returned else None
        return PostgresCursor(cursor, lastrowid=lastrowid)

    def executemany(self, sql, rows):
        if self._conn is None:
            raise RuntimeError("ยังไม่ได้เปิดการเชื่อมต่อฐานข้อมูล")
        cursor = self._conn.cursor()
        cursor.executemany(self._convert_sql(sql), rows)
        return PostgresCursor(cursor)

    def executescript(self, script):
        if self._conn is None:
            raise RuntimeError("ยังไม่ได้เปิดการเชื่อมต่อฐานข้อมูล")
        cursor = self._conn.cursor()
        for statement in script.split(";"):
            statement = statement.strip()
            if statement:
                cursor.execute(statement)
        return PostgresCursor(cursor)


def get_db():
    if USE_POSTGRES:
        return PostgresConnection(DATABASE_URL)
    conn = sqlite3.connect(DB_PATH, timeout=20)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


SQLITE_SCHEMA = r"""
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    username TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    display_name TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('announcer','admin','auditor')),
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    last_login TEXT
);
CREATE TABLE IF NOT EXISTS schedule_versions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    effective_date TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'published' CHECK(status IN ('draft','published')),
    created_at TEXT NOT NULL,
    created_by INTEGER,
    FOREIGN KEY(created_by) REFERENCES users(id)
);
CREATE TABLE IF NOT EXISTS trains (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    version_id INTEGER NOT NULL,
    direction TEXT NOT NULL CHECK(direction IN ('inbound','outbound')),
    num TEXT NOT NULL,
    label TEXT NOT NULL,
    origin TEXT NOT NULL,
    dest TEXT NOT NULL,
    time_hhmm TEXT NOT NULL,
    time_spoken TEXT NOT NULL,
    next_station TEXT NOT NULL DEFAULT '',
    service_pattern TEXT NOT NULL DEFAULT 'daily' CHECK(service_pattern IN ('daily','weekday','weekend','holiday','custom')),
    service_dates TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(version_id) REFERENCES schedule_versions(id) ON DELETE CASCADE,
    UNIQUE(version_id, direction, num, time_hhmm)
);
CREATE TABLE IF NOT EXISTS announcement_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    user_id INTEGER,
    username TEXT NOT NULL,
    train_num TEXT,
    announcement_type TEXT NOT NULL,
    announce_mode TEXT NOT NULL,
    voice TEXT NOT NULL,
    platform TEXT,
    message TEXT,
    generation_ms INTEGER,
    playback_success INTEGER,
    pause_times TEXT NOT NULL DEFAULT '[]',
    stop_time TEXT,
    completed_at TEXT,
    failure_reason TEXT,
    FOREIGN KEY(user_id) REFERENCES users(id)
);
CREATE TABLE IF NOT EXISTS announcement_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    history_id INTEGER NOT NULL,
    event_type TEXT NOT NULL,
    event_at TEXT NOT NULL,
    details TEXT,
    FOREIGN KEY(history_id) REFERENCES announcement_history(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_trains_version ON trains(version_id, direction, time_hhmm);
CREATE INDEX IF NOT EXISTS idx_history_started ON announcement_history(started_at DESC);
CREATE INDEX IF NOT EXISTS idx_events_history ON announcement_events(history_id, event_at);
"""

POSTGRES_SCHEMA = r"""
CREATE TABLE IF NOT EXISTS users (
    id BIGSERIAL PRIMARY KEY,
    username TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    display_name TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('announcer','admin','auditor')),
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    last_login TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_users_username_lower ON users (LOWER(username));
CREATE TABLE IF NOT EXISTS schedule_versions (
    id BIGSERIAL PRIMARY KEY,
    name TEXT NOT NULL,
    effective_date TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'published' CHECK(status IN ('draft','published')),
    created_at TEXT NOT NULL,
    created_by BIGINT REFERENCES users(id)
);
CREATE TABLE IF NOT EXISTS trains (
    id BIGSERIAL PRIMARY KEY,
    version_id BIGINT NOT NULL REFERENCES schedule_versions(id) ON DELETE CASCADE,
    direction TEXT NOT NULL CHECK(direction IN ('inbound','outbound')),
    num TEXT NOT NULL,
    label TEXT NOT NULL,
    origin TEXT NOT NULL,
    dest TEXT NOT NULL,
    time_hhmm TEXT NOT NULL,
    time_spoken TEXT NOT NULL,
    next_station TEXT NOT NULL DEFAULT '',
    service_pattern TEXT NOT NULL DEFAULT 'daily' CHECK(service_pattern IN ('daily','weekday','weekend','holiday','custom')),
    service_dates TEXT NOT NULL DEFAULT '',
    enabled INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(version_id, direction, num, time_hhmm)
);
CREATE TABLE IF NOT EXISTS announcement_history (
    id BIGSERIAL PRIMARY KEY,
    started_at TEXT NOT NULL,
    user_id BIGINT REFERENCES users(id),
    username TEXT NOT NULL,
    train_num TEXT,
    announcement_type TEXT NOT NULL,
    announce_mode TEXT NOT NULL,
    voice TEXT NOT NULL,
    platform TEXT,
    message TEXT,
    generation_ms INTEGER,
    playback_success INTEGER,
    pause_times TEXT NOT NULL DEFAULT '[]',
    stop_time TEXT,
    completed_at TEXT,
    failure_reason TEXT
);
CREATE TABLE IF NOT EXISTS announcement_events (
    id BIGSERIAL PRIMARY KEY,
    history_id BIGINT NOT NULL REFERENCES announcement_history(id) ON DELETE CASCADE,
    event_type TEXT NOT NULL,
    event_at TEXT NOT NULL,
    details TEXT
);
CREATE INDEX IF NOT EXISTS idx_trains_version ON trains(version_id, direction, time_hhmm);
CREATE INDEX IF NOT EXISTS idx_history_started ON announcement_history(started_at DESC);
CREATE INDEX IF NOT EXISTS idx_events_history ON announcement_events(history_id, event_at);
"""

DB_INTEGRITY_ERRORS = (sqlite3.IntegrityError,)
if psycopg is not None:
    DB_INTEGRITY_ERRORS = DB_INTEGRITY_ERRORS + (psycopg.IntegrityError,)

def _label_time(label):
    match = re.search(r"\((\d{1,2}:\d{2})\)", label or "")
    return match.group(1) if match else "00:00"


def spoken_time_from_hhmm(value):
    value = (value or "").strip()
    match = re.fullmatch(r"(\d{1,2}):(\d{2})", value)
    if not match:
        return value
    hour = int(match.group(1))
    minute = int(match.group(2))
    if minute == 0:
        return f"{hour} นาฬิกา"
    return f"{hour} นาฬิกา {minute} นาที"


def normalize_date_list(value):
    raw = value or ""
    parts = re.split(r"[,;\n\s]+", raw.strip()) if raw.strip() else []
    normalized = []
    for item in parts:
        if not item:
            continue
        try:
            normalized.append(date.fromisoformat(item).isoformat())
        except ValueError:
            raise ValueError(f"วันที่ {item} ไม่ถูกต้อง ต้องเป็นรูปแบบ YYYY-MM-DD")
    return ",".join(sorted(set(normalized)))


def init_database():
    with get_db() as conn:
        conn.executescript(POSTGRES_SCHEMA if USE_POSTGRES else SQLITE_SCHEMA)

        if conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 0:
            initial_password = os.environ.get("INITIAL_ADMIN_PASSWORD", "admin1234")
            conn.execute(
                "INSERT INTO users(username,password_hash,display_name,role,active,created_at) VALUES(?,?,?,?,1,?)",
                ("admin", generate_password_hash(initial_password), "ผู้ดูแลระบบ", "admin", now_iso()),
            )

        if conn.execute("SELECT COUNT(*) FROM schedule_versions").fetchone()[0] == 0:
            admin_id = conn.execute("SELECT id FROM users WHERE role='admin' ORDER BY id LIMIT 1").fetchone()[0]
            cursor = conn.execute(
                "INSERT INTO schedule_versions(name,effective_date,status,created_at,created_by) VALUES(?,?,?,?,?)",
                ("ตารางเริ่มต้นจากโค้ดเดิม", "2026-01-01", "published", now_iso(), admin_id),
            )
            version_id = cursor.lastrowid
            rows = []
            for direction, trains in (("inbound", INBOUND_TRAINS), ("outbound", OUTBOUND_TRAINS)):
                for train in trains:
                    hhmm = _label_time(train["label"])
                    rows.append((
                        version_id, direction, train["num"], train["label"], train["origin"], train["dest"],
                        hhmm, train["time"], train.get("next", ""), "daily", "", 1, now_iso(), now_iso(),
                    ))
            conn.executemany(
                """INSERT INTO trains(version_id,direction,num,label,origin,dest,time_hhmm,time_spoken,next_station,
                   service_pattern,service_dates,enabled,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                rows,
            )


def _store_session_user(user):
    # Sliding session: ทุก request ที่ใช้งานจะต่ออายุ cookie ให้ล็อกอินต่อเนื่อง
    session.permanent = True
    profile = {
        "id": int(user["id"]),
        "username": user["username"],
        "display_name": user["display_name"],
        "role": user["role"],
        "active": int(user["active"]),
    }
    session["user_id"] = profile["id"]
    session["user_profile"] = profile
    session["user_checked_at"] = time.time()
    g._current_user = profile
    return profile


def _invalidate_session_user_cache():
    session.pop("user_profile", None)
    session.pop("user_checked_at", None)
    if hasattr(g, "_current_user"):
        delattr(g, "_current_user")


def get_current_user():
    # ภายใน request เดียวกัน decorator และหน้าเว็บใช้ข้อมูลเดียวกัน ไม่ยิง query ซ้ำ
    if hasattr(g, "_current_user"):
        return g._current_user

    user_id = session.get("user_id")
    if not user_id:
        g._current_user = None
        return None

    cached = session.get("user_profile")
    checked_at = float(session.get("user_checked_at") or 0)
    if (
        isinstance(cached, dict)
        and cached.get("id") == user_id
        and cached.get("active")
        and time.time() - checked_at < USER_SESSION_CACHE_SECONDS
    ):
        g._current_user = dict(cached)
        return g._current_user

    with get_db() as conn:
        row = conn.execute(
            "SELECT id,username,display_name,role,active FROM users WHERE id=?", (user_id,)
        ).fetchone()
    if not row or not row["active"]:
        session.clear()
        g._current_user = None
        return None
    return _store_session_user(row)


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if not get_current_user():
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)
    return wrapped


def roles_required(*roles):
    def decorator(view):
        @wraps(view)
        def wrapped(*args, **kwargs):
            user = get_current_user()
            if not user:
                return redirect(url_for("login", next=request.path))
            if user["role"] not in roles:
                abort(403)
            return view(*args, **kwargs)
        return wrapped
    return decorator


_TRAIN_LIST_CACHE = {}
_TRAIN_LIST_CACHE_LOCK = threading.Lock()


def invalidate_train_cache():
    with _TRAIN_LIST_CACHE_LOCK:
        _TRAIN_LIST_CACHE.clear()


def _clone_train_result(result):
    inbound, outbound, data, version = result
    return (
        [dict(item) for item in inbound],
        [dict(item) for item in outbound],
        {key: dict(item) for key, item in data.items()},
        dict(version) if version else None,
    )


def version_for_date(target_date=None, conn=None):
    target_date = target_date or now_bangkok().date()

    def _read(active_conn):
        row = active_conn.execute(
            """SELECT * FROM schedule_versions
               WHERE status='published' AND effective_date<=?
               ORDER BY effective_date DESC, id DESC LIMIT 1""",
            (target_date.isoformat(),),
        ).fetchone()
        if not row:
            row = active_conn.execute(
                "SELECT * FROM schedule_versions WHERE status='published' ORDER BY effective_date ASC,id ASC LIMIT 1"
            ).fetchone()
        return dict(row) if row else None

    if conn is not None:
        return _read(conn)
    with get_db() as db_conn:
        return _read(db_conn)


def train_operates_on(row, target_date):
    pattern = row["service_pattern"]
    weekday = target_date.weekday()
    if pattern == "daily":
        return True
    if pattern == "weekday":
        return weekday < 5
    if pattern == "weekend":
        return weekday >= 5
    dates = {item for item in (row["service_dates"] or "").split(",") if item}
    return target_date.isoformat() in dates


def get_active_train_lists(target_date=None):
    target_date = target_date or now_bangkok().date()
    cache_key = target_date.isoformat()
    if TRAIN_CACHE_SECONDS:
        with _TRAIN_LIST_CACHE_LOCK:
            cached = _TRAIN_LIST_CACHE.get(cache_key)
            if cached and time.monotonic() - cached[0] < TRAIN_CACHE_SECONDS:
                return _clone_train_result(cached[1])

    # อ่าน version และขบวนด้วย connection เดียว ลดรอบการเดินทาง Virginia ↔ Supabase
    with get_db() as conn:
        version = version_for_date(target_date, conn=conn)
        if not version:
            result = ([], [], {}, None)
        else:
            rows = conn.execute(
                "SELECT * FROM trains WHERE version_id=? AND enabled=1 ORDER BY direction,time_hhmm,num",
                (version["id"],),
            ).fetchall()
            inbound, outbound = [], []
            for row in rows:
                if not train_operates_on(row, target_date):
                    continue
                item = {
                    "label": row["label"], "num": row["num"], "origin": row["origin"], "dest": row["dest"],
                    "time": row["time_spoken"], "next": row["next_station"],
                }
                (inbound if row["direction"] == "inbound" else outbound).append(item)
            data = {train["label"]: train for train in inbound + outbound}
            result = (inbound, outbound, data, version)

    if TRAIN_CACHE_SECONDS:
        with _TRAIN_LIST_CACHE_LOCK:
            _TRAIN_LIST_CACHE[cache_key] = (time.monotonic(), _clone_train_result(result))
    return _clone_train_result(result)


def build_train_label(num, hhmm, origin, dest):
    return f"{num} ({hhmm}) {origin} - {dest}"


def save_train_record(form):
    train_id = (form.get("train_id") or "").strip()
    version_id = int(form.get("version_id") or 0)
    direction = (form.get("direction") or "").strip()
    num = (form.get("num") or "").strip()
    origin = (form.get("origin") or "").strip()
    dest = (form.get("dest") or "").strip()
    hhmm = (form.get("time_hhmm") or "").strip()
    next_station = (form.get("next_station") or "").strip()
    pattern = (form.get("service_pattern") or "daily").strip()
    enabled = 1 if form.get("enabled") in {"1", "on", "true"} else 0
    service_dates = normalize_date_list(form.get("service_dates") or "")

    if not version_id or direction not in DIRECTION_LABELS or pattern not in SERVICE_LABELS:
        raise ValueError("ข้อมูลประเภทตารางไม่ถูกต้อง")
    if not all([num, origin, dest, hhmm]):
        raise ValueError("กรุณากรอกเลขขบวน ต้นทาง ปลายทาง และเวลาให้ครบ")
    if not re.fullmatch(r"(?:[01]?\d|2[0-3]):[0-5]\d", hhmm):
        raise ValueError("เวลาต้องเป็นรูปแบบ HH:MM เช่น 05:30")
    hhmm = f"{int(hhmm.split(':')[0]):02d}:{hhmm.split(':')[1]}"
    if pattern in {"holiday", "custom"} and not service_dates:
        raise ValueError("รูปแบบนี้ต้องระบุวันที่ให้บริการอย่างน้อย 1 วัน")

    label = build_train_label(num, hhmm, origin, dest)
    spoken = spoken_time_from_hhmm(hhmm)
    with get_db() as conn:
        duplicate = conn.execute(
            """SELECT id FROM trains WHERE version_id=? AND direction=? AND num=? AND time_hhmm=?
               AND id<>?""",
            (version_id, direction, num, hhmm, int(train_id or 0)),
        ).fetchone()
        if duplicate:
            raise ValueError(f"พบข้อมูลซ้ำ: ขบวน {num} เวลา {hhmm} มีอยู่ในตารางนี้แล้ว")
        if train_id:
            conn.execute(
                """UPDATE trains SET direction=?,num=?,label=?,origin=?,dest=?,time_hhmm=?,time_spoken=?,
                   next_station=?,service_pattern=?,service_dates=?,enabled=?,updated_at=? WHERE id=? AND version_id=?""",
                (direction, num, label, origin, dest, hhmm, spoken, next_station, pattern,
                 service_dates, enabled, now_iso(), int(train_id), version_id),
            )
        else:
            conn.execute(
                """INSERT INTO trains(version_id,direction,num,label,origin,dest,time_hhmm,time_spoken,next_station,
                   service_pattern,service_dates,enabled,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (version_id, direction, num, label, origin, dest, hhmm, spoken, next_station,
                 pattern, service_dates, enabled, now_iso(), now_iso()),
            )


def parse_bool(value, default=True):
    if value is None or value == "":
        return 1 if default else 0
    return 0 if str(value).strip().lower() in {"0", "false", "no", "off", "ปิด"} else 1


def canonical_import_row(row):
    aliases = {
        "direction": ["direction", "ทิศทาง", "ประเภทขา"],
        "num": ["num", "train_no", "เลขขบวน", "ขบวน"],
        "origin": ["origin", "ต้นทาง"],
        "dest": ["dest", "destination", "ปลายทาง"],
        "time_hhmm": ["time", "time_hhmm", "เวลา"],
        "next_station": ["next", "next_station", "สถานีต่อไป"],
        "service_pattern": ["service_pattern", "วันให้บริการ", "รูปแบบวัน"],
        "service_dates": ["service_dates", "วันที่ให้บริการ", "วันที่ระบุ"],
        "enabled": ["enabled", "active", "เปิดใช้งาน"],
    }
    clean = {str(k).strip(): v for k, v in row.items() if k is not None}
    result = {}
    for key, names in aliases.items():
        result[key] = next((clean.get(name) for name in names if name in clean), "")
    direction_map = {
        "inbound": "inbound", "ขาเข้า": "inbound", "ขาเข้ากรุงเทพ": "inbound", "เข้า": "inbound",
        "outbound": "outbound", "ขาออก": "outbound", "ขาออกตะวันออก": "outbound", "ออก": "outbound",
    }
    pattern_map = {
        "daily": "daily", "ทุกวัน": "daily",
        "weekday": "weekday", "วันธรรมดา": "weekday", "จันทร์-ศุกร์": "weekday",
        "weekend": "weekend", "เสาร์-อาทิตย์": "weekend", "วันเสาร์-อาทิตย์": "weekend",
        "holiday": "holiday", "วันหยุด": "holiday",
        "custom": "custom", "วันที่ระบุ": "custom", "เฉพาะวันที่": "custom",
    }
    result["direction"] = direction_map.get(str(result["direction"]).strip().lower(), str(result["direction"]).strip().lower())
    result["service_pattern"] = pattern_map.get(str(result["service_pattern"]).strip().lower(), str(result["service_pattern"]).strip().lower() or "daily")
    value = result["time_hhmm"]
    if isinstance(value, datetime):
        value = value.strftime("%H:%M")
    elif isinstance(value, dt_time):
        value = value.strftime("%H:%M")
    elif isinstance(value, (int, float)) and 0 <= value < 1:
        total_minutes = round(value * 24 * 60)
        value = f"{(total_minutes // 60) % 24:02d}:{total_minutes % 60:02d}"
    else:
        value = str(value or "").strip()
        match = re.search(r"(\d{1,2}):(\d{2})", value)
        if match:
            value = f"{int(match.group(1)):02d}:{match.group(2)}"
    result["time_hhmm"] = value
    result["enabled"] = parse_bool(result["enabled"])
    return result


def import_schedule_file(file_storage, version_id):
    filename = (file_storage.filename or "").lower()
    rows = []
    if filename.endswith(".csv"):
        raw = file_storage.read()
        text = None
        for encoding in ("utf-8-sig", "utf-8", "cp874"):
            try:
                text = raw.decode(encoding)
                break
            except UnicodeDecodeError:
                continue
        if text is None:
            raise ValueError("อ่านไฟล์ CSV ไม่ได้ กรุณาบันทึกเป็น UTF-8")
        rows = list(csv.DictReader(io.StringIO(text)))
    elif filename.endswith(".xlsx"):
        try:
            from openpyxl import load_workbook
        except ImportError as exc:
            raise ValueError("ยังไม่มี openpyxl ให้ติดตั้งด้วย pip install openpyxl") from exc
        workbook = load_workbook(file_storage, read_only=True, data_only=True)
        sheet = workbook.active
        iterator = sheet.iter_rows(values_only=True)
        headers = [str(v or "").strip() for v in next(iterator, [])]
        rows = [dict(zip(headers, values)) for values in iterator if any(v not in (None, "") for v in values)]
    else:
        raise ValueError("รองรับเฉพาะไฟล์ .csv และ .xlsx")

    inserted = 0
    skipped = []
    with get_db() as conn:
        for line_no, raw_row in enumerate(rows, start=2):
            try:
                row = canonical_import_row(raw_row)
                data = {
                    "version_id": str(version_id), "direction": row["direction"], "num": str(row["num"] or "").strip(),
                    "origin": str(row["origin"] or "").strip(), "dest": str(row["dest"] or "").strip(),
                    "time_hhmm": row["time_hhmm"], "next_station": str(row["next_station"] or "").strip(),
                    "service_pattern": row["service_pattern"], "service_dates": str(row["service_dates"] or "").strip(),
                    "enabled": "1" if row["enabled"] else "0",
                }
                # ตรวจข้อมูลซ้ำก่อนเพิ่มทุกแถว
                hhmm = data["time_hhmm"]
                duplicate = conn.execute(
                    "SELECT id FROM trains WHERE version_id=? AND direction=? AND num=? AND time_hhmm=?",
                    (version_id, data["direction"], data["num"], hhmm),
                ).fetchone()
                if duplicate:
                    skipped.append(f"แถว {line_no}: ขบวน {data['num']} เวลา {hhmm} ซ้ำ")
                    continue
                service_dates = normalize_date_list(data["service_dates"])
                if data["direction"] not in DIRECTION_LABELS or data["service_pattern"] not in SERVICE_LABELS:
                    raise ValueError("ทิศทางหรือรูปแบบวันไม่ถูกต้อง")
                if not all([data["num"], data["origin"], data["dest"], hhmm]):
                    raise ValueError("ข้อมูลไม่ครบ")
                if not re.fullmatch(r"(?:[01]?\d|2[0-3]):[0-5]\d", hhmm):
                    raise ValueError("เวลาไม่ใช่ HH:MM")
                hhmm = f"{int(hhmm.split(':')[0]):02d}:{hhmm.split(':')[1]}"
                label = build_train_label(data["num"], hhmm, data["origin"], data["dest"])
                conn.execute(
                    """INSERT INTO trains(version_id,direction,num,label,origin,dest,time_hhmm,time_spoken,next_station,
                       service_pattern,service_dates,enabled,created_at,updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (version_id, data["direction"], data["num"], label, data["origin"], data["dest"], hhmm,
                     spoken_time_from_hhmm(hhmm), data["next_station"], data["service_pattern"], service_dates,
                     1 if data["enabled"] == "1" else 0, now_iso(), now_iso()),
                )
                inserted += 1
            except Exception as exc:
                skipped.append(f"แถว {line_no}: {exc}")
    return inserted, skipped


def announcement_title(tab_index):
    try:
        tab_index = int(tab_index)
    except (TypeError, ValueError):
        return "ไม่ทราบประเภท"
    item = next((item for item in ANNOUNCEMENT_BUTTONS if item["idx"] == tab_index), None)
    return item["title"] if item else "ไม่ทราบประเภท"


def insert_history(payload, user):
    history_train_num = payload.get("num", "")
    try:
        if int(payload.get("tab_index", -1)) in {13, 14}:
            selected_numbers = [
                str(payload.get(key) or "").strip()
                for key in ("num", "num_2", "num_3")
                if str(payload.get(key) or "").strip()
            ]
            history_train_num = ", ".join(selected_numbers)
    except (TypeError, ValueError):
        pass
    with get_db() as conn:
        cursor = conn.execute(
            """INSERT INTO announcement_history(started_at,user_id,username,train_num,announcement_type,
               announce_mode,voice,platform,message,pause_times)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (now_iso(), user["id"], user["display_name"], history_train_num,
             announcement_title(payload.get("tab_index")), payload.get("announce_mode", "thai_only"),
             payload.get("thai_voice", VOICE_NAME), payload.get("platform", ""), "", "[]"),
        )
        history_id = cursor.lastrowid
        conn.execute(
            "INSERT INTO announcement_events(history_id,event_type,event_at,details) VALUES(?,?,?,?)",
            (history_id, "start", now_iso(), json.dumps(payload, ensure_ascii=False)),
        )
    return history_id


def add_history_event(history_id, event_type, details=None):
    event_at = now_iso()
    details = details or {}
    with get_db() as conn:
        row = conn.execute("SELECT * FROM announcement_history WHERE id=?", (history_id,)).fetchone()
        if not row:
            raise ValueError("ไม่พบประวัติรายการนี้")
        conn.execute(
            "INSERT INTO announcement_events(history_id,event_type,event_at,details) VALUES(?,?,?,?)",
            (history_id, event_type, event_at, json.dumps(details, ensure_ascii=False)),
        )
        if event_type == "generated":
            conn.execute(
                "UPDATE announcement_history SET message=?,generation_ms=? WHERE id=?",
                (details.get("message", ""), details.get("generation_ms"), history_id),
            )
        elif event_type == "pause":
            pauses = json.loads(row["pause_times"] or "[]")
            pauses.append(event_at)
            conn.execute("UPDATE announcement_history SET pause_times=? WHERE id=?", (json.dumps(pauses), history_id))
        elif event_type == "stop":
            conn.execute(
                "UPDATE announcement_history SET stop_time=?,playback_success=0,completed_at=? WHERE id=?",
                (event_at, event_at, history_id),
            )
        elif event_type == "success":
            conn.execute(
                "UPDATE announcement_history SET playback_success=1,completed_at=?,failure_reason=NULL WHERE id=?",
                (event_at, history_id),
            )
        elif event_type == "failed":
            conn.execute(
                "UPDATE announcement_history SET playback_success=0,completed_at=?,failure_reason=? WHERE id=?",
                (event_at, str(details.get("reason", ""))[:1000], history_id),
            )
    return event_at


_HEALTH_CACHE = {"at": 0.0, "tts": None}


def backend_health_checks():
    chime = BASE_DIR / CHIME_FILENAME
    disk = shutil.disk_usage(BASE_DIR)
    used_percent = round((disk.used / disk.total) * 100, 1) if disk.total else 0
    audio_writable = os.access(AUDIO_DIR, os.W_OK)
    tts_available = bool(WINDOWS_TTS_MODE or CLOUDFLARE_TTS_MODE) or shutil.which("edge-tts") is not None
    tts_connected = False
    tts_detail = "ไม่พบโปรแกรม edge-tts"
    now_ts = time.time()
    if CLOUDFLARE_TTS_MODE:
        # This tests that the worker responds; only an MP3 test proves synthesis works.
        if now_ts - _HEALTH_CACHE["at"] > 60 or _HEALTH_CACHE["tts"] is None:
            try:
                health_url = CLOUDFLARE_TTS_URL.removesuffix("/api/tts") + "/health"
                with urlopen(UrlRequest(health_url, method="GET"), timeout=5) as reply:
                    ok = reply.status == 200 and json.loads(reply.read(512).decode("utf-8")).get("status") == "ok"
                _HEALTH_CACHE["tts"] = (ok, "" if ok else "Cloudflare health ไม่พร้อม")
            except Exception as exc:
                _HEALTH_CACHE["tts"] = (False, type(exc).__name__)
            _HEALTH_CACHE["at"] = now_ts
        tts_connected, issue = _HEALTH_CACHE["tts"]
        tts_detail = ("Cloudflare Worker ตอบสนอง · ต้องลองสร้าง MP3 เพื่อยืนยันเสียง" if tts_connected
                      else "Cloudflare Worker ไม่ตอบสนอง: " + issue)
    elif WINDOWS_TTS_MODE:
        tts_connected = _station_agent_online()
        tts_detail = "คอมสถานีเชื่อมต่อแล้ว" if tts_connected else "คอมสถานียังไม่เชื่อมต่อ - เปิด Windows Agent"
    elif tts_available:
        if now_ts - _HEALTH_CACHE["at"] > 60 or _HEALTH_CACHE["tts"] is None:
            try:
                result = subprocess.run(
                    ["edge-tts", "--list-voices"], capture_output=True, text=True,
                    timeout=8, encoding="utf-8", errors="replace",
                )
                _HEALTH_CACHE["tts"] = (result.returncode == 0, (result.stderr or "").strip())
            except Exception as exc:
                _HEALTH_CACHE["tts"] = (False, str(exc))
            _HEALTH_CACHE["at"] = now_ts
        tts_connected, error = _HEALTH_CACHE["tts"]
        tts_detail = "เชื่อมต่อและเรียกรายการเสียงได้" if tts_connected else (error or "เชื่อมต่อ TTS ไม่สำเร็จ")

    database_ok = False
    database_detail = ""
    try:
        with get_db() as conn:
            conn.execute("SELECT 1").fetchone()
        database_ok = True
        database_detail = ("Supabase PostgreSQL พร้อมใช้ · เชื่อมต่อแบบ request-scoped" if USE_POSTGRES else f"{DB_PATH.name} พร้อมใช้งาน")
    except Exception as exc:
        database_detail = f"เชื่อมต่อฐานข้อมูลไม่สำเร็จ: {str(exc)[:180]}"

    checks = [
        {"key": "backend", "label": "Backend", "ok": True, "detail": "Flask ตอบสนองตามปกติ"},
        {"key": "chime", "label": "ไฟล์เสียงเตือน", "ok": chime.exists() and chime.stat().st_size > 0,
         "detail": "พบ chime.mp3" if chime.exists() else "ไม่พบ chime.mp3 ในโฟลเดอร์โปรแกรม"},
        {"key": "tts", "label": "การเชื่อมต่อ TTS", "ok": tts_available and tts_connected, "detail": tts_detail},
        {"key": "storage", "label": "พื้นที่จัดเก็บ", "ok": used_percent < 85,
         "detail": f"ใช้งาน {used_percent}% · เหลือ {round(disk.free / (1024**3), 2)} GB"},
        {"key": "audio_dir", "label": "โฟลเดอร์ไฟล์เสียง", "ok": AUDIO_DIR.exists() and audio_writable,
         "detail": f"พร้อมเขียนไฟล์ · มีไฟล์เสียง {len(list(AUDIO_DIR.glob('*.mp3')))} ไฟล์"},
        {"key": "database", "label": "ฐานข้อมูล", "ok": database_ok,
         "detail": database_detail},
    ]
    return checks


# ============ Station Windows TTS broker (outbound HTTPS polling) ============
# The Windows PC synthesizes speech; Render only stores jobs and audio data.
# Jobs are stored in the existing Supabase/Postgres DB so all web workers can see them.
import secrets
from datetime import timezone

class RemoteAudioPending(Exception):
    def __init__(self, job_ids, filenames):
        super().__init__("รอคอมพิวเตอร์สถานีสร้างเสียง")
        self.job_ids = job_ids
        self.filenames = filenames


def _station_utc():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def init_station_tts_database():
    blob = "BYTEA" if USE_POSTGRES else "BLOB"
    with get_db() as conn:
        conn.executescript(f"""
        CREATE TABLE IF NOT EXISTS station_tts_jobs (
          id TEXT PRIMARY KEY,
          cache_key TEXT NOT NULL UNIQUE,
          filename TEXT NOT NULL,
          speech_text TEXT NOT NULL,
          voice TEXT NOT NULL,
          rate TEXT NOT NULL,
          volume TEXT NOT NULL,
          pitch TEXT NOT NULL,
          state TEXT NOT NULL,
          worker_id TEXT,
          lease_until TEXT,
          error TEXT,
          mp3 {blob},
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_station_tts_jobs_state ON station_tts_jobs(state,created_at);
        CREATE INDEX IF NOT EXISTS idx_station_tts_jobs_filename ON station_tts_jobs(filename);
        CREATE TABLE IF NOT EXISTS station_tts_agents (
          worker_id TEXT PRIMARY KEY,
          last_seen TEXT NOT NULL
        );
        """)
        # Do not delete completed MP3 files during a Render restart.
        # An old cleanup rule removed every job older than 5 days, including backups.
        _station_prune_cache_in_connection(conn)


_STATION_TTS_LAST_PRUNE = 0.0
_STATION_TTS_PRUNE_LOCK = threading.Lock()


def _station_prune_cache_in_connection(conn):
    """Keep completed MP3s, clean stale unfinished jobs, and bound database usage.

    Repeated announcements are kept using updated_at as a last-used timestamp.
    Only when the MP3 library exceeds the size cap do we evict oldest-used items.
    """
    incomplete_cutoff = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat(timespec="seconds")
    conn.execute("""DELETE FROM station_tts_jobs
                    WHERE (state!='complete' OR mp3 IS NULL) AND updated_at<?""",
                 (incomplete_cutoff,))

    size_row = conn.execute("""SELECT COALESCE(SUM(LENGTH(mp3)),0) AS total_bytes
                               FROM station_tts_jobs
                               WHERE state='complete' AND mp3 IS NOT NULL""").fetchone()
    total_bytes = int(size_row["total_bytes"] or 0)
    maximum_bytes = AUDIO_DB_CACHE_MAX_MB * 1024 * 1024
    if total_bytes <= maximum_bytes:
        return

    # Leave headroom. Do not modify announcement history, train schedules or users.
    target_bytes = int(maximum_bytes * 0.85)
    oldest = conn.execute("""SELECT id, LENGTH(mp3) AS byte_count
                             FROM station_tts_jobs
                             WHERE state='complete' AND mp3 IS NOT NULL
                             ORDER BY updated_at ASC""").fetchall()
    for item in oldest:
        if total_bytes <= target_bytes:
            break
        conn.execute("DELETE FROM station_tts_jobs WHERE id=?", (item["id"],))
        total_bytes -= int(item["byte_count"] or 0)


def _station_prune_old_jobs():
    global _STATION_TTS_LAST_PRUNE
    if time.monotonic() - _STATION_TTS_LAST_PRUNE < 3600:
        return
    with _STATION_TTS_PRUNE_LOCK:
        if time.monotonic() - _STATION_TTS_LAST_PRUNE < 3600:
            return
        with get_db() as conn:
            _station_prune_cache_in_connection(conn)
        _STATION_TTS_LAST_PRUNE = time.monotonic()


def _station_agent_online():
    if not WINDOWS_TTS_MODE:
        return False
    try:
        with get_db() as conn:
            row = conn.execute("SELECT last_seen FROM station_tts_agents ORDER BY last_seen DESC LIMIT 1").fetchone()
        return bool(row and (datetime.now(timezone.utc) - datetime.fromisoformat(row["last_seen"])).total_seconds() < 20)
    except Exception:
        return False


def _station_segment_details(segment):
    prepare_func = segment.get("prepare") or (lambda value: value)
    speech_text = prepare_func(segment.get("text", ""))
    payload = json.dumps({
        "voice": segment["voice"], "rate": segment["rate"],
        "volume": segment["volume"], "pitch": segment["pitch"], "text": speech_text
    }, ensure_ascii=False, sort_keys=True)
    key = hashlib.sha256(payload.encode("utf-8")).hexdigest()[:28]
    return speech_text, key, f"announce_cache_{segment['code']}_{key}.mp3"


def _station_enqueue(segment):
    speech_text, cache_key, filename = _station_segment_details(segment)
    if not speech_text.strip():
        raise ValueError("ไม่มีข้อความสำหรับสร้างเสียง")
    # The completed audio is also stored in Supabase so URLs work after web worker switches.
    with get_db() as conn:
        row = conn.execute("SELECT id,state,filename,mp3 FROM station_tts_jobs WHERE cache_key=?", (cache_key,)).fetchone()
        if row is None:
            job_id = uuid.uuid4().hex
            now = _station_utc()
            conn.execute("""INSERT INTO station_tts_jobs
                (id,cache_key,filename,speech_text,voice,rate,volume,pitch,state,created_at,updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(cache_key) DO NOTHING""",
                (job_id,cache_key,filename,speech_text,segment["voice"],segment["rate"],
                 segment["volume"],segment["pitch"],"queued",now,now))
            row = conn.execute("SELECT id,state,filename,mp3 FROM station_tts_jobs WHERE cache_key=?", (cache_key,)).fetchone()
        elif row["state"] == "failed":
            # Retry is deliberate, initiated by a new browser request.
            conn.execute("""UPDATE station_tts_jobs SET state='queued',error=NULL,
                           worker_id=NULL,lease_until=NULL,updated_at=? WHERE id=?""",
                         (_station_utc(),row["id"]))
            row = conn.execute("SELECT id,state,filename,mp3 FROM station_tts_jobs WHERE cache_key=?", (cache_key,)).fetchone()
        is_ready = row["state"] == "complete" and row["mp3"] is not None
        if row["state"] == "complete" and row["mp3"] is None:
            conn.execute("UPDATE station_tts_jobs SET state='queued',updated_at=? WHERE id=?", (_station_utc(),row["id"]))
            is_ready = False
    return str(row["id"]), str(row["filename"]), is_ready


def _station_generate_segments(segments):
    pending = []
    filenames = []
    for segment in segments:
        job_id, filename, ready = _station_enqueue(segment)
        filenames.append(filename)
        pending.append(job_id)
    # Important: do not block Gunicorn while a Windows agent is offline.
    if pending:
        with get_db() as conn:
            placeholders = ",".join("?" for _ in pending)
            rows = conn.execute(f"SELECT id,state,mp3 FROM station_tts_jobs WHERE id IN ({placeholders})",tuple(pending)).fetchall()
        if not all(row["state"] == "complete" and row["mp3"] is not None for row in rows) or len(rows)!=len(pending):
            raise RemoteAudioPending(pending, filenames)
    return filenames


def _station_authorized():
    given = request.headers.get("Authorization", "")
    expected = "Bearer " + STATION_AGENT_TOKEN
    return WINDOWS_TTS_MODE and secrets.compare_digest(given,expected)


@app.route("/api/station-agent/next", methods=["GET"])
def station_agent_next_job():
    if not _station_authorized():
        return jsonify(status="error",message="Unauthorized"),401
    worker = request.args.get("worker", "")[:100]
    if not worker or not re.fullmatch(r"[a-zA-Z0-9_-]{8,100}",worker):
        return jsonify(status="error",message="Invalid worker id"),400
    now = _station_utc()
    lease_until = (datetime.now(timezone.utc)+timedelta(seconds=240)).isoformat(timespec="seconds")
    _station_prune_old_jobs()
    heartbeat_threshold = (datetime.now(timezone.utc)-timedelta(seconds=8)).isoformat(timespec="seconds")
    with get_db() as conn:
        conn.execute("""INSERT INTO station_tts_agents(worker_id,last_seen) VALUES(?,?)
            ON CONFLICT(worker_id) DO UPDATE SET last_seen=excluded.last_seen
            WHERE station_tts_agents.last_seen<?""",(worker,now,heartbeat_threshold))
        rows = conn.execute("""SELECT id FROM station_tts_jobs
            WHERE state='queued' OR (state='claimed' AND lease_until<?)
            ORDER BY created_at ASC LIMIT 5""",(now,)).fetchall()
        selected = None
        for row in rows:
            conn.execute("""UPDATE station_tts_jobs
                 SET state='claimed',worker_id=?,lease_until=?,updated_at=?
                 WHERE id=? AND (state='queued' OR (state='claimed' AND lease_until<?))""",
                 (worker,lease_until,now,row["id"],now))
            match = conn.execute("""SELECT id,speech_text,voice,rate,volume,pitch
                 FROM station_tts_jobs WHERE id=? AND state='claimed' AND worker_id=?
                 AND lease_until=?""", (row["id"],worker,lease_until)).fetchone()
            if match:
                selected = dict(match)
                break
    if selected:
        return jsonify(status="job",job=selected)
    return jsonify(status="idle")


@app.route("/api/station-agent/result/<job_id>", methods=["POST"])
def station_agent_submit_result(job_id):
    if not _station_authorized():
        return jsonify(status="error",message="Unauthorized"),401
    if request.content_length is not None and request.content_length > 6*1024*1024:
        return jsonify(status="error",message="MP3 upload too large"),413
    worker = (request.form.get("worker") or "")[:100]
    with get_db() as conn:
        row = conn.execute("SELECT id,state,worker_id,filename FROM station_tts_jobs WHERE id=?",(job_id,)).fetchone()
        if not row or row["state"] != "claimed" or row["worker_id"] != worker:
            return jsonify(status="error",message="Job is not owned by this worker"),409
        if request.form.get("status") == "failed":
            message = (request.form.get("error") or "สร้างเสียงไม่สำเร็จ")[:600]
            conn.execute("""UPDATE station_tts_jobs SET state='failed',error=?,
                          worker_id=NULL,lease_until=NULL,updated_at=? WHERE id=?""",
                         (message,_station_utc(),job_id))
            return jsonify(status="ok")
        upload = request.files.get("audio")
        if upload is None:
            return jsonify(status="error",message="Missing MP3"),400
        # Limit MP3 size; never accept arbitrary filenames from Windows.
        sound = upload.stream.read(5*1024*1024+1)
        if len(sound)>5*1024*1024 or len(sound)<200 or not (sound[:3]==b"ID3" or (sound[0]==0xff and (sound[1]&0xe0)==0xe0)):
            return jsonify(status="error",message="MP3 file invalid or too large"),400
        filename = row["filename"]
        conn.execute("""UPDATE station_tts_jobs SET state='complete',mp3=?,error=NULL,
                      worker_id=NULL,lease_until=NULL,updated_at=? WHERE id=?""",
                     (sound,_station_utc(),job_id))
    # Opportunistic local copy; the database is authoritative across web workers.
    try:
        target = AUDIO_DIR / filename
        temp = AUDIO_DIR / ("upload_"+uuid.uuid4().hex+".mp3")
        temp.write_bytes(sound)
        os.replace(temp,target)
    except OSError:
        pass
    return jsonify(status="ok",filename=filename)


@app.route("/api/station-tts/status", methods=["POST"])
@roles_required("announcer","admin")
def station_tts_check_status():
    items = (request.get_json(silent=True) or {}).get("job_ids",[])
    if not isinstance(items,list) or not (1<=len(items)<=3) or any(not isinstance(x,str) or not re.fullmatch(r"[a-f0-9]{32}",x) for x in items):
        return jsonify(status="error",message="Invalid job IDs"),400
    with get_db() as conn:
        placeholders = ",".join("?" for _ in items)
        rows = conn.execute(f"SELECT id,state,filename,error FROM station_tts_jobs WHERE id IN ({placeholders})",tuple(items)).fetchall()
    found={row["id"]:dict(row) for row in rows}
    if len(found)!=len(items):
        return jsonify(status="error",message="ไม่พบงานสร้างเสียง กรุณาลองใหม่"),404
    for item in items:
        row=found[item]
        if row["state"]=="failed":
            return jsonify(status="error",message="คอมพิวเตอร์สถานีสร้างเสียงไม่สำเร็จ: "+(row["error"] or "Unknown error"))
    if all(found[item]["state"]=="complete" for item in items):
        return jsonify(status="ready",audio_urls=["/audio/"+found[item]["filename"] for item in items])
    return jsonify(status="pending",agent_online=_station_agent_online())

# ===================== End station Windows TTS broker =====================

def _initialize_database_at_startup():
    last_error = None
    for attempt in range(POSTGRES_CONNECT_RETRIES if USE_POSTGRES else 1):
        try:
            init_database()
            if WINDOWS_TTS_MODE or CLOUDFLARE_TTS_MODE:
                init_station_tts_database()
            print("Database initialization completed.", flush=True)
            return True
        except Exception as exc:
            last_error = exc
            print(f"Database initialization attempt {attempt + 1} failed: {exc}", flush=True)
            if attempt + 1 < (POSTGRES_CONNECT_RETRIES if USE_POSTGRES else 1):
                time.sleep(min(2.0 * (attempt + 1), 5.0))
    # ตารางใน Supabase ถูกสร้างไว้แล้วจาก Deploy ก่อนหน้า จึงไม่ควรทำให้ Gunicorn ล้ม
    # การเชื่อมต่อครั้งถัดไปใน request จะลองใหม่อัตโนมัติ
    print(f"WARNING: starting web service before database initialization: {last_error}", flush=True)
    return False


_DATABASE_INITIALIZED = _initialize_database_at_startup()

HTML_PAGE = r"""
<!DOCTYPE html>
<html lang="th">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>ระบบประกาศสถานี{{ station.name_th }}</title>
    <link rel="preload" href="/audio/chime.mp3" as="audio" type="audio/mpeg">
    <style>
        :root {
            --maroon: #800000;
            --maroon-dark: #5b0000;
            --gold: #c7a12a;
            --cream: #fffaf1;
            --paper: #ffffff;
            --ink: #251d1d;
            --muted: #716464;
            --line: #e9dece;
            --green: #177744;
            --red: #b42318;
            --shadow: 0 12px 34px rgba(83, 28, 28, .10);
        }
        * { box-sizing: border-box; }
        body {
            margin: 0;
            min-height: 100vh;
            padding: 16px;
            color: var(--ink);
            font-family: "Sarabun", "Noto Sans Thai", "Segoe UI", sans-serif;
            background: linear-gradient(145deg, #fffaf1, #f4eadc);
        }
        button, input, select, textarea { font: inherit; }
        button { cursor: pointer; }
        .app { max-width: 1120px; margin: 0 auto; }
        .system-nav {
            display: flex; flex-wrap: wrap; align-items: center; gap: 8px;
            margin-top: 11px; padding: 9px;
            border: 1px solid var(--line); border-radius: 16px;
            background: rgba(255,255,255,.92); box-shadow: var(--shadow);
        }
        .system-nav a {
            padding: 9px 12px; border-radius: 11px; color: var(--maroon-dark);
            text-decoration: none; font-weight: 850; background: #fff7ed;
        }
        .system-nav a.active, .system-nav a:hover { color: white; background: var(--maroon); }
        .nav-user { margin-left: auto; color: var(--muted); font-size: 12px; font-weight: 750; }
        .topbar {
            display: flex;
            justify-content: space-between;
            align-items: center;
            gap: 16px;
            padding: 18px 20px;
            color: white;
            border-radius: 22px;
            background: linear-gradient(135deg, var(--maroon-dark), var(--maroon));
            box-shadow: var(--shadow);
        }
        .brand { display: flex; align-items: center; gap: 13px; }
        .logo {
            width: 52px; height: 52px; flex: 0 0 auto;
            display: grid; place-items: center;
            border-radius: 16px;
            font-size: 27px;
            color: var(--maroon);
            background: linear-gradient(135deg, #fff4c4, var(--gold));
        }
        h1 { margin: 0; font-size: clamp(21px, 3vw, 30px); line-height: 1.2; }
        .subtitle { margin: 4px 0 0; opacity: .88; font-size: 13px; }
        .status {
            min-width: 180px;
            padding: 10px 14px;
            border: 1px solid rgba(255,255,255,.25);
            border-radius: 999px;
            text-align: center;
            font-weight: 800;
            background: rgba(255,255,255,.12);
        }
        .progress { display: none; height: 4px; margin-top: 10px; overflow: hidden; border-radius: 99px; background: rgba(255,255,255,.2); }
        .progress.active { display: block; }
        .progress::after {
            content: ""; display: block; width: 35%; height: 100%;
            background: linear-gradient(90deg, transparent, #fff5a5, transparent);
            animation: loading 1s linear infinite;
        }
        @keyframes loading { from { transform: translateX(-100%); } to { transform: translateX(300%); } }

        .layout {
            display: grid;
            grid-template-columns: minmax(0, 1fr) minmax(320px, .74fr);
            gap: 16px;
            align-items: start;
            margin-top: 16px;
        }
        .stack { display: grid; gap: 16px; }
        .card {
            background: rgba(255,255,255,.96);
            border: 1px solid var(--line);
            border-radius: 20px;
            box-shadow: var(--shadow);
            overflow: hidden;
        }
        .card-head { padding: 15px 18px; border-bottom: 1px solid var(--line); background: #fffdf9; }
        .step-title { display: flex; align-items: center; gap: 10px; margin: 0; color: var(--maroon-dark); font-size: 18px; }
        .step {
            width: 30px; height: 30px; display: grid; place-items: center;
            border-radius: 10px; color: white; background: var(--maroon); font-size: 14px;
        }
        .card-body { padding: 17px; }
        .helper { margin: 6px 0 0; color: var(--muted); font-size: 12.5px; line-height: 1.45; }
        label { display: block; margin: 0 0 6px; font-weight: 800; }
        input, select, textarea {
            width: 100%; padding: 12px 13px;
            border: 1px solid #d9ccb9; border-radius: 13px;
            background: white; color: var(--ink); outline: none;
        }
        input:focus, select:focus, textarea:focus { border-color: var(--gold); box-shadow: 0 0 0 4px rgba(199,161,42,.14); }
        textarea { min-height: 92px; resize: vertical; }
        .field-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 11px; }
        .full { grid-column: 1 / -1; }

        .language-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 9px; }
        .lang-btn {
            min-height: 62px; padding: 10px;
            border: 1px solid #dfd1bd; border-radius: 15px;
            background: #fff; color: var(--ink); font-weight: 850;
        }
        .lang-btn small { display: block; margin-top: 2px; color: var(--muted); font-weight: 600; }
        .lang-btn.active { border-color: var(--maroon); color: var(--maroon); background: #fff1f1; box-shadow: inset 0 0 0 1px var(--maroon); }

        .train-summary {
            display: grid; grid-template-columns: auto 1fr; gap: 10px 12px;
            margin-top: 12px; padding: 14px;
            border-radius: 16px; border: 1px solid #eadcc5; background: var(--cream);
        }
        .train-number {
            grid-row: 1 / span 2; align-self: stretch;
            min-width: 74px; display: grid; place-items: center;
            border-radius: 13px; background: var(--maroon); color: white;
            font-size: 22px; font-weight: 900;
        }
        .route { font-size: 17px; font-weight: 900; color: var(--maroon-dark); }
        .train-meta { color: var(--muted); font-size: 13px; line-height: 1.5; }
        .platform-row { display: grid; grid-template-columns: 1fr 140px; gap: 11px; margin-top: 12px; }
        .train-pickers { display: grid; gap: 14px; }
        .train-picker {
            padding: 14px; border: 1px solid #e7d9c6; border-radius: 18px;
            background: linear-gradient(145deg, #fff, #fffaf2);
        }
        .train-picker.primary-train { border-color: rgba(128,0,0,.38); box-shadow: inset 4px 0 0 var(--maroon); }
        .train-picker-head {
            display: flex; align-items: center; justify-content: space-between;
            gap: 10px; margin-bottom: 10px;
        }
        .train-picker-title { display: flex; align-items: center; gap: 9px; font-weight: 900; color: var(--maroon-dark); }
        .train-order {
            width: 30px; height: 30px; display: grid; place-items: center;
            border-radius: 10px; color: white; background: var(--maroon); font-weight: 900;
        }
        .train-role {
            padding: 5px 9px; border-radius: 999px; background: #f5ecdf;
            color: var(--muted); font-size: 11px; font-weight: 800;
        }
        .train-picker .train-summary { margin-top: 10px; }
        .train-picker .platform-row { grid-template-columns: minmax(0,1fr); }
        .third-train-toggle { display: grid; gap: 5px; }
        .third-train-add {
            width: 100%; padding: 12px 14px;
            border: 1px dashed rgba(128,0,0,.45); border-radius: 14px;
            background: #fff7ed; color: var(--maroon-dark);
            font-weight: 900; cursor: pointer;
        }
        .third-train-add:hover { background: #fff0f0; border-style: solid; }
        .station-row { margin-top: 13px; }

        .announce-grid { display: grid; grid-template-columns: repeat(2, 1fr); gap: 9px; }
        .announce-option {
            min-height: 74px; padding: 12px;
            border: 1px solid #e5d7c4; border-radius: 15px;
            text-align: left; color: var(--ink); background: linear-gradient(145deg, #fff, #fff9ef);
        }
        .announce-option strong { display: block; color: var(--maroon-dark); font-size: 15px; }
        .announce-option span { display: block; margin-top: 3px; color: var(--muted); font-size: 12px; line-height: 1.35; }
        .announce-option.active { border-color: var(--maroon); background: #fff0f0; box-shadow: inset 0 0 0 1px var(--maroon); }
        .announce-option:disabled { opacity: .55; cursor: not-allowed; }

        .conditional {
            display: none; margin-top: 13px; padding: 14px;
            border-radius: 16px; border: 1px dashed rgba(128,0,0,.35); background: #fffaf3;
        }
        .conditional.show { display: block; }
        .conditional-title { margin: 0 0 10px; color: var(--maroon); font-weight: 900; }
        .advanced { margin-top: 12px; }
        .advanced summary { cursor: pointer; color: var(--maroon); font-weight: 850; }
        .advanced-content { margin-top: 12px; }

        .sticky { position: sticky; top: 16px; }
        .selected-type {
            padding: 12px 14px; margin-bottom: 12px;
            border-radius: 14px; background: #f7f1e8; color: var(--muted);
        }
        .selected-type b { color: var(--maroon-dark); }
        .selected-type.is-preparing { background: #fff3cd; color: #785b00; border: 1px solid #dfbf68; }
        .selected-type.is-ready { background: #e8f6ed; color: #116735; border: 1px solid #78bd91; }
        .selected-type.is-ready b { color: #0b5c30; }
        .selected-type.is-error { background: #fdebea; color: #a31d16; border: 1px solid #df8b85; }
        .repeat-notice {
            margin: -4px 0 12px; padding: 10px 13px;
            border: 1px solid #dfbf68; border-radius: 13px;
            background: #fff3cd; color: #6f5200;
            font-size: 13px; font-weight: 900; text-align: center;
        }
        .preview {
            min-height: 150px; max-height: 390px; overflow: auto;
            padding: 15px; border: 1px solid #eadcc5; border-radius: 16px;
            background: #fffaf0; line-height: 1.7; font-size: 14px;
        }
        .action-stack { display: grid; gap: 9px; margin-top: 13px; }
        .primary, .secondary, .danger, .pause-btn {
            width: 100%; border: 0; border-radius: 14px; padding: 14px;
            color: white; font-weight: 900;
        }
        .primary { background: linear-gradient(135deg, var(--maroon-dark), var(--maroon)); font-size: 16px; }
        .pause-btn { background: #b06b00; }
        .secondary { background: #665b55; }
        .danger { background: var(--red); }
        .primary:disabled, .pause-btn:disabled, .danger:disabled { opacity: .45; cursor: not-allowed; }
        .playback-controls { display: grid; grid-template-columns: 1.25fr 1fr 1fr; gap: 9px; }
        .utility-controls { display: grid; grid-template-columns: 1fr 1fr; gap: 9px; }
        .mini-note { margin-top: 12px; color: var(--muted); font-size: 12px; line-height: 1.5; }
        .voice-quick-panel {
            margin-top: 14px;
            padding: 16px;
            border: 2px solid rgba(128,0,0,.24);
            border-radius: 20px;
            background: linear-gradient(145deg, #ffffff, #fff7e9);
            box-shadow: var(--shadow);
        }
        .voice-quick-head {
            display: flex;
            justify-content: space-between;
            align-items: center;
            gap: 12px;
            margin-bottom: 12px;
        }
        .voice-quick-title {
            margin: 0;
            color: var(--maroon-dark);
            font-size: 18px;
            font-weight: 900;
        }
        .voice-quick-note {
            color: var(--muted);
            font-size: 12.5px;
        }
        .voice-choice-grid {
            display: grid;
            grid-template-columns: repeat(2, minmax(0, 1fr)) auto;
            gap: 10px;
        }
        .voice-choice-btn, .voice-test-btn {
            min-height: 58px;
            padding: 11px 14px;
            border: 1px solid #ddcfba;
            border-radius: 15px;
            background: white;
            color: var(--ink);
            font-weight: 900;
            text-align: left;
        }
        .voice-choice-btn small {
            display: block;
            margin-top: 3px;
            color: var(--muted);
            font-weight: 600;
        }
        .voice-choice-btn.active {
            border-color: var(--maroon);
            color: var(--maroon-dark);
            background: #fff0f0;
            box-shadow: inset 0 0 0 1px var(--maroon);
        }
        .voice-test-btn {
            min-width: 165px;
            text-align: center;
            color: white;
            border-color: var(--maroon);
            background: var(--maroon);
        }
        .voice-choice-btn:disabled, .voice-test-btn:disabled {
            opacity: .45;
            cursor: not-allowed;
        }
        .pass-train-list { display: grid; gap: 10px; }
        #passFields { scroll-margin-top: 16px; }
        #passFields.focus-attention { animation: passPanelAttention .65s ease 2; border-style: solid; }
        @keyframes passPanelAttention {
            0%, 100% { box-shadow: 0 0 0 0 rgba(128,0,0,0); }
            50% { box-shadow: 0 0 0 5px rgba(128,0,0,.18); }
        }
        .pass-train-item {
            padding: 12px; border: 1px solid #eadcc5; border-radius: 14px; background: #fff;
        }
        .pass-train-head {
            display: flex; align-items: center; justify-content: space-between; gap: 10px; margin-bottom: 10px;
            color: var(--maroon-dark);
        }
        .pass-platform-grid { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; }
        .pass-platform-btn {
            min-height: 64px; padding: 8px 5px; border: 2px solid #ddcfba; border-radius: 13px;
            background: #fffaf2; color: var(--muted); font-weight: 800; cursor: pointer;
        }
        .pass-platform-btn strong { display: block; margin-top: 2px; color: var(--maroon-dark); font-size: 24px; line-height: 1; }
        .pass-platform-btn.active {
            border-color: var(--maroon); background: var(--maroon); color: #fff;
            box-shadow: inset 0 0 0 1px var(--maroon), 0 3px 9px rgba(128,0,0,.12);
        }
        .pass-platform-btn.active strong { color: #fff; }
        .pass-actions { display: grid; gap: 7px; margin-top: 10px; }
        .pass-add-btn, .pass-remove-btn {
            border: 1px solid #d8c9b7; border-radius: 11px; padding: 9px 12px; font-weight: 850;
        }
        .pass-add-btn { color: white; background: var(--maroon); }
        .pass-remove-btn { color: var(--red); background: #fff3f2; }
        .hidden { display: none !important; }

        @media (max-width: 860px) {
            body { padding: 9px; }
            .topbar { border-radius: 18px; padding: 15px; }
            .status { min-width: auto; }
            .layout { grid-template-columns: 1fr; }
            .sticky { position: static; }
        }
        @media (max-width: 560px) {
            .topbar { align-items: flex-start; }
            .logo { width: 44px; height: 44px; font-size: 23px; }
            .status { font-size: 12px; padding: 8px 10px; }
            .language-grid { grid-template-columns: 1fr; }
            .lang-btn { min-height: 52px; text-align: left; }
            .announce-grid, .field-grid, .platform-row { grid-template-columns: 1fr; }
            .train-summary { grid-template-columns: 64px 1fr; }
            .train-number { min-width: 64px; font-size: 19px; }
            .voice-choice-grid { grid-template-columns: 1fr; }
            .voice-test-btn { width: 100%; min-width: 0; }
            .playback-controls { grid-template-columns: 1fr; }
        }
    </style>
</head>
<body>
<main class="app">
    <header class="topbar">
        <div class="brand">
            <div class="logo">🚆</div>
            <div>
                <h1>ระบบประกาศสถานี{{ station.name_th }}</h1>
                <p class="subtitle">เลือกภาษา เลือกเสียง แล้วกดประกาศได้ทันที</p>
            </div>
        </div>
        <div class="status" id="statusText">พร้อมใช้งาน</div>
        <div class="progress" id="loadingBar"></div>
    </header>

    <nav class="system-nav">
        <a class="active" href="{{ url_for('index') }}">📢 หน้าประกาศ</a>
        {% if current_user.role == 'admin' %}
        <a href="{{ url_for('admin_schedules') }}">🚆 จัดการตารางรถ</a>
        <a href="{{ url_for('admin_users') }}">👥 บัญชีผู้ใช้</a>
        <a href="{{ url_for('audio_library_page') }}">🎵 คลังเสียงสำรอง</a>
        {% endif %}
        {% if current_user.role in ['admin', 'auditor'] %}
        <a href="{{ url_for('history_page') }}">🕘 ประวัติการประกาศ</a>
        {% endif %}
        <a href="{{ url_for('health_page') }}">🩺 ตรวจสุขภาพระบบ</a>
        <span class="nav-user">{{ current_user.display_name }} · {{ role_labels[current_user.role] }}</span>
        <a href="{{ url_for('logout') }}">ออกจากระบบ</a>
    </nav>

    <section class="voice-quick-panel" id="thaiVoiceSettings">
        <div class="voice-quick-head">
            <div>
                <h2 class="voice-quick-title">🔊 เลือกเสียงประกาศ</h2>
                <div class="voice-quick-note" id="voiceHelper">เสียงที่เลือกจะใช้เพศเดียวกันทั้งภาษาไทยและภาษาอังกฤษ</div>
            </div>
        </div>
        <input type="hidden" id="thai_voice" value="{{ voice_name }}">
        <div class="voice-choice-grid">
            <button type="button"
                    class="voice-choice-btn {% if voice_name == 'th-TH-PremwadeeNeural' %}active{% endif %}"
                    data-voice="th-TH-PremwadeeNeural"
                    onclick="setThaiVoice('th-TH-PremwadeeNeural', this)">
                👩 เสียงผู้หญิง
                <small>ไทย: Premwadee · อังกฤษ: Jenny</small>
            </button>
            <button type="button"
                    class="voice-choice-btn {% if voice_name == 'th-TH-NiwatNeural' %}active{% endif %}"
                    data-voice="th-TH-NiwatNeural"
                    onclick="setThaiVoice('th-TH-NiwatNeural', this)">
                👨 เสียงผู้ชาย
                <small>ไทย: Niwat · อังกฤษ: Guy</small>
            </button>
            <button type="button" class="voice-test-btn" onclick="testStationVoice()">▶ ทดลองเสียง</button>
        </div>
    </section>

    <section class="layout">
        <div class="stack">
            <section class="card">
                <div class="card-head"><h2 class="step-title"><span class="step">1</span> เลือกภาษาประกาศ</h2></div>
                <div class="card-body">
                    <input type="hidden" id="announce_mode" value="thai_only">
                    <div class="language-grid">
                        <button type="button" class="lang-btn active" data-mode="thai_only" onclick="setLanguage('thai_only', this)">🇹🇭 ภาษาไทย<small>ประกาศภาษาเดียว</small></button>
                        <button type="button" class="lang-btn" data-mode="english_only" onclick="setLanguage('english_only', this)">🇬🇧 English<small>English only</small></button>
                        <button type="button" class="lang-btn" data-mode="bilingual" onclick="setLanguage('bilingual', this)">🇹🇭 + 🇬🇧 สองภาษา<small>ไทย แล้วอังกฤษ</small></button>
                    </div>
                    <div class="helper">เสียงภาษาอังกฤษจะเปลี่ยนเป็นผู้หญิงหรือผู้ชายให้ตรงกับเสียงที่เลือกด้านบนโดยอัตโนมัติ</div>
                </div>
            </section>

            <section class="card">
                <div class="card-head"><h2 class="step-title"><span class="step">2</span> เลือกขบวนและชานชาลา</h2></div>
                <div class="card-body">
                    <p class="helper" style="margin:0 0 12px;">เลือกได้สูงสุด 3 ขบวน เมนูขายตั๋ว รอรับโดยสาร รถล่าช้า งดเดินขบวน และปรับต้นทาง–ปลายทาง จะประกาศขบวนที่เลือกทั้งหมดร่วมกัน</p>

                    <div class="train-pickers">
                        <div class="train-picker primary-train">
                            <div class="train-picker-head">
                                <div class="train-picker-title"><span class="train-order">1</span> ขบวนที่ 1</div>
                                <span class="train-role">ขบวนหลัก</span>
                            </div>
                            <label for="train_select">เลือกขบวนรถ</label>
                            <select id="train_select" onchange="autoFill(1)">
                                <option value="">-- เลือกขบวนรถ --</option>
                                <optgroup label="ขาเข้า กรุงเทพ (หัวลำโพง)">
                                {% for train in inbound %}<option value="{{ train.label }}">{{ train.label }}</option>{% endfor %}
                                </optgroup>
                                <optgroup label="ขาออก ไปทางตะวันออก">
                                {% for train in outbound %}<option value="{{ train.label }}">{{ train.label }}</option>{% endfor %}
                                </optgroup>
                            </select>
                            <div class="train-summary" id="trainSummary">
                                <div class="train-number" id="summaryNum">–</div>
                                <div class="route" id="summaryRoute">ยังไม่ได้เลือกขบวนรถ</div>
                                <div class="train-meta" id="summaryMeta">เมื่อเลือกขบวน ระบบจะเติมข้อมูลให้อัตโนมัติ</div>
                            </div>
                            <div class="platform-row">
                                <div>
                                    <label for="platform">ชานชาลาที่</label>
                                    <select id="platform" onchange="syncPlatformDefaults(1)">
<option value="" selected>-- เลือกชานชาลาจริง --</option>
                                        <option value="1">ชานชาลาที่ 1</option>
                                        <option value="2">ชานชาลาที่ 2</option>
                                        <option value="3">ชานชาลาที่ 3</option>
                                    </select>
                                </div>
                            </div>
                            <details class="advanced">
                                <summary>แก้ไขรายละเอียดขบวนที่ 1</summary>
                                <div class="advanced-content field-grid">
                                    <div><label>ขบวนที่</label><input type="text" id="num" oninput="refreshSummary(1)"></div>
                                    <input type="hidden" id="time"><div><label>เวลาถึง (ตามตาราง)</label><input type="text" id="arrival_time" oninput="refreshSummary(1)" placeholder="เช่น 5 นาฬิกา 39 นาที"></div><div><label>เวลาออก / เวลาเดิม</label><input type="text" id="departure_time" oninput="refreshSummary(1)" placeholder="เช่น 5 นาฬิกา 40 นาที"></div>
                                    <div><label>ต้นทาง</label><input type="text" id="origin" oninput="refreshSummary(1)"></div>
                                    <div><label>ปลายทาง</label><input type="text" id="dest" oninput="refreshSummary(1)"></div>
                                    <div class="full"><label>สถานีต่อไป</label><input type="text" id="next_station" oninput="refreshSummary(1)"></div>
                                </div>
                            </details>
                        </div>

                        <div class="train-picker">
                            <div class="train-picker-head">
                                <div class="train-picker-title"><span class="train-order">2</span> ขบวนที่ 2</div>
                                <span class="train-role">ไม่บังคับ</span>
                            </div>
                            <label for="train_select_2">เลือกขบวนรถ</label>
                            <select id="train_select_2" onchange="autoFill(2)">
                                <option value="">-- ยังไม่เลือกขบวนที่ 2 --</option>
                                <optgroup label="ขาเข้า กรุงเทพ (หัวลำโพง)">
                                {% for train in inbound %}<option value="{{ train.label }}">{{ train.label }}</option>{% endfor %}
                                </optgroup>
                                <optgroup label="ขาออก ไปทางตะวันออก">
                                {% for train in outbound %}<option value="{{ train.label }}">{{ train.label }}</option>{% endfor %}
                                </optgroup>
                            </select>
                            <div class="train-summary" id="trainSummary2">
                                <div class="train-number" id="summaryNum2">–</div>
                                <div class="route" id="summaryRoute2">ยังไม่ได้เลือกขบวนที่ 2</div>
                                <div class="train-meta" id="summaryMeta2">ใช้เมื่อมีขบวนรถเข้าพร้อมกัน</div>
                            </div>
                            <div class="platform-row">
                                <div>
                                    <label for="platform_2">ชานชาลาที่</label>
                                    <select id="platform_2" onchange="syncPlatformDefaults(2)">
<option value="" selected>-- เลือกชานชาลาจริง --</option>
                                        <option value="1">ชานชาลาที่ 1</option>
                                        <option value="2">ชานชาลาที่ 2</option>
                                        <option value="3">ชานชาลาที่ 3</option>
                                    </select>
                                </div>
                            </div>
                            <details class="advanced">
                                <summary>แก้ไขรายละเอียดขบวนที่ 2</summary>
                                <div class="advanced-content field-grid">
                                    <div><label>ขบวนที่</label><input type="text" id="num_2" oninput="refreshSummary(2)"></div>
                                    <input type="hidden" id="time_2"><div><label>เวลาถึง (ตามตาราง)</label><input type="text" id="arrival_time_2" oninput="refreshSummary(2)" placeholder="เช่น 5 นาฬิกา 39 นาที"></div><div><label>เวลาออก / เวลาเดิม</label><input type="text" id="departure_time_2" oninput="refreshSummary(2)" placeholder="เช่น 5 นาฬิกา 40 นาที"></div>
                                    <div><label>ต้นทาง</label><input type="text" id="origin_2" oninput="refreshSummary(2)"></div>
                                    <div><label>ปลายทาง</label><input type="text" id="dest_2" oninput="refreshSummary(2)"></div>
                                    <div class="full"><label>สถานีต่อไป</label><input type="text" id="next_station_2" oninput="refreshSummary(2)"></div>
                                </div>
                            </details>
                        </div>

                        <div class="third-train-toggle" id="train3ToggleWrap">
                            <button type="button" class="third-train-add" onclick="showThirdTrain()">＋ เพิ่มขบวนที่ 3</button>
                            <div class="helper">กดเมื่อจำเป็นต้องประกาศพร้อมกัน 3 ขบวน</div>
                        </div>

                        <div class="train-picker hidden" id="trainPicker3">
                            <div class="train-picker-head">
                                <div class="train-picker-title"><span class="train-order">3</span> ขบวนที่ 3</div>
                                <button type="button" class="pass-remove-btn" onclick="hideThirdTrain()">− นำขบวนที่ 3 ออก</button>
                            </div>
                            <label for="train_select_3">เลือกขบวนรถ</label>
                            <select id="train_select_3" onchange="autoFill(3)">
                                <option value="">-- ยังไม่เลือกขบวนที่ 3 --</option>
                                <optgroup label="ขาเข้า กรุงเทพ (หัวลำโพง)">
                                {% for train in inbound %}<option value="{{ train.label }}">{{ train.label }}</option>{% endfor %}
                                </optgroup>
                                <optgroup label="ขาออก ไปทางตะวันออก">
                                {% for train in outbound %}<option value="{{ train.label }}">{{ train.label }}</option>{% endfor %}
                                </optgroup>
                            </select>
                            <div class="train-summary" id="trainSummary3">
                                <div class="train-number" id="summaryNum3">–</div>
                                <div class="route" id="summaryRoute3">ยังไม่ได้เลือกขบวนที่ 3</div>
                                <div class="train-meta" id="summaryMeta3">ใช้เมื่อมีขบวนรถเข้าพร้อมกัน 3 ขบวน</div>
                            </div>
                            <div class="platform-row">
                                <div>
                                    <label for="platform_3">ชานชาลาที่</label>
                                    <select id="platform_3" onchange="syncPlatformDefaults(3)">
<option value="" selected>-- เลือกชานชาลาจริง --</option>
                                        <option value="1">ชานชาลาที่ 1</option>
                                        <option value="2">ชานชาลาที่ 2</option>
                                        <option value="3">ชานชาลาที่ 3</option>
                                    </select>
                                </div>
                            </div>
                            <details class="advanced">
                                <summary>แก้ไขรายละเอียดขบวนที่ 3</summary>
                                <div class="advanced-content field-grid">
                                    <div><label>ขบวนที่</label><input type="text" id="num_3" oninput="refreshSummary(3)"></div>
                                    <input type="hidden" id="time_3"><div><label>เวลาถึง (ตามตาราง)</label><input type="text" id="arrival_time_3" oninput="refreshSummary(3)" placeholder="เช่น 5 นาฬิกา 39 นาที"></div><div><label>เวลาออก / เวลาเดิม</label><input type="text" id="departure_time_3" oninput="refreshSummary(3)" placeholder="เช่น 5 นาฬิกา 40 นาที"></div>
                                    <div><label>ต้นทาง</label><input type="text" id="origin_3" oninput="refreshSummary(3)"></div>
                                    <div><label>ปลายทาง</label><input type="text" id="dest_3" oninput="refreshSummary(3)"></div>
                                    <div class="full"><label>สถานีต่อไป</label><input type="text" id="next_station_3" oninput="refreshSummary(3)"></div>
                                </div>
                            </details>
                        </div>
                    </div>

                    <div class="station-row">
                        <label for="current">สถานีปัจจุบัน</label>
                        <input type="text" id="current" value="{{ station.name_th }}" readonly>
                    </div>
                </div>
            </section>

            <section class="card">
                <div class="card-head"><h2 class="step-title"><span class="step">3</span> เลือกประเภทประกาศ</h2></div>
                <div class="card-body">
                    <div class="announce-grid">
                        {% for group, buttons in grouped_buttons.items() %}
                            {% for button in buttons %}
                            <button type="button" class="announce-option" data-index="{{ button.idx }}" data-title="{{ button.title }}" onclick="selectAnnouncement({{ button.idx }}, this)">
                                <strong>{{ button.title }}</strong><span>{{ button.hint }}</span>
                            </button>
                            {% endfor %}
                        {% endfor %}
                    </div>

                    <div class="conditional" id="delayFields">
                        <p class="conditional-title">ข้อมูลรถล่าช้า</p>
                        <div id="delayTrain1">
                            <label for="delay_time" id="delayLabel1">ขบวนที่ 1 — คาดว่าจะถึงเวลา</label>
                            <input type="text" id="delay_time" placeholder="เช่น 19 นาฬิกา 30 นาที">
                        </div>
                        <div id="delayTrain2" class="hidden" style="margin-top:10px;">
                            <label for="delay_time_2" id="delayLabel2">ขบวนที่ 2 — คาดว่าจะถึงเวลา</label>
                            <input type="text" id="delay_time_2" placeholder="เช่น 20 นาฬิกา 10 นาที">
                        </div>
                        <div id="delayTrain3" class="hidden" style="margin-top:10px;">
                            <label for="delay_time_3" id="delayLabel3">ขบวนที่ 3 — คาดว่าจะถึงเวลา</label>
                            <input type="text" id="delay_time_3" placeholder="เช่น 20 นาฬิกา 30 นาที">
                        </div>
                    </div>

                    <div class="conditional" id="passFields">
                        <input type="hidden" id="pass_count" value="1">

                        <div class="pass-train-list">
                            <div class="pass-train-item" id="passTrain1">
                                <div class="pass-train-head">
                                    <b>รถผ่านทางที่ 1</b>
                                    <span class="train-role">รายการหลัก</span>
                                </div>
                                <div class="field-grid">
                                    <div id="trainTypeWrap">
                                        <label for="train_type">ประเภทรถ</label>
                                        <select id="train_type">
                                            <option value="ทั่วไป">รถผ่านทั่วไป</option>
                                            <option value="สินค้า">สินค้า</option>
                                            <option value="ด่วนพิเศษ">ด่วนพิเศษ</option>
                                            <option value="พิเศษ">พิเศษ</option>
                                            <option value="รถจักรเปล่า">รถจักรเปล่า</option>
                                        </select>
                                    </div>
                                    <div class="full">
                                        <label>เลือกชานชาลาที่รถผ่าน</label>
                                        <input type="hidden" id="pass_platform" value="">
                                        <div class="pass-platform-grid" data-platform-target="pass_platform">
                                            <button type="button" class="pass-platform-btn active" data-platform="1" onclick="selectPassPlatform('pass_platform','1')">ชานชาลา<strong>1</strong></button>
                                            <button type="button" class="pass-platform-btn" data-platform="2" onclick="selectPassPlatform('pass_platform','2')">ชานชาลา<strong>2</strong></button>
                                            <button type="button" class="pass-platform-btn" data-platform="3" onclick="selectPassPlatform('pass_platform','3')">ชานชาลา<strong>3</strong></button>
                                        </div>
                                    </div>
                                </div>
                            </div>

                            <div class="pass-train-item hidden" id="passTrain2">
                                <div class="pass-train-head">
                                    <b>รถผ่านทางที่ 2</b>
                                    <button type="button" class="pass-remove-btn" onclick="removePassTrain(2)">− ลบ</button>
                                </div>
                                <div class="field-grid">
                                    <div>
                                        <label for="train_type_2">ประเภทรถ</label>
                                        <select id="train_type_2">
                                            <option value="ทั่วไป">รถผ่านทั่วไป</option>
                                            <option value="สินค้า">สินค้า</option>
                                            <option value="ด่วนพิเศษ">ด่วนพิเศษ</option>
                                            <option value="พิเศษ">พิเศษ</option>
                                            <option value="รถจักรเปล่า">รถจักรเปล่า</option>
                                        </select>
                                    </div>
                                    <div class="full">
                                        <label>เลือกชานชาลาที่รถผ่าน</label>
                                        <input type="hidden" id="pass_platform_2" value="">
                                        <div class="pass-platform-grid" data-platform-target="pass_platform_2">
                                            <button type="button" class="pass-platform-btn" data-platform="1" onclick="selectPassPlatform('pass_platform_2','1')">ชานชาลา<strong>1</strong></button>
                                            <button type="button" class="pass-platform-btn active" data-platform="2" onclick="selectPassPlatform('pass_platform_2','2')">ชานชาลา<strong>2</strong></button>
                                            <button type="button" class="pass-platform-btn" data-platform="3" onclick="selectPassPlatform('pass_platform_2','3')">ชานชาลา<strong>3</strong></button>
                                        </div>
                                    </div>
                                </div>
                            </div>

                            <div class="pass-train-item hidden" id="passTrain3">
                                <div class="pass-train-head">
                                    <b>รถผ่านทางที่ 3</b>
                                    <button type="button" class="pass-remove-btn" onclick="removePassTrain(3)">− ลบ</button>
                                </div>
                                <div class="field-grid">
                                    <div>
                                        <label for="train_type_3">ประเภทรถ</label>
                                        <select id="train_type_3">
                                            <option value="ทั่วไป">รถผ่านทั่วไป</option>
                                            <option value="สินค้า">สินค้า</option>
                                            <option value="ด่วนพิเศษ">ด่วนพิเศษ</option>
                                            <option value="พิเศษ">พิเศษ</option>
                                            <option value="รถจักรเปล่า">รถจักรเปล่า</option>
                                        </select>
                                    </div>
                                    <div class="full">
                                        <label>เลือกชานชาลาที่รถผ่าน</label>
                                        <input type="hidden" id="pass_platform_3" value="">
                                        <div class="pass-platform-grid" data-platform-target="pass_platform_3">
                                            <button type="button" class="pass-platform-btn" data-platform="1" onclick="selectPassPlatform('pass_platform_3','1')">ชานชาลา<strong>1</strong></button>
                                            <button type="button" class="pass-platform-btn" data-platform="2" onclick="selectPassPlatform('pass_platform_3','2')">ชานชาลา<strong>2</strong></button>
                                            <button type="button" class="pass-platform-btn active" data-platform="3" onclick="selectPassPlatform('pass_platform_3','3')">ชานชาลา<strong>3</strong></button>
                                        </div>
                                    </div>
                                </div>
                            </div>
                        </div>

                        <div id="multiPassControls" class="pass-actions">
                            <button type="button" class="pass-add-btn" id="addPassTrainButton" onclick="addPassTrain()">＋ เพิ่มรถผ่านอีกทาง</button>
                            <div class="helper">เพิ่มได้สูงสุด 3 ทาง ระบบจะรวมข้อความให้อัตโนมัติเมื่อรถผ่านพร้อมกัน</div>
                        </div>
                    </div>

                    <div class="conditional" id="customFields">
                        <p class="conditional-title">ข้อความประกาศเอง</p>
                        <div id="thaiCustomWrap">
                            <label for="custom_text">ข้อความภาษาไทย</label>
                            <textarea id="custom_text" placeholder="พิมพ์ข้อความภาษาไทยที่ต้องการประกาศ"></textarea>
                        </div>
                        <div id="englishCustomWrap" class="hidden" style="margin-top:10px;">
                            <label for="custom_text_en">English announcement</label>
                            <textarea id="custom_text_en" placeholder="Type the English announcement"></textarea>
                        </div>
                    </div>

                    <div class="conditional" id="disruptionFields">
                        <p class="conditional-title" id="disruptionTitle">ข้อมูลการเปลี่ยนแปลงการเดินรถ</p>
                        <p class="helper" style="margin:0 0 12px;">วันที่มีผลและวันที่สิ้นสุดไม่บังคับกรอก เว้นว่างได้หากยังไม่ทราบกำหนด</p>
                        <div class="field-grid">
                            <div>
                                <label for="effective_from">มีผลตั้งแต่วันที่ (ไม่บังคับ)</label>
                                <input type="date" id="effective_from">
                            </div>
                            <div>
                                <label for="effective_to">ถึงวันที่ (ไม่บังคับ)</label>
                                <input type="date" id="effective_to">
                            </div>
                            <div class="full">
                                <label for="disruption_reason">สาเหตุ (ภาษาไทย — ไม่บังคับ)</label>
                                <input type="text" id="disruption_reason" placeholder="เช่น สถานการณ์น้ำท่วม">
                            </div>
                            <div class="full">
                                <label for="disruption_reason_en">Reason in English (optional)</label>
                                <input type="text" id="disruption_reason_en" placeholder="For example: flooding">
                            </div>
                        </div>
                        <div id="routeChangeFields" class="hidden" style="margin-top:14px;">
                            <p class="helper">แก้สถานีต้นทางหรือปลายทางของแต่ละขบวนตามเส้นทางที่ให้บริการจริง หากเปลี่ยนเพียงด้านเดียว ให้คงอีกด้านเป็นสถานีเดิม และระบุช่วงที่งดให้บริการถ้ามี</p>
                            <div class="train-picker route-change-train" id="routeChangeTrain1">
                                <b id="routeChangeLabel1">ขบวนที่ 1</b>
                                <div class="field-grid">
                                    <div><label for="route_origin">ต้นทางที่ให้บริการจริง</label><input id="route_origin" type="text"></div>
                                    <div><label for="route_dest">ปลายทางที่ให้บริการจริง</label><input id="route_dest" type="text"></div>
                                    <div><label for="suspended_from">งดให้บริการตั้งแต่สถานี</label><input id="suspended_from" type="text" placeholder="ถ้ามี"></div>
                                    <div><label for="suspended_to">ถึงสถานี</label><input id="suspended_to" type="text" placeholder="ถ้ามี"></div>
                                </div>
                            </div>
                            <div class="train-picker route-change-train hidden" id="routeChangeTrain2" style="margin-top:10px;">
                                <b id="routeChangeLabel2">ขบวนที่ 2</b>
                                <div class="field-grid">
                                    <div><label for="route_origin_2">ต้นทางที่ให้บริการจริง</label><input id="route_origin_2" type="text"></div>
                                    <div><label for="route_dest_2">ปลายทางที่ให้บริการจริง</label><input id="route_dest_2" type="text"></div>
                                    <div><label for="suspended_from_2">งดให้บริการตั้งแต่สถานี</label><input id="suspended_from_2" type="text" placeholder="ถ้ามี"></div>
                                    <div><label for="suspended_to_2">ถึงสถานี</label><input id="suspended_to_2" type="text" placeholder="ถ้ามี"></div>
                                </div>
                            </div>
                            <div class="train-picker route-change-train hidden" id="routeChangeTrain3" style="margin-top:10px;">
                                <b id="routeChangeLabel3">ขบวนที่ 3</b>
                                <div class="field-grid">
                                    <div><label for="route_origin_3">ต้นทางที่ให้บริการจริง</label><input id="route_origin_3" type="text"></div>
                                    <div><label for="route_dest_3">ปลายทางที่ให้บริการจริง</label><input id="route_dest_3" type="text"></div>
                                    <div><label for="suspended_from_3">งดให้บริการตั้งแต่สถานี</label><input id="suspended_from_3" type="text" placeholder="ถ้ามี"></div>
                                    <div><label for="suspended_to_3">ถึงสถานี</label><input id="suspended_to_3" type="text" placeholder="ถ้ามี"></div>
                                </div>
                            </div>
                        </div>
                    </div>

                </div>
            </section>
        </div>

        <aside class="card sticky">
            <div class="card-head"><h2 class="step-title"><span class="step">4</span> ตรวจสอบและประกาศ</h2></div>
            <div class="card-body">
                <div class="selected-type" id="selectedType"><b>ยังไม่ได้เลือกประเภทประกาศ</b><br>เลือกปุ่มในขั้นตอนที่ 3 ก่อน</div>
                <div class="repeat-notice hidden" id="repeatNotice">🔁 ประกาศรถผ่านอัตโนมัติ 2 รอบ · เว้นรอบละ 1.8 วินาที</div>
                <div class="preview" id="previewBox"><b>ตัวอย่างข้อความประกาศ</b><br><br>เมื่อกดเริ่มประกาศ ระบบจะสร้างข้อความและไฟล์เสียงตามภาษาที่เลือก</div>
                <div class="action-stack">
                    <div class="playback-controls">
                        <button type="button" class="primary" id="playButton" onclick="playOrResumeAudio()" disabled>▶ เริ่มประกาศ</button>
                        <button type="button" class="pause-btn" id="pauseButton" onclick="pauseAudio()" disabled>⏸ พักเสียง</button>
                        <button type="button" class="danger" id="stopButton" onclick="stopAudio()" disabled>■ หยุดเสียง</button>
                    </div>
                    <div class="utility-controls">
                        <button type="button" class="secondary" onclick="testMainSpeaker()">🔊 ทดสอบลำโพง</button>
                        <button type="button" class="secondary" onclick="clearData()">ล้างข้อมูล</button>
                    </div>
                </div>
                <p class="mini-note">เสียงเตือนจะเล่นก่อนเสียงประกาศ โดยเสียงภาษาไทยและภาษาอังกฤษจะใช้เพศเดียวกันตามปุ่มที่เลือกด้านบน</p>
            </div>
        </aside>
    </section>
</main>

<script>
    const trainData = {{ trains_json | safe }};
    let selectedAnnouncement = null;
    let mainPlayer = null;
    let isBusy = false;
    let sharedAudioContext = null;
    let mobileAudioUnlocked = false;
    let preparedAudioKey = "";
    let preparedAudioPromise = null;
    let preparedAudioData = null;
    let prepareTimer = null;
    let playbackState = "idle"; // idle | loading | playing | paused
    let playbackRunId = 0;
    let activePlaybackCancel = null;
    let activeHistoryId = null;
    let activeHistoryPromise = null;
    const playbackAssets = new Map();
    let originalChimeUnavailable = false;
    const PLAYBACK_ASSET_CACHE_LIMIT = 8;
    const PASS_ANNOUNCEMENT_REPEAT_COUNT = 2;
    const PASS_ANNOUNCEMENT_GAP_MS = 1800;

    function byId(id) { return document.getElementById(id); }
    function value(id) { return (byId(id)?.value || "").trim(); }

    function startHistoryRecord(tabIndex) {
        const payload = collectPayload(tabIndex);
        return fetch("/api/history/start", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload)
        }).then(async response => {
            const data = await response.json();
            if (!response.ok || data.status !== "success") throw new Error(data.message || "บันทึกประวัติไม่สำเร็จ");
            return data.history_id;
        }).catch(error => {
            console.warn("History start failed:", error);
            return null;
        });
    }

    function logHistoryEvent(eventType, details = {}) {
        const source = activeHistoryId ? Promise.resolve(activeHistoryId) : activeHistoryPromise;
        if (!source) return Promise.resolve();
        return source.then(historyId => {
            if (!historyId) return;
            return fetch("/api/history/event", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ history_id: historyId, event_type: eventType, details })
            });
        }).catch(error => console.warn("History event failed:", error));
    }

    function setLanguage(mode, button) {
        byId("announce_mode").value = mode;
        document.querySelectorAll(".lang-btn").forEach(btn => btn.classList.remove("active"));
        if (button) button.classList.add("active");
        updateCustomLanguageFields();

        document.querySelectorAll(".voice-choice-btn, .voice-test-btn").forEach(btn => {
            btn.disabled = false;
        });

        if (mode === "english_only") {
            byId("voiceHelper").innerText = "เสียงที่เลือกจะใช้กับภาษาอังกฤษ: ผู้หญิง = Jenny, ผู้ชาย = Guy";
        } else if (mode === "bilingual") {
            byId("voiceHelper").innerText = "โหมดสองภาษา: ไทยและอังกฤษจะใช้เพศเดียวกันตามเสียงที่เลือก";
        } else {
            byId("voiceHelper").innerText = "เสียงที่เลือกจะใช้กับภาษาไทย และคำลงท้ายจะเปลี่ยนเป็นครับหรือค่ะอัตโนมัติ";
        }
        invalidatePreparedAudio();
        schedulePrepareAnnouncement();
    }

    function setThaiVoice(voice, button) {
        byId("thai_voice").value = voice;
        document.querySelectorAll(".voice-choice-btn").forEach(btn => btn.classList.remove("active"));
        if (button) button.classList.add("active");
        try { localStorage.setItem("station_voice_" + window.STATION_CONTEXT.id, voice); } catch (e) {}
        const voiceName = voice === "th-TH-NiwatNeural" ? "เสียงผู้ชาย" : "เสียงผู้หญิง";
        setStatus("เลือก " + voiceName + " แล้ว", "ok");
        invalidatePreparedAudio();
        schedulePrepareAnnouncement();
    }

    function updateCustomLanguageFields() {
        const mode = value("announce_mode") || "thai_only";
        byId("thaiCustomWrap").classList.toggle("hidden", mode === "english_only");
        byId("englishCustomWrap").classList.toggle("hidden", mode === "thai_only");
    }

    function trainSuffix(type) { return type === 1 ? "" : `_${type}`; }
    function summarySuffix(type) { return type === 1 ? "" : String(type); }

    // ค่าเริ่มต้นของสถานี: ขบวนเลขคี่ใช้ชานชาลา 2 และเลขคู่ใช้ชานชาลา 3
    // ระบบเลือกให้เมื่อเลือกขบวนเท่านั้น เจ้าหน้าที่ยังแก้ชานชาลาเองได้ตามปกติ
    function unusedLegacyPlatformForTrainNumber(numberText) {
        const digits = String(numberText || "").replace(/\D/g, "");
        if (!digits) return "1";
        return parseInt(digits, 10) % 2 === 0 ? "3" : "2";
    }

    function autoFill(type) {
        const suffix = trainSuffix(type);
        const selectId = type === 1 ? "train_select" : `train_select_${type}`;
        const data = trainData[value(selectId)];
        if (!data) {
            ["num", "origin", "dest", "time", "arrival_time", "departure_time", "next_station"].forEach(field => {
                const el = byId(field + suffix);
                if (el) el.value = "";
            });
            refreshSummary(type);
            updateDisruptionTrainVisibility(type);
            invalidatePreparedAudio();
            schedulePrepareAnnouncement();
            return;
        }
        byId("num" + suffix).value = data.num || "";
        byId("origin" + suffix).value = data.origin || "";
        byId("dest" + suffix).value = data.dest || "";
        byId("time" + suffix).value = data.time || "";
        byId("arrival_time" + suffix).value = data.arrival_time || "";
        byId("departure_time" + suffix).value = data.departure_time || data.time || "";
        byId("next_station" + suffix).value = data.next || "";
        const platformEl = byId(type === 1 ? "platform" : `platform_${type}`);
        if (platformEl) platformEl.value = "";
        if (type === 1 && byId("pass_platform")) {
            byId("pass_platform").value = platformEl?.value || "";
            updatePassPlatformButtons("pass_platform");
        }
        refreshSummary(type);
        updateDisruptionTrainVisibility(type);
        invalidatePreparedAudio();
        schedulePrepareAnnouncement();
    }

    function showThirdTrain() {
        byId("train3ToggleWrap").classList.add("hidden");
        byId("trainPicker3").classList.remove("hidden");
        setTimeout(() => {
            byId("trainPicker3").scrollIntoView({
                behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth",
                block: "center"
            });
            byId("train_select_3").focus({ preventScroll: true });
        }, 50);
    }

    function hideThirdTrain() {
        ["train_select_3", "num_3", "time_3", "arrival_time_3", "departure_time_3", "origin_3", "dest_3", "next_station_3", "delay_time_3"].forEach(id => {
            if (byId(id)) byId(id).value = "";
        });
        byId("platform_3").value = "";
        const details = byId("trainPicker3").querySelector("details");
        if (details) details.open = false;
        byId("trainPicker3").classList.add("hidden");
        byId("train3ToggleWrap").classList.remove("hidden");
        refreshSummary(3);
        updateDisruptionTrainVisibility(3);
        invalidatePreparedAudio();
        schedulePrepareAnnouncement(120);
    }

    function refreshSummary(type = 1) {
        const suffix = trainSuffix(type);
        const summary = summarySuffix(type);
        const num = value("num" + suffix) || "–";
        const origin = value("origin" + suffix);
        const dest = value("dest" + suffix);
        const arrival = value("arrival_time" + suffix);
        const departure = value("departure_time" + suffix);
        const time = arrival ? `ถึง ${arrival} / ออก ${departure || "ยังไม่ระบุ"}` : departure;
        const next = value("next_station" + suffix);
        byId("summaryNum" + summary).textContent = num;
        byId("summaryRoute" + summary).textContent = origin && dest
            ? `${origin} → ${dest}`
            : (type === 1 ? "ยังไม่ได้เลือกขบวนรถ" : `ยังไม่ได้เลือกขบวนที่ ${type}`);
        const details = [];
        if (time) details.push(time);
        if (next) details.push(`สถานีต่อไป: ${next}`);
        const emptyText = type === 1
            ? "เมื่อเลือกขบวน ระบบจะเติมข้อมูลให้อัตโนมัติ"
            : (type === 2 ? "ใช้เมื่อมีขบวนรถเข้าพร้อมกัน" : "ใช้เมื่อมีขบวนรถเข้าพร้อมกัน 3 ขบวน");
        byId("summaryMeta" + summary).textContent = details.length ? details.join(" • ") : emptyText;
        updateDelayFieldsVisibility();
    }

    function updateDelayFieldsVisibility() {
        [1, 2, 3].forEach(type => {
            const suffix = trainSuffix(type);
            const number = value("num" + suffix);
            const wrapper = byId(`delayTrain${type}`);
            const label = byId(`delayLabel${type}`);
            if (wrapper) wrapper.classList.toggle("hidden", type > 1 && !number);
            if (label) label.textContent = number
                ? `ขบวน ${number} — คาดว่าจะถึงเวลา`
                : `ขบวนที่ ${type} — คาดว่าจะถึงเวลา`;
        });
    }

    function updateDisruptionTrainVisibility(resetType = null) {
        [1, 2, 3].forEach(type => {
            const suffix = trainSuffix(type);
            const number = value("num" + suffix);
            const origin = value("origin" + suffix);
            const dest = value("dest" + suffix);
            const row = byId("routeChangeTrain" + type);
            const label = byId("routeChangeLabel" + type);
            if (row) row.classList.toggle("hidden", !number);
            if (label) label.textContent = number
                ? "ขบวน " + number + " — เดิม " + origin + " ถึง " + dest
                : "ขบวนที่ " + type;

            const routeOrigin = byId("route_origin" + suffix);
            const routeDest = byId("route_dest" + suffix);
            const suspendedFrom = byId("suspended_from" + suffix);
            const suspendedTo = byId("suspended_to" + suffix);
            if (resetType === type) {
                if (routeOrigin) routeOrigin.value = origin;
                if (routeDest) routeDest.value = dest;
                if (suspendedFrom) suspendedFrom.value = "";
                if (suspendedTo) suspendedTo.value = "";
            } else {
                if (routeOrigin && !routeOrigin.value) routeOrigin.value = origin;
                if (routeDest && !routeDest.value) routeDest.value = dest;
            }
        });
    }

    function syncPlatformDefaults(type = 1) {
        if (type === 1 && byId("pass_platform")) {
            byId("pass_platform").value = value("platform");
            updatePassPlatformButtons("pass_platform");
        }
        invalidatePreparedAudio();
        schedulePrepareAnnouncement();
    }

    function resetPassTrainUI(singleOnly = false) {
        byId("pass_count").value = "1";
        byId("passTrain2").classList.add("hidden");
        byId("passTrain3").classList.add("hidden");
        byId("train_type").value = "ทั่วไป";
        byId("train_type_2").value = "ทั่วไป";
        byId("train_type_3").value = "ทั่วไป";
        byId("pass_platform_2").value = "";
        byId("pass_platform_3").value = "";
        ["pass_platform", "pass_platform_2", "pass_platform_3"].forEach(updatePassPlatformButtons);
        byId("multiPassControls").classList.toggle("hidden", singleOnly);
        byId("addPassTrainButton").classList.remove("hidden");
    }

    function updatePassPlatformButtons(targetId) {
        const picker = document.querySelector(`[data-platform-target="${targetId}"]`);
        if (!picker) return;
        const selected = value(targetId);
        picker.querySelectorAll(".pass-platform-btn").forEach(button => {
            button.classList.toggle("active", button.dataset.platform === selected);
        });
    }

    function selectPassPlatform(targetId, platform) {
        const field = byId(targetId);
        if (!field || !["1", "2", "3"].includes(String(platform))) return;
        field.value = String(platform);
        updatePassPlatformButtons(targetId);
        invalidatePreparedAudio();
        schedulePrepareAnnouncement(120);
    }

    function addPassTrain() {
        let count = parseInt(value("pass_count") || "1", 10);
        if (count >= 3) return;
        count += 1;
        byId("pass_count").value = String(count);
        byId(`passTrain${count}`).classList.remove("hidden");
        if (count >= 3) byId("addPassTrainButton").classList.add("hidden");
        invalidatePreparedAudio();
        schedulePrepareAnnouncement(120);
    }

    function removePassTrain(index) {
        let count = parseInt(value("pass_count") || "1", 10);
        if (index < 2 || index > count) return;

        if (index === 2 && count === 3) {
            byId("train_type_2").value = value("train_type_3") || "ทั่วไป";
            byId("pass_platform_2").value = value("pass_platform_3") || "3";
            updatePassPlatformButtons("pass_platform_2");
        }
        byId(`passTrain${count}`).classList.add("hidden");
        count -= 1;
        byId("pass_count").value = String(Math.max(1, count));
        byId("addPassTrainButton").classList.remove("hidden");
        invalidatePreparedAudio();
        schedulePrepareAnnouncement(120);
    }

    function selectAnnouncement(index, button) {
        selectedAnnouncement = index;
        document.querySelectorAll(".announce-option").forEach(btn => btn.classList.remove("active"));
        button.classList.add("active");
        byId("repeatNotice").classList.toggle("hidden", !(index === 3 || index === 9));
        refreshPlaybackControls();
        setAudioBuildState("preparing");

        ["delayFields", "passFields", "customFields", "disruptionFields"].forEach(id => byId(id).classList.remove("show"));
        byId("routeChangeFields").classList.add("hidden");
        byId("trainTypeWrap").classList.remove("hidden");
        if (index === 5) byId("delayFields").classList.add("show");
        if (index === 5) updateDelayFieldsVisibility();
        if (index === 3 || index === 9) {
            byId("passFields").classList.add("show");
            resetPassTrainUI(index === 3);
            if (index === 3) byId("trainTypeWrap").classList.add("hidden");
            setTimeout(() => {
                const panel = byId("passFields");
                if (!panel) return;
                panel.classList.add("focus-attention");
                panel.scrollIntoView({
                    behavior: window.matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth",
                    block: "start"
                });
                panel.querySelector('[data-platform-target="pass_platform"] .pass-platform-btn.active')?.focus({ preventScroll: true });
                setTimeout(() => panel.classList.remove("focus-attention"), 1500);
            }, 60);
        }
        if (index === 8) {
            byId("customFields").classList.add("show");
            updateCustomLanguageFields();
        }
        if (index === 13 || index === 14) {
            byId("disruptionFields").classList.add("show");
            byId("disruptionTitle").textContent = index === 13
                ? "ข้อมูลการงดให้บริการ"
                : "ข้อมูลการปรับต้นทาง–ปลายทาง";
            byId("routeChangeFields").classList.toggle("hidden", index !== 14);
            updateDisruptionTrainVisibility();
        }
        byId("previewBox").innerHTML = "<b>กำลังเตรียมเสียงล่วงหน้า</b><br><br>เมื่อเสียงพร้อม ปุ่มประกาศจะทำงานได้แทบจะทันที";
        invalidatePreparedAudio();
        schedulePrepareAnnouncement(80);
    }

    function escapeHtml(text) {
        const div = document.createElement("div");
        div.textContent = text == null ? "" : String(text);
        return div.innerHTML;
    }

    function renderServerPreview(html) {
        const safe = escapeHtml(html).replace(/&lt;br\s*\/?&gt;/gi, "<br>");
        byId("previewBox").innerHTML = safe;
    }

    function setAudioBuildState(state) {
        const box = byId("selectedType");
        if (!box || selectedAnnouncement === null) return;
        const title = document.querySelector(".announce-option.active")?.dataset.title || "ประเภทประกาศ";
        box.classList.remove("is-preparing", "is-ready", "is-error");
        if (state === "preparing") {
            box.classList.add("is-preparing");
            box.innerHTML = `<b>${escapeHtml(title)}</b><br>⏳ กำลังสร้างไฟล์เสียง...`;
        } else if (state === "ready") {
            box.classList.add("is-ready");
            box.innerHTML = `<b>${escapeHtml(title)}</b><br>✅ เสียงพร้อมแล้ว`;
        } else if (state === "error") {
            box.classList.add("is-error");
            box.innerHTML = `<b>${escapeHtml(title)}</b><br>⚠️ สร้างไฟล์เสียงไม่สำเร็จ`;
        } else {
            box.innerHTML = `<b>${escapeHtml(title)}</b><br>กรุณากรอกข้อมูลให้ครบเพื่อสร้างเสียง`;
        }
    }

    function selectedTrainTime(type, tabIndex) {
        const suffix = trainSuffix(type);
        const arrival = value("arrival_time" + suffix);
        const departure = value("departure_time" + suffix);
        return ([2, 5, 6, 10].includes(tabIndex) ? arrival : departure) || value("time" + suffix) || departure;
    }

    function collectPayload(tabIndex) {
        return {
            tab_index: tabIndex,
            announce_mode: value("announce_mode") || "thai_only",
            thai_voice: value("thai_voice") || "th-TH-NiwatNeural",
            num: value("num"), origin: value("origin"), dest: value("dest"), time: selectedTrainTime(1, tabIndex), arrival_time: value("arrival_time"), departure_time: value("departure_time"),
            platform: value("platform"), current: value("current") || window.STATION_CONTEXT.name_th,
            next: value("next_station"), delay: value("delay_time"),
            delay_2: value("delay_time_2"), delay_3: value("delay_time_3"),
            custom_text: value("custom_text"), custom_text_en: value("custom_text_en"),
            effective_from: value("effective_from"), effective_to: value("effective_to"),
            disruption_reason: value("disruption_reason"), disruption_reason_en: value("disruption_reason_en"),
            route_origin: value("route_origin"), route_dest: value("route_dest"),
            suspended_from: value("suspended_from"), suspended_to: value("suspended_to"),
            route_origin_2: value("route_origin_2"), route_dest_2: value("route_dest_2"),
            suspended_from_2: value("suspended_from_2"), suspended_to_2: value("suspended_to_2"),
            route_origin_3: value("route_origin_3"), route_dest_3: value("route_dest_3"),
            suspended_from_3: value("suspended_from_3"), suspended_to_3: value("suspended_to_3"),
            train_type: value("train_type") || "ทั่วไป",
            pass_platform: value("pass_platform"),
            pass_count: value("pass_count") || "1",
            train_type_2: value("train_type_2") || "ทั่วไป",
            pass_platform_2: value("pass_platform_2"),
            train_type_3: value("train_type_3") || "ทั่วไป",
            pass_platform_3: value("pass_platform_3"),
            num_2: value("num_2"), origin_2: value("origin_2"), dest_2: value("dest_2"),
            time_2: selectedTrainTime(2, tabIndex), arrival_time_2: value("arrival_time_2"), departure_time_2: value("departure_time_2"), platform_2: value("platform_2"), next_2: value("next_station_2"),
            num_3: value("num_3"), origin_3: value("origin_3"), dest_3: value("dest_3"),
            time_3: selectedTrainTime(3, tabIndex), arrival_time_3: value("arrival_time_3"), departure_time_3: value("departure_time_3"), platform_3: value("platform_3"), next_3: value("next_station_3")
        };
    }

    function payloadKey(payload) {
        return JSON.stringify(payload);
    }

    function trimPlaybackAssets() {
        for (const [url, asset] of playbackAssets) {
            if (playbackAssets.size <= PLAYBACK_ASSET_CACHE_LIMIT) break;
            if (!asset.src || url === "/audio/chime.mp3" || asset.src === mainPlayer?.src) continue;
            URL.revokeObjectURL(asset.src);
            playbackAssets.delete(url);
        }
    }

    function preparePlaybackAsset(url) {
        const cached = playbackAssets.get(url);
        if (cached) {
            playbackAssets.delete(url);
            playbackAssets.set(url, cached);
            return cached.promise;
        }
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), 15000);
        const asset = { src: "", promise: null };
        asset.promise = fetch(url, { cache: "force-cache", signal: controller.signal })
            .then(async response => {
                if (!response.ok) throw new Error("โหลดไฟล์เสียงไม่สำเร็จ กรุณาลองอีกครั้ง");
                const type = response.headers.get("Content-Type") || "";
                if (type && !/^(audio\/|application\/octet-stream)/i.test(type)) {
                    throw new Error("ไม่พบไฟล์เสียง กรุณารีเฟรชหน้าแล้วลองอีกครั้ง");
                }
                const blob = await response.blob();
                if (!blob.size) throw new Error("ไฟล์เสียงว่าง กรุณาลองอีกครั้ง");
                asset.src = URL.createObjectURL(blob);
                if (url === "/audio/chime.mp3") originalChimeUnavailable = false;
                trimPlaybackAssets();
                return asset.src;
            })
            .catch(error => {
                if (url === "/audio/chime.mp3") originalChimeUnavailable = true;
                if (playbackAssets.get(url) === asset) playbackAssets.delete(url);
                if (error.name === "AbortError") throw new Error("โหลดไฟล์เสียงนานเกินไป กรุณาลองอีกครั้ง");
                throw error;
            })
            .finally(() => clearTimeout(timer));
        playbackAssets.set(url, asset);
        return asset.promise;
    }

    async function preparePlaybackAssets(data) {
        const urls = (data.audio_urls && data.audio_urls.length)
            ? data.audio_urls : [data.audio_url].filter(Boolean);
        if (!urls.length) throw new Error("ไม่พบไฟล์เสียงสำหรับประกาศ");
        await Promise.all([
            // A missing chime uses the existing warning tone when playback begins.
            preparePlaybackAsset("/audio/chime.mp3").catch(() => null),
            ...urls.map(preparePlaybackAsset)
        ]);
    }

    function invalidatePreparedAudio() {
        preparedAudioKey = "";
        preparedAudioPromise = null;
        preparedAudioData = null;
        if (selectedAnnouncement !== null) setAudioBuildState("preparing");
        if (prepareTimer) {
            clearTimeout(prepareTimer);
            prepareTimer = null;
        }
        refreshPlaybackControls();
    }

    async function waitForStationAudio(data, key = null) {
        // The website never exposes the station agent secret to the browser.
        for (let i = 0; i < 90; i++) {
            if (key !== null && preparedAudioKey !== key) return null;
            const r = await fetch("/api/station-tts/status", {
                method: "POST", headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ job_ids: data.job_ids }), cache: "no-store"
            });
            const state = await r.json();
            if (!r.ok || state.status === "error") throw new Error(state.message || "สร้างเสียงไม่สำเร็จ");
            if (state.status === "ready") {
                return { ...data, status: "success", audio_urls: state.audio_urls,
                         audio_url: state.audio_urls[0] || "" };
            }
            if (i === 15 && !state.agent_online) {
                throw new Error("คอมพิวเตอร์สถานียังไม่ได้เปิดโปรแกรมสร้างเสียง กรุณาเปิด 'เริ่มระบบเสียงสถานี.bat' บนคอมพิวเตอร์สถานี");
            }
            await new Promise(resolve => setTimeout(resolve, 1000));
        }
        throw new Error("รอสร้างเสียงนานเกินไป กรุณาตรวจสอบโปรแกรมบนคอมพิวเตอร์สถานี");
    }

    function requestAnnouncementData(tabIndex, background = false) {
        const payload = collectPayload(tabIndex);
        const key = payloadKey(payload);

        if (preparedAudioKey === key && preparedAudioData) {
            return Promise.resolve(preparedAudioData);
        }
        if (preparedAudioKey === key && preparedAudioPromise) {
            return preparedAudioPromise;
        }

        preparedAudioKey = key;
        preparedAudioData = null;

        const requestPromise = fetch("/announce", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(payload)
        }).then(async response => {
            let data = await response.json();
            if (data.status === "pending" && response.ok) {
                data = await waitForStationAudio(data, key);
            }
            if (!data) return null;
            if (!response.ok || data.status !== "success") {
                const error = new Error(data.message || "สร้างเสียงไม่สำเร็จ");
                error.detail = data.detail || "";
                throw error;
            }
            return data;
        }).then(async data => {
            if (!data || preparedAudioKey !== key) return null;
            // Keep the start button waiting until the speech bytes are local.
            await preparePlaybackAssets(data);
            if (preparedAudioKey !== key) return null;
            if (preparedAudioKey === key) {
                preparedAudioData = data;
                preparedAudioPromise = null;
                refreshPlaybackControls();
                if (background) {
                    setAudioBuildState("ready");
                    renderServerPreview(data.text_preview || "-");
                    byId("previewBox").insertAdjacentHTML("afterbegin", "<b>ตัวอย่างข้อความก่อนประกาศ</b><br><br>");
                    if (!isBusy) setStatus("✅ เสียงพร้อมแล้ว", "ok");
                }
            }
            return data;
        }).catch(error => {
            error.announcementKey = key;
            if (preparedAudioKey === key) {
                preparedAudioPromise = null;
                preparedAudioData = null;
                refreshPlaybackControls();
                if (background) setAudioBuildState("error");
            }
            throw error;
        });

        preparedAudioPromise = requestPromise;
        return requestPromise;
    }

    function schedulePrepareAnnouncement(delay = 850) {
        if (prepareTimer) clearTimeout(prepareTimer);
        if (selectedAnnouncement === null) return;

        prepareTimer = setTimeout(() => {
            prepareTimer = null;
            if (validateSelection()) {
                setAudioBuildState("waiting");
                return;
            }
            setAudioBuildState("preparing");
            if (!isBusy) setStatus("กำลังเตรียมเสียงล่วงหน้า...", "work");
            requestAnnouncementData(selectedAnnouncement, true).catch(error => {
                if (error.announcementKey !== preparedAudioKey) return;
                console.warn("Background audio preparation failed:", error);
                if (error.detail) console.warn("Audio generation detail:", error.detail);
                setAudioBuildState("error");
                if (!isBusy) setStatus(error.message || "สร้างไฟล์เสียงไม่สำเร็จ", "error");
            });
        }, Math.max(850, delay));
    }

    function validateSelection() {
        if (selectedAnnouncement === null) return "กรุณาเลือกประเภทประกาศ";
        if ([1, 2, 4, 6, 10, 11].includes(selectedAnnouncement)) {
            for (const type of [1, 2, 3]) {
                if (type > 1 && ![1, 10].includes(selectedAnnouncement)) continue;
                const suffix = trainSuffix(type);
                if ((type === 1 || value("num" + suffix)) && !value("platform" + suffix))
                    return "กรุณาเลือกชานชาลาจริงของขบวนที่ " + type;
                if (selectedAnnouncement === 10 && value("num" + suffix) && !value("next_station" + suffix))
                    return "กรุณาระบุสถานีถัดไปของขบวนที่ " + type;
            }
        }
        if (![7, 8].includes(selectedAnnouncement) && !value("num") && ![3, 9].includes(selectedAnnouncement)) return "กรุณาเลือกขบวนรถ";
        if ([4, 12].includes(selectedAnnouncement) && !value("next_station")) return "ขบวนนี้ยังไม่มีข้อมูลสถานีถัดไป กรุณาตรวจสอบในตารางรถ";
        if (selectedAnnouncement === 3 && !value("pass_platform")) return "กรุณาเลือกชานชาลาจริง";
        if (selectedAnnouncement === 9) {
            const count = Math.max(1, Math.min(3, parseInt(value("pass_count") || "1", 10)));
            const platforms = [value("pass_platform")];
            if (count >= 2) platforms.push(value("pass_platform_2"));
            if (count >= 3) platforms.push(value("pass_platform_3"));
            if (platforms.some(p => !p)) return "กรุณาเลือกชานชาลาจริงของรถที่ผ่านทุกขบวน";
            if (new Set(platforms).size !== platforms.length) return "กรุณาเลือกชานชาลาของรถที่ผ่านแต่ละทางไม่ให้ซ้ำกัน";
        }
        if (selectedAnnouncement === 5 && !value("delay_time")) return "กรุณาระบุเวลาที่คาดว่าจะถึงของขบวนที่ 1";
        if (selectedAnnouncement === 5 && value("num_2") && !value("delay_time_2")) return "กรุณาระบุเวลาที่คาดว่าจะถึงของขบวนที่ 2";
        if (selectedAnnouncement === 5 && value("num_3") && !value("delay_time_3")) return "กรุณาระบุเวลาที่คาดว่าจะถึงของขบวนที่ 3";
        if (selectedAnnouncement === 8) {
            const mode = value("announce_mode");
            if (mode !== "english_only" && !value("custom_text")) return "กรุณาพิมพ์ข้อความภาษาไทย";
            if (mode !== "thai_only" && !value("custom_text_en")) return "กรุณาพิมพ์ข้อความภาษาอังกฤษ";
        }
        if (selectedAnnouncement === 10 && !value("num_2")) return "กรุณาเลือกอย่างน้อยขบวนที่ 1 และขบวนที่ 2";
        if (selectedAnnouncement === 13 || selectedAnnouncement === 14) {
            const start = value("effective_from");
            const end = value("effective_to");
            if (start && end && end < start) return "วันที่สิ้นสุดต้องไม่อยู่ก่อนวันที่เริ่มมีผล";
            if (selectedAnnouncement === 14) {
                for (let type = 1; type <= 3; type++) {
                    const suffix = trainSuffix(type);
                    const number = value("num" + suffix);
                    if (!number) continue;
                    const oldOrigin = value("origin" + suffix);
                    const oldDest = value("dest" + suffix);
                    const newOrigin = value("route_origin" + suffix) || oldOrigin;
                    const newDest = value("route_dest" + suffix) || oldDest;
                    if (newOrigin === oldOrigin && newDest === oldDest) {
                        return "กรุณาแก้ต้นทางหรือปลายทางใหม่ของขบวน " + number;
                    }
                    const suspendedFrom = value("suspended_from" + suffix);
                    const suspendedTo = value("suspended_to" + suffix);
                    if (Boolean(suspendedFrom) !== Boolean(suspendedTo)) {
                        return "กรุณากรอกสถานีต้นทางและสถานีปลายทางของช่วงที่งดให้บริการให้ครบ สำหรับขบวน " + number;
                    }
                }
            }
        }
        return "";
    }

    function setStatus(text, type = "normal") {
        const el = byId("statusText");
        el.textContent = text;
        if (type === "ok") el.style.background = "rgba(23,119,68,.92)";
        else if (type === "error") el.style.background = "rgba(180,35,24,.92)";
        else if (type === "work") el.style.background = "rgba(199,161,42,.96)";
        else el.style.background = "rgba(255,255,255,.12)";
    }

    function refreshPlaybackControls() {
        const playButton = byId("playButton");
        const pauseButton = byId("pauseButton");
        const stopButton = byId("stopButton");
        if (!playButton || !pauseButton || !stopButton) return;

        const selectionComplete = selectedAnnouncement !== null && !validateSelection();
        const audioReady = Boolean(preparedAudioKey && preparedAudioData);
        playButton.textContent = playbackState === "paused"
            ? "▶ เล่นต่อ"
            : (!selectionComplete ? "กรอกข้อมูลให้ครบ" : (!audioReady ? "⏳ กำลังเตรียมเสียง" : "▶ เริ่มประกาศ"));
        playButton.disabled = playbackState === "loading" || playbackState === "playing" || (playbackState === "idle" && (!selectionComplete || !audioReady));
        pauseButton.disabled = playbackState !== "playing";
        stopButton.disabled = !["loading", "playing", "paused"].includes(playbackState);
    }

    function setPlaybackState(state) {
        playbackState = state;
        refreshPlaybackControls();
    }

    function setLoading(active) {
        byId("loadingBar").classList.toggle("active", active);
        document.querySelectorAll(".announce-option, .lang-btn, .voice-choice-btn, .voice-test-btn").forEach(btn => btn.disabled = active);
        refreshPlaybackControls();
    }

    function getMainPlayer() {
        if (!mainPlayer) {
            mainPlayer = new Audio();
            mainPlayer.preload = "auto";
            mainPlayer.setAttribute("playsinline", "");
            mainPlayer.setAttribute("webkit-playsinline", "");
        }
        return mainPlayer;
    }

    function makePlaybackStoppedError() {
        const error = new Error("หยุดการเล่นเสียงแล้ว");
        error.name = "PlaybackStoppedError";
        return error;
    }

    function cancelActivePlayback(resetPosition = true) {
        const cancel = activePlaybackCancel;
        activePlaybackCancel = null;
        if (cancel) {
            try { cancel(); } catch (e) {}
        }
        const player = getMainPlayer();
        try {
            player.pause();
            if (resetPosition) player.currentTime = 0;
        } catch (e) {}
    }

    function beginPlaybackRun() {
        playbackRunId += 1;
        cancelActivePlayback(true);
        setPlaybackState("loading");
        return playbackRunId;
    }

    async function testStationVoice() {
        if (isBusy) return;
        const runId = beginPlaybackRun();
        isBusy = true;
        await unlockMobileAudio();
        if (runId !== playbackRunId) return;
        setLoading(true);
        setStatus("กำลังสร้างเสียงทดสอบ...", "work");
        const testMode = value("announce_mode") || "thai_only";
        byId("previewBox").innerHTML = "<b>กำลังทดสอบเสียง</b><br><br>ระบบกำลังสร้างเสียงตามภาษาและเพศที่เลือก";

        try {
            const response = await fetch("/test-station-voice", {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify({
                    thai_voice: value("thai_voice") || "th-TH-NiwatNeural",
                    announce_mode: testMode
                })
            });
            if (runId !== playbackRunId) throw makePlaybackStoppedError();
            let data = await response.json();
            if (response.ok && data.status === "pending") data = await waitForStationAudio(data);
            if (!response.ok || data.status !== "success") {
                throw new Error(data.message || "สร้างเสียงทดสอบไม่สำเร็จ");
            }
            const testUrls = (data.audio_urls && data.audio_urls.length) ? data.audio_urls : [data.audio_url].filter(Boolean);
            const testLabels = data.audio_labels || [];
            if (!testUrls.length) throw new Error("ไม่พบไฟล์เสียงทดสอบ");
            for (let i = 0; i < testUrls.length; i++) {
                if (runId !== playbackRunId) throw makePlaybackStoppedError();
                setStatus(`กำลังทดสอบ ${testLabels[i] || "เสียง"}`, "ok");
                await playUrl(testUrls[i], { errorText: "ไม่สามารถเล่นเสียงทดสอบได้", runId });
            }
            if (runId !== playbackRunId) throw makePlaybackStoppedError();
            renderServerPreview(data.text_preview || "-");
            setStatus("ทดสอบเสียงเสร็จแล้ว", "ok");
        } catch (err) {
            if (err?.name !== "PlaybackStoppedError" && runId === playbackRunId) {
                console.error(err);
                setStatus("เกิดข้อผิดพลาด", "error");
                byId("previewBox").innerHTML = `<b>เกิดข้อผิดพลาด</b><br><br>${escapeHtml(err.message || String(err))}`;
            }
        } finally {
            if (runId === playbackRunId) {
                setLoading(false);
                isBusy = false;
                setPlaybackState("idle");
            }
        }
    }

    async function playOrResumeAudio() {
        const player = getMainPlayer();
        if (playbackState === "paused") {
            try {
                await player.play();
                setPlaybackState("playing");
                setStatus("เล่นเสียงต่อแล้ว", "ok");
                logHistoryEvent("resume");
            } catch (err) {
                setStatus("เล่นเสียงต่อไม่สำเร็จ", "error");
            }
            return;
        }
        await playSelectedAnnouncement();
    }

    function pauseAudio() {
        if (playbackState !== "playing") return;
        const player = getMainPlayer();
        try {
            player.pause();
            setPlaybackState("paused");
            setStatus("พักเสียงชั่วคราว", "work");
            logHistoryEvent("pause");
        } catch (e) {}
    }

    function stopAudio() {
        if (["loading", "playing", "paused"].includes(playbackState)) {
            logHistoryEvent("stop");
        }
        playbackRunId += 1;
        cancelActivePlayback(true);
        isBusy = false;
        setLoading(false);
        setPlaybackState("idle");
        setStatus("หยุดเสียงแล้ว");
        activeHistoryId = null;
        activeHistoryPromise = null;
    }

    function getAudioContext() {
        try {
            const AudioContext = window.AudioContext || window.webkitAudioContext;
            if (!sharedAudioContext) sharedAudioContext = new AudioContext();
            if (sharedAudioContext.state === "suspended") sharedAudioContext.resume().catch(() => {});
            return sharedAudioContext;
        } catch (e) { return null; }
    }

    async function unlockMobileAudio() {
        getAudioContext();
        if (mobileAudioUnlocked) return;
        const player = getMainPlayer();
        try {
            player.muted = true; player.volume = 0;
            player.src = "/audio/chime.mp3";
            player.currentTime = 0;
            await player.play();
            player.pause();
            try { player.currentTime = 0; } catch (e) {}
            mobileAudioUnlocked = true;
        } catch (e) { console.warn("Mobile audio unlock failed:", e); }
        finally { player.muted = false; player.volume = 1; }
    }

    async function playWarningTone(runId = playbackRunId) {
        const ctx = getAudioContext();
        if (!ctx) throw new Error("เล่นเสียงเตือนไม่ได้ กรุณากดเริ่มประกาศอีกครั้ง");
        if (ctx.state === "suspended") await ctx.resume();
        if (runId !== playbackRunId) throw makePlaybackStoppedError();
        if (ctx.state !== "running") throw new Error("เล่นเสียงเตือนไม่ได้ กรุณากดเริ่มประกาศอีกครั้ง");
        return new Promise((resolve, reject) => {
            let timer = null, gain = null, oscillators = [], finished = false;
            function cleanup() {
                if (timer) clearTimeout(timer);
                for (const osc of oscillators) {
                    try { osc.stop(); osc.disconnect(); } catch (e) {}
                }
                if (gain) gain.disconnect();
                if (activePlaybackCancel === cancelTone) activePlaybackCancel = null;
            }
            function finish(error = null) {
                if (finished) return;
                finished = true;
                cleanup();
                if (error) reject(error);
                else resolve();
            }
            function cancelTone() { finish(makePlaybackStoppedError()); }
            try {
                const startAt = ctx.currentTime + .02;
                gain = ctx.createGain();
                gain.gain.setValueAtTime(.0001, startAt);
                gain.gain.exponentialRampToValueAtTime(.12, startAt + .02);
                gain.gain.exponentialRampToValueAtTime(.0001, startAt + .42);
                gain.connect(ctx.destination);
                const osc1 = ctx.createOscillator(); oscillators.push(osc1); osc1.type = "sine"; osc1.frequency.setValueAtTime(880, startAt); osc1.connect(gain); osc1.start(startAt); osc1.stop(startAt + .18);
                const osc2 = ctx.createOscillator(); oscillators.push(osc2); osc2.type = "sine"; osc2.frequency.setValueAtTime(660, startAt + .19); osc2.connect(gain); osc2.start(startAt + .19); osc2.stop(startAt + .42);
                activePlaybackCancel = cancelTone;
                // The short oscillator tone supports Stop; Pause is for MP3 playback.
                setPlaybackState("loading");
                timer = setTimeout(() => finish(), 455);
            } catch (e) { finish(e); }
        });
    }

    function playUrl(url, options = {}) {
        return new Promise((resolve, reject) => {
            const player = getMainPlayer();
            const errorText = options.errorText || "เล่นไฟล์เสียงไม่สำเร็จ";
            const runId = options.runId ?? playbackRunId;
            let finished = false, startTimer = null;

            function cleanup() {
                player.removeEventListener("ended", onEnded);
                player.removeEventListener("error", onError);
                player.removeEventListener("playing", onPlaying);
                if (startTimer) clearTimeout(startTimer);
                if (activePlaybackCancel === cancelThisPlayback) activePlaybackCancel = null;
            }
            function finish() {
                if (finished) return;
                finished = true;
                cleanup();
                resolve();
            }
            function fail(e) {
                if (finished) return;
                finished = true;
                cleanup();
                try { player.pause(); player.currentTime = 0; } catch (ignored) {}
                reject(e instanceof Error ? e : new Error(errorText));
            }
            function cancelThisPlayback() {
                if (finished) return;
                try { player.pause(); player.currentTime = 0; } catch (e) {}
                fail(makePlaybackStoppedError());
            }
            function onEnded() { finish(); }
            function onError() { fail(new Error(errorText)); }
            function onPlaying() {
                if (finished) return;
                if (runId !== playbackRunId) return fail(makePlaybackStoppedError());
                if (startTimer) clearTimeout(startTimer);
                startTimer = null;
                setPlaybackState("playing");
            }
            try {
                if (runId !== playbackRunId) return fail(makePlaybackStoppedError());
                cancelActivePlayback(true);
                activePlaybackCancel = cancelThisPlayback;
                player.src = playbackAssets.get(url)?.src || url;
                player.preload = "auto";
                player.muted = false;
                player.volume = 1;
                player.playbackRate = 1.0;
                player.currentTime = 0;
                player.addEventListener("ended", onEnded, { once: true });
                player.addEventListener("error", onError, { once: true });
                player.addEventListener("playing", onPlaying, { once: true });
                player.load();
                // A start timeout is a failure, never a silently completed chime.
                // Once playing, wait for ended instead of cutting the file short.
                startTimer = setTimeout(() => fail(new Error(errorText)), options.startTimeoutMs || 12000);
                Promise.resolve(player.play()).then(() => {
                    if (!finished && runId === playbackRunId) onPlaying();
                }).catch(fail);
            } catch (e) { fail(e); }
        });
    }

    async function playOriginalChime(runId = playbackRunId) {
        if (runId !== playbackRunId) throw makePlaybackStoppedError();
        if (originalChimeUnavailable) {
            await playWarningTone(runId);
            return;
        }
        try {
            await playUrl("/audio/chime.mp3", { startTimeoutMs: 2500, errorText: "เล่นเสียงเตือนไม่สำเร็จ", runId });
        } catch (e) {
            if (e?.name === "PlaybackStoppedError") throw e;
            if (runId !== playbackRunId) throw makePlaybackStoppedError();
            await playWarningTone(runId);
        }
    }

    function waitBetweenAnnouncementRounds(milliseconds, runId = playbackRunId) {
        return new Promise((resolve, reject) => {
            let finished = false;
            const timer = setTimeout(finish, milliseconds);

            function cleanup() {
                clearTimeout(timer);
                if (activePlaybackCancel === cancelWait) activePlaybackCancel = null;
            }
            function finish() {
                if (finished) return;
                finished = true;
                cleanup();
                if (runId !== playbackRunId) reject(makePlaybackStoppedError());
                else resolve();
            }
            function cancelWait() {
                if (finished) return;
                finished = true;
                cleanup();
                reject(makePlaybackStoppedError());
            }

            if (runId !== playbackRunId) return cancelWait();
            activePlaybackCancel = cancelWait;
        });
    }

    async function playSelectedAnnouncement() {
        const error = validateSelection();
        if (error) {
            setStatus("ข้อมูลไม่ครบ", "error");
            byId("previewBox").innerHTML = `<b>กรุณาตรวจสอบข้อมูล</b><br><br>${escapeHtml(error)}`;
            return;
        }
        await playAnnouncement(selectedAnnouncement);
    }

    async function playAnnouncement(tabIndex) {
        if (isBusy) return;
        const runId = beginPlaybackRun();
        isBusy = true;
        activeHistoryId = null;
        activeHistoryPromise = startHistoryRecord(tabIndex);
        // Resume Web Audio and start the audible chime in the user's click.
        // Do not first play the same chime muted and reset the shared player.
        getAudioContext();
        if (runId !== playbackRunId) return;
        setLoading(true);

        setStatus("เสียงเตือน...", "work");
        byId("previewBox").innerHTML = "<b>กำลังเริ่มประกาศ</b><br><br>เสียงเตือนกำลังเล่น ก่อนเริ่มเสียงประกาศ";

        try {
            const dataPromise = requestAnnouncementData(tabIndex, false);
            const chimePromise = playOriginalChime(runId);
            const [data] = await Promise.all([dataPromise, chimePromise]);
            if (runId !== playbackRunId) throw makePlaybackStoppedError();
            if (!data) throw new Error("ข้อมูลประกาศเปลี่ยน กรุณาเลือกประกาศอีกครั้ง");
            logHistoryEvent("generated", {
                message: data.text_preview || "",
                generation_ms: data.generation_ms || 0
            });

            renderServerPreview(data.text_preview || "-");
            setAudioBuildState("ready");
            const audioUrls = (data.audio_urls && data.audio_urls.length) ? data.audio_urls : [data.audio_url].filter(Boolean);
            const audioLabels = data.audio_labels || [];
            if (!audioUrls.length) throw new Error("ไม่พบไฟล์เสียงสำหรับประกาศ");

            const repeatCount = [3, 9].includes(Number(tabIndex)) ? PASS_ANNOUNCEMENT_REPEAT_COUNT : 1;
            for (let round = 1; round <= repeatCount; round++) {
                for (let i = 0; i < audioUrls.length; i++) {
                    if (runId !== playbackRunId) throw makePlaybackStoppedError();
                    const roundText = repeatCount > 1 ? ` · รอบ ${round}/${repeatCount}` : "";
                    setStatus(`กำลังประกาศ ${audioLabels[i] || ""}${roundText}`.trim(), "ok");
                    await playUrl(audioUrls[i], {
                        errorText: "มือถือบล็อกเสียงประกาศ กรุณากดปุ่มอีกครั้ง",
                        runId
                    });
                }
                if (round < repeatCount) {
                    setPlaybackState("loading");
                    setStatus(`จบรอบ ${round}/${repeatCount} · รอบถัดไปใน 1.8 วินาที`, "work");
                    await waitBetweenAnnouncementRounds(PASS_ANNOUNCEMENT_GAP_MS, runId);
                }
            }
            if (runId !== playbackRunId) throw makePlaybackStoppedError();
            setStatus(repeatCount > 1 ? `ประกาศครบ ${repeatCount} รอบแล้ว` : "ประกาศเสร็จแล้ว", "ok");
            logHistoryEvent("success");
        } catch (err) {
            if (err?.name !== "PlaybackStoppedError" && runId === playbackRunId) {
                console.error(err);
                logHistoryEvent("failed", { reason: err.message || String(err) });
                setStatus("เกิดข้อผิดพลาด", "error");
                let message = err.message || String(err);
                if (message.includes("not allowed") || message.includes("permission") || message.includes("บล็อก")) {
                    message = "มือถือบล็อกการเล่นเสียงชั่วคราว กรุณากดปุ่มประกาศอีกครั้ง หรือเปิดหน้านี้ผ่าน Chrome/Safari โดยตรง";
                }
                byId("previewBox").innerHTML = `<b>เกิดข้อผิดพลาด</b><br><br>${escapeHtml(message)}`;
            }
        } finally {
            if (runId === playbackRunId) {
                setLoading(false);
                isBusy = false;
                setPlaybackState("idle");
                activeHistoryId = null;
                activeHistoryPromise = null;
            }
        }
    }

    async function testMainSpeaker() {
        if (isBusy) {
            alert("กรุณาหยุดเสียงประกาศก่อนทดสอบลำโพง");
            return;
        }
        try {
            const testAudio = new Audio("/audio/chime.mp3");
            testAudio.volume = 1;
            await testAudio.play();
            setStatus("กำลังทดสอบลำโพง", "ok");
            testAudio.addEventListener("ended", () => setStatus("ทดสอบลำโพงเรียบร้อย", "ok"), { once: true });
        } catch (error) {
            setStatus("ทดสอบลำโพงไม่สำเร็จ", "error");
            alert("เล่นเสียงทดสอบไม่ได้: " + (error.message || error));
        }
    }

    function clearData() {
        if (!confirm("ยืนยันล้างข้อมูลประกาศที่กรอกไว้ทั้งหมดหรือไม่?")) return;
        stopAudio();
        document.querySelectorAll('[id^="arrival_time"], [id^="departure_time"]').forEach(el => el.value = "");
        invalidatePreparedAudio();
        ["train_select", "num", "time", "origin", "dest", "next_station", "delay_time", "delay_time_2", "delay_time_3", "custom_text", "custom_text_en",
         "effective_from", "effective_to", "disruption_reason", "disruption_reason_en",
         "route_origin", "route_dest", "suspended_from", "suspended_to",
         "route_origin_2", "route_dest_2", "suspended_from_2", "suspended_to_2",
         "route_origin_3", "route_dest_3", "suspended_from_3", "suspended_to_3",
         "train_select_2", "num_2", "time_2", "origin_2", "dest_2", "next_station_2",
         "train_select_3", "num_3", "time_3", "origin_3", "dest_3", "next_station_3"].forEach(id => { if (byId(id)) byId(id).value = ""; });
        byId("platform").value = ""; byId("pass_platform").value = ""; byId("platform_2").value = ""; byId("platform_3").value = "";
        byId("current").value = window.STATION_CONTEXT.name_th; byId("train_type").value = "ทั่วไป";
        byId("train_type_2").value = "ทั่วไป"; byId("train_type_3").value = "ทั่วไป";
        byId("pass_platform_2").value = ""; byId("pass_platform_3").value = "";
        resetPassTrainUI(false);
        byId("trainPicker3").classList.add("hidden");
        byId("train3ToggleWrap").classList.remove("hidden");
        setLanguage("thai_only", document.querySelector('[data-mode="thai_only"]'));
        selectedAnnouncement = null;
        document.querySelectorAll(".announce-option").forEach(btn => btn.classList.remove("active"));
        ["delayFields", "passFields", "customFields", "disruptionFields"].forEach(id => byId(id).classList.remove("show"));
        byId("routeChangeFields").classList.add("hidden");
        refreshPlaybackControls();
        byId("selectedType").innerHTML = "<b>ยังไม่ได้เลือกประเภทประกาศ</b><br>เลือกปุ่มในขั้นตอนที่ 3 ก่อน";
        byId("selectedType").classList.remove("is-preparing", "is-ready", "is-error");
        byId("repeatNotice").classList.add("hidden");
        byId("previewBox").innerHTML = "<b>ตัวอย่างข้อความประกาศ</b><br><br>เมื่อกดเริ่มประกาศ ระบบจะสร้างข้อความและไฟล์เสียงตามภาษาที่เลือก";
        [1, 2, 3].forEach(refreshSummary); setStatus("พร้อมใช้งาน");
    }

    // เมื่อแก้ข้อมูลหลังเลือกประเภทประกาศ ให้เตรียมเสียงชุดใหม่อัตโนมัติ
    document.querySelectorAll("input, select, textarea").forEach(element => {
        element.addEventListener("input", () => {
            const trainDetailMatch = element.id.match(/^(num|origin|dest)(?:_([23]))?$/);
            if (trainDetailMatch) updateDisruptionTrainVisibility(Number(trainDetailMatch[2] || 1));
            invalidatePreparedAudio();
            schedulePrepareAnnouncement();
        });
        element.addEventListener("change", () => {
            invalidatePreparedAudio();
            schedulePrepareAnnouncement(180);
        });
    });

    // Keep the original station's saved voice when upgrading to station-specific keys.
    function restoreSavedStationVoice() {
        const allowed = ["th-TH-PremwadeeNeural", "th-TH-NiwatNeural"];
        const defaultVoice = "th-TH-NiwatNeural";
        let savedVoice = defaultVoice;
        try {
            const key = "station_voice_" + window.STATION_CONTEXT.id;
            const current = localStorage.getItem(key);
            const legacy = Number(window.STATION_CONTEXT.id) === 1
                ? localStorage.getItem("kbp_thai_voice") : null;
            savedVoice = allowed.includes(current) ? current
                : (allowed.includes(legacy) ? legacy : defaultVoice);
            if (!allowed.includes(current) && allowed.includes(legacy)) {
                // Retain the voice even if browser storage is read-only.
                try { localStorage.setItem(key, savedVoice); } catch (e) {}
            }
        } catch (e) {}
        byId("thai_voice").value = savedVoice;
        document.querySelectorAll(".voice-choice-btn").forEach(button => {
            button.classList.toggle("active", button.dataset.voice === savedVoice);
        });
    }
    restoreSavedStationVoice();

    updateCustomLanguageFields();
    [1, 2, 3].forEach(refreshSummary);
    refreshPlaybackControls();
    preparePlaybackAsset("/audio/chime.mp3").catch(error => {
        console.warn("Chime preload failed; warning tone remains available:", error);
    });
</script>
</body>
</html>
"""



def group_buttons(buttons):
    grouped = {}
    for item in buttons:
        grouped.setdefault(item["group"], []).append(item)
    return grouped


def cleanup_old_audio(max_age_seconds=AUDIO_CACHE_MAX_AGE):
    """ลบไฟล์เสียงเก่าแบบเป็นช่วง ๆ เพื่อลดภาระทุกครั้งที่กดประกาศ"""
    global _LAST_AUDIO_CLEANUP
    now = time.time()
    if now - _LAST_AUDIO_CLEANUP < 600:
        return

    with _AUDIO_CLEANUP_LOCK:
        now = time.time()
        if now - _LAST_AUDIO_CLEANUP < 600:
            return
        _LAST_AUDIO_CLEANUP = now

        for file in AUDIO_DIR.glob("announce_*.mp3"):
            try:
                if now - file.stat().st_mtime > max_age_seconds:
                    file.unlink(missing_ok=True)
            except OSError:
                pass


def _cache_lock(cache_key):
    with _AUDIO_CACHE_LOCKS_GUARD:
        return _AUDIO_CACHE_LOCKS.setdefault(cache_key, threading.Lock())


class CloudflareTTSError(RuntimeError):
    """A synthesis/transport failure, distinct from a database failure."""


class AudioGenerationError(RuntimeError):
    def __init__(self, detail):
        super().__init__(
            "บริการสร้างเสียงใหม่ยังไม่พร้อม กรุณาลองอีกครั้ง "
            "หากยังไม่ได้ ให้ตรวจว่า Render ติดตั้ง edge-tts รุ่น 7.3.1 ขึ้นไปแล้ว"
        )
        self.detail = detail


def _require_current_edge_tts():
    try:
        installed = package_version("edge-tts")
    except PackageNotFoundError as exc:
        raise RuntimeError("ยังไม่ได้ติดตั้ง edge-tts==7.3.1 ใน Python ที่ใช้รันเว็บ") from exc
    numbers = tuple(int(n) for n in re.findall(r"\d+", installed)[:3])
    if numbers < (7, 3, 1):
        raise RuntimeError(f"พบ edge-tts {installed}; กรุณาอัปเดต requirements.txt เป็น edge-tts==7.3.1 แล้ว Deploy ใหม่")


def generate_cached_audio(segment):
    """สร้างไฟล์ TTS ครั้งเดียว แล้วใช้ซ้ำจากแคชตามข้อความและเสียงที่ตรงกัน"""
    prepare_func = segment.get("prepare") or (lambda value: value)
    tts_text = prepare_func(segment.get("text", ""))
    cache_payload = json.dumps(
        {
            "voice": segment["voice"],
            "rate": segment["rate"],
            "volume": segment["volume"],
            "pitch": segment["pitch"],
            "text": tts_text,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    cache_key = hashlib.sha256(cache_payload.encode("utf-8")).hexdigest()[:28]
    filename = f"announce_cache_{segment['code']}_{cache_key}.mp3"
    output_path = AUDIO_DIR / filename

    if output_path.exists() and output_path.stat().st_size > 0:
        try:
            os.utime(output_path, None)
        except OSError:
            pass
        return filename

    lock = _cache_lock(cache_key)
    with lock:
        if output_path.exists() and output_path.stat().st_size > 0:
            try:
                os.utime(output_path, None)
            except OSError:
                pass
            return filename

        temp_path = AUDIO_DIR / f"announce_tmp_{uuid.uuid4().hex}.mp3"
        try:
            _require_current_edge_tts()
            subprocess.run(
                [
                    sys.executable, "-m", "edge_tts",
                    f"--voice={segment['voice']}",
                    f"--rate={segment['rate']}",
                    f"--volume={segment['volume']}",
                    f"--pitch={segment['pitch']}",
                    "--text", tts_text,
                    "--write-media", str(temp_path),
                ],
                check=True,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=DIRECT_TTS_TIMEOUT,
            )
            if not temp_path.exists() or temp_path.stat().st_size == 0:
                raise RuntimeError(f"ระบบสร้างไฟล์เสียงช่วง {segment['code']} ไม่สำเร็จ หรือไฟล์เสียงว่าง")
            os.replace(temp_path, output_path)
        finally:
            temp_path.unlink(missing_ok=True)

    return filename


def _store_station_audio(segment, sound):
    """Persist every successful fallback so all Render workers can serve it."""
    if (len(sound) < 200 or len(sound) > 5 * 1024 * 1024 or
            not (sound[:3] == b"ID3" or
                 (sound[0] == 0xff and (sound[1] & 0xe0) == 0xe0))):
        raise ValueError("ไม่ได้รับไฟล์ MP3 ที่สมบูรณ์ จึงยังไม่บันทึกเข้าคลังเสียง")
    speech_text, cache_key, filename = _station_segment_details(segment)
    now = _station_utc()
    with get_db() as conn:
        conn.execute("""INSERT INTO station_tts_jobs
            (id,cache_key,filename,speech_text,voice,rate,volume,pitch,state,mp3,created_at,updated_at)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(cache_key) DO UPDATE SET state='complete',mp3=excluded.mp3,
                error=NULL,worker_id=NULL,lease_until=NULL,updated_at=excluded.updated_at""",
            (uuid.uuid4().hex,cache_key,filename,speech_text,segment["voice"],
             segment["rate"],segment["volume"],segment["pitch"],"complete",sound,now,now))


def generate_cloudflare_cached_audio(segment):
    """Keep original text-preparation and cache key; only outsource MP3 synthesis."""
    from urllib.parse import urlparse
    address = urlparse(CLOUDFLARE_TTS_URL)
    if address.scheme != "https" or not address.hostname or address.path != "/api/tts":
        raise CloudflareTTSError("CLOUDFLARE_TTS_URL ต้องเป็น HTTPS และลงท้าย /api/tts")
    speech_text, cache_key, filename = _station_segment_details(segment)
    if not speech_text.strip():
        raise ValueError("ไม่มีข้อความสำหรับสร้างเสียง")
    with _cache_lock(cache_key):
        # Check persistent DB metadata without downloading the whole MP3 just
        # to discover whether the announcement has been prepared already.
        with get_db() as conn:
            row = conn.execute("""SELECT updated_at FROM station_tts_jobs
                                 WHERE cache_key=? AND state='complete' AND mp3 IS NOT NULL""",
                               (cache_key,)).fetchone()
            if row is not None:
                # This announcement is popular: keep it ahead of unused entries
                # if the database ever approaches the free-tier size budget.
                refresh_before = (datetime.now(timezone.utc) - timedelta(hours=12)).isoformat(timespec="seconds")
                if row["updated_at"] < refresh_before:
                    conn.execute("UPDATE station_tts_jobs SET updated_at=? WHERE cache_key=?",
                                 (_station_utc(), cache_key))
                return filename

        # Keep serving exact cached announcements even while Cloudflare is down.
        with _CLOUDFLARE_RECOVERY_LOCK:
            if time.monotonic() < _CLOUDFLARE_RETRY_AT:
                raise CloudflareTTSError(_CLOUDFLARE_LAST_ERROR)

        data = json.dumps({
            "text": speech_text, "voice": segment["voice"],
            "rate": segment["rate"], "volume": segment["volume"], "pitch": segment["pitch"],
        }, ensure_ascii=False).encode("utf-8")
        req = UrlRequest(CLOUDFLARE_TTS_URL, data=data, method="POST", headers={
            "Content-Type": "application/json", "Authorization": "Bearer " + TTS_SHARED_SECRET,
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/143.0.0.0 Safari/537.36",
        })
        try:
            with urlopen(req, timeout=CLOUDFLARE_TTS_TIMEOUT) as reply:
                if reply.status != 200 or not reply.headers.get("Content-Type", "").lower().startswith("audio/mpeg"):
                    raise CloudflareTTSError("Cloudflare ส่งผลลัพธ์ที่ไม่ใช่ MP3")
                sound = reply.read(5*1024*1024+1)
        except HTTPError as exc:
            error_info = exc.read(300).decode("utf-8", "replace")
            raise CloudflareTTSError(f"Cloudflare TTS HTTP {exc.code}: {error_info}") from exc
        except (URLError, TimeoutError) as exc:
            raise CloudflareTTSError(f"ติดต่อ Cloudflare TTS ไม่สำเร็จ: {exc}") from exc

        if (len(sound)<200 or len(sound)>5*1024*1024 or
                not (sound[:3] == b"ID3" or (sound[0] == 0xff and (sound[1] & 0xe0) == 0xe0))):
            raise CloudflareTTSError("Cloudflare ไม่ได้ส่งไฟล์ MP3 ที่สมบูรณ์")

        _store_station_audio(segment, sound)
        # Optional local copy for serving; database remains authoritative across Render workers.
        try:
            temp_path = AUDIO_DIR / ("cf_tmp_" + uuid.uuid4().hex + ".mp3")
            temp_path.write_bytes(sound)
            os.replace(temp_path,AUDIO_DIR / filename)
        except OSError:
            pass
        # Cleanup is infrequent; retains the most frequently reused voices.
        _station_prune_old_jobs()
    return filename


def _generate_cloudflare_with_fallback(segment):
    global _CLOUDFLARE_RETRY_AT, _CLOUDFLARE_LAST_ERROR
    try:
        return generate_cloudflare_cached_audio(segment)
    except CloudflareTTSError as exc:
        with _CLOUDFLARE_RECOVERY_LOCK:
            first_failure = time.monotonic() >= _CLOUDFLARE_RETRY_AT
            if first_failure:
                _CLOUDFLARE_RETRY_AT = time.monotonic() + 60
                _CLOUDFLARE_LAST_ERROR = str(exc)
        if first_failure:
            app.logger.warning("Cloudflare synthesis unavailable; trying direct Edge TTS: %s", exc)
        cloudflare_error = str(exc)

    try:
        filename = generate_cached_audio(segment)
    except subprocess.TimeoutExpired as exc:
        raise AudioGenerationError(
            f"Cloudflare: {cloudflare_error}; Edge TTS: เกินเวลา {DIRECT_TTS_TIMEOUT:g} วินาที"
        ) from exc
    except (RuntimeError, OSError, subprocess.CalledProcessError) as exc:
        detail = (getattr(exc, "stderr", "") or getattr(exc, "stdout", "") or str(exc)).strip()
        raise AudioGenerationError(f"Cloudflare: {cloudflare_error}; Edge TTS: {detail[-1500:]}") from exc

    # Database errors must remain visible, rather than be misreported as TTS errors.
    _store_station_audio(segment, (AUDIO_DIR / filename).read_bytes())
    _station_prune_old_jobs()
    return filename


def generate_audio_segments(segments):
    """Reuse the same voices/cache, with direct TTS recovery after upstream failures."""
    if CLOUDFLARE_TTS_MODE:
        if not segments:
            return []
        if len(segments) == 1:
            return [_generate_cloudflare_with_fallback(segments[0])]
        with ThreadPoolExecutor(max_workers=min(2, len(segments))) as executor:
            return list(executor.map(_generate_cloudflare_with_fallback, segments))
    if WINDOWS_TTS_MODE:
        return _station_generate_segments(segments)
    """สร้างไทยและอังกฤษพร้อมกัน ลดเวลาของโหมดสองภาษาเกือบครึ่งหนึ่ง"""
    if not segments:
        return []
    if len(segments) == 1:
        return [generate_cached_audio(segments[0])]

    with ThreadPoolExecutor(max_workers=min(2, len(segments))) as executor:
        return list(executor.map(generate_cached_audio, segments))


def spaced_train_number(number_text):
    digits = "".join(ch for ch in str(number_text) if ch.isdigit())
    return " ".join(digits) if digits else str(number_text or "")


def tidy_time(text):
    return (text or "").replace(" 0 นาที", "").strip()


def station(name):
    name = (name or "").strip()
    if not name:
        return ""
    if name.startswith("สถานี") or name.startswith("ป้ายหยุดรถ") or name.startswith("ที่หยุดรถ"):
        return name
    return f"สถานี{name}"


def is_chachoengsao_terminal(name):
    """ตรวจชื่อปลายทางชุมทางฉะเชิงเทรา แม้มีคำนำหน้าหรือเว้นวรรคต่างกัน"""
    normalized = re.sub(r"\s+", "", str(name or "")).lower()
    normalized = normalized.replace("สถานี", "").replace("station", "")
    return normalized in {"ชุมทางฉะเชิงเทรา", "chachoengsaojunction"}


def format_thai_next_stations(text):
    """ตัดคำเชื่อมซ้ำระหว่างคลองแขวงกลั่นกับคลองเปรงในข้อความประกาศ"""
    value = str(text or "")
    return re.sub(
        r"(ป้ายหยุดรถคลองแขวงกลั่น)\s+และ\s+(สถานีคลองเปรง)",
        r"\1 \2",
        value,
        count=1,
    )


def clean_space(text):
    return " ".join((text or "").split())


def english_voice_for(thai_voice):
    """เลือกเสียงอังกฤษให้เพศตรงกับเสียงไทยที่ผู้ใช้เลือก"""
    if thai_voice == "th-TH-NiwatNeural":
        return ENGLISH_VOICE_OPTIONS["male"]
    return ENGLISH_VOICE_OPTIONS["female"]


# แก้เฉพาะคำที่ระบบ TTS มักอ่านคลาดเคลื่อนจริง ๆ
# ข้อความที่แสดงบนหน้าเว็บจะยังคงแพตเทิร์นเดิมทุกคำ
PRONUNCIATION_FIXES = {
    "กบินทร์บุรี": "กะบินบุรี",
    "จุกเสม็ด": "จุก สะ เหม็ด",
    # ขยายคำย่อเฉพาะตอนอ่านเสียง เพื่อไม่ให้ TTS อ่านเครื่องหมาย ฯ แปลก ๆ
    "การรถไฟฯ": "การรถไฟแห่งประเทศไทย",
}


def _normalize_punctuation_spacing(text):
    """จัดช่องว่างรอบเครื่องหมาย โดยไม่รบกวนเวลา 8:25 หรือคำย่อ P.M."""
    value = text or ""
    value = re.sub(r"\s+([,;!?])", r"\1", value)
    value = re.sub(r"([,;!?])(?=[^\s])", r"\1 ", value)
    value = re.sub(r",\s*,+", ",", value)
    value = re.sub(r"\.\s*\.+", ".", value)
    return clean_space(value)


def prepare_tts_text(text):
    """
    เตรียมข้อความภาษาไทยสำหรับเสียงเท่านั้น

    หลักการคือคงรูปประโยคประกาศเดิม แต่เพิ่มเครื่องหมายหยุดในตำแหน่ง
    ที่ผู้ประกาศจริงมักเว้นหายใจ เพื่อไม่ให้เสียงอ่านรวดเดียวติดกัน
    """
    tts_text = clean_space(text or "")

    for official_word, spoken_word in PRONUNCIATION_FIXES.items():
        tts_text = tts_text.replace(official_word, spoken_word)

    # เปิดประกาศให้มีจังหวะก่อนเข้าสู่รายละเอียด
    opening_rules = (
        (r"^ท่านผู้โดยสารโปรดทราบ\s+", "ท่านผู้โดยสารโปรดทราบ. "),
        (r"^ผู้โดยสารโปรดทราบ\s+", "ผู้โดยสารโปรดทราบ. "),
        (r"^โปรดทราบ\s+", "โปรดทราบ. "),
        (r"\bอีก(สัก|ซัก)ครู่\s+", lambda m: m.group(0).strip() + ", "),
        (r"\bวันนี้ขบวนรถ\s+", "วันนี้, ขบวนรถ "),
    )
    for pattern, replacement in opening_rules:
        tts_text = re.sub(pattern, replacement, tts_text, count=1)

    # คำว่า “ที่นี่” และชื่อสถานีต้องเป็นวลีเดียวกัน เพื่อไม่ให้เสียงหยุดกลางวลี
    # กล่าวชื่อสถานีซ้ำด้วยจังหวะสั้นแบบผู้ประกาศจริง ไม่ใช้จุดเต็มประโยค
    tts_text = re.sub(
        r"(ที่นี่สถานี.+?)\s+(?=ที่นี่สถานี)",
        r"\1, ",
        tts_text,
        count=1,
    )

    # หลังกล่าวชื่อสถานีครั้งที่สอง ให้พักเพียงเล็กน้อยก่อนแจ้งผู้โดยสาร
    tts_text = re.sub(
        r"(ที่นี่สถานี.+?)(?=\s+(?:ผู้โดยสารก่อน|ก่อนผู้โดยสาร))",
        r"\1, ",
        tts_text,
        count=1,
    )

    # จังหวะข้อมูลขบวน: หมายเลข → ต้นทาง → ปลายทาง → เวลา
    tts_text = re.sub(
        r"(ขบวนที่\s+(?:\d\s*)+)(?=\s)",
        lambda m: m.group(1).rstrip() + ", ",
        tts_text,
    )
    tts_text = tts_text.replace("ขบวนรถ ขบวนที่", "ขบวนรถ, ขบวนที่")
    tts_text = tts_text.replace("รับส่งผู้โดยสารต้นทาง", "รับส่งผู้โดยสาร, ต้นทาง")
    tts_text = re.sub(r"\s+ปลายทาง\s+", ", ปลายทาง ", tts_text)
    tts_text = re.sub(r"\s+เที่ยวกำหนดเวลา\s+", ", เที่ยวกำหนดเวลา ", tts_text)
    tts_text = tts_text.replace("ต้นทาง สถานี", "ต้นทางสถานี")
    tts_text = tts_text.replace("ปลายทาง สถานี", "ปลายทางสถานี")

    # หลังบอกเวลา ให้จบช่วงข้อมูลขบวนก่อนเข้าสู่คำแนะนำถัดไป
    tts_text = re.sub(
        r"(เที่ยวกำหนดเวลา\s+\d+\s+นาฬิกา(?:\s+\d+\s+นาที)?)(?=\s)",
        r"\1. ",
        tts_text,
    )

    # หัวข้อความปลอดภัยและข้อความขอความร่วมมือ
    tts_text = re.sub(r"\s+เพื่อความปลอดภัย\s+", ". เพื่อความปลอดภัย, ", tts_text)
    tts_text = re.sub(r"\s+เพื่อความปลอดภัยและสุขอนามัยที่ดี\s+", ". เพื่อความปลอดภัยและสุขอนามัยที่ดี, ", tts_text)
    tts_text = tts_text.replace(" และไม่เดินข้ามไปมา", ", และไม่เดินข้ามไปมา")
    tts_text = tts_text.replace(" ระหว่างชานชาลาที่", ", ระหว่างชานชาลาที่")

    # จังหวะเมื่อกล่าวถึงชานชาลา: ใช้จังหวะสั้นถ้ายังเป็นประโยคเดียวกัน
    tts_text = re.sub(
        r"(ชานชาลาที่\s+\d+)(?=\s+(?:เป็นขบวนรถ|เมื่อออกจาก))",
        r"\1, ",
        tts_text,
    )
    tts_text = re.sub(
        r"(ชานชาลาที่\s+\d+)(?=\s+(?:เพื่อความปลอดภัย|ผู้โดยสาร|ขอบคุณ|โปรด))",
        r"\1. ",
        tts_text,
    )

    # แบ่งช่วงคำแนะนำผู้โดยสารและข้อมูลขบวนให้ไม่อ่านรวดเดียว
    tts_text = tts_text.replace("ผู้โดยสารก่อนลงจากขบวนรถ โปรดตรวจสอบ", "ผู้โดยสารก่อนลงจากขบวนรถ, โปรดตรวจสอบ")
    tts_text = tts_text.replace("ก่อนผู้โดยสารจะลงจากขบวนรถ โปรดตรวจสอบ", "ก่อนผู้โดยสารจะลงจากขบวนรถ, โปรดตรวจสอบ")
    tts_text = tts_text.replace("สิ่งของและสัมภาระของท่าน นำลง", "สิ่งของและสัมภาระของท่าน, นำลง")
    tts_text = tts_text.replace("นำลงจากขบวนรถให้ครบถ้วน ขบวนรถ", "นำลงจากขบวนรถให้ครบถ้วน. ขบวนรถ")
    tts_text = tts_text.replace("นำลงให้ถูกต้องครบถ้วน ขบวนรถ", "นำลงให้ถูกต้องครบถ้วน. ขบวนรถ")
    tts_text = tts_text.replace("นำลงให้ครบถ้วนและถูกต้อง ขบวนรถ", "นำลงให้ครบถ้วนและถูกต้อง. ขบวนรถ")
    tts_text = tts_text.replace("ผู้โดยสารที่ลงจากขบวนรถ โปรดระมัดระวัง", "ผู้โดยสารที่ลงจากขบวนรถ, โปรดระมัดระวัง")

    # ประกาศหลายขบวน: เว้นจังหวะระหว่างรายละเอียดแต่ละขบวน
    tts_text = re.sub(r"\s+(?=และขบวนรถที่จอดในชานชาลาที่)", ", ", tts_text)
    tts_text = re.sub(r"\s+(?=ขบวนรถในชานชาลาที่)", ". ", tts_text, count=1)
    tts_text = re.sub(r"\s+(?=และขบวนรถในชานชาลาที่)", ", ", tts_text)

    # แยกข้อความสถานีต่อไปและคำขอโทษให้ฟังเป็นประโยคชัดเจน
    tts_text = tts_text.replace("ที่ ป้ายหยุดรถ", "ที่ป้ายหยุดรถ")
    tts_text = tts_text.replace("ที่ สถานี", "ที่สถานี")
    tts_text = tts_text.replace(
        "ป้ายหยุดรถคลองแขวงกลั่น สถานีคลองเปรง",
        "ป้ายหยุดรถคลองแขวงกลั่น, สถานีคลองเปรง",
    )
    tts_text = tts_text.replace("สถานีคลองบางพระ แล้ว", "สถานีคลองบางพระแล้ว")
    tts_text = tts_text.replace(" และ สถานี", " และสถานี")
    tts_text = tts_text.replace(" และ ป้ายหยุดรถ", " และป้ายหยุดรถ")
    tts_text = tts_text.replace(" เป็นสถานีต่อไปตามลำดับ", ", เป็นสถานีต่อไปตามลำดับ")
    tts_text = tts_text.replace(" ขบวนรถเที่ยวนี้ เมื่อออกจาก", ". ขบวนรถเที่ยวนี้, เมื่อออกจาก")
    tts_text = tts_text.replace(" และทุกสถานีตลอดปลายทาง", ", และทุกสถานีตลอดปลายทาง")
    tts_text = tts_text.replace(" ล่าช้ากว่ากำหนดเวลาเดิม คาดว่าจะถึง", " ล่าช้ากว่ากำหนดเวลาเดิม. คาดว่าจะถึง")
    tts_text = tts_text.replace(" ในนามของการรถไฟแห่งประเทศไทย", ". ในนามของการรถไฟแห่งประเทศไทย")
    tts_text = tts_text.replace(" ต้องขออภัย", ", ต้องขออภัย")

    # ประกาศห้ามสูบบุหรี่มีหลายใจความ จึงแบ่งเป็นช่วงสั้น ๆ
    tts_text = tts_text.replace("ขอแจ้งให้ทราบว่า บริเวณสถานี", "ขอแจ้งให้ทราบว่า, บริเวณสถานี")
    tts_text = tts_text.replace("ภายในเขตพื้นที่สถานีทุกแห่ง เป็นเขต", "ภายในเขตพื้นที่สถานีทุกแห่ง, เป็นเขต")
    tts_text = tts_text.replace("เครื่องดื่มแอลกอฮอล์ ห้ามสูบบุหรี่", "เครื่องดื่มแอลกอฮอล์. ห้ามสูบบุหรี่")
    tts_text = tts_text.replace("โดยเด็ดขาด ผู้ฝ่าฝืน", "โดยเด็ดขาด. ผู้ฝ่าฝืน")

    # คำลงท้ายควรมีจังหวะก่อนกล่าวขอบคุณ แต่ไม่เพิ่มถ้ามีเครื่องหมายอยู่แล้ว
    tts_text = re.sub(r"(?<![.!?])\s+(ขอขอบคุณในความร่วมมือ(?:ครับ|ค่ะ))$", r". \1", tts_text)
    tts_text = re.sub(r"(?<![.!?])\s+(ขอบคุณ(?:ครับ|ค่ะ))$", r". \1", tts_text)

    # ปรับเฉพาะข้อความที่ส่งเข้าเสียง: ป้องกัน TTS แยกตัว บ ท้ายคำว่า “ครับ” เป็นเสียง “บอ”
    # ข้อความตัวอย่างและประวัติยังคงสะกดทางการว่า “ครับ” ตามเดิม
    tts_text = re.sub(r"ครับ(?=\s*[.!?]?\s*$)", "คับ", tts_text)

    return _normalize_punctuation_spacing(tts_text)


def prepare_english_tts_text(text):
    """จัดช่องว่างภาษาอังกฤษโดยรักษาเวลา 8:25 และคำย่อ A.M./P.M."""
    tts_text = clean_space(text or "")
    tts_text = re.sub(r"\s+([,.;:!?])", r"\1", tts_text)
    # ป้องกันเสียงอ่าน Attention please ติดกับประโยคถัดไปเร็วเกินไป
    tts_text = re.sub(r"^Attention please[,.]?\s*", "Attention please. ", tts_text, count=1, flags=re.IGNORECASE)
    tts_text = tts_text.replace("A.M..", "A.M.").replace("P.M..", "P.M.")
    return clean_space(tts_text)


def apply_voice_politeness(text, thai_voice):
    """เปลี่ยนเฉพาะคำลงท้ายตามเพศของเสียง โดยไม่เปลี่ยนโครงสร้างประโยค"""
    result = text or ""
    if thai_voice == "th-TH-PremwadeeNeural":
        return result.replace("ครับ", "ค่ะ")
    return result.replace("ค่ะ", "ครับ")



EN_STATION_NAMES = {
    "คลองบางพระ": "Khlong Bang Phra",
    "กรุงเทพ": "Bangkok",
    "หัวลำโพง": "Hua Lamphong",
    "ชุมทางฉะเชิงเทรา": "Chachoengsao Junction",
    "ฉะเชิงเทรา": "Chachoengsao",
    "ปราจีนบุรี": "Prachin Buri",
    "กบินทร์บุรี": "Kabin Buri",
    "จุกเสม็ด": "Chuk Samet",
    "ด่านพรมแดนบ้านคลองลึก": "Ban Klong Luk Border",
    "คลองแขวงกลั่น": "Khlong Khwaeng Klan",
    "คลองเปรง": "Khlong Preng",
    "บางเตย": "Bang Toei",
    "สถานีคลองเปรง": "Khlong Preng Station",
    "สถานีชุมทางฉะเชิงเทรา": "Chachoengsao Junction Station",
    "ป้ายหยุดรถคลองแขวงกลั่น": "Khlong Khwaeng Klan Halt",
    "ป้ายหยุดรถบางเตย": "Bang Toei Halt",
}

EN_TRAIN_TYPES = {
    "ทั่วไป": "train",
    "สินค้า": "freight train",
    "ด่วนพิเศษ": "special express train",
    "พิเศษ": "special train",
    "รถจักรเปล่า": "light engine",
}

DIGIT_WORDS_EN = {
    "0": "zero", "1": "one", "2": "two", "3": "three", "4": "four",
    "5": "five", "6": "six", "7": "seven", "8": "eight", "9": "nine",
}


def train_number_en(number_text):
    digits = "".join(ch for ch in str(number_text) if ch.isdigit())
    return " ".join(DIGIT_WORDS_EN.get(ch, ch) for ch in digits) if digits else str(number_text or "")


def station_en(name):
    name = (name or "").strip()
    if not name:
        return ""
    cleaned = name
    for prefix in ("สถานี", "ป้ายหยุดรถ", "ที่หยุดรถ"):
        if cleaned.startswith(prefix):
            cleaned = cleaned.replace(prefix, "", 1).strip()
    return EN_STATION_NAMES.get(name) or EN_STATION_NAMES.get(cleaned) or cleaned


def next_stations_en(text):
    result = text or ""
    # แทนคำที่ยาวก่อน เพื่อไม่ให้ชนกับชื่อสถานีย่อย
    for th_name in sorted(EN_STATION_NAMES, key=len, reverse=True):
        result = result.replace(th_name, EN_STATION_NAMES[th_name])
    result = result.replace(" และ ", " and ").replace("และ", " and ")
    return clean_space(result)


def time_en(text):
    raw = text or ""
    nums = [int(part) for part in __import__("re").findall(r"\d+", raw)]
    if not nums:
        return raw
    hour = nums[0]
    minute = nums[1] if len(nums) > 1 else 0
    suffix = "A.M." if hour < 12 else "P.M."
    hour12 = hour % 12
    if hour12 == 0:
        hour12 = 12
    return f"{hour12}:{minute:02d} {suffix}"


def pass_train_items(data):
    """อ่านรายการรถที่ผ่านพร้อมกัน สูงสุด 3 ทาง"""
    try:
        count = int(data.get("pass_count", 1) or 1)
    except (TypeError, ValueError):
        count = 1
    count = max(1, min(3, count))

    allowed_types = set(EN_TRAIN_TYPES)
    items = []
    for index in range(1, count + 1):
        suffix = "" if index == 1 else f"_{index}"
        train_type = str(data.get(f"train_type{suffix}", "ทั่วไป") or "ทั่วไป").strip()
        platform = str(data.get(f"pass_platform{suffix}", "") or "").strip()
        if train_type not in allowed_types:
            train_type = "ทั่วไป"
        if platform not in {"1", "2", "3"}:
            raise ValueError(f"ชานชาลาของรถผ่านทางที่ {index} ไม่ถูกต้อง")
        items.append({"train_type": train_type, "platform": platform})

    platforms = [item["platform"] for item in items]
    if len(set(platforms)) != len(platforms):
        raise ValueError("ชานชาลาของรถที่ผ่านพร้อมกันต้องไม่ซ้ำกัน")
    return items


def join_thai_platforms(platforms):
    labels = [f"ชานชาลาที่ {p}" for p in platforms]
    if len(labels) == 1:
        return labels[0]
    if len(labels) == 2:
        return " และ".join(labels)
    return ", ".join(labels[:-1]) + " และ" + labels[-1]


def thai_pass_train_name(train_type):
    return "ขบวนรถ" if train_type == "ทั่วไป" else f"ขบวนรถ{train_type}"


def join_english_platforms(platforms):
    labels = [f"platform {p}" for p in platforms]
    if len(labels) == 1:
        return labels[0]
    if len(labels) == 2:
        return " and ".join(labels)
    return ", ".join(labels[:-1]) + ", and " + labels[-1]


THAI_MONTH_NAMES = [
    "มกราคม", "กุมภาพันธ์", "มีนาคม", "เมษายน", "พฤษภาคม", "มิถุนายน",
    "กรกฎาคม", "สิงหาคม", "กันยายน", "ตุลาคม", "พฤศจิกายน", "ธันวาคม",
]
ENGLISH_MONTH_NAMES = [
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
]


def format_disruption_date(value, english=False):
    """แปลงวันที่จาก input type=date ให้อ่านเป็นวันที่ไทยหรืออังกฤษ"""
    raw = str(value or "").strip()
    if not raw:
        return ""
    try:
        parsed = date.fromisoformat(raw)
    except ValueError:
        return raw
    if english:
        return f"{ENGLISH_MONTH_NAMES[parsed.month - 1]} {parsed.day}, {parsed.year}"
    return f"{parsed.day} {THAI_MONTH_NAMES[parsed.month - 1]} {parsed.year + 543}"


def disruption_period_text(data, english=False):
    start = format_disruption_date(data.get("effective_from"), english=english)
    end = format_disruption_date(data.get("effective_to"), english=english)
    if start and end and end != start:
        if english:
            return f"from {start} through {end}"
        return f"ตั้งแต่วันที่ {start} ถึงวันที่ {end}"
    if start:
        if english:
            return f"on {start}"
        return f"วันที่ {start}"
    if end:
        if english:
            return f"through {end}"
        return f"ถึงวันที่ {end}"
    return ""


def join_announcement_items(items, english=False):
    if len(items) <= 1:
        return items[0] if items else ""
    conjunction = " and " if english else " และ"
    return ", ".join(items[:-1]) + conjunction + items[-1]


def disruption_announcement_data(data, route_change=False):
    """ตรวจข้อมูลและรวบรวมขบวนที่เลือกไว้ สูงสุด 3 ขบวน"""
    start = str(data.get("effective_from") or "").strip()
    end = str(data.get("effective_to") or "").strip()
    try:
        if start:
            date.fromisoformat(start)
        if end:
            date.fromisoformat(end)
    except ValueError as exc:
        raise ValueError("กรุณาตรวจสอบรูปแบบวันที่ที่ระบุ") from exc
    if start and end and end < start:
        raise ValueError("วันที่สิ้นสุดต้องไม่อยู่ก่อนวันที่เริ่มมีผล")

    trains = []
    for suffix in ("", "_2", "_3"):
        number = str(data.get("num" + suffix) or "").strip()
        if not number:
            continue
        origin = str(data.get("origin" + suffix) or "").strip()
        dest = str(data.get("dest" + suffix) or "").strip()
        if not origin or not dest:
            raise ValueError(f"ข้อมูลต้นทางหรือปลายทางของขบวน {number} ไม่ครบ")
        route_origin = str(data.get("route_origin" + suffix) or "").strip() or origin
        route_dest = str(data.get("route_dest" + suffix) or "").strip() or dest
        suspended_from = str(data.get("suspended_from" + suffix) or "").strip()
        suspended_to = str(data.get("suspended_to" + suffix) or "").strip()
        if route_change:
            if route_origin.casefold() == origin.casefold() and route_dest.casefold() == dest.casefold():
                raise ValueError(f"กรุณาแก้ต้นทางหรือปลายทางใหม่ของขบวน {number}")
            if bool(suspended_from) != bool(suspended_to):
                raise ValueError(f"กรุณาระบุสถานีทั้งสองด้านของช่วงที่งดให้บริการ สำหรับขบวน {number}")
        trains.append({
            "number_th": spaced_train_number(number),
            "number_en": train_number_en(number),
            "origin": origin,
            "dest": dest,
            "time": tidy_time(str(data.get("time" + suffix) or "")),
            "route_origin": route_origin,
            "route_dest": route_dest,
            "suspended_from": suspended_from,
            "suspended_to": suspended_to,
        })
    if not trains:
        raise ValueError("กรุณาเลือกขบวนรถอย่างน้อย 1 ขบวน")
    return trains


def build_english_announcement(data):
    idx = int(data.get("tab_index", -1))
    is_chachoengsao_destination = is_chachoengsao_terminal(data.get("dest", ""))

    t_num = train_number_en(data.get("num", ""))
    origin = station_en(data.get("origin", ""))
    dest = station_en(data.get("dest", ""))
    t_time = time_en(tidy_time(data.get("time", "")))
    platform = data.get("platform", "")
    pass_platform = data.get("pass_platform") or platform
    current = station_en(data.get("current", STATION_NAME) or STATION_NAME)
    next_st = next_stations_en(data.get("next", ""))
    delay = time_en(data.get("delay", ""))
    custom_text_en = data.get("custom_text_en", "")
    train_type = EN_TRAIN_TYPES.get(data.get("train_type", "สินค้า") or "สินค้า", "train")

    t_num_2 = train_number_en(data.get("num_2", ""))
    origin_2 = station_en(data.get("origin_2", ""))
    dest_2 = station_en(data.get("dest_2", ""))
    t_time_2 = time_en(tidy_time(data.get("time_2", "")))
    platform_2 = data.get("platform_2", "")
    next_st_2 = next_stations_en(data.get("next_2", ""))
    delay_2 = time_en(data.get("delay_2", ""))

    t_num_3 = train_number_en(data.get("num_3", ""))
    origin_3 = station_en(data.get("origin_3", ""))
    dest_3 = station_en(data.get("dest_3", ""))
    t_time_3 = time_en(tidy_time(data.get("time_3", "")))
    platform_3 = data.get("platform_3", "")
    next_st_3 = next_stations_en(data.get("next_3", ""))
    delay_3 = time_en(data.get("delay_3", ""))

    if idx == 0:
        if t_num_2 or t_num_3:
            trains = [(t_num, origin, dest, t_time)]
            if t_num_2:
                trains.append((t_num_2, origin_2, dest_2, t_time_2))
            if t_num_3:
                trains.append((t_num_3, origin_3, dest_3, t_time_3))
            details = " ".join(
                f"Train number {number}, from {train_origin} to {train_dest}, is scheduled at {train_time}."
                for number, train_origin, train_dest, train_time in trains
            )
            text = f"Attention please. {details} Passengers who have not yet purchased a ticket, please contact the ticket office. Please purchase your ticket before boarding for your convenience and to avoid additional fees."
        else:
            text = f"Attention please. Passengers traveling on train number {t_num}, from {origin} to {dest}, scheduled at {t_time}, please purchase your ticket at the ticket office before boarding for your convenience and to avoid additional fees."
    elif idx == 1:
        if t_num_2 or t_num_3:
            trains = [(t_num, origin, dest, t_time, platform)]
            if t_num_2:
                trains.append((t_num_2, origin_2, dest_2, t_time_2, platform_2))
            if t_num_3:
                trains.append((t_num_3, origin_3, dest_3, t_time_3, platform_3))
            details = " ".join(
                f"Passengers holding tickets for train number {number}, from {train_origin} to {train_dest}, scheduled at {train_time}, please wait with your belongings on platform {train_platform}."
                for number, train_origin, train_dest, train_time, train_platform in trains
            )
            text = f"Attention please. {details}"
        else:
            text = f"Attention please. Passengers holding tickets for train number {t_num}, from {origin} to {dest}, scheduled at {t_time}, please wait with your belongings on platform {platform}."
    elif idx == 2:
        text = f"Attention please. Train number {t_num}, from {origin} to {dest}, scheduled at {t_time}, will shortly arrive at platform {platform}. For your safety, please stand behind the yellow line and do not cross the tracks."
    elif idx == 3:
        text = f"Attention please. A train will shortly pass through platform {pass_platform}. For your safety, please stand behind the yellow line and do not cross the tracks."
    elif idx == 4:
        if is_chachoengsao_destination:
            departure_text = (
                f"After departing {current} Station, the train will stop at {next_st or (dest + ' Station')}, "
                f"which is the final destination of this train."
            )
        else:
            departure_text = (
                f"After departing {current} Station, the train will stop at {next_st}, "
                f"and at all scheduled stops through to {dest} Station."
            )
        text = (
            f"Attention please. This is {current} Station. Before leaving the train, please check all belongings you brought with you and make sure nothing is left behind. "
            f"The train at platform {platform} is train number {t_num}, from {origin} to {dest}. "
            f"{departure_text}"
        )
    elif idx == 5:
        if t_num_2 or t_num_3:
            trains = [(t_num, origin, dest, t_time, delay)]
            if t_num_2:
                trains.append((t_num_2, origin_2, dest_2, t_time_2, delay_2))
            if t_num_3:
                trains.append((t_num_3, origin_3, dest_3, t_time_3, delay_3))
            details = " ".join(
                f"Train number {number}, from {train_origin} to {train_dest}, scheduled at {train_time}, is delayed and is expected to arrive at {current} Station at approximately {arrival_time}."
                for number, train_origin, train_dest, train_time, arrival_time in trains
            )
            text = f"Attention please. {details} The State Railway of Thailand apologizes for the inconvenience."
        else:
            text = f"Attention please. Train number {t_num}, from {origin} to {dest}, scheduled at {t_time}, is delayed. The train is expected to arrive at {current} Station at approximately {delay}. The State Railway of Thailand apologizes for the inconvenience."
    elif idx == 6:
        text = f"Attention please. Train number {t_num} will shortly arrive at platform {platform}. Passengers leaving the train, please be careful."
    elif idx == 7:
        text = "Attention please. For safety and good hygiene, the State Railway of Thailand would like to inform all passengers that all station areas, trains, and railway station premises are smoke-free and alcohol-free areas. Smoking and drinking alcoholic beverages are strictly prohibited. Violators are subject to legal action."
    elif idx == 8:
        text = custom_text_en.strip() if custom_text_en.strip() else "Attention please. Please listen carefully to the station announcement."
    elif idx == 9:
        pass_items = pass_train_items(data)
        if len(pass_items) == 1:
            item = pass_items[0]
            en_type = EN_TRAIN_TYPES[item["train_type"]]
            text = (
                f"Attention please. A {en_type} will shortly pass through {join_english_platforms([item['platform']])}. "
                "For your safety, please stand behind the yellow line and do not cross the tracks while the train is passing."
            )
        elif len({item["train_type"] for item in pass_items}) == 1:
            en_type = EN_TRAIN_TYPES[pass_items[0]["train_type"]]
            platforms_text = join_english_platforms([item["platform"] for item in pass_items])
            text = (
                f"Attention please. {len(pass_items)} {en_type}s will shortly pass through the station at the same time, on {platforms_text}. "
                "For your safety, please stand behind the yellow line and do not cross the tracks while the trains are passing."
            )
        else:
            details = []
            for item in pass_items:
                details.append(f"a {EN_TRAIN_TYPES[item['train_type']]} on platform {item['platform']}")
            if len(details) == 2:
                detail_text = " and ".join(details)
            else:
                detail_text = ", ".join(details[:-1]) + ", and " + details[-1]
            text = (
                f"Attention please. The following trains will shortly pass through the station at the same time: {detail_text}. "
                "For your safety, please stand behind the yellow line and do not cross the tracks while the trains are passing."
            )
    elif idx == 10:
        trains = [
            (platform, t_num, origin, dest, next_st),
            (platform_2, t_num_2, origin_2, dest_2, next_st_2),
        ]
        if t_num_3:
            trains.append((platform_3, t_num_3, origin_3, dest_3, next_st_3))
        train_details = " ".join(
            f"The train at platform {p} is train number {n}, from {o} to {d}."
            for p, n, o, d, _ in trains
        )
        next_details = " ".join(
            f"After departing {current} Station, the train at platform {p} will next stop at {nxt}."
            for p, _, _, _, nxt in trains
        )
        text = (
            f"Attention please. This is {current} Station. Before leaving the train, please check all your belongings. "
            f"{train_details} {next_details}"
        )
    elif idx == 11:
        text = (
            f"Attention please. This is {current} Station. Before leaving the train, please check all belongings you brought with you and make sure nothing is left behind. "
            f"The train at platform {platform} is train number {t_num}, from {origin} to {dest}."
        )
    elif idx == 12:
        if is_chachoengsao_destination:
            text = (
                f"After departing {current} Station, this train will stop at {next_st or (dest + ' Station')}, "
                f"which is the final destination of this train."
            )
        else:
            text = (
                f"After departing {current} Station, this train will stop at {next_st}, "
                f"and at all scheduled stops through to {dest} Station."
            )
    elif idx == 13:
        trains = disruption_announcement_data(data)
        period = disruption_period_text(data, english=True)
        period_clause = f" {period}" if period else ""
        details = []
        for train in trains:
            detail = (
                f"train number {train['number_en']}, from "
                f"{station_en(train['origin'])} to {station_en(train['dest'])}"
            )
            if train["time"]:
                detail += f", scheduled at {time_en(train['time'])}"
            details.append(detail)
        reason = str(data.get("disruption_reason_en") or "").strip()
        reason_text = f" The stated reason is {reason}." if reason else ""
        text = (
            f"Attention please. The following train services are suspended{period_clause}: "
            f"{join_announcement_items(details, english=True)}.{reason_text} "
            "Please contact station staff for travel and ticket information. "
            "The State Railway of Thailand apologizes for the inconvenience."
        )
    elif idx == 14:
        trains = disruption_announcement_data(data, route_change=True)
        period = disruption_period_text(data, english=True)
        period_clause = f" take effect {period}" if period else ""
        details = []
        for train in trains:
            detail = (
                f"train number {train['number_en']}, originally from "
                f"{station_en(train['origin'])} to {station_en(train['dest'])}, "
                f"will now operate from {station_en(train['route_origin'])} "
                f"to {station_en(train['route_dest'])}"
            )
            if train["time"]:
                detail += f", scheduled at {time_en(train['time'])}"
            if train["suspended_from"] and train["suspended_to"]:
                detail += (
                    f"; service is suspended between "
                    f"{station_en(train['suspended_from'])} and "
                    f"{station_en(train['suspended_to'])}"
                )
            details.append(detail)
        reason = str(data.get("disruption_reason_en") or "").strip()
        reason_text = f" The stated reason is {reason}." if reason else ""
        text = (
            f"Attention please. The following route changes{period_clause}: "
            f"{join_announcement_items(details, english=True)}.{reason_text} "
            "Please check with station staff before traveling. "
            "The State Railway of Thailand apologizes for the inconvenience."
        )
    else:
        raise ValueError("ไม่พบประเภทประกาศที่เลือก")

    text = clean_space(text)
    if not text.lower().endswith("thank you."):
        text = f"{text} Thank you."
    return text

def build_announcement(data):
    idx = int(data.get("tab_index", -1))
    is_chachoengsao_destination = is_chachoengsao_terminal(data.get("dest", ""))

    t_num = spaced_train_number(data.get("num", ""))
    origin = data.get("origin", "")
    dest = data.get("dest", "")
    t_time = tidy_time(data.get("time", ""))
    platform = data.get("platform", "")
    pass_platform = data.get("pass_platform") or platform
    current = data.get("current", STATION_NAME) or STATION_NAME
    next_st = format_thai_next_stations(data.get("next", ""))
    delay = data.get("delay", "")
    custom_text = data.get("custom_text", "")
    train_type = data.get("train_type", "สินค้า") or "สินค้า"

    t_num_2 = spaced_train_number(data.get("num_2", ""))
    origin_2 = data.get("origin_2", "")
    dest_2 = data.get("dest_2", "")
    t_time_2 = tidy_time(data.get("time_2", ""))
    platform_2 = data.get("platform_2", "")
    next_st_2 = format_thai_next_stations(data.get("next_2", ""))
    delay_2 = data.get("delay_2", "")

    t_num_3 = spaced_train_number(data.get("num_3", ""))
    origin_3 = data.get("origin_3", "")
    dest_3 = data.get("dest_3", "")
    t_time_3 = tidy_time(data.get("time_3", ""))
    platform_3 = data.get("platform_3", "")
    next_st_3 = format_thai_next_stations(data.get("next_3", ""))
    delay_3 = data.get("delay_3", "")

    if idx == 0:
        if t_num_2 or t_num_3:
            trains = [(t_num, origin, dest, t_time)]
            if t_num_2:
                trains.append((t_num_2, origin_2, dest_2, t_time_2))
            if t_num_3:
                trains.append((t_num_3, origin_3, dest_3, t_time_3))
            details = " และ".join(
                f"ขบวนรถ ขบวนที่ {number} รับส่งผู้โดยสารต้นทาง {station(train_origin)} ปลายทาง {station(train_dest)} เที่ยวกำหนดเวลา {train_time}"
                for number, train_origin, train_dest, train_time in trains
            )
            text = f"โปรดทราบ ผู้โดยสารที่มีความประสงค์จะเดินทางกับ {details} ผู้โดยสารท่านใดยังไม่มีตั๋วใช้ในการโดยสาร สามารถติดต่อซื้อตั๋วโดยสารได้ที่ช่องจำหน่ายตั๋ว กรุณาซื้อตั๋วโดยสารให้เรียบร้อยก่อนขึ้นขบวนรถ เพื่อความสะดวกและหลีกเลี่ยงค่าธรรมเนียมเพิ่มเติม ขอบคุณครับ"
        else:
            text = f"โปรดทราบ ผู้โดยสารที่มีความประสงค์จะเดินทางกับขบวนรถ ขบวนที่ {t_num} รับส่งผู้โดยสารต้นทาง {station(origin)} ปลายทาง {station(dest)} เที่ยวกำหนดเวลา {t_time} ผู้โดยสารท่านใดยังไม่มีตั๋วใช้ในการโดยสาร สามารถติดต่อซื้อตั๋วโดยสารได้ที่ช่องจำหน่ายตั๋ว กรุณาซื้อตั๋วโดยสารให้เรียบร้อยก่อนขึ้นขบวนรถ เพื่อความสะดวกและหลีกเลี่ยงค่าธรรมเนียมเพิ่มเติม ขอบคุณครับ"
    elif idx == 1:
        if t_num_2 or t_num_3:
            trains = [(t_num, origin, dest, t_time, platform)]
            if t_num_2:
                trains.append((t_num_2, origin_2, dest_2, t_time_2, platform_2))
            if t_num_3:
                trains.append((t_num_3, origin_3, dest_3, t_time_3, platform_3))
            details = " และ".join(
                f"ผู้โดยสารที่มีตั๋วใช้ในการโดยสารกับขบวนรถ ขบวนที่ {number} รับส่งผู้โดยสารต้นทาง {station(train_origin)} ปลายทาง {station(train_dest)} เที่ยวกำหนดเวลา {train_time} ขอให้นำสิ่งของและสัมภาระไปรอรับการโดยสารในชานชาลาที่ {train_platform}"
                for number, train_origin, train_dest, train_time, train_platform in trains
            )
            text = f"โปรดทราบ {details} ขอบคุณครับ"
        else:
            text = f"โปรดทราบ ผู้โดยสารที่มีตั๋วใช้ในการโดยสารกับขบวนรถ ขบวนที่ {t_num} รับส่งผู้โดยสารต้นทาง {station(origin)} ปลายทาง {station(dest)} เที่ยวกำหนดเวลา {t_time} ขอให้ผู้โดยสารนำสิ่งของและสัมภาระของท่าน ไปรอรับการโดยสารในชานชาลาที่ {platform} ขอบคุณครับ"
    elif idx == 2:
        text = f"โปรดทราบ อีกสักครู่ ขบวนรถ ขบวนที่ {t_num} รับส่งผู้โดยสารต้นทาง {station(origin)} ปลายทาง {station(dest)} เที่ยวกำหนดเวลา {t_time} กำลังจะเข้าเทียบสถานีในชานชาลาที่ {platform} เพื่อความปลอดภัย กรุณายืนหลังเส้นสีเหลืองขอบชานชาลา และไม่เดินข้ามไปมา ระหว่างชานชาลาที่ {platform} ขอบคุณครับ"
    elif idx == 3:
        text = f"โปรดทราบ อีกสักครู่จะมีขบวนรถวิ่งผ่านสถานี บริเวณชานชาลาที่ {pass_platform} เพื่อความปลอดภัย กรุณายืนหลังเส้นสีเหลืองขอบชานชาลา และไม่เดินข้ามไปมา ระหว่างชานชาลาที่ {pass_platform} ขอบคุณครับ"
    elif idx == 4:
        if is_chachoengsao_destination:
            terminal_stops = next_st or station(dest)
            departure_text = (
                f"ขบวนรถเที่ยวนี้ เมื่อออกจาก{station(current)}แล้ว จะหยุดรับส่งผู้โดยสารที่ {terminal_stops} "
                f"ซึ่งเป็นสถานีปลายทางของขบวนรถ ขอบคุณครับ"
            )
        else:
            departure_text = (
                f"ขบวนรถเที่ยวนี้ เมื่อออกจาก{station(current)}แล้ว จะหยุดรับส่งผู้โดยสารที่ {next_st} "
                f"และทุกสถานีตลอดปลายทาง{station(dest)} ขอบคุณครับ"
            )
        text = (
            f"โปรดทราบ ที่นี่{station(current)} ที่นี่{station(current)} "
            f"ผู้โดยสารก่อนลงจากขบวนรถ โปรดตรวจสอบสิ่งของและสัมภาระที่นำติดตัวมา "
            f"นำลงให้ครบถ้วนและถูกต้อง "
            f"ขบวนรถที่จอดเทียบในชานชาลาที่ {platform} เป็นขบวนรถ ขบวนที่ {t_num} "
            f"รับส่งผู้โดยสารต้นทาง {station(origin)} ปลายทาง {station(dest)} "
            f"{departure_text}"
        )
    elif idx == 5:
        if t_num_2 or t_num_3:
            trains = [(t_num, origin, dest, t_time, delay)]
            if t_num_2:
                trains.append((t_num_2, origin_2, dest_2, t_time_2, delay_2))
            if t_num_3:
                trains.append((t_num_3, origin_3, dest_3, t_time_3, delay_3))
            details = " และ".join(
                f"ขบวนรถ ขบวนที่ {number} รับส่งผู้โดยสารต้นทาง {station(train_origin)} ปลายทาง {station(train_dest)} เที่ยวกำหนดเวลา {train_time} ล่าช้ากว่ากำหนดเวลาเดิม คาดว่าจะถึง{station(current)} ได้ในเวลาโดยประมาณ {arrival_time}"
                for number, train_origin, train_dest, train_time, arrival_time in trains
            )
            text = f"โปรดทราบ วันนี้ {details} ในนามของการรถไฟแห่งประเทศไทย ต้องขออภัยในความไม่สะดวกในครั้งนี้ ขอบคุณครับ"
        else:
            text = f"โปรดทราบ วันนี้ขบวนรถ ขบวนที่ {t_num} รับส่งผู้โดยสารต้นทาง {station(origin)} ปลายทาง {station(dest)} เที่ยวกำหนดเวลา {t_time} ล่าช้ากว่ากำหนดเวลาเดิม คาดว่าจะถึง{station(current)} ได้ในเวลาโดยประมาณ {delay} ในนามของการรถไฟแห่งประเทศไทย ต้องขออภัยในความไม่สะดวกในครั้งนี้ ขอบคุณครับ"
    elif idx == 6:
        text = f"โปรดทราบ อีกสักครู่จะมีขบวนรถ ขบวนที่ {t_num} เข้าเทียบในชานชาลาที่ {platform} ผู้โดยสารที่ลงจากขบวนรถ โปรดระมัดระวังด้วยครับ ขอบคุณครับ"
    elif idx == 7:
        text = "ท่านผู้โดยสารโปรดทราบ เพื่อความปลอดภัยและสุขอนามัยที่ดี การรถไฟฯ ขอแจ้งให้ทราบว่า บริเวณสถานี บนขบวนรถ และภายในเขตพื้นที่สถานีทุกแห่ง เป็นเขตปลอดบุหรี่และเครื่องดื่มแอลกอฮอล์ ห้ามสูบบุหรี่และห้ามดื่มสุราโดยเด็ดขาด ผู้ฝ่าฝืนมีความผิดตามกฎหมาย ขอขอบคุณในความร่วมมือครับ"
    elif idx == 8:
        text = custom_text if custom_text.strip() else "กรุณาพิมพ์ข้อความที่ต้องการประกาศในช่องข้อความประกาศเองก่อนกดปุ่มครับ"
    elif idx == 9:
        pass_items = pass_train_items(data)
        platforms_text = join_thai_platforms([item["platform"] for item in pass_items])

        if len(pass_items) == 1:
            item = pass_items[0]
            text = (
                f"โปรดทราบ อีกซักครู่จะมี{thai_pass_train_name(item['train_type'])}วิ่งผ่านสถานี "
                f"บริเวณ{platforms_text} เพื่อความปลอดภัย กรุณายืนหลังเส้นสีเหลืองขอบชานชาลา "
                f"และไม่เดินข้ามผ่านไปมาระหว่าง{platforms_text} ขอบคุณครับ"
            )
        elif len({item["train_type"] for item in pass_items}) == 1:
            train_type_name = pass_items[0]["train_type"]
            text = (
                f"โปรดทราบ อีกซักครู่จะมี{thai_pass_train_name(train_type_name)}วิ่งผ่านสถานีพร้อมกัน "
                f"บริเวณ{platforms_text} เพื่อความปลอดภัย กรุณายืนหลังเส้นสีเหลืองขอบชานชาลา "
                f"และไม่เดินข้ามผ่านไปมาระหว่าง{platforms_text} ขอบคุณครับ"
            )
        else:
            details = [
                f"{thai_pass_train_name(item['train_type'])}บริเวณชานชาลาที่ {item['platform']}"
                for item in pass_items
            ]
            if len(details) == 2:
                detail_text = " และ".join(details)
            else:
                detail_text = ", ".join(details[:-1]) + " และ" + details[-1]
            text = (
                f"โปรดทราบ อีกซักครู่จะมีขบวนรถวิ่งผ่านสถานีพร้อมกัน ได้แก่ {detail_text} "
                f"เพื่อความปลอดภัย กรุณายืนหลังเส้นสีเหลืองขอบชานชาลา "
                f"และไม่เดินข้ามผ่านไปมาระหว่าง{platforms_text} ขอบคุณครับ"
            )
    elif idx == 10:
        # ใช้แพตเทิร์นเดิมของประกาศรถเข้าพร้อมกัน และต่อประโยคแบบเดียวกันเมื่อมีขบวนที่ 3
        text = (
            f"ผู้โดยสารโปรดทราบ ที่นี่{station(current)} ที่นี่{station(current)} ก่อนผู้โดยสารจะลงจากขบวนรถ โปรดตรวจสอบสิ่งของและสัมภาระของท่าน นำลงให้ถูกต้องครบถ้วน "
            f"ขบวนรถที่จอดในชานชาลาที่ {platform} เป็นขบวนรถ ขบวนที่ {t_num} รับส่งผู้โดยสารต้นทาง {station(origin)} ปลายทาง {station(dest)} "
            f"และขบวนรถที่จอดในชานชาลาที่ {platform_2} เป็นขบวนรถ ขบวนที่ {t_num_2} รับส่งผู้โดยสารต้นทาง {station(origin_2)} ปลายทาง {station(dest_2)} "
        )
        if t_num_3:
            text += f"และขบวนรถที่จอดในชานชาลาที่ {platform_3} เป็นขบวนรถ ขบวนที่ {t_num_3} รับส่งผู้โดยสารต้นทาง {station(origin_3)} ปลายทาง {station(dest_3)} "
        text += (
            f"ขบวนรถในชานชาลาที่ {platform} เมื่อออกจาก{station(current)}แล้ว จะหยุดรับส่งผู้โดยสารที่ {next_st} เป็นสถานีต่อไปตามลำดับ "
            f"และขบวนรถในชานชาลาที่ {platform_2} เมื่อออกจาก{station(current)}แล้ว จะหยุดรับส่งผู้โดยสารที่ {next_st_2} เป็นสถานีต่อไปตามลำดับ "
        )
        if t_num_3:
            text += f"และขบวนรถในชานชาลาที่ {platform_3} เมื่อออกจาก{station(current)}แล้ว จะหยุดรับส่งผู้โดยสารที่ {next_st_3} เป็นสถานีต่อไปตามลำดับ "
        text += "ขอบคุณครับ"
    elif idx == 11:
        text = (
            f"โปรดทราบ ที่นี่{station(current)} ที่นี่{station(current)} "
            f"ผู้โดยสารก่อนลงจากขบวนรถ โปรดตรวจสอบสิ่งของและสัมภาระที่นำติดตัวมา "
            f"นำลงให้ครบถ้วนและถูกต้อง "
            f"ขบวนรถที่จอดเทียบในชานชาลาที่ {platform} เป็นขบวนรถ ขบวนที่ {t_num} "
            f"รับส่งผู้โดยสารต้นทาง {station(origin)} ปลายทาง {station(dest)} ครับ"
        )
    elif idx == 12:
        if is_chachoengsao_destination:
            terminal_stops = next_st or station(dest)
            text = (
                f"ขบวนรถเที่ยวนี้ เมื่อออกจาก{station(current)}แล้ว จะหยุดรับส่งผู้โดยสารที่ {terminal_stops} "
                f"ซึ่งเป็นสถานีปลายทางของขบวนรถ ขอบคุณครับ"
            )
        else:
            text = (
                f"ขบวนรถเที่ยวนี้ เมื่อออกจาก{station(current)}แล้ว จะหยุดรับส่งผู้โดยสารที่ {next_st} "
                f"และทุกสถานีตลอดปลายทาง{station(dest)} ขอบคุณครับ"
            )
    elif idx == 13:
        trains = disruption_announcement_data(data)
        period = disruption_period_text(data)
        period_clause = f" {period}" if period else ""
        details = []
        for train in trains:
            detail = (
                f"ขบวนที่ {train['number_th']} เส้นทางจาก "
                f"{station(train['origin'])} ถึง {station(train['dest'])}"
            )
            if train["time"]:
                detail += f" เที่ยวเวลา {train['time']}"
            details.append(detail)
        reason = str(data.get("disruption_reason") or "").strip()
        reason_text = f" เนื่องจาก{reason}" if reason else ""
        text = (
            f"ผู้โดยสารโปรดทราบ การรถไฟฯ งดให้บริการขบวนรถ{period_clause} ได้แก่ "
            f"{join_announcement_items(details)}.{reason_text} "
            "ผู้โดยสารโปรดสอบถามเจ้าหน้าที่สถานีเกี่ยวกับการเดินทางและเงื่อนไขตั๋วโดยสาร "
            "การรถไฟฯ ขออภัยในความไม่สะดวก ขอบคุณครับ"
        )
    elif idx == 14:
        trains = disruption_announcement_data(data, route_change=True)
        period = disruption_period_text(data)
        period_clause = f"มีผล{period}" if period else ""
        details = []
        for train in trains:
            detail = (
                f"ขบวนที่ {train['number_th']} เดิมเดินทางจาก "
                f"{station(train['origin'])} ถึง {station(train['dest'])} "
                f"ปรับเปลี่ยนเป็นให้บริการจาก {station(train['route_origin'])} "
                f"ถึง {station(train['route_dest'])}"
            )
            if train["time"]:
                detail += f" เที่ยวเวลา {train['time']}"
            if train["suspended_from"] and train["suspended_to"]:
                detail += (
                    f" และงดให้บริการช่วง {station(train['suspended_from'])} "
                    f"ถึง {station(train['suspended_to'])}"
                )
            details.append(detail)
        reason = str(data.get("disruption_reason") or "").strip()
        reason_text = f" เนื่องจาก{reason}" if reason else ""
        text = (
            f"ผู้โดยสารโปรดทราบ การปรับเปลี่ยนเส้นทางขบวนรถ{period_clause} ได้แก่ "
            f"{join_announcement_items(details)}.{reason_text} "
            "โปรดตรวจสอบข้อมูลกับเจ้าหน้าที่สถานีก่อนเดินทาง "
            "การรถไฟฯ ขออภัยในความไม่สะดวก ขอบคุณครับ"
        )
    else:
        raise ValueError("ไม่พบประเภทประกาศที่เลือก")

    return clean_space(text)


LOGIN_HTML = r"""
<!doctype html><html lang="th"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>เข้าสู่ระบบ</title><style>
:root{--m:#800000;--md:#5b0000;--line:#eadfce;--muted:#766969}*{box-sizing:border-box}body{margin:0;min-height:100vh;display:grid;place-items:center;padding:18px;font-family:"Sarabun","Noto Sans Thai","Segoe UI",sans-serif;background:linear-gradient(145deg,#fffaf1,#f2e6d7);color:#251d1d}.box{width:min(440px,100%);background:#fff;border:1px solid var(--line);border-radius:24px;padding:26px;box-shadow:0 18px 50px rgba(80,20,20,.13)}h1{margin:0;color:var(--md)}p{color:var(--muted);line-height:1.6}label{display:block;margin:14px 0 6px;font-weight:800}input{width:100%;padding:13px;border:1px solid #d8c9b7;border-radius:13px;font:inherit}button{width:100%;margin-top:18px;padding:14px;border:0;border-radius:14px;background:linear-gradient(135deg,var(--md),var(--m));color:#fff;font:inherit;font-weight:900;cursor:pointer}.flash{padding:11px;border-radius:12px;background:#fff0f0;color:#9b1c1c}.note{padding:11px;border-radius:12px;background:#fff8dc;font-size:13px}
</style></head><body><form class="box" method="post"><h1>🚆 ระบบประกาศสถานี</h1><p>เข้าสู่ระบบเพื่อใช้งานและบันทึกประวัติผู้ประกาศ</p>{% for message in get_flashed_messages() %}<div class="flash">{{ message }}</div>{% endfor %}{% if show_default %}<div class="note"><b>บัญชีเริ่มต้น:</b> admin / admin1234<br>ควรเปลี่ยนรหัสผ่านทันทีหลังเข้าสู่ระบบ</div>{% endif %}<input type="hidden" name="next" value="{{ next_url }}"><label>ชื่อผู้ใช้</label><input name="username" autocomplete="username" required autofocus><label>รหัสผ่าน</label><input type="password" name="password" autocomplete="current-password" required><button>เข้าสู่ระบบ</button></form></body></html>
"""

MANAGEMENT_CSS = r"""
:root{--m:#800000;--md:#5b0000;--gold:#c7a12a;--bg:#f6eee3;--line:#e8dac6;--muted:#766969;--green:#177744;--red:#b42318}*{box-sizing:border-box}body{margin:0;padding:14px;font-family:"Sarabun","Noto Sans Thai","Segoe UI",sans-serif;background:linear-gradient(145deg,#fffaf1,var(--bg));color:#251d1d}a{color:var(--m)}.wrap{max-width:1320px;margin:auto}.head{padding:18px 20px;border-radius:20px;color:#fff;background:linear-gradient(135deg,var(--md),var(--m));box-shadow:0 10px 30px rgba(80,20,20,.12)}.head h1{margin:0;font-size:clamp(22px,3vw,31px)}.head p{margin:5px 0 0;opacity:.88}.nav{display:flex;flex-wrap:wrap;gap:8px;margin:11px 0}.nav a{padding:9px 12px;border-radius:11px;background:#fff;color:var(--md);text-decoration:none;font-weight:850;border:1px solid var(--line)}.nav a.active,.nav a:hover{background:var(--m);color:#fff}.grid{display:grid;grid-template-columns:minmax(320px,.68fr) minmax(0,1.5fr);gap:14px}.card{background:#fff;border:1px solid var(--line);border-radius:18px;overflow:hidden;box-shadow:0 10px 30px rgba(80,20,20,.08);margin-bottom:14px}.card h2{margin:0;padding:14px 17px;color:var(--md);font-size:18px;background:#fffdf9;border-bottom:1px solid var(--line)}.body{padding:16px}.fields{display:grid;grid-template-columns:1fr 1fr;gap:10px}.full{grid-column:1/-1}label{display:block;margin:0 0 5px;font-weight:800}input,select,textarea{width:100%;padding:11px 12px;border:1px solid #d8c9b7;border-radius:12px;background:#fff;font:inherit}textarea{min-height:75px;resize:vertical}.btn{display:inline-flex;align-items:center;justify-content:center;padding:10px 13px;border:0;border-radius:11px;background:var(--m);color:#fff;text-decoration:none;font:inherit;font-weight:850;cursor:pointer}.btn.gray{background:#665b55}.btn.green{background:var(--green)}.btn.red{background:var(--red)}.btn.gold{background:#a86900}.actions{display:flex;flex-wrap:wrap;gap:7px;margin-top:11px}.flash{padding:11px 13px;margin:10px 0;border-radius:12px;background:#fff3cd;color:#684f00;border:1px solid #ead28a}.table-wrap{overflow:auto}table{width:100%;border-collapse:collapse;font-size:13px}th,td{padding:9px 10px;border-bottom:1px solid #eee4d6;text-align:left;vertical-align:top;white-space:nowrap}th{position:sticky;top:0;background:#fff9ef;color:var(--md);z-index:1}.muted{color:var(--muted);font-size:12px}.badge{display:inline-block;padding:4px 8px;border-radius:999px;font-size:11px;font-weight:850;background:#eee}.ok{background:#e8f6ed;color:#116735}.off{background:#fdebea;color:#a31d16}.warn{background:#fff3cd;color:#785b00}.stats{display:grid;grid-template-columns:repeat(3,1fr);gap:10px}.stat{padding:14px;border-radius:14px;background:#fffaf1;border:1px solid var(--line)}.stat b{display:block;font-size:24px;color:var(--m)}details summary{cursor:pointer;color:var(--m);font-weight:850}.message{white-space:normal;min-width:280px;max-width:520px;line-height:1.5}.health-list{display:grid;gap:10px}.health-item{display:grid;grid-template-columns:42px 1fr;gap:11px;padding:13px;border:1px solid var(--line);border-radius:14px}.health-icon{width:42px;height:42px;display:grid;place-items:center;border-radius:12px;font-size:20px;background:#eee}@media(max-width:850px){.grid{grid-template-columns:1fr}.fields{grid-template-columns:1fr}.stats{grid-template-columns:1fr}body{padding:8px}}
"""

ADMIN_SCHEDULE_HTML = r"""
<!doctype html><html lang="th"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>จัดการตารางรถ</title><style>{{ management_css }}</style></head><body><main class="wrap"><header class="head"><h1>🚆 จัดการตารางรถ</h1><p>แก้ไขข้อมูลได้โดยไม่ต้องเปิดโค้ด · ตารางเก่ายังคงเก็บย้อนหลัง</p></header><nav class="nav"><a href="{{ url_for('index') }}">📢 หน้าประกาศ</a><a class="active" href="{{ url_for('admin_schedules') }}">🚆 ตารางรถ</a><a href="{{ url_for('admin_users') }}">👥 บัญชีผู้ใช้</a><a href="{{ url_for('audio_library_page') }}">🎵 คลังเสียงสำรอง</a><a href="{{ url_for('history_page') }}">🕘 ประวัติ</a><a href="{{ url_for('health_page') }}">🩺 ตรวจสุขภาพ</a><a href="{{ url_for('logout') }}">ออกจากระบบ</a></nav>{% for message in get_flashed_messages() %}<div class="flash">{{ message }}</div>{% endfor %}
<div class="grid"><section>
<div class="card"><h2>สร้างตารางใหม่</h2><div class="body"><form method="post" action="{{ url_for('create_schedule_version') }}"><div class="fields"><div class="full"><label>ชื่อตาราง</label><input name="name" placeholder="เช่น ตารางเดินรถเดือนตุลาคม 2569" required></div><div><label>วันที่เริ่มใช้</label><input type="date" name="effective_date" value="{{ today }}" required></div><div><label>สถานะ</label><select name="status"><option value="draft">ฉบับร่าง</option><option value="published">ประกาศใช้</option></select></div><div class="full"><label>คัดลอกจากตารางเดิม</label><select name="copy_from"><option value="">เริ่มตารางว่าง</option>{% for v in versions %}<option value="{{ v.id }}">{{ v.name }} ({{ v.effective_date }})</option>{% endfor %}</select></div></div><div class="actions"><button class="btn">＋ สร้างตาราง</button></div></form></div></div>
<div class="card"><h2>ตารางย้อนหลัง</h2><div class="body"><form method="get"><label>เลือกตาราง</label><select name="version" onchange="this.form.submit()">{% for v in versions %}<option value="{{ v.id }}" {% if selected_version and v.id==selected_version.id %}selected{% endif %}>{{ v.effective_date }} · {{ v.name }} · {{ 'ใช้งาน' if v.status=='published' else 'ร่าง' }}</option>{% endfor %}</select></form>{% if selected_version %}<form method="post" action="{{ url_for('update_schedule_version', version_id=selected_version.id) }}" style="margin-top:12px"><div class="fields"><div class="full"><label>ชื่อ</label><input name="name" value="{{ selected_version.name }}" required></div><div><label>วันที่เริ่มใช้</label><input type="date" name="effective_date" value="{{ selected_version.effective_date }}" required></div><div><label>สถานะ</label><select name="status"><option value="draft" {% if selected_version.status=='draft' %}selected{% endif %}>ฉบับร่าง</option><option value="published" {% if selected_version.status=='published' %}selected{% endif %}>ประกาศใช้</option></select></div></div><div class="actions"><button class="btn gold">บันทึกข้อมูลตาราง</button></div></form>{% endif %}</div></div>
<div class="card"><h2>นำเข้า / สำรอง / กู้คืน</h2><div class="body"><form method="post" enctype="multipart/form-data" action="{{ url_for('import_schedule') }}"><input type="hidden" name="version_id" value="{{ selected_version.id if selected_version else '' }}"><label>นำเข้า Excel หรือ CSV</label><input type="file" name="file" accept=".xlsx,.csv" required><p class="muted">หัวคอลัมน์: direction, num, origin, dest, time, next, service_pattern, service_dates, enabled</p><button class="btn green">นำเข้าข้อมูล</button></form><hr style="border:0;border-top:1px solid var(--line);margin:16px 0"><div class="actions"><a class="btn gray" href="{{ url_for('backup_data') }}">⬇ สำรองข้อมูล JSON</a></div><form method="post" enctype="multipart/form-data" action="{{ url_for('restore_data') }}" style="margin-top:12px" onsubmit="return confirm('ยืนยันกู้คืนข้อมูล? ตารางและประวัติปัจจุบันจะถูกแทนที่')"><label>กู้คืนจากไฟล์ JSON</label><input type="file" name="file" accept=".json" required><p class="muted">เพื่อป้องกันล็อกอินไม่ได้ ระบบจะไม่เขียนทับบัญชีผู้ใช้</p><button class="btn red">กู้คืนข้อมูล</button></form></div></div>
</section><section>
<div class="card"><h2>{{ 'แก้ไขขบวน '+edit_train.num if edit_train else 'เพิ่มขบวนรถ' }}</h2><div class="body"><form method="post" action="{{ url_for('save_train') }}"><input type="hidden" name="version_id" value="{{ selected_version.id if selected_version else '' }}"><input type="hidden" name="train_id" value="{{ edit_train.id if edit_train else '' }}"><div class="fields"><div><label>ทิศทาง</label><select name="direction"><option value="inbound" {% if edit_train and edit_train.direction=='inbound' %}selected{% endif %}>ขาเข้า กรุงเทพ</option><option value="outbound" {% if edit_train and edit_train.direction=='outbound' %}selected{% endif %}>ขาออก ไปทางตะวันออก</option></select></div><div><label>เลขขบวน</label><input name="num" value="{{ edit_train.num if edit_train else '' }}" required></div><div><label>ต้นทาง</label><input name="origin" value="{{ edit_train.origin if edit_train else '' }}" required></div><div><label>ปลายทาง</label><input name="dest" value="{{ edit_train.dest if edit_train else '' }}" required></div><div><label>เวลา HH:MM</label><input type="time" name="time_hhmm" value="{{ edit_train.time_hhmm if edit_train else '' }}" required></div><div><label>วันให้บริการ</label><select name="service_pattern">{% for key,label in service_labels.items() %}<option value="{{ key }}" {% if edit_train and edit_train.service_pattern==key %}selected{% endif %}>{{ label }}</option>{% endfor %}</select></div><div class="full"><label>สถานีต่อไป</label><input name="next_station" value="{{ edit_train.next_station if edit_train else '' }}"></div><div class="full"><label>วันที่ให้บริการเฉพาะ (YYYY-MM-DD คั่นด้วย comma)</label><textarea name="service_dates" placeholder="2026-07-28, 2026-08-12">{{ edit_train.service_dates if edit_train else '' }}</textarea></div><div class="full"><label><input style="width:auto" type="checkbox" name="enabled" value="1" {% if not edit_train or edit_train.enabled %}checked{% endif %}> เปิดใช้งานขบวนนี้</label></div></div><div class="actions"><button class="btn">บันทึกขบวน</button>{% if edit_train %}<a class="btn gray" href="{{ url_for('admin_schedules',version=selected_version.id) }}">ยกเลิกแก้ไข</a>{% endif %}</div></form></div></div>
<div class="card"><h2>รายการขบวนในตาราง{% if selected_version %} · {{ selected_version.name }}{% endif %}</h2><div class="body"><div class="stats"><div class="stat"><span>ทั้งหมด</span><b>{{ trains|length }}</b></div><div class="stat"><span>เปิดใช้งาน</span><b>{{ trains|selectattr('enabled')|list|length }}</b></div><div class="stat"><span>วันที่เริ่มใช้</span><b style="font-size:17px">{{ selected_version.effective_date if selected_version else '-' }}</b></div></div></div><div class="table-wrap"><table><thead><tr><th>สถานะ</th><th>ขบวน</th><th>เวลา</th><th>เส้นทาง</th><th>วันให้บริการ</th><th>สถานีต่อไป</th><th>จัดการ</th></tr></thead><tbody>{% for t in trains %}<tr><td><span class="badge {{ 'ok' if t.enabled else 'off' }}">{{ 'เปิด' if t.enabled else 'ปิด' }}</span></td><td><b>{{ t.num }}</b><div class="muted">{{ direction_labels[t.direction] }}</div></td><td>{{ t.time_hhmm }}</td><td>{{ t.origin }} → {{ t.dest }}</td><td>{{ service_labels[t.service_pattern] }}{% if t.service_dates %}<div class="muted">{{ t.service_dates }}</div>{% endif %}</td><td>{{ t.next_station }}</td><td><div class="actions" style="margin:0"><a class="btn gold" href="{{ url_for('admin_schedules',version=selected_version.id,edit=t.id) }}">แก้ไข</a><form method="post" action="{{ url_for('toggle_train',train_id=t.id) }}"><input type="hidden" name="version_id" value="{{ selected_version.id }}"><button class="btn gray">{{ 'ปิดชั่วคราว' if t.enabled else 'เปิดขบวน' }}</button></form><form method="post" action="{{ url_for('delete_train',train_id=t.id) }}" onsubmit="return confirm('ลบขบวนนี้หรือไม่?')"><input type="hidden" name="version_id" value="{{ selected_version.id }}"><button class="btn red">ลบ</button></form></div></td></tr>{% else %}<tr><td colspan="7">ยังไม่มีขบวนรถในตารางนี้</td></tr>{% endfor %}</tbody></table></div></div>
</section></div></main></body></html>
"""

USERS_HTML = r"""
<!doctype html><html lang="th"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>บัญชีผู้ใช้</title><style>{{ management_css }}</style></head><body><main class="wrap"><header class="head"><h1>👥 บัญชีผู้ใช้และสิทธิ์</h1><p>แยกผู้ประกาศ ผู้ดูแลระบบ และผู้ตรวจสอบประวัติ</p></header><nav class="nav"><a href="{{ url_for('index') }}">📢 หน้าประกาศ</a><a href="{{ url_for('admin_schedules') }}">🚆 ตารางรถ</a><a class="active" href="{{ url_for('admin_users') }}">👥 บัญชีผู้ใช้</a><a href="{{ url_for('audio_library_page') }}">🎵 คลังเสียงสำรอง</a><a href="{{ url_for('history_page') }}">🕘 ประวัติ</a><a href="{{ url_for('health_page') }}">🩺 ตรวจสุขภาพ</a><a href="{{ url_for('logout') }}">ออกจากระบบ</a></nav>{% for message in get_flashed_messages() %}<div class="flash">{{ message }}</div>{% endfor %}<div class="grid"><section><div class="card"><h2>เพิ่มบัญชีใหม่</h2><div class="body"><form method="post" action="{{ url_for('create_user') }}"><label>ชื่อผู้ใช้</label><input name="username" required><label style="margin-top:10px">ชื่อที่แสดง</label><input name="display_name" required><label style="margin-top:10px">สิทธิ์</label><select name="role">{% for key,label in role_labels.items() %}<option value="{{ key }}">{{ label }}</option>{% endfor %}</select><label style="margin-top:10px">รหัสผ่านเริ่มต้น</label><input type="password" name="password" minlength="6" required><div class="actions"><button class="btn">เพิ่มบัญชี</button></div></form></div></div></section><section><div class="card"><h2>บัญชีทั้งหมด</h2><div class="table-wrap"><table><thead><tr><th>ผู้ใช้</th><th>สิทธิ์</th><th>สถานะ</th><th>เข้าใช้ล่าสุด</th><th>แก้ไข</th></tr></thead><tbody>{% for u in users %}<tr><td><b>{{ u.display_name }}</b><div class="muted">{{ u.username }}</div></td><td>{{ role_labels[u.role] }}</td><td><span class="badge {{ 'ok' if u.active else 'off' }}">{{ 'ใช้งาน' if u.active else 'ปิด' }}</span></td><td>{{ u.last_login or '-' }}</td><td><form method="post" action="{{ url_for('update_user',user_id=u.id) }}"><div class="fields" style="min-width:460px"><div><input name="display_name" value="{{ u.display_name }}" required></div><div><select name="role">{% for key,label in role_labels.items() %}<option value="{{ key }}" {% if u.role==key %}selected{% endif %}>{{ label }}</option>{% endfor %}</select></div><div><input type="password" name="password" placeholder="รหัสใหม่ (เว้นว่างได้)" minlength="6"></div><div><label><input style="width:auto" type="checkbox" name="active" value="1" {% if u.active %}checked{% endif %}> เปิดใช้งาน</label></div></div><button class="btn gold" style="margin-top:7px">บันทึก</button></form></td></tr>{% endfor %}</tbody></table></div></div></section></div></main></body></html>
"""

HISTORY_HTML = r"""
<!doctype html><html lang="th"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>ประวัติการประกาศ</title><style>{{ management_css }}</style></head><body><main class="wrap"><header class="head"><h1>🕘 ประวัติการประกาศ</h1><p>ใช้ตรวจหาสาเหตุเมื่อระบบมีปัญหา ไม่ใช่เพื่อจับผิดผู้ใช้งาน</p></header><nav class="nav"><a href="{{ url_for('index') }}">📢 หน้าประกาศ</a>{% if current_user.role=='admin' %}<a href="{{ url_for('admin_schedules') }}">🚆 ตารางรถ</a><a href="{{ url_for('admin_users') }}">👥 บัญชีผู้ใช้</a><a href="{{ url_for('audio_library_page') }}">🎵 คลังเสียงสำรอง</a>{% endif %}<a class="active" href="{{ url_for('history_page') }}">🕘 ประวัติ</a><a href="{{ url_for('health_page') }}">🩺 ตรวจสุขภาพ</a><a href="{{ url_for('logout') }}">ออกจากระบบ</a></nav><div class="card"><h2>ตัวกรอง</h2><div class="body"><form method="get"><div class="fields"><div><label>ตั้งแต่วันที่</label><input type="date" name="date_from" value="{{ filters.date_from }}"></div><div><label>ถึงวันที่</label><input type="date" name="date_to" value="{{ filters.date_to }}"></div><div><label>เลขขบวน</label><input name="train_num" value="{{ filters.train_num }}"></div><div><label>ผู้ประกาศ</label><input name="username" value="{{ filters.username }}"></div></div><div class="actions"><button class="btn">ค้นหา</button><a class="btn gray" href="{{ url_for('history_page') }}">ล้างตัวกรอง</a></div></form></div></div><div class="card"><h2>พบ {{ histories|length }} รายการล่าสุด</h2><div class="table-wrap"><table><thead><tr><th>วันเวลา</th><th>ผู้ประกาศ</th><th>ขบวน/ประเภท</th><th>ภาษา/เสียง</th><th>ชานชาลา</th><th>สร้างเสียง</th><th>ผลการเล่น</th><th>Pause / Stop</th><th>ข้อความ</th></tr></thead><tbody>{% for h in histories %}<tr><td>{{ h.started_at }}</td><td>{{ h.username }}</td><td><b>{{ h.train_num or '-' }}</b><div class="muted">{{ h.announcement_type }}</div></td><td>{{ h.announce_mode }}<div class="muted">{{ h.voice }}</div></td><td>{{ h.platform or '-' }}</td><td>{{ h.generation_ms if h.generation_ms is not none else '-' }} ms</td><td>{% if h.playback_success==1 %}<span class="badge ok">สำเร็จ</span>{% elif h.playback_success==0 %}<span class="badge off">ไม่สำเร็จ/หยุด</span>{% else %}<span class="badge warn">ยังไม่จบ</span>{% endif %}{% if h.failure_reason %}<div class="muted">{{ h.failure_reason }}</div>{% endif %}</td><td>พัก {{ h.pause_count }} ครั้ง<div class="muted">Stop: {{ h.stop_time or '-' }}</div></td><td class="message"><details><summary>ดูข้อความและเหตุการณ์</summary><div style="margin:8px 0">{{ h.message|safe if h.message else '-' }}</div><a href="{{ url_for('history_detail',history_id=h.id) }}">ดูเหตุการณ์ทั้งหมด</a></details></td></tr>{% else %}<tr><td colspan="9">ยังไม่มีประวัติ</td></tr>{% endfor %}</tbody></table></div></div></main></body></html>
"""

HISTORY_DETAIL_HTML = r"""
<!doctype html><html lang="th"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>รายละเอียดประวัติ</title><style>{{ management_css }}</style></head><body><main class="wrap"><header class="head"><h1>รายละเอียดประวัติ #{{ history.id }}</h1><p>{{ history.started_at }} · {{ history.username }} · ขบวน {{ history.train_num or '-' }}</p></header><nav class="nav"><a href="{{ url_for('history_page') }}">← กลับหน้าประวัติ</a><a href="{{ url_for('index') }}">หน้าประกาศ</a></nav><div class="card"><h2>ข้อความประกาศ</h2><div class="body message">{{ history.message|safe if history.message else '-' }}</div></div><div class="card"><h2>ลำดับเหตุการณ์</h2><div class="table-wrap"><table><thead><tr><th>เวลา</th><th>เหตุการณ์</th><th>รายละเอียด</th></tr></thead><tbody>{% for e in events %}<tr><td>{{ e.event_at }}</td><td>{{ e.event_type }}</td><td class="message">{{ e.details or '-' }}</td></tr>{% endfor %}</tbody></table></div></div></main></body></html>
"""

HEALTH_HTML = r"""
<!doctype html><html lang="th"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>ตรวจสุขภาพระบบ</title><style>{{ management_css }}</style></head><body><main class="wrap"><header class="head"><h1>🩺 ตรวจสุขภาพระบบ</h1><p>ตรวจ Backend, TTS, ไฟล์เสียง, พื้นที่จัดเก็บ, เวลาเครื่อง และอุปกรณ์เสียง</p></header><nav class="nav"><a href="{{ url_for('index') }}">📢 หน้าประกาศ</a>{% if current_user.role=='admin' %}<a href="{{ url_for('admin_schedules') }}">🚆 ตารางรถ</a><a href="{{ url_for('admin_users') }}">👥 บัญชีผู้ใช้</a><a href="{{ url_for('audio_library_page') }}">🎵 คลังเสียงสำรอง</a>{% endif %}{% if current_user.role in ['admin','auditor'] %}<a href="{{ url_for('history_page') }}">🕘 ประวัติ</a>{% endif %}<a class="active" href="{{ url_for('health_page') }}">🩺 ตรวจสุขภาพ</a><a href="{{ url_for('logout') }}">ออกจากระบบ</a></nav><div class="card"><h2>ผลตรวจอัตโนมัติ</h2><div class="body"><div id="healthList" class="health-list"><div class="health-item"><div class="health-icon">⏳</div><div><b>กำลังตรวจสอบ...</b></div></div></div><div class="actions"><button class="btn" onclick="runHealth()">ตรวจใหม่</button><button class="btn gold" onclick="testSpeaker()">▶ ทดลองลำโพงด้วยเสียงเตือน</button></div><p class="muted">เบราว์เซอร์ไม่สามารถรับรองว่าลำโพงภายนอกเปิดอยู่จริงได้ จึงมีปุ่มทดลองเสียงสำหรับยืนยันด้วยการฟัง</p></div></div></main><script>
function esc(v){const d=document.createElement('div');d.textContent=v??'';return d.innerHTML}function item(label,ok,detail){return `<div class="health-item"><div class="health-icon" style="background:${ok?'#e8f6ed':'#fdebea'}">${ok?'✓':'!'}</div><div><b>${esc(label)}</b><div class="muted">${esc(detail)}</div></div></div>`}async function runHealth(){const list=document.getElementById('healthList');list.innerHTML=item('กำลังตรวจสอบ',true,'กรุณารอสักครู่');try{const started=Date.now();const r=await fetch('/api/health',{cache:'no-store'});const data=await r.json();let html=data.checks.map(c=>item(c.label,c.ok,c.detail)).join('');const delta=Math.abs(Date.now()-data.server_epoch_ms);html+=item('เวลาเครื่อง',delta<120000,`เวลาต่างจาก Backend ${Math.round(delta/1000)} วินาที`);let audioOk=!!(window.Audio&&document.createElement('audio').canPlayType('audio/mpeg'));let detail=audioOk?'เบราว์เซอร์รองรับ MP3 และระบบเสียง':'เบราว์เซอร์ไม่รองรับการเล่น MP3';try{if(navigator.mediaDevices?.enumerateDevices){const devices=await navigator.mediaDevices.enumerateDevices();const outputs=devices.filter(d=>d.kind==='audiooutput');if(outputs.length)detail+=` · พบช่องเสียงออก ${outputs.length} รายการ`;}}catch(e){}html+=item('ลำโพง / อุปกรณ์เสียง',audioOk,detail);list.innerHTML=html}catch(e){list.innerHTML=item('Backend',false,e.message)}}async function testSpeaker(){try{const a=new Audio('/audio/chime.mp3');await a.play()}catch(e){alert('เล่นเสียงไม่ได้: '+e.message)}}runHealth();
</script></body></html>
"""


# ส่ง heartbeat ขณะหน้าเว็บเปิดอยู่ เพื่อไม่ให้ Render Free พักระบบกลางกะทำงาน
# Endpoint นี้ไม่ยิงฐานข้อมูล จึงเบาและไม่เพิ่มภาระ Supabase
@app.route("/api/session/ping", methods=["GET"])
def session_ping():
    if not session.get("user_id"):
        return jsonify(status="expired", message="เซสชันหมดอายุ"), 401
    session.permanent = True
    session.modified = True
    return jsonify(status="ok", server_time=now_iso(), session_hours=SESSION_HOURS)


SESSION_KEEPALIVE_SCRIPT = r"""
<script>
(() => {
    const pingEveryMs = 5 * 60 * 1000;
    let pinging = false;

    async function keepSessionAlive() {
        if (pinging || document.visibilityState === "hidden" || !navigator.onLine) return;
        pinging = true;
        try {
            const response = await fetch("/api/session/ping", {
                method: "GET",
                credentials: "same-origin",
                cache: "no-store",
                headers: { "X-Requested-With": "fetch" }
            });
            if (response.status === 401) {
                const next = encodeURIComponent(location.pathname + location.search);
                location.replace("/login?next=" + next);
            }
        } catch (error) {
            // อินเทอร์เน็ตสะดุดชั่วคราวไม่ควรเด้งออกจากระบบ
            console.warn("Session heartbeat failed:", error);
        } finally {
            pinging = false;
        }
    }

    setTimeout(keepSessionAlive, 30 * 1000);
    setInterval(keepSessionAlive, pingEveryMs);
    window.addEventListener("online", keepSessionAlive);
    document.addEventListener("visibilitychange", () => {
        if (document.visibilityState === "visible") keepSessionAlive();
    });
})();
</script>
"""


def _attach_session_keepalive(html):
    return html.replace("</body>", SESSION_KEEPALIVE_SCRIPT + "</body>")


# เพิ่ม heartbeat เฉพาะหน้าที่ต้องล็อกอิน ไม่เพิ่มในหน้า Login
HTML_PAGE = _attach_session_keepalive(HTML_PAGE)
ADMIN_SCHEDULE_HTML = _attach_session_keepalive(ADMIN_SCHEDULE_HTML)
USERS_HTML = _attach_session_keepalive(USERS_HTML)
HISTORY_HTML = _attach_session_keepalive(HISTORY_HTML)
HISTORY_DETAIL_HTML = _attach_session_keepalive(HISTORY_DETAIL_HTML)
HEALTH_HTML = _attach_session_keepalive(HEALTH_HTML)


@app.route("/login", methods=["GET", "POST"])
def login():
    if get_current_user():
        return redirect(url_for("index"))
    next_url = request.values.get("next") or url_for("index")
    if not next_url.startswith("/") or next_url.startswith("//"):
        next_url = url_for("index")
    if request.method == "POST":
        username = (request.form.get("username") or "").strip()
        password = request.form.get("password") or ""
        with get_db() as conn:
            user = conn.execute("SELECT * FROM users WHERE username=? COLLATE NOCASE", (username,)).fetchone()
            if user and user["active"] and check_password_hash(user["password_hash"], password):
                session.clear()
                session.permanent = True
                _store_session_user(user)
                conn.execute("UPDATE users SET last_login=? WHERE id=?", (now_iso(), user["id"]))
                destination = next_url
                if user["role"] == "auditor" and destination == url_for("index"):
                    destination = url_for("history_page")
                return redirect(destination)
        flash("ชื่อผู้ใช้หรือรหัสผ่านไม่ถูกต้อง")
    with get_db() as conn:
        show_default = (not os.environ.get("INITIAL_ADMIN_PASSWORD") and
                        conn.execute("SELECT COUNT(*) FROM users").fetchone()[0] == 1 and
                        not conn.execute("SELECT last_login FROM users LIMIT 1").fetchone()[0])
    return render_template_string(LOGIN_HTML, next_url=next_url, show_default=show_default)


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/admin/schedules")
@roles_required("admin")
def admin_schedules():
    with get_db() as conn:
        versions = [dict(row) for row in conn.execute("SELECT * FROM schedule_versions ORDER BY effective_date DESC,id DESC").fetchall()]
        version_id = request.args.get("version", type=int) or (versions[0]["id"] if versions else None)
        selected = next((v for v in versions if v["id"] == version_id), None)
        trains = [dict(row) for row in conn.execute("SELECT * FROM trains WHERE version_id=? ORDER BY direction,time_hhmm,num", (version_id,)).fetchall()] if version_id else []
        edit_id = request.args.get("edit", type=int)
        edit_row = conn.execute("SELECT * FROM trains WHERE id=? AND version_id=?", (edit_id, version_id)).fetchone() if edit_id and version_id else None
        edit_train = dict(edit_row) if edit_row else None
    return render_template_string(ADMIN_SCHEDULE_HTML, management_css=MANAGEMENT_CSS, versions=versions,
                                  selected_version=selected, trains=trains, edit_train=edit_train,
                                  service_labels=SERVICE_LABELS, direction_labels=DIRECTION_LABELS,
                                  today=now_bangkok().date().isoformat())


@app.route("/admin/schedules/version/create", methods=["POST"])
@roles_required("admin")
def create_schedule_version():
    name = (request.form.get("name") or "").strip()
    effective_date = (request.form.get("effective_date") or "").strip()
    status = request.form.get("status") or "draft"
    copy_from = request.form.get("copy_from", type=int)
    try:
        date.fromisoformat(effective_date)
        if not name or status not in {"draft", "published"}:
            raise ValueError("ข้อมูลตารางไม่ครบ")
        user = get_current_user()
        with get_db() as conn:
            cursor = conn.execute("INSERT INTO schedule_versions(name,effective_date,status,created_at,created_by) VALUES(?,?,?,?,?)", (name,effective_date,status,now_iso(),user["id"]))
            new_id = cursor.lastrowid
            if copy_from:
                conn.execute("""INSERT INTO trains(version_id,direction,num,label,origin,dest,time_hhmm,time_spoken,next_station,service_pattern,service_dates,enabled,created_at,updated_at)
                              SELECT ?,direction,num,label,origin,dest,time_hhmm,time_spoken,next_station,service_pattern,service_dates,enabled,?,? FROM trains WHERE version_id=?""", (new_id,now_iso(),now_iso(),copy_from))
        invalidate_train_cache()
        flash("สร้างตารางใหม่แล้ว")
        return redirect(url_for("admin_schedules", version=new_id))
    except Exception as exc:
        flash(str(exc))
        return redirect(url_for("admin_schedules"))


@app.route("/admin/schedules/version/<int:version_id>/update", methods=["POST"])
@roles_required("admin")
def update_schedule_version(version_id):
    name = (request.form.get("name") or "").strip()
    effective_date = (request.form.get("effective_date") or "").strip()
    status = request.form.get("status") or "draft"
    try:
        date.fromisoformat(effective_date)
        if not name or status not in {"draft", "published"}: raise ValueError("ข้อมูลไม่ถูกต้อง")
        with get_db() as conn:
            conn.execute("UPDATE schedule_versions SET name=?,effective_date=?,status=? WHERE id=?", (name,effective_date,status,version_id))
        invalidate_train_cache()
        flash("บันทึกข้อมูลตารางแล้ว")
    except Exception as exc: flash(str(exc))
    return redirect(url_for("admin_schedules", version=version_id))


@app.route("/admin/trains/save", methods=["POST"])
@roles_required("admin")
def save_train():
    version_id = request.form.get("version_id", type=int)
    try:
        save_train_record(request.form)
        invalidate_train_cache()
        flash("บันทึกขบวนรถแล้ว และตรวจสอบข้อมูลซ้ำเรียบร้อย")
    except Exception as exc:
        flash(str(exc))
    return redirect(url_for("admin_schedules", version=version_id))


@app.route("/admin/trains/<int:train_id>/toggle", methods=["POST"])
@roles_required("admin")
def toggle_train(train_id):
    version_id = request.form.get("version_id", type=int)
    with get_db() as conn:
        conn.execute("UPDATE trains SET enabled=CASE enabled WHEN 1 THEN 0 ELSE 1 END,updated_at=? WHERE id=?", (now_iso(),train_id))
    invalidate_train_cache()
    flash("เปลี่ยนสถานะขบวนแล้ว")
    return redirect(url_for("admin_schedules", version=version_id))


@app.route("/admin/trains/<int:train_id>/delete", methods=["POST"])
@roles_required("admin")
def delete_train(train_id):
    version_id = request.form.get("version_id", type=int)
    with get_db() as conn: conn.execute("DELETE FROM trains WHERE id=?", (train_id,))
    invalidate_train_cache()
    flash("ลบขบวนแล้ว")
    return redirect(url_for("admin_schedules", version=version_id))


@app.route("/admin/schedules/import", methods=["POST"])
@roles_required("admin")
def import_schedule():
    version_id = request.form.get("version_id", type=int)
    file = request.files.get("file")
    try:
        if not version_id or not file: raise ValueError("กรุณาเลือกตารางและไฟล์")
        inserted, skipped = import_schedule_file(file, version_id)
        invalidate_train_cache()
        message = f"นำเข้าสำเร็จ {inserted} ขบวน"
        if skipped: message += f" · ข้าม {len(skipped)} แถว: " + " | ".join(skipped[:5])
        flash(message)
    except Exception as exc: flash(str(exc))
    return redirect(url_for("admin_schedules", version=version_id))


@app.route("/admin/backup")
@roles_required("admin")
def backup_data():
    tables = ["schedule_versions","trains","users","announcement_history","announcement_events"]
    payload = {"schema_version":1,"created_at":now_iso(),"tables":{}}
    with get_db() as conn:
        for table in tables:
            payload["tables"][table] = [dict(row) for row in conn.execute(f"SELECT * FROM {table}").fetchall()]
    stream = io.BytesIO(json.dumps(payload,ensure_ascii=False,indent=2).encode("utf-8"))
    filename = f"station_backup_{now_bangkok().strftime('%Y%m%d_%H%M%S')}.json"
    return send_file(stream,mimetype="application/json",as_attachment=True,download_name=filename)


@app.route("/admin/restore", methods=["POST"])
@roles_required("admin")
def restore_data():
    file = request.files.get("file")
    try:
        if not file: raise ValueError("ไม่พบไฟล์สำรอง")
        payload = json.load(file)
        tables = payload.get("tables") or {}
        versions = tables.get("schedule_versions",[]); trains=tables.get("trains",[])
        histories=tables.get("announcement_history",[]); events=tables.get("announcement_events",[])
        if not isinstance(versions,list) or not isinstance(trains,list): raise ValueError("รูปแบบไฟล์สำรองไม่ถูกต้อง")
        user=get_current_user()
        with get_db() as conn:
            conn.execute("DELETE FROM announcement_events"); conn.execute("DELETE FROM announcement_history"); conn.execute("DELETE FROM trains"); conn.execute("DELETE FROM schedule_versions")
            for v in versions:
                conn.execute("INSERT INTO schedule_versions(id,name,effective_date,status,created_at,created_by) VALUES(?,?,?,?,?,?)", (v.get('id'),v.get('name'),v.get('effective_date'),v.get('status','published'),v.get('created_at',now_iso()),user['id']))
            for t in trains:
                conn.execute("""INSERT INTO trains(id,version_id,direction,num,label,origin,dest,time_hhmm,time_spoken,next_station,service_pattern,service_dates,enabled,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (t.get('id'),t.get('version_id'),t.get('direction'),t.get('num'),t.get('label'),t.get('origin'),t.get('dest'),t.get('time_hhmm'),t.get('time_spoken'),t.get('next_station',''),t.get('service_pattern','daily'),t.get('service_dates',''),t.get('enabled',1),t.get('created_at',now_iso()),t.get('updated_at',now_iso())))
            for h in histories:
                conn.execute("""INSERT INTO announcement_history(id,started_at,user_id,username,train_num,announcement_type,announce_mode,voice,platform,message,generation_ms,playback_success,pause_times,stop_time,completed_at,failure_reason) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (h.get('id'),h.get('started_at'),None,h.get('username','ไม่ทราบ'),h.get('train_num'),h.get('announcement_type',''),h.get('announce_mode',''),h.get('voice',''),h.get('platform'),h.get('message'),h.get('generation_ms'),h.get('playback_success'),h.get('pause_times','[]'),h.get('stop_time'),h.get('completed_at'),h.get('failure_reason')))
            for e in events:
                conn.execute("INSERT INTO announcement_events(id,history_id,event_type,event_at,details) VALUES(?,?,?,?,?)", (e.get('id'),e.get('history_id'),e.get('event_type'),e.get('event_at'),e.get('details')))
            if USE_POSTGRES:
                for table in ("schedule_versions", "trains", "announcement_history", "announcement_events"):
                    conn.execute(
                        f"SELECT setval(pg_get_serial_sequence('{table}','id'), "
                        f"COALESCE((SELECT MAX(id) FROM {table}), 1), "
                        f"EXISTS(SELECT 1 FROM {table}))"
                    )
        invalidate_train_cache()
        flash("กู้คืนตารางรถและประวัติแล้ว บัญชีผู้ใช้เดิมยังคงอยู่")
    except Exception as exc: flash(f"กู้คืนไม่สำเร็จ: {exc}")
    return redirect(url_for("admin_schedules"))


@app.route("/admin/users")
@roles_required("admin")
def admin_users():
    with get_db() as conn: users=[dict(r) for r in conn.execute("SELECT * FROM users ORDER BY active DESC,role,username").fetchall()]
    return render_template_string(USERS_HTML,management_css=MANAGEMENT_CSS,users=users,role_labels=ROLE_LABELS)


@app.route("/admin/users/create",methods=["POST"])
@roles_required("admin")
def create_user():
    username=(request.form.get('username') or '').strip(); display=(request.form.get('display_name') or '').strip(); role=request.form.get('role'); password=request.form.get('password') or ''
    try:
        if not username or not display or role not in ROLE_LABELS or len(password)<6: raise ValueError("กรอกข้อมูลให้ครบ และรหัสผ่านอย่างน้อย 6 ตัว")
        with get_db() as conn: conn.execute("INSERT INTO users(username,password_hash,display_name,role,active,created_at) VALUES(?,?,?,?,1,?)",(username,generate_password_hash(password),display,role,now_iso()))
        flash("เพิ่มบัญชีแล้ว")
    except DB_INTEGRITY_ERRORS: flash("ชื่อผู้ใช้นี้มีอยู่แล้ว")
    except Exception as exc: flash(str(exc))
    return redirect(url_for('admin_users'))


@app.route("/admin/users/<int:user_id>/update",methods=["POST"])
@roles_required("admin")
def update_user(user_id):
    current=get_current_user(); display=(request.form.get('display_name') or '').strip(); role=request.form.get('role'); password=request.form.get('password') or ''; active=1 if request.form.get('active') else 0
    try:
        if not display or role not in ROLE_LABELS: raise ValueError("ข้อมูลไม่ถูกต้อง")
        if user_id==current['id'] and not active: raise ValueError("ไม่สามารถปิดบัญชีที่กำลังใช้งาน")
        with get_db() as conn:
            existing=conn.execute("SELECT role,active FROM users WHERE id=?",(user_id,)).fetchone()
            if not existing: raise ValueError("ไม่พบบัญชี")
            if existing['role']=='admin' and (role!='admin' or not active):
                count=conn.execute("SELECT COUNT(*) FROM users WHERE role='admin' AND active=1").fetchone()[0]
                if count<=1: raise ValueError("ต้องมีผู้ดูแลระบบที่เปิดใช้งานอย่างน้อย 1 บัญชี")
            conn.execute("UPDATE users SET display_name=?,role=?,active=? WHERE id=?",(display,role,active,user_id))
            if password:
                if len(password)<6: raise ValueError("รหัสผ่านอย่างน้อย 6 ตัว")
                conn.execute("UPDATE users SET password_hash=? WHERE id=?",(generate_password_hash(password),user_id))
        if user_id == current["id"]:
            _store_session_user({"id": user_id, "username": current["username"], "display_name": display, "role": role, "active": active})
        flash("บันทึกบัญชีแล้ว")
    except Exception as exc: flash(str(exc))
    return redirect(url_for('admin_users'))


@app.route("/history")
@roles_required("admin","auditor")
def history_page():
    filters={k:(request.args.get(k) or '').strip() for k in ('date_from','date_to','train_num','username')}
    where=[]; params=[]
    if filters['date_from']: where.append("substr(started_at,1,10)>=?"); params.append(filters['date_from'])
    if filters['date_to']: where.append("substr(started_at,1,10)<=?"); params.append(filters['date_to'])
    if filters['train_num']: where.append("train_num LIKE ?"); params.append('%'+filters['train_num']+'%')
    if filters['username']: where.append("username LIKE ?"); params.append('%'+filters['username']+'%')
    sql="SELECT * FROM announcement_history"+(" WHERE "+" AND ".join(where) if where else "")+" ORDER BY id DESC LIMIT 500"
    with get_db() as conn: rows=[dict(r) for r in conn.execute(sql,params).fetchall()]
    for row in rows:
        try: row['pause_count']=len(json.loads(row.get('pause_times') or '[]'))
        except Exception: row['pause_count']=0
    return render_template_string(HISTORY_HTML,management_css=MANAGEMENT_CSS,histories=rows,filters=filters,current_user=get_current_user())


@app.route("/history/<int:history_id>")
@roles_required("admin","auditor")
def history_detail(history_id):
    with get_db() as conn:
        history=conn.execute("SELECT * FROM announcement_history WHERE id=?",(history_id,)).fetchone()
        events=[dict(r) for r in conn.execute("SELECT * FROM announcement_events WHERE history_id=? ORDER BY id",(history_id,)).fetchall()]
    if not history: abort(404)
    return render_template_string(HISTORY_DETAIL_HTML,management_css=MANAGEMENT_CSS,history=dict(history),events=events)


@app.route("/health")
@login_required
def health_page():
    return render_template_string(HEALTH_HTML,management_css=MANAGEMENT_CSS,current_user=get_current_user())


@app.route("/api/health")
@login_required
def api_health():
    return jsonify(status="success",checks=backend_health_checks(),server_epoch_ms=int(time.time()*1000),server_time=now_iso())


@app.route("/api/history/start",methods=["POST"])
@roles_required("announcer", "admin")
def api_history_start():
    try:
        payload=request.get_json(silent=True) or {}
        history_id=insert_history(payload,get_current_user())
        return jsonify(status="success",history_id=history_id)
    except Exception as exc:
        return jsonify(status="error",message=str(exc)),500


@app.route("/api/history/event",methods=["POST"])
@roles_required("announcer", "admin")
def api_history_event():
    try:
        data=request.get_json(silent=True) or {}; history_id=int(data.get('history_id')); event_type=(data.get('event_type') or '').strip()
        if event_type not in {'generated','pause','resume','stop','success','failed'}: raise ValueError("ประเภทเหตุการณ์ไม่ถูกต้อง")
        event_at=add_history_event(history_id,event_type,data.get('details') or {})
        return jsonify(status="success",event_at=event_at)
    except Exception as exc:
        return jsonify(status="error",message=str(exc)),400


@app.route("/")
@roles_required("announcer", "admin")
def index():
    inbound, outbound, train_data, schedule_version = get_active_train_lists()
    user = get_current_user()
    return render_template_string(
        HTML_PAGE,
        inbound=inbound,
        outbound=outbound,
        trains_json=json.dumps(train_data, ensure_ascii=False),
        grouped_buttons=group_buttons(ANNOUNCEMENT_BUTTONS),
        voice_name=VOICE_NAME,
        en_voice_name=english_voice_for(VOICE_NAME),
        current_user=user,
        role_labels=ROLE_LABELS,
        schedule_version=schedule_version,
    )


@app.route("/audio/<path:filename>")
def serve_audio(filename):
    # ไฟล์เสียงเตือนเดิม ให้วาง chime.mp3 ไว้โฟลเดอร์เดียวกับไฟล์ Python
    if filename == CHIME_FILENAME:
        return send_from_directory(BASE_DIR, CHIME_FILENAME, mimetype="audio/mpeg", as_attachment=False, conditional=True, max_age=604800)

    # In station agent mode, read MP3 from Supabase so any Render worker can serve it.
    if (WINDOWS_TTS_MODE or CLOUDFLARE_TTS_MODE) and re.fullmatch(r"announce_cache_(?:th|en|th_test|en_test)_[a-f0-9]{28}\.mp3", filename):
        with get_db() as conn:
            row = conn.execute("""SELECT mp3 FROM station_tts_jobs
                 WHERE filename=? AND state='complete'""",(filename,)).fetchone()
        if row and row["mp3"] is not None:
            return send_file(io.BytesIO(bytes(row["mp3"])),mimetype="audio/mpeg",
                             download_name=filename,as_attachment=False,max_age=86400)
    return send_from_directory(AUDIO_DIR, filename, mimetype="audio/mpeg", as_attachment=False, conditional=True, max_age=604800)



AUDIO_LIBRARY_HTML = r"""
<!doctype html>
<html lang="th">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>คลังเสียงสำรอง | สถานี{{ station.name_th }}</title>
  <style>
    :root{--maroon:#800000;--dark:#580d19;--gold:#dbb34f;--muted:#756a6a;--line:#eee3dd;--green:#147b51;--bg:#f8f4f0}
    *{box-sizing:border-box}
    body{margin:0;background:linear-gradient(145deg,#fffaf3,var(--bg));color:#30282a;font-family:"Sarabun","Noto Sans Thai","Segoe UI",sans-serif;font-size:15px}
    a{color:inherit}
    button,input,select{font:inherit}
    button{cursor:pointer}
    .wrap{max-width:1180px;padding:22px 16px 50px;margin:auto}
    .hero{background:linear-gradient(115deg,var(--dark),var(--maroon));color:white;border-radius:20px;padding:25px 26px;box-shadow:0 14px 30px #6515151c}
    .hero h1{font-size:clamp(24px,3.5vw,33px);margin:0 0 6px}
    .hero p{margin:0;color:#fff3ee;font-size:14px;line-height:1.65}
    .nav{display:flex;gap:9px;flex-wrap:wrap;margin:16px 0 20px;background:#fff;border:1px solid var(--line);padding:10px;border-radius:15px}
    .nav a{text-decoration:none;background:#fff7f1;padding:9px 12px;border-radius:10px;color:var(--dark);font-weight:700;font-size:13px}
    .nav .active{background:var(--maroon);color:white}
    .grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:14px}
    .card{background:white;border:1px solid var(--line);border-radius:17px;box-shadow:0 5px 19px #5b00000b;padding:19px}
    .label{font-size:13px;color:var(--muted);font-weight:700}
    .big{display:block;font-size:clamp(27px,4vw,38px);font-weight:900;margin-top:9px;font-variant-numeric:tabular-nums;color:var(--dark)}
    .sub{color:var(--muted);font-size:12px;margin-top:3px}
    .quota{margin-top:14px}
    .quota-line{display:flex;justify-content:space-between;gap:12px;flex-wrap:wrap;font-weight:750;font-size:13px}
    .bar{height:12px;background:#f3ebe7;border-radius:999px;overflow:hidden;margin:10px 0}
    .bar>div{height:100%;width:0;background:linear-gradient(90deg,#1f8a68,#d2a93b);border-radius:999px;transition:width .35s}
    .toolbar{display:flex;flex-wrap:wrap;gap:10px;align-items:end;margin-bottom:13px}
    .control{flex:1 1 190px;min-width:0}
    .control label{display:block;font-weight:800;margin-bottom:6px;font-size:13px}
    .control input,.control select{width:100%;border:1px solid #dacec7;border-radius:10px;padding:10px 11px;background:white;color:#38292c;min-height:45px}
    .btn{border:0;color:white;background:var(--maroon);border-radius:10px;padding:11px 17px;font-weight:800;min-height:45px}
    .btn:hover{filter:brightness(.95)}
    .btn-light{background:#f2e7df;color:var(--dark)}
    .pill{display:inline-block;border-radius:99px;padding:5px 9px;background:#e8f7ee;color:#136a41;font-weight:800;font-size:12px}
    .status{margin:10px 0 13px;color:var(--muted);font-size:13px;min-height:20px}
    .item{border:1px solid var(--line);border-radius:13px;background:#fff;margin-bottom:10px;padding:15px;display:grid;grid-template-columns:minmax(0,1fr) auto;gap:10px}
    .file-name{font-weight:850;overflow-wrap:anywhere;color:var(--dark);margin:5px 0}
    .meta{color:var(--muted);font-size:12px;line-height:1.85}
    .sample{font-size:13px;color:#514347;margin-top:8px;line-height:1.7;overflow-wrap:anywhere;white-space:pre-wrap}
    .play{background:#fff6e8;border:1px solid #ead1aa;color:var(--dark);border-radius:10px;padding:8px 11px;font-weight:800;white-space:nowrap;align-self:start}
    audio{width:100%;margin-top:10px;max-width:660px}
    details{margin-top:10px;font-size:13px;color:#554c4c}
    summary{cursor:pointer;font-weight:700}
    .empty{text-align:center;padding:30px 12px;color:var(--muted);background:#fff;border:1px dashed #d6c8be;border-radius:13px}
    .footer-nav{display:flex;justify-content:space-between;gap:10px;align-items:center;margin-top:12px;flex-wrap:wrap}
    .note{font-size:12px;line-height:1.7;color:var(--muted);margin-top:13px}
    .page-text{color:var(--muted);font-size:13px}
    @media(max-width:700px){.grid{grid-template-columns:1fr}.item{grid-template-columns:1fr}.play{justify-self:start}.wrap{padding:12px 10px 30px}.hero{padding:22px 16px}.card{padding:15px}}
  </style>
</head>
<body>
  <main class="wrap">
    <header class="hero">
      <h1>🎵 คลังเสียงสำรอง</h1>
      <p>สถานีรถไฟ{{ station.name_th }} · เก็บไฟล์ MP3 ที่สร้างแล้วไว้ใช้ซ้ำ เพื่อลดการสร้างเสียงใหม่</p>
    </header>
    <nav class="nav" aria-label="เมนูผู้ดูแล">
      <a href="{{ url_for('index') }}">📢 หน้าประกาศ</a>
      <a href="{{ url_for('admin_schedules') }}">🚆 ตารางรถ</a>
      <a href="{{ url_for('admin_users') }}">👥 บัญชีผู้ใช้</a>
      <a href="{{ url_for('history_page') }}">🕘 ประวัติ</a>
      <a class="active" href="{{ url_for('audio_library_page') }}" aria-current="page">🎵 คลังเสียงสำรอง</a>
      <a href="{{ url_for('health_page') }}">🩺 ตรวจสุขภาพ</a>
      <a href="{{ url_for('logout') }}">ออกจากระบบ</a>
    </nav>

    <section class="grid" aria-label="ภาพรวมคลังเสียง">
      <div class="card"><span class="label">ไฟล์เสียงที่จัดเก็บ</span><strong class="big" id="fileCount">—</strong><div class="sub">รายการที่พร้อมเล่นซ้ำ</div></div>
      <div class="card"><span class="label">พื้นที่ใช้งาน</span><strong class="big" id="usedSpace">—</strong><div class="sub">รวมไฟล์ MP3 ใน Supabase</div></div>
      <div class="card"><span class="label">พื้นที่คลังเสียงคงเหลือ</span><strong class="big" id="freeSpace">—</strong><div class="sub" id="storageText">เพดานตามการตั้งค่าระบบ</div></div>
    </section>
    <section class="card quota" aria-label="การใช้งานพื้นที่">
      <div class="quota-line"><span>พื้นที่เก็บเสียง</span><span id="quotaLabel">กำลังโหลด...</span></div>
      <div class="bar" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="0" id="quotaTrack"><div id="quotaFill"></div></div>
      <span class="pill" id="quotaStatus">กำลังตรวจสอบ</span>
      <p class="note">ไฟล์ที่มีอยู่จะถูกนำกลับมาใช้เมื่อข้อความ เสียง และการตั้งค่าตรงกัน หากพื้นที่เกินเพดาน ระบบจะทยอยลบไฟล์ที่ไม่ได้ใช้นานที่สุดโดยอัตโนมัติ เพดานนี้ไม่ใช่พื้นที่ว่างทั้งหมดของ Supabase</p>
    </section>

    <section class="card" style="margin-top:15px">
      <div class="toolbar">
        <div class="control" style="flex:2 1 260px"><label for="search">ค้นหาประกาศหรือเลขขบวน</label><input id="search" placeholder="เช่น 279, งดเดินรถ, คลองบางพระ" autocomplete="off"></div>
        <div class="control"><label for="voice">เลือกเสียง</label><select id="voice"><option value="all">ทุกเสียง</option><option value="th_male">ไทย · Niwat ผู้ชาย</option><option value="th_female">ไทย · Premwadee ผู้หญิง</option><option value="en_male">อังกฤษ · Guy ผู้ชาย</option><option value="en_female">อังกฤษ · Jenny ผู้หญิง</option></select></div>
        <button class="btn" type="button" id="findButton">🔎 ค้นหา</button>
        <button class="btn btn-light" type="button" id="refreshButton">↻ รีเฟรช</button>
      </div>
      <div class="status" id="status" role="status" aria-live="polite">กำลังโหลดรายการเสียง...</div>
      <div id="items"></div>
      <div class="footer-nav">
        <button class="btn btn-light" type="button" id="prevButton">← ก่อนหน้า</button>
        <span class="page-text" id="pageInfo">หน้า 1</span>
        <button class="btn btn-light" type="button" id="nextButton">ถัดไป →</button>
      </div>
      <p class="note">ปุ่มทดลองฟังจะเล่นเสียงบนอุปกรณ์ที่เปิดหน้านี้เท่านั้น ไม่ส่งเสียงออกลำโพงสถานีจากระยะไกล · หน้านี้แสดงข้อมูลสำหรับผู้ดูแลระบบ ไม่มีปุ่มลบไฟล์เสียง</p>
    </section>
  </main>
  <script>
    const $ = id => document.getElementById(id);
    let page = 1;
    let pages = 1;
    let requestSequence = 0;
    const voiceNames = {
      'th-TH-NiwatNeural':'🇹🇭 Niwat · ผู้ชาย',
      'th-TH-PremwadeeNeural':'🇹🇭 Premwadee · ผู้หญิง',
      'en-US-GuyNeural':'🇬🇧 Guy · ผู้ชาย',
      'en-US-JennyNeural':'🇬🇧 Jenny · ผู้หญิง'
    };
    const fmt = n => Number(n || 0).toLocaleString('th-TH');
    function humanSize(bytes){const n=Number(bytes)||0;return n>=1048576?(n/1048576).toFixed(2)+' MB':(n/1024).toFixed(1)+' KB';}
    function showDate(raw){if(!raw)return 'ไม่ทราบวันเวลา';const d=new Date(raw);return Number.isNaN(d.getTime())?raw:d.toLocaleString('th-TH',{timeZone:'Asia/Bangkok',year:'numeric',month:'short',day:'numeric',hour:'2-digit',minute:'2-digit'});}
    function el(tag,className,text){const e=document.createElement(tag);if(className)e.className=className;if(text!==undefined)e.textContent=text;return e;}
    function renderItem(item){
      const row=el('article','item');
      const info=el('div');
      const tag=el('span','pill',voiceNames[item.voice]||item.voice||'ไม่ทราบเสียง');info.appendChild(tag);
      info.appendChild(el('div','file-name',item.filename));
      info.appendChild(el('div','meta','ขนาด '+humanSize(item.bytes)+'  ·  สร้างเมื่อ '+showDate(item.created_at)+'  ·  ใช้ล่าสุด '+showDate(item.updated_at)));
      info.appendChild(el('div','sample',item.preview||'—'));
      const detail=el('details');const summary=el('summary',null,'อ่านข้อความที่ใช้สร้างเสียง');detail.appendChild(summary);
      detail.appendChild(el('div','sample',item.speech_text||'—'));info.appendChild(detail);
      const controls=el('div');
      const play=el('button','play','▶ ทดลองฟัง');play.type='button';
      const player=el('audio');player.controls=true;player.preload='none';player.hidden=true;
      play.addEventListener('click',()=>{
        if(player.hidden){player.src='/audio/'+encodeURIComponent(item.filename);player.hidden=false;play.textContent='🔊 เสียงพร้อมฟัง';}
        player.play().catch(()=>{play.textContent='กดเล่นจากแถบเสียงด้านล่าง';});
      });
      controls.appendChild(play);controls.appendChild(player);
      row.appendChild(info);row.appendChild(controls);return row;
    }
    async function loadSummary(){
      try{
        const r=await fetch('/api/audio-library/status',{cache:'no-store'});
        if(!r.ok)throw new Error('HTTP '+r.status);
        const data=await r.json();
        if(data.status!=='ok')throw new Error('โหลดข้อมูลไม่สำเร็จ');
        const used=Number(data.stored_mb)||0,limit=Number(data.limit_mb)||80;
        const percent=Math.min(100,Math.max(0,used/limit*100));
        $('fileCount').textContent=fmt(data.files);
        $('usedSpace').textContent=used.toFixed(2)+' MB';
        $('freeSpace').textContent=Math.max(0,limit-used).toFixed(2)+' MB';
        $('storageText').textContent='เพดานคลังเสียง '+limit+' MB';
        $('quotaLabel').textContent=used.toFixed(2)+' / '+limit+' MB ('+percent.toFixed(1)+'%)';
        $('quotaFill').style.width=percent+'%';$('quotaTrack').setAttribute('aria-valuenow',percent.toFixed(1));
        $('quotaStatus').textContent=percent<80?'✓ พื้นที่ยังเพียงพอ':(percent<95?'⚠ พื้นที่เริ่มใกล้เต็ม':'⚠ พื้นที่เกือบเต็ม');
      }catch(err){$('quotaLabel').textContent='ตรวจสอบสถานะไม่ได้';$('quotaStatus').textContent='กรุณาลองรีเฟรช';}
    }
    async function loadFiles(){
      const sequence=++requestSequence;
      $('status').textContent='กำลังโหลดรายการไฟล์เสียง...';
      const query=new URLSearchParams({page:String(page),voice:$('voice').value,q:$('search').value.trim()});
      try{
        const r=await fetch('/api/audio-library/files?'+query.toString(),{cache:'no-store'});
        if(!r.ok)throw new Error('HTTP '+r.status);
        const data=await r.json();if(sequence!==requestSequence)return;
        if(data.status!=='ok')throw new Error(data.message||'โหลดรายการไม่สำเร็จ');
        pages=data.pages;page=data.page;
        const list=$('items');list.replaceChildren();
        if(!data.items.length)list.appendChild(el('div','empty','ไม่พบไฟล์เสียงที่ตรงกับคำค้นหา'));
        else data.items.forEach(item=>list.appendChild(renderItem(item)));
        $('status').textContent='พบ '+fmt(data.total)+' ไฟล์เสียง · แสดงครั้งละ '+data.page_size+' ไฟล์';
        $('pageInfo').textContent='หน้า '+fmt(page)+' / '+fmt(pages);
        $('prevButton').disabled=page<=1;$('nextButton').disabled=page>=pages;
      }catch(err){if(sequence!==requestSequence)return;$('status').textContent='โหลดรายการเสียงไม่สำเร็จ: '+err.message;}
    }
    function searchNow(){page=1;loadFiles();}
    $('findButton').addEventListener('click',searchNow);
    $('voice').addEventListener('change',searchNow);
    $('search').addEventListener('keydown',e=>{if(e.key==='Enter')searchNow();});
    $('refreshButton').addEventListener('click',()=>{loadSummary();loadFiles();});
    $('prevButton').addEventListener('click',()=>{if(page>1){page--;loadFiles();}});
    $('nextButton').addEventListener('click',()=>{if(page<pages){page++;loadFiles();}});
    loadSummary();loadFiles();
  </script>
</body></html>
"""


@app.route("/audio-library", methods=["GET"])
@roles_required("admin")
def audio_library_page():
    """Admin dashboard only. Never expose secrets or modify cached audio."""
    return render_template_string(AUDIO_LIBRARY_HTML)


@app.route("/api/audio-library/files", methods=["GET"])
@roles_required("admin")
def audio_library_files():
    """Paginated MP3 metadata, not MP3 blobs; safe for free-tier Postgres."""
    try:
        page = min(100000, max(1, int(request.args.get("page", "1"))))
    except (ValueError, TypeError):
        page = 1
    page_size = 20
    q = (request.args.get("q") or "").strip()[:90]
    filter_name = request.args.get("voice", "all")
    voice_filter = {
        "all": None,
        "th_male": "th-TH-NiwatNeural",
        "th_female": "th-TH-PremwadeeNeural",
        "en_male": "en-US-GuyNeural",
        "en_female": "en-US-JennyNeural",
    }.get(filter_name)
    if filter_name not in {"all", "th_male", "th_female", "en_male", "en_female"}:
        return jsonify(status="error", message="ตัวกรองเสียงไม่ถูกต้อง"), 400

    where = ["state='complete'", "mp3 IS NOT NULL"]
    args = []
    if voice_filter:
        where.append("voice=?")
        args.append(voice_filter)
    if q:
        # User-friendly numeric lookups: 279 also matches existing "2 7 9".
        variants = [q]
        if q.isascii() and q.isdigit() and 1 < len(q) <= 8:
            variants.append(" ".join(q))
            thai_digits = {"0":"ศูนย์","1":"หนึ่ง","2":"สอง","3":"สาม","4":"สี่","5":"ห้า","6":"หก","7":"เจ็ด","8":"แปด","9":"เก้า"}
            variants.append(" ".join(thai_digits[ch] for ch in q))
        conditions = []
        for pattern in dict.fromkeys(variants):
            conditions.append("LOWER(speech_text) LIKE LOWER(?)")
            args.append("%" + pattern + "%")
        conditions.append("LOWER(filename) LIKE LOWER(?)")
        args.append("%" + q + "%")
        where.append("(" + " OR ".join(conditions) + ")")
    clause = " AND ".join(where)
    with get_db() as conn:
        count_row = conn.execute("SELECT COUNT(*) AS total FROM station_tts_jobs WHERE " + clause, tuple(args)).fetchone()
        total = int(count_row["total"] or 0)
        pages = max(1, (total + page_size - 1) // page_size)
        page = min(page, pages)
        rows = conn.execute("""SELECT filename,voice,speech_text,created_at,updated_at,LENGTH(mp3) AS file_size
                                FROM station_tts_jobs WHERE """ + clause + " ORDER BY updated_at DESC, filename ASC LIMIT ? OFFSET ?",
                            tuple(args) + (page_size, (page - 1) * page_size)).fetchall()
    items = []
    for row in rows:
        speech = str(row["speech_text"] or "")
        items.append({
            "filename": row["filename"], "voice": row["voice"],
            "preview": speech[:155] + ("…" if len(speech) > 155 else ""),
            "speech_text": speech[:3000],
            "created_at": row["created_at"], "updated_at": row["updated_at"],
            "bytes": int(row["file_size"] or 0),
        })
    return jsonify(status="ok", items=items, total=total, page=page,
                   pages=pages, page_size=page_size)


@app.route("/api/audio-library/status", methods=["GET"])
@roles_required("admin")
def audio_library_status():
    """Read-only health check: never expose MP3 content or authentication keys."""
    with get_db() as conn:
        summary = conn.execute("""SELECT COUNT(*) AS total_files,
                COALESCE(SUM(LENGTH(mp3)),0) AS total_bytes
            FROM station_tts_jobs WHERE state='complete' AND mp3 IS NOT NULL""").fetchone()
    count = int(summary["total_files"] or 0)
    size = int(summary["total_bytes"] or 0)
    return jsonify(status="ok", files=count,
                   stored_mb=round(size / (1024 * 1024), 2),
                   limit_mb=AUDIO_DB_CACHE_MAX_MB,
                   storage="Supabase PostgreSQL",
                   note="เสียงเดิมจะใช้ซ้ำอัตโนมัติ; เมื่อเกินเพดานจึงลบเสียงที่ไม่ได้ใช้นานที่สุด")

@app.route("/test-station-voice", methods=["POST"])
@roles_required("announcer", "admin")
def test_station_voice():
    cleanup_old_audio()
    data = request.get_json(silent=True) or {}
    thai_voice = (data.get("thai_voice") or VOICE_NAME).strip()
    if thai_voice not in THAI_VOICE_OPTIONS:
        thai_voice = VOICE_NAME

    mode = (data.get("announce_mode") or "thai_only").strip()
    if mode not in {"thai_only", "english_only", "bilingual"}:
        mode = "thai_only"

    english_voice = english_voice_for(thai_voice)
    segments = []
    thai_text = ""
    english_text = ""

    if mode in {"thai_only", "bilingual"}:
        thai_text = f"ผู้โดยสารโปรดทราบ ที่นี่สถานี{current_station()['name_th']} ที่นี่สถานี{current_station()['name_th']} ขอบคุณครับ"
        thai_text = apply_voice_politeness(thai_text, thai_voice)
        segments.append({
            "code": "th_test",
            "label": "ภาษาไทย",
            "text": prepare_tts_text(thai_text),
            "voice": thai_voice,
            "rate": TTS_RATE,
            "volume": TTS_VOLUME,
            "pitch": TTS_PITCH,
        })

    if mode in {"english_only", "bilingual"}:
        english_text = f"Attention please. This is {current_station()['name_en']} Station. Thank you."
        segments.append({
            "code": "en_test",
            "label": "ภาษาอังกฤษ",
            "text": prepare_english_tts_text(english_text),
            "voice": english_voice,
            "rate": TTS_EN_RATE,
            "volume": TTS_EN_VOLUME,
            "pitch": TTS_EN_PITCH,
        })

    audio_urls = []
    audio_labels = []
    try:
        filenames = generate_audio_segments(segments)
        for segment, filename in zip(segments, filenames):
            audio_urls.append(f"/audio/{filename}")
            audio_labels.append(segment["label"])
    except RemoteAudioPending as exc:
        preview = (f"🇹🇭 {thai_text}<br><br>🇬🇧 {english_text}" if mode == "bilingual" else
                   f"🇬🇧 {english_text}" if mode == "english_only" else f"🇹🇭 {thai_text}")
        return jsonify(status="pending",job_ids=exc.job_ids,audio_labels=[x["label"] for x in segments],
                       text_preview=preview,thai_voice=thai_voice,english_voice=english_voice),202
    except AudioGenerationError as exc:
        app.logger.warning("Voice generation failed: %s", exc.detail)
        return jsonify(status="error", error_code="tts_unavailable", message=str(exc), detail=exc.detail), 503
    except FileNotFoundError:
        return jsonify({"status": "error", "message": "ยังไม่ได้ติดตั้ง edge-tts ให้รันคำสั่ง: pip install edge-tts"}), 500
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or str(exc)).strip()
        return jsonify({"status": "error", "message": f"สร้างเสียงทดสอบไม่สำเร็จ: {detail}"}), 500
    except Exception as exc:
        return jsonify({"status": "error", "message": str(exc)}), 500

    if mode == "bilingual":
        preview = f"🇹🇭 {thai_text}<br><br>🇬🇧 {english_text}"
    elif mode == "english_only":
        preview = f"🇬🇧 {english_text}"
    else:
        preview = f"🇹🇭 {thai_text}"

    return jsonify({
        "status": "success",
        "audio_url": audio_urls[0] if audio_urls else "",
        "audio_urls": audio_urls,
        "audio_labels": audio_labels,
        "text_preview": preview,
        "thai_voice": thai_voice,
        "english_voice": english_voice,
    })

@app.route("/announce", methods=["POST"])
@roles_required("announcer", "admin")
def announce():
    generation_started = time.perf_counter()
    cleanup_old_audio()
    data = request.get_json(silent=True) or {}

    mode = (data.get("announce_mode") or "thai_only").strip()
    allowed_modes = {"thai_only", "english_only", "bilingual"}
    if mode not in allowed_modes:
        return jsonify({"status": "error", "message": "รูปแบบภาษาที่เลือกไม่ถูกต้อง"}), 400

    thai_text = ""
    english_text = ""
    segments = []
    thai_voice = (data.get("thai_voice") or VOICE_NAME).strip()
    if thai_voice not in THAI_VOICE_OPTIONS:
        thai_voice = VOICE_NAME
    english_voice = english_voice_for(thai_voice)

    if mode in {"thai_only", "bilingual"}:
        try:
            thai_text = build_announcement(data)
            thai_text = apply_voice_politeness(thai_text, thai_voice)
        except Exception as exc:
            return jsonify({"status": "error", "message": f"สร้างข้อความไทยไม่สำเร็จ: {exc}"}), 400

        if not thai_text:
            return jsonify({"status": "error", "message": "ไม่มีข้อความภาษาไทยสำหรับประกาศ"}), 400

        segments.append({
            "code": "th",
            "display_label": "ภาษาไทย",
            "text": thai_text,
            "voice": thai_voice,
            "rate": TTS_RATE,
            "volume": TTS_VOLUME,
            "pitch": TTS_PITCH,
            "prepare": prepare_tts_text,
        })

    if mode in {"english_only", "bilingual"}:
        try:
            english_text = build_english_announcement(data)
        except Exception as exc:
            return jsonify({"status": "error", "message": f"สร้างข้อความอังกฤษไม่สำเร็จ: {exc}"}), 400

        if not english_text:
            return jsonify({"status": "error", "message": "ไม่มีข้อความภาษาอังกฤษสำหรับประกาศ"}), 400

        segments.append({
            "code": "en",
            "display_label": "ภาษาอังกฤษ",
            "text": english_text,
            "voice": english_voice,
            "rate": TTS_EN_RATE,
            "volume": TTS_EN_VOLUME,
            "pitch": TTS_EN_PITCH,
            "prepare": prepare_english_tts_text,
        })

    audio_urls = []
    audio_labels = []

    try:
        filenames = generate_audio_segments(segments)
        for segment, filename in zip(segments, filenames):
            audio_urls.append(f"/audio/{filename}")
            audio_labels.append(segment["display_label"])
    except RemoteAudioPending as exc:
        preview = (f"🇹🇭 {thai_text}<br><br>🇬🇧 {english_text}" if mode == "bilingual" else
                   f"🇬🇧 {english_text}" if mode == "english_only" else f"🇹🇭 {thai_text}")
        return jsonify(status="pending",job_ids=exc.job_ids,audio_labels=[x["display_label"] for x in segments],
                       text_preview=preview,thai_voice=thai_voice,english_voice=english_voice),202

    except AudioGenerationError as exc:
        app.logger.warning("Announcement generation failed: %s", exc.detail)
        return jsonify(status="error", error_code="tts_unavailable", message=str(exc),
                       detail=exc.detail, text_preview=thai_text or english_text), 503
    except FileNotFoundError:
        return jsonify({
            "status": "error",
            "message": "ยังไม่ได้ติดตั้ง edge-tts ให้รันคำสั่ง: pip install edge-tts",
            "text_preview": thai_text or english_text,
        }), 500
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or str(exc)).strip()
        return jsonify({
            "status": "error",
            "message": f"สร้างเสียงไม่สำเร็จ: {detail}",
            "text_preview": thai_text or english_text,
        }), 500
    except Exception as exc:
        return jsonify({
            "status": "error",
            "message": str(exc),
            "text_preview": thai_text or english_text,
        }), 500

    if not audio_urls:
        return jsonify({
            "status": "error",
            "message": "ไม่มีไฟล์เสียงสำหรับประกาศ",
            "text_preview": thai_text or english_text,
        }), 500

    if mode == "bilingual":
        preview = f"🇹🇭 {thai_text}<br><br>🇬🇧 {english_text}"
    elif mode == "english_only":
        preview = f"🇬🇧 {english_text}"
    else:
        preview = f"🇹🇭 {thai_text}"

    return jsonify({
        "status": "success",
        "audio_url": audio_urls[0],
        "audio_urls": audio_urls,
        "audio_labels": audio_labels,
        "announce_mode": mode,
        "text_preview": preview,
        "generation_ms": int((time.perf_counter() - generation_started) * 1000),
    })

# Install station scoping after the original routes and speech functions exist.
from multi_station import install as install_multi_station
install_multi_station(app, globals())

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=False)
