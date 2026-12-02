#!/usr/bin/env python3
"""
灯光派工系统 · 企业级后端
================================
- 身份:飞书 OAuth 登录(真名+头像)
- 权限:服务器端 RBAC 强制 —— team/staff/lead/admin
- 数据:SQLite app/dispatch.db(WAL),首启自动从 data.json 迁移 teams+sla
- 审计:所有变更记录 谁/何时/干了什么
- 通知:飞书机器人私信(派单/抢单)
- 依赖:Python 3.9 标准库,零 pip

运行:  python3 app/server.py     → http://<本机IP>:8848
环境(.env,项目根):
  DISPATCH_APP_ID / DISPATCH_APP_SECRET   「灯光派工」飞书应用凭据(配好后启用真实登录+通知)
  DISPATCH_WECHAT_APP_ID / DISPATCH_WECHAT_APP_SECRET  微信小程序登录凭据
  DISPATCH_BASE_URL                        HTTPS 对外地址(OAuth 回调用)
  DISPATCH_HOST / DISPATCH_PORT            默认 0.0.0.0 / 8848
"""
import base64
from array import array
import math
from functools import lru_cache
import zlib
import wave
import hashlib
import hmac
import io
import ipaddress
import json
import logging
import os
import secrets
import shutil
import sqlite3
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from logging.handlers import RotatingFileHandler
from pathlib import Path

@lru_cache(maxsize=4)
def radar_samples(rate, rounds):
    duration = 4.35 if rounds == 3 else 1.47
    pcm = array("h", [0]) * round(duration * rate)
    notes = [(659.25, 0, .34, .62), (880, .30, .38, .68), (1174.66, .64, .58, .72)]
    for repeat in range(rounds):
        for frequency, offset, duration, level in notes:
            start = round((.20 + repeat * 1.44 + offset) * rate)
            for i in range(round(duration * rate)):
                t = i / rate
                envelope = min(1, t / .018) * math.exp(-9 * max(0, t - duration * .56) / (duration * .44))
                triangle = 2 / math.pi * math.asin(math.sin(2 * math.pi * frequency * t))
                pcm[start + i] += round(32767 * level * envelope * triangle)
    return pcm


@lru_cache(maxsize=2)
def classic_chime_wav(rounds=3):
    rate = 22050
    pcm = radar_samples(rate, rounds)
    output = io.BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setparams((1, 2, rate, 0, "NONE", "not compressed"))
        audio.writeframes(pcm.tobytes())
    return output.getvalue()


@lru_cache(maxsize=1)
def voice_recordings():
    pcm = zlib.decompress(base64.b64decode(VOICE_PCM))
    clips = []
    start = 0
    for length in VOICE_LENGTHS:
        clips.append(pcm[start:start + length])
        start += length
    return clips


@lru_cache(maxsize=32)
def order_alert_wav(room="8", voice="male", radar=False):
    if room in ("8", "八"):
        recording = ROOM_EIGHT_FEMALE_PCM if voice == "female" else ROOM_EIGHT_PCM
        phrase = zlib.decompress(base64.b64decode(recording))
        return repeated_voice_wav(phrase, rate=24000, width=2, radar=radar)
    clips = voice_recordings()
    if room:
        symbols = "0123456789十百千"
        digits = room.translate(str.maketrans("零一二三四五六七八九〇两", "012345678902"))
        phrase = b"".join(clips[symbols.index(ch)] for ch in digits) + clips[13]
    else:
        phrase = clips[14]
    return repeated_voice_wav(phrase, rate=16000, width=1, radar=radar)


def repeated_voice_wav(phrase, rate, width, radar):
    silence = b"\x80" if width == 1 else b"\x00\x00"
    pcm = silence * (rate // 5) + (silence * (rate * 3 // 10)).join([phrase] * 3)
    if radar:
        intro = radar_samples(rate, 1)
        prefix = intro.tobytes() if width == 2 else bytes((sample >> 8) + 128 for sample in intro)
        pcm = prefix + pcm
    output = io.BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setparams((1, width, rate, 0, "NONE", "not compressed"))
        audio.writeframes(pcm)
    return output.getvalue()


ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

try:
    from . import business, service
except ImportError:
    import business
    import service

PROJECT = ROOT.parent
LEGACY_JSON = ROOT / "data.json"
FEISHU = "https://open.feishu.cn/open-apis"
AUTHORIZE_URL = "https://accounts.feishu.cn/open-apis/authen/v1/authorize"
WECHAT_API = "https://api.weixin.qq.com"

SESSION_DAYS = 30
TECH_STATUS = ("free", "busy", "check", "rest", "off")
ORDER_STATUS = business.ORDER_STATUS
ROLES = ("team", "staff", "admin")
TECH_ROLES = ("灯光师", "学徒")
SHIFTS = ("早班", "中班", "晚班", "机动")
TEST_PROFILES = {
    "team": {"open_id": "test:team", "name": "测试团队", "role": "team", "status": "off", "grp": "", "lead": 0},
    "staff": {"open_id": "test:staff", "name": "测试师傅", "role": "staff", "status": "free", "grp": "灯光组", "lead": 0},
    "lead": {"open_id": "test:lead", "name": "测试组长", "role": "staff", "status": "free", "grp": "灯光组", "lead": 1},
    "admin": {"open_id": "test:admin", "name": "测试管理员", "role": "admin", "status": "free", "grp": "视觉组", "lead": 1},
}


# ───────────────────────── env ─────────────────────────
def load_dotenv():
    p = PROJECT / ".env"
    if not p.exists():
        return
    for raw in p.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


load_dotenv()
APP_ID = os.environ.get("DISPATCH_APP_ID", "").strip()
APP_SECRET = os.environ.get("DISPATCH_APP_SECRET", "").strip()
WECHAT_APP_ID = os.environ.get("DISPATCH_WECHAT_APP_ID", "").strip()
WECHAT_APP_SECRET = os.environ.get("DISPATCH_WECHAT_APP_SECRET", "").strip()
BASE_URL = os.environ.get("DISPATCH_BASE_URL", "").strip().rstrip("/") or "http://localhost:8848"
COOKIE_SECURE = "; Secure" if BASE_URL.lower().startswith("https://") else ""
HOST = os.environ.get("DISPATCH_HOST", "0.0.0.0")
PORT = int(os.environ.get("DISPATCH_PORT", "8848"))
TEST_MODE = os.environ.get("DISPATCH_TEST_MODE", "").strip().lower() in ("1", "true", "yes", "on")
SERVER_VERSION = "v1203b"  # 与 index.html 的 APP_VERSION 同步改;前端会校验,不一致提示重启服务
RELEASE_REVISION = (PROJECT / "RELEASE").read_text(encoding="ascii").strip() \
    if (PROJECT / "RELEASE").is_file() else "development"
DATA_ROOT = Path(os.environ.get("DISPATCH_DATA_DIR", "").strip()) if os.environ.get("DISPATCH_DATA_DIR", "").strip() \
    else ROOT
DB_PATH = Path(os.environ.get("DISPATCH_DB_PATH", "").strip()) if os.environ.get("DISPATCH_DB_PATH", "").strip() \
    else DATA_ROOT / ("dispatch-test.db" if TEST_MODE else "dispatch.db")
FEISHU_CONFIGURED = bool(APP_ID and APP_SECRET) and not TEST_MODE
WECHAT_CONFIGURED = bool(WECHAT_APP_ID and WECHAT_APP_SECRET) and not TEST_MODE
MAX_REQUEST_BYTES = 64 * 1024
MEDIA_DIR = DATA_ROOT / "media"
MEDIA_MAX_BYTES = 30 * 1024 * 1024
MEDIA_PENDING_FILE_LIMIT = 6
MEDIA_PENDING_BYTES = 180 * 1024 * 1024
MEDIA_DISK_RESERVE_BYTES = 512 * 1024 * 1024
WECHAT_BIND_CODE_SECONDS = 10 * 60
LOG_DIR = DATA_ROOT / "logs"
BACKUP_DIR = Path(os.environ.get("DISPATCH_BACKUP_DIR", "").strip()) if os.environ.get("DISPATCH_BACKUP_DIR", "").strip() \
    else DATA_ROOT / "backups"
BACKUP_MIRROR_DIR = Path(os.environ.get("DISPATCH_BACKUP_MIRROR_DIR", "").strip()) \
    if os.environ.get("DISPATCH_BACKUP_MIRROR_DIR", "").strip() else None
PROCESS_STARTED = time.time()
# 上传 content-type → 落盘扩展名
MEDIA_EXT = {
    "audio/mpeg": "mp3", "audio/mp3": "mp3", "audio/mp4": "m4a", "audio/aac": "m4a",
    "audio/x-m4a": "m4a", "audio/wav": "wav", "audio/x-wav": "wav", "audio/webm": "weba",
    "audio/ogg": "ogg", "audio/3gpp": "3gp",
    "video/mp4": "mp4", "video/webm": "webm", "video/quicktime": "mov",
    "video/3gpp": "3gp", "video/x-matroska": "mkv",
}
# 扩展名 → 回放 content-type
EXT_CONTENT_TYPE = {
    "mp3": "audio/mpeg", "m4a": "audio/mp4", "wav": "audio/wav", "weba": "audio/webm",
    "ogg": "audio/ogg", "3gp": "video/3gpp", "mp4": "video/mp4", "webm": "video/webm",
    "mov": "video/quicktime", "mkv": "video/x-matroska",
}


# ───────────────────────── db ─────────────────────────
def db():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


SCHEMA = """
CREATE TABLE IF NOT EXISTS users(
  open_id   TEXT PRIMARY KEY,
  union_id  TEXT DEFAULT '',
  name      TEXT NOT NULL,
  avatar    TEXT DEFAULT '',
  role      TEXT NOT NULL DEFAULT 'team',
  tech_role TEXT DEFAULT '灯光师',
  shift     TEXT DEFAULT '中班',
  status    TEXT DEFAULT 'off',
  task      TEXT DEFAULT '',
  work_hours TEXT DEFAULT '',
  created_at TEXT,
  last_login TEXT
);
CREATE TABLE IF NOT EXISTS teams(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL, room TEXT DEFAULT '',
  rehearsal TEXT DEFAULT '', onair TEXT DEFAULT '',
  lighting_owner_id TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS sla(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  task_type TEXT NOT NULL, minutes INTEGER NOT NULL DEFAULT 30,
  buffer INTEGER NOT NULL DEFAULT 10, note TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS shifts(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL, start TEXT DEFAULT '', end TEXT DEFAULT '', sort INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS groups(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  name TEXT NOT NULL, color TEXT DEFAULT '#8E8E93', sort INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS orders(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  date TEXT NOT NULL, team TEXT NOT NULL, room TEXT DEFAULT '',
  task_type TEXT NOT NULL, minutes INTEGER NOT NULL,
  base_time TEXT DEFAULT '', arrive TEXT DEFAULT '',
  assignee_id TEXT DEFAULT '', assignee_name TEXT DEFAULT '',
  status TEXT NOT NULL DEFAULT 'pending',
  creator_id TEXT DEFAULT '', creator_name TEXT DEFAULT '',
  note TEXT DEFAULT '', media TEXT DEFAULT '', media_kind TEXT DEFAULT '',
  created_at TEXT,
  accepted_at TEXT DEFAULT '', started_at TEXT DEFAULT '', done_at TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS sessions(
  sid TEXT PRIMARY KEY, open_id TEXT NOT NULL,
  created_at TEXT, expires_at TEXT
);
CREATE TABLE IF NOT EXISTS wechat_accounts(
  wx_openid TEXT PRIMARY KEY,
  user_open_id TEXT NOT NULL UNIQUE,
  bound_at TEXT NOT NULL,
  last_login TEXT DEFAULT '',
  FOREIGN KEY(user_open_id) REFERENCES users(open_id)
);
CREATE TABLE IF NOT EXISTS wechat_bind_codes(
  code_hash TEXT PRIMARY KEY,
  user_open_id TEXT NOT NULL UNIQUE,
  created_at TEXT NOT NULL,
  expires_at TEXT NOT NULL,
  used_at TEXT DEFAULT '',
  FOREIGN KEY(user_open_id) REFERENCES users(open_id)
);
CREATE TABLE IF NOT EXISTS audit(
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts TEXT NOT NULL, open_id TEXT, name TEXT,
  action TEXT NOT NULL, detail TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY, v TEXT);
CREATE UNIQUE INDEX IF NOT EXISTS idx_teams_name ON teams(name);
CREATE UNIQUE INDEX IF NOT EXISTS idx_sla_task_type ON sla(task_type);
CREATE UNIQUE INDEX IF NOT EXISTS idx_shifts_name ON shifts(name);
CREATE INDEX IF NOT EXISTS idx_orders_status_assignee ON orders(status,assignee_id);
CREATE INDEX IF NOT EXISTS idx_sessions_expires ON sessions(expires_at);
CREATE INDEX IF NOT EXISTS idx_wechat_bind_codes_expires ON wechat_bind_codes(expires_at);
"""

DEFAULT_SLA = [
    ("常规搭场", 30, 10, "换直播间 / 新场搭建"),
    ("彩排陪场", 45, 10, "彩排全程盯场"),
    ("场景微调", 10, 5, "亮度/色温小改"),
    ("画面检查", 10, 5, "巡查出图效果"),
    ("新团首搭", 60, 15, "新团首次搭光,存预设"),
]

DEFAULT_SHIFTS = [
    ("早班", "09:00", "18:00", 1),
    ("中班", "14:00", "23:00", 2),
    ("晚班", "18:00", "03:00", 3),
]

# 三个组(可在配置页增删/改色)。grp 列存组名字符串。
DEFAULT_GROUPS = [
    ("灯光组", "#FF9F0A", 1),
    ("设备组", "#32ADE6", 2),
    ("视觉组", "#AF52DE", 3),
]
FIRST_GROUP = DEFAULT_GROUPS[0][0]  # 灯光组:历史数据归入此组
DEFAULT_GROUP_SLA = {
    "灯光组": DEFAULT_SLA,
    "设备组": [
        ("设备调试", 20, 10, "设备/线路检查"),
        ("声卡麦调试", 15, 5, "音频设备"),
        ("网络排障", 20, 10, "网络/推流"),
        ("机位搬运", 30, 10, "机位/支架"),
        ("开播前检查", 10, 5, "全套设备巡检"),
    ],
    "视觉组": [
        ("字幕包装", 20, 5, "字幕/包装条"),
        ("画面切换", 15, 5, "导播切换"),
        ("转场/贴纸", 10, 5, "转场特效"),
        ("OBS 场景", 20, 10, "OBS 场景搭建"),
        ("绿幕抠像", 25, 10, "抠像/虚拟背景"),
    ],
}


def ensure_columns(conn, table, cols):
    """给已存在的表补列(SQLite ADD COLUMN 不损数据),用于线上库平滑升级。"""
    have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
    for name, decl in cols.items():
        if name not in have:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


def init_db():
    DATA_ROOT.mkdir(parents=True, exist_ok=True)
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    conn = db()
    conn.executescript(SCHEMA)
    conn.execute("PRAGMA journal_mode=WAL")
    ensure_columns(conn, "orders", {
        "note": "TEXT DEFAULT ''", "media": "TEXT DEFAULT ''", "media_kind": "TEXT DEFAULT ''",
        "accepted_at": "TEXT DEFAULT ''", "started_at": "TEXT DEFAULT ''", "done_at": "TEXT DEFAULT ''",
        "feishu_task_guid": "TEXT DEFAULT ''", "urgent": "INTEGER DEFAULT 0",
        "grp": "TEXT DEFAULT ''", "done_note": "TEXT DEFAULT ''",
        "media2": "TEXT DEFAULT ''", "media2_kind": "TEXT DEFAULT ''",
        "booked": "INTEGER DEFAULT 0",
        "overrun_notified": "INTEGER DEFAULT 0",
        "duration_review": "TEXT DEFAULT ''",
        "duration_assignee_id": "TEXT DEFAULT ''",
        "booking_hold_id": "TEXT DEFAULT ''",
        "capacity_alert": "INTEGER DEFAULT 0",
        "named_request": "INTEGER DEFAULT 0",
        "admin_override": "INTEGER DEFAULT 0",
    })
    ensure_columns(conn, "users", {"grp": "TEXT DEFAULT ''", "lead": "INTEGER DEFAULT 0",
                                    "intern": "INTEGER DEFAULT 0", "leave_until": "TEXT DEFAULT ''",
                                    "alias": "TEXT DEFAULT ''",
                                    "approved": "INTEGER DEFAULT 0",
                                    "blocked": "INTEGER DEFAULT 0",
                                    "read_only": "INTEGER DEFAULT 0",
                                    "dispatch_enabled": "INTEGER DEFAULT 0"})
    ensure_columns(conn, "teams", {"lighting_owner_id": "TEXT DEFAULT ''"})
    # 准入门:老用户一次性放行;此后新的飞书登录默认「待审核」,管理员在人员页放行
    if conn.execute("SELECT v FROM settings WHERE k='approved_migrated'").fetchone() is None:
        conn.execute("UPDATE users SET approved=1")
        conn.execute("INSERT OR REPLACE INTO settings(k,v) VALUES('approved_migrated','1')")
    # 内部系统默认人工准入；旧的自动放行设置升级后立即收紧，既有已授权账号不受影响。
    conn.execute("INSERT OR IGNORE INTO settings(k,v) VALUES('gate_mode','manual')")
    conn.execute("UPDATE settings SET v='manual' WHERE k='gate_mode' AND v='open'")
    conn.execute("INSERT OR IGNORE INTO settings(k,v) VALUES('feishu_calendar_name','团播派工排期')")
    ensure_columns(conn, "sla", {"grp": "TEXT DEFAULT ''"})
    ensure_columns(conn, "groups", {"auto": "INTEGER DEFAULT 0"})
    # 组:种子三个组 + 历史数据归入首个组；默认任务只在数据库首次初始化时创建。
    conn.execute("DROP INDEX IF EXISTS idx_sla_task_type")  # 任务名允许跨组重复
    if conn.execute("SELECT COUNT(*) c FROM groups").fetchone()["c"] == 0:
        conn.executemany("INSERT INTO groups(name,color,sort) VALUES(?,?,?)", DEFAULT_GROUPS)
    conn.execute("UPDATE sla SET grp=? WHERE grp='' OR grp IS NULL", (FIRST_GROUP,))
    conn.execute("UPDATE users SET grp=? WHERE role='staff' AND (grp='' OR grp IS NULL)", (FIRST_GROUP,))
    conn.execute("UPDATE orders SET grp=? WHERE grp='' OR grp IS NULL", (FIRST_GROUP,))
    task_defaults_initialized = conn.execute(
        "SELECT v FROM settings WHERE k='task_defaults_initialized'"
    ).fetchone()
    if task_defaults_initialized is None:
        if conn.execute("SELECT COUNT(*) c FROM sla").fetchone()["c"] == 0:
            for gname, tasks in DEFAULT_GROUP_SLA.items():
                conn.executemany(
                    "INSERT INTO sla(task_type,minutes,buffer,note,grp) VALUES(?,?,?,?,?)",
                    [(t[0], t[1], t[2], t[3], gname) for t in tasks],
                )
        conn.execute("INSERT INTO settings(k,v) VALUES('task_defaults_initialized','1')")
    # 早期版本会在每次启动时强制补回“编歌”。只移除该系统种子一次，此后任务完全由管理员维护。
    if conn.execute("SELECT v FROM settings WHERE k='legacy_biange_seed_removed'").fetchone() is None:
        conn.execute(
            """DELETE FROM sla WHERE grp='灯光组' AND task_type='编歌'
               AND minutes=60 AND buffer=10 AND note='需附歌曲音频或视频'"""
        )
        conn.execute("INSERT INTO settings(k,v) VALUES('legacy_biange_seed_removed','1')")
    # 迁移:teams / sla 为空时,从 data.json(真数据)导入,否则用默认 SLA
    if conn.execute("SELECT COUNT(*) c FROM teams").fetchone()["c"] == 0:
        rows = []
        if LEGACY_JSON.exists():
            try:
                legacy = json.loads(LEGACY_JSON.read_text(encoding="utf-8"))
                for t in legacy.get("teams", []):
                    rows.append((t.get("团队名", ""), t.get("直播间", ""),
                                 t.get("彩排时间", ""), t.get("开播时间", "")))
            except Exception as e:
                print(f"[migrate] data.json teams 读取失败: {e}")
        rows = [r for r in rows if r[0]]
        if rows:
            conn.executemany("INSERT INTO teams(name,room,rehearsal,onair) VALUES(?,?,?,?)", rows)
            print(f"[migrate] 已从 data.json 导入 {len(rows)} 个团队")
    if task_defaults_initialized is None and conn.execute(
        "SELECT COUNT(*) c FROM sla"
    ).fetchone()["c"] == 0:
        rows = []
        if LEGACY_JSON.exists():
            try:
                legacy = json.loads(LEGACY_JSON.read_text(encoding="utf-8"))
                for s in legacy.get("sla", []):
                    rows.append((s.get("任务类型", ""), int(s.get("标准工时(分钟)") or 30),
                                 int(s.get("缓冲(分钟)") or 10), s.get("说明", "")))
            except Exception:
                pass
        rows = [r for r in rows if r[0]] or list(DEFAULT_SLA)
        conn.executemany("INSERT INTO sla(task_type,minutes,buffer,note) VALUES(?,?,?,?)", rows)
        print(f"[migrate] SLA {len(rows)} 条就绪")
    if conn.execute("SELECT COUNT(*) c FROM shifts").fetchone()["c"] == 0:
        conn.executemany("INSERT INTO shifts(name,start,end,sort) VALUES(?,?,?,?)", DEFAULT_SHIFTS)
        print(f"[migrate] 班次 {len(DEFAULT_SHIFTS)} 条就绪")
    # 管理员引导码
    if not conn.execute("SELECT v FROM settings WHERE k='bootstrap_code'").fetchone():
        code = f"{secrets.randbelow(900000)+100000}"
        conn.execute("INSERT INTO settings(k,v) VALUES('bootstrap_code',?)", (code,))
        conn.execute("INSERT OR REPLACE INTO settings(k,v) VALUES('bootstrap_used','0')")
    if TEST_MODE:
        if conn.execute("SELECT COUNT(*) c FROM teams").fetchone()["c"] == 0:
            conn.execute(
                "INSERT INTO teams(name,room,rehearsal,onair) VALUES('测试团队','101号直播间','','')"
            )
        for profile in TEST_PROFILES.values():
            conn.execute(
                """INSERT OR IGNORE INTO users(
                       open_id,name,role,status,grp,lead,created_at,last_login
                   ) VALUES(?,?,?,?,?,?,?,?)""",
                (profile["open_id"], profile["name"], profile["role"], profile["status"],
                 profile.get("grp", ""), profile.get("lead", 0), now_iso(), now_iso()),
            )
        conn.execute("UPDATE settings SET v='1' WHERE k='bootstrap_used'")
    business.migrate(conn)
    conn.execute(
        """UPDATE teams SET lighting_owner_id=''
           WHERE lighting_owner_id!='' AND NOT EXISTS(
             SELECT 1 FROM users u WHERE u.open_id=teams.lighting_owner_id
             AND (u.role='staff' OR (u.role='admin' AND u.dispatch_enabled=1 AND u.read_only=0)) AND u.grp='灯光组' AND COALESCE(u.intern,0)=0
             AND COALESCE(u.approved,0)=1 AND COALESCE(u.blocked,0)=0
           )"""
    )
    # 账号角色决定唯一的数据作用域，清理旧版本留下的跨角色字段。
    conn.execute(
        """UPDATE users
           SET team_id=NULL,read_only=0
           WHERE role='staff'"""
    )
    conn.execute(
        """UPDATE users
           SET grp='',lead=0,intern=0,read_only=0,status='off',task=''
           WHERE role='team'"""
    )
    conn.execute(
        """UPDATE users
           SET team_id=NULL,grp='',lead=0,intern=0,status='off',task=''
           WHERE role='admin' AND (dispatch_enabled=0 OR read_only=1)"""
    )
    conn.execute(
        """UPDATE users
           SET approved=0
           WHERE role='team' AND approved=1 AND blocked=0 AND team_id IS NULL"""
    )
    conn.execute(
        """UPDATE notification_outbox
           SET status='retry',available_at=?,claimed_at='',
               last_error=CASE WHEN last_error='' THEN '服务重启后恢复未完成发送' ELSE last_error END
           WHERE status='sending'""",
        (now_iso(),),
    )
    if TEST_MODE:
        conn.execute(
            "UPDATE users SET approved=1 WHERE open_id LIKE 'test:%'"
        )
        conn.execute(
            "UPDATE users SET team_id=(SELECT id FROM teams ORDER BY id LIMIT 1) WHERE open_id='test:team'"
        )
    legacy_slots = conn.execute(
        """SELECT * FROM orders WHERE booked=1 AND status='pending'
           AND COALESCE(duration_assignee_id,'')!='' AND COALESCE(booking_hold_id,'')='' AND scheduled_end>?
           ORDER BY created_at,id""", (business.now_iso(),)
    ).fetchall()
    for order in legacy_slots:
        worker = next((w for w in business.eligible_workers(conn, order)
                       if w["open_id"] == order["duration_assignee_id"]), None)
        if worker:
            conn.execute("UPDATE orders SET booking_hold_id=? WHERE id=?", (worker["open_id"], order["id"]))
    business.reconcile_booking_holds(conn)
    conn.commit()
    conn.close()


def setting(k, default=""):
    conn = db()
    row = conn.execute("SELECT v FROM settings WHERE k=?", (k,)).fetchone()
    conn.close()
    return row["v"] if row else default


def now_iso():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


BIZ_DAY_CUTOFF_H = 5  # 排班日分界:凌晨5点前仍算前一天的排班日(排班跨夜约定,与前端一致)


def biz_now():
    """排班日视角的「现在」:整体回拨5小时,凌晨0-5点归属前一天。"""
    return datetime.now() - timedelta(hours=BIZ_DAY_CUTOFF_H)


def today():
    """排班日「今天」:凌晨5点前返回前一天日期,保证跨夜排班不错位。"""
    return biz_now().strftime("%Y-%m-%d")


SERVICE = service.DispatchService(db, setting, today, BASE_URL)


def parse_ts(s):
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def used_minutes(started, done):
    """实际用时(分钟):开始→完成。缺时间戳或负值返回 None(不计入统计)。"""
    a, b = parse_ts(started), parse_ts(done)
    if not a or not b:
        return None
    d = (b - a).total_seconds() / 60.0
    return round(d, 1) if d >= 0 else None


def insert_audit(conn, user, action, detail=""):
    conn.execute(
        "INSERT INTO audit(ts,open_id,name,action,detail) VALUES(?,?,?,?,?)",
        (
            now_iso(),
            user["open_id"] if user else "",
            user["name"] if user else "系统",
            action,
            str(detail or "")[:500],
        ),
    )


def audit_log(user, action, detail=""):
    try:
        conn = db()
        insert_audit(conn, user, action, detail)
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[audit] 写入失败: {e}")


def minus(hhmm, mins):
    try:
        h, m = map(int, str(hhmm).split(":"))
    except Exception:
        return ""
    t = (h * 60 + m - mins) % 1440
    return f"{t // 60:02d}:{t % 60:02d}"


def first_schedule_time(value):
    candidate = str(value or "").split("/", 1)[0].strip()
    try:
        hour, minute = map(int, candidate.split(":"))
    except (TypeError, ValueError):
        return ""
    if not 0 <= hour <= 23 or not 0 <= minute <= 59:
        return ""
    return f"{hour:02d}:{minute:02d}"


def valid_future_date(value):
    """校验预约日期 YYYY-MM-DD,不能早于排班日「今天」(凌晨仍可约昨晚排班日的时段);返回规范化字符串或 None。"""
    try:
        d = datetime.strptime(str(value or "").strip(), "%Y-%m-%d").date()
    except (TypeError, ValueError):
        return None
    if d.strftime("%Y-%m-%d") < today():
        return None
    return d.strftime("%Y-%m-%d")


def hm_to_min(value):
    try:
        h, m = map(int, str(value or "").strip().split(":"))
    except (TypeError, ValueError):
        return None
    return h * 60 + m if 0 <= h <= 23 and 0 <= m <= 59 else None


def shift_covers(conn, shift_name, arrive):
    """该班次是否覆盖 arrive(HH:MM)时刻。班次未设或时间无效→True(不拦)。晚班可跨夜。"""
    t = hm_to_min(arrive)
    if t is None:
        return True
    row = conn.execute("SELECT start,end FROM shifts WHERE name=?", (shift_name or "",)).fetchone()
    if not row:
        return True
    a, b = hm_to_min(row["start"]), hm_to_min(row["end"])
    if a is None or b is None:
        return True
    return a <= t < b if b > a else (t >= a or t < b)


def assign_block(conn, u, order_date, arrive):
    """成员 u 能否被指派到 (order_date, arrive) 的工单;返回拦截原因字符串,可派则 None。
    规则:下单方不参与;实习不可派;当天请假不可派;到岗时刻不在其班次(下班)不可派。"""
    if u["role"] == "team":
        return "对方是下单方,不参与派工"
    if u["intern"]:
        return f"{dn(u)} 是实习成员,不可派单"
    lv = u["leave_until"] or ""
    if lv and order_date and lv >= order_date:
        return f"{dn(u)} 当天请假,不可派单"
    if not shift_covers(conn, u["shift"], arrive):
        return f"{dn(u)} 在 {arrive} 不在班(下班),不可派单"
    return None


def pick_auto_assignee(conn, grp, order_date, arrive, preferred_id=""):
    """自动派单:本职负责人可派时优先，否则在本组可派人员中公平轮转。"""
    cands = conn.execute(
        "SELECT * FROM users WHERE grp=? AND role!='team' AND status='free' "
        "AND COALESCE(intern,0)=0", (grp,)).fetchall()
    best, best_load = None, None
    for u in cands:
        if assign_block(conn, u, order_date, arrive):
            continue
        if preferred_id and u["open_id"] == preferred_id:
            return u
        load = conn.execute("SELECT COUNT(*) c FROM orders WHERE assignee_id=? AND date=?",
                            (u["open_id"], order_date)).fetchone()["c"]
        if best is None or load < best_load:
            best, best_load = u, load
    return best


def record_id(value):
    try:
        result = int(value)
    except (TypeError, ValueError):
        return None
    return result if result > 0 else None


# ───────────────────────── 飞书 API ─────────────────────────
def feishu_api(method, path, token=None, body=None, query=None, base=FEISHU, retries=2):
    url = base + path
    if query:
        url += "?" + urllib.parse.urlencode(query)
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
    last = None
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            try:
                return json.loads(e.read().decode("utf-8"))
            except Exception:
                last = e
        except Exception as e:
            last = e
        if attempt < retries:
            time.sleep(1.0 * (attempt + 1))
    raise RuntimeError(f"飞书请求失败 {path}: {last}")


_tenant = {"v": None, "exp": 0}


def tenant_token():
    """「灯光派工」应用的 tenant_access_token(发通知用)。"""
    if _tenant["v"] and time.time() < _tenant["exp"]:
        return _tenant["v"]
    r = feishu_api("POST", "/auth/v3/tenant_access_token/internal/",
                   body={"app_id": APP_ID, "app_secret": APP_SECRET})
    if r.get("code") != 0:
        raise RuntimeError(f"tenant_token 失败: {r}")
    _tenant["v"] = r["tenant_access_token"]
    _tenant["exp"] = time.time() + r.get("expire", 7000) - 120
    return _tenant["v"]


def oauth_exchange(code):
    """用授权码换 user_access_token。"""
    r = feishu_api("POST", "/authen/v2/oauth/token", body={
        "grant_type": "authorization_code",
        "client_id": APP_ID, "client_secret": APP_SECRET,
        "code": code, "redirect_uri": BASE_URL + "/auth/callback",
    })
    tok = r.get("access_token") or (r.get("data") or {}).get("access_token")
    if not tok:
        raise RuntimeError(f"OAuth 换 token 失败: {r}")
    return tok


def fetch_user_info(user_token):
    r = feishu_api("GET", "/authen/v1/user_info", token=user_token)
    d = r.get("data") or {}
    if not d.get("open_id"):
        raise RuntimeError(f"user_info 失败: {r}")
    return {"open_id": d["open_id"], "union_id": d.get("union_id", ""),
            "name": d.get("name") or d.get("en_name") or "未命名",
            "avatar": d.get("avatar_url") or d.get("avatar_thumb") or ""}


# ───────────────────────── 微信小程序认证 ─────────────────────────
def account_approved(user):
    return bool(
        user
        and not user.get("blocked", 0)
        and (user.get("role") == "admin" or user.get("approved", 0))
    )


def wechat_code_exchange(code):
    """用小程序登录 code 换取 wx_openid；AppSecret 只在服务端使用。"""
    code = str(code or "").strip()
    if not code:
        raise ValueError("缺少微信登录凭证")
    if not WECHAT_CONFIGURED:
        raise RuntimeError("微信小程序登录尚未配置")
    query = urllib.parse.urlencode({
        "appid": WECHAT_APP_ID,
        "secret": WECHAT_APP_SECRET,
        "js_code": code,
        "grant_type": "authorization_code",
    })
    request = urllib.request.Request(
        f"{WECHAT_API}/sns/jscode2session?{query}",
        headers={"Accept": "application/json"},
        method="GET",
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            result = json.loads(response.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
        raise RuntimeError("微信登录服务暂时不可用") from error
    if result.get("errcode") or not result.get("openid"):
        raise ValueError("微信登录凭证已失效，请重试")
    return result["openid"]


def _wechat_digest(value):
    secret = WECHAT_APP_SECRET or "dispatch-wechat-test-secret"
    return hmac.new(secret.encode("utf-8"), value.encode("utf-8"), hashlib.sha256).hexdigest()


def _wechat_expiry(seconds):
    return (datetime.now() + timedelta(seconds=seconds)).strftime("%Y-%m-%d %H:%M:%S")


def _wechat_session(conn, user):
    stamp = now_iso()
    sid = secrets.token_urlsafe(32)
    conn.execute("DELETE FROM sessions WHERE expires_at<=?", (stamp,))
    conn.execute(
        "INSERT INTO sessions(sid,open_id,created_at,expires_at) VALUES(?,?,?,?)",
        (
            sid,
            user["open_id"],
            stamp,
            (datetime.now() + timedelta(days=SESSION_DAYS)).strftime("%Y-%m-%d %H:%M:%S"),
        ),
    )
    conn.execute("UPDATE users SET last_login=? WHERE open_id=?", (stamp, user["open_id"]))
    conn.execute(
        "UPDATE wechat_accounts SET last_login=? WHERE user_open_id=?",
        (stamp, user["open_id"]),
    )
    return {
        "session_token": sid,
        "user": {
            key: user.get(key)
            for key in ("open_id", "name", "avatar", "role", "grp", "lead", "team_id", "read_only")
        },
    }


def create_wechat_bind_code(user):
    if not (WECHAT_CONFIGURED or TEST_MODE):
        return 503, "微信小程序登录尚未配置"
    if not account_approved(user):
        return 403, "账号未获授权或已被停用"
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        existing = conn.execute(
            "SELECT 1 FROM wechat_accounts WHERE user_open_id=?", (user["open_id"],)
        ).fetchone()
        if existing:
            conn.rollback()
            return 409, "当前账号已经绑定微信小程序"
        code = f"{secrets.randbelow(100_000_000):08d}"
        expires_at = _wechat_expiry(WECHAT_BIND_CODE_SECONDS)
        conn.execute("DELETE FROM wechat_bind_codes WHERE user_open_id=?", (user["open_id"],))
        conn.execute(
            """INSERT INTO wechat_bind_codes(
                 code_hash,user_open_id,created_at,expires_at,used_at
               ) VALUES(?,?,?,?, '')""",
            (_wechat_digest(code), user["open_id"], now_iso(), expires_at),
        )
        insert_audit(conn, user, "生成微信绑定码", "绑定码 10 分钟内有效")
        conn.commit()
        return 200, {"code": code, "expires_at": expires_at}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def wechat_login(code):
    wx_openid = wechat_code_exchange(code)
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute(
            """SELECT u.* FROM wechat_accounts wa
               JOIN users u ON u.open_id=wa.user_open_id
               WHERE wa.wx_openid=?""",
            (wx_openid,),
        ).fetchone()
        if not row:
            conn.rollback()
            return 200, {"bound": False}
        user = dict(row)
        if not account_approved(user):
            conn.rollback()
            return 403, "账号未获授权或已被停用，请联系管理员"
        result = _wechat_session(conn, user)
        insert_audit(conn, user, "登录", "微信小程序")
        conn.commit()
        return 200, {"bound": True, **result}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def bind_wechat_account(code, bind_code):
    wx_openid = wechat_code_exchange(code)
    bind_code = str(bind_code or "").strip()
    if len(bind_code) != 8 or not bind_code.isdigit():
        return 400, "请输入现有账号生成的 8 位绑定码"
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        binding = conn.execute(
            """SELECT bc.*,u.* FROM wechat_bind_codes bc
               JOIN users u ON u.open_id=bc.user_open_id
               WHERE bc.code_hash=?""",
            (_wechat_digest(bind_code),),
        ).fetchone()
        if not binding:
            conn.rollback()
            return 403, "绑定码不正确"
        user = dict(binding)
        if binding["used_at"] or binding["expires_at"] <= now_iso():
            conn.rollback()
            return 410, "绑定码已失效，请在现有系统中重新生成"
        if not account_approved(user):
            conn.rollback()
            return 403, "账号未获授权或已被停用"
        linked_wechat = conn.execute(
            "SELECT user_open_id FROM wechat_accounts WHERE wx_openid=?", (wx_openid,)
        ).fetchone()
        linked_user = conn.execute(
            "SELECT wx_openid FROM wechat_accounts WHERE user_open_id=?", (user["open_id"],)
        ).fetchone()
        if linked_wechat and linked_wechat["user_open_id"] != user["open_id"]:
            conn.rollback()
            return 409, "此微信账号已绑定其他系统账号"
        if linked_user and linked_user["wx_openid"] != wx_openid:
            conn.rollback()
            return 409, "此系统账号已绑定其他微信账号"
        conn.execute(
            """INSERT OR IGNORE INTO wechat_accounts(wx_openid,user_open_id,bound_at,last_login)
               VALUES(?,?,?, '')""",
            (wx_openid, user["open_id"], now_iso()),
        )
        conn.execute(
            "UPDATE wechat_bind_codes SET used_at=? WHERE code_hash=? AND used_at=''",
            (now_iso(), binding["code_hash"]),
        )
        result = _wechat_session(conn, user)
        insert_audit(conn, user, "绑定微信小程序", "微信身份已与现有账号关联")
        conn.commit()
        return 200, {"bound": True, **result}
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def unbind_wechat_account(actor, user_open_id):
    target = str(user_open_id or actor["open_id"]).strip()
    if target != actor["open_id"] and (
        actor["role"] != "admin" or actor.get("read_only", 0)
    ):
        return 403, "只能解除自己的微信绑定"
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        user = conn.execute("SELECT * FROM users WHERE open_id=?", (target,)).fetchone()
        if not user:
            conn.rollback()
            return 404, "账号不存在"
        conn.execute("DELETE FROM wechat_accounts WHERE user_open_id=?", (target,))
        conn.execute("DELETE FROM wechat_bind_codes WHERE user_open_id=?", (target,))
        conn.execute("DELETE FROM sessions WHERE open_id=?", (target,))
        insert_audit(conn, actor, "解除微信绑定", f"账号 {user['name']}")
        conn.commit()
        return 200, None
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def user_dept_ids(open_id):
    """查用户所在部门(open_department_id 列表);需应用有通讯录读取权限,失败返回 None。"""
    try:
        r = feishu_api("GET", f"/contact/v3/users/{open_id}", token=tenant_token(),
                       query={"user_id_type": "open_id", "department_id_type": "open_department_id"})
        u = (r.get("data") or {}).get("user") or {}
        ids = u.get("department_ids") or []
        return ids if isinstance(ids, list) else []
    except Exception as e:
        print(f"[gate] 查部门失败: {e}")
        return None


def apply_login_gate(open_id, name):
    """登录准入。dept=登录时按部门自动校验(需通讯录权限+部门ID);
    manual=新账号需管理员人工放行；被禁用账号始终拒绝。
    返回 None=放行继续登录,返回字符串=拒绝登录并显示原因。"""
    mode = setting("gate_mode", "manual")
    conn = db()
    try:
        account = conn.execute(
            "SELECT COALESCE(blocked,0) blocked FROM users WHERE open_id=?", (open_id,)
        ).fetchone()
        if account and account["blocked"]:
            audit_log({"open_id": open_id, "name": name}, "登录被拒", "账号已被管理员禁用")
            return "此账号未获准使用团播派工系统。如有疑问，请联系管理员。"
        if mode == "dept":
            allow = {x.strip() for x in setting("allow_dept_ids", "").split(",") if x.strip()}
            depts = user_dept_ids(open_id) if allow else None
            if depts is not None and allow:
                if allow & set(depts):
                    conn.execute("UPDATE users SET approved=1 WHERE open_id=?", (open_id,))
                    conn.commit()
                    return None
                audit_log({"open_id": open_id, "name": name}, "登录被拒", "飞书账号不在允许的部门内")
                return "此系统仅限无忧传媒团播部门使用:你的飞书账号不在允许的部门内。如有疑问请联系管理员。"
            audit_log({"open_id": open_id, "name": name}, "待审核", "部门校验不可用(缺通讯录权限或未填部门ID),转人工审核")
            return None
        return None  # manual:保持 approved 现状,新账号由管理员在人员页放行
    finally:
        conn.close()


def notify(open_id, text, urgent=False):
    """飞书私信在后台线程发送,发送失败不回滚业务变更。
    urgent=True 且设置里开启「加急」时,对该消息发起飞书应用内加急(强提醒,需 im 加急权限审核通过)。"""
    if TEST_MODE or not FEISHU_CONFIGURED or not open_id:
        return
    do_urgent = urgent and setting("urgent_on", "0") == "1"

    def _send():
        try:
            r = feishu_api("POST", "/im/v1/messages", token=tenant_token(),
                           query={"receive_id_type": "open_id"},
                           body={"receive_id": open_id, "msg_type": "text",
                                 "content": json.dumps({"text": text}, ensure_ascii=False)})
            if do_urgent:
                mid = (r.get("data") or {}).get("message_id")
                if mid:
                    ur = feishu_api("PATCH", f"/im/v1/messages/{mid}/urgent_app",
                                    token=tenant_token(), query={"user_id_type": "open_id"},
                                    body={"user_id_list": [open_id]})
                    if ur.get("code") not in (0, None):
                        print(f"[urgent] 加急失败(可能权限未开通): {ur.get('msg')}")
        except Exception as e:
            print(f"[notify] 发送失败(不影响业务): {e}")

    threading.Thread(target=_send, daemon=True).start()


def notify_free_staff(text, grp, arrive="", urgent=False):
    """通知某组当前可抢单的成员:空闲 + 在班 + 非实习 + 未请假。"""
    conn = db()
    rows = conn.execute(
        "SELECT open_id,shift,leave_until FROM users "
        "WHERE grp=? AND role!='team' AND status='free' AND COALESCE(intern,0)=0", (grp,)
    ).fetchall()
    tdy = today()
    targets = []
    for r in rows:
        lv = r["leave_until"] or ""
        if lv and lv >= tdy:
            continue
        if not shift_covers(conn, r["shift"], arrive):
            continue
        targets.append(r["open_id"])
    conn.close()
    for oid in targets:
        notify(oid, text, urgent=urgent)


def reminder_conf():
    """日程提醒配置:(是否开启, 提前几分钟)。"""
    on = setting("reminder_on", "1") == "1"
    try:
        minutes = max(0, min(180, int(setting("reminder_minutes", "15") or 15)))
    except ValueError:
        minutes = 15
    return on, minutes


def _order_due_ms(date_str, arrive):
    """到岗时间 → 毫秒时间戳;排班日约定:凌晨(05:00前)时段属次日实际日历日。"""
    try:
        dt = datetime.strptime(f"{date_str} {arrive}", "%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return None
    if (arrive or "") < "05:00":
        dt += timedelta(days=1)
    return int(dt.timestamp()) * 1000


def create_task_reminder(order_id, assignee_open_id, summary, description, date_str, arrive):
    """给灯光师建一条带截止时间 + 提前提醒的飞书任务(后台线程,失败不影响业务)。"""
    on, minutes = reminder_conf()
    if TEST_MODE or not FEISHU_CONFIGURED or not assignee_open_id or not on:
        return
    due_ms = _order_due_ms(date_str, arrive)

    def _run():
        try:
            body = {"summary": summary, "description": description}
            if due_ms:
                body["due"] = {"timestamp": str(due_ms), "is_all_day": False}
                body["reminders"] = [{"relative_fire_minute": minutes}]
            r = feishu_api("POST", "/task/v2/tasks", token=tenant_token(),
                           query={"user_id_type": "open_id"}, body=body)
            guid = ((r.get("data") or {}).get("task") or {}).get("guid")
            if not guid:
                print(f"[task] 建任务失败: {r.get('msg')}")
                return
            feishu_api("POST", f"/task/v2/tasks/{guid}/add_members", token=tenant_token(),
                       query={"user_id_type": "open_id"},
                       body={"members": [{"id": assignee_open_id, "role": "assignee", "type": "user"}]})
            conn = db()
            conn.execute("UPDATE orders SET feishu_task_guid=? WHERE id=?", (guid, order_id))
            conn.commit()
            conn.close()
        except Exception as e:
            print(f"[task] 提醒创建失败(不影响业务): {e}")

    threading.Thread(target=_run, daemon=True).start()


def delete_task_reminder(guid):
    """完成/删单时移除对应的飞书任务提醒(后台线程)。"""
    if TEST_MODE or not FEISHU_CONFIGURED or not guid:
        return

    def _run():
        try:
            feishu_api("DELETE", f"/task/v2/tasks/{guid}", token=tenant_token())
        except Exception as e:
            print(f"[task] 删除任务失败: {e}")

    threading.Thread(target=_run, daemon=True).start()


def _persist_outbox_progress(row_id, progress, external_id=None):
    conn = db()
    if external_id is None:
        conn.execute(
            "UPDATE notification_outbox SET progress=? WHERE id=?",
            (progress, row_id),
        )
    else:
        conn.execute(
            "UPDATE notification_outbox SET progress=?,external_id=? WHERE id=?",
            (progress, external_id, row_id),
        )
    conn.commit()
    conn.close()


def _send_message_now(row, payload):
    progress = row["progress"] or ""
    message_id = row["external_id"] or ""
    if progress not in ("message_sent", "urgent_sent"):
        result = feishu_api(
            "POST", "/im/v1/messages", token=tenant_token(),
            query={"receive_id_type": "open_id"},
            body={
                "receive_id": row["recipient_id"],
                "msg_type": "text",
                "content": json.dumps({"text": payload.get("text") or ""}, ensure_ascii=False),
                "uuid": row["dedupe_key"][:50],
            },
        )
        if result.get("code") not in (0, None):
            raise RuntimeError(result.get("msg") or "飞书消息发送失败")
        message_id = (result.get("data") or {}).get("message_id") or ""
        if not message_id:
            raise RuntimeError("飞书消息发送成功但未返回消息编号")
        _persist_outbox_progress(row["id"], "message_sent", message_id)
        progress = "message_sent"
    if payload.get("urgent") and setting("urgent_on", "0") == "1" and progress != "urgent_sent":
        urgent_result = feishu_api(
            "PATCH", f"/im/v1/messages/{message_id}/urgent_app", token=tenant_token(),
            query={"user_id_type": "open_id"}, body={"user_id_list": [row["recipient_id"]]},
        )
        if urgent_result.get("code") not in (0, None):
            raise RuntimeError(urgent_result.get("msg") or "飞书加急失败")
        _persist_outbox_progress(row["id"], "urgent_sent", message_id)


def _create_task_now(row, payload):
    recipient_id = row["recipient_id"]
    order_id = record_id(payload.get("order_id"))
    if not order_id:
        return
    conn = db()
    order = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    conn.close()
    guid = row["external_id"] or ""
    if not order or order["assignee_id"] != recipient_id or order["status"] not in ("assigned", "in_progress", "completion_review"):
        if guid:
            result = feishu_api("DELETE", f"/task/v2/tasks/{guid}", token=tenant_token())
            if result.get("code") not in (0, None):
                raise RuntimeError(result.get("msg") or "飞书失效任务清理失败")
            _persist_outbox_progress(row["id"], "task_cleaned", guid)
        return
    progress = row["progress"] or ""
    if not guid:
        body = _task_fields(order)
        if "due" in body:
            _, minutes = reminder_conf()
            body["reminders"] = [{"relative_fire_minute": minutes}]
        result = feishu_api(
            "POST", "/task/v2/tasks", token=tenant_token(),
            query={"user_id_type": "open_id"}, body=body,
        )
        guid = ((result.get("data") or {}).get("task") or {}).get("guid")
        if not guid:
            raise RuntimeError(result.get("msg") or "飞书任务创建失败")
        _persist_outbox_progress(row["id"], "task_created", guid)
        progress = "task_created"
    if progress != "member_added":
        member_result = feishu_api(
            "POST", f"/task/v2/tasks/{guid}/add_members", token=tenant_token(),
            query={"user_id_type": "open_id"},
            body={"members": [{"id": recipient_id, "role": "assignee", "type": "user"}]},
        )
        if member_result.get("code") not in (0, None):
            raise RuntimeError(member_result.get("msg") or "飞书任务负责人设置失败")
        _persist_outbox_progress(row["id"], "member_added", guid)
    conn = db()
    changed = conn.execute(
        """UPDATE orders SET feishu_task_guid=?
           WHERE id=? AND assignee_id=? AND status IN ('assigned','in_progress','completion_review')""",
        (guid, order_id, recipient_id),
    ).rowcount
    conn.commit()
    conn.close()
    if changed != 1:
        result = feishu_api("DELETE", f"/task/v2/tasks/{guid}", token=tenant_token())
        if result.get("code") not in (0, None):
            raise RuntimeError(result.get("msg") or "飞书失效任务清理失败")
        _persist_outbox_progress(row["id"], "task_cleaned", guid)


def _update_task_now(row, payload):
    conn = db()
    try:
        order = conn.execute("SELECT * FROM orders WHERE id=?", (payload["order_id"],)).fetchone()
    finally:
        conn.close()
    if not order or not order["feishu_task_guid"] or order["assignee_id"] != row["recipient_id"]:
        return
    if order["status"] not in ("assigned", "in_progress", "completion_review"):
        return
    task = _task_fields(order)
    result = feishu_api("PATCH", f"/task/v2/tasks/{order['feishu_task_guid']}", token=tenant_token(),
                        body={"task": task, "update_fields": list(task)})
    if result.get("code") not in (0, None):
        raise RuntimeError(result.get("msg") or "飞书到岗提醒更新失败")


def _task_fields(order):
    start, _ = business.order_bounds(order)
    fields = {
        "summary": f"{order['grp']}派工 · {order['team']} · {order['task_type']}",
        "description": f"{order['room']} · 到岗 {order['scheduled_start'] or order['arrive']}",
    }
    if start:
        due_ms = int(start.replace(tzinfo=CHINA_TIMEZONE).timestamp() * 1000)
        fields["due"] = {"timestamp": str(due_ms), "is_all_day": False}
    return fields


def _delete_task_now(row, payload):
    if row["progress"] == "task_deleted":
        return
    guid = (payload.get("guid") or "").strip()
    if guid:
        result = feishu_api("DELETE", f"/task/v2/tasks/{guid}", token=tenant_token())
        if result.get("code") not in (0, None):
            raise RuntimeError(result.get("msg") or "飞书任务删除失败")
        _persist_outbox_progress(row["id"], "task_deleted", guid)


CHINA_TIMEZONE = timezone(timedelta(hours=8))
CALENDAR_STATUS_LABEL = {
    "pending": "待派",
    "assigned": "已安排",
    "in_progress": "进行中",
    "completion_review": "结束核实",
    "completed": "已完成",
}


def _calendar_bounds(order):
    start = business.parse_dt(order["scheduled_start"])
    end = business.parse_dt(order["scheduled_end"])
    if not start or not end or end <= start:
        start, end = business.schedule_bounds(order["date"], order["arrive"], order["minutes"] or 30)
    if not start or not end:
        raise RuntimeError("工单时间无效，无法同步飞书日历")
    return start.replace(tzinfo=CHINA_TIMEZONE), end.replace(tzinfo=CHINA_TIMEZONE)


def _calendar_room(order):
    room = str(order["room"] or order["team"] or "未指定直播间").strip()
    return room if room.endswith(("间", "房", "室")) else f"{room}间"


def _calendar_event_body(order):
    start, end = _calendar_bounds(order)
    status = (
        ("点名预约待审核" if dict(order).get("named_request") else "超长待审核")
        if order["duration_review"] == "pending"
        else CALENDAR_STATUS_LABEL.get(order["status"], order["status"] or "待派")
    )
    room = _calendar_room(order)
    assignee = order["assignee_name"] or "待派工"
    description = "\n".join(
        [
            f"工单 #{order['id']}",
            f"工作组：{order['grp']}",
            f"直播团队：{order['team']} · {room}",
            f"负责人：{assignee}",
            f"任务：{order['task_type']}",
            f"预计时长：{order['minutes']}分钟",
            f"状态：{status}",
            f"下单人：{order['creator_name'] or '未记录'}",
            f"备注：{order['note'] or '无'}",
            f"管理入口：{BASE_URL}/?page=dispatch",
        ]
    )
    return {
        "summary": f"【{order['grp']} · {status}】{room} · {order['task_type']}",
        "description": description,
        "start_time": {"timestamp": str(int(start.timestamp())), "timezone": "Asia/Shanghai"},
        "end_time": {"timestamp": str(int(end.timestamp())), "timezone": "Asia/Shanghai"},
        "visibility": "public",
        "free_busy_status": "busy",
        "need_notification": False,
    }


def _ensure_dispatch_calendar():
    calendar_id = setting("feishu_calendar_id", "").strip()
    if calendar_id:
        return calendar_id
    calendar_name = setting("feishu_calendar_name", "团播派工排期").strip() or "团播派工排期"
    result = feishu_api(
        "POST",
        "/calendar/v4/calendars",
        token=tenant_token(),
        body={
            "summary": calendar_name,
            "description": "团播派工系统的统一任务日历。任务请在派工系统内修改。",
            "permissions": "public",
        },
    )
    if result.get("code") not in (0, None):
        raise RuntimeError(result.get("msg") or "飞书共享日历创建失败")
    calendar_id = ((result.get("data") or {}).get("calendar") or {}).get("calendar_id") or ""
    if not calendar_id:
        raise RuntimeError("飞书共享日历创建成功但未返回日历编号")
    conn = db()
    conn.execute("INSERT OR REPLACE INTO settings(k,v) VALUES('feishu_calendar_id',?)", (calendar_id,))
    conn.commit()
    conn.close()
    return calendar_id


def _sync_calendar_now(row, payload):
    order_id = record_id(payload.get("order_id"))
    if not order_id:
        return
    conn = db()
    order = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
    conn.close()
    if not order:
        return
    calendar_id = order["feishu_calendar_id"] or setting("feishu_calendar_id", "").strip()
    event_id = order["feishu_event_id"] or ""
    if order["status"] in ("cancelled", "abnormal"):
        if calendar_id and event_id:
            result = feishu_api(
                "DELETE",
                f"/calendar/v4/calendars/{urllib.parse.quote(calendar_id, safe='')}/events/{urllib.parse.quote(event_id, safe='')}",
                token=tenant_token(),
                query={"need_notification": "false"},
            )
            if result.get("code") not in (0, None) and "not found" not in str(result.get("msg") or "").lower():
                raise RuntimeError(result.get("msg") or "飞书日历事件删除失败")
        conn = db()
        conn.execute(
            "UPDATE orders SET feishu_calendar_id='',feishu_event_id='',calendar_synced_version=? WHERE id=?",
            (order["version"], order_id),
        )
        conn.commit()
        conn.close()
        return

    calendar_id = calendar_id or _ensure_dispatch_calendar()
    body = _calendar_event_body(order)
    if event_id:
        result = feishu_api(
            "PATCH",
            f"/calendar/v4/calendars/{urllib.parse.quote(calendar_id, safe='')}/events/{urllib.parse.quote(event_id, safe='')}",
            token=tenant_token(),
            query={"need_notification": "false"},
            body=body,
        )
        if result.get("code") not in (0, None):
            raise RuntimeError(result.get("msg") or "飞书日历事件更新失败")
    else:
        result = feishu_api(
            "POST",
            f"/calendar/v4/calendars/{urllib.parse.quote(calendar_id, safe='')}/events",
            token=tenant_token(),
            query={"idempotency_key": f"dispatch-calendar-order-{order_id:010d}-version-{order['version']:010d}"},
            body=body,
        )
        if result.get("code") not in (0, None):
            raise RuntimeError(result.get("msg") or "飞书日历事件创建失败")
        event_id = ((result.get("data") or {}).get("event") or {}).get("event_id") or ""
        if not event_id:
            raise RuntimeError("飞书日历事件创建成功但未返回事件编号")
    conn = db()
    conn.execute(
        """UPDATE orders
           SET feishu_calendar_id=?,feishu_event_id=?,calendar_synced_version=?
           WHERE id=?""",
        (calendar_id, event_id, order["version"], order_id),
    )
    conn.commit()
    conn.close()


def process_outbox_once(limit=20):
    conn = db()
    conn.execute("BEGIN IMMEDIATE")
    stale_at = business.format_dt(datetime.now() - timedelta(minutes=10))
    conn.execute(
        """UPDATE notification_outbox
           SET status='retry',available_at=?,claimed_at='',
               last_error=CASE WHEN last_error='' THEN '发送超时后自动恢复' ELSE last_error END
           WHERE status='sending' AND (claimed_at='' OR claimed_at<=?)""",
        (now_iso(), stale_at),
    )
    rows = conn.execute(
        """SELECT * FROM notification_outbox
           WHERE status IN ('pending','retry') AND available_at<=?
           ORDER BY id LIMIT ?""",
        (now_iso(), limit),
    ).fetchall()
    for row in rows:
        conn.execute(
            "UPDATE notification_outbox SET status='sending',claimed_at=? WHERE id=?",
            (now_iso(), row["id"]),
        )
    conn.commit()
    conn.close()
    for row in rows:
        error = ""
        try:
            payload = json.loads(row["payload"])
            if not TEST_MODE and FEISHU_CONFIGURED:
                if row["kind"] == "message":
                    _send_message_now(row, payload)
                elif row["kind"] == "task_create":
                    if setting("reminder_on", "1") == "1":
                        _create_task_now(row, payload)
                elif row["kind"] == "task_update":
                    _update_task_now(row, payload)
                elif row["kind"] == "task_delete":
                    _delete_task_now(row, payload)
                elif row["kind"] == "calendar_sync":
                    _sync_calendar_now(row, payload)
        except Exception as exc:
            error = str(exc)[:500]
        conn = db()
        if not error:
            conn.execute(
                "UPDATE notification_outbox SET status='sent',sent_at=?,claimed_at='',last_error='' WHERE id=?",
                (now_iso(), row["id"]),
            )
        else:
            attempts = int(row["attempts"] or 0) + 1
            if attempts >= 5:
                conn.execute(
                    "UPDATE notification_outbox SET status='failed',attempts=?,claimed_at='',last_error=? WHERE id=?",
                    (attempts, error, row["id"]),
                )
            else:
                available = datetime.now() + timedelta(minutes=2 ** attempts)
                conn.execute(
                    """UPDATE notification_outbox SET status='retry',attempts=?,available_at=?,claimed_at='',last_error=?
                       WHERE id=?""",
                    (attempts, business.format_dt(available), error, row["id"]),
                )
        conn.commit()
        conn.close()


_LAST_BACKUP_DAY = ""


def _sync_backup_media(target_root):
    media_backup = target_root / "media"
    media_backup.mkdir(parents=True, exist_ok=True)
    if not MEDIA_DIR.exists():
        return
    for source_path in MEDIA_DIR.iterdir():
        if not source_path.is_file():
            continue
        target_path = media_backup / source_path.name
        if not target_path.exists() or target_path.stat().st_size != source_path.stat().st_size:
            shutil.copy2(source_path, target_path)


def backup_database(force=False):
    global _LAST_BACKUP_DAY
    if TEST_MODE:
        return None
    day = datetime.now().strftime("%Y-%m-%d")
    if not force and _LAST_BACKUP_DAY == day:
        return None
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    target = BACKUP_DIR / f"dispatch-{datetime.now():%Y%m%d-%H%M%S}.db"
    source = db()
    destination = sqlite3.connect(target)
    try:
        source.backup(destination)
    finally:
        destination.close()
        source.close()
    backups = sorted(BACKUP_DIR.glob("dispatch-*.db"), key=lambda path: path.stat().st_mtime)
    for old_backup in backups[:-30]:
        old_backup.unlink(missing_ok=True)
    _sync_backup_media(BACKUP_DIR)
    if BACKUP_MIRROR_DIR:
        BACKUP_MIRROR_DIR.mkdir(parents=True, exist_ok=True)
        shutil.copy2(target, BACKUP_MIRROR_DIR / target.name)
        _sync_backup_media(BACKUP_MIRROR_DIR)
        mirror_backups = sorted(
            BACKUP_MIRROR_DIR.glob("dispatch-*.db"), key=lambda path: path.stat().st_mtime
        )
        for old_backup in mirror_backups[:-30]:
            old_backup.unlink(missing_ok=True)
    _LAST_BACKUP_DAY = day
    return target


def run_scheduled_jobs():
    conn = db()
    conn.execute("BEGIN IMMEDIATE")
    now = datetime.now()
    stamp = business.format_dt(now)
    try:
        grace = max(0, min(120, int(setting("book_grace_min", "15") or 15)))
        if grace:
            cutoff = business.format_dt(now - timedelta(minutes=grace))
            stale = conn.execute(
                """SELECT * FROM orders WHERE booked=1 AND status IN ('pending','assigned')
                   AND scheduled_start!='' AND scheduled_start<?
                   AND NOT EXISTS (
                     SELECT 1 FROM transfers t WHERE t.order_id=orders.id AND
                     (t.status IN ('awaiting_lead','open') OR (t.status='expired'
                     AND t.requester_id=orders.assignee_id AND t.created_at>=orders.accepted_at)
                     OR (t.status='accepted' AND t.accepted_by=orders.assignee_id
                     AND t.accepted_at=orders.accepted_at AND t.accepted_at>=?))
                   )
                   AND NOT EXISTS (
                     SELECT 1 FROM time_reviews
                     WHERE time_reviews.order_id=orders.id AND time_reviews.status='pending'
                   )""",
                (cutoff, cutoff),
            ).fetchall()
            for order in stale:
                conn.execute(
                    """UPDATE orders SET status='cancelled',cancelled_at=?,cancelled_by='system',
                       cancel_reason='到点未开始自动释放',version=version+1 WHERE id=?""",
                    (stamp, order["id"]),
                )
                business.add_event(
                    conn, order["id"], "预约自动释放", None, order["status"], "cancelled",
                    f"到岗后 {grace} 分钟仍未开始",
                )
                business.close_active_transfers(conn, order["id"])
                if order["feishu_task_guid"]:
                    business.queue_task_operation(
                        conn, "task_delete", "",
                        {"guid": order["feishu_task_guid"], "order_id": order["id"]},
                        f"order:{order['id']}:task-delete:stale",
                    )
                for recipient in {order["creator_id"], order["assignee_id"]} - {"", None}:
                    business.queue_notification(
                        conn, recipient,
                        f"预约已自动释放：#{order['id']} {order['team']} · {order['task_type']}",
                        f"order:{order['id']}:stale:{recipient}",
                    )

        remind = max(0, min(1440, int(setting("overrun_remind_min", "30") or 30)))
        running = conn.execute(
            "SELECT * FROM orders WHERE status='in_progress' AND started_at!=''"
        ).fetchall()
        for order in running:
            started = business.parse_dt(order["started_at"])
            if not started:
                continue
            overdue = (now - started).total_seconds() / 60 - int(order["minutes"] or 30)
            if remind and overdue >= remind and not order["overrun_notified"]:
                conn.execute("UPDATE orders SET overrun_notified=1 WHERE id=?", (order["id"],))
                business.queue_notification(
                    conn, order["assignee_id"],
                    f"跟播已超过计划时间：#{order['id']} {order['team']} · {order['task_type']}；比赛未结束请继续，结束后按实际时间操作",
                    f"order:{order['id']}:overrun-reminder",
                )

        active_transfers = conn.execute(
            """SELECT transfers.*,orders.status order_status,orders.team,orders.task_type,orders.grp,
                      orders.scheduled_start
               FROM transfers JOIN orders ON orders.id=transfers.order_id
               WHERE transfers.status IN ('awaiting_lead','open')"""
        ).fetchall()
        expired_transfers = []
        for transfer in active_transfers:
            created_at = business.parse_dt(transfer["created_at"])
            scheduled_start = business.parse_dt(transfer["scheduled_start"])
            if not created_at:
                expired_transfers.append(transfer)
                continue
            urgent_transfer = (
                transfer["order_status"] == "in_progress"
                or bool(scheduled_start and scheduled_start - created_at <= timedelta(hours=2))
            )
            deadline = created_at + timedelta(minutes=10 if urgent_transfer else 30)
            if now >= deadline:
                expired_transfers.append(transfer)
        for transfer in expired_transfers:
            conn.execute(
                "UPDATE transfers SET status='expired',resolved_at=? WHERE id=?",
                (stamp, transfer["id"]),
            )
            business.add_event(
                conn, transfer["order_id"], "转包超时", None,
                transfer["order_status"], transfer["order_status"], f"转包 #{transfer['id']} 未及时处理",
            )
            business.queue_notification(
                conn, transfer["requester_id"],
                f"转包申请已超时：#{transfer['order_id']} {transfer['team']} · {transfer['task_type']}",
                f"transfer:{transfer['id']}:expired:requester", urgent=True,
            )
            leads = conn.execute(
                "SELECT open_id FROM users WHERE role='admin' OR (role='staff' AND lead=1 AND grp=?)",
                (transfer["grp"],),
            ).fetchall()
            for lead in leads:
                if lead["open_id"] in (transfer["requester_id"], transfer["target_id"]):
                    continue
                business.queue_notification(
                    conn, lead["open_id"],
                    f"转包超时需人工处理：#{transfer['order_id']} {transfer['team']} · {transfer['task_type']}",
                    f"transfer:{transfer['id']}:expired:{lead['open_id']}", urgent=True,
                )

        business.reconcile_booking_holds(conn)
        old_uploads = conn.execute(
            """SELECT id,path FROM uploads
               WHERE (status='pending' AND created_at<?)
                  OR (status='uploading' AND created_at<?)""",
            (
                business.format_dt(now - timedelta(hours=24)),
                business.format_dt(now - timedelta(hours=1)),
            ),
        ).fetchall()
        conn.executemany("UPDATE uploads SET status='expired' WHERE id=?", [(row["id"],) for row in old_uploads])
        conn.execute("DELETE FROM sessions WHERE expires_at<=?", (stamp,))
        conn.execute("DELETE FROM wechat_bind_codes WHERE used_at!='' OR expires_at<=?", (stamp,))
        conn.execute(
            "DELETE FROM notification_outbox WHERE status='sent' AND sent_at<?",
            (business.format_dt(now - timedelta(days=30)),),
        )
        conn.execute(
            "DELETE FROM notification_outbox WHERE status='failed' AND created_at<?",
            (business.format_dt(now - timedelta(days=90)),),
        )
        conn.execute(
            "DELETE FROM uploads WHERE status='expired' AND created_at<?",
            (business.format_dt(now - timedelta(days=30)),),
        )
        conn.execute(
            "INSERT OR REPLACE INTO system_health(key,value,updated_at) VALUES('scheduler','ok',?)", (stamp,)
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()
    for upload in old_uploads:
        path = MEDIA_DIR / os.path.basename(upload["path"])
        if path.is_file():
            path.unlink()
    backup_database()


def background_loop(stop_event):
    next_jobs = 0.0
    while not stop_event.wait(2):
        try:
            process_outbox_once()
            if time.monotonic() >= next_jobs:
                run_scheduled_jobs()
                next_jobs = time.monotonic() + 30
        except Exception:
            logging.exception("后台任务执行失败")


# ───────────────────────── 会话 ─────────────────────────
def new_session(open_id):
    sid = secrets.token_urlsafe(32)
    conn = db()
    conn.execute("DELETE FROM sessions WHERE expires_at<=?", (now_iso(),))
    conn.execute("INSERT INTO sessions(sid,open_id,created_at,expires_at) VALUES(?,?,?,?)",
                 (sid, open_id, now_iso(),
                  (datetime.now() + timedelta(days=SESSION_DAYS)).strftime("%Y-%m-%d %H:%M:%S")))
    conn.commit()
    conn.close()
    return sid


def session_user(sid):
    if not sid:
        return None
    conn = db()
    row = conn.execute("""SELECT u.* FROM sessions s JOIN users u ON u.open_id=s.open_id
                          WHERE s.sid=? AND s.expires_at>?""", (sid, now_iso())).fetchone()
    conn.close()
    return dict(row) if row else None


def drop_session(sid):
    conn = db()
    conn.execute("DELETE FROM sessions WHERE sid=?", (sid,))
    conn.commit()
    conn.close()


def upsert_user(info):
    conn = db()
    ex = conn.execute("SELECT open_id FROM users WHERE open_id=?", (info["open_id"],)).fetchone()
    if ex:
        conn.execute("UPDATE users SET name=?,avatar=?,union_id=?,last_login=? WHERE open_id=?",
                     (info["name"], info["avatar"], info.get("union_id", ""), now_iso(), info["open_id"]))
    else:
        conn.execute("""INSERT INTO users(open_id,union_id,name,avatar,role,created_at,last_login)
                        VALUES(?,?,?,?,'team',?,?)""",
                     (info["open_id"], info.get("union_id", ""), info["name"], info["avatar"],
                      now_iso(), now_iso()))
    conn.commit()
    conn.close()


# ───────────────────────── 业务 ─────────────────────────
def user_scope(user):
    """返回工作人员的数据组范围；管理员和团队使用独立范围规则。"""
    if user["role"] in ("admin", "team"):
        return None
    return (user.get("grp") or "") or "__none__"


def dn(u):
    """显示名:管理员设置的别名优先,否则飞书名。u 为 dict 或 sqlite Row。"""
    try:
        a = (u["alias"] or "").strip()
    except (KeyError, IndexError, TypeError):
        a = ""
    return a or u["name"]


def alias_map(conn):
    """open_id → 显示名 映射,用于把工单里的历史名字按当前别名显示。"""
    return {r["open_id"]: ((r["alias"] or "").strip() or r["name"])
            for r in conn.execute("SELECT open_id,name,COALESCE(alias,'') alias FROM users")}


def schedule_assignments(conn, workers, from_date, to_date):
    """展开日期区间内每个人的实际班次，供桌面与移动端共用。"""
    assignments = []
    cursor = datetime.strptime(from_date, "%Y-%m-%d")
    end = datetime.strptime(to_date, "%Y-%m-%d")
    while cursor <= end:
        work_date = cursor.strftime("%Y-%m-%d")
        for worker in workers:
            shift = business.effective_shift(conn, worker, work_date)
            if not shift:
                shift = {
                    "worker_id": worker["open_id"],
                    "date": work_date,
                    "shift_id": None,
                    "name": "",
                    "start": "",
                    "end": "",
                    "source": "missing",
                    "is_off": 0,
                }
            item = dict(shift)
            item.update({
                "worker_name": dn(worker),
                "grp": worker["grp"] or "",
                "default_shift": worker["shift"] or "",
                "absence_type": business.absence_type_on(worker, work_date),
            })
            assignments.append(item)
        cursor += timedelta(days=1)
    return assignments


def api_state(user):
    conn = db()
    amap = alias_map(conn)
    settings = {row["k"]: row["v"] for row in conn.execute("SELECT k,v FROM settings")}
    approved = bool(not user.get("blocked", 0) and (user.get("approved", 0) or user["role"] == "admin"))
    me = {k: user.get(k) for k in (
        "open_id", "name", "avatar", "role", "shift", "status", "task", "grp", "lead", "team_id",
        "blocked", "read_only", "dispatch_enabled"
    )}
    me["fs_name"] = me["name"]
    me["name"] = amap.get(user["open_id"], me["name"])
    me["approved"] = 1 if approved else 0
    me["wechat_bound"] = 1 if conn.execute(
        "SELECT 1 FROM wechat_accounts WHERE user_open_id=?", (user["open_id"],)
    ).fetchone() else 0
    if not approved:
        conn.close()
        return {
            "me": me,
            "groups": [], "staff": [], "teams": [], "sla": [], "shifts": [], "orders": [],
            "test_mode": TEST_MODE, "server_version": SERVER_VERSION, "bootstrap_open": False,
            "wechat": {"configured": WECHAT_CONFIGURED or TEST_MODE, "bound": bool(me["wechat_bound"])},
            "rules": {"gate_mode": settings.get("gate_mode", "manual")},
        }

    all_groups = [dict(r) for r in conn.execute(
        "SELECT id,name,color,sort,COALESCE(auto,0) auto FROM groups ORDER BY sort,id"
    )]
    if user["role"] == "staff":
        groups = [group for group in all_groups if group["name"] == (user.get("grp") or "")]
    else:
        groups = all_groups

    staff_sql = (
        "SELECT open_id,name,COALESCE(alias,'') alias,avatar,role,grp,lead,intern,absence_type,absence_start,absence_end,"
        "shift,status,task,work_hours FROM users WHERE grp!='' AND role!='team' "
        "AND COALESCE(approved,0)=1 AND COALESCE(blocked,0)=0"
    )
    staff_args = []
    if user["role"] == "team":
        staff = []
    else:
        if user["role"] == "staff":
            staff_sql += " AND grp=?"
            staff_args.append(user.get("grp") or "__none__")
        staff = [dict(r) for r in conn.execute(staff_sql + " ORDER BY grp,shift,name", staff_args)]
    for s in staff:
        s["fs_name"] = s["name"]
        s["name"] = dn(s)
    today_assignments = schedule_assignments(conn, staff, today(), today()) if staff else []

    if user["role"] == "team":
        team_id = business.bound_team_id(user)
        teams = [dict(r) for r in conn.execute("SELECT * FROM teams WHERE id=?", (team_id,))] if team_id else []
        for team in teams:
            team.pop("lighting_owner_id", None)
    else:
        teams = [dict(r) for r in conn.execute("SELECT * FROM teams ORDER BY id")]
    if user["role"] == "staff":
        sla = [dict(r) for r in conn.execute("SELECT * FROM sla WHERE grp=? ORDER BY id", (user.get("grp") or "",))]
    else:
        sla = [dict(r) for r in conn.execute("SELECT * FROM sla ORDER BY grp,id")]
    shifts = [] if user["role"] == "team" else [dict(r) for r in conn.execute(
        "SELECT id,name,start,end FROM shifts ORDER BY sort,id"
    )]
    try:
        horizon_days = max(1, min(31, int(settings.get("book_horizon_days", "7"))))
    except ValueError:
        horizon_days = 7
    override_to = (
        datetime.strptime(today(), "%Y-%m-%d") + timedelta(days=horizon_days)
    ).strftime("%Y-%m-%d")
    if user["role"] == "team":
        shift_overrides = []
    else:
        override_sql = """SELECT so.worker_id,so.work_date,so.shift_id,so.is_off,
                                 s.name,s.start,s.end
                          FROM staff_shift_overrides so
                          JOIN users u ON u.open_id=so.worker_id
                          LEFT JOIN shifts s ON s.id=so.shift_id
                          WHERE so.work_date>=? AND so.work_date<=?"""
        previous_date = (datetime.fromisoformat(today()).date() - timedelta(days=1)).isoformat()
        override_args = [previous_date, override_to]
        if user["role"] == "staff":
            override_sql += " AND u.grp=?"
            override_args.append(user.get("grp") or "__none__")
        shift_overrides = [dict(r) for r in conn.execute(
            override_sql + " ORDER BY so.work_date,so.worker_id",
            override_args,
        )]

    order_where = (
        "(date=:date OR status IN ('pending','assigned','in_progress','completion_review') "
        "OR id IN (SELECT order_id FROM time_reviews WHERE status='pending'))"
    )
    order_args = {"date": today()}
    if user["role"] == "team":
        order_where += " AND team_id=:team"
        order_args["team"] = business.bound_team_id(user) or -1
    elif user["role"] != "admin":
        order_where += " AND grp=:grp"
        order_args["grp"] = user.get("grp") or "__none__"
        if not user.get("lead"):
            order_where += " AND " + business.STAFF_ORDER_VISIBILITY
            order_args["viewer"] = user["open_id"]
    orders = [dict(r) for r in conn.execute(
        f"SELECT * FROM orders WHERE {order_where} ORDER BY date,arrive,id", order_args
    )]
    for o in orders:
        o.pop("booking_hold_id", None)
        if o["named_request"] and o["duration_assignee_id"]:
            o["requested_name"] = amap.get(o["duration_assignee_id"], "")
        if o.get("assignee_id") and o["assignee_id"] in amap:
            o["assignee_name"] = amap[o["assignee_id"]]
        if o.get("creator_id") and o["creator_id"] in amap:
            o["creator_name"] = amap[o["creator_id"]]
    business.attach_transfer_state(conn, orders)
    business.attach_time_review_state(conn, orders)

    out = {"me": me, "groups": groups, "staff": staff, "today_assignments": today_assignments,
           "shift_overrides": shift_overrides, "teams": teams, "sla": sla,
           "shifts": shifts, "orders": orders, "test_mode": TEST_MODE,
           "server_version": SERVER_VERSION,
           "bootstrap_open": settings.get("bootstrap_used") != "1",
           "wechat": {"configured": WECHAT_CONFIGURED or TEST_MODE, "bound": bool(me["wechat_bound"])},
           "reminder": dict(zip(("on", "minutes"), reminder_conf())),
           "urgent_on": settings.get("urgent_on", "0") == "1",
           "rules": {"team_cap": settings.get("book_team_cap", "2"),
                     "team_day_min": settings.get("book_team_day_min", "240"),
                     "book_horizon_days": settings.get("book_horizon_days", "7"),
                     "start_early_min": settings.get("start_early_min", "30"),
                     "grace_min": settings.get("book_grace_min", "15"),
                     "dev_note": settings.get("rule_dev_note", "1"),
                     "biange_media": settings.get("rule_biange_media", "1"),
                     "done_note": settings.get("rule_done_note", "1"),
                     "nav_team": settings.get("nav_team", ""),
                     "nav_staff": settings.get("nav_staff", ""),
                     "gate_mode": settings.get("gate_mode", "manual"),
                     "allow_dept_ids": settings.get("allow_dept_ids", ""),
                     "overrun_remind_min": settings.get("overrun_remind_min", "30")}}
    if user["role"] == "admin":
        out["users"] = [dict(r) for r in conn.execute(
            """SELECT open_id,name,COALESCE(alias,'') alias,avatar,role,grp,lead,intern,
                      absence_type,absence_start,absence_end,
                      shift,status,last_login,COALESCE(approved,0) approved,
                      COALESCE(blocked,0) blocked,COALESCE(read_only,0) read_only,dispatch_enabled,team_id,
                      EXISTS(SELECT 1 FROM wechat_accounts wa WHERE wa.user_open_id=users.open_id) wechat_bound
               FROM users ORDER BY role DESC,grp,name""")]
        for u2 in out["users"]:
            u2["fs_name"] = u2["name"]
            u2["name"] = dn(u2)
        out["operations"] = dict(conn.execute(
            """SELECT
                 COALESCE(SUM(CASE WHEN status='pending' THEN 1 ELSE 0 END),0) notification_pending,
                 COALESCE(SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END),0) notification_failed
               FROM notification_outbox"""
        ).fetchone())
        calendar_queue = conn.execute(
            """SELECT
                 COALESCE(SUM(CASE WHEN status IN ('pending','retry','sending') THEN 1 ELSE 0 END),0) pending,
                 COALESCE(SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END),0) failed
               FROM notification_outbox WHERE kind='calendar_sync'"""
        ).fetchone()
        out["calendar"] = {
            "name": settings.get("feishu_calendar_name", "团播派工排期"),
            "connected": bool(settings.get("feishu_calendar_id", "")),
            "pending": calendar_queue["pending"],
            "failed": calendar_queue["failed"],
        }
    conn.close()
    return out


def api_users(user):
    if user["role"] != "admin":
        return 403, "仅管理员可查看人员"
    conn = db()
    rows = [dict(r) for r in conn.execute(
        """SELECT open_id,name,avatar,role,tech_role,shift,status,last_login
           FROM users ORDER BY role DESC,name""")]
    conn.close()
    return 200, rows


def api_schedule(user, params):
    """返回指定单日、连续三日、周或月的有效班次和工单。"""
    rng = (params.get("range") or "week").strip()
    now = biz_now()  # 周/月区间与「今天」都按排班日,凌晨不跳日
    base_text = (params.get("date") or now.strftime("%Y-%m-%d")).strip()
    try:
        base = datetime.strptime(base_text, "%Y-%m-%d")
    except ValueError:
        return 400, "排班日期无效"
    if rng == "month":
        frm = base.replace(day=1)
        nxt = frm.replace(year=frm.year + 1, month=1) if frm.month == 12 \
            else frm.replace(month=frm.month + 1)
        to = nxt - timedelta(days=1)
    elif rng == "three":
        frm = base
        to = base + timedelta(days=2)
    elif rng == "day":
        frm = base
        to = base
    else:
        rng = "week"
        frm = base - timedelta(days=base.weekday())
        to = frm + timedelta(days=6)
    frm_s, to_s = frm.strftime("%Y-%m-%d"), to.strftime("%Y-%m-%d")
    conn = db()
    sql = ("SELECT id,date,team,room,task_type,grp,arrive,minutes,assignee_id,assignee_name,status,urgent "
           "FROM orders WHERE date>=:frm AND date<=:to")
    args = {"frm": frm_s, "to": to_s}
    if user["role"] == "team":
        sql += " AND team_id=:team"
        args["team"] = business.bound_team_id(user) or -1
    elif user["role"] != "admin":
        sql += " AND grp=:grp"
        args["grp"] = user.get("grp") or "__none__"
        if not user.get("lead"):
            sql += " AND " + business.STAFF_ORDER_VISIBILITY
            args["viewer"] = user["open_id"]
    sql += " ORDER BY date,arrive,id"
    rows = [dict(r) for r in conn.execute(sql, args)]
    amap = alias_map(conn)
    for r in rows:
        if r.get("assignee_id") and r["assignee_id"] in amap:
            r["assignee_name"] = amap[r["assignee_id"]]
    workers = []
    if user["role"] != "team":
        worker_sql = (
            "SELECT * FROM users WHERE grp!='' AND role!='team' "
            "AND COALESCE(approved,0)=1 AND COALESCE(blocked,0)=0"
        )
        worker_args = []
        if user["role"] == "staff":
            worker_sql += " AND grp=?"
            worker_args.append(user.get("grp") or "__none__")
        workers = conn.execute(worker_sql + " ORDER BY grp,name", worker_args).fetchall()
    assignments = schedule_assignments(conn, workers, frm_s, to_s) if workers else []
    conn.close()
    return 200, {"range": rng, "from": frm_s, "to": to_s,
                 "today": now.strftime("%Y-%m-%d"), "orders": rows,
                 "assignments": assignments}


def do_service_profile(user, body):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute("SELECT * FROM users WHERE open_id=?", (user["open_id"],)).fetchone()
        if not current or current["role"] != "admin" or current["blocked"] or current["read_only"]:
            return 403, "仅可写管理员可以设置自己的接单班次"
        group = str(body.get("grp") or "").strip()
        shift = str(body.get("shift") or "").strip()
        if group and (not conn.execute("SELECT 1 FROM groups WHERE name=?", (group,)).fetchone()
                      or not conn.execute("SELECT 1 FROM shifts WHERE name=?", (shift,)).fetchone()):
            return 400, "请选择有效的处理组和默认班次"
        if (bool(group) == bool(current["dispatch_enabled"]) and group == current["grp"]
                and (not group or shift == current["shift"])):
            return 200, None
        active = conn.execute("""SELECT id FROM orders WHERE assignee_id=?
            AND status IN ('assigned','in_progress','completion_review') LIMIT 1""", (user["open_id"],)).fetchone()
        if active:
            return 409, f"请先完成或改派工单 #{active['id']}"
        conn.execute("""UPDATE users SET dispatch_enabled=?,grp=?,shift=?,status=?,task='' WHERE open_id=?""",
                     (int(bool(group)), group, shift if group else "", "free" if group else "off", user["open_id"]))
        if group != "灯光组":
            conn.execute("UPDATE teams SET lighting_owner_id='' WHERE lighting_owner_id=?", (user["open_id"],))
        business.reconcile_booking_holds(conn)
        insert_audit(conn, user, "本人接单设置", f"{group} {shift}" if group else "暂停接单")
        conn.commit()
        return 200, None
    finally:
        conn.close()


def do_schedule_adjust(user, body):
    """保存某一天的班次调整；删除记录即恢复人员默认班次。"""
    if not business.is_manager(user):
        return 403, "仅管理员或组长可调整排班"
    work_date = str(body.get("date") or "").strip()
    try:
        parsed_date = datetime.strptime(work_date, "%Y-%m-%d").date()
    except ValueError:
        return 400, "排班日期无效"
    override = user["role"] == "admin" and body.get("override") is True
    if not override and parsed_date < datetime.strptime(today(), "%Y-%m-%d").date():
        return 400, "不能修改已经过去的排班"
    changes = body.get("changes")
    if not isinstance(changes, list) or not changes or len(changes) > 100:
        return 400, "请提交 1 至 100 条人员排班调整"

    conn = db()
    conn.execute("BEGIN IMMEDIATE")
    seen = set()
    prepared = []
    for change in changes:
        if not isinstance(change, dict):
            conn.close()
            return 400, "排班调整格式无效"
        worker_id = str(change.get("worker_id") or "").strip()
        mode = str(change.get("mode") or "").strip()
        if not worker_id or worker_id in seen:
            conn.close()
            return 400, "人员排班不能重复提交"
        seen.add(worker_id)
        worker = conn.execute("SELECT * FROM users WHERE open_id=?", (worker_id,)).fetchone()
        if (
            not worker
            or worker["role"] == "team"
            or not worker["grp"]
            or not worker["approved"]
            or worker["blocked"]
        ):
            conn.close()
            return 400, "排班人员不存在或当前不可排班"
        if user["role"] != "admin" and (worker["grp"] or "") != (user.get("grp") or ""):
            conn.close()
            return 403, "组长只能调整本组人员排班"
        if not override and worker_id == user["open_id"]:
            conn.close()
            return 403, "不能调整自己的排班，请让其他管理员操作"
        current = conn.execute(
            "SELECT shift_id,is_off FROM staff_shift_overrides WHERE worker_id=? AND work_date=?",
            (worker_id, work_date),
        ).fetchone()
        shift = None
        shift_id = None
        if mode == "default":
            desired = None
            shift = conn.execute(
                "SELECT id,name,start,end FROM shifts WHERE name=?",
                (worker["shift"] or "",),
            ).fetchone()
            if not shift:
                conn.close()
                return 409, f"{dn(worker)} 的默认班次不存在"
        elif mode == "off":
            desired = (None, 1)
        elif mode == "shift":
            shift_id = record_id(change.get("shift_id"))
            shift = conn.execute(
                "SELECT id,name,start,end FROM shifts WHERE id=?", (shift_id,)
            ).fetchone() if shift_id else None
            if not shift:
                conn.close()
                return 400, "指定班次不存在"
            desired = (shift_id, 0)
        else:
            conn.close()
            return 400, "排班调整方式无效"

        current_value = (current["shift_id"], current["is_off"]) if current else None
        if current_value == desired:
            continue
        orders = conn.execute(
            """SELECT * FROM orders
               WHERE date=? AND ((assignee_id=? AND status IN ('assigned','in_progress','completion_review'))
               OR (booking_hold_id=? AND booked=1 AND status='pending'))""",
            (work_date, worker_id, worker_id),
        ).fetchall()
        bounds = business.shift_bounds(work_date, shift["start"], shift["end"]) if shift else (None, None)
        for order in orders:
            if order["status"] == "pending" and not order["duration_assignee_id"]:
                continue  # Ordinary holds are reallocated after all changes are applied.
            order_start, order_end = business.order_bounds(order)
            shift_start, shift_end = bounds
            if order_start and order_end and shift_start and shift_end and shift_start <= order_start and order_end <= shift_end:
                continue
            if override:
                if order["status"] == "assigned":
                    conn.execute("UPDATE orders SET admin_override=1 WHERE id=?", (order["id"],))
                continue
            conn.close()
            return 409, f"{dn(worker)} 的工单 #{order['id']} 超出所选班次，请先改派"
        prepared.append((worker, mode, shift_id, shift))

    stamp = now_iso()
    audit_items = []
    for index, (worker, mode, shift_id, shift) in enumerate(prepared):
        if mode == "default":
            conn.execute(
                "DELETE FROM staff_shift_overrides WHERE worker_id=? AND work_date=?",
                (worker["open_id"], work_date),
            )
            label = f"恢复默认班次（{worker['shift']}）"
        else:
            conn.execute(
                """INSERT INTO staff_shift_overrides(
                     worker_id,work_date,shift_id,is_off,created_by,created_at,updated_at
                   ) VALUES(?,?,?,?,?,?,?)
                   ON CONFLICT(worker_id,work_date) DO UPDATE SET
                     shift_id=excluded.shift_id,is_off=excluded.is_off,
                     created_by=excluded.created_by,updated_at=excluded.updated_at""",
                (
                    worker["open_id"],
                    work_date,
                    shift_id,
                    1 if mode == "off" else 0,
                    user["open_id"],
                    stamp,
                    stamp,
                ),
            )
            label = "排休" if mode == "off" else f"调整为{shift['name']}"
        audit_items.append(f"{dn(worker)}：{label}")
        business.queue_notification(
            conn,
            worker["open_id"],
            f"{work_date} 排班已{label}",
            f"shift:{work_date}:{worker['open_id']}:{stamp}:{index}",
        )
    if prepared:
        business.reconcile_booking_holds(conn)
        insert_audit(conn, user, "调整排班", f"{work_date}；" + "；".join(audit_items))
    conn.commit()
    conn.close()
    return 200, None


def api_stats(user, params):
    """按订单统计业务量，按 work_sessions 统计每名工作人员的实际工时。"""
    rng = params.get("range") or "30d"
    person = (params.get("person") or "").strip()
    grp = (params.get("group") or "").strip()
    if user["role"] == "staff":
        grp = (user.get("grp") or "").strip()
    now = biz_now()  # 统计区间按排班日,凌晨不换天
    if rng == "7d":
        frm = (now - timedelta(days=6)).strftime("%Y-%m-%d")
    elif rng == "month":
        frm = now.strftime("%Y-%m-01")
    elif rng == "all":
        frm = "0000-01-01"
    else:
        rng, frm = "30d", (now - timedelta(days=29)).strftime("%Y-%m-%d")
    to = now.strftime("%Y-%m-%d")
    conn = db()
    amap = alias_map(conn)
    if person:
        if user["role"] == "team":
            conn.close()
            return 403, "团队账号不能查看个人工作明细"
        if user["role"] == "staff" and not user.get("lead") and person != user["open_id"]:
            conn.close()
            return 403, "只能查看自己的工作明细"
        if user["role"] == "staff" and user.get("lead"):
            target = conn.execute("SELECT grp FROM users WHERE open_id=?", (person,)).fetchone()
            if not target or target["grp"] != (user.get("grp") or ""):
                conn.close()
                return 403, "组长只能查看本组人员明细"
        prow = conn.execute("SELECT name,COALESCE(alias,'') alias FROM users WHERE open_id=?", (person,)).fetchone()
        where = "s.worker_id=? AND o.date>=? AND o.date<=?"
        args = [person, frm, to]
        if user["role"] == "staff":
            where += " AND o.grp=?"
            args.append(user.get("grp") or "")
        rows = [dict(r) for r in conn.execute(
            """SELECT o.id,o.date,o.team,o.room,o.task_type,o.minutes,o.arrive,o.status,o.note,
                      o.media,o.media_kind,o.media2,o.media2_kind,s.started_at,s.ended_at done_at,
                      s.end_reason
               FROM work_sessions s JOIN orders o ON o.id=s.order_id WHERE """ + where +
            " ORDER BY o.date DESC,s.started_at DESC", args)]
        conn.close()
        for r in rows:
            r["used"] = used_minutes(r.get("started_at"), r.get("done_at"))
        return 200, {"range": rng, "from": frm, "to": to, "person": person,
                     "name": dn(prow) if prow else person, "orders": rows}
    where = "date>=? AND date<=?"
    args = [frm, to]
    if user["role"] == "team":
        where += " AND team_id=?"
        args.append(business.bound_team_id(user) or -1)
    elif user["role"] == "staff" and not user.get("lead"):
        where += " AND (assignee_id=? OR id IN (SELECT order_id FROM work_sessions WHERE worker_id=?))"
        args.extend((user["open_id"], user["open_id"]))
    if grp:
        where += " AND grp=?"
        args.append(grp)
    rows = [dict(r) for r in conn.execute(
        """SELECT id,date,task_type,minutes,status,assignee_id,assignee_name,started_at,done_at
           FROM orders WHERE """ + where, args)]
    order_ids = [row["id"] for row in rows]
    sessions = []
    if order_ids:
        marks = ",".join("?" for _ in order_ids)
        personal = user["role"] == "staff" and not user.get("lead")
        worker_clause = " AND s.worker_id=?" if personal else ""
        session_args = [*order_ids, user["open_id"]] if personal else order_ids
        sessions = [dict(r) for r in conn.execute(
            f"""SELECT s.order_id,s.worker_id,s.started_at,s.ended_at,s.end_reason,
                       o.date,o.task_type,o.status
                FROM work_sessions s JOIN orders o ON o.id=s.order_id
                WHERE s.order_id IN ({marks}){worker_clause} ORDER BY s.id""", session_args)]
    conn.close()
    summary = {"orders": len(rows), "pending": 0, "assigned": 0, "in_progress": 0,
               "completion_review": 0, "completed": 0, "cancelled": 0, "abnormal": 0, "minutes": 0,
               "days": len({r["date"] for r in rows}), "people": 0,
               "usedSum": 0.0, "timed": 0}
    by_person, by_type, by_day, people = {}, {}, {}, set()
    order_actual = {}
    for r in rows:
        st, mins = r["status"], (r["minutes"] or 0)
        summary["minutes"] += mins
        if st in business.ORDER_STATUS:
            summary[st] += 1
        t = by_type.setdefault(r["task_type"],
                               {"task_type": r["task_type"], "orders": 0, "minutes": 0,
                                "usedSum": 0.0, "timed": 0})
        t["orders"] += 1
        t["minutes"] += mins
        d = by_day.setdefault(r["date"], {"date": r["date"], "orders": 0, "completed": 0})
        d["orders"] += 1
        if st == "completed":
            d["completed"] += 1
    person_orders = {}
    person_completed = {}
    for session in sessions:
        worker_id = session["worker_id"]
        people.add(worker_id)
        p = by_person.setdefault(
            worker_id,
            {"open_id": worker_id, "name": amap.get(worker_id) or worker_id,
             "orders": 0, "completed": 0, "minutes": 0.0, "types": {}, "lastDate": ""},
        )
        person_orders.setdefault(worker_id, set()).add(session["order_id"])
        if session["status"] == "completed":
            person_completed.setdefault(worker_id, set()).add(session["order_id"])
        p["types"][session["task_type"]] = p["types"].get(session["task_type"], 0) + 1
        p["lastDate"] = max(p["lastDate"], session["date"])
        used = used_minutes(session["started_at"], session["ended_at"])
        if used is not None:
            p["minutes"] += used
            order_actual[session["order_id"]] = order_actual.get(session["order_id"], 0.0) + used
    for worker_id, p in by_person.items():
        p["orders"] = len(person_orders.get(worker_id, set()))
        p["completed"] = len(person_completed.get(worker_id, set()))
    for order in rows:
        used = order_actual.get(order["id"])
        if used is None:
            continue
        summary["usedSum"] += used
        summary["timed"] += 1
        t = by_type[order["task_type"]]
        t["usedSum"] += used
        t["timed"] += 1
    summary["people"] = len(people)
    summary["avgUsed"] = round(summary["usedSum"] / summary["timed"], 1) if summary["timed"] else None
    bp = []
    if user["role"] != "team":
        for p in by_person.values():
            top = max(p["types"].items(), key=lambda kv: kv[1])[0] if p["types"] else ""
            bp.append({"open_id": p["open_id"], "name": p["name"], "orders": p["orders"],
                       "completed": p["completed"], "minutes": p["minutes"], "topType": top,
                       "lastDate": p["lastDate"]})
    else:
        summary["people"] = 0
    bp.sort(key=lambda x: x["orders"], reverse=True)
    bt = []
    for t in by_type.values():
        bt.append({"task_type": t["task_type"], "orders": t["orders"], "minutes": t["usedSum"],
                   "timed": t["timed"],
                   "avgUsed": round(t["usedSum"] / t["timed"], 1) if t["timed"] else None,
                   "plannedAvg": round(t["minutes"] / t["orders"]) if t["orders"] else None})
    bt.sort(key=lambda x: x["orders"], reverse=True)
    return 200, {"range": rng, "from": frm, "to": to, "summary": summary, "byPerson": bp,
                 "byType": bt,
                 "byDay": sorted(by_day.values(), key=lambda x: x["date"])}


SAVE_WHITELIST = {
    "teams": {"name", "room", "rehearsal", "onair", "lighting_owner_id"},
    "sla": {"task_type", "minutes", "buffer", "note", "grp"},
    "shifts": {"name", "start", "end", "sort"},
    "users": {"role", "grp", "lead", "shift", "status", "work_hours", "intern",
              "absence_type", "absence_start", "absence_end", "alias",
              "approved", "blocked", "read_only", "team_id"},
    "groups": {"name", "color", "sort", "auto"},
}
LEAD_USER_FIELDS = {"shift", "status", "intern", "absence_type", "absence_start", "absence_end"}


def do_save(user, body):
    entity = body.get("entity")
    rec = body.get("record") or {}
    is_admin = user["role"] == "admin"
    is_lead = business.is_manager(user) and not is_admin
    # 管理员改一切;组长只能改本组人员的班次/状态/实习/离岗安排
    if not is_admin and not (is_lead and entity == "users"):
        return 403, "仅管理员或组长可编辑"
    if entity not in SAVE_WHITELIST:
        return 400, "非法对象"
    allowed = SAVE_WHITELIST[entity] if is_admin else LEAD_USER_FIELDS
    fields = {k: v for k, v in rec.items() if k in allowed}
    if not fields:
        return 400, "没有可保存的字段"
    conn = db()
    conn.execute("BEGIN IMMEDIATE")
    if entity == "users":
        oid = rec.get("open_id")
        if not oid:
            conn.close()
            return 400, "缺 open_id(人员由飞书登录产生,不能手工新建)"
        if not is_admin:
            trow = conn.execute("SELECT grp FROM users WHERE open_id=?", (oid,)).fetchone()
            if not trow or (trow["grp"] or "") != (user.get("grp") or ""):
                conn.close()
                return 403, "组长只能管本组成员"
        target_user = conn.execute("SELECT * FROM users WHERE open_id=?", (oid,)).fetchone()
        if not target_user:
            conn.close()
            return 400, "用户不存在"
        self_managed_fields = {
            "role", "lead", "intern", "shift", "status", "grp", "approved", "blocked",
            "read_only", "absence_type", "absence_start", "absence_end",
        }
        if oid == user["open_id"] and (self_managed_fields & set(fields.keys())):
            conn.close()
            return 403, "不能修改自己的身份、准入、排班、状态或离岗安排，请让其他管理员操作"
        if fields.get("role") and fields["role"] not in ROLES:
            conn.close()
            return 400, "非法角色"
        if "grp" in fields and fields["grp"]:
            if not conn.execute("SELECT 1 FROM groups WHERE name=?", (fields["grp"],)).fetchone():
                conn.close()
                return 400, "非法组别"
        if "lead" in fields:
            fields["lead"] = 1 if str(fields["lead"]) in ("1", "true", "on", "yes") else 0
        if "intern" in fields:
            fields["intern"] = 1 if str(fields["intern"]) in ("1", "true", "on", "yes") else 0
        if "alias" in fields:
            fields["alias"] = str(fields["alias"] or "").strip()[:20]  # 显示名,空=用飞书名
        if "approved" in fields:
            fields["approved"] = 1 if str(fields["approved"]) in ("1", "true", "on", "yes") else 0
        if "blocked" in fields:
            fields["blocked"] = 1 if str(fields["blocked"]) in ("1", "true", "on", "yes") else 0
        if "read_only" in fields:
            fields["read_only"] = 1 if str(fields["read_only"]) in ("1", "true", "on", "yes") else 0
        if fields.get("blocked") == 1:
            fields["approved"] = 0
        elif fields.get("approved") == 1:
            fields["blocked"] = 0
        if fields.get("role") and fields["role"] != "admin":
            fields["read_only"] = 0
        if fields.get("read_only") == 1 and fields.get("role", target_user["role"]) != "admin":
            conn.close()
            return 400, "管理层只读必须使用管理端身份"
        if "team_id" in fields:
            team_id = record_id(fields["team_id"])
            if team_id and not conn.execute("SELECT 1 FROM teams WHERE id=?", (team_id,)).fetchone():
                conn.close()
                return 400, "绑定团队不存在"
            fields["team_id"] = team_id
        final_role = fields.get("role", target_user["role"])
        final_team_id = fields.get("team_id", target_user["team_id"])
        final_group = fields.get("grp", target_user["grp"])
        final_approved = fields.get("approved", target_user["approved"])
        final_blocked = fields.get("blocked", target_user["blocked"])
        if final_approved and not final_blocked:
            if final_role == "team" and not final_team_id:
                conn.close()
                return 400, "团队下单账号必须先绑定直播团队"
            if final_role == "staff" and not final_group:
                conn.close()
                return 400, "工作人员账号必须先选择所属分组"
        absence_fields = {"absence_type", "absence_start", "absence_end"}
        if absence_fields & set(fields):
            absence_type = str(fields.get("absence_type", target_user["absence_type"]) or "").strip()
            absence_start = str(fields.get("absence_start", target_user["absence_start"]) or "").strip()
            absence_end = str(fields.get("absence_end", target_user["absence_end"]) or "").strip()
            if not absence_type and (absence_start or absence_end):
                conn.close()
                return 400, "请选择离岗类型"
            if not absence_type:
                absence_start = ""
                absence_end = ""
            elif absence_type not in business.ABSENCE_TYPES:
                conn.close()
                return 400, "离岗类型无效"
            else:
                try:
                    start_date = datetime.strptime(absence_start, "%Y-%m-%d").date()
                    end_date = datetime.strptime(absence_end, "%Y-%m-%d").date()
                except ValueError:
                    conn.close()
                    return 400, "离岗开始和结束日期必须完整"
                if start_date > end_date:
                    conn.close()
                    return 400, "离岗结束日期不能早于开始日期"
                if end_date < datetime.strptime(today(), "%Y-%m-%d").date():
                    conn.close()
                    return 400, "不能新增已经结束的离岗记录"
            fields.update({
                "absence_type": absence_type,
                "absence_start": absence_start,
                "absence_end": absence_end,
            })
        if fields.get("shift"):
            valid_shifts = {r["name"] for r in conn.execute("SELECT name FROM shifts")}
            if fields["shift"] not in valid_shifts:
                conn.close()
                return 400, "非法班次"
        if "status" in fields and fields["status"] not in TECH_STATUS:
            conn.close()
            return 400, "非法状态"
        active = conn.execute(
            "SELECT COUNT(*) c FROM work_sessions WHERE worker_id=? AND ended_at=''", (oid,)
        ).fetchone()["c"]
        assigned_or_active = conn.execute(
            "SELECT COUNT(*) c FROM orders WHERE assignee_id=? AND status IN ('assigned','in_progress','completion_review')", (oid,)
        ).fetchone()["c"]
        current_or_imminent = conn.execute(
            """SELECT COUNT(*) c FROM orders
               WHERE assignee_id=? AND status IN ('assigned','in_progress','completion_review')
               AND (status IN ('in_progress','completion_review') OR (scheduled_start<=? AND scheduled_end>?))""",
            (
                oid,
                business.format_dt(datetime.now() + timedelta(minutes=15)),
                business.format_dt(datetime.now()),
            ),
        ).fetchone()["c"]
        if current_or_imminent and "status" in fields and fields["status"] != "busy":
            conn.close()
            return 409, "该人员有正在执行或即将开始的工单，只能保持忙碌状态"
        invalidates_assignment = (
            (fields.get("role") in ("team", "admin") and fields["role"] != target_user["role"])
            or fields.get("read_only") == 1
            or ("grp" in fields and fields["grp"] != (target_user["grp"] or ""))
            or ("shift" in fields and fields["shift"] != (target_user["shift"] or ""))
            or fields.get("intern") == 1
            or fields.get("approved") == 0
            or fields.get("blocked") == 1
        )
        if assigned_or_active and invalidates_assignment:
            conn.close()
            return 409, f"该人员还有 {assigned_or_active} 张待执行或进行中工单，请先改派或完成"
        absence_type = fields.get("absence_type")
        if absence_type:
            absence_conflicts = conn.execute(
                """SELECT COUNT(*) c FROM orders WHERE assignee_id=? AND status IN ('assigned','in_progress','completion_review')
                   AND date>=? AND date<=?""",
                (oid, fields["absence_start"], fields["absence_end"]),
            ).fetchone()["c"]
            if absence_conflicts:
                conn.close()
                label = business.ABSENCE_LABELS[absence_type]
                return 409, f"{label}区间内还有 {absence_conflicts} 张工单，请先改派"
        # 防呆:唯一管理员不能把自己降级
        if fields.get("role") and fields["role"] != "admin" and oid == user["open_id"]:
            n_admin = conn.execute("SELECT COUNT(*) c FROM users WHERE role='admin'").fetchone()["c"]
            if n_admin <= 1:
                conn.close()
                return 400, "你是唯一管理员,先把别人设为管理员再降级自己"
        if fields.get("role") == "team":
            if active:
                conn.close()
                return 409, "该人员还有进行中工单,完成或改派后才能改为团队角色"
            fields["status"] = "off"
            fields["task"] = ""
            fields["grp"] = ""
            fields["lead"] = 0
            fields["intern"] = 0
            fields["read_only"] = 0
        elif final_role == "admin" and (not target_user["dispatch_enabled"] or fields.get("read_only", target_user["read_only"])):
            fields["team_id"] = None
            fields["status"] = "off"
            fields["task"] = ""
            fields["grp"] = ""
            fields["lead"] = 0
            fields["intern"] = 0
        elif fields.get("role") == "staff":
            fields["team_id"] = None
            fields["read_only"] = 0
        if final_role != "admin" or fields.get("read_only", target_user["read_only"]):
            fields["dispatch_enabled"] = 0
        sets = ",".join(f"{k}=?" for k in fields)
        conn.execute(f"UPDATE users SET {sets} WHERE open_id=?", (*fields.values(), oid))
        updated_user = conn.execute("SELECT * FROM users WHERE open_id=?", (oid,)).fetchone()
        if not (
            (updated_user["role"] == "staff" or updated_user["dispatch_enabled"])
            and (updated_user["grp"] or "") == "灯光组"
            and not updated_user["intern"]
            and updated_user["approved"]
            and not updated_user["blocked"]
        ):
            conn.execute("UPDATE teams SET lighting_owner_id='' WHERE lighting_owner_id=?", (oid,))
        if fields.get("blocked") == 1 or fields.get("approved") == 0:
            conn.execute("DELETE FROM sessions WHERE open_id=?", (oid,))
            conn.execute("DELETE FROM wechat_bind_codes WHERE user_open_id=?", (oid,))
        target_desc = target_user["name"]
    else:
        rid = record_id(rec.get("id"))
        grp_old_name = None
        shift_old_name = None
        if entity == "teams":
            if "name" in fields:
                fields["name"] = str(fields["name"] or "").strip()
                if not fields["name"]:
                    conn.close()
                    return 400, "团队名不能为空"
            current = conn.execute("SELECT * FROM teams WHERE id=?", (rid,)).fetchone() if rid else None
            rehearsal = fields.get("rehearsal", current["rehearsal"] if current else "")
            onair = fields.get("onair", current["onair"] if current else "")
            if rehearsal and not first_schedule_time(rehearsal):
                conn.close()
                return 400, "彩排时间格式应为 HH:MM,多场用 / 分隔"
            if onair and not first_schedule_time(onair):
                conn.close()
                return 400, "开播时间格式应为 HH:MM"
            if "lighting_owner_id" in fields:
                fields["lighting_owner_id"] = str(fields["lighting_owner_id"] or "").strip()
                if fields["lighting_owner_id"]:
                    owner = conn.execute(
                        """SELECT 1 FROM users WHERE open_id=? AND (role='staff' OR (role='admin' AND dispatch_enabled=1 AND read_only=0)) AND grp='灯光组'
                           AND COALESCE(intern,0)=0 AND COALESCE(approved,0)=1
                           AND COALESCE(blocked,0)=0""",
                        (fields["lighting_owner_id"],),
                    ).fetchone()
                    if not owner:
                        conn.close()
                        return 400, "本职灯光师必须是已授权的灯光组正式成员"
        if entity == "sla":
            if "task_type" in fields:
                fields["task_type"] = str(fields["task_type"] or "").strip()
                if not fields["task_type"]:
                    conn.close()
                    return 400, "任务类型不能为空"
            try:
                if "minutes" in fields:
                    fields["minutes"] = int(fields["minutes"])
                if "buffer" in fields:
                    fields["buffer"] = int(fields["buffer"])
            except (TypeError, ValueError):
                conn.close()
                return 400, "工时和缓冲必须是整数"
            current = conn.execute("SELECT * FROM sla WHERE id=?", (rid,)).fetchone() if rid else None
            minutes = fields.get("minutes", current["minutes"] if current else None)
            buffer = fields.get("buffer", current["buffer"] if current else None)
            if minutes is None or minutes <= 0:
                conn.close()
                return 400, "标准工时必须大于 0"
            if buffer is None or buffer < 0:
                conn.close()
                return 400, "缓冲不能小于 0"
            if current:
                next_grp = fields.get("grp", current["grp"])
                next_task_type = fields.get("task_type", current["task_type"])
                if (next_grp, next_task_type) != (current["grp"], current["task_type"]):
                    active_rules = conn.execute(
                        """SELECT COUNT(*) count FROM orders WHERE grp=? AND task_type=?
                           AND status IN ('pending','assigned','in_progress','completion_review')""",
                        (current["grp"], current["task_type"]),
                    ).fetchone()["count"]
                    if active_rules:
                        conn.close()
                        return 409, f"该任务类型还有 {active_rules} 张未结束订单，结束后才能改名或换组"
        if entity == "shifts":
            current = conn.execute("SELECT * FROM shifts WHERE id=?", (rid,)).fetchone() if rid else None
            shift_old_name = current["name"] if current else None
            if "name" in fields:
                fields["name"] = str(fields["name"] or "").strip()
                if not fields["name"]:
                    conn.close()
                    return 400, "班次名不能为空"
            for key, label in (("start", "开始"), ("end", "结束")):
                if key in fields:
                    t = first_schedule_time(fields[key])
                    if not t:
                        conn.close()
                        return 400, f"{label}时间格式应为 HH:MM(如 09:00)"
                    fields[key] = t
            if current and ({"start", "end"} & set(fields)):
                next_start = fields.get("start", current["start"])
                next_end = fields.get("end", current["end"])
                active_orders = conn.execute(
                    """SELECT o.* FROM orders o
                       JOIN users u ON u.open_id=o.assignee_id
                       LEFT JOIN staff_shift_overrides so
                         ON so.worker_id=u.open_id AND so.work_date=o.date
                       WHERE o.status IN ('assigned','in_progress','completion_review')
                       AND (
                         (so.worker_id IS NULL AND u.shift=?)
                         OR (so.is_off=0 AND so.shift_id=?)
                       )""",
                    (current["name"], current["id"]),
                ).fetchall()
                for active_order in active_orders:
                    order_start, order_end = business.order_bounds(active_order)
                    shift_start, shift_end = business.shift_bounds(
                        active_order["date"], next_start, next_end
                    )
                    if (
                        not order_start
                        or not order_end
                        or not shift_start
                        or not shift_end
                        or order_start < shift_start
                        or order_end > shift_end
                    ):
                        conn.close()
                        return 409, f"新班次时间会使工单 #{active_order['id']} 超出排班范围，请先改派"
        if entity == "groups":
            if "name" in fields:
                fields["name"] = str(fields["name"] or "").strip()
                if not fields["name"]:
                    conn.close()
                    return 400, "组名不能为空"
                if rid:
                    _o = conn.execute("SELECT name FROM groups WHERE id=?", (rid,)).fetchone()
                    grp_old_name = _o["name"] if _o else None
            if "sort" in fields:
                try:
                    fields["sort"] = int(fields["sort"])
                except (TypeError, ValueError):
                    fields.pop("sort")
            if "auto" in fields:
                fields["auto"] = 1 if str(fields["auto"]) in ("1", "true", "on", "yes") else 0
            if "color" in fields:
                color = str(fields["color"] or "").strip()
                if len(color) != 7 or not color.startswith("#") or any(
                    ch not in "0123456789abcdefABCDEF" for ch in color[1:]
                ):
                    conn.close()
                    return 400, "组颜色必须是 #RRGGBB 格式"
                fields["color"] = color
        if entity == "sla" and fields.get("grp"):
            if not conn.execute("SELECT 1 FROM groups WHERE name=?", (fields["grp"],)).fetchone():
                conn.close()
                return 400, "非法组别"
        if rid:
            sets = ",".join(f"{k}=?" for k in fields)
            try:
                changed = conn.execute(
                    f"UPDATE {entity} SET {sets} WHERE id=?", (*fields.values(), rid)
                ).rowcount
            except sqlite3.IntegrityError:
                conn.close()
                return 409, "名称已存在"
            if changed != 1:
                conn.close()
                return 400, "记录不存在"
            target_desc = f"#{rid}"
        else:
            required = {"teams": {"name"}, "sla": {"task_type", "minutes", "buffer", "grp"},
                        "shifts": {"name", "start", "end"}, "groups": {"name"}}[entity]
            if not required.issubset(fields):
                conn.close()
                return 400, "新增记录缺少必填字段"
            cols = ",".join(fields)
            marks = ",".join("?" * len(fields))
            try:
                conn.execute(f"INSERT INTO {entity}({cols}) VALUES({marks})", tuple(fields.values()))
            except sqlite3.IntegrityError:
                conn.close()
                return 409, "名称已存在"
            target_desc = "新增"
        if entity == "groups" and grp_old_name and grp_old_name != fields.get("name"):
            newn = fields["name"]
            conn.execute("UPDATE users SET grp=? WHERE grp=?", (newn, grp_old_name))
            conn.execute("UPDATE orders SET grp=? WHERE grp=?", (newn, grp_old_name))
            conn.execute("UPDATE sla SET grp=? WHERE grp=?", (newn, grp_old_name))
        if entity == "shifts" and shift_old_name and fields.get("name") and fields["name"] != shift_old_name:
            conn.execute("UPDATE users SET shift=? WHERE shift=?", (fields["name"], shift_old_name))
    if entity in ("users", "shifts", "groups"):
        business.reconcile_booking_holds(conn)
    insert_audit(conn, user, f"编辑{entity}", f"{target_desc} {json.dumps(fields, ensure_ascii=False)[:200]}")
    conn.commit()
    conn.close()
    return 200, None


def do_remove(user, body):
    if user["role"] != "admin":
        return 403, "仅管理员可删除"
    entity = body.get("entity")
    rid = record_id(body.get("id"))
    if entity not in ("teams", "sla", "orders", "shifts", "groups"):
        return 400, "该对象不允许删除(人员请改角色为 team)"
    if not rid:
        return 400, "非法记录编号"
    conn = db()
    conn.execute("BEGIN IMMEDIATE")
    task_guid = ""
    if entity == "orders":
        order = conn.execute("SELECT status,feishu_task_guid FROM orders WHERE id=?", (rid,)).fetchone()
        if order:
            conn.close()
            return 409, "业务工单不可物理删除，请使用取消或异常终止"
    if entity == "groups":
        grow = conn.execute("SELECT name FROM groups WHERE id=?", (rid,)).fetchone()
        if grow:
            gname = grow["name"]
            n_u = conn.execute("SELECT COUNT(*) c FROM users WHERE grp=?", (gname,)).fetchone()["c"]
            n_o = conn.execute("SELECT COUNT(*) c FROM orders WHERE grp=? AND status IN ('pending','assigned','in_progress','completion_review')",
                               (gname,)).fetchone()["c"]
            n_s = conn.execute("SELECT COUNT(*) c FROM sla WHERE grp=?", (gname,)).fetchone()["c"]
            if n_u or n_o or n_s:
                conn.close()
                return 409, f"该组还有 {n_u} 名成员 / {n_o} 张未完成工单 / {n_s} 条任务规则，请先转移再删"
            if conn.execute("SELECT COUNT(*) c FROM groups").fetchone()["c"] <= 1:
                conn.close()
                return 400, "至少保留一个组"
    if entity == "shifts":
        shift = conn.execute("SELECT name FROM shifts WHERE id=?", (rid,)).fetchone()
        if shift:
            count = conn.execute("SELECT COUNT(*) count FROM users WHERE shift=?", (shift["name"],)).fetchone()["count"]
            override_count = conn.execute(
                "SELECT COUNT(*) count FROM staff_shift_overrides WHERE shift_id=?", (rid,)
            ).fetchone()["count"]
            if count or override_count:
                conn.close()
                return 409, f"该班次仍被 {count} 名人员默认使用 / {override_count} 条按天排班使用，请先调整"
    if entity == "teams":
        bound = conn.execute("SELECT COUNT(*) count FROM users WHERE team_id=?", (rid,)).fetchone()["count"]
        active = conn.execute(
            "SELECT COUNT(*) count FROM orders WHERE team_id=? AND status IN ('pending','assigned','in_progress','completion_review')",
            (rid,),
        ).fetchone()["count"]
        if bound or active:
            conn.close()
            return 409, f"该团队仍绑定 {bound} 个账号 / {active} 张未结束订单，不能删除"
    if entity == "sla":
        rule = conn.execute("SELECT grp,task_type FROM sla WHERE id=?", (rid,)).fetchone()
        if rule:
            active = conn.execute(
                """SELECT COUNT(*) count FROM orders WHERE grp=? AND task_type=?
                   AND status IN ('pending','assigned','in_progress','completion_review')""",
                (rule["grp"], rule["task_type"]),
            ).fetchone()["count"]
            if active:
                conn.close()
                return 409, f"该任务类型仍有 {active} 张未结束订单，不能删除"
    if conn.execute(f"DELETE FROM {entity} WHERE id=?", (rid,)).rowcount != 1:
        conn.close()
        return 400, "记录不存在"
    insert_audit(conn, user, f"删除{entity}", f"#{rid}")
    conn.commit()
    conn.close()
    if task_guid:
        delete_task_reminder(task_guid)
    return 200, None


SETTING_WHITELIST = {"reminder_on", "reminder_minutes", "urgent_on",
                     "book_team_cap", "book_grace_min",
                     "book_team_day_min", "rule_dev_note", "rule_biange_media", "rule_done_note",
                     "book_horizon_days", "start_early_min",
                     "nav_team", "nav_staff", "gate_mode", "allow_dept_ids", "overrun_remind_min"}


def do_set_setting(user, body):
    if user["role"] != "admin":
        return 403, "仅管理员可修改设置"
    k = body.get("key")
    if k not in SETTING_WHITELIST:
        return 400, "不支持的设置项"
    v = str(body.get("value", "")).strip()
    if k in ("reminder_on", "urgent_on", "rule_dev_note",
             "rule_biange_media", "rule_done_note"):
        v = "1" if v in ("1", "true", "on", "yes") else "0"
    elif k == "book_team_cap":
        try:
            v = str(max(0, min(10, int(v or 2))))
        except ValueError:
            return 400, "上限需为数字"
    elif k == "book_grace_min":
        try:
            v = str(max(0, min(120, int(v or 15))))
        except ValueError:
            return 400, "分钟需为数字"
    elif k == "book_horizon_days":
        try:
            v = str(max(1, min(31, int(v or 7))))
        except ValueError:
            return 400, "预约天数需为数字"
    elif k == "start_early_min":
        try:
            v = str(max(0, min(120, int(v or 30))))
        except ValueError:
            return 400, "提前开始分钟需为数字"
    elif k == "book_team_day_min":
        try:
            v = str(max(0, min(1440, int(v or 240))))  # 0=不限
        except ValueError:
            return 400, "分钟需为数字"
    elif k == "overrun_remind_min":
        try:
            v = str(max(0, min(1440, int(v or 0))))
        except ValueError:
            return 400, "分钟需为数字"
    elif k == "gate_mode":
        if v not in ("dept", "manual"):
            return 400, "非法准入模式"
    elif k == "allow_dept_ids":
        v = ",".join(x.strip() for x in v.split(",") if x.strip())[:500]
    elif k in ("nav_team", "nav_staff"):
        allowed = {"request", "orders", "crewboard", "stats", "audit"} if k == "nav_team" \
            else {"work", "open", "crewboard", "stats", "audit"}
        ids = [x for x in dict.fromkeys(v.split(",")) if x in allowed]
        if not ids:
            return 400, "至少保留一个页面"
        v = ",".join(ids)
    elif k == "reminder_minutes":
        try:
            v = str(max(0, min(180, int(v or 15))))
        except ValueError:
            return 400, "提前分钟需为数字"
    conn = db()
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("INSERT OR REPLACE INTO settings(k,v) VALUES(?,?)", (k, v))
    insert_audit(conn, user, "改设置", f"{k}={v}")
    conn.commit()
    conn.close()
    return 200, None


def do_purge(user, body):
    """数据维护(仅管理员):清空工单或审计,用于清掉测试期间留下的数据。人员/团队/班次/规则全部保留。"""
    if user["role"] != "admin":
        return 403, "仅管理员可清理数据"
    if not TEST_MODE:
        return 403, "正式环境禁止清空业务数据"
    what = (body.get("what") or "").strip()
    if (body.get("confirm") or "") != "清空":
        return 400, "确认口令不对(需输入「清空」两个字)"
    conn = db()
    if what == "orders":
        conn.execute("BEGIN IMMEDIATE")
        n = conn.execute("SELECT COUNT(*) c FROM orders").fetchone()["c"]
        guids = [r["feishu_task_guid"] for r in conn.execute(
            "SELECT feishu_task_guid FROM orders WHERE COALESCE(feishu_task_guid,'')!=''")]
        conn.execute("DELETE FROM time_reviews")
        conn.execute("DELETE FROM work_sessions")
        conn.execute("DELETE FROM transfers")
        conn.execute("DELETE FROM order_events")
        conn.execute("DELETE FROM uploads WHERE order_id IS NOT NULL")
        conn.execute("DELETE FROM orders")
        conn.execute("UPDATE users SET status=CASE WHEN status IN('busy','check') THEN 'free' ELSE status END, task='' WHERE role!='team'")
        insert_audit(conn, user, "清空工单数据", f"删除 {n} 张工单(人员/团队/配置保留)")
        conn.commit()
        conn.close()
        for g in guids:
            delete_task_reminder(g)
        return 200, None
    if what == "audit":
        conn.close()
        return 403, "审计记录不可清空"
    conn.close()
    return 400, "不支持的清理对象"


def do_claim_admin(user, body):
    code = (body.get("code") or "").strip()
    conn = db()
    conn.execute("BEGIN IMMEDIATE")
    settings = {r["k"]: r["v"] for r in conn.execute(
        "SELECT k,v FROM settings WHERE k IN ('bootstrap_code','bootstrap_used')"
    )}
    if settings.get("bootstrap_used") == "1":
        conn.close()
        return 400, "引导码已被使用;请找现任管理员在「人员管理」里给你授权"
    if not secrets.compare_digest(code, settings.get("bootstrap_code", "")):
        conn.close()
        time.sleep(1.0)
        return 403, "引导码不对(在启动服务器的终端里找 6 位数字)"
    conn.execute("UPDATE users SET role='admin',approved=1 WHERE open_id=?", (user["open_id"],))
    conn.execute("UPDATE settings SET v='1' WHERE k='bootstrap_used' AND v='0'")
    insert_audit(conn, user, "认领管理员", "引导码通过")
    conn.commit()
    conn.close()
    return 200, None


# ───────────────────────── HTTP ─────────────────────────
RATE_LOCK = threading.Lock()
RATE_HITS = {}


def request_client_ip(peer, forwarded_for=""):
    """只信任本机反向代理传入的首个客户端地址。"""
    try:
        peer_address = ipaddress.ip_address(peer)
    except ValueError:
        return peer
    if not peer_address.is_loopback or not forwarded_for:
        return peer
    candidate = forwarded_for.split(",", 1)[0].strip()
    try:
        ipaddress.ip_address(candidate)
    except ValueError:
        return peer
    return candidate


def rate_limited(ip, path):
    """每个已登录账号或未登录 IP 每分钟普通请求 300 次、登录请求 30 次。"""
    is_auth = path.startswith("/auth/")
    burst = 30 if is_auth else 300
    now_min = int(time.time() // 60)
    with RATE_LOCK:
        key = (ip, is_auth)
        m, n = RATE_HITS.get(key, (now_min, 0))
        if m != now_min:
            m, n = now_min, 0
        n += 1
        RATE_HITS[key] = (m, n)
        if len(RATE_HITS) > 4096:  # 防字典无限膨胀
            RATE_HITS.clear()
    return n > burst


def reserve_upload(owner_id, token, path, kind, size):
    conn = db()
    try:
        conn.execute("BEGIN IMMEDIATE")
        usage = conn.execute(
            """SELECT COUNT(*) count,COALESCE(SUM(size),0) bytes FROM uploads
               WHERE owner_id=? AND status IN ('uploading','pending')""",
            (owner_id,),
        ).fetchone()
        if usage["count"] >= MEDIA_PENDING_FILE_LIMIT:
            return 429, f"你还有 {usage['count']} 个未使用附件，请先完成下单或等待过期清理"
        if usage["bytes"] + size > MEDIA_PENDING_BYTES:
            return 413, "未使用附件总容量已达上限，请先完成下单"
        reserved = conn.execute(
            "SELECT COALESCE(SUM(size),0) bytes FROM uploads WHERE status='uploading'"
        ).fetchone()["bytes"]
        free_bytes = shutil.disk_usage(MEDIA_DIR).free
        if free_bytes - reserved - size < MEDIA_DISK_RESERVE_BYTES:
            return 507, "服务器存储空间不足，请联系管理员"
        conn.execute(
            """INSERT INTO uploads(token,path,kind,owner_id,status,size,created_at)
               VALUES(?,?,?,?,'uploading',?,?)""",
            (token, path, kind, owner_id, size, now_iso()),
        )
        conn.commit()
        return 200, None
    finally:
        if conn.in_transaction:
            conn.rollback()
        conn.close()


class Handler(BaseHTTPRequestHandler):
    server_version = "Dispatch/2.0"

    # —— helpers ——
    def _send(self, code, body, ctype="application/json", extra_headers=None):
        data = body if isinstance(body, bytes) else json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", f"{ctype}; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
        if COOKIE_SECURE:
            self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data: https:; media-src 'self' blob:; connect-src 'self'; frame-ancestors 'none'",
        )
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, url, cookies=None):
        self.send_response(302)
        self.send_header("Location", url)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        if COOKIE_SECURE:
            self.send_header("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        for c in (cookies or []):
            self.send_header("Set-Cookie", c)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _cookie(self, name):
        raw = self.headers.get("Cookie") or ""
        for part in raw.split(";"):
            if "=" in part:
                k, v = part.strip().split("=", 1)
                if k == name:
                    return v
        return ""

    def _client_ip(self):
        return request_client_ip(
            self.client_address[0],
            self.headers.get("X-Forwarded-For", ""),
        )

    def _session_id(self):
        authorization = (self.headers.get("Authorization") or "").strip()
        if authorization.startswith("Bearer "):
            return authorization[7:].strip()
        return self._cookie("sid")

    def _user(self):
        if not hasattr(self, "_cached_user"):
            self._cached_user = session_user(self._session_id())
        return self._cached_user

    def _rate_key(self):
        user = self._user()
        if user:
            return f"user:{user['open_id']}"
        return f"ip:{self._client_ip()}"

    @staticmethod
    def _approved(user):
        return account_approved(user)

    @classmethod
    def _can_write(cls, user):
        return cls._approved(user) and not user.get("read_only", 0)

    def _body(self):
        n = int(self.headers.get("Content-Length", 0) or 0)
        if n <= 0:
            return {}
        if n > MAX_REQUEST_BYTES:
            raise ValueError("请求内容过大")
        return json.loads(self.rfile.read(n) or b"{}")

    def log_message(self, *a):
        pass

    def _handle_upload(self):
        u = self._user()
        if not u:
            return self._send(401, {"ok": False, "msg": "未登录"})
        if not self._approved(u):
            return self._send(403, {"ok": False, "msg": "账号未获授权或已被禁用"})
        if not self._can_write(u):
            return self._send(403, {"ok": False, "msg": "管理层只读账号不能上传或修改数据"})
        raw_content_type = self.headers.get("Content-Type") or ""
        ctype = raw_content_type.split(";")[0].strip().lower()
        if ctype == "multipart/form-data":
            n = int(self.headers.get("Content-Length", 0) or 0)
            if n <= 0:
                return self._send(400, {"ok": False, "msg": "空文件"})
            if n > MEDIA_MAX_BYTES + 1024 * 1024:
                return self._send(413, {"ok": False, "msg": f"文件过大(上限 {MEDIA_MAX_BYTES//1024//1024}MB)"})
            boundary = ""
            for part in raw_content_type.split(";")[1:]:
                key, _, value = part.strip().partition("=")
                if key.lower() == "boundary":
                    boundary = value.strip().strip('"')
                    break
            if not boundary:
                return self._send(400, {"ok": False, "msg": "上传格式无效"})
            body = self.rfile.read(n)
            file_data = None
            file_type = ""
            for part in body.split(("--" + boundary).encode("utf-8")):
                header_blob, separator, payload = part.partition(b"\r\n\r\n")
                if not separator or b'name="file"' not in header_blob:
                    continue
                file_data = payload[:-2] if payload.endswith(b"\r\n") else payload
                header_text = header_blob.decode("utf-8", "replace")
                for line in header_text.split("\r\n"):
                    if line.lower().startswith("content-type:"):
                        file_type = line.split(":", 1)[1].strip().lower()
                    if "filename=" in line and not file_type:
                        filename = line.split("filename=", 1)[1].strip().strip('"')
                        extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
                        file_type = EXT_CONTENT_TYPE.get(extension, "")
                break
            if file_data is None:
                return self._send(400, {"ok": False, "msg": "没有找到上传文件"})
            self.rfile = io.BytesIO(file_data)
            self.headers.replace_header("Content-Length", str(len(file_data)))
            self.headers.replace_header("Content-Type", file_type or "application/octet-stream")
            return self._handle_upload()
        if not (ctype.startswith("audio/") or ctype.startswith("video/")):
            return self._send(400, {"ok": False, "msg": "只支持音频或视频文件"})
        n = int(self.headers.get("Content-Length", 0) or 0)
        if n <= 0:
            return self._send(400, {"ok": False, "msg": "空文件"})
        if n > MEDIA_MAX_BYTES:
            return self._send(413, {"ok": False, "msg": f"文件过大(上限 {MEDIA_MAX_BYTES//1024//1024}MB)"})
        ext = MEDIA_EXT.get(ctype) or ("mp4" if ctype.startswith("video/") else "m4a")
        token = secrets.token_urlsafe(24)
        fname = f"{secrets.token_urlsafe(16)}.{ext}"
        dest = MEDIA_DIR / fname
        kind = "video" if ctype.startswith("video/") else "audio"
        reserve_code, reserve_error = reserve_upload(
            u["open_id"], token, f"/media/{fname}", kind, n
        )
        if reserve_code != 200:
            return self._send(reserve_code, {"ok": False, "msg": reserve_error})
        remaining = n
        try:
            with open(dest, "wb") as f:
                while remaining > 0:
                    chunk = self.rfile.read(min(65536, remaining))
                    if not chunk:
                        break
                    f.write(chunk)
                    remaining -= len(chunk)
        except Exception:
            dest.unlink(missing_ok=True)
            conn = db()
            conn.execute("UPDATE uploads SET status='expired' WHERE token=? AND status='uploading'", (token,))
            conn.commit()
            conn.close()
            return self._send(500, {"ok": False, "msg": "上传失败"})
        if remaining > 0:
            dest.unlink(missing_ok=True)
            conn = db()
            conn.execute("UPDATE uploads SET status='expired' WHERE token=? AND status='uploading'", (token,))
            conn.commit()
            conn.close()
            return self._send(400, {"ok": False, "msg": "上传中断,请重试"})
        conn = db()
        conn.execute("BEGIN IMMEDIATE")
        changed = conn.execute(
            "UPDATE uploads SET status='pending' WHERE token=? AND owner_id=? AND status='uploading'",
            (token, u["open_id"]),
        ).rowcount
        if changed != 1:
            conn.rollback()
            conn.close()
            dest.unlink(missing_ok=True)
            return self._send(500, {"ok": False, "msg": "上传记录确认失败，请重试"})
        insert_audit(conn, u, "上传附件", f"{kind} {fname}")
        conn.commit()
        conn.close()
        return self._send(200, {"ok": True, "token": token, "kind": kind})

    def _serve_media(self, path):
        user = self._user()
        if not user:
            return self._send(403, {"ok": False, "msg": "未登录"})
        if not self._approved(user):
            return self._send(403, {"ok": False, "msg": "账号尚未通过管理员审核"})
        fname = os.path.basename(urllib.parse.unquote(path))
        dest = MEDIA_DIR / fname
        if not fname or not dest.is_file():
            return self._send(404, b"not found", "text/plain")
        conn = db()
        upload = conn.execute("SELECT * FROM uploads WHERE path=?", (f"/media/{fname}",)).fetchone()
        allowed = False
        if upload:
            if upload["status"] == "pending":
                allowed = upload["owner_id"] == user["open_id"] or user["role"] == "admin"
            elif upload["order_id"]:
                order = conn.execute("SELECT * FROM orders WHERE id=?", (upload["order_id"],)).fetchone()
                allowed = bool(order and business.can_view_order(user, order, conn))
        else:
            allowed = user["role"] == "admin"
        conn.close()
        if not allowed:
            return self._send(403, {"ok": False, "msg": "无权查看该附件"})
        ext = fname.rsplit(".", 1)[-1].lower() if "." in fname else ""
        ctype = EXT_CONTENT_TYPE.get(ext, "application/octet-stream")
        with dest.open("rb") as media:
            return self._stream_media(media, dest.stat().st_size, ctype)

    def _stream_media(self, media, size, ctype):
        rng = self.headers.get("Range")
        start, end = 0, size - 1
        partial = False
        if rng and rng.startswith("bytes="):
            try:
                s, _, e = rng[6:].partition("-")
                start = int(s) if s else 0
                end = int(e) if e else size - 1
                end = min(end, size - 1)
                if start > end or start >= size:
                    raise ValueError
                partial = True
            except ValueError:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
        length = end - start + 1
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        self.send_header("Cache-Control", "private, max-age=86400")
        if partial:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if self.command == "HEAD":
            return
        media.seek(start)
        remaining = length
        while remaining > 0:
            chunk = media.read(min(65536, remaining))
            if not chunk:
                break
            self.wfile.write(chunk)
            remaining -= len(chunk)

    # —— GET ——
    def do_GET(self):
        try:
            path = urllib.parse.urlparse(self.path).path
            limit_key = self._rate_key()
            if rate_limited(limit_key, path):
                return self._send(429, {"ok": False, "msg": "请求太频繁,稍后再试"})
            if path in ("/", "/index.html"):
                return self._send(200, (ROOT / "index.html").read_bytes(), "text/html")
            if path == "/order-alert.wav":
                query = urllib.parse.urlsplit(self.path).query
                params = urllib.parse.parse_qs(query, keep_blank_values=True)
                room = params.get("room", ["8"])[0]
                if len(room) > 12 or any(ch not in "0123456789零一二三四五六七八九〇两十百千" for ch in room):
                    return self._send(400, {"ok": False, "msg": "无效房间号"})
                mode = params.get("mode", ["voice"])[0]
                if mode in ("chime", "intro"):
                    clip = classic_chime_wav(1 if mode == "intro" else 3)
                else:
                    voice = "female" if params.get("voice") == ["female"] else "male"
                    clip = order_alert_wav(room, voice, radar=mode == "combo")
                return self._stream_media(io.BytesIO(clip), len(clip), "audio/wav")
            if path == "/vendor/lucide.min.js":
                return self._send(200, (ROOT / "vendor" / "lucide.min.js").read_bytes(), "text/javascript")
            if path == "/manifest.webmanifest":
                return self._send(
                    200,
                    (ROOT / "manifest.webmanifest").read_bytes(),
                    "application/manifest+json",
                )
            if path == "/app-icon.svg":
                return self._send(200, (ROOT / "app-icon.svg").read_bytes(), "image/svg+xml")
            if path in ("/app-icon-180.png", "/app-icon-192.png", "/app-icon-512.png"):
                return self._send(200, (ROOT / path.removeprefix("/")).read_bytes(), "image/png")
            if path == "/favicon.ico":
                return self._send(200, (ROOT / "app-icon-192.png").read_bytes(), "image/png")
            if path == "/api/health":
                try:
                    conn = db()
                    conn.execute("SELECT 1").fetchone()
                    pending = conn.execute(
                        "SELECT COUNT(*) count FROM notification_outbox WHERE status IN ('pending','retry')"
                    ).fetchone()["count"]
                    failed = conn.execute(
                        "SELECT COUNT(*) count FROM notification_outbox WHERE status='failed'"
                    ).fetchone()["count"]
                    sending = conn.execute(
                        "SELECT COUNT(*) count FROM notification_outbox WHERE status='sending'"
                    ).fetchone()["count"]
                    stuck = conn.execute(
                        """SELECT COUNT(*) count FROM notification_outbox
                           WHERE status='sending' AND (claimed_at='' OR claimed_at<=?)""",
                        (business.format_dt(datetime.now() - timedelta(minutes=10)),),
                    ).fetchone()["count"]
                    scheduler = conn.execute(
                        "SELECT updated_at FROM system_health WHERE key='scheduler'"
                    ).fetchone()
                    conn.close()
                    scheduler_time = business.parse_dt(scheduler["updated_at"]) if scheduler else None
                    scheduler_ok = bool(
                        scheduler_time and datetime.now() - scheduler_time <= timedelta(seconds=120)
                    )
                    scheduler_starting = not scheduler_time and time.time() - PROCESS_STARTED <= 120
                    free_mb = shutil.disk_usage(DATA_ROOT).free // 1024 // 1024
                    healthy = (
                        (scheduler_ok or scheduler_starting)
                        and failed == 0
                        and stuck == 0
                        and free_mb >= 250
                    )
                    return self._send(200 if healthy else 503, {
                        "ok": healthy,
                        "version": SERVER_VERSION,
                        "revision": RELEASE_REVISION,
                        "db": "ok",
                        "scheduler": "ok" if scheduler_ok else ("starting" if scheduler_starting else "stale"),
                        "pending": pending,
                        "sending": sending,
                        "stuck": stuck,
                        "failed": failed,
                        "free_mb": free_mb,
                    })
                except Exception:
                    return self._send(503, {"ok": False, "version": SERVER_VERSION, "revision": RELEASE_REVISION, "db": "error"})
            if path.startswith("/media/"):
                return self._serve_media(path)
            if path == "/api/me":
                u = self._user()
                if not u:
                    return self._send(401, {"ok": False, "configured": FEISHU_CONFIGURED,
                                            "test_mode": TEST_MODE,
                                            "msg": "未登录"})
                return self._send(200, {"ok": True, "data": {
                    k: u[k] for k in ("open_id", "name", "avatar", "role")}})
            if path == "/api/app-state":
                u = self._user()
                if not u:
                    return self._send(200, {
                        "ok": True,
                        "authenticated": False,
                        "configured": FEISHU_CONFIGURED,
                        "test_mode": TEST_MODE,
                        "server_version": SERVER_VERSION,
                    })
                return self._send(200, {
                    "ok": True,
                    "authenticated": True,
                    "data": api_state(u),
                })
            if path == "/api/state":
                u = self._user()
                if not u:
                    return self._send(401, {"ok": False, "configured": FEISHU_CONFIGURED,
                                            "test_mode": TEST_MODE,
                                            "msg": "未登录"})
                if not self._approved(u):
                    return self._send(403, {"ok": False, "msg": "账号尚未通过管理员审核"})
                return self._send(200, {"ok": True, "data": api_state(u)})
            if path == "/api/users":
                u = self._user()
                if not u:
                    return self._send(401, {"ok": False, "msg": "未登录"})
                if not self._approved(u):
                    return self._send(403, {"ok": False, "msg": "账号尚未通过管理员审核"})
                code, result = api_users(u)
                if code != 200:
                    return self._send(code, {"ok": False, "msg": result})
                return self._send(200, {"ok": True, "data": result})
            if path == "/api/stats":
                u = self._user()
                if not u:
                    return self._send(401, {"ok": False, "msg": "未登录"})
                if not self._approved(u):
                    return self._send(403, {"ok": False, "msg": "账号尚未通过管理员审核"})
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                code, result = api_stats(u, {k: v[0] for k, v in qs.items()})
                if code != 200:
                    return self._send(code, {"ok": False, "msg": result})
                return self._send(200, {"ok": True, "data": result})
            if path == "/api/order-detail":
                user = self._user()
                if not user or not self._approved(user):
                    return self._send(403, {"ok": False, "msg": "请使用已获准的账号"})
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                order_id = record_id(qs.get("id", [""])[0])
                conn = db()
                try:
                    row = conn.execute("SELECT * FROM orders WHERE id=?", (order_id,)).fetchone()
                    if not row or not business.can_view_order(user, row, conn):
                        return self._send(404, {"ok": False, "msg": "工单不存在或不可见"})
                    order = dict(row)
                    order.pop("booking_hold_id", None)
                    business.attach_transfer_state(conn, [order])
                    business.attach_time_review_state(conn, [order])
                    return self._send(200, {"ok": True, "data": order})
                finally:
                    conn.close()
            if path in ("/api/schedule", "/api/booking-workers"):
                u = self._user()
                if not u:
                    return self._send(401, {"ok": False, "msg": "未登录"})
                if not self._approved(u):
                    return self._send(403, {"ok": False, "msg": "账号尚未通过管理员审核"})
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                handler = SERVICE.booking_workers if path == "/api/booking-workers" else api_schedule
                code, result = handler(u, {k: v[0] for k, v in qs.items()})
                if code != 200:
                    return self._send(code, {"ok": False, "msg": result})
                return self._send(200, {"ok": True, "data": result})
            if path == "/api/audit":
                u = self._user()
                if not u:
                    return self._send(401, {"ok": False, "msg": "未登录"})
                if u["role"] != "admin":
                    return self._send(403, {"ok": False, "msg": "仅管理员可查看审计记录"})
                conn = db()
                amap = alias_map(conn)
                rows = [dict(r) for r in conn.execute(
                    "SELECT ts,open_id,name,action,detail FROM audit ORDER BY id DESC LIMIT 500")]
                for r in rows:
                    if r.get("open_id") and r["open_id"] in amap:
                        r["name"] = amap[r["open_id"]]
                    r.pop("open_id", None)
                conn.close()
                return self._send(200, {"ok": True, "data": rows})
            if path == "/auth/start":
                if TEST_MODE:
                    return self._send(403, "当前为独立测试模式,请使用测试身份入口".encode(), "text/plain")
                if not FEISHU_CONFIGURED:
                    return self._send(503, "飞书应用尚未配置,请先填写 DISPATCH_APP_ID 和 DISPATCH_APP_SECRET".encode(), "text/plain")
                state = secrets.token_urlsafe(16)
                q = urllib.parse.urlencode({
                    "app_id": APP_ID,
                    "redirect_uri": BASE_URL + "/auth/callback",
                    "response_type": "code", "state": state})
                return self._redirect(AUTHORIZE_URL + "?" + q,
                                      cookies=[f"oastate={state}; Path=/; HttpOnly; SameSite=Lax{COOKIE_SECURE}; Max-Age=600"])
            if path == "/auth/callback":
                if not FEISHU_CONFIGURED:
                    return self._send(503, "飞书应用尚未配置".encode(), "text/plain")
                qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                code = (qs.get("code") or [""])[0]
                state = (qs.get("state") or [""])[0]
                if not code or state != self._cookie("oastate"):
                    return self._send(400, "登录校验失败,请回到 App 重试".encode(), "text/plain")
                try:
                    user_tok = oauth_exchange(code)
                    info = fetch_user_info(user_tok)
                except Exception as e:
                    return self._send(502, f"飞书登录失败: {e}".encode(), "text/plain")
                upsert_user(info)
                deny = apply_login_gate(info["open_id"], info["name"])
                if deny:
                    return self._send(403, deny.encode(), "text/plain")
                sid = new_session(info["open_id"])
                audit_log({"open_id": info["open_id"], "name": info["name"]}, "登录", "飞书 OAuth")
                return self._redirect("/", cookies=[
                    f"sid={sid}; Path=/; HttpOnly; SameSite=Lax{COOKIE_SECURE}; Max-Age={SESSION_DAYS*86400}",
                    "oastate=; Path=/; Max-Age=0"])
            if path == "/logout":
                drop_session(self._cookie("sid"))
                return self._redirect("/", cookies=["sid=; Path=/; Max-Age=0"])
            self._send(404, {"ok": False, "msg": "not found"})
        except BrokenPipeError:
            pass
        except Exception as e:
            print(f"[http] GET {self.path} 失败: {e}")
            self._send(500, {"ok": False, "msg": "服务器处理失败"})

    # —— POST ——
    def do_POST(self):
        try:
            path = urllib.parse.urlparse(self.path).path
            limit_key = self._rate_key()
            if rate_limited(limit_key, path):
                return self._send(429, {"ok": False, "msg": "请求太频繁,稍后再试"})
            if path == "/api/upload":
                return self._handle_upload()
            body = self._body()

            if path == "/auth/test":
                if not TEST_MODE:
                    return self._send(404, {"ok": False, "msg": "not found"})
                profile = TEST_PROFILES.get(body.get("profile"))
                if not profile:
                    return self._send(400, {"ok": False, "msg": "非法测试身份"})
                conn = db()
                conn.execute(
                    "UPDATE users SET last_login=? WHERE open_id=?",
                    (now_iso(), profile["open_id"]),
                )
                conn.commit()
                conn.close()
                sid = new_session(profile["open_id"])
                audit_log(profile, "登录", "独立测试模式")
                return self._send(
                    200,
                    {"ok": True},
                    extra_headers={
                        "Set-Cookie": (
                            f"sid={sid}; Path=/; HttpOnly; SameSite=Lax{COOKIE_SECURE}; "
                            f"Max-Age={SESSION_DAYS*86400}"
                        )
                    },
                )

            if path in ("/auth/wechat/session", "/auth/wechat/bind"):
                try:
                    if path == "/auth/wechat/session":
                        code, result = wechat_login(body.get("code"))
                    else:
                        code, result = bind_wechat_account(body.get("code"), body.get("bind_code"))
                except ValueError as error:
                    return self._send(401, {"ok": False, "msg": str(error)})
                except RuntimeError as error:
                    status = 503 if "尚未配置" in str(error) else 502
                    return self._send(status, {"ok": False, "msg": str(error)})
                if code != 200:
                    return self._send(code, {"ok": False, "msg": result})
                payload = {"ok": True, **result}
                return self._send(200, payload)

            if path == "/auth/wechat/logout":
                drop_session(self._session_id())
                return self._send(200, {"ok": True})

            u = self._user()
            if not u:
                return self._send(401, {"ok": False, "msg": "未登录"})
            # 准入门:待审核或禁用账号不能调用业务接口；管理层只读只能读取 GET 数据。
            if not self._approved(u) and path != "/api/claim-admin":
                return self._send(403, {"ok": False, "msg": "账号未获授权或已被禁用，请联系管理员"})
            if path == "/api/wechat/bind-code":
                code, result = create_wechat_bind_code(u)
                if code == 200:
                    return self._send(200, {"ok": True, "data": result})
                return self._send(code, {"ok": False, "msg": result})
            if path == "/api/wechat/unbind":
                code, result = unbind_wechat_account(u, body.get("user_open_id"))
                if code == 200:
                    return self._send(200, {"ok": True})
                return self._send(code, {"ok": False, "msg": result})
            if not self._can_write(u):
                return self._send(403, {"ok": False, "msg": "管理层只读账号只能查看，不能执行修改操作"})

            routes = {
                "/api/claim-admin": do_claim_admin,
                "/api/order": SERVICE.order,
                "/api/duration-review": SERVICE.review_duration,
                "/api/assign": SERVICE.assign,
                "/api/start": SERVICE.start,
                "/api/report-start": SERVICE.report_start,
                "/api/complete": SERVICE.complete,
                "/api/completion-dispute": SERVICE.dispute_completion,
                "/api/time-review-resolve": SERVICE.resolve_time_review,
                "/api/schedule-adjust": do_schedule_adjust,
                "/api/service-profile": do_service_profile,
                "/api/save": do_save,
                "/api/remove": do_remove,
                "/api/setting": do_set_setting,
                "/api/reassign": SERVICE.reassign,
                "/api/cancel-order": SERVICE.cancel,
                "/api/edit-order": SERVICE.edit,
                "/api/transfer": SERVICE.request_transfer,
                "/api/transfer-approve": SERVICE.approve_transfer,
                "/api/transfer-accept": SERVICE.accept_transfer,
                "/api/transfer-withdraw": SERVICE.withdraw_transfer,
                "/api/purge": do_purge,
            }
            fn = routes.get(path)
            if not fn:
                return self._send(404, {"ok": False, "msg": "not found"})
            code, err = fn(u, body)
            if code == 200:
                return self._send(200, {"ok": True})
            return self._send(code, {"ok": False, "msg": err})
        except BrokenPipeError:
            pass
        except (json.JSONDecodeError, ValueError) as e:
            self._send(400, {"ok": False, "msg": str(e) or "请求格式错误"})
        except Exception as e:
            print(f"[http] POST {self.path} 失败: {e}")
            self._send(500, {"ok": False, "msg": "服务器处理失败"})


class DispatchHTTPServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, address, handler_class, max_workers=64):
        self._worker_slots = threading.BoundedSemaphore(max_workers)
        super().__init__(address, handler_class)

    def get_request(self):
        request, address = super().get_request()
        request.settimeout(30)
        return request, address

    def process_request(self, request, client_address):
        if not self._worker_slots.acquire(blocking=False):
            request.close()
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._worker_slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._worker_slots.release()


def configure_logging():
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(LOG_DIR / "dispatch.log", maxBytes=5 * 1024 * 1024, backupCount=10, encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers.clear()
    root.addHandler(handler)


def main():
    configure_logging()
    if DB_PATH.exists() and not TEST_MODE:
        backup_database(force=True)
    init_db()
    stop_event = threading.Event()
    worker = threading.Thread(target=background_loop, args=(stop_event,), daemon=True, name="dispatch-background")
    worker.start()
    print("=" * 52)
    print("灯光派工系统 · 企业级后端")
    print("=" * 52)
    if TEST_MODE:
        print("模式: 独立测试模式")
        print("     测试数据与正式库隔离,飞书登录和通知均不启用")
    elif FEISHU_CONFIGURED:
        print("模式: 飞书登录已启用")
        print(f"     回调: {BASE_URL}/auth/callback (需与飞书后台一致)")
    else:
        print("模式: 等待配置飞书应用")
        print("     请填写 DISPATCH_APP_ID、DISPATCH_APP_SECRET、DISPATCH_BASE_URL 后重启")
    if setting("bootstrap_used") != "1":
        print(f"★ 管理员引导码: {setting('bootstrap_code')}   (登录后点「认领管理员」输入,一次有效)")
    print(f"数据库: {DB_PATH}")
    print(f"监听:  http://{HOST}:{PORT}   (Ctrl+C 停止)")
    print("=" * 52)
    server = DispatchHTTPServer((HOST, PORT), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        stop_event.set()
        server.server_close()


# One continuous 24 kHz Mandarin performance of the room 8 booking announcement.
ROOM_EIGHT_PCM = (
    b"eNosuw1cE1maL1yVVOU7gQQSDBGiAREFBRtRUKCRFrrBQbphBnqVbZgFr3IbdsG12YFd9Co7sC+6yv3BXHSVeWEWXWUHZpARpqEHaWEabKQFmygG"
    b"CCQQAgn5/qqkKqn3pO/r+SUgqUqdes7z/D/OOeUidSQEpUK/hE5D0VAIFAX9LdQIdUOt0D+D9r+gm1A71AP9BVqCtBAGGgG5oDVoHTJDRuhHaAL6"
    b"PWgPoNvgnP8JnQPfsQ+CoGVynPwt+Y9kCXmWTCFjyDBSTO4hBaSEDCLZpMO35rP6fD4WuZuMJk+RX5D/k2wjn5PL5A7JgiKgM9Al6Ab0BPoT9D1k"
    b"AI2A9sCR8AFYBofCe+AQmAYjsBP0RA2tQBvQO/Auh16CNgkNQU9Bb3qh30L/D/Qr6J9Af85CyRAM6chpcpT8HfkV+Rl5jCR9St9zX6fvX3yf+RJ9"
    b"Ip/Ha/Nuel9533vnwfuydwO8ROCTn/lKfb8CR877AslfkJfJYVJPJoC+/QniwYXwf8ALcCjlBqWPskKxUkKp+dQY6h1qHfUBtZJaQi2j4hQONY56"
    b"iTqHTKBtyBT4vBq5gVxCBtBTqIxhZUzQp2jnUR0yRumi6ig98FdQnnfao8cmXe3Oh85Wx6jtro1pLbCp7b22GqvJ1GvSG+UGuaHUiIFXojnZIrGW"
    b"2+x2kSPPGe8qxeTuCM+wR42nej/0/QwqpCQhOtoDxhSrkvtVQIygLlgnahA/kWSHxUlle+Kk4nDV7nTJOXF+yIPgBv4Ub4SdwkKYC/Rwej46QO2g"
    b"vIV/B/dCu8n3XibBc9c41XaFddz8yGjSX9u+p23VJG5cWB9WX1ZPqobVvevjG42bFVvd2xl6wU604ZHxpnnWNulodkmwcne7d4payCkMPidW7Rbu"
    b"HdgnPpx/POzkF2m3U3NPVCZWfyA8Uhcbta86tCPAishxu/2mWaqv0uiVpqXx5aqViLXmdf0moWs23bQXu9X4Lt/nJAI3UCeoGooK/k8fij91d3pS"
    b"vQyQP+/JcOg/4D6EzyjkLHCFXCM7ismndVCOk4Sn1TFogLcuqxOXC95dfpM193a2/pXkh7ezpT88+uHym/rlrC3Y3g2pOOFBuaGFkeeOXPnw958Y"
    b"z+TmXM/CM8gPx1IWT1R/wI9MCJbRsrylTp5pfuuaavK9YOHyG9673iV4Tbqeutm5Q1gjPH8Lh6OLtLOMHpaKc4Mn5Kaw2mgxIBMeIG20JjSOGko9"
    b"Sxmg6mgTzLMsFQ2n/CdZ5Y0l7rqrXOW2zh25Jk8Nr5mWrr2ffpv2VrAwKLcvJr9vV7Qrzqw82sQcleg5/oS4JLxDWhd7O7XsTEphSuHrT1Wnx1LC"
    b"Trad4Bzvix4JaaHOmqI19jXeauRi6Q8vv4PHQ77tnx4Gd9mtmt/KMFW5tuBwtjFItqsttCe8YW+MTLbndlh1aIloJuhJEEOQzV2hyyif+aqIDOIp"
    b"0eyetvbqldpHm62aAm3jZrv63mrryrTSvpanztE82mzclGyWbt7auraduPPIWGAqdoxQhgRxUlyWdGDhEP6B5tTXectF93/+IvuLtKaE7EPWaOHe"
    b"hOC7XrnG++beVMZE8bffPL8wGv3s3wZ/M1IwxXs3vVlhD/apaGOBt8P6ojPjBxKdiZWJ+AdxcYsHZyKaJOFBd7hHGTVQuVtqS9yp2FJqr20P60Tb"
    b"jzab1wk1plHoRk1M67RRqu/VpxqnrZOOaWeyA7W0GlCDegc15BgkxlRjvxnFo5gdIbrwqH3GmMz4xRPHszWfaT6TfVJ2cvuwKvKKdECYyeDZpEvK"
    b"Kelo2tD/bYPP7H9unsj4sXFz0p3C4oTEyIwx14/FfVh4+stM4SkGyJGGA1ek4UEuVESkWpv1+s1rKunSoDzt7YUlrerWVvRP1040DzsDyUVqJSqj"
    b"Or08PAMv9n7niyAeOotBLwmdArRbW3KNXANvNRol3kWeave5vYWRbQdH4ownjWc0n5WdMZ5sO5iwO1fQxluhD2OX1YrvWSOCP70cav3L7ETjd/3T"
    b"kh9MSwJzEiIW3Y/0j0L+8ccnb6caT04dex3P2Y+H3uBNwMWODL1kM1pDqCvWJMp2RS/oI2rIw077PvCJiEbPc2KCMsCc4yDMdXjYk+dsdCqwTk+G"
    b"m2eLNtzaatzUb9ZqMQ2qqQJ5ITHqcQYPCcNlKVG3wfW204xnzoF+hp1MOhAuWQkQMhdhvbV1BfvryyHtwMuh0rHG76QzR16nvS3aqHXreOf2ig8P"
    b"JF5MepEcdrIu5WLSuSP5+42Sat4vIdRRvyPYUK7Wrj5S8lYLVvPUrRrBTrszDuKgC2ghskAh4XxExuhhtCAHfTVYsUMEGs9V6sywZZiKdpi65O3J"
    b"7WvboyCD72mZOom1BK4WcKQzEZz91ENdRxZSj2dTc6MyZxIYMn6wmHUKqfDKDcp3wy+Uw4PPzKPrk+OvQuYFC/XL6p13UIkoJarncHpC4NGpY8eT"
    b"rUmBR3MPloQPCfi0cuKmvcowvTmpEqnsALUebU5uVxmSLe3OHO8JOJO6QDkH/W/on+EblBKKDJb7Ugm1h0c8Jx4STwG+xtsqzKXGcr19K0cjUpUq"
    b"I9YU6jxdI1bN0og1e1OiSg7fPzryYVxe1C++zqOmWkGVD7H2U6VE507a20dj3/zB/N/FA5Kxiukjrz9f6F3K0I9CIyEJsVPHyk6GnWScaDuReyLl"
    b"GMjV8AZ+A1XqqjVVACzEVgZXRleTVeMbom3BjsA87bzrvUM1okNIIUUI36EsoOeZi6wuNINsxovxbe9xaBf00CO3xOpqtdObmKZzg6lGV9oVrSu9"
    b"6wWmEUp+SP7+utiew5WJbSecmYE//6xoMUdzRLZLhxRhhDVxZ3Dl3tT8H9d77v1X55/8lV6xVqVBDZO+seDwmMcn8YzqjMcnU47NJMTF9UWXhNcF"
    b"9sAV9ma9eiN+tX65deXeqnR9VCvYwQyEsdUh9emQKKaV0YSegXZ8l6hRzEzOE3YmbZWcx0fxN9ADKo2i9oybI7Z616s0jZuJGxVrF5aU7ybfa1XR"
    b"Bpu3MJiz/9yR1/Gqo7knuk6d/vSzoup8xomE3XXIuD3VmKHvVmXNVfzZ/XD4d2hf7IvGt4kb7boC07AnPEAVCUb9dFTmF2kpx7qOZB9KOnBub5Sw"
    b"C5WDPE3d7FbVrmIr8FqyClxxK0OPGeSWCOwQdAoV0oV0oAAoKmoKSxWo4Wu4JP0G5S9QJUWHnKdKcdRSvE2oRao8dbKqEVRj8numAl7L0920tyEa"
    b"8e1DU8euH3uRnJ3adYqaW53/IrvrSF3wtLfR6M+YxOX6Vy+HIh/7I5v8El2p0aGWRud+6nVR0gHGifSPnmXUpaiOjsS9OJAewd+dGZhJ6beX68c3"
    b"ClYTlxOX00C2ZaxPg2qe3BaYc9wplBm6jJPAsTJuMJK4xqCOkB5RroDBqgRM+sL32NeNx9uYumJV71KewrQUvypRoivoSsFq/cawscLDoceEJsRe"
    b"THp88kXy45NxH36ZaTzjzCw82rJr0yc3RGua1+uXH/0gGZP0Tz7xPm38DqDOttbyHMtEcMHAvvzjBzNmPhKnLR8/d4RxEJcBxcJfoeY5BTv1G/IV"
    b"psK+eGHpkbJbpd/Ubjfrs8xyVyYlnU0GZPPLAuo457n84JhQwODB1aw9lElcitcAZs2xYJrWFQX4h67UrsavNiqnlb3r81tSE+aoxUuQzF2PY44n"
    b"Vya+ji88eu7IF2mLOS+yoxK7+I3eefuoadQm2BlfvvzC/N+P+ntHa1+nKVFNxVatttGoQ7LD0hNeJHccr/7AGt2x/3HMSFz2IdVunCUhlKZowzTQ"
    b"QSY9E2iO8WV47Z6205zqnMZKsbs4hTJEm+O0CSqFA0IN/0HgVwFjHCM7iWlFyr0ZtvqdeYCuVUAJ3FsdX2YqLiwlqzBNrXZ+a1hXtKPHZgIG9rXE"
    b"L+/vi/Yz7MxHms+q861JIyE6VhsVpwrpNz1VmuaJI3/4t0F4XP/DvXeRi7x30fLa1VJPYXDH/tuHqIcYB1372g4OJC6eCDyKyyb4N5AKYtrzCo/A"
    b"MMOF9dYVvTID1FqOwW5+aM2yZ7j+gQQ5yhwJSA9KCB4StAQi/KaAO0BfXaJ9SkqcpcY8Xby2cyNWLVHWLysU195LlIkbpUAR5ukI3aDFiI7tFh9+"
    b"HDOwzxqdv78hWXz21wWq089k4BtQLkXIHKJMG4vnvU+/+cNvRq69VC8UvOsEuqrg3bSxid21ty52LLbtYMd+f3/FaYsnHsc0iDvY2dQW6HvfNF5s"
    b"8efFmZVrqlYNqHXA+BVmrYMgxpBKpl/NlYhKRFHCpiANv4enY3HorZAA0xtvbQ0C1otYO7OSuGxaurCUBvoLdMdWu65+R22OoayEvDjwOCZG5to3"
    b"sK/ryPHs159yPm44UM07RS+jVjNO0Udt197/ZsTf3/7pzoV772Z/9L6pkiu1TahRYo1uO5h0wBqde3AmQZxGTc2MTwm3Bk7Q38AqMpmQWwY12Mr4"
    b"csFqrFquKQaaqdPc6oj15iML9DHOomAlxLprJGQsOInfwO1hrdDjKJg70QxvNa/7eeUewBZ05cJS79KkqkAr2jbpWw2YoQbDearI7cP3I6P2dezP"
    b"PSgEikt81plYFzzGKERaqAxGsvuyevhFa5/gT7EvjryefhstVy9g8ltrN72cEGt0yWHqoYTYMqCC/PU6kJgewRCs0IPhWm8rjjrmtwAXKcaXY9VV"
    b"Gu02ZhBZbtp5bgblDrOBGw40ZJKYE1IYHB4UxbdyhEwrReKJtsBbpnWmmrdaBapu8n0eqLz+NZ42AsR3fCfHUOVIYWXuIeM69lfLLkZPRTFO9JwF"
    b"PU4r3C1kltD41CSmkry1Nf5KO6AduDV+ZjbtLSa//GZQblpS25P4/EjqIWNM7sGyGPHhjuPbaQ3JjIM9Ig67kprhY3pfuRXGYbV0Sbo0uirYAPln"
    b"zDLrrcPOTh9Jr+QiwgnxOfGVkEqhKrgpaCXgCXsIyfPMm+1biRvdqvhVdGXy/b13yaDH91b9aEjoOneKQEaMUfHQnsPhMdlh/MhnMjKuDGib61mq"
    b"SIR5hzmDctjVrEZr8nv7n7/5g36s/fvOhbS3IfOxb2Z/VGoReuHuhgMvQD40HMg96EwUniI/7Dqi2l0XuEg7Bh+CC7y9ttTNeoDCpUrpevd2q6HC"
    b"fNWSaH9OFCId7KYgTkhHSJRwSNAU1CaoC8zmIug8rrUAjaut0mSsK1fbFZGLFYumpXmALzVANVZs2UEV2D3hQQP7Hse0hY7tzpXJor/MxPOpuV1H"
    b"ZIGAIzku7pCg1du5kTHx8R8vjNqnL7/B5LWvz8zWvjYtlRPZQn7kVFTlPs5+a7TmSNyHXadSjuGywuAVdgd6lvpr6Kq7XO+vHN7qhfVa7aw+wjxq"
    b"6rbYsUmoixkXkBA8Ahzlk6C6YH+PxbwURh9U45Sarm23ai6sR6xVAQzvX+xdkgCE0QJdFqtj6rq3e00jVI34cUzUvpEQ654VKf5Bz9nqfGdmm6yM"
    b"fYf7FXsmKIlLWO+9ezl0+WnW+PiraLl2XjpzYWb0df/WAr1ud0qUKnJgnyx64dDjk19mvk4XHqkMm+BPsWbooCJ9Emv9hglkxL3VxI2sLSbIwV6T"
    b"0sb0ttEWuE+CXMKOENmuFNEdYR1wwpmcRSoPb7e26wZBf4tVj5R5ioJ39sWqlf61R5smfSxwGnk6kz7ZMcSaCg+PcYVdF3XtrZYB7Z//dZ7x5Dlx"
    b"OGAjMqAjJIk5q2+d9T79+TBv6tbcoLx1tmCq/XvBQqp1iseRqiL9SnnxIP7B6/QvM6mpxpiY0AeB2cwYWh1V7Wk1JKvaFVLgK3M03YDngO+3ZLh2"
    b"yAamNRD4kl0Xd8WFuIQzQeFBLYENzJcQzwXyfOvCulaVBUbGn8N5CmDZgONoNWSAPvfqTfoch5DbtTf70FR4HPAtTRHitPs/f/3p45MlomzmFA/n"
    b"XRcdpRVok18+6h981vhd8fznC+aZl98pvi94V+tqCsJlU1FNER1AMXOOz3x0PasuJenASMhIgJiF0yIpqFuqT1PaFxWKCtDjLID7nTuwuRSzQmLW"
    b"kCBF1LKLEerHtQVhIYixkPnfZI1z0BCvvazOWnsEtM69d2lvr70vWB1WF28PGmb1GXqAwzulzhaObE9C7EJYimhuD0NmPInnn/60LiVzF87q4iP8"
    b"KyHnmVL9mdnLT18O8aaOvB5+c2Gm6q/JLy+/mbRM8UrC+ZFtsmXQ44FE1enj2S3pC4f4uxFhH0fM0FDzPGqgRyMXpUug5lWpQE0MGvTGPCeLUskU"
    b"8jkhGvFQ6BTgjilRWVBHAMJMg1KdGcDPmdbtawWrpqVk4M8rFpWrg5o8Xa3JH+VZ0OdoC4kyQpf3t+xB+FFhunDNkdefBv48EHBdJTchOFuoEdcF"
    b"V9gxuXLY+7R54u1s1tyFmeJvZycuzNRvzNEaxC/2MmQD+8Jj0hPOnTKe+TJTdbRadiUkP0DHqmbQyHZr73o7wFM/FmMa/Wa5ftAQa+3H+5BqXjpg"
    b"uiRx5q7roM91wfzgOc5Zaj8+aBnWYUBH3AJ1d+19xeK9d71LTHUjyGPYXL+Toe8EUU51XuKIw/uiq0PbBB1Szd66lJTCc58ZTzZJKrlTopEQ/u4U"
    b"XrO+/pX36eCze1P6H2pfF0z5XWbta4kxlxcV1ibT7K3ct334RfLvP7mdi2cIj/hrQsPvYFfThj01OmyF906hqF29tSbYSN0s3h41xTq/gqdYJby6"
    b"4JZduaExoWRIXEhCsAu4+lEIc00bH21eWIfX0BXTEvMnFXxmRa4hAJI32/rNjUaeSWLMsvMZXWLXvieSjoAmSZx0JuEc8O7kh0l7e3hXQpLESFhh"
    b"8ENrxo8Vfx58lvZd6Q/6H5RTZ/5S/G3iq0ebK/S+XR1S6x4V8MWyJGdmz9mozMCjhZEa8ZOgXN55+nOi1Ghfk4IRTlyOX4XXijaubTca++3RBJ+W"
    b"zY0RVIfydy+GtuwaEI4FqwLD2W1IuXv6/68+OeDmdqBR8xRpQGH2AvV/1aIEzm4cYPpNcyeWzl4MvR+ZIooRDIQ9k2Wn4vnis4wTuaHWwDJJuqQy"
    b"TMNUalnfC/507etrL1tnzTO3xi+Mfj45/KbWFhdwf/e5vQ17cw/eP7qdJj4bl/cs40ocRzohHhKMsKuRq47UTaZCvXDtvQlk9K21XsAlCmON8xIV"
    b"Z/UFdoQs/tTrJHGXeEAYF5DE7CW1js4dnhbVzK/VL/9f1qtfLlYptf4ZvH7zXRtmabfqrUXmUVs26hIK93aEaPh1u/v2XEw6/enXedtpz2ScEHE4"
    b"EsaRcgKmjd3zrBHWSON37d9HTt8aZ4387tsjr9t1cfQrIa6wpL3WaPwDv67+Oi8qE//A70HuCId4I2iFh9DJV/oXJ9+jK43KUYDP8YDFym0mvAlV"
    b"caL4KaKOEB14+VURP7iDbaSKcKlNbpjc1m/2r+WBSNsXE5cr1mbXb22BHN25ajHZ4m0Pra0WibHCzqflhwj3zgAeUu1u2fP4pOazOKAySGlMqHXP"
    b"9fCWPS6uwhgyb/9z4je8qf5p5dTbv/xmZB6wS7k+iu4SDoRp9ibEqo72pN3Off2pM3MmoXLfQthYcAvnCbXZNb/Vu+TnBSbwFNNKwQahSzVqHTYS"
    b"p3Vx2wT5IV1iHdCdd4QJwS2BLuYpag7ebVHvTG7DW37XhQIF2KhUqHlaqb7KkGpUmqQ2nk1k6Tc/MsbqTDYjfSTEKEnhVQpdYQP7ojKjfnE7N//4"
    b"QNiKtCkiaW+H9BQ6qFFOvRyqfa6c4k3NTrBGfjNy+UXzjxJnCa9J0rLnfiTIjeOFpzWf9ZzVnLp9SLanSywLvMHqgLotRRv2xYJ37cC53VoDGatp"
    b"NRRbctwz8FFGCW+CXwKwujC4LAgXAP7kxTDewCZ3v7lop0ZXsQUU/Zp8BVtRro5vKHSDhl5TkbnVUmRPdaKOWtu82e/IeHgMb0LcwM/mzu0qk1R/"
    b"cDv39KfPMvqi46SV+57JZiKui0wu05J/zu/aSwXIFXj8NyMh37Z/X7o5B/xfbqgrLB/48rCTx7N7zqZ/dO5ItWxG4hJOcIeQRM/kdiuoL3Qla025"
    b"mqx6tJmnKzcVuJ77wlGEuch7EPwA4B4f+BMNv4RHsjvobF+sMwLgXI1uGvj/W2uDK/KVblXElnqn0Rhhltrm7VqXwJPjHrV1mtU7FVuwuQtG+HXB"
    b"c4wbPMCwUuPJuLyyM/nH0yPaAPvdj2yKqOZVWToXYl/cm5L8UP8qcjpr/NHY4F+bf8QsDEZTEFDCUmu08MhYyu8/+TIzFziVnvDF0BiBmLUEFdiu"
    b"bRer6oHuH10tVqFA+WeZMcDp+dBZWgKHDMgFCs8YkBl4jt8XmMLj0L3wJFHlqLIUmMZ3gM4H2CJSTarGN+yg93JDqyHC3G2psEc7ciw5huTteG33"
    b"9k17B1XDRbgPOCki4d7X8ZyP4/J+/4k1KS5u4VDJYT+Lnqc365t/7J9u/948k/adZCzxm7d/af9+fDnRbmW0CaLCGg7cPypOu56Vm3M8+/HJnsPP"
    b"ZAvCLqbPe9WSoyl493b2wox55idfpqzVEsabmAYFrlsi3Hs/UhV5bq8rrExyRxjFPUBpd6KG3vVSJVPR+Lb5R+387I/X3sevPtpUmppdsC+ceod+"
    b"lpXA6WI20P8dLnWC+9HEqi+rxzcEO92OVKwBTmExQq/EfZHW8bHxzIvsX3+0nfb45MWk5f1DgmhvgTbt7firxu86J9/+hTXy9i+N3917BxQSAaIW"
    b"bo0uPLqQyvn4959wPh75EP8AlyUEl9GleLThkXL2x/FXvKmX352Z7VxAV9QbSlMxMUWrFiBhM0DVXAf6sW9PTCjAChYTEjmKtysAuqgXtPPF85ff"
    b"fL5QsdioVGrVZgXWAaXQGphJ3LKAc/xKbglS7pM4ow3qjX7AsOgKGOGddqeOusA1Bk1FlYEsPv1pdX5cnjNzIbXspOYIKa2kiyzxq6Ovr72s+itQ"
    b"st/45xdnf4zWdHqa2OESzv6ZhNfpnI9zc2SfnE73s1KJ6BRd4ozYYiqOvE77Lmu8+NvBv6KzvHegcg3PPTitLnhF6trXcKAspu3g9aiecJcwhfXc"
    b"68+2ijXlu1tzrbNnZo+8FizkKW4Bh4AZGrEkKsLM5s4EzAXKAjsCvmJr0LveVCvQhxq/Hiqer5LDa0B9eRroiwKNeGCfOK063/r5ctHt3C8zE1Lu"
    b"HxUeidqXzu40pym9b/Q/XJhp/75i2h/XyfeCnT2whnsO8PKVuKljCSnitNwT6QkyoCwWef8ET1v1wOd8vvDoB8X3469uzWHygtVJkLV/44uj54LK"
    b"F4fnynDZub2LQIcY2dko6s2zKrV6Zf+iemFQHrk4/Vb5Lg0g7ayeaZ33DFCS0GrGIgvh3uFmM1tofOT/+ARYu1Wwk7WVoylWmZYSl6XrFWsmvceX"
    b"K1gMZYTyASbeTv0679cFv/oZnrF9OPfg4xigXIQuOsCutUG58l0VQGX/HFEvcCYwdgqtFI5I70f63RvjYO7Bi9HXoxJ2D3BHKEV2JlBVw2rAWW87"
    b"gY8GfK8e3+HZHhJP0CkWGfAkqEus2p2wW7ZLx8unP4FbXTmW+p1WTevKoHxQXvAO1IWyc2Nyu9MswD4j/xdZRo/ii3kT3D7OA8ancKdXjg87b9pT"
    b"jeMb81vzW7Va+9ZNc6lRqb1pVlgniWzmSEjS3qnwO8JF4EkfnxxIHEicSajbnSSu210SniSeCaijpFqVpnF7qTPWyXNl2eNtw9h3ZCGSDZipKShG"
    b"sCjwz4mkB/GD8wNUtF/CGe4qh9SmBCq2WQ+86EasTm6osV51xHqu+/5KllAv0Yz0MjbOKqE9ofwPXwSW4VI4580mfSM4FtWkboq2i3b8LDZpkbvt"
    b"nmg3FZ6jzlCUPj10gFJOFHlgQoR32nMcWuBrG62g3h3lOA+XYDVYM9B7GbY/QBq6Ec0iHyCV3PyQNsGUKDusOhQJq9xXuS8mdAR4JSSMIeAA165j"
    b"jaBjtAZ6JOUg1EgUuFuJ85Q7aBsthlaCLNAzOTG8Bv4Qb4FpBT0NhXd8Wneyu9E6rNNuX9uONiRbeKZ+80Nrra0G2yTyqVaqhlqHFPiu+74mJT6P"
    b"twibtkqspVbCaNLzTCD+O0DRG54CFE41tjqY3mlo0pePaCAT8S3cQG1haMlZG9Mzj9dj82aebdpZvyPYwRzzRC/Oc6V6FmERrvb8PZzOFqLtRCV0"
    b"De7iarhzgardhcEItzBYJ2LIooCi4O9ukjwIBl5OMrfrAVAXGrSQJkRtvickDnV6w3y50DqMUDnU/aiRnsRUIQ8Yc4wASiYSjgxQuuAKL+q+iXU7"
    b"aqwZNrkjwjy+k7hTYPKv1lY5GrFJt8Db6+2Du+hD1LtEK36dlHhzfPEu2Gyy2c2z+ma9HTAfvDVoEJgLbKXWaMdf4SnyK6qOEkNpgYpxIx0XLKBF"
    b"9kZnvCvaUWF/7+l2t2PtHrklC/uUrHWbCBnUSTYTuO+d7zw46xQ1k9PDU3HK0Cign86Jr4tcQuuuaqDx86WFu8WiKyGLvPyAOs4cI4VWiXahVXgV"
    b"0e9N9F4nD8Ax1DZkByYpLko+agXskM3UUe9ARyk3vVfxF75S7zAWa0UthJVnKrC1O+ft5banjnZPsyveNUfmU1DfbV+BuxS76SGceVgjcJfNpgxb"
    b"qpPplOqbTYOWmyD/Ur2NnlLrTSKDDPT9O1kIYlpHYu5W6LdwH1SA95p4rj9AsCfZQTgz8FhPBRbrpPt+S9rxlyDKVso34P1n5BPqABpHvwDDPg31"
    b"KMJhp4jIgDmGNbBNkBA8Fd61dyBsMTQ9SCdaDJUBj/4EfMYjUaKMKqT+g+9riISjiR0oFPkKPUurZhnZlYAJs+l11ExGIeMO+hJ+had64l057giv"
    b"3kkYy003zahl1tRulVvGzXYz6tA785x6rBwf9eo9m14UtuOol0LJ8zz0FHjtuBQftip0BSbMMukosFUZUMs9bY5hgWqkfOmzE+dJAZbjPo/+K/nc"
    b"W2FPdlx199unjTx3FS6wF7vTIB7+0FrkKaM/YNQhbcg/+BqYMYwWRh9ngHuJ84w0ov7ZhvSgttCBsCjgrlKAuz4nbhD7tbkssJAyhJShdch/QRGe"
    b"f/DBPrkvjTxDLtIuMWIYE0yA5tyOgAGuGFRmB8WKbJOxmMKptk9apo15uvGdclMvuFPM0m9PtrQ6UCKZZMDb3ptEqq+BEkF6fBIQDaVJb81xixyo"
    b"4dGmfat7u1evdcB2/z22WzGiDhlDarx18Bj1lW+OUuWt8hZS5j1aS7wLfKNh0PLcw0GTHY+M8/iHvqsEkzRDM3C5O8OW7J1j5NNfwufpdZwFbniA"
    b"bFflPtmettDr4QNhTREvDsxEXNyzEvIkqI13FuD6A9q/Q+3eq64ch8h9nLxBOQQpiWokm3mJwwmI4VmBbitj5/Ka2Ddop9BC5FtYjd20w3bMMAj0"
    b"2uS2YMevMa9tg7x08Vx656QrEYsnbpGnkDaKgKj11hIKTOLpduitIuAU+s2EtR74s8ntSUe/HcaeezHHU0etm+qbQ57QI7ypWK271BNvizfVE1dd"
    b"qEFhHLa2OgSY3ZOIzdpaLdFuF2XYI3fLaGOMSmYMK3NX3x6NuHB35b64uLFYVWTSgaQDTRFR+yrD6nbPBK3QK+kpVBlF6SKssVa1Oc/a6GQSlbCb"
    b"jIR7WDMBD4I5IWUSgFRBOC8hcIDbwS6BirAch8Q4q5dsNq/Prmet+Wez/eMiAVhZhBH4A+QOc5G6Qr1BYzBczCaS8NS6eQB1JMbOHf0mBnijcbNW"
    b"m7w9v4UaSp1KWyp209uEzkGtjgwvn3adfOXtx1rd3Y5uBxPLMWTYCmwKZ7elV2/fQh2FlELqWUoZ+44wW2iUXI+qTAw8Kj4ceNSaNBIXF5e/v3Lf"
    b"wD6XMJtbRpH6YE+q9a5JbwTcZiw1FjtivdPeO8yVgDZBkjgduG7rrr5d4QCBp3g9CNUX4VGbky1FZkxTsZasurcq2CjeHgeKOx5gKuZqxQspR2nV"
    b"yAyahBopEIQRwb7nQKdnASz18+awzj/Oo9p72lqT0lRu+1eywC2xVmASgolluJtdrY5ZW4Q5y84ztevGgccutTZuqncIZ+LOvL2Q0sUdEiRxdaI2"
    b"4JNIoFXOnepLuhKXGV9yeCx2LBaXMQSFHLqPcNYTnSDzBcDXaLcJnd1e4PtbuI3xJMAK7qM6tGXPub0X90yFy3Zp+D3Iz3xSwm4vthRoL6uLVdKl"
    b"+uU89aAmA4xSsiXeJnXp4AFmNesGK5zdxmKwUmjh9P1oI6G2J+7k6fx7XK6p4ldbV+xrF9YbNx9tFm+jFp5L7pq3D3svIb24yRaNV0Hj9m4LoZvV"
    b"F2/rlX7NcmGdZ+th9LDSAxiCuT2Vib//5PSnhafxjOtZZSfjPtScYhws3K3h3iXq7eodAfBlZ1YqFuuXI9ZqtSJLr5vDbhDHhGYDXf44Rnik7WAJ"
    b"UGpkSBLzM8gMZbhbDRVbrSudC4KFxrfxq+qNaYAGsTqRBSPOUznsah4CONbFrOS28VIY59FU6KHnobVZr92WbLarCXWj0r7ov1bpZgSoRKm+c6fA"
    b"hTnKAXLwXEWY2j7szDD1rvdvXViSLl1Wd+70MWS0EfqEeCxWlnQ960rJL8rHijWfHc/+Oi/wNBkni+4ImMdi1dHyW3MV09pvBZOfTxZMFbzr3Bj2"
    b"nGUtCNsORiUeT+5Jy04lPww7GRd3PYoTcglR23MM14CT1c7Xv6qY9s9h33vXvza7LtgpdcYTJNrGGxL456Qv7sIFA9wn7DFGHNqMM4FCF2zY14rB"
    b"ePhnWk1L08rx5XZ1rXbWJLJIASfWOGdNxY5WMBJ5Vr9fqJKXGr8hCxl9e5L2kiF1saDHJYf/4XhF8C/x/PSP/HtWrsRd3AVGYVn/Q+N3L4cGn3X+"
    b"KfrZkeexL7xvxjda3SWii9FTxwpP//6T3Bz/XqiyMwkpDQcqhXoy3iTX1C8Pv1F8f2tcMqb9Fvvr5wvdqnJ9rLXUKaQgXFxQJpkK50iNkqYgIX+C"
    b"W0lnUKVEq8XvgHuXzqxIlybfT75PA96wfzFibVRbv8PUJYIaI8B7jmHYKtqOWOs1Fbs49ClRhzQuLvDoxaSv84J/uVb+7O+ifqH5jJq7kJpyrO1g"
    b"pbCWTN0clJtnWv8y+OzlT/tzEr+J/mvW3OjquL2PMxR6PYqMq0z0O8kX2V9mtp3IPgTUZOAc43tfhFmw0b+YNYfO1r8KmY+WT763r5VuYgaeS0qO"
    b"0XJ5uYKyIA2fIcgVXApc5IlZMUi9t91pssVacwxMXby2aCNPzVSb1qXrpvXSTXhLqa3YInRSfbQhGqB9ub5AC2+1amb15e4mtEc0E4HL0iN6Dr9O"
    b"j/rFF18E/3K5KP2jvqTcEy+SSw6XSTJhpVY7Hzltn/58cvybl0PFA9HPfvdtxo+j2ixsjIYLKsOSDgwkUlPxjC8zt9PuH70YHSfViS5xTiHDWPG2"
    b"clWhsC9OvlcoHilHV0WqWi1qqLeb8AGIg4zRMhnZAP1xoDWqWZXMOHo+nOgtIvREM97ubLZNG2N117aztu5pB4GfAeeuxq/yVmtX+9fSlPXL48sS"
    b"pVyTg2fzR6Ti8JY9sujM+F/97NnfcS5+Bvp/MakyMf94X1LSgT7OrKlicfR17WvtfOKr+fGKP1f8OWv8yOuM9Sx7hLeFWsllhDZFZB/iHG9Ivn+U"
    b"euh6FC6bAbkxxbMiRR6FVWoa35nc7t9K/qkiG43+9STMMelKxp/5zpOTvgjvsDcB2k/pog4hBygnyBovQj6hlFGGSBFR60Id8bY867i5fqdWq1Df"
    b"WvPfw+DK4Ip9EZNPv+1fnFbOmvJRsahv15UQzd78/dmpDX/z7O8ufq46vXz8/tGUY/5dWxqxxKfeiFysklcAn9k6OzshGSsdM89gK/EmnnvUG44O"
    b"scqCOqS5B6/EGWOi9l3cMyEWi8aC6wIX6EBNATVTYOu1Jdql4PXU1YyPEr1EATHqdZAtlDtUF8wD/XzovOsqcDd6mt1y0OO7Nr1zE+/3fUfKfSI8"
    b"y6P3YHgxcBJK26ABVMRGskq5aloalMe+KZ7Pmpt+O75zDW4KKOQMCW6HXY/69UdffLFWfv/nmlOLJx6fHEuJ+7D6gyhhr+vWmn3Rvx6Y8ePL7/Rj"
    b"ipFvnte+LlYNW8F1ybMMMa9HlB4hPkzGvTjwTJYA2FwVqOPJGBfIeFestdE4bJRY423djghPMdlCLaRVMzTMDvYUD+H3cfi0E2Q9UMRPgepKBGxn"
    b"Bxk/D3xDM7iPV+5pTwHxLz4ddJaaj0zAH/iq3LW2DFONrkoTq2YqLr+pfX0ENPvitDEJjmL2IBN81e7HMYs5LaXbXxjPXPmQmtqSTn547lT2ofPc"
    b"YWuyyr8uf2HJ+ybtu9a/SMawvw7KH23O21vdf/RN0c5zF4Qv9hpjFg/GyMIlqmAGz8guYS0iKE5YHxmjDRXmURvhLCZCISGSxOzjGAHTjwVf8e9z"
    b"5SL0ZTLR8xCoDYHZvqUAGc9USzYz9EXmDFsr8Evt3hlKE53DzmbeoBkpWb48j9551TKsY6ovLH2+IPlB/0PIfPG8dAkoGCIG6ULzQ57J4uLKzowV"
    b"f1co+0RzKv0j8kNxWkIKP1JDL7elbvavjS9LwZlp33lfpH13ZrZ3Saovdqk9QoDLDdwHwXN7XPtyZbnAMdzhkvQ52nmUwOuBOujcUfjdtMPk/sI3"
    b"hAyxHgSKRR0hXeInknCgV8qCSHYPIsdbgTOtMii1yao05bSyYk29IdU3GuWWPKcU/xYqQzvoYlYDU0fLpn7tS/VUOWBzni5PnbgcLS/9AZ4TLHy+"
    b"kKfo3LlL7AdObEoUte9xzMGMqF+kFHI+Fqd1nfoijXP8+rHl/R0BjRhT92gzYq1RqVCMvjbPXJiJfVO7Or7TiNV4PvHxGVOs/IC5XbfDusR1gZXc"
    b"CWY1/EfgpiXOR8Z6UM05lmlrlasA/w3ZxujiX9x1f3dJ+BRoHVLZnpjQXIGY9Z8+prPeXGXo3wKjobywlKeQr+Ro1DtXLaM2CfaQMEDhdCPbyilh"
    b"NaBd8DNfBnAuUlP/VqxautT4NmT+7ez8HCa/906hNtn41BKAdflS/87R33+SUvh13ut048m6FGdiU8KzDzqkDXStY1hXoEU18doL6/0AIyoW9cp2"
    b"XRGGQAXeo5SzDBIVMq2BDIGG2UT5NdTr1lv9XnMc6KH6nQrzvD3a/TG5H5li1QWrdt+PvB7Fj2yKaIqIkY1Ih0K7+CVII5ZqVe9c+2mFoncpGeCy"
    b"SNW/ZTLdtMe7lO4icg6xMvgcI/sJvYHSQSYT8S7MMqtHNRFrpqWKxbS36oXu+eE3/YvylUlVs0lIbRNECeNCGg4sHqz+wHgm8Oecj/uSZhLIOP8O"
    b"iKQD2cIeao6jXD++U2oUmOWGWm3ppp9Rq1x2aIraD+UjlxCbN8zXQ/mKctc9b8eAgr62bdLP6tt14Cwzz/XK1wEypRLozg5pSpT/W5f3JwEFKdyL"
    b"h5YFLbIayUQ7aqjR2bemN6XrTHWyKhaoDr/KZ3omiQryd9AU8HQjaAOaBr33TDszbFJTrE69IVK1rjAV/p0Y197717LbFQWrjZvtunrzYaguMDd0"
    b"SpQSzjg4sG8gMTcnNyc7VXMkLi48Jn+/+HBfdFwIzur3PsSYHqW72611FFv8vgED2rMfq3L1uoq85e5xu8TZCvSOCeR8vV9/72AGqV60nWOYdr4g"
    b"NegiYL07XETI362KrIsti5mKStp7PTwlXCN2Cb8KKKRJvCJHp7nVkAXu6x5g66ytW1vDuioDqD57nkdJ/MLX7+3Hn7pHgVebdqKOHEuNLnWTqR5d"
    b"jVgTqbLW5oFu9e/j4a0mq0o3JUbgEixDSKUwYXfLrqYI6iHO/tuppz/91c+206ISnYlXgOvSHLkYnSSu4wSQsPfVTzMMdqCcoy2NRpNt2CnArjq0"
    b"jm4i1llri3ao7VL9+Eb/VvG2fat/S7st19jXhnUPncfgG8BNlfCi+CshTRFtB8WH62L9OVgtiwL1Vxg8xBqj9OMPgfOUGxS6rC07UCVFO4+MhFH+"
    b"04yI3IW67Z4qXO+8a0u1ZtgybJ3mYaNChwL+b17PWPe/X1YPqy+sK9SX1YD9NVWaa9sK4NmmrUdpOtFAmFC8vD/34PUo4alfFxjPdJ0Sp71IFh7J"
    b"jI9K9O89P8/NpxI+O4G5CWeNNcI8bO20Y26UULrV9jxnrIewdjtG3cCravwrIY+UjUqeVrsdC5A4eTva8YK8wcgMfBDcI0LCVJFlMQ0H/Hd2Pbxu"
    b"NyO0MHiB24LEe58Sv/aVemM9TKzbobBGOzB3FV6Ot7qUtnbrqCnLzLTeNPtX2m5t+Xesx2vjtRFbBdrpTT3wm62aaHBHeuBkosF9+Z9cyFi/tQZU"
    b"w1aNrnPnKo5wr0ifyQb2vUg+dyT/+LnP/Hvrj2c/y3iRXBcLkHB/maRaUMLywp9Dz71V+HtcQDTBLVQVcokWQ6vxlrsSPTXWPF33NryVpxYsHHkd"
    b"Ml/6g3qhYBXTRGwBZrKveQfoDfwe0UgIEpYdFi5JCa8M04n6AlWBZUFd/AmgNwsD+Zw4dgxvivckAOflsy8hrYQag+0R5lqTVO/f4z6/Bq8R6unN"
    b"PJ0C6E25AdSFAQOKM2JLrhnfKNoYXfVjaPJ7/86G+FUCuJ544EfrNzL0AI/Nze7zXF34lbiGA11HGpIXDm2nvf4Uz+85ezy7LsU/V9+xXxV5cU/h"
    b"7pmgbP5XAUY2AtRjH2OA2cKIojNocdQMl8Q4uR2/ylT49yxde18l757P+FG9wFSUbsoNqOWuKwefJ15DlSiOnELK6NWsCeYCNy5ggnuHK+ROAPxP"
    b"2J25hyG7DfJoJiiJj/NkHIReCOW4r4JKztAn7pj08cA795sHLf3mbgtgM6varDf616rtgE3ti4PyaHnaW+U7hcK/B0mwUaUp3i4H3j7e5F9HndUT"
    b"un4w3oQu3lVIa4pYOBQXdw7kKOOE7JPlIv/c/9d5had7DvvnQDTipqBCgPQjAWPBjFA89OKuBnGKaIGrYZJsHOiJRqdJj64Mv4Hnxl+1fz/6uuCd"
    b"dIm3Or7RrMcMeiPTCtvv2mZtAuyuS+QoANVUARC+jGxgjgSshCyEnds7EzETURiZK1sI69sVI5hhN9B/B0f7ivFmV6xz2Fngfor/H99xKMfXCbg5"
    b"0VwE9Ouw+t6qnwWm306/5b3zP/eRuGxfa1f759gVul69f7bk0SYKVNWF9foN9caotkanMM7bb3qAugtvOHARuNTrWVGZzsxzp/z6vCV+Kmpg3/1I"
    b"f0+aIvqip6KuA4TPPhQewzjYsX9uT8uuO9w7aDL+ELiaGpC3NTrUIDBXWdrBvUissLkRjDWqyVpLXK4A2nj6rX3Rv39Ev9m5c9OeQwiplUArqQAv"
    b"C+kxNCFVBP3MxySS8WnPKPG35AFKCU0G3IeL2cPoQC3+J4k8hDMCq3LneVC81vu/oTbKAqUO0VHGwWe9OOaOdzdiV93luIiQEl/6/gf50HcWvFK9"
    b"hKcUa3VUgGiXg3gn+lcSHHJXqqcYnya+8E2SbOgReZMsIj/wEUB3q/EqvACPICTeDe8B0gD1UY/SWoBGMbITOGOcKC7CjQKZGMUd4A7xEgK7+OlB"
    b"Y8FRwihhXXA4cKucgCRuE1vMSmIiTBXjPPMsK5z9FbuMnc9uY51nknQZ7RRSSAmDun2t3odEDVEE+moCSNAKrtnvqXWXYsVA6csd0Y55e6K91zZq"
    b"U9pA9YIG202g93fBX0ZtzbZa8PL/bvrpc9gOFOlPR0XYi+w37Z12tb3YMemocca7ul2JWCdmB5GZBG3U/dR91Y2657F+jMBGgfK+SfyjD4Kq4Q6K"
    b"kZqNttBc9BuMNoYKtBuMOcYCM51dx9Fw839aW24TPAniBxcGJwTPBKUH4YL0oCbQZoISgh8EI8JK4YJwAETCv4YexdfxEG4cO4mZT59B+xANNY46"
    b"QMmmDMExcB40QSaT/+i76b1JVOH1Hsxd61ZgRZjWFQ+4ctiZ6px0oI4Ie4Ft2qoAHMOz6cHPWGu3pRU0kaXTDByEKcPEMxWY7poSzZ3mYovWwrSm"
    b"Wh9ah62EtQBExb9eFOtUOLWuZPdDz3vcRMx7r/sE5D3yI+g/oH+GTkGhUAxUDv03JIST4E/hH+DdlAHgENuQbJRBs9LK6F30BTqfEcNIYVxiFDJm"
    b"6HH0BzQxbQA9D5TKACqjqWhP6H0gPousFbaQ6+K28XQ8nLfIq+a5uEncQs4TNs5KYQ0wG0BbAHkwxEoHmfCETbIzOS2cOo6Mkw/ypIfRQM+kIaiO"
    b"qqJ8A/8b1E3+0bfmLfA+J+KJWlztafdEeF6B+KgxAZbhKnV2OzqBmpRY7eZR07Qx1eifHfZjuMRYalQYC0yjIB715nGzfxbyKojWpEUCYqe02e2p"
    b"zmZXKaiehx41jnp3+aSkkXwJ/SscRHlAOUUdoK5QjdQ5ahs1iTpDuUNJogRRYijnKT0UDeU89Q61mlpH7aE+oXZQ86kLlBTKH+BsGIN00AuoB1qF"
    b"DsA3YBK+QwkH5yNINTKHxKEj6FnaGE1H8z+3gIDoVdJn6GLGWUYPI4oJND4rjj3C5nMSQBxIEJV09iKrhLXATGKOgWMWwNFJdB2tmraAclAhYqRM"
    b"wQZoH9RAGnzlwBs89FZ5i71F3mSvHVRsHoHh/YDD43HC89zTCdpD8NP/W6OnxpPnSfXEghzrdue4pW6eWwTeo0EFqEH+i9zFoCaY4PM8T4Xnpmfa"
    b"Y/fw8GhchL8H31HjkXhMbiU44hV4h8H/sjzDngKcRyiJTu9p37BvH/lbMg5EgA7/HD4PXoVwHbwAZ1OegKhxQCSrQcx0VA5iBHHLpOKUCRDrB5QR"
    b"yhwFAfVQRm2hPqCCnAO/8UHUm0BcZeBVTRmj4JRscM4clYGkIPlIJhKDcJAFcPxZKkIdoXSBKwxRpsBxQ+A7FylWCp8aTuWAHBoAY1dCiaMEUJbg"
    b"B/DfwgdgKzQB/Qm6Df0NFA9xIDDmZBf59+Rh8kffdV+075W3xhvtVRPtRCmRBVoOUQ5+HyU2CYE31VvvHfWyQcSf+jgAH/+F7CS/Id+Q0+TvyX8i"
    b"j5FrvkZfrA/zzoPx6PbeBEc3e59617xS3y98X/q+8GWBT4N9u3wCn9476e30ZniZ3nlimJgH2FoAzgnz3fS5fL8kVWQY9E/Q76Eh6GtIAVFgJhjr"
    b"bWgD0kMy+N/gIVgIvMcKpYFajTSA2gT1SBsneXiip5MYJO9Q2kB8HsDXfU7ffZIOD4A776L8EoJ9Zt8ANELNpFXSqxkMGumb97wHGaEn1uEeaq2P"
    b"ibVjduIonAK+L4VhgWKxUk8kUB0ukHkMhO3Te+qJHN+kd4Oc97YCfE52GylP2OHsMVo4Re+ZdLzHq0GP1T4T0ehF8f+CF5FA8jTgGgVW4H6Fax0O"
    b"yEpRY7W2u+4xpJbII/MDGpiLlDYK7CkCjpTBCg+wMgaom77/gOJg1GukTlDVQPS6fBEg/8ooCKiYEarJPUzM0E/69NBKQD1Raq3A0gGTPMcvw15f"
    b"Bi6CxCRM3CVMpmJ8gGL2kfQUZBr/Fr7qbvfeYOhYeb5S6037cwwPLfehlgWmjpcH9MgE0xiAUFtdKg7AaZqOFQqb1s+D2tU66hhTiAyZBC7/DhcX"
    b"KDA10cYadVcZXHQVow8WAsyrZj2gFe3IHUniaGLe3EBP9ElNSZSPYHDlcCkUYT5P7eO0MSTOUBio9Z0k5p9gp+8SIgGofJeo4+TyRJY6BotUqPOc"
    b"DUw+J4soZFwm1TvVlGwmg5HPjnWmbsLEDVa9fY7BYedh09ZZ/Qw1SvgR/Mo9gRa7Aa67FriTvhjaMxlsjjbks+9QCGueNRBKD6jjPNrMUyRxk/g5"
    b"eELwH8lp4LiMlC5+qRXzOhNX6IJJoIt3K01yPCpMxYlV80yoodM8E8SQVeGpm3azhitmtbo2CR2Nv7sOyTDd2jqFnIdGSRWjaGfSlbnrCfuq5SsK"
    b"gS0KJt3tOkYog4dqrr2fEC+GogaJ8yilBHZxC2k53rbQAleeLpo8Df093EabEH8M3/VNG+WWKV4hg0T1vt71ac8D4LHqaLHOG0gMi2l9wGiS1O+0"
    b"6wqRaW8mLUpY6mxXiHkl4XqjyVRr+y30BL2BnGcO8UZtRRvnuTneRPtdfIrXhlQZVLSWQCutStMAt4U2ryvd5d7UzanwgX1VmlJlWdCU6NZWDn5d"
    b"JHfNm+cY4RK516Q/RSYh8xiNPCceQVs1WVvGIOuuYWsdo4yauHERqmTW25sC7sD9dg3/v6H41W4fLltg1i8nOyr3jWpjdddFqsAmdquFcM4EqO1a"
    b"Sxn7SkiRL9Hcb5cYr4TowufNt7auSF/4+teAXuIcg2kQ6n0Ln2eWOkfxOPZMkMLIdJax49BOs8KaxMzmjrBvmgvcH8EpVJh4QGlghlK17k47A+5C"
    b"efgZ+Dw30Syy8Dnnme+8WkeNB+FKoHlMhtjISSLZfYc+F5hlb3W1ujCXDjgdER7vtiK97nZyjFYXHO1Ifo8gDIGM0cAX2Mv1mYCTZmB+4AMycacb"
    b"MlIbCT6CI2JWhV29YAx4IuGg3d5412WY9HVbekRG9rAxwj5ADw9KVj3HB/YNsebNzz3Jlgjfz2E+hSF4wJBsZhE4RbCTECwWVRHx2q/QFFGFJ3E5"
    b"m3o/cpevaAO1qALbeHJHDv5VgALUXDh6B60WrKCNmz2sX5ERYFwaDnzFlq/EkysBVfhNczWCC6669Jt3UL1zBU2J6oGkSzJOJbd/rdQ4EzG2exA4"
    b"v+8hibGJ3SSpsfYTd32dWKPzAe0otQ8pYVURsHmG0ibQoCJimrxq0XsGhBieaj3LagoqMOlgDf+hU7naw6sLvrAe7eUHxrAEnptYO5Fov0TjAE8x"
    b"FjhsLHiH4hd3RQl/B7Vqam24ID+g16thPvTygDOpwWJoMbyHznj3ivQaNKsvRKp5V10ZLmNQlaNizRU2JCCckeQE6n8KoyNkkRexZdJHhXECinYG"
    b"NaFIDE8AtHlm4BNI4GmjpHrOo1lYDLLIGtQobfkh4nDMLdiRePo9UXQrp5La6ugHZ5eEtwRqHVXuo5QYVobtc/LvYaClqODvyFlqhedvSAaDwfrA"
    b"l4PD5lbDeZQMuQ/1b3XxF4TDWB2laKfXdZY1QE3g1Dgr7Ahfx2I6n7pX0FDqHFzIuQC3OtqJLqgXv8GaYWPuZlOxJSH4LAL7WpAKLMtb7sNZLbSH"
    b"zmK3htvuawRsUcgYoBfjg+QwwWG70GyKKhgl3s6W+wojX7nHzSpOB6XZxsQa+JcCe11XHd/AcWyJUeFkUAmohaInFM4MV7mvh0YGRJDzHr8zbeM9"
    b"CJ60lAPXN7/FYCVReTYjO4Y1b0+DRZZem5jRESByXFbrndlAI12iyHb9p+/COoxZacWuXtdfyQtwNHA/Q5AULyXuQufJq16TTeJxccW880wrOUGf"
    b"o8UgXwV08ftoHegEd47DYXPYZ1kjQIH1BfrXc6+EcEJyebnAM+OsKGYKK1fACWhid/Hrgif4I3QNM44tRLrBqDcSKqTG0+ttJ2pNiTvl7q9JKf7K"
    b"W2BT6Iq3pwHS9tpKrXKNeoOpeGTMZMzbKxZ71yPsmKZdMWrLsGXZSzfzgOeMWMtxVKLA8W9muG7a1TsZrmZ9qlVAJFsKbHdgni3HMG8mrHwaDBXY"
    b"lKuPjF/Be33/L5nNFIuqQ0vCXfs69k+JqnlCfjVvgSlDrIFTwHtSD20fbjhQGPli7+2wXFnH/qS9TyTXw5P2tuxZCJuJcO17sTc9In+/LHomYir8"
    b"SkgH+wZ8A3lAjaHAcAN0AzlKewN3eq46gN825anRlXvvrr1HV+bXmLo8tV45uz6+4d9TPayL1lxWVyx2LkiUVZp2daxavZOnm97074nxP5k9v1Wj"
    b"a9Wkva1aYeqU2vGdRPu0FdXU6JpteVb/00jl+nur+s0aXbQBM9Rv5Onadbe2qixjnOtRiwcHEhNSSg5n7kkPkNFksJVaF9whXThkTTp36stM/3M8"
    b"6QnpCbcPJR3IPXj7kH+nRXiMLHrxoOZI9QczCVPHUo4tHJqJmNv1FXuvb9YWb9JaCvA/Q23IWVoDJQBK9EiMqCZ+NVr+drYVtNrXl9/cexe/Oqma"
    b"BX3u1as3alezfpqFb3zbrtAru1W3tgYNsz95KIVV5Gg15OmG1QoFoa7fGFajmvGdu6aIrXL9XVP9TvK2f1+/f2UvfvXMSv/itfedG3pjDBIj4Ec2"
    b"JBeenjqWHpEtzGbGAQU78f+x9DZQTWZrmmj+/39IIIEQSCBAjCYlKFKEKrCQU9AFHqUPdEO1cg/cRq/SB6axWrkH7qBLWQN30FbmQg/aymrooZyS"
    b"aZimGKEPnKY4wimoQhQUNAYSSCAEEsj/z5d8Sb67t2eKZa1Va7HKb+/9/jzPu9/32ezbEplCcML2+e2if/nKdGbyC1b241OLmejJqFNQr6MwY1o1"
    b"rKAdy1SJjj8/2Z4pOt57pExaCFZ1KXzT2+doORDbLrnbkIzQQxSgNMfT3aItsg5ZM6+ceD3zEvaj/mmaT78p3b63J9wX71YZxPox3dA6yFaGcrMU"
    b"fLHZWwNY9F3AoPVuowOeH4hL6ydeN70eWFG9+ebNrQ8NOpWxaE9sU5MXxd3HfFnPT9KOFfP89G5OOhOsKmFY0S7ulfrTiOAc2jNX866oaz+fzq34"
    b"Et5rTKb3J1uEgO+LnsugPoLoOOyd7RcVxmkYXLwWqfHBCk+dQ2+XWu9tDa0vvT39jqyD83nI4creN0bw7e8HVmZeVq0UvO3Rpmzh9/JsbbZvXWuH"
    b"HdZH5lv7BYDdFrjBaR627XZs27e7PlYduw5hZdC6qzC1bMAJrZBRap1kbhzp/mwxk5U9rcqMyRVmxhhSa8UuhURZkVqY1JlUdkSQrE6el9cqJ9Ob"
    b"c1l/Vnt2Ne/2p7fl/aKrUZ1RrFgDYPMioY4rYnQSy0j+yJC7w73mXPFAzlh5YNxpe9e1JF2seaVYG1qf2VnYHTPd27plyDEIDZzNlp25ffDF7ibA"
    b"t4VOu9WzB62lap9j5wBP4DtgP2OX6ZG5A3w/f2dkT2hAdMC2Nkq1C7sSopJ/TlaYgZ7sPcJLHU4SJPcn95+oVdan5adg0u74/OhJKS8hXYrGyxSi"
    b"49Dyb4M/mar2lOaE9pTOpHlJWawkupYqDg0FrL4hN6zactw9Pn1gAulxPbTrzXBiu2WDs/lUT9ZBi4dToDkf2vQ5hrxd5DDHO+QfQUoCdOSmn++p"
    b"9DS5Wzxa2LdpnjByNnu0bfqh9Rp9l05hwm95tvSbdGPB9lNbP/W2cDhpOKlZpYlvFVVLukE8ajx5+9N9YMGYVCmrT0Rl0wmtySypPG3jiOi46Di8"
    b"Zyw7Mi+fl2eqyo4YUjXxGr6IUk18H2lDrC6rDSqP0C1D1ppdWC9v0+O3hoBNp+zd2+sxFm31aC+vd4H4VLd1bytk7DHatzu2Sy1Sq9YmdJq9Xf4i"
    b"pMHf41tzDoEo7dnL2a/cGTDA6evy93MferQqY9YO3nOV2MipF2Cx3bJBSetR2jHaZ825g6e7P4s6JTgB+woKk/qTJ2MnYy3CQSErdlXQGK+Jv59o"
    b"kVSk2pQS5XdK2A1lSCgWPIsWsGep+2G9f84ptYp3Rz5W9Yyrp0EsebSpAjHDuvvInGFuMmstYhveUWDX29tsfcDzzPs5+2vADqbMHdYOK7w7mrDA"
    b"Om3LQcOhHt5VWsrN9/aMOy07Nbs5+12HQmdPCCNX00QMV9R0THe8SPKdMj0dBZGi8eTrDJty8Ph3yu5jhtT2FF6CSVQt5MV0c54xm1kGmpLxgJ0f"
    b"TePXRj8QiIT50X7BlbjJ2GfRs7xznGbaE+LjSFawyDPj6LACz9+t3JkzVBmKtvBgf0NGOG8OJ64GnAuuDHeJt8Bf7qf7VD6r73vvimfO+723BdhJ"
    b"lueSe8JFdzU4RxxGR5ajA6ySY2+y5zj7PLDe1IL8gHACVYFLoezI/419gj9FIBH+Ed9IaCeaiN2kasogZZxSTbvDuMFcZHayHrBn2SiHxNPwn0Vn"
    b"xsgF9eAHdrn2xsITSQen8afKYm20BPzM8jqjMC6LW8+WsfKZs3QerZ8K+CjZQnwAfgYJfvz/BGz/KvafAa+vCleGJtCRYEkAjwz5rT6hV+9uc/U5"
    b"8mzGgyHr3L7eXLM7A6J8jmFlq2iLs3la36a36hf0U5u3DN8YtcByxkwLu0V7sCOlxpbiaAP5YcFXgxQFhaGhcAxunEAiX6VcpeUyJEyMaWLDOviz"
    b"6GLBvFAXKxA1xueLeQnFiSLJoKRMOgl+yqQs6bzEnyiH/YLic/Gd4FygtZE+rs7EE/AqovK5JvYwq5bZSj9P66V2UlhkjJhLNOFLcGosLjIQ+hAs"
    b"CAz557yVnpBrANh8ja3r0G69ZlnZ45hLTPbtgm0zWM3U5gLIBfB2AXagkHVrukebOeCcYc27bwcx1f3vG627DoUT1tzbfCqEHiwKzYV/wv4XfpDI"
    b"IlsoF+ksJondzm3kPwExVRfbKjoHVkRKhKu5Lr2StJx0JUkGoutyUmFSr7RaIk/kJTTGq0W62Hkh9JRxvpIv4BVGNUcVRqGcYnYFq505yDDRYX3L"
    b"RrVQZBQ1eZqoJlhxn2PksAesqwugxwKQqUI2xeElK+xm4ZhbdlTGka2mTRiH4NR+qZauLQU/UGmHrBPrm8BZDW0rTGumKTOcnQL52V7iNDs5boU3"
    b"5KMDO/wQ/CG0Ei7AuPhiogFY33laI4PHmmUXfuw3fiDojb0gGo9vThBJ4KrUyUrZcxkqg/fR+SnPZUqZC6wuF6zuGTgxuLpVAS8G5dP401E6bjqX"
    b"xhlm9YJ1tdIraGpqBcCcd0idxFnCLfwj7NtwCC0NjiAcsK4h903nJXvXIR/EAuH+I7N4t2UnZIQTSUVb5SA+nwY/UEtmDaxJrOds3tuaM2iNlcAC"
    b"ERPI/XtwXrrhsNw+45hzhlx9HrFP758K2FF3+DuMje8ndJJkFB1VyXjCGuQ8iZJEjwrKYl1x3fG8BHkiVLoq/HhSLhC3ZUk6aa/UIllNnE54JlZ+"
    b"nCkWCaEFNvLVAMNPclGOkvOAbWDZmBqGny6g5wIfU1MBgiePkwqJRwlc/A1sJzwQkqKXAgN+sW/Ew3F3OYscWnBuHcAWc/angGeRgTWGjHTjLbDG"
    b"OpA94J3vvS148y3d5u/MgJVZwbqg3hn5cAIwfY8jz9UEYk6TXxGgB4VoW+iHcCTyFjdM4JHU5HkQMUbpZUw1e54zyYXRojlmVJAeOxw3CzxNIl4U"
    b"VyQ8TjCAP4vifDGcVYHrui0kCdrBuqBvXY2ygfO6w5llF4O1PWFVsGQsHbOWOc84D1ZZT++k3aAqKU9IauIw3o79ZWQlVI5OBVQIjH1Fnm9dQudD"
    b"ex5AI0tWLcC3K3tT5oVd8W6DaWYna2dpG96CFoB/83cqd4w7DaYuU95uuXllj26Bd07GA+SQY69zmAHrqfQMeDP8WhBFFtCO8JfYv+HOEGgkE3mW"
    b"2grWJwDr+1McMcT4wfquxKlFcI66VtwO1oWCvNQI1jYrcsXpQOyoFtYLnsTYomujNcDbWnkG4GuL3BtcCXee0wg4jujjaodZGBNlwPvHM1Q/uZOE"
    b"ES7i/4CJIw0h40evW/OmeEpddcDvGsDqSi2wLwne+/btDG1PGOc+nt+jzfLNpo9nuAIs8xsQRyp3Skw1INsJ96+BFZIP82yX7CPgDPGeLpA3SgIF"
    b"KBJqiESwv8dLiC4SSiHR5xnNLCVHFmXitUfXC1ixnXH9Ik38M3ByhoT6xNFE/8ef0URSYkWCDay2G6xzOQ4DWdkPYmQmsNBx4HcXeE/ASZaBFSo5"
    b"9ezOj97XD7yPRNWRG0mzBCa+CvshrAp9G7QiUuB5doDDRhwZ9jHgexOWW/t1e+XmvN0SU9ZOwTbU3ssx3APZD64PKmPpgedVGUqNHSBOjpk45rq9"
    b"PylYiG1L9gYQVSo933ul/h4EHxxAFeG/i/yAKfGLwPsqgH02MipYjZzhKA3fEGMRDgPvs4mLgfeVSXXA/yBm6gSxEgPRkwUiyn2wylqwxgsiWdx1"
    b"EFXgVBG00TucQbAyGvDAqyBC2bjQF3kgI9iYBhpG1If4yID/mq/DXxrM88G7kVKf0SG1w/k5LUBLE0bEBPXIhrYX9FCZaE0396Hjbd/qwApkQvA2"
    b"dEGfslVqXNq27tIBRnlqE9ua7Asgu+EdfE+H/y7SEQihfZEz2C38PKmTcoN6nsZiytkmNi+qEayrDGQ2DZwrSixMapTxUnPlvUeGFS7wA//94iic"
    b"8fID/FombRfPC5/ENAJ2LWfnMmS0fno3Yxzk/DLuBYBExjmLTDl9lswip8D+bl+RR4XMAfZf6UGcXSAegG8DONu+3gZystkA9Y4evS9/b1xdeLf0"
    b"tmi55eXS7Ngfb/009frecs4HmOHE+sqdNpcxmEuDMxKL3FWA9u4nGlIBg0nJF9eKy2Jt0Z1Rgxw1m0dzEZ6APGAglBGmKYOMTpYhalBYGCeLyxeL"
    b"JIDJHZ1WDR6H+j635fVpj1NRGeTXJB6NNo/rCFR5Oe6QrcCasvfI3ANQ6FMb2Xs3+LvIIDZIrCahxKsUA6WMXIgfCA/4jZ4uZ8tBFcB99u0BQ40e"
    b"Toi3vSt4+82b0++qVqyvupZmXs687Fq69cG+Dbsp5gAK7nCXh010gahdPA0yEip7cTQ/87vPbZ+3ZxZmXFFUpMrTUBkpEXbf0BgXyc+Ip0jdhB9x"
    b"adgDIkZ9QrMwMO44xxA1K7qShMrqwe8WJ3bGPRBA+8K4amoHanTozWMmvVlvHtqe+9gfmbEJ+5+b3DW+S4HKoBUdxrMJy4RTRBouJawIADznKjms"
    b"21szdWzDzmP7esHbd4B9Pn11eZG8dG/5xOuqlVSNcUe432YL2TL8DHwru190IbnsSK5cffT5SdHpyS9+U9hYkJm7mHnhRAXgvqufsI7ki+U8HRMF"
    b"GMNFqyA9wL7HXoaYGIn8APz3KNXCULMXubwYkmCSm8lS0kj0Zlo7+Se8PdAAuCDg5DtPd4e2hYYGHZx5n9npO1hxICDnGx0N3qFAUdiOzWF1Iavv"
    b"GkB8Y84luxHwgsodqKs09wHOW5pXtFrPlmdvys1HpKFUXC1zNdGmzM9szSHmydT1WaLTj78UnNEARqk+2hg/DzhBc4ycbSNvYHMBe+A4lk4GXwoy"
    b"Eok+ypYLeAm8hHpBRYyG74KKZLx0Jj1yyT1kXdlrMBl3QHZ/f+K1A7DH8JtUTdYG7OWCs8v8A6srBanyTrhGPDOeERB/9faBfXgeHk0DYPlWwDZT"
    b"NXB1JYdD9jHnKUJmTK/0xdHe7PlPFzM3stECTQnsKU//wnRiA7CTebk8jZfQykunThJsOBI5l5ZOPUIqw3JJN5g0kCsNUa3saRqPBk6Hd4ejxIOd"
    b"OYRsqeHQePCNsfx9+A2cMF7Zyts17lQZ+nbq9ugua5AeqULzkCn/UCArWBXIcKssRVv69/r3nPcTb8hLpT+Xz19epGvhvK7ULw2Mk8qYIHafOlbQ"
    b"mT+svqIezcrOeV4Q9eWw2qUoi5Xzerm5gKcUss4Ty1FheJpkiOqNfRIjYNu4cEZfnjasuC2pZ4NvB7G0ldpPwHtyDKffwToNfktogBUExRpZ17Hd"
    b"ZqsCGXnM2eWtCY/iXPhBnDSw5uxz1Dme2oBlb0KdGO3PsNMUehiMe1a92DdKVjKK6aMCteic7Ipa9pWvsDf7dUbr0Y89myc1x2jxGPVvsL/B7tBa"
    b"eef4BlYz7TxjnL+clKnKVPUniyQywBHbUypSXXFn8WRni6PPcdcxZX+6u/COvDTxZmYDv3cXYDPI6wacE0g4Mk7cxmp8c84agNPJgC1OGC+v3/oA"
    b"I3KbXrquWLO+Ur2ha8d0nM2Rj+x6ybqOt3G7OZksSbSO2xtbfZyYN/9p97H8lMcgT5QdKcw4d6w5wcQ20evZyvhCgOI64zJjMmPuJ7oUsPZiEXbz"
    b"z/EhJkqPzaVBvba5fY8D3nnr7UPbYzpwpg5r8FKoxjcEOKnVZnaqfF3OlL2VLaiMBlXGOGah4bQe5Pv9FceKQ2W5tzWigTpZsBO8ZYPz3qMxHuAj"
    b"Jmo1qZ6t4ah5htRzn0V96VJ3ZtyW9wLsrDk2rTIl86JqyTeI5xmZMVhsrlDAa+RjsfK06+mdGTSZX4ACNrEq6IyTRJPDj8xQSQA5bPFw/Bl2+7Zx"
    b"56nNiHwV6cVqkCzHJfs114ynz3HJOrTdpUvZUllSHBO2S1bE1LKTsjdlL/FCBb0x3Yimb3XijXGV8/70uzrNhEURRhkoA6qAzQt7jzTnyr4aPG06"
    b"0Z8sF4xzYE9cq6iY/RP+H3GDlNrodjEqg9iYl9qsajzZD37rCWuUKMNXE46QJ8k1vqVtOOcy4XKGTdQj5GuhIqQp0IotEm6iKte9vaVtunFo274t"
    b"1pdqRzR0o+IwBWkKZwUbvApng9Pq0ruttpadsTVYsYNKDU2v+asjmhrbE9rjhP7k/mSZ4kqSPO32p8cKsnNy5fNCATUQKSMNRxliFqMbOZLoakmt"
    b"Ej0JYig43W6ZP+3F0cepy1EZfql1ZM948AMyCbhhnk/smgguk9qZxcC//hHf5ltzTtik1hQQd6pWVkB2BEjmoM2mtY0BVv8SZRGvkhrCdZ5b+236"
    b"Wx/K33+9OvW69OMsOX81a6PEJLUaHRLqKIiHrCONYG8MLB7LJoY15s642mgbrKTHzstXP7n/iQxk++vphlOdGY9TbwsF9HbiDeb1WE18JysU+niD"
    b"S5QLKlJrxSJGIX4h1BNsCiD+FEcBsMRSI9QFyzBPGO9tzeyMOCaC+Ag9CL7RaNV3bI+ZxkDc5GzObNjXOZtVBrOhfBOqy0Ftky7gO3SAYOz+cc6V"
    b"pGfiQUlhnIgBO3uh1mH3seey2uhZnjyxPs2fRpPlSi4kq4/CzClPE4jyuc1RJlHvEX9aN3+eFAqu+YVhjEuLXwR5UYcZ0VLkEkpHFIcD+1LrzAHf"
    b"IXbBaildC20UcBuQB7N2Zjasev2mceceyP55uxAf/0n/jg/wFVR/qdPAmhOcRcoKN8ZfUXTLRtOeievpjXyo+9SaPJzUGI/ybwtvyyXKZpXmmExB"
    b"/KQse/90xanHqf08FrmbIALrqk+DGketPNhxVRg3Ke3m97MLaRkhsxdxdlg5m/ite3sAtflLQuXulb05A2cT0amMT3etuxNGyIx7tDMbUPOZY35k"
    b"vrd3eVu6nqoZWCn9+exSF8jcxlVE12MM2SwMV9J3yv7kc7Ky2EUq4ApCQ4IuFt4kdCblyq+nV5ySZ104oTlmU0Lli8KkVcED9h2Gn42B87//Cazn"
    b"5afoYvOZOoAO/QRXRBq5jY0EQz6Vr87T4b4EJ6kRvfsRiMd0LdQiBPht8/K2cP/entSqN1cZoJoS7LGs06QCD1asKdZgPVu6DnXNzIDT8w+uklxx"
    b"AC3DShCzKcyiwhvWzqRhBVQRqE+TKaBiGSrDpKgM6jjmp8gTXXFXwE9hUvXx9kyodAwQHaeTJKeTQF7uBixwOcrG/BRfFLT6ntqWrMgh32HeV5hK"
    b"jaf1MxtdOqEhb3dg/+nuzM6CHuK0vo91vTVd3RasqYj1wMe1tz4o1nq0Yn0X2MOqfSs6ySwWrCamSyVcOa6fPEjCyGXApjIT5iXAs+W35f3JLKkr"
    b"riyWBNj2oCRdKk+ECl7p0isKsKcZk+kvkm8LddxFbmfUs+hF8XXpdAKc+L7IjiesfcSasFtvwrXiCFk6tnsAKxGDr4M5ek0Hp8DqwClf3q7Z5Zi/"
    b"MULGBnurH23SjTW7c/sLuwVWOkCocNpX63tAtlGfMR+wXbS7CCdg9heFACdjVHOK2QKwM2oeWAd9ljpLr+Zo+O3RzVHn+FD10RUHdXCeywypgJkJ"
    b"+nnFPItQGT8IcKk8rT2FJS2MexatZJwnLOIn8b2ECmIAV0ZAQlNoSvAm+Pa+gwUbx95wqLXl2Qb221zXkCZ/U6DHpbWs7Hm2tMYp85xhzrBkXXMa"
    b"D2p2Q0ahs3LnqT4LeFXDYYujBvath4QonCisdFhtnI+1yLnAh2BTqC4swd3H/SMGmaWEWk/tprRTxxkmgG2G46YTpgGbJCXmi02AOS+K5YmY9Lac"
    b"BfAoL7VMOi9pTnDF+QUglnF1TBltmHaKoiZrKALSE5KL9BC14n4bqfIPRfoiGag+QI1keQYCNUiB+1LAeLCwO+fMAjwpb3fKvARyT54tZCw13tov"
    b"NfbtFFhndpa2pda5feE+YMLWLAecla4B/Grt0Lxvt4ptgA34YUWqA1WgA2hGBAl9gjnwZ6gC+ir9KiszShLNil0GTFDykRNKxMr4dvFqoiD5QrIr"
    b"qUxqkeikV+KmP1aeaqPzAeMHdsaHt57djHZqL/MBfZnWSiwjP2G1En8A8VSBGiMo6WW4y/tvuBZHQaAKXQF/v3GnHC1wT1iuWezbHdZLgSWrdF28"
    b"uwAsp2338jbUys2zPbSTTTAPmJ1VzlLLkrVur8O64gnZ2mxwxl0RagOnWB4wB8ThVzh9+AaxHvCOYZqOORxVEfUkajF6GmCSQWA7vbG0+EbAgAfB"
    b"jk8nSMRQN0skZMXOitJjTaJB4SxvVWADSAfqTQA7pOdzNYz/iaMx6ql3SBrCeUaBXxx8Fr3gq0Mqw2Lb914+8r3/ZmjM1BX4ZWTCKAb2oLJwAEYY"
    b"01XtDwVgp/o1C2KS2vFbgKtYb+1X7ZdaVBbAiz0zByEfx99knrIXoFI7PBm6z4h8GZkKPwynYWR0mlRNWAnNEwV0wOApdxjt0ZPcdsA/6gWL0byY"
    b"aYBXqoWyOAngkNMJAlG9IFf4LPo6QFkYdzpqnHODK+DpuOc41Yxxjou1THtGLGRdpTWh1UQehUeZZq14/j0ySJo56Cc+xA1Zq/Yngg+IIR/wAYeG"
    b"0mWqc3STxkx5yFCA78kw5+xrEatvzTTnbLJ79np8Wq3W0ga8Bx8aAkhTbJvxzOLaXJ6tJj8Xa/M1uTMCdn8JLi9Y5ZwI/TvOhRsJI6E7lGkaPSwM"
    b"68iDHD89nniHUcEa5ExHyelKhiFmVFDMnmWvCjT8YoGSA9XBujk2cWEUxlyMvshepdP4nVEGWj3hBlfHPUVUcpw4lM+iFlKeUByYn90XuhSykCpi"
    b"BlAh2oS2eCZji4LGg7+KkJ1/jVMSJiw8Ygdq3fXTszyA+xy8xZrsa7qrhDaAymt8ni2Vq5dYAphPnyMHIGSocjhLbXLPgTUbD0rQtcCUucVTE9SC"
    b"HNzju8i+GUC8T0glKD2kIzSEOvEX2Sbq92g/tZ7dTi1koaRa5nTURfYgiFciRjVtPB6qOYooF0SdcQC7x/Qyl6Mgr59lFwvU1BuEVp4kupV3h9FN"
    b"klG64/810uTOj85lWHEsXCfFRB3Ed/lnCS8BXleTqyLdjKKtOscDgdbY41rxPDJfEFXtI7oKVs2uWH8Ft0oWGu7tBfBiG36vl+rRtOnbgrtha4Ss"
    b"y3HWOYbC5kCPsRTEOq1PFX5qM3s7UBIxFuzBA6KfWuUv9cGe6ImQNOBnLzJvECapEuo4aQ+7w8mM6WTVE9S8iqh08mJ0OxPlG2JctMwoP7WYh/Jn"
    b"2TJaN22c382/wU0iPGF1JsHXKoaTjmE2qpr3W9xWpDa6nzzgNRF6kGK2hnFrH3E68DZqLXHMdJU158/bbWYNWZfcd4MtB03hIk+RR+pfshZ5GgKz"
    b"5JwP9m1ZnHHnlqEUsduRQ3F4CddweDf41Gb1oQS7VeVrJT50VzpCoQx0LrCMzyUWBeecT0jF7AHvXQTwSlItHuM+g8yfl4p30aoZOqqN2c2plqip"
    b"I0HA9QXjxGrOE9Y4v56cy1iOm8VLuGeoowIdtZuh5B/FV5DuMDrQqyQ0vsa3SHwZEtFchKzwHc5Tm9aiZqMcsslEmI4aAKxEx/XsDThRxq0P4/FT"
    b"7qGpioTmmIY1ZgTOnXcz2t4hhyOeaVqpUfUGkxIIjkW+R8c8q+sL8miVO0ZPhv8G9VpwCn3AXrILA8bgHVJ2pCU0FeAHG/lXaff2YA+IAu2mnacV"
    b"k3VUGqeR08ioCtfC7m6ujtjOfS6b5Qm9s9SKhG7GNEtHFTFY3F6mLVpCiuAwKQ+n8J6iFMZ9i7xEHyf8R+xfce3Ua7422yi7EF+CImgDKvaZyLXk"
    b"Lt2cF41vMvdYUCIddxkDLMK3ZC0N0sMuFl07tflDOM/G4nLcM78XejGp6s3YYY1tDvjXJPECbmqzBcmPngrMbCyTxvnAawI1IXJgmfYw4kEbGQZW"
    b"iVdGWo46RfoBgVpDp/H3E0XCthCNURZL4z+gd0YtigV0C4eUKKcWU8fjaRwbdzgK8A3WVVI/OLticjenmdIKbNFPXcOVoMX0RWaDv+VgAHWxrgV7"
    b"LHdI/LCLprVMbbqiOOiIZsnez244THGgpAnLytYltypSTLCvl5jEIbolY3PClgUyTqnx69WLxLbgzI54N544c1AQ0vCB53iGAnRfk1kVtHEleKnf"
    b"T88VruDakFn6OMfCqSX/BW5V0CpqpbfyRhPH+TZxRQI4gdjCqHE+K7Y5ZlY0nLSY0sg/RSmLRfndnHN8JQOgEFq7uJC1gohwk0ytr8ZmI6vZGf4q"
    b"Q0nIgscDnNfjqiCBbG7Yj5QaL2830lb27m01eIvpa6Z//sOQVYiWHI5oYA8PyN07kI3rNxGTylUWawwZHQ8IC7YRR6VD7PN4evGsWBO9KqJmy6Ia"
    b"GWXMfuoy5YHAxFsF+1sNkNFiikuhk1qErckiCdQCnE7IT4E9LFeSwPfF8YDFdnOgDgzImMCjV9lnSFkhBqEqkOcjH1YelJjs62ZnU6DD+tA94DWC"
    b"L+GvSrfbXCAn/GQ2eIIgU78D7M9zeVGxVqOHE8ENpo63VSt9B0YPhv/PkWGCi9bOlbpLtXRjgbsQ3xlFk/UeGRQK2IYYmG1J7G6GhmOI6RddUewf"
    b"dymupz8/eVvemvxc1hmnZLTyKlI7M17kZOf0nwBfHSOJFnFO0c4A7NjJamV3czDqtXApkofc20vZqtHDaZamTVhF4h9AhVzAK35+NH9vWQWw/sIu"
    b"1FltMo+Z7i0/fYVfHlmAtaKO2Y63QucwsZpkkZw71klrcCKAPSEmL/5F8mJmWTaWXvyJ5thwUq0Yi62ImQR4KFf++BTsOpn84sKZ7Jz7n0xKZ3lq"
    b"6lXWdentTzvzZWr05IujhqgCdCiwAHDJ3eDPkTisCm0JQg2HmZ1bH6pWzi7x537/w7uls7qZHfv2DECYMy//+Q/i6fCLocWqlTWdwqQ1Qj3lnA/6"
    b"+aIZ7c+c9/gtj+dZdHtmdg5gEFwENe979jpZ7SnNquK85wVf5k9+UZzXmeFSzEtsXA1fkLxxpPiTK+r+M5NfrOZtZAuSBfQub4/vGVUtgkxJc8wV"
    b"V0t9ierd5v0J49I2vBcaM12zqFwd9hGAg8fWOPP/MFkzXT6PX67Rw5qyfRvR9a2eXcr5ae4nxyKcY83YtOpr9Pr3Ta+12svbN52TZMB41K8znsvO"
    b"8T/BkVE5m5danNf7Z4+/FJ1ezZNnmU6gJ6uPC5JdcShAYOpkqAMC6xu9R9rFrXS7n++o83QT5exnH/Wl2zGoCXvNQjb1GEtMcKL7G6N4t/Jg7TBn"
    b"X7/5pz0seHt5/RujyqK1lFqmzCHjWR1kQiOamY0a/dJ2+ab+/cI7IWDKc35drO1zXyF6sldazLbahM7rsVGnXuf/9peyrxpPDh5vPCkCVgeweIyS"
    b"Ns7pjR2OG/3I1qHHyFicQM2ufhPvmCWoQTyq5syFQ5YMc6nF41hxiG3C/b6dUmPWTtdhkafHd9czdginl1M1Q+taY8Oh3d7iqHJmHZBNjzah7u3I"
    b"Ft0I39aA3lGqnTLjkccJ8N2H1hxeqo6rOCywqqlXFK05rD/LLr7+RW/2hRP3P5mXTydg5EuhX+DvMCa5V+KgxvMzMY0PEBViB/zLeKB3l0bGKRU0"
    b"a0jorfOseZvcZC/fkWG2b9u3q/ZTHBn+JvQgMhEE+dUKO5bgTmYdSO1CJ+yUuGap2eXvSLc54Av170+8Xllue1e589K/KC7O++0vm3M3jig5UqvW"
    b"IqLI0+Y//U0hVIgwnTh2sjCjVjmclM+8jf0YmcSbCL2AdQpE80JDzDArK/jIbNwBLOpwxkOMGBGxC3Fe8tNDX2C7kTykxQE7w1TGygOO+1eYnGoi"
    b"ZoWKPB1W4T6cdk5xjIF9AHtubjLn7TaZFaY2falW9WZo8d3So/f8nayIPK3iy+zi3ux5OUoBVhO0CL9T0j77Ml/zGexmqzjVmWFTnovPpaUT2vEb"
    b"4YzQAk5N7acL2BoOj/bSD2/OMuxim8dR4iyAqkOHWch5goxmI9/Cr6EjDr0Z1lb07gF0GeCyqUiXf8In9kndUAlVa8nbNRsyNrM2mjarAP9+tDm0"
    b"rnrz9FXR8ul3HLOAPpnuK/wyX3CCJY2LwNdv/GnPT9o+l6mvp19PR0/6sqJOSZTPoscpr/BTIWgtDf6s4DpmIA1SJsJFjpJDwBycKteCqxTYPWK6"
    b"ZOfjbjAlXBpHwvwv+BYkBekJzgXqgqO4cORuiI9MIJdCfZF/xA2ga07EdFrPed+w9s0bWB+Fb2yBOPi65+em123vcpwm0f082Ve0z2zK5qhL4TJm"
    b"fdpG9v285tzCjGHFd8qKU1BrMFdu4xpInlCOdwJwFNgTq/XZcREMWo3YRnaanUWeITtiytjM283z8Wgf3x2LruUW0iT4fqKEpMSthXciPeEuPx3R"
    b"h0jY/8CfxzcFshxdIHuE34hfnXitWOO8l65rteE35CXyUtWKVX+KKDqeXdx/ZjQLlRUSLYT+5N7s61/k/2I0y582nNR9rDMDPZmpmhdepb3AFN5b"
    b"+7cMKVtZH+8BPEipC073lrshb8pCpNYcg8K05G4kyQXVknbxRx11biOHF2VjSqjrOH5I7NPbQ4DxVqH/Hfe3EatvyCrWP3offlO1ArVMB1b4q/D+"
    b"qOYVf3VmQ+wblMgLL/zqP/1Cpu6OX6Y9EFQfL84TgO8cTbNIMOl3SugBg5JGRl+o3C406N8jayCzbLbtZjkUzmuAy1Z5b0YGiak4s39gv2Dbbp2I"
    b"zPJkSRWpqCxdOh5fGHcOYOZ5xqc4RaDJLdwfMw3s57nWAszIt8EiB/DG9fL3sPYE963mVdcS4+OU6lN9hr2RP6we/UvTryq+bDxZETPOf5zam50I"
    b"X9dJkSfmi3mpg8dFx5eTBilGZOZgZKvgbdPrrJeqNzkf1kxLdrNT6yIHbhBzaTzKMwyPtNlqXHewCzyoLTUvH1bI014k1yeSBKv0I4S8cI6zbReq"
    b"RPXtpDjqEDvag9TYSkx1W1qt/j1URtL+3PIy62XPzyvLQ+tT5lnstvxcSeJF4rnJL84da+X1xjarRrMaT0Ll/ycga8rT4Gy5LbonVOMS7y69vfXT"
    b"9txPP3Yt9WgrD8QusncAvUil8SXRZdwKWlegwy0Ny+ly3iLIE49TN47A+9vGeJQjoxSgDc66vaF1ZK38vX6z65Ac6Ate89ntIUuJqXwTWv3ZJc8C"
    b"4+MtkGLNbLiLuJL+5avnf51ZlV18RX091sTrlkFFVZFEyckFqAPguNTFFIm4neDxFO0p1tp+rPrDP/9B+3Pf6pppxFHk6cKWo3qlz2Xq5AeCRmJG"
    b"oCBsIc2yLcJqyTI4zVx5O9z36HGGGpfiubwNFThqXrW9yzBXetbgVJ9fDL38cAx8m3G15eXlxVKARmpendWFbPlc2metf3Xsr1//edSXAC8A9EOT"
    b"LSetCly0G7higojjT8SkhUl+dgkqtnXppl4vzd6b6Zub+4muXbIaPQ04lHNOpjkGK4rVwlbyryM3CBpGOvdJjCyuVkxKLJPyUv0AaUuoVt+YCeC1"
    b"RfJS7ErWht7Md3g8E8hGuAvTB0qcK3s1euPq0OLcT2N/nPvp9LtH5gf4F0fvn3v+161/ZTvbmlOR4IprTrifeIFHI+n9bcjf4Hkxi+JqSWbMIa7H"
    b"pzcPrT991fDHb16UA4w1szPhehwZZKwmSpTp4B9BcmaUmqwkXCQ20ro5Zdxe7m0hGi+SwPvfZ9xvsDbbo82qlSxgRcbVHMMc8IA6pCPkxZ3GT6Ej"
    b"HhADdRNvzi6Vz9ct3Fte0OM980JiHvXC/3fh/rn+M71HmhMaZSD/RKeTszwZdiPSyMgVSsSTsTRKE0p3Ve48ej/zEvnjo3nykn19bn/GM0icjK1V"
    b"+rJufypRLsfdYSxSNZRZOsYU0Sooz5hqni52NNEkyo9epJb79WbAel7PAM+5vH55+xrI9RO+tghGXCZ8Gypwj5lGNN+8yXqZ89PZpVQNxzxPkihr"
    b"zyZe/F0pVPaHardQdb6fHgLoucH5G2yRC1VeitkZOH6wz6E1csCXpS5cXuSDVSsOcwJlzHkJfH/h+cn2lHoBxrxKu0OZplRQfsJPE2uZT2JIia3J"
    b"/ckCkYluRZa2vwZnCVd1+t2Cfsp8zVUTukGGL8oMYi/9K3ul2tiVugX8TMfsvWXpdjH+3LHB87/+9Y8VX/754Gk/wDQVqSJhGbHIwzFrLTneG9R6"
    b"ARo/KFSzBeQuf5MZ3kWX/jz3k/ZnM8An5n3AqyXw3a/Hp8qO9MY2clbZxXQR5Q7pDGmVeJXWHPVMjEn7ky8k1wvOEMvtZB1892BocWUZ1tVVljpk"
    b"kexidbIk5B9CfMecIVXjWBRPX57qmF16+9RmEd7P+7Hiytejfzl4vj4rU/Wdcl5SQbsZuLfXsX1vLwtRMkTC7vjhuMwYPxUfhHdD5pXLi6d/fDQ/"
    b"tKh/bzw4z1hMSU+XZ2Hp+SkYiDGNnEJaAuF4JBQ0hnikZ9zphIpUGYhpg8LzxDnnyhaypnrT9HrqNX+1R/vIHPI1k54xqxkY+TdYEzhRgLYXtJOe"
    b"f1uZWVkW224Ls3N+V9pYBl83dKnlWYITF5JtzJ5gqaXLNLdvDkxS86NbRY8TTCIbt5DY4ik392i/ATv3049jfxS/GtkSB5ujWpNdittyyLCW42Z5"
    b"AvYN6gg2EdQDJHaGivJ7pb1HWEfKpCaehWB3S62Xt6EqVMfbhrWZjar9Bu/3EYxwkXAGP4DOOBpMp99BxaSZ34dffPMmz5bOtSk1nzUW+Aqbc2mf"
    b"EfNufypPa47JxevdAG16u7BJKvS0+kR/okR8gacjFwXvAjQ4s6ECNit+VaolH1pRF2WQoWEss8q4T6JIvFF2K7UE14VeCwpRNfaAKosSCftFsK7Y"
    b"z+6mFBNKQlXePseSdWRPZRk71LpgHTQD/R4tDxg9Vlu5GSogh99MvEHW6rayHJexecZwVHqsLrY3lpQ4L7kSt8hV0wcJ/xVXS+ikuGj5zEmuRViR"
    b"UCbtlUKPzYwp5uUzkwh8hONecmuRv41k477F6SP48D9jcA53llhN+FdsJaQIXPNN+B76VcGayAvsnyI3Qy/RjDA+8kNkIMJBy/01PtiDVIlAxNbl"
    b"5XtqXMjhyF7LTspWxmYKQN5jpqe2nuBFMkYdpJUxzzNEnIqY5piL7F7qIElAHqVKmDxgrSxuZky+GHZFNSe0iobjBCJDjIFlIM6FptBCwkUqj7KH"
    b"vx+5G36DmybVUzspKCGEScNktCTQ5svxNvkXkEuBtQAeqfKKfVmIPhBCvvcWuNecCy4FYGDXfGveFU+fp8Ctt1+zPN0FWFwP79s9Wxyz0DtKBHiP"
    b"Oc+5wGuOug7i0W2hiNFNaiS4SABbMnVMGgOq8LenGFLzU1jS7niTqDBOFjVKMPtzvD8g13EYeZ4wF36EGYgVtHo2yjhFHAmlBPWBu2Bn6xx5rj5P"
    b"W/Br3DMMQY3oRPgS7hdYT7DF89TWd1DpWHB966pyKpwcwPGrwP8Pag61AK7fpl/TjekyNgusRnSaBjUl1bx+Xr0AapwI2AmEIdwNcj9VTr/BvEif"
    b"Z8B7RKj+05qcLl1NXE28IOpkzaF1npv+IaydepVSBrAXRoT9H7O8evpfRULIXaQHKXDPHHRY+w7MTin6GHsY+jaYEyLiYwkSLCcwZb+1D9/be2oD"
    b"eMXWByy8PNCAVgalbv5Bzj70m1QN7KvXGsleF+kO4wF1kMOKvRJ3XYrK/IJVAjn8Hich5wKMfYN6nqLkXEm6/0n3MX8avC16kYxJ54XnSWbvmrc8"
    b"dIZUTP0triMUi++n10YPx2n4ZeRrYXLo+9D3Xq3tkhVkO+slPzHyPZoVvBYuJLCIKFEcMYMcCmv6Y4ctH3vq1w6l4HeIkb4g3VdyCDX+e7QFb1eW"
    b"+atD61kH5WEBXQ32ajK2XTwplaeREhtpQ6GsUC9umrBMvEoRkCXMfPG0Cs7iwLt1iDzG4yXMyuAl9zWfM3KeJqfW4tWkMmY3H/b+LjLbsQVkza/y"
    b"WW1DVqm1al/oXEFPYl3hnvAaLp4YT9ADVqiyICbPXt8BcthweMm6YBvwXgrdwhOxCQTu4szOva3T76wAuRS8HVrvsP4Q7mfT+MtR3fGkxMwEeKc9"
    b"S/0WEXrJgSScgOyny1jjnIqEyfSNbPTk6idQxdsmhlNCVYFKh9ilCPnpxbwbzGFaP3sxul0MK06bWIrHDv4xHsC6RdU+sLgQjdJPNOKWCdv4Sfw+"
    b"7ns/3QK4+laDqe9gyn7TOecke7tCGBEjJxB+CFZ6ug7t2zMbBW+1P19eHFi59YG/w/c0U2BH3QVRulQXOyjMF2v4f8AugRg44G3EDzLao5/EpMfm"
    b"p+RnytT5mZpj9xMNMd38zqgz5CxkwQVyH17NkwtofPg6gy26Ox4wa0ZJoOTQvG8G9jZzAFW017z/gNdQrlKKSf8dnxX5NmxEEWeDacAA39qZshs9"
    b"Kl9OIAGbJolow5RBwkTwWxBxUvayNsJvTrw+u6R649EUbZFNa85qSne8IYEVe1soZ4sYtmhDzDxxxTPnnAv0UtvBHp2L7xc9lzWepH124cRoGg2+"
    b"G8Nt5YkY10Ll/pSgkpQffUFki56Omo5qBd+8GC2gdnmXrCpL1f7c/iXrrX26ZcXzGueiqakH+JfYAkoOzAUqPXqz0DBhzNm32m56PwS/D10lPKCr"
    b"2RZGGankf9/b83fmPhQtT71Wgch9eR2/9Y1RauVi4/xacX60hfOMWUzGmKOCao40VAcn1ilQAdSfqBY1xrOOsLJ7s7vBrjbH2LjPoueFi8zyCBl9"
    b"h1WwxuNnRZ1RGIhWBtZ01BPWv0fWDpGP711lHUB92yGr3f0E7NpvccIQPpiFtIEIZXWpLG27wv0cZ2kwDSsP/12kFSCMG0wLg0T+NgRvWTvcIUvl"
    b"zoJ+RKN//6c7eviyjcp41+HCr7InmQ/IjQxgER+7qWbpK5G7ESXFxUL54/FYrECEykwnfFmFGfNynRTOQFxJksX5qf+AVYW6cavsiph+Hsooo55n"
    b"DLN4rFa6EdgrcqiycMy3DI82G0whgAA5fsQ/gaygeeEHxKukiRDirXHB93Qy/Ar0IaoK1xL6ybkMFtNAW6U+o3bjfwjX+LoOa3ahrpNVP7Ohf//1"
    b"atHyidcDK3Uas0HlojF03F6mnB7AxxMb+delg5L86Hf4tfB/wVewWLHyxCtJjQDf+7I2sq+nq49OSkcTHyfwEmq5I+GGwwJrW/AB/Ry/ljvI4Ic9"
    b"SAJBRgvgS5EO+4SRrqVrEd2cAb/X5ZxC/YRpwiydxJZF8WLyo/O57dQH+Iche2girCR1kmQs+AqWgN5ICWBGLIFgw1S+jm34NuXMxlM9okPW+KtV"
    b"K5AXW6fNo//v2K3fZf3+8vo0bePI/mmZOvfTx6f2j//LV61/9dtfEj+hxQ8TeRQ/XRnfDCJXZwYrG0tfTHmcUEgrIxT4a2xzhpaXAF/9q36i/D3H"
    b"/RVukhqNz/G22ar8/YRZ6ldYVwC/BzvpQkEdV5723edRX6Z/cUXdnjmtkilkSfLEdC4/0nWYYV7Zq3O0BAcpw6TygOJwahO+ynR5XauFL5k8fbX0"
    b"tspQY/OEnuGX8T2+voOn+o63XUtzP/3zHy5PZf1e9aJlI5fx218m/j/Yrb/+zV9eqv284tSL4uxim9LF4tgvrxdttdmKBdWSilSlbDRRQL/mw2+p"
    b"3nw9VzM99seuf1c8v/U7zrzQ8IypOTadK1N3HwOWxrNwJNHFPCVnntKKryeyuCzp4HHTmRfFpjPfKWuja4JN5qlNrXFmw7g69RpWd28Z6C4Dvpj6"
    b"B5zKB7Xg7m3BHg8+YMH8EEqgMVp5w3F+gJpWBU8oKtef9IRLf875qefnsT9KAfIdsq4Szx278KveK1e+tn1+PV3DeEa0iVlHGvmXcN+6Jmwct4zV"
    b"mdGe+eKoQPSA2mEX6yHuBej257Z38A0pjrnU102rSIXvHGeqRMKvcOWBCeQv8OnMqyzYjbgIPP62xKVoPNl9rDv+AbnvwKN5+mrq9eX1oW2oQdt3"
    b"kHVQilTQoMqQjPbQP2aa2cgxgAztXQgPA9zRzoSv5NHiJ2M1/HnKS7/KkrF56wPULTutF+szNht0T/VndUPrAJPt5dlGgs/EiZ+D1fwZWkDMG1YU"
    b"f7L4C8EZ9dFiXiiIHOL3HvoHaTaqAhfy5dlqdlO24EtcsNoC3xpM2VrY9ThuEJsTplXoSfRk2RFdbD/vAq89ujmmjDvMSqfKiLWAgfgFraL2aB6L"
    b"HuzbGVs7u1S03PYO2Lap1FJquev4b5EnUefi5YCTihh84NV5via0BhskAhxBK6RpGHCm6yL9KkWOW3Lf2ocapvCVj8oDu7sN+L/dem9vZoe/U7eV"
    b"88G4mqpJ2VqyT8ZWfHn7/8qv/VWl7Wx6en/yuc+6P7ufKCHm7APe86pg+/dYNYjBa7hSH8gx2yojOJP3BW9HNPC10yVrl1dNpcl6sxsLDF+aTvAS"
    b"JNwygAkfsAtZ0xR9oMGLhEwE2OFTEXOeMRGsA4xvZbloeUQDXzLusN/0roVclGohwA1HR9OU8cOsr/EcdCRYGf4F/u/xfxtxYQL873ENOCVOGM7z"
    b"VR50mVK2yDr9ZtFeDshGDeF3mBTbDVWF8oI9AFHM7OR84Ly/t7z0tkEn3C/3lzEzVV/++a9/DfU3X+SQEmVx83J4w1UQ1puzNpa2ZzwkKsrh0VZC"
    b"T20D+6XGoY/dpXWaBX2HtcZ3KdRNy0xQH5Vnffe54ZQ8LT12kNFK7aeS2HDCTMCup4+SlYD5GiirgMuQTfzVth8VfwScbdNuz4i4KNO0WmYx8I7M"
    b"hHzxbWEtt5b8Dn+K2EkCEZcN52lszH7iCEI+JJuEBqGBrIPTWDX6lp0SJycMs0M14wZ1G1cZuulv8Qw4tTY4bYj/WM9aeEfX3jLMHAgDFTHHCgb/"
    b"g/zGdNVvf3lbnofr5pcdGZQYKF2H5e8BPtpW0uCbyd/hrLaVvZBxQd+3OvOy5eWIRuWyMW8LWbFYbK58NKszv+LLwgwBG/F6HE3+YmIha5Q9TIn/"
    b"+HZtNe0V1uBUQK/50PZuZRnqhNMt7cSy2AvJnUnzYF1qsB9Kjo3ai58IGUMC0jCrkT8dMyoQ8HqZNOKSe2YH7im8lx0zDVmH7As+L+YCmW+QQaJK"
    b"8HXBFGTEQ/8485LjfeiG7+516fTvx9agLmyPMWQZwToz/un/dP2WdeXHitacdmo1Q57mSlpkNvlzDIq1p3oDcV54JS6fqQd4LsM8tF7zSvWiaMb6"
    b"KsOcTs0VkgQVUTZx8Se1nx8r6M1+IFhyqyxrztvYVZYkWsNv57K4zTFPomqJ11yw8+/R+wbAu4uWFWvS7R8QV1RhkgVEtkXmNIlBuAHscBQXg2sk"
    b"Ydzx+CtJL5LVyfcTHwhojAZ0wtKyoVgDqzTSLS2OHl9P8FL4a9xJ3GFk4mMf14Krw33TS0c+hKoJfvIyqTJYYK8ydLyFE/alPxctz2xIrRdxL45m"
    b"VmX+x8fXr3zdfwZjZriVtGLBVVYsYcIHp1xFFDj50h4NkLoFZLs1xs/W6Vu/255b0KvJz2UyxXQCnHLFpFcUmmOFcSFkyXrNpcaP85/Lyo7QZI8T"
    b"IPYZwpEPh9ahenCptmjr0eYtg3kf8StpJIEsroK1EC53Q/1lxFkXbCYVs+G7SzZl97H6tGoJSZDO/CdcuTtlr9To2Zoyq1xihINeQo0I2Yt3GA/u"
    b"AebatyPcNzo8yFlsltxJG6VfpR0hvgRIeWi9amVo0fpqYCXnQ7l5yH+VxjoS9Rd/+83ffnP/nC/rIlVhGvDe4K4K+nndjG08ObJIHU5iSW1cvbvH"
    b"CGtXcz/F/qHph9Kfy82j7GlVZ8ag5CK9mjJLfxZdK66IqYrQXVWohIvKBo+/zqAdw6T9onH+v2IAw61cXuxbXdoWOhHvTafYlue6G75BNVBCwbVD"
    b"D4jNT3cXXC8jAAXF8lKnVVj6FUW++ALPQLtBzaUc4JAAVMqTojRiO1lGwAe7DrN2mjaH1us0Hs1pqEjurELPE1ASjyQhRuFvoimechBVFt7BO43y"
    b"zY5tqT0HBX4cLzr961/fb7jwq8VMuQC/N2Rd5DbKYDfdqMDFogEG2i6Ws5vcsAP2mzffvDkL7EG6WLfFjExKp1U2MRuHd8wcZPhXqcsAo77CV9Bc"
    b"cd8pe7N9WQAFJAH75k2Sm9xFWw1rIC7ag9gDKo80F8iz3donH3ZYFSaofjuzoQBf+yHUTJFF6WL9icNJINsxOoli3DKpmuMXwFdiSAJejJI/zDpF"
    b"GgpM2MZMc4apzfJNurFvp9Ry0+nxLLnnnPCUrbspeyN7wv28XahhenkbMUGdyyVrlZPjnyZMSrOLNX+z/+vs4rJsFikjcCVOdHwy3XTiulTDUdLO"
    b"8eWJKN9ChO9IP9pc0xW89SwUzWS97DKdIT9OwLh9SN8O+HvNI6iJ+oD6XyMYoZHvTxOc2D+uOXZOdj+xTAqQAzMnMLePHO5GMG5hXP7Hjh3YM5iz"
    b"f8sA+4bBPu5IrVJ3l1/vR0KjxFnyf8NN+Oacba4mdJwhi5MlDScZEs4BlI3yoepkINKBehB+cAENIW2+OW+Xt8CtOGz6+OIXB/B0ziac4GvZ6TGe"
    b"1heB6AvVJ/FbWTsqHynR8OWvf42WnStZ/aSMlM+Up0Wdysz9Mv96OtT4vf+J4MTGkbLYqvCA/5Jda4H1LO3PBW8R0w+4cYYwYNUDhPNjzk9P9fB1"
    b"p2uWUlcnXslfhBJ80Touyk+PbU4Ap8I20C7wWpMhKyzMYEkzWUGcImwNtwHuprf3OTLcKx6+x+i4t8ffIZsUpirDab19vUZfbh7xXMeVEatJg4Tf"
    b"YLNYAA/2kviEUk/vZd7hAPTHGKbICEqsK0T3VTomLHCiz7qbs/90t2XHvp2x+RSs9d5WwXaerz26/wRU5ahP/CHIMZ/APROPpl04ITiRn9KeUp8G"
    b"Z+gfp0JVUTiP6IoapEjRHG9WeJGJxhcL7iI1+tPvFGsZm5WOMWeTGb7dbXR0Bbr8GXbY17BkHUFWCZNYUfAD2k2ZFwqSBcma+Fl2IbGb1spLB9lp"
    b"MrYzDk4PiYQaznnSy1AL+M1rYSTQ4de7+xwd7gkf3ady2a3WXfiOS92eygKrBuV2umvBxXfk2bSWkAVODJMPxw6F+zXgd9p2a3ZH9nos1yxPbXRf"
    b"C8ImFCeysm1nv/u89eiiWOoe8D4QED+Rqf/TL66oW4/mp8iSWpPnhcW8t5FGvIjRyUpnlhGqAt/66kKtxDJmcqTL9PVqx9ucD1kHBeESgMeMjh5L"
    b"w6HUTT6E70pnHVT5f4E/T2GRiyJD4Vkiypjl9XJP0RYJR3AGWm10vhjmkNvCJ4DRdXMsjGGakgG1MkfZq9RcwlSoDVlB+pByf5/nof3WPny5vOaj"
    b"RmPfwcjeIzNUDy43w9d5ZsCqoTZ43q50GwEoImOzRg95fwjkI6vL40FwFQkb2b7CF0efif1s6bbU/1zWmnO7CC1zqV0KeCuklA1KzsWb6OmxnUkV"
    b"qTQZFtvIwKhq6jiDxR1AS0z4rQZTk72YbGOKQ3rzWV0s4IX27RyD2dBl6vrY61oDdrvENLQ9dliDiEMPQ6HgAmIPGWi3hbyERTFUB5mO6uaD85S0"
    b"JvvT5uUvkiel0MLPM+YZ6cxhViZrkDaKFweNiNRf5IH7mLd7eRuqQeft3tur2YWv+8Cqs2Jt6a1xFarvStc9wEf175feTry5vN6yo7XURJTxsB9H"
    b"Em3ifRssMQnoNuX+6fvnflcKZxjgrIDoeDrwz8cJmmP5mdk5vqz944Jk4HXRvbH50YWkCd8CEhMZp6wK5jk5AbC/a+SluQ9wpnVoG862wukeOHkk"
    b"XXQsNqxxNpvMBVbAbncH9mtcK6gJj8ONhBZwStI063HC49TRNPh23G0JnKtG469LG2W5cpnCnzadYIseZT+gm6jjpDOEdxgHvvcTnAoAz3EUWOE0"
    b"TJcOzgyd1UEVXjhf4lj0LOT8pJ9v+OPTV2NrWi2w9RBGpXEa/HNOxaF0vcTZzs2VHzuZndN7BORBybzkcWr3sWnVvBw9afu8seB5weDpsuz8TNox"
    b"mcKm5KUuim9LDKkbR9JBzuPFJOFvOkf2zE49WhrsCw35jQd5u1Ob8LV76SJnvun16Xc5H+BcQfjN1GuoCs9f5bwvf29fF++uODzBX2N9WFU4JzCC"
    b"NGCDJB5Lw1eL4PT/c5kfoKNWHomXGQP7sIsTIWuZjlHz2pnLlGeEuVBLODGyFlkJWhGtq8cyApDFzAZkWmSdwsT3LITxuCGr2dD27vSPHW/Ftn+J"
    b"dNIyWRmhAsBkEP9IuJ48SKslLFLh/FZ7ym25K2k6oTNuVgRf14D6A+qjzarcTzWfDR7vTBrnl1EfsLvjF1OGFc9lvbFXWUmEaNyPkarA997vvd8i"
    b"a4GWYJuvAWT4BX2DbmrTbMBv5RiKwJ/KnZYd6fZTfc6HEZD1oY1ZbVAVtc/RBKv/ANdx3N/6uiJnCGqyhvR3WBeKD/JDFzEP7nvsz3DfYFPht7gs"
    b"LCWUEv4PuLfYM3JFjDK+Iub/wFShFk+BlYv18wpBhMO4ajwnpMU1UmiMClY9XYbvJ7fyYMe0IaaVN8+wkWfpNP6gkMZfFcCXopoTasW93GHKecIg"
    b"XsIcFM6KrsRdjTpPExCjsG5sGQuGP6B/F2kkniLNE7Ij33snbHk2gEecKZ4sT55vxTPghTlRCiyXvyPerbGZvZzAXYDDH8Ip6AO7teTQ6IDvJXSg"
    b"L1FjsMYHle9HHG2uBi85MBR4GGgLlvruempcYhtUvRfbsjzSkD3cj7/K6mdP07738w8y7I/M5ACN/zhhOa42mkb81ncTtRAaGbmciphepp+ti82V"
    b"LCe1i6djJNx8pomtjM9PMSVD1XMQFZImpYaYdmYZs4LVHLOcNJpWmPQsGmVcJCLY3+MNRA2pnrCK7yWOktuJ+tBNL+RGl6w3nQ1elc8IvqrBiRz2"
    b"WODatAC/2K16e7m7yY0c3tsjmyBKBezvYMne4Z7zLrmRj7NesJq/YFtw3fV867MiA/4S74Qrz5UHYi3AjuD/K0UDGBl/kWxhGFi1hJLDh+4+T45z"
    b"mJUruQCw5lVWG5IVbKakM/O5UAPNRAf8PYElhTci01HzHDkbnGKyIdWVBHWJ4H13YdxFdjG7NlouKEz6/0l6G6im0jRdNDvJTnZCEpJAAiGQSECM"
    b"goICJVhgU3TBNDjIDMxAX+QO3EGPcg6cgzUWp2EuupTVcAadkjlwLjjKPTAXXSUzMAudkmnoRlqYhiqkBAsU0UQSCIEE8ruTvZO9k9zvsxdLVlUt"
    b"C/L9ve/zfN/7Pk/fkap4TXSTSMJhs5fZRVyCN8sDGYOr4C+z/w1pDcBbWtyRifd6c/1qaohIAL9ZewArli5twQ4VubPb0+6CFeK9xg0jahKZYTWh"
    b"CKCDVgdtQw/qd2G3MrxPn3Ek4IX4gqvb+RRgw3wwZ5n7VteSewyv9L/zZ1N/HbzCDqHryIR3yp3ms3pd7Bz5XVmVZJ3/e8RIL6IVAokYVnFQIlv4"
    b"rMKiGgfjsEU8k7aICZkkcVSbrEnWjAKOsnzopkoX1SNtiSyS5agua18crVEZxFc4MvDTpwXz8scRDwQhVIYKWOeRUUavn/Q0eoY8WmokhAZ6vVrw"
    b"6S5a4b1rK9iJM/uPAG4vdQ3sF+5OGHuN0Ol+w5bpWLDxLHd2kd00M/Q5s4IMkWJZssLdO2GZMit3jNuw6i0bIMUFm/bAahtw8Fxm5widikyzNryZ"
    b"+ymuR7Y1IknYFT0oucB9QhU7zb4mPnxHuRwtk0D/7FXZTZVFNRpdFlUEEHLXoemUkmPwDcaiMsULjtxMylE9i0kHrKoBcKRRbUusQtSCtQjqIrqi"
    b"JbHzcopPsK6wh9lt3GTOL0N6XzklD/4slBUqDBR7rLanBwOOSlzuzARn5+mB2q51zjigHx2MNiu7j2xT9pn9q5Zy88B2I8jxaWaYY+F9MxyRFeR4"
    b"HKAz+xZ0D+NZei3WnXJz4a724JHtNm4N/m9GI4XvQuRDWyYCeeGSyApMwVC6njppGsNqRFBz+wIvhz8ZPhkFX9NbIuH7ExEnOMI6Dt2xKY0sXqNt"
    b"O3o/MUd1TT36yaE+NXVUi8V0icvCFyPaFEScTl0WZRHpwhbDUsNq+KlsdUjNmEUaUDZXgKYEWvFWB+kc8vQTK3ipq9rZ6IRupwMOiA8mjFDdq9ne"
    b"ac+3KkF+nzB+ZYQIO8UIe4CQXXxXuZNiJHWtH1Bdr7HcnAbwDdjlW6gJ2YW68FPuZoqmJ7ykibbAv90cIITzoiMoST89aLZfpwbRJGEHQNAdgEGs"
    b"i2CfbI68IwJqUhXFXdZCvf1kzYv4y4eg0sL4YVn88iGd+n7i3gnoZPIspkSaLk6PbIqRxeclJMcUSZYFLsEiGGUSt4W5yppE2byOMBf2j4xeED0z"
    b"8WoQBwEv9N3Gy92dbrmn1gVd92a2E3Zpy5hjwGG33jPzjHc2xzZLwSjNBvUW7Dyz7sxs129een/p/cyHlU2oTAN1GtRbZgMcI9SoKfZ1AmY98ekV"
    b"DN8ccQ8zK8QXeFeQ2/iSNRPPDEAPJfgCMIl2hEHkUhCdLIU9Q1WKvATWcVVyExghdIV5cdSllSTKAM6qUY1qX6VdS72fOCyHL0h3ZQ1x8LWuLCoU"
    b"nixiCweFk2EaTherDl3GDAJVOMEjab17wnXVm01dDcmDI75cL+wlXnJXO0dA1rDumPf09jlYkbnfuWXViz5pCGVuG0GuHNjWmma2OwGLGAGYYU3H"
    b"MxbuTpmhFkr5xzTAKLP3BvbL3UPUCmV1JWwClg5y7IS/hj8rXEWf0NoDnmXDxQtVcAziNsnXYbfAWIskjyOqJJSILRNEWUA8mUyFPtnQ6Rv6Iru0"
    b"SYcrEqE2SNvRPcBHQL6QQce0gmgddJLRQI58QbjOh/UTGVgT1hEGlTgoURfnpU8JIn6jLxiaZd1lDgR43lKXFjDFGTCqJeuItdwO+2z67fW7AOUC"
    b"VNC5BZWEFgBHgqonc4Z7H8/p4Dpa9ZnbsCIZuonAffuVEb4ZFvp5fqW32gCYn7H1w22HhpUlFHD/zxDpfLRTuZ/t6Q80YclSTLQsKBFdEaeGXxEQ"
    b"PAtg4xZV1tGqk3XJAnVLbBnIkh+OYMewY6NaqME3frglpedYReKzmL4ogK0U19RJh8cP1ykXI0bFq0I2yCmLYXlhD8AKJgHcpQuLZyi92Z6rZHGo"
    b"CcTeJpaRgp3VQ84FG3nQbluwbbhG3GnuCVsCiK2wMzd/S2ROsUBuZgb8/5wOestA/at2fa+xcjt/a8iA6ubeXXp/TpcGkG8a8cRHeyu3SzeQTXJt"
    b"aM/ox/hN/C4W9INb2a0FqOC/hhqEFeJn0vRIMC4Rxn8M+LhEXKeETnLfnQIsQLUqm4z6o3f4dArsiHYBfHpZa4ofjYZd+M9iXsTPJ/UdgUgySyIT"
    b"zgqbRI/DrghSwwXhXeImaYlomNXpg/7SnXQyc5pjQ28zzD61W+5U2roPWvefgngBPQCqnfnWDSNcm6mPxabqPfleuTl/C7pc9G5AzzqojzdhhP72"
    b"2YaR99DHrvmjcqf7oJ2kyVwXqjurz/ywsSF1/LfgLczCliGFALtN2BoBnhoGbL5H9DgiS9EXVSEexmwA40nEq3Grx6Efzc2k1bgHkbqoYVXS4b4j"
    b"NYB72JKvpSpOEIefxVDSJum1qLb4y4CVQJWMKsmgUBCWLmgSzQpzREmSdbCHXeJkfjE95LkOcNdNxmP0LneWmRvo9lx3rji0B3arHXyKOacdZPAR"
    b"O7wd7t1AdfBVOgFkxjVwshb09velG/i6/i28fwVj22rdtupH3o+tZ36o39yw9HrlVCFev4mD/zNxPXOfBIDBxc5gVpK5IAfBmuNsWsNZFcJXpqK4"
    b"jggF9nfBu8wrgpZY6PmdlNlzrASg6bKox0rNofuJ0Fuo6qQ4A+ppuKK/Dm8BcWZS/eJoKLUuuShOEgmx4V1eE//rMEE4JmXLKiI14j6ulAbn3VVK"
    b"NoWm2UlcNmqn7O5KB/R6GrHCrs8Jl95d7k6zg1zwEXZmw9MGnQ6VO2YD9DXD18vfLrzZ2IAuSJ1b0BkJ+qc36kqNCQ65b4Ns34ERuHGt21RJ9qEd"
    b"6AP2dTobRC4zyLnXiT5mF9Yj/SbuO82zGI34n5HmoAmtiwD7Mfvbz6tOvji6GgfVox4rLaq+I/AmC3oNFqRVxT+T1ohSw8uiXsTDLuT5JNhH1SIY"
    b"BUzfxarBxoV5IOeMywrEV5hSnLatONY8VvoZ28JZROxUpxsg7j1YL169N2WfcLXi8L5Aut36AfZHW/VqwHhXdrVg/WCPALkGlRmgRg/Ed1+BfNKu"
    b"J3V3Np8ePPHkE492oGJd/Xq5uZLUsVRoC7s8sOGact/GU1xrhA0ZxdiS1ThJ4k0VJX3AnmcY2KPijgTB6brPDRmKEyWaacAkkmMeK+ENaNXJ0Szb"
    b"597MhsOGSBnICPC+7sXRSZAZRw9lKeZBxCxiPgzGMJP5BnEO4BySyDr0oTfXBhXj+omfGDnsHvbfBJ8QSteEZWZ7yJC5Pba7YJPiM+D8Fe6Wf8x+"
    b"d+8t1JspNTaanpoqt3nGRh1gVW+0a79cnXu3pmsG62fchuq5xn2eS4qv7MKIlLieYqzHa1gVWB03mYnjT51PnZ32budzuoVzS7SohF3JTTEPsJbQ"
    b"VPAKpyB6+MR0Tt3nNz+zJZviYadyg+xZTMPhb47Pf7Z39q/OUqfmVV1i6ES5LhWobcktgCNXxcsUJaI6FPBYejt0BasQ35TLFIvh/4osuY37rfsb"
    b"tkbPBD3LTA/lUwOk0jW3BxUPhwzKHe3BkFOK33aM7RZuQgULWM3e/PEr49JWKcgQj/SXwO7UrrW/SVxPXIf+tZXbpKn7oNcLq5OnPqq3jKv162rr"
    b"BG3gdAk0gokg6ZPiajvUMKqnG7ipUTA2fDhikU+ifIY1MMsDvCgDO7Oai52BtxkAgctKpDJFW3zR8W8/N3xZ9cW11BxVm6SGD73j+tQ3k8YP5yQt"
    b"AiQjEfehWvoi4HNfsCbDpiPvylLDtoNjeJodKjWUu9UE6msn1b4Fb6OTZwEYdDNhU2uCGhmVALUBRLM58wHqmLR+6NYp9Ws6q/4syPnndDjs+QGn"
    b"78a7kfewegMgd2Ik2OuCd2wDYNfm7ix4F5Fh/riQQBuYykAC/vQg1yX3PA09k+YkFQBEElIPShq484wuDhbTkgJvK9Jz2rI70ke107F3ZfPygmiw"
    b"GzNkX+T9/H7GqFalFIQ38e8KNdHTseNxsnhK0xC3GDHIu8mQ+q96yymMfYvfJRBw9wIviX5348HawRxAn7ij0CF3rjnbbUvWKYAntabOLb0Z6k+o"
    b"t2AOb9ff+5iwOQQ4f+sH3ob+bTmIlvg61HS+9GnE2YZ2vX0LcDCy2pe9V+hQb4neVm5P2QcC55lQ+zzEtLEmgqhHRNSSlf4itE3RcwyeGgJEzGWs"
    b"j1siJQ6np9wHK+fKcn3qt2qIW4+5HA07yMpOX/sZdiY1lTg8Gl0hbhA+iGxTFMlCUfdjn4G/YZK0YBcYuf4RotMXyyzg1DHVdD25gpudA5/q45bs"
    b"N/Zu7C19Ugy8aM3eQ3brd0VmyH+qDRtgP5aCqDhnmAGI7NJW64eFN79chZ7F5BpcSf1HM1gxnhGg0v1GT6bfvKe00RawX00prk7qI6ILW+ZoWOc5"
    b"d5FqXyNlpHL9OrRIJjjSlVZzIlmTpVgWC8JUEUmA/chOfjgN4+L8Z5MAYV4+1BI7qKhIBBjm88tZUOfiPoiNUMOmQ1kjb5JC159BiUWUxIthvwyq"
    b"6dt0LCORKQ/cxqGH2G1HpgP2xOa7R6ywr94I+DpqUgJ+V703ATICsjtnUL9vXNOu2d8Xbi4BvDKy9UgPHQvJNXKtcQ2qdzTqqg0wjqCmBEet97m/"
    b"GDAs437vxtJWp73Uj7EHhRpBC8eFxbAr/aJAXLCT7kDXpYsJYDemCo5MqgF7E3VEUBq4ivOfwZFpsppOubTQkwz2ItacKDvddxpmcYVKIU+P7ItS"
    b"qHpiVBEdEUkShcjCl2AS9kJASnODL4Ih5llGo+fpgRkgoovWp85eb4p3zJFigbwuxYhvThihRqXeDFUOofISdLiCCsPIJlRPLTU2f9zYuPEOZgHR"
    b"29KNkff3PkLXNcgMqp29YD/O7Oe7x3ahdlKmA/evM0NhszwBKggrQ68HGpAV+iIlRQYliwmKE1AXuUlzV5YjoqRlgPMMn4COgOtnes6MZ6qSicMV"
    b"sdOR92Pbjnozy04vpitOhNRs2axkMeKurEf6IPJBZF2EITJL0sNns9FgJ2H1vgieZ/8PJDcgIhLAeOb2Ou3trl6X1NFp77SOgX24YbxhgDy1c0u+"
    b"J92/sTew/VR375P+3MZGwuZXRqiIrgRYZGPj7JvGNaiJ1fqh2pBmJk12qxGf8xXid3aznYD/vDfvlbqKAz1sQihA21jT2BkkLUAyPgQvUqvMisiK"
    b"RHinix2bVANmG54j/05zM6krrSKjAYztRfb9DFXyfJIkdlUGoz1UgO5Ih/7Lw3KoIrMKRvj4k0LBXdm6dDIshr0d0APyUxuaZ/+aMUKlEbjDuC/d"
    b"1zqhb1Strfig1saz1O+iJhgtwGfbqt8d2IcKMqiufp1cg7VezR/lYNxpH9cAdobOdLDPCd6WIptQN/aiXUSUB9ttlfsz+/q3zR+H9m7jstAtviAs"
    b"xLrLy+HMBbeDx4JDvm5awadiYOfON8dzkppiKsTwHbsiEazhqYqMD6fXz/Sd7kprO9oWr4sqiTEkmk66su5nvErLScpSwPFci2qQSSI7IqCarkmS"
    b"LJrlDjLkvkbCSvOZWezYUCbAtTP72XuV+1cBQ291tDqKDyr3h8AqyQ3lH9v1hZv3zJ3WCQusB5p793QNjg0yBKhybNUDjPK+/G37m86foB6TVU8b"
    b"m81p7k7fr4L59rWDFMvCG6t+yqz1PAlBV6ZFdJ4/zf7LoCvYH6DJ5/Qsr04JsvPJ1ePw06aGV0kMsQ2HWce/O0WduvlZW/aH07KT3yZjmoLo9RhJ"
    b"4nenLmfBuvnvNJejn0nvyppiBhV3ZY8jKOm0GLIeAbciBFVUq6lR1iB6J/SSgK6s7Tu0ZcYxgFtd/Xa1HTJx+xassgAR3vjUBHFzwu4fq2Dyf4Kr"
    b"0/xxzgArrx/p596Vv4XV979cTVxfALyn8aDf14VskCPWfvul9+QaYOmOOZ+MGwpf5HZhNXwVy0hnhXB/O1nGfBCZdHjwJPSL7zpUIs0L10VJEj8c"
    b"MZ2syMhLH82CvtOKE1lHk+JkCp362+Scz7yZgyfbjo7HwRpLqEpKyFoiZZJnoluiIqGCP89co2lSSv5dUMYig4Uk7ui1oKYp8yNbuXvDZQczzbPk"
    b"7vQa5QaozIeAkza0l2tLsdDG3g1YCQdRlehjCsAqY5tKMC7Yb5ryeumnhTf29+Bs4pshHZpGKG351q9e168/NU257cHHYbpwgBmFWTzqkzPECNHo"
    b"a+HkgfWqALur5NhjZV+4THI/VnDElizOqMjwZo5mwcpaxYmyI2BVwQ69lpqU2XQqlCpJlCkeR+TIW2Jlihp5idQiKgsbxQzYBTQHeejv9w34fxd8"
    b"GbKSEy74Tn3DcGOv3z7n7Hdbbb2WhZ1S4wLAGWuAgeKb1h3oyV5uRjYBFnwNqz9bPxRu3oAITF+6AVXZB1ahgng2wJAPXbcYCv5FX767cn9l+ca7"
    b"zO3b+O8Zd4Uu8TivC2SsIpYLMCg1UUg+wHJU4ASBNUlP6VBSolExvCVRnDBkjGf2nX6RDc9TamrD4cvRPTEdCQVpDZmmk9dSlw8tRnSJKyJ7YnRR"
    b"bBl0BlnlXmG72LHM58F6kvRoqVpaSbd7221pZviCoNwxOh6CqGi339mF6lyQTzcCPolvjoF8QFsAHvkoevvV6+oV+K5j1UOsgeoyP9x7C9U68fV7"
    b"bws3y90t7Cuc675qemB74rVSj+xavctYkYwSPQ5vk1RgXQB31wcR8mpgVWhIvPnZt5+PZvUcK4vShSVLlw/1HGvIbMsWnHZlvcie/6zp1DfHLx+C"
    b"2gCGxKZTSZkd6ekpyTG3RGxhHeCwNfIe6bRgELUwvmEsMiNCairFW4jbiQk/TiIOfNdsgMpNc3tjjgVXqWsDIMXmj7xPalnndMimcZsH1om2XNqC"
    b"++/O8tBK+5uzeviWcmfznC77HVRLg+8oyh07UcSzsCfo2gCpa39T/lFt7aXzwl3RJdIi2QOxjFvBvsW0UmpfKmtYvnq8KPevzn443XB4UELw0iNh"
    b"5io505IT9/kLECkqMkKpbUdnFeOyPOVlbUf6fXDSxg/3SFswEw9wNPljkJO7sMGQnsqn/YFC+qqXdFpda55+AsEH9lu3YW/eOR3PUu3Md/NcUJ3R"
    b"DiJb/TqqI3Vmw5R5ydoITtlXRnw98Bp24ePrCYBNdm5lAxTyR2Zdv76ya/YZsGlWG9IfsOrxdcC7bc30ZHhPTJIM6gsvhp3ntLHa/WueL5A2RVea"
    b"7Asqv+fMfJJLnBo2LjMBBunKivsc9sZM5whOv0orO6KQj4q7ogVHmk7lpQ+erEh0iXXoIE8VDuK40BbWxmqkyymr/zmZ651yFx9kOpbcIjfigDcA"
    b"9wAaR3XN5hTXhMvokO6bDTfewdw6tj71MXM7xfLIJrJftfCMvI2U12+WolbKQVQf2M7dWQLR8aluYyNxvX3H6P86rAH9PVKG3DDMvVvaMjv/U2hW"
    b"YlPmyLMUN+UgNvGaOAN+HHcwBFFNpxZ/3vcnr/LWj1HSWxjsFMo6Ov+Z7fOi3GHAttqyqVM5Sc+ko4J1qeZQS0ootQqM5nE4xR5EXRjGz8HuotdD"
    b"aqLcjeAp3ouA5QM2YkcctbbWfdqY+eHp2sTr1g/Ze3POVrwer9zHN+feNX7KstWGe2aQj50JjsYDrWljI2rF+uPUK+NqIYgWc3v4buY2OGPr1h2U"
    b"mhXCOj0Ju3BT/T5hN9vTgMCOeYtcpbwcnS4eFM7yUvwi99+G7sry0jW/qDt3/8v1Y6PiQdQkaYjLOvrhdM+ZkjPTOelgZcBqJFAiEPNF92Nh7WfR"
    b"8aS4aWwlkMbQcOY5FRyK+Zzst0MX7AFHP0BBamvlfvFB4wH0eL/xLuX1yVe8DZ4lzW0lG31Gx6WtzA8isC6Q9ZZaeK4VHMFnwBqq34Mz/mPrS8h7"
    b"oV8vrEa3v5fvDfhTw7tA/HRhZkP2O9rY7nUgsA7fpEiKG42mpE2iHtF1esSO+iyi1eN9f1L15+vFTadUEX0sTNQTk5NUkQFroOc/c4Hv4gyNNl38"
    b"NarApiMH4/uOZB2VKQSo2VPo72I3cUY5NcwNb5q51Egb75knLFBv/apF6oAjKTbNvXsEPh3AbCazJyWwFxD5lqx3wKkBJ9ywZoKqTLnebmIEMOde"
    b"sMugdugMwHVju51WqHsysrVG1IiyFBeEbZJ+txSgQeVOob9HBN+tv9O0xbcpqiTLYhVaCDjbSoiIU5x99Wfiv1j8+fKhDI6EQwAUBzLNaeg83pU2"
    b"eHIQYIiSmPP8NljLHkXEFRzSRK8iCSDapgWOoKncx+hLn3T73lvR25H3tLHYxLM8Pei3zzgu2q0753Rfvd744c5yqXEMnwgOcltYUjLfaty2by3s"
    b"dFof2Xq9pWSmv9Cf4pLv0cbyt4A36Qo3i03QnzYbcKoxShLJjpMJ5+VG/OSrxPXC3SHCJRjV9ql16qr4x0pJ5OMIGwpvIV/SHcqSM4rzVX8u+yJH"
    b"VYNdEcwqBOrV41UnodMxvPmcTAW4QLHKm+csYxoxfKFZxm7jhbvldnXwAjrKUaH9blQ3tIIsS1cvvZduy/dG7I2eGVzrnNur31z6qflVPdjr14k6"
    b"VCLI4pUh1z3t4Jzb7UqX0nud2CD7fc1EvaNyX2RWv4e5U//x0tY9c+Y27J+ZRIri4KedjNKazi01ruG7pOdxxKjWEDsYD9+4KiJtET9nGPc77anM"
    b"tvi6z3/1p6wSwelrUY/DFHKBuuFwCGDvPvU3cSHAKVpSXFpCRggbeEm8vjATN4e9gldu12+m2f9naJw1zhUzpPtn3/T+AJU8x9b1H0stta4nxBBR"
    b"CYJJsQnqVQ5szzimgtNYWfiwqI+bxcpjfMm4GWoMKumXvlJyzZPrWrKn2Vd2pdsJ4M+EcQjkS3ItcT3TYQuriq+R5ylNzMDr5le9G6WWuKBKqVKG"
    b"olbj2hTXolzRZeGNABuukMnS6ZQv814UreZOqtuEFZGmeOzYd6egwmlXdJHsWlSfevxwSYwtnBKFwrKEj7kfGHb3gh7gJj2ITPQ+YkNSvEq99Ud8"
    b"ofeHk6/0b+9sogdTgKEX0zx/u+sqyOkjVq3nAbKMPRPBai74ilQgWAxr4K2ipYx3NHRxvwhOQ7710c6GpRdwwbSPpRsTsAtH987fFd0VvS7FpKhp"
    b"ZPHpmtnw1FkgKIkZl9UpsZj1mDzw/RlHSuoJNs+QOJpl+PK7/NXj04CfJWtqTogB6yk7IogaFkFd5WFVhxL65ybzZbw2bmlgxqHUqxeVP1YbpA4z"
    b"YBi3cftW/k+XwH/J/4lc64b1kDatbyFwiLEdbKbKCaV3M0Tw7gqLJPPyJFkdYBI5cujOWyPK4CAMETHmyNznWW7smff+6EYAddIf/Vj6A9SK6XX1"
    b"ReWoWiKHVfW7Ub/v/aHXmOsySVTJClXBoTYFFTMYr0qeVciEq7xZSdLh+xl7Z1tybFBtIuZaKuQ2i+mS2H9HtJ5WvwSD+op3ecucVwyEVpKt+7yN"
    b"S4t3ZsYWSF2ntdJR71BbSR2ISnrjtnE7H+zrgX25py9UFwar61si0yOhCqMuqiNCFQH1FzXRktjxuCrFdCTB4yAJZKMzc78QRGjoXnLvLazmmvs+"
    b"5cXKjHX6f00Wzixt3eXdj60Q5Cn/IlS/oPyRtigDMsl4ZkuKLRm+Vnx36q/OfneqR1MVXxH74Qh16nR2zmctKTfBb0xNbctuOvXiaJuk0AH9vgYc"
    b"5fTRkJHkeQFTB/z4K6NxlfyPc7/76gXsF282w9fr6r32nSU7dIg1EzTVGbjAdAl6YhoO1yWnpk6CiPdtckcCvBcrEo4LqyQNMtgjts43Ma6CvJNi"
    b"ydyGCjedPyl/vLNcC3Yn7Kw++2zg32785vtnf/tb/cccjutQU4xL2xRzZ7fcnE2Fwm+qUn9WlNtzxpXVkuMt+NWf3iyE+LAqnjgM3c9k8fPyZU4b"
    b"Nx2wsz61ILzcN/eO/0PvD2ffPNWVfzwHuNSdzVIjfO3jbaBL9QvWH1s/4LszjgXv1WAy8xZ2U14Vr1AlxyyD2V+PKfvkglWQFgL8QAwwd1V8kWwZ"
    b"kweyfXIfz9vvLnU9PSi1rOzCHqTejaWf0CXyP1JeTICv6t93zpp//9vnv5yb+771ZfnbbkKh6jsN1iCn6LgOEQdBVjgC5rpMcd7w5bWfteRM/ozK"
    b"n/9MkrgeA7iKUBDWhtYHcbwcnEorxWDUk8Z9+/t78yefB16gS0s/wbeQ/C3zXoJDRHQSrXizu989RlJMA2BBFZE5qvHDq8fvZ0AX8xdHmzTDKiJu"
    b"VhGK0oBIkSytEF8RfI2KAqhnYL/YBO9q5t5BdxUl4I2XtvK3bhjO6Uo3jKsry0pwLkYWH/2o/PEs4MYru1rnF+yKxKSC9WJvwf0vFSo2+nWYRfXN"
    b"8byf3yz8Ms+VtXq85sTeCcGRGpGcUe/It97Y6wVcHHYVjrwfsU545zwTlrP6c0vtf+D/ULpRuDthS3OP+RtYDULAtWJmFXkRbGGJqCWyLKpKIQGR"
    b"HOrl7oGfSByuUhQJpzm/YFT6W8larx1qo+Kkpx5HHBuWblOpsV3fqIN+AOUfK7fV1oeuXvK6DycfelNcxv2hvUYT9OwyG2DHltQxQqwF7gova8Vf"
    b"1p2b/Fnd56lROI77h0WrsvkkW3KJpkM5LlMp78fWRfCChY4NY/2m3NC6zTMq9aRuYWeMUogA2mfn+0TmWn3uTrGnn45AJKxZXpO0Tik4UnLsO01T"
    b"jCqiSBgKk3FVrGGkgNWEpYazZaGo1PAWdj89gyttQ3t6M6zqTNhttxXiNDlH1YWOhV5S1b5eL+3Kdi65y4kp6itGDquGrWN9jfQG0og0u95cCLBk"
    b"6YZ2Tbpqfw/rvNpdt0TfJl/7GbzLLNE8IUpdyWxCWKUQHAmpoQbEvOqyVqMdjZ7GckEkRQ8SduGKlwNEg/jhTJuEPUy1e82k3Mm14TjtmnKvEScR"
    b"C18XZYo3xffEAKwslQn7uL8LotQ7/81gC6dKkiOvi7gi+IL7t0irHyHT3LCfc2w33woVHBaov2OY0Cz0KPLrYLlvBde7r3uGiBFfITkA8rncl+Yr"
    b"9VptY7sAW62L3gZedy9BJ4cF/Y29LK7gSFdeV57pi7LTFeImZo+oKxqLWUyoUWUpKOmiEmIOnbouXMPCHdV7yOaNd82vml8t/YTsfhe8y8vi/RfG"
    b"Ve+CDXGkkH8XtBNmD7xZz+I1xQBedazviCHxO8392HFZlyCGueIf8f0qyEY1WAbnLquZ8ZdBGsy73FO5P7CdYjRu3zNrD6bcnYTR34d0oMPYLLeL"
    b"Xce8yLgfvBh8GKimeCDO9RPFHtzRaW00QeYFx2H9sfOn9jf1m1dJm9L2+Zd54i8VZxtkHWgoKk9ZpsaOJcXBm3KZpOuQ4EhRnCqih4N60uz1u3Pv"
    b"an/kA2zRrcsnyph9rOpgMzHkKaXPc+rC3iAbJHz/GOYIoioSPxy5mTSqfXHUkPhNXIt4lPnSJyIekkO0npojMgEOHyJ2qOeU1ZvgsO4MGeQG4/YE"
    b"wL9WLx8g/b4wtsQgLgtXiM7zy7i3WM/pl0QC/tCV4oKaSLAOnbdx760VfBLH4pul2h9FH48FKU3oZxXgjHgzoX7oYHzS4fQUqC9D8B6wRsWjh8YP"
    b"N8Rh0mXWQ/KRbcNIronmo37//R9aP7Q6pP5SGqWyfacZdWHTkXURyZyEQKfv8+A6fzma0txM6jsynbJ6POuoKb4lsoVT72/FnzrbbfANf8os3R9y"
    b"8sgdOp/Ids7sQ8ckqFm15tQT/5uB8UfFq7LlaOjy8yCSEg1z5JTI3X2QD1jLPXPl9iUQaeDL6slX2d+Xz/N/qP0xYXOdWZd8LP+/FCjOz38Gb+a6"
    b"0grSFCfyElrEdazfhLrEVIwkNj3yGf/fkAlvvrX8o/XHk8/P/e7sH9Tv7VYQZ7yF/uuBYYyQ9QEQUiNa5wyzbrFBfI4qU1ckwheS1eMarUJlknSg"
    b"a9RVEG20JlQHVeXwzYH9SnyM7PU/JFFPt1Pk7nTb3XoiLcBm54UViK9FQa+P6djl6CSJDlX6Wx3yPaioBiLl+96N8rcwq5f+gC+U/oAuaddWHDVy"
    b"6Cm5XvxNiUtbo2o6VXKmIZM6tahMxkrplZBGPBlliFTwY9gviQ1b4Sa5pgVZ+rfPm1/hm2orrPtsp2s4q7KOhLaj92MHJc/4Jq4qDNZyv4jv0RgS"
    b"oevJpHpV1iJ4wKr0Awy+A9VZUICs1Vsjdoi7rvt6yWrC6k2jegORwVCQw3zGSQ2TSQYV0GdKoYLVY52BFcfYbq+xUQfO9Bv4dfZN4rp55dzSmyXY"
    b"4TZkmGaVHHtRpPlF0l/KvmiJvaxdzYX6GmBFRM2BFFcgpAtrkhqwB2yEvmjXmrLfdS/99nnKi8SF3g14D7BkNXuuMIokHQnDJ7BjLbGqiK/DQmEd"
    b"4VAtPSt++VBHwughgNWiTRKXYJg1QqRYejeQZf4P55ZuvHu0o7dXe6Z8V/1aaiT4cySDuc4cZmawddxPqF+ikFMxNaqW2HXpXVRK5tpIE7wfFwEG"
    b"1flT/k9P19rfPPqx9kfoInLj3UPvotL0Rd+fnC4qKf5OY1GNZg1+0XNGkyVTLDOfeOyEBrOIbgEmMI7Weo37mR+iVsj/EM1fWix/O/UR1ugCFuDv"
    b"CLum/ja56HiOqiJyXCgTNoFo3BK7GlcRO6yqAfgjS3E5ejm6TXKBaydoI+zDcCySAFlftcyB7IDgqG8plMUe52Zgy2wqWExZ/f3BZ5xR8bOYVBD5"
    b"5+UmIcZCqVa8ch8qPOf/VAjQlXlFulq4HHgNPUZaP+R6k2QlZ77LT/2Z4uysQiFXJa+DMdz8rEPZw7eBWEeJFmF/hKBL0E2XutZ0T9feLMG6alQn"
    b"N3TrnursWwO4ir0qsylvquoixnkFnPNYatgswN1UTEXsrKJDmR5bp/wmDtPo1H1Rd9Fc14QRvr2aDbDWM3Nfum/ch511CcF/QoaZt4NGcsq9ZKdd"
    b"0kAq94EYMGMZJq0RqcLYPB26F7C7RebWD41ryDKy/BXgSuaV9jfZ77IN7d7FiMGT6TmXswSnR6MlAoUKVle5QM5r4OYG4kK68GtRIPbG6qJsYckh"
    b"8uCpaUHfrYP1eylG6P/XbbK7B0ImniocdnI1sHoY/FBh4F8YEk4PP4f/OKxFDOuXv4lbTBg/jGmuRdXw+6mHrkpwonq9ud5yd7ez2Z7rQvz/LdTD"
    b"FDK1dLZnyS7dn9lfcWx4V/zlwdXQDcY/IhnsxyjFSWVLg2ZP5r7x0w0k7NuDugBQ/77cfCxYpRg8Cb0+O9LzlC2RPZoPR2Txdcq6MCQAtbuKeFWS"
    b"1KimGFhf9UDw98iYv/yTSny+Pc08tnn2kw+SMkCwkvkW/jDHwi5in0UaA9KAPZDrH/J0e7QekkCRPBCP2xTL0YKoZfFkGDjtglQwv4Ost4EF8jaJ"
    b"UrmBdSabt86f5ZVxJxE13U/kEwiZTzR6JlzNdqWt3D7iTiFf+q77NrzQs3XDAt9vpds3DCMgD5a/3di497F676F/MQyLoWLux7YppsUdEd/E5ai6"
    b"opfFq9wsZCFYwx4GcbxGflOVl1CiSY+1yJOlUJdsUDLOWwlKSeidkkBepMnAk9Bm8HfBzEA3fRH8gdqxSoC3s/eg+9iItd5Bevqp7qAjWMeA+hBQ"
    b"h1gmkQllPBX6zwgPOcIe5NWFl3yqSCoSsoXPRPOiUUEOFsFspNeIas9Ft9I147DbOwE3r9yH2Qc69+Cb3TrYv4csm1eg5v/A9gCuY7ZgOfxpsUuA"
    b"iUajb6raFLOSK4JU7jS2CPY7JbXIm2I6EnqOQVWWJs1gfEWiJBFGp3nOQLAxMI30sK4w9YGHgVYafAXLg9epWhLBy+29ll4j1H7BN1HTnd1OK6xv"
    b"S3FNkG+DyewHgMNkcSk2xRpEB9EuzhUM4ytE0+I8cCaLZIsRLZHTkevSsvAu7AJiBHPTDzCP2n3RbrdCli7fSzMbt6GOIm9D9HZgNeX11KvupaGV"
    b"sfWRrXx3GGOZE+JOcldllw/BGu9UtSpCFTYZrpB3RHwdDs/9cnRIPX6YODwYX3ak6iR1inU8VW2SnMfYvFVhX9hUqN2Lfqoxrwd7AQUz2e5NIx66"
    b"Oq0DIAfDitE1UwrgpvqPWhN5cBu/SjZS6mAPq4hr4o0KCKEArEpFJEQGsN56VSaI6osalkP99UGAmkexGg7F/Jtgq1/pha8QUIth6FOX1w0DyGyf"
    b"7nulq1OvlD8+Al+Na18Zr7qoIJ9h45aF3xJBxDefBD1yDZG6qOnIpE9uqMNyQ6zgiOuTg0TW0dXjppPYsW/ieqQmHsZRcVfRRmrAMWJtPKi1Tdj0"
    b"9mznBvg+5FTbC3ftYDwjW09N7TuZ23LDnU3pduV+Jr5GRzGPoOO8NmGSZFx2LQrWWy1HVylkir4ogPOjANuVTUc+jugIlwiWsa9RGWuB8YS+Tsw4"
    b"4E6DFeDGbfgSBKtN1e/vvSXXVpYdiyOLKMCRZ9+smdY8EnYdSyNokI3LFhOqToZSGw4Pq9hxVfHQkXJRuSqDlaJZR/uOmOKhP9Godv2YJBFEfR6T"
    b"eTbEYDwB2bTZfOmTS0SauX63eg9W2D89gLr+0Deiei/FAlETrEPXHlTi/XQPC76gpYsXI7CYUZBJJWAPZ8Wz47CYKoUr+lqUJLJArBE0cWSsQaaT"
    b"QQbyAdJMcxc6ZvYnLAm7A9v5WxNGqOQx86F3Y+OTWgS+nv9T60vH4slXv1yt1T+yFQagw1d65OVDrkN7J77JtX1uOtl2lNJIEnXq+7HwhmBcVqUo"
    b"U5epqRhwnpQhNThLiixhMmIGDBfeNNOWdj2+jq+r3xdujmyVgxHB+g/EYbXhjnbXEw/Pv0GaPWOAdZg9C/5FZJxHCJOlgigqJqReTPhwRJVcdiRZ"
    b"A7048iIWw9tApPivSDc4izwv6ZF7WvEEvNjZb187uGqp323fKTcngLm6tIVsQv4K31ZaP8AXlZOvYK/1yHt8t5ZeFT5WQlSZdVRxYvJnp4t+/fOG"
    b"zJtJqQCNQDeHvIi8sFVegWBU/HW4IKyGf1doAPtxWXCWUeqa2YddEEbHwLb+LXwfLAWRBnb7rjh43jHqsxCbXYBlCW+JBoUPBKvcHuZXobvMJk4b"
    b"zyVYF4XCTZIkWYcS+lrkKR9Erou+4P4e2aHNnj8qu05YJiz4LuwhKcQTyEZfLZnrpb0kiNpq35oH4ur63T/62OCbUyBCTLyGqIC3cWf3GTs9dvDk"
    b"sVOhVFdW2enTRXEX7v9FS47mUDLnDNIdnAt00q37aWbAkyxDzhk82zNA/mVwnCkPLrjMe92m2h3UWU71ejvt2oN+dxkzPbIisSWl7Sj0UYb7aVIN"
    b"K07quM/93Qcz24Xgdxu3b+xdtEIV6eKDFFev1xF8zJxl/obREapnDLMxfln4ulTyqfYmL6JE2iUuERmwaSTTjztgJX6Kccgwtpmw2a6v1Sdsqrce"
    b"7XRaZ/Zp20Wwy3uNUIljw1hqEYfAST9j+vO8n9vOpZbeLOyq9V5ilWi0z4PQH8u4OrA69/3f/hb/d/3Eje/vvTUb+u28wBWMEhkEbbxZXmrYM+kq"
    b"yP6wG7BBpomGVSl56aHU0UMmyTSnkK71ag8mjPfe9v7wT79HZlZm8IWzb4zbhbg8SKAXhB0RZWroM7aY/s3xpMMK1bMYm7Ilti9qXjTP3PDm2qD+"
    b"p/LT6715pfnVneVfrpZ/hLX0XyHr0KNQrJBLYqF31bRYhcppudO8N/UR6sDlA64p3+tA8xLiPm861Zbdd7rk2N7ZpvymU8PyTEf2u6GV7qX6dejY"
    b"Bp2Jpux/CDbwksDpmo4VqLMUFZFXBG2suZCNpeBrsHn2F8hOCGMTwruyBtm0oDE457RbzXuFu92m+s01nf09vpm5309AN22AcA/1aPISBuOHVeNx"
    b"yTFF0F2L1eqf8+jdtHfDm/nJYRpmUpE53yrdf3pQbm91GHGj38CeFxkiQ1EQe7RELosNAhenNSjFoXaJCJyA2h+R5Slwsp6uNepqd+oD92P3zt7/"
    b"C80vWCUlxTmf/csvmsrqPleolKT9vXll7vuU19Ur6kX9/Nk/NK5pTQs2PT3K6RJA344iMAaw7yKJuPHDeQmw24cCCAA6WGLSAuaac2kr80Piuugt"
    b"rHCBs6jU91r0RBmqigAoMXFU23Z09JOT5fIhV7QufJSjpp54MvFGJ3wj0wOOCbuVFnamzCsgX2udud53lI5VA1YqNcqmnFcNA+ReI4dVFhPBak+n"
    b"tdqQ/W7iNdT9QsDawtd+fHNuL9t5hUVpBr9Ir/7yz179meJ81clrP6s7V3JGoSp3T7xu/A/+5Pd/mPv+l3OBF4+mv3pNmkiPjMeWDatgB2rJsfkk"
    b"SoNpkjU5SQL1dOSoIJwZF7qFNCGlgUpHKUDY5pWJ1/q32e+ge1brNmA9dIHApiQOT6aKM+5nUKe+TU4CzD1JMouW+yo/vbXCCt5zANUvbY3ttu7n"
    b"u/sDd1nT2KhgXtQmSY+0yC+DNXsc0SYZFQxyzyC3/Xp35j5giEaoMZP5ofwjapKD3GIHUVdNVYeaA6cY50IieoQaF2q03oJj+d7M1dybKpvyu1NV"
    b"JxvilN6zb9r/8PQ7ZObkqxvfW3+c+z773YYrhOiiyo7snSg7fRlEHvh+LInNkYOVFBxnzDmbzflbWpN0H3GgB+078AYrczthd8bR7en0tQcuIBT/"
    b"QWR6bE5S0fHJVHjS2HGPIzD+MkJ7l6zt+q9AzIavUDMfKrdzbUOe7QCbB7XdQmpMI4tfjQtF2SJSw9m8ReYEyNFmp3R/DuRL5Y51R28278HX9Grn"
    b"dc+E3xmaZlk4yxwDQPIHjL8NJfib3UPOJXv2Xr99nZ91tO7zb46PZ/Yc6wuHFUCj2lXh2sHAqmjeOg1rVRbe3Hurfl9u//8Yi+HzKo3222TZSdnJ"
    b"mhNV8ZLIWZ4CI9BfM4aIi1bp9ldG+V6z2+qtxB/Z6nfzrbSt0YP70+jG0HlmH1oiSo9MjtGpOxJykqriXdFJkmect4FSrxJEE/v7gdWln6D2DozF"
    b"Q3QZq0DwILJOCVHe/UTXoVlFkqSNt4U0U6jHDlAvAvLAGtjPE5anB+0uEbFC4v4vg8NIAYfgjmLnsTbUxLrL9AfzqRTvlL37QG+G7s650I3TcUtU"
    b"dLwp/1Va2emkzCpFD4g/XWmLESsO6apj8Z9+n/8T7DmWgk9zz8zzV2CXoyWJGm1qas2JlhTXoSLZsEgjmBVinEJ/vx1we+NVC+ls9cs9xQewpnBg"
    b"/6q3kI5BRIz7oTY0A0sFHJ8d5zoki4f9sk0iNjoUKvf1uzutsLrDuEqukbr63QnXdV81o49bIyqLksU3HB4/TGlUyo6ILoEMDQYbCa0TvltdAiMY"
    b"2E4DuCfN3Uqu0P/EcLHauKqwW6LJ8AvCDKyIiQYn/P1ErRfebVbvlZvXTDyLeS9hV22FdeNDVJ4y57OSYlgFm/NZeux3p7Azq8ebpAP7UDf23O+g"
    b"AtnMS8hRx3YRMgvVRY0egnVTsC7iwxGTgpBBv+0CTOurteVvJQDsT1vgWpSbQdzb7T646t0JVjAB6udRfF344wgNGHlR3DdxHUqTBOOPIwkg2o7Y"
    b"NywD2+d0vA37+yHDhGXDtUJXsHKwUDgB+HhbvCm+4FBPTI/0GT+VVRrsJc3OzP2EXdi5lrlduDuzjzvKiQSaCjWxp7F0gSrcIloXLYZNc8qYDwPd"
    b"vuueOecIyOEjn1yh7VbjPrxxJw+uO4udd3aVZB04yb/607LT62dcWVWKplO//nnf6YpYkRugosUbv8l8efJV4sLMy+//IDfY3ecQTTRxePjE6ezL"
    b"WW3Z3xwXqGWKIsDSmMwE/J4ZOu2ROuWO0ma30pZOa7m90cMLFHExfgGWGlYhkAkLxOvSuzKLHHpgAY7OLUOu0qhP7il0pFjsWyubdzZrd8rtRjzB"
    b"rwmpUAu/SLIc/VhZp4S98V+H12BdzM6A1Tvk7AajSbHA+qVye6krjXhC/U0og9kDeCPssioQ1PBdnC5WYVBK5/p5XtpV6IAeqehBpUPkrseLPSvk"
    b"Q7LXj4CfpXcj+NrB0wOCV3DoVV7c59dSh88WxeUlfJn37eej2g7uyubE669etP/BuLrxQ+2P5fNP17oPdqhkKVRbr8jI+ex0dkf6/cRnMVWSHP48"
    b"00zwLKSu/O3YeuHmVUu+3QoQYLl7zidmUPxBYY7IIurh3+Ivho0KTMLJsCxhi6CDq2JTwWyq3wdV8xdcrftwb87tDTh6vUr6UqiHaeKCnyySRCrk"
    b"w4D75IhqMBTMWi2ZgKMA+418yssrjla805cSOMfoYl/hPAB8cJErwTq4o2yMdYyRT5f6OwkwS54ZgLtF7lxXoxOcLuKlT0510mu+ZirblxAgaTOh"
    b"9Yy4W/etro6wtnjsTNOpplP3M8bjyo6UnDGdrIq3sK07ieulPzS/6vxpaMW8srLcrSMPLgbvCtdjBEdqTjSd+u5UXbIk0SLvCF8MY7NeUsUHc4an"
    b"ut6NFGPxpw5is1PkniDfBTTYoNAWXhcO9Qo7AKpWhYXAPzXwhtlfIzR9m7QTF4kRYsELsItdCU5ptlPp1dJE6BkyzxZw5/nDIrakDuyI8/x5zjVG"
    b"WoD0gdPt7LQXH+TaCh0TLrmn0v+L4D6jjtXFfsyVcb9gd7BMSDCgDTRTUz4EIOgNstfb7u0EMRLxj5GngqOsVOZjbhvvMXea9XPGWOAh+cTXH+in"
    b"1jzFlNkz4UoIKUOs4DK73t/rLXWVWjrpvvD02II04vD9xDLARcQZbUcNGSUx1T6RHTXl//Tox/Y3lwAb7DWWu3n+3yIdEZLEm0mwYntSXaUIhUPv"
    b"t1HWb4IPvZX7OMgK8NbCuF+Jw17VAbI++IDVhOWFL4v7wpr46/wrnC5slO1B5IEJbyu+5qx2ZuKV+IJ3wC/3XadE9P0gxcxCZeg8R8UuYP0DomEU"
    b"sP878qcheWCMNOI811PnAA470FfwNc9FYsjXHGhirrNG2YtcNnuZmcyUsa4xugMrVLdvAHAzwIid/e4EXO3rBCzjauAZ6xYzFXVh5/mPuSY0gzOM"
    b"tbDkoa8ZSm+lvyP0EXkbQAI71OfBfOKJ7zF3gs7gnOc0B0mfjSHgsplfsOf51b52WxYb4FTJTbkpvk+dp5yXLx9qie0BfK6G884PRuNQWyHK3HBN"
    b"2Ix4JUOAJvGuiDXRo9HwjQD2qmkEbN48S0l3UtcJ2DOvPRjYB6car8dH3Pm+t4xn7AvccWGRMFlUISCE04IQMwxRBzPJZjfsZW40DWyTB7UgViCM"
    b"ZZYGy+IRvFnhLE/AtYTCgu3BcqIUrGuzvd2WuS8Ho7e7Gz0b3oHARPAhfRzpQ6KQVVYRu4VTwhijLhJGXE08dBV7bpO5ZJpPRBXTDxgP2ApOEbeL"
    b"g7GusNJD1dRfM6TkgquTamFr2P+AdGFFPAt/WjwqGOcdMKzgrJfSE2SxBwn20z9HMNZd3rKgA73FN2DpgJnnB3boUm+2E8dFPgubze6m2MhQYJRJ"
    b"cQyRKqUuyqQAPDGmRNoX3iNdFnQJagPQN7kb5J414v8JpgUo1i2+KqxBOCqelUyLpyOviGd52fSr4B9CfEYZ458QhFFIPiFo/0hwiu5A/jLYHXhJ"
    b"3KafB2h/BpPNmmZPIno6wX/7kz/zhkvpLQY5qtKhd78M/D0jh93EyWM8B/wxhWz3lvpR3wI557no1jql+Evqy6AxeAZ5GawmFqCHiQ9q5H3F+EVQ"
    b"RA8w3gb+hWHiaQTz/GZGGqUmrrr63STRig/QV/0b3gXv74LD2LpoObpG/jjMxNwNqan/FPoHBPdXkrlgh5CeFWqVt4yNowWAyzWgq7x0QbKoRfAF"
    b"t4hbHJhlXUD7wSfCkARywlbtK6b+JthM3QhhIBZOR/YdGVaxJT3864HmQDjjT5A1qhJE/VpbPd5NYZhMUiJdjJiXT3NQeoyaIMfwvw25wCp2sY8x"
    b"XNhimEwC5jpmWPTnoUL/bRLBnwfsvkxHmltE5BN6OhVErgoBWziNPAH/3sH8mmtCLJz/zMDx655abz/d6n9O8fyV+ENXJT7gzwyy2TqWjDvJmPCu"
    b"gT03hg+Qel81Ab2o1zwL4ETFBe8ziqkM9jB7KrAZ6A4YGUdD1aG9gJEq9FsQwM8CaiqfAPjOPmI3OzeDK9QadYV1Fx3l6JBh9kowhErERRKJ+Dxm"
    b"YLaT7Tapo9rz3D/LvEhDNY2d4Ki4SFYgTg07z/nIuO4rBBnjPyPlAQmy5um3PyEKmEkSeEME63++DdqJbMoA8GNtEERKPN86Yr0lGozXHJoV5nDq"
    b"AwtBXRjF0tNXvS+CABmxhrH8oNxzIijgLsNaI+5FGr4gTbm11CALZKPwK+Kh0Ji/1q9hdoTXKZNkJtRuXbLmE7eDBLcLWwsV4lddCWCXDfhPMNaR"
    b"SWYD7zznvyMjgZ1Qg3CVt8h9hnR7hjz1gQJWA+th4CUF/VUW/A/Y85wcdgM3ClG7R+winweRcXs4FMvsm3LnuzvdJjAfs7wmVjPRbO/2hIdGkTI0"
    b"B3sbfOJr9z70DgTPM/8V6Q7UkzP4lBmwkkBeOCbtiJgX3eKUoc+pW+xRQYHAxa61iT5mv7Pq0QNBWHKMIVYXdotDhnCSQA2CB4IBEnXW7mhNRvw8"
    b"lhTXIGsSzfNz4QtbaBhgtmKq2jMDorucgv2aFvkF7kcEB/tngmazTZKyqHFhoR92PswyqyRs2bzoCDt3R25QupIYsP+MYktxETHnQUNlaEVkh7Is"
    b"PJee2V8C5y2H3aYoOJQu1joH9mlbgiOBNAhUEeO8Tnf+Vu9GoSM5Jgewy1DUVZpnqXeIiFleleSB4AJzw/vUdGdzw6Zhsnk5IpNEwafpfPtUQCMu"
    b"iO6R+kMQWd8zt5MJwWSA2woQqCMgcqt9bbwmUV6CLN4kKQ1Ve2jyOh3OGGXa0FLXlLl+V2tacVwQaqI7Iih+vu82vshskpZF5ciTePmEcVtkbt9Z"
    b"cHWxz3Puok+da55fhQqY8aFB3ji3PFgYSPHXBr5msXmYqEn6NJTr6rQnOPKJYfYylsGBVQbfBr2BEMgIfwr2COKw+1bot4H/O/Q1ImMtc2xhz9gW"
    b"vo37mKvg53Ae0vUkKwRmwArrIPoZFvly9AMxxuonVgBPXI+hNOf5xQdDhswPN97l2/85NC+CnjxbyCWEYN7iQKXjLEUWl7ac1VfvLZASDiYaF06i"
    b"emLBhvp6+F3RLYLW0JDH7BwhWv0PxHXKu7K7KDME6wFF9nyC4hdxa/2d9tb9OSI1HNO4tDdVFEfpemQbcABG4F1lSkNzAXHwiafQr2M+wARh/yv0"
    b"BLCkbs9FCoxG2BKZF3GLb2OqWAB30A+wVW4yx0r2Wtr17TvVlEz4jG9i3WdY2IPoA/Zdbgb7pW/O0+vvQ7/gjlH/ikg46WJC1iT9TTATL3U1mqDf"
    b"z4K301dPLrMaeBMgTnwdPg1VoWR94U1YsQ9wJvuAPwHgrWpnv/3RTuMBTd9l/j1SxMoNzNF9CEBxyrqIxxHn+c+YjRSI89QKVUmW+he8xn2epdeV"
    b"Qm4GmpAHiIkrYO2BaDvPmRb0xISirmCLTAljjvErxtdhWdwW9oL3zq7ZUG0odq6DHPnczyNJ5zdBmRC+JnaJ/y5U6a8PRDHhLXiRbJF53XnRat0x"
    b"EwXYuPBi0OpCD3J3QE4OPBCnqi0qV/QXaLMvH6CeBu48O9crBRjAbu0nTGhZeBIvhLo4F+nNwCSzmhry5IM1aqREgVLSH3isLDnWdrRB9oy55MYB"
    b"92u3oQd6u3kPPbB65fQyU8NRRRTJ2iQGZgOrAuQUEzqNqcJSGbjf6q11pbjUVvPekLPR04qnAOzIFsKOu0l1h3I8bpH7kphwzTmzPSsOEG+Iq15Y"
    b"r7LmaaYuIGVhTdICbBYdCOL+HfofkVv8C2gqO5qB0IUBjEXwepgXqTQ36tywiOy93r9HZhWwU3YU+xPkYUDGG5cJogzisYDI3mzP3st2GkJ3mS99"
    b"PMvS1lOT1tmCyCQqpUJu4s5zxj9hpUFFKErCTCM67chu40GnO4VW+8C5/ijdHnCIAhIBvCUhZEW8UXYPViDWiLOEJvT/CDY65wwic+v+XwfXOUXM"
    b"74JKV/2u3b3KhTcTJaJvGXb3bVxEZaGqiLoINi86SJMT/jrWMsvCwZBSFw6YxwJpJt4zMBbO0NIT3jG/BGDuB1gy/wErFcyiSUgwcX+9v5Ho9iUj"
    b"k0h5aJL5AyPI+CnUgRI8E6+FPUDmu1EqhjXO/UdEESoLvfSdCGKcef4ks5kuxK2uJ55uqjI0iWoEg1yKk4OVsf4RGRc+EHcJfhOcCjpB1l/w8/zX"
    b"fVoKIHtbqyPFdd1jJf8dYI0WjoKfJMwSagBiUAEGSnAXqEx8yFnso73l7nYvQNsHNGBCCF3HzQtPEvZxDVgDd5wXgj7bPJJ6TqrpMuY4rwXg4xam"
    b"iBC5K/FWcgCf8OZT1VRKYADv9XeggJ/x0wXpgnDmLXYPZxl7HOYSFHB+HWz2JeBa6jbI/M3EczLT0X3QGGjBJsOWsUH0GasMlUEtBf+cT0+UupTk"
    b"Q///QJr4fdw+5v8MdlMviQrEGSpCDMjnQRPgAgL4koadYtwIZWCT4WVotafdVuwEuJ6sBIyklZT6B9FhTgam457nTIKoYeF4GK9DfVwCcAYl3Rs4"
    b"H3oSYAL8yGd2gnhK+5fZi+gqqz7YGRhkZvEysEW0jlnsM+Ll9nK71pPi7/W3sOq4TfxpcJYfh10RC8IA9wk89JOB2/7bwWFmMnuROc2coEWUiLoe"
    b"qGC+8+t9Zs8KvuAac2T62cxnLIoD1kjQw9FgD9g9/FVhG+8Ze4Iu9+UGvkYPGHbfc+o2PeHKdKw4rK6X1A9BUdBKZ4bKGCa0QgAdsNLFNfwr7GW2"
    b"iLaSmf58AnGoP2kx1JI79C3WKsCRIXRWWBeOYTbAfC6gFZzXCB3wBkiqmp4I0ORVb6UD8DT3hncM8Ml86iukgdcigO7iJdJpQQ2WwYpnxAXb6Tm6"
    b"GCCYaqfaV+rPpAE78iyQKV4reT1wl9sH5nScmxpGiR6HPeDouMmYPdTuJ508gP1FRALIWi52A9oEkIoqDOPf5RVwhuhiXxpVTC1QtHcCzHNn4AwS"
    b"QgHTYlVwoOr+Y5SN/r8hdbAU4OsEOs3XDhhcLkCCc0QzMRVko3VgB5q4DbwjrHHWJDqKJfGeMN5RcGWuE6X+SvCl9OtpxN9NJTB0aBYPKuLnYAZW"
    b"OXWWkYoO8jq4F5DnYMZy/d8wJpnygJGkvXo39OfLpnrpO6HznPPM/wvgSYI1K6Sk6f9/EdcCXFV1Rfc5975PkkeABOQTSEJEoiYSPwkmgB35yM+R"
    b"RKPgGIXRhAqoSKVEqcXOgAQL44ePI5ORCjVMBRWEWtSgpIo2KBRBiLQVqImfAIEkBF7e5957dtc57znlzH2fe/bZe+211z7vnpkM/bDX2S1qtIqp"
    b"rV4OnsX/07mtpyl6zG2DWqZb2E/tVmt5oMdfGtiP89/r9jbPdeJqh3dUOuIwTosre6+O4infEd5q9z4Vp/7WqIBjVweqA0W+buFIKR8Xr/un45R5"
    b"p3jQK6OqQJ1vDu9wcyIPhrtwwq+NdEVK4jc6pXzAqkO8xan6PHMg5ah9lla6L9ILtNkrV5tw5qqMdHi5VOjlYD9Pj1zBmkFUZ1WhU4ek6+6bnlJn"
    b"lQbwtE9bw/o07Z6/rWcHOCt3y5xanA92BxqBajzYneufAHTfidO+If5FOOl8HkmPRMP6fxq6ynvCKXSnuJ+oLCqwC4Lz/butCnGn6BQ98klaKvvb"
    b"q9S/3TPqXZprd4rJqsxJ6f08vCnW5A2lv3KLk0tH/dNTmlND2D2m+0JWhlfplOCJ5LZoR3yKdyWeHpsSr6cNVp79rr/V7rQOWCFUeXGqnRLynaYy"
    b"NcO9Eq90DjvPxbJ6nwsXRtfGm7xqqxN5LQ+EMOqsZzmmStRBZ2e8NrI6luXtlXf4G304ndtLrWZ0ZCNtUq47w1kZ97lR9zZvj7fcCvqX2bN5opPu"
    b"+pzN6gsxizrURu8dNdBaYYd8y2Qf0UVbVS5P4w7GGYevE8ukYwXtLTIPp5Asmui2xcvjK7HDnonpv5We4m5S7dQg6sSzotraIoVokK9Z232PB6p8"
    b"DXh2KcJZwCceJv37E0WN90R8sXasep5b6AuxTMy0qq35OGf2lT/RSTwn5ItDcqbt2O9as6wNMmQtlpNpBkXVQXeB/gvheLpzxVmv7lb91E7vKC22"
    b"9lozrUa5WJ6kLeJPYr9oljeJBp7KZfwY58sGewU8vCa6eKN6R+1Q+bRXrBMTRI2a4VW6Je6T6iW1GZrIitc6H9F4a7693cqWW2Sr/Fa8SIPEP2kY"
    b"16g2b5uqZSFOyKXi9/SMirqDeaSoEm2q1iv31np7eaz4LWVwNW2kVJyGL3rpqlz9zHHexTM5hwOcCxYbZJXYSLPEeFkg/ysWiSNULItks3gLXNeq"
    b"cm+itw9qW+DV4L1ELeFHyS9elyPFQm5Tm3gdTkF3iHbOpjdpjVgj6sVCkSr282f8CJ9Sb6o92O2+96J4lnhCvU0vS0tk0iq6iu6kE3K8NUaU0Eie"
    b"RM3UwgMon/apT5SjRvFPPAAxTsgVVpFVLJtpndggF4mTqsY75ma5rjedr6dskYFf6oUiX2wX94sB4ml6gSu9Be45b6u6Rn2mupVSabSQbhBFMl+O"
    b"EdeJ0/Qj+2kgPURttJsOcqf6mM/zc7yDZ/EafkUd83I5hU7RB1RENRSgUl6vKtU9PJlHcwX9hipoJd0v8mS13C0viAqaQK2wKPcKVRM383SS4m1x"
    b"RJ8J5VL6nsdxpar0PnCv9mZ7C7yd3khuokmUSY0ihC6Iib2iRzwv5or3qZa6aR1Nppvh0VMtaiZ/xA63AM8MNYJPci/fgkos8Dq8bvWV+kBN4wo+"
    b"zAHxqnCg7zWiWLIYK5p4GuY28Yt8Fw2ny/hcTrlQ4L1iHZ9Th/lTsN6Lu0+qlWo+z+A31D5oJKAeUxOxr2aptdxNE+QhWYr88qxie6jdIPNFP1rC"
    b"QWhlk7rRK/EOezcqVw3nDB4EDI/wHCiphwM0lNrpB9RhvwjKj0U3WNhK83iz+rVyPZ/6SI3kZ/jvrMgT34nHUauLUIufZvJ76hH1jErhP/JWXsK7"
    b"+QFw/BmNFQUiQimC6QjFqB7MdGC+gFerQqCfxkG6HRF3UYU4LaqQe52xf5nO8QYexVvVe2oVb+N5fCv/DvV+At27i1ZQIQVpDP2NesA18xfAnYm5"
    b"7TgBzKZTvJ3TaSwNoWFUQC4UcS+v4s+ZqJgcfoM3487PXEC3okad/D6+72OPZ9DVVA8eBvAQfoqb+AKf5k4eTaPpJnqYZtFj9BQ9CqXnUj948XgP"
    b"F6JnMnkhTwKDy/hbHkd/gKYehiLn0nx6iabRxzwGfbeEa2BTxs/yOfh7mnYAcwP9hY7TRXoLfXII0Q5gdjifgdK/Uhm8mA9yGo2jtfQ9FYuHRLXI"
    b"E220k+4hQXt5I6/lWmj8z8hiKrRdRhHk8BJ/wyEagXw7uQUd28vz6AB9ClZGk8ef8nq+n6/lMBTZogRX8SHOwU7SR0wVY0QHHaIPaTVNRE9t4ft4"
    b"MEYB2B/GpchvPa/jen6bW7kUzDdSE70KJqpoDjIUtIureQIXYczh1/g7dP6vwMBC7AvvYMwGwy/wQ/wK+Only1DXDVBFDdZX0lTKBtoWVPcN/gTV"
    b"KUVH5aNTh1E5LaVXaBHqY4HrPHoA/TqLbqF0ePuGj/MPYPIMeukAKteGiBVgfjndjZ6QqLr2M4oUZlpQwxi73I5sG8HJl7hzHrvCdbCdBwyPUjXd"
    b"BR0Mozisv0SnbsfYAzRfI0YENRhB16LiAymFCDojGgwNjcOOkoVP2ZSHGZf/hW74EBo8gk8XOMwKdhb0mQE8/c0IIgs/DUCcoZQGP3HsCFFoyMWl"
    b"LftjJgMxQrgcRD4Kj/uQ3XHk2IrfyCuwZ3Dnx84vkJmHGJnQ9liM64FlBJVgXAvuzgLDCWR9CRjSgG4AIo6AgseiW65BDq3gT+v6Mq4OXJdYQs85"
    b"YOQG6KQYViV4vRm+hlMf6Oo46l4PBdSjRg3o6SNYM4jGo0J3ofqTYD8YeH7kU7A8BtyHoNxvsONfQW6XkUkbGHGRexBRMlGbbKDJwmcfeIvB6ixs"
    b"2qFjjegSX0R1unA3CoaI+sJ+ODi+BtUsAsLsJHdhjC747cAaxX3gNxXewtCXAANBXBKZOsjMxucMIOyPesQxH0ZNNfP6ncDOaPTOTcg+A7mGsNKP"
    b"XMJAcwo6/gGYosDSjb1Fc58JHYwEFl2pECIGEEMr+jy0eB6WfmSVjrwE7qcCe6L6QUr88xtEvfAXxpqIyS+IfPpgpOLqC//psOlC3FbweR7XGaBo"
    b"BQqHdRYZsNG2KciFKAauzkCl/4BKvoZdO773Amcash0FTVyP3UyrbTAUoFXlA17LvNrgMAzuzmLNBVMnibv9DU9DsWYQUElkoS9h1KYHsw94ddYa"
    b"QYA064PBXA5eMxHBZziPAMUFjB5g/n9+feA93XSQAsZecMVQvbaXWJeKuQQLQWCTps+kiR5HlXuBj3DfNqv1vmsbjj3MXDJ9kehLK+lpIPBnAJ8H"
    b"jiMmWg8YvICrB58jpud0Pol3KxmP8U33pI5Fpr/iGMpEtowutJJSTP5+s0aYV71Wr3KT6+PGt1boJcTTCKJGzTEMT4dhaWqgPQYMn32hmlTjUxlP"
    b"iZ1B20fMGmX2h3TYJZStEQTMaj9ZhiXLKE6ZfS6OFZpVfd8GXn8Sv16rK6RnEyxGgK8H/HYbLTomb81y0KCyjcbiRqthzMeSl9aBMHxTMnvX3NN8"
    b"uUnGpOFTWykTjTnBsPafajhMMSOIK6HnBL+28SjNOq0P2+SXUIlNfmPlNznpfHxmhW0sOFkBvZvqujrJWsQNal2DRMdrdpykFSU9C1NLy+jHNt8T"
    b"2cTMbqE5CpudxTEak4alX3CkoSoh1C/RlyHzGjAjwbnG50tiTejKBYpL4PSyUaN+d5CtMF6l8RoyO1E6vOpPARPLNl2Y0EXU2MskJz7Dkg/jlwws"
    b"E1XrIw0jZHo1aOb9SfwC3/xmBE0NUo0fn+mqRD01gw7/D9LlR3U="
)

# Matching whole-sentence female performance for room 8, also 24 kHz mono PCM.
ROOM_EIGHT_FEMALE_PCM = (
    b"eNocewlYU9fW9jnJyck8kQCBMA9GEEQQQRxwKhT1olyUqqhFFLUon5WrtbWopVpqS+XT8qNcrUMpSkWUghShIKIIIoMigwwCEUEgDCEh83CGf/O5"
    b"n0CeE7LX2muv9a73PfsIQRYSgXyhtZA/JIXYkC20BtoNfQX9B4qHPoN2Qrug/dAJ6BJ0BUqHzoNxEbxSwZV08NoFbYc2QbHQCigIfNsd8oLmQS4Q"
    b"H4IhnDSQw+QA2UcOkSPkOzDek93kKPg5QDaQf5Ll5D/kI/Ix+RdZTdaSt8kecgx81ksOknLwbhJ8x0xOkBqSBo2TH0gKmM9MQtAHchZcfQs+bSf7"
    b"wXxT4BM9uG4C79gQHWJAQsgB8gZrQMHvxZAztADyhDiQBxQIxiawRj8oBlxZAC2FVgJvEYgF0cDASRgaBDMOkG/IZuDRP2QTWUXeIa+RGWCcI78l"
    b"fyS/Js+S/wE/vyTTyALyLlkKfH8JVqQgdSQfEkOroI3QQehb6GvoNFQAlUBPoHqoBuqFRiEjZIZgmA37wNvgrXAEHAdvhC/C6XACfB5eDLvDXrAM"
    b"tgUvL1gFIXAdlAtdh/4G82VAJCkDaxkA1v5LniR3kfNID5ILIWQCWUgOUuTQTeQ1rRj8DUKPZ0+zU5me+DdwEJFI3cbkQfHsSL4zehpBkRrqYhjH"
    b"/yH34zHEXiuJ9VnDzaeMCfp4w05tqs5z1jQTqpTPzKgva3imVusAvpDyHe0F4xhvlG/kdQoYwlZOEyuOE8uSMVKZ5WgEGkKTQMnWgwbjbNK0ciRk"
    b"aH5vVnvh6wcvPeoPP41/0vU0oeF1a8Tb/Hclw2XTO61b6WdFFZ4HF6tWHvn06b83fla4szv+6b+vRV5aal6w3SXHJonWbFFqW1VqZazyvsLjo3IE"
    b"HS+csUzlKfMnu5WocY31EamCI9Be+ij9GHwT+t5y0OA5O/DB2P6wLeVVbm3Z49xat57jM0tRH9s6l6eBocsurypYgwYHzkt1/80ukV/CfyGpcr7p"
    b"luQwbMuzPcYzUqqVh4YKulZ0ZfdWD0aPpei3UlHxSY9eWbWvj3edy7jTaSe59LTTuNNrh1DHA3aETRTne4v3zJmBgNbsStFfmnvUB5p7rveCyzY8"
    b"zmp3GzfA+fYKH+Wi0hXtWzw/z/p842cjax8sYS5Mdb/LiyGk6shh24Gpbk5/vdzjY8Ko3cRljcZyFCH5D53Oeu71O7YQD2pfvGnRgXlS536hO4Ia"
    b"A6bdxtWDa/qbO7zaV3Sd7Y54W9uT2mVs72tMfOhVKqxD3pWqGLTl4guBPZ9S4p8kpSa6bNsdsTy42/F37lX42OzkRNrwkXeBfdf6jrxjfrj74cyA"
    b"7cDTjwW6tYwXkiMyu5DjyxsjvDf2fEquOrdo3GkfR4qVTT/9qB48+Vb+OvRV3qvEDuSdw8jkhHG2WeOh61IfmfSWH230KhX9df3Fzql+5rDtltCS"
    b"zZ/sTftyat+t6KQwkVOhIWG0tieg1a8juze7N/wDpoDV0YbvDRnqPOUSdQzRxe12HA0YWdv6r3MxPZ9eWgr7dzvWkfMVj7qvv2hqsLTUtXP6g8ak"
    b"6idGNaGiPWbV8Zay1kGRGoeRiLdpdauLXxTp6/vGl7Ls7CoXXdy4c/uehMjNdiEM92j2zqmed2SHsf1aX/RY+kSUCtevssgtP5oT9CKVyFgAolTh"
    b"iQetWLP3X0VRx5dfm1dsE032jQvebmm+UB/Q2ti7W+Gn+RNfyUzjrxA6Ck5zBKxs2i1TtbJeTnZUPi8u/+ZuXIXgrdLqY8twz1t2Zv3XcXOxvuXv"
    b"7PgVvHPKWx7YF9gnHP6gsJsYmtqjWWX4ybLdLNaVGtPhOHGt17olBWuuRa5YI1ua7b1CeJT8oJjfO9nkUd/QEvbu+liy9keCx9WJNzgcsCsQXhD6"
    b"8TORft2X4yffrnsZVqW5V/JHbUXZwFuayKnM59G6p/8e23Vq18m1u72viy5bckYP9EW8nd/r/953tHh0ncJzdpkRM/lbtdYXlAvCfve0APbyy6tW"
    b"rDm+XO1rZ1dO2TmFvDvdFvSirzHmzd73GeoSyMxeZ7tamujq5UJ1XC4eYXHwXFXu+5pm5xrqA8V1Zt7CWruJ5eIjMunKr+PoiZwvdm7PW1bgTrDK"
    b"po+8C2itaaZ3nR88NJQ2vGVykzYKzySccRnFyBt3OuxfEzqy9sinBWseLEl2i6EdUisG7JrmqnS0Lrnzg+KGdR9nSMJwPzCvV6bzinEesdlAO2jo"
    b"G+/s3Py8/+8vCop+I+7YNdGxkx5PA8XrG7bvP/DHwc/+rVz0q2QFJhwmO5oa0ptudioGct87jFimCi1fUTHaQ+Qq09U+cJ5vUMZK5NPMTyZDoj1j"
    b"uP5G39GqN+HPDvxT9jip9diHR4ZcTp5j4Ly9frl+e/0C5zk7fscs1ueMZvbo6+MqNhaG/M7MwyqPfTgr8g2KXhew48ae/QeMnwdGZns7MtzGgzuD"
    b"XsBPr7+QvkHe7X2/TtGgzaQ0sdL4qcJhW6NL/QLZ0pNrtZ/UhLp5pQqfYy6TB/quvxiq3vD4Qn10t1q5EGFLz/iUBOgD0wL8/c56SkQlxG6QDb+2"
    b"ONd4lW673Xut5I+mhmJ9plfpisjNN/Zk7//jYMCOvGWhjgcta/rtmpxrnGuuv0jutB2oHDk+8wu2jflMuM4Wsc9zrPAUBqSH+K06vvzignz7xxS1"
    b"Eh5Svdn8/HyNsE71xnf0FP6b3Zr5TUEPluQEHfZ38/rGNgVOn0jt6mscqmb87Xrv998d83NrKcpE14yVrf9qTrACy1mfd6wed8KJ6kG0kVvd//eG"
    b"x5aWtj7lCKzejh/lnHFIdA12K3D38Q7xTwi6HYwHhcnaRZeJ+YrG3rG2poa7zx68jHi7W6GCkxz8/baEJoX1Bef6Nbu28MdwdPxyR0JDflVEeUzJ"
    b"8N0vCsoeZytWS/1WDWwyfv4kKXt/8J7GCNKVSZ4f3Ayqz6u0uNyjfn5v5viQdgSy4Wc4r5nPmZ/pJfA4IuvyvwBiWeG5WSDHwibn96a8Qhuvv5C1"
    b"xPUMTcmpUU7nFtWEypa2Ly7zKZS2s28bhcOiNmEdVtn/d+LDn++VF6bVxajPeh75dNnW1ETr/rYDMbs7VhdK5QbB26Hq8b8C7geXVT5v69s51WwJ"
    b"YFId18wvCfBeoPMqcM+X7fWD/fNlMkkNfZlR/7GgS9YS9OLBy4w3zoM9mmO83d7pIaHLksKCFgfOy7Z1pcbPxPUEvThRLXnU/3fq3/eKb5ZlvDkN"
    b"Lw9WxqTEF+/9ZG9zwrKtaHAuJ30ivSn175QHAfcljyabBj706wJocaArDSx8Gpjrd21ehEejd76s0TvRtVPQThTOVA9GtW1ptmtKedXYGz3mgb2Q"
    b"HPa3LJUvTw/J9TO6ZHKOmc+NyF8L67Iri8sjyrNKY0pya6PH1kgerePFeX4el/QucWyXeP2Ix17rgb4T1VfvD98NuB9WRXa0TUxhiXw/11a/9BC7"
    b"kPCFYbKznm5ecV6k6wPbTiRNEzkseBv6Kr3pdeuKrotyUhPCnfLsC5auTApLCMK8fWybKP6qxt6mBm51cTkDxHr8L8bfzR2j1PSQ21tjdsclfb8v"
    b"eM/cihNYlSNpdVfvL/+zvJDxd3rT3Q8mQxMrxjn3/zImJ2ho/k23TrdE19NOdnaOjHZD3DinP7kz403Mm4Kuof6hKZimcn4aGLUiKcwjMHDeRrvX"
    b"NFwfOZzySlhX9ji/KqyK8Tf1wYnqL8ebXUs2B4N6su5vTvjvDnIVKt44oa8vL3TM/+buXDct6l+vG+cIPEZBFSWFPVhy2D9MdtKDdGVLBTYS6k7t"
    b"KFivrKWpoa/Rr6NraK/R18bWJ3TZybWXV30ZjHlfEFJwztSRdzWgnwjrup7OWWf8za2+KH8m3B1RuJOeGHZQsi9md8+nhdL6mfSm8sLYG4N5rve4"
    b"1dHdJRojjzN/MkS1smP18eWRAbVep53y7QU2Taxb2NVpeKj47fHXlpbQVyNvl40r8a32zIWlKwRr68JzgiSeXrxWY8LoybdznGu0rvJ5U0PXU59K"
    b"55rqwQvA7qldn+wNO/jJ3n92i9d/JRVPH21sLzhy7fffNxaGVYE+rftBYF5wfHnHardPtoePBmR7n3ZqtDXy/OiNpvzJ1vf9XVcBvie1TnVPTrhA"
    b"v0pKAlQrT671W9UUFOFxh7PKcG4kuXPd/9m9UB/0Iq0urCr8WeVIo21g5KqdxXuz99/YkxLfsXrYduPEaF3OnSPXQn7fVaSuaevLNaaD/q1aObI2"
    b"8xPpynOLpjxjHVFxPfs1XKLxHbUdiAD8I+VVzJued/KZSdTLxTfIb9XJtRkrwXech2lV6vODr1srn8NPc2sv1OvrF9Y61xjbM7Btgbe3en7+/T7P"
    b"zwN27P2XrY8MB4yp/FjeYN7GwulHha/LJ9YiyW63g1UrH63rWL0l1N8v2U3hIBH10qtM5RPx8rPdMW+SWqPaMnvOjgXjy8VnfCxLL6+qC1+3pNZr"
    b"lB9mmRqL7l73suupuqbrqR6sGfTFpvxJkdO1yIAdqYnBeyjxeOylpYe5+o/CuuG7g3nL/8wqrXxePSg1+dgOLGQvJ1clr85bdnDxBp86l3W2KaxX"
    b"WOGMcFjX49Xe0LKrZXt711CusY5X62UHMDx5tWXpHIonU85Mn+1GG+ufnKiuf7L5efiz+icPXmaOa+y1nzRspwOrmm3KmKQwvVAzue7l1fvPbpcX"
    b"Jj6sfL5+YIVus2CDj12IdOXlVXNWLy5IdQ9wSBbEUoSapx+ze6ve1DSnN2W8qZfLtFGcAveDi+vC68InQ8p8auyNlMKZa30PwFqda+qfCOvmIixr"
    b"Yc/4uR759Ou4sV3d8S7bmJuagq6zteNo4+rijYUpD7IrtzSb5GW6m4Je2ZfBx5cfB/jzNNB7QZzXammwoJKi0YwOj7x93Xq00a7J2D4AanyFcI6D"
    b"bg8vXXE7OEzmJnYhMsfpXQ9eztlbWDtUXVtR/2R+799wSYB4/cbPYnY3bF+2dXfElGc2oRhwrokpiSlh/J1b29xRO54Khzra+uQEXVoqW9oXXBIQ"
    b"JrviamfHZg8QxwE6kh27WmSAWfa82znVStlq7+wrW5q3LD2kfkGeYyL9qa5ryAsw6rmahZ+eqM6vamiB1RnOl1fditZs02zzjT2z/tyifZwTU1db"
    b"px+1PJQ8Ol8T0No1VGioFOi8IgPsQmRLlwc7LtrgU+Bu6xDJD6TUzUYOR3cXvp7LJV1P33irdVo0FxPL0smQEP8sFzn7lHF0uLnjaOPCWnXNieqz"
    b"j3wqk1pvqbNcVCsvbvwJ2Fy2NXaD46I7nBTl8dfc6riKs49OVG9prpcHGfz4DPe9fuuWWJbahSQEwf7Z3mzpDt48ElY7jJx829CS3iRqQ94hk96E"
    b"j22+7ODiOd9ifR865bEKDQ4jZAfa2AV02ZxNbjXZMWOa8pQvN20s/+xDXPsW5NMzPq70vvEtzUPVbf9wq3Nro9qUIyuwOHG/u/eC9sXpIX3BTUHx"
    b"C4o9jtiXMTUW9syhoZOgA8hajO0meYnmCj3A4YisclFOUEnAbu8Ddu7IIbVJnvHm+ovwZ841tRWpf1c+Lxm+w+nyv7yqZLNvLC/uVrRlKVsqsp4Z"
    b"mKur8zULa/sa898tUV+hl9tFePj7JQTlBDkugv2H5p/0CLM3osuMHxS2A17tNc3UVwVdxaNLsFF+p9tev7SAgYVr5kc5XWf3GTeNpHbNYeHdZxse"
    b"+1R2PT0zsBnZ7f1gidsnPZ9e3MjctD1c4JFB262gd3W/6musfN7XWNB1cOw/uBdvSOLj3eW/aZFvUFpAte+BeaedFnJgzFlpkj/qPt0W+krSve1j"
    b"vOE1c4NDppezb/2CfNl2Fxv+I8vt8Wt9eWCu8GdxFYy/65/kvztLjfA4uFj7iXj9kmiHmLrwAvdyFB1P7pS/7mu8UG9pyezZOBEJ3eVtcIjzil/A"
    b"XJgWUL/A1ifO6ytpJP8sdEhdMlz8VtRW9UbwNm34pP43tNfex7tovq1PrZfCoZtVbc4cj+sRtfU1qmsiykEbf2mZirDx8Z4MGVm7JurYJuTTw/4R"
    b"NinmQ0ONvTc7a5plLW49lSMXDVnoDp6r/UmPfJnCJ35BL+jmza759v1Mb+LiTMjQo+4VXZk9ue+HpvytEawkh2IPH2+JZ57jXV4QWTe7aSS6O++V"
    b"vj6/yqeyqeH84H8hmSTWd677iddrActWOdvQV4F8ONBHdoy1nXwb/qFUdQUe5/BsHzqNeGDeZ3wavfvdVc699on8DFqZzm38/GB2r+0A80P6xFWd"
    b"LW2FUOSU6FoorRARrPf4kDYb7DPZkd4U/ux8zWRTyNAN6Kh4t3df8CWAyB2r8aAMZwazQav/uPd9Yy+9i9Pv8XH7rAH24zfasqV+ripnhjvD3ejy"
    b"2uGOOIabi5TjVerrYwMf6uXC4TPT7QYFvJTlIfzGdtg2wmaUfgoX6+wmwj8c6BO1VT7f/NzYXjueRr3LM7rcXbhuSdSKGtApyhw0dLlhr+o24B5u"
    b"PfHy3YqDhmEYqAab005XXG+6CTykznJpvv0KYSzrCDxmbFWVTwROyKa6lT2aGBOP2EB9RlPQHtBaqPvxFVi0QT5zXzHUf/z1upednZHD760+tM2C"
    b"TrcTgJ3fDj7vm2/fzl5lSdb6q9YpKke2TB5SZ5g8aI6MPo5EFCeOE59xyHN8DbTiHbFSsI9zAfY3xs/sViwb/0ZRrVyj7bFcgD2YTax77F76Uagf"
    b"K9Ctn64cyX+nepPeFNwZO3hZ8wXcx2l2PQBUkl3I9cVgn0WnKTn6MRWmSBuuHJlTwpm4MxrF8eP72NrZ5TkWSmOcQx019rXiDK6c2mrsUmOKkVH9"
    b"x77xDDViSYEj6bsYEWgA7RPoJ0uU8UflyKi3POJtzJu4nk0jJ/XulO+YG+2+ku72jl8QJlMAjCxCHpPVuJ15j6ZwZo/mhJaHvaFcobezAZ8VbXA4"
    b"7cSWsqXZtlm8fLoAfm7ZqV0zla34abJKXWV6by0gzVAS6Ut6Q08xN2OZbq/q+EzYpD/Ig6H+Q0PsmRvWe+Q0e5fE6KLwyfXb7sKVdHFPU36A2g0u"
    b"kxsn2DOtqiw8ifYds4QfLGizEzltcBixUQoyOQmsfLorNZlMMQdrIzUBumRtvKHdsMVShh0i8/AfyUMYQEvDsdnCGcmYtzy6e/1A+AfF9Ig+lRjn"
    b"6MTFgJO7eZ0EWXDA7lsWQlSp1UrvmTGVxICbb+Ml9IMinbjNroSvF2bb+theEF5kezBJqpnqDW2yao163R6NVO0986OSPbN9tkfjaQ4jY+ErUAwG"
    b"m5KmfUerB+vly8avTSTpGqzx7BeSZDcfwP5Vzoj9V+wR0tuQoTbO5uldLCesvdTDXF8bvXAx+zErinOP7cvax8niXeGP8mO4F5jt1J1WtT5KVTP5"
    b"jaJmsnAmSTdm/BpLRoxoHisW3QU769XKkmG3Hqx3fq/HxzPTQRYrEidmuDd6K3zGne6IJewXyEfslomiT9AnW78mbOixrCFGLYLQw+g2dFvmLkYt"
    b"p0DIs3W1Pyr+ih2F5FpTda+mNZNhk5apZk2oXmTF8RoYpubAY/h+fAaTG0pVHxTbPpYM31eIVEm6D6ZIy2/oBSFme8S+QpTIz2HVcrYxV9JYpJwo"
    b"ghhUA5OKItR6+DwlnrqN9ox2DN3AbOUkg6ypFEjYJL0X5uN63SF1wLR4emiqYeqyZkRfgDXCNlSM9g5Kx6UmkQofZX6IGy+fyFD7aRaZHyIq7nKx"
    b"j+1mwVIWzE1gvaXVU7dSD0FOtF8ZPO63LDb1KLwYyqeS1HXUt7ROho7TKYgWNdmk8aPZPrQbRLZpVCNSnZmumTwyGaV6BeIZQ5yHGbQdqC/qDn20"
    b"eM9kKzhTmklnZbeyVfXESNL7OD5cH26yoJJxgtFIq4CM0AFoH5KO5rDWMnbw+jgraUZ0LaOGfgcRUa7CCWg36zRHx1EyfNFcShj1JrnFIgYr/EW3"
    b"Xpeqm1GPapjmG9afiHP4TmIXeQJaYOFou9ScqVtqpZY5G6WSqh9Z6tCL7Dq0ktHEknKv8NvZsSweVYfY0EO4GdwAZiPtV+RzWjKSi7jh88gNcD+N"
    b"yhrl1/EyuLbMcnQbrYB0szZo62azZtdoO7TntCWaPqMci6D8BxrD6/BWK2yC1VEqf9XAbKMp03jQwDKUkRpqH7Idd7Mi9HLUjZPBteFfZNvwCZtn"
    b"wng2SbVS4qASS47eZBETSbASWcqy4S8WXRelCjM5mxERJCbKzSn6+hmRakhbprNoz+hOaFcZRJCEWkKXwy5QFHwarrF0K2OVkxNXp2OVe1Ulmqc6"
    b"KTSJDvJA9rPu8tpFaXwNwCR3pJv1LesqU8lYy9iHrCejqUuInSDvgsiHYP3fMXncC8I0/mFuGTOM+pLINPbrRCrF9JHJ9dNd6hR9rjUS+oFipfTS"
    b"Ayl7rRbtjDpFqVZGqbrUFw3ehmBrNyWA9gbNoexDWugLQZWNsDI5O3jbhNfZ19k/Ux+TcfBlcpl1t6kAu0CL40SwHoMdTmFdZHvxFLQN5Cc4H+8H"
    b"yOJvPKFtAHHl6wsNKXrgA1ZCdCLnID4ZhydbT+pLNH4az9kYdYw62rDEZAP/CrdQc5E6ULGnOU02/UIVt4S/TRgnduPI8EwrYonD6yijsA90wxoF"
    b"BzBzOe3sKM4xnj26i/EG7MVr2mbKNXxGXTdbqurRnJg6OLZsfI02Dv8NdWYxeQnoDgpMncLkMwMfbg05D26ZDJheZkSNHOtRzmppofSgiMkbpVew"
    b"FcxReieUAztSTnNiuL6ogZYEl6PPaFeoCFVNXLKiSAk/ltXEUjDXMhjMu6iBvG/6czZ89hRAujLdDS3LoDVesp6nmKnboGJzA/6TZUS/frpvnD2z"
    b"cypUL7fIQNT6yN/QaPY+DoPGhUn6t6x2dpNNCquA+QMSww0HXoxAobgZEsA7UBmsJpREAbOFv4P3M/0Eo5IRhXQilQSdYJozjbeN902+euNssvay"
    b"RqE7g22Ga+hnyfnYZcsmkF0NU/WgcyZNq/VGylrKMxqTR/KjOIupVMptayuSDuLSSSnAuMgF4WuHZ8IMbiPtB+QNxYaaAK5S8AKaZm42NkN4j52L"
    b"2JH/A7Gpldb/Yn/O8vWXAboYzYUGk4FmXYisIp7B5bgMd7DOmNyMo5qdU5MTXWq5ocuUoDcRCWgNqJQEVMDScbxA5dWhZvYdkFGr2QvhGWwjrmSM"
    b"QHutGsuYdTllliUBGXSYe499jFfEyKbFEz2gS9w3DWlT9OFmsc5XPwCsb9IeN/xCEpQoynn0BGIgi/WcqfzJRkXPpHiarusyHaWkQheYo2CtCznJ"
    b"DBu6hjqXv19Qz1mXWUVIATMQjaPcImQUFdeP/zt3I+qMejBXsz2ELxgcHLEcwn5F3lsDdKsMu6DrxCODp7ndMN+01xhpMZrfW+3hzYyVNFf6LkqV"
    b"KVjLnslQz1fMVxz7sF73H2gIIVi99Cab5eIq51pxDiuHwrIswwsteyxD2ueGBugYulzsa3OPzWAK0KUsASueWkpEoCoaj1aO++IkpIDlcDb0Jz53"
    b"OsXXLzNe0vob27EBcw+2yPwZ9h880+inyVDLtGMAO6INsIllicF41DLmDt4PDFf6YtJAU9H2UQZJIfEX5Q3az4xmp/EDmP1MD+YfUAW8knaUMgw7"
    b"kyR9GsS4hL6YmkQbpBQxFlJEVm/DRQMTFwGEK9EEa8PNBy0JZArYTztzDBSMa41DU0VTA7Mlmp8sxeaLlstEEhPmPmY10riMcaQNj7MqrYAV0FJp"
    b"NfQ0vhfvGO8YastcBD2xfkFWwH50DT2R38RyZAQLlIJ7bC7DYs02jYCoxhm79e2WBZYu04wpBms0BRkGzOnmH83OeCWyyHzQEA6QwTQjVe/RXJzJ"
    b"01cSdehcpfvQXjB+YNzlvaVlWsVYFdiLK/QI1q/wUpSkS9g/A57zGRlAm6ZisCusoW4DfTuJqWC+pl2lJYNO8gh7qttrjLOGEc0WmCA1VepCw0nz"
    b"Jet280nzE+ttaze+zhQwnQGu6nWh+mIzz0RCp5ERlhfvG1oV7TQSzKhDEXok3QcaoTizsnibBbOsPk4fEgyfBzl+B7mEb6XLGH70ZIYR/RZ9wYhD"
    b"7PBCA1+vBpkrAtwkV3VGJ4JzKC2QFUlB10AXLZe0msndCuaHwAnjbL+u1RoAf0dLYJ0VFdvwuFyEAZixkfI31A+u5tPr0GJzAoXLiOGS/EDUnnKV"
    b"FsN1FNwUtNCvswtorcg62hrcHmJSLsIxpg7tqAbXVwNGlKfcBOonAOPRBlEG8yaCULcQL/U9gDEqR4pHv1GIp33167CzbB+um/gKf51tgXuMcyK/"
    b"2xxvuUitRHLg28ZbpknKEGOF8CqzHh4H0SAANkvYD2jl6GlkM+ME4k3MYGBdgO1FG6Tqoak12gR9pvUlkU38B2LiBkiJp2kCph+NXZpKnxBqTql8"
    b"9RxtJS7iTLPreA+RO5wQbo6NCnC4CupVZiIf5exAMfI1rZwIBpi/AXJHmDyG8Ar/B8Egz8f2d24JvdQ6ZvzSmGK+ROCgs7AMhZYVWLYpUjOm2j67"
    b"R/PEqMVfEt9CN7RDUwn6KGOu9ZA6T5mrumXKhtvZFWwu4sw6xttqf8YhkR+M+NDckZuMdlEfJwbWkf20Vk4C6kkmWxOpJP0Y7wdBFzeK080aAZ32"
    b"IWJnRo1ZICtTQH++Pd42gUxW62OhBnwxdZZygZlJeppTlG7jDiORw3Nx7dG80vXTMjnRoq32GxyiRXd5fvxwXho9hqhFrlDz6V+B1VYy4tkSdj9t"
    b"A80ejkIYzKMcBvMeu4ypFJjZ99jf0EosrcbvDWW6NVNDIHY1k6GAEdw3DQK2VEN3ABV7SJ007awMnMhW3P2Qqyo1OjIMoOI3gHk7AetLZVopo9TF"
    b"1CZWPTtY4AH02x2OE20tI4pjYaQQ3Xg79SaDsAkWePH8AMddzkmlbSfbDR3aizPXDbtNpcaT+khNsXkVqFG1ecrgrCctc59WqcXT2z7mjCpHvlF4"
    b"zsYZN1BTsSyQ96j4gtBN7Mcv4Yc6JjlwJRlcGSONLrABq6QYiTZ8G2ygFTE6GUpGOOooCLTLFJP8JKY75QRxhmjEjs8ETmjHX02Hz57QnlIxZ/00"
    b"t43ZcChAveeGj5YyXZQqdjDsXeXI7fE8oAOf6lhEDLfXngRKIcWRLRU5DUnC7EO4x9AfGJ+DPO+npVHvUNKoLdQr9Hvsu+hjUKsMYQk/kT/L6mTc"
    b"RS8R/tYknTewyZl6NHZtonwiVGkEXbzPmIT9ab6kXaIe+PDLx/uK9ImNE5nj66dvmUjAg5IFFaJeey+XQmmEjUWy1T5Y0IdUIr+hFsY9djnqDv+C"
    b"ydmVglrxanY+/Xdutq3GXinoZw6Rj4ifyVxoBPC+I5NDU7HKRkXYZM7o2bHyiVOqUP06k9wwdwbtPVM/0zQ6MoqOn5nWaC5rtMQk+pN9shsiG3ca"
    b"tvVyUTlzJYvZfmDmbtYz5kG2N7uVIiXfAPYbwXKFL1K92dGig6J0ux+AzaWsn+nJSIlm/TQ+uhMoTD3QIfqPNZOK6UcG5uyQdmC2St2o2Ps+7J23"
    b"vGfyvqJb+ZnOCpjNaadozxGPubMniedpJ8Q+B/CSBNSG6gZY5RCSTpRh7dRRKsmvEIGKETfaipyinNpFEWg7bAJ4fhngac0kMrlz6uJM2XSjYnIi"
    b"aEwypv/YMznHZZ0HkXf18szxV6BH06wBGIPWL8S8SVeNfTfIlw0OCocj9l3cIkaDdSl6h3MCdLJe6mYKCfRlpWDY9qwIs73qkG6nAgrDSrlmzjbF"
    b"G6INn+nqZuk6tf6cNgC8wxRPP24aYX4Y+HDk3Yn+2p6Rtwf69k/4qzzN35NhdJ7tdpdeWaxvr0zqPAVWd1BUBRhGsXkZXmocMO8m/MlOxjjHTZwp"
    b"dnb8CWTWaqlMcl3kKMgC/WwDeciUAqqhDlS/SHV12jIlm6qZbB97NKYc2fbRW87pn+ru74oA9sImL2tE+DDNQ0i6Vvue8dngU+3r5SKXBjhEsJrJ"
    b"KKNSK7EkW3/RYaZMoA+MPDu7MPuvpBnOFZ6ZXn6u39h+a7OQ0025j63QlQK+nqekKP+cZc7e0DYD3DTNUJRNo/Hy3b1Z7a9bH7xMb6rtSRiN1ByF"
    b"0/jNrvULQpe9DrMLiV8wt3eDvIvEHsCu20CGz6gz1FLTJWg554Ftt+NX0mbX3d7Rnj7efq759psFRznfUk7ivvpq5ZqpV9O5qhl1miZNwzIk6Pdo"
    b"zoBdjJfP3ce/2lr5PKEh9JVJfk67H/9BIPB4Gihfrv1EtTIhSOEjde4UUKHts40K4bBJLhx2VmbN+ltb6DcFP9lLnXVeB+aFyZLdCty3u9jZrRAy"
    b"mNFQLsiWV9M7pz4A3vajslo5pK3WK3TntK+mc0b3vs9qP9p491lY1fkar/agsWDrXV6qe+kKxfrP/j2wqSjqdnCBu1LQYD0yubs35k3Mm6nusHfV"
    b"StgUTsniGV3UvsyFG3wQmb9fmKzY4yupXvgbOk7JMifpxNMeHytH+sZ7JutnLgIGhePRZAGWo6+ZDOxLb3KuGf9rV9HNMvbrwAmSWiuWLV221fh5"
    b"24HCneL1TUFZLjOEv6r4Ldp4oT69KaptTf+JqY+WMHoL3881cN7FBUdkRfPn7j5Ge0Z7rpb68RPplUSfsVup/1g9ODoc/iFbwQQq0g5vBJW6BQqy"
    b"9I0Xv4WfBpd9UUDcafunszNUv1lgXuAQM7Wv639+PLRq58m1gfPKmN4zJ/o3P3euOfw05VXEW/3Hft23UCQ/wMHPNcb5iivD/YzPERkiC5M1em93"
    b"abN7zHpCNmjbJkqGh/rz350fxBSlqo3mIrwOlTFqkSTMZbKz83zNiyJm3qd/DFXX9uzEG22XB8fs7vqfS99A/1O4M3SZxLMOPziW8aa24uyj8zWy"
    b"lpNvkUme6Te0XxhmL5d6uZCuqe4jHoHzKjydffNlJz0m7VDOd9Ax88WZXIAltT3xcny0VdWhjSLD0RCugDUN39D6v/+15ewj4o7iOvVBTXOkJhjk"
    b"TuyGE1/Yndh3cv5+wdoT809zfgTo0PXUWJpdef2FV7vvaIEug9zGDBa42j90Ou101UHkVOAe5xUmu+W/Zn6yG89Wyj2BpJu/HC8byH8X2Nf6fp3i"
    b"lOpHPZ1UAUaUwPKBxLq977tfxVXw7u67ZSx92Jajvyko9qjeULx34oTdCck+1cowmZLRqjLJF9YmPgyrevAyqz1u3E8jxYoYfgDdXjvIJJN2Vx2k"
    b"zjfdOPP3+nkvSHabtIsT9zM/IyjKsoG4nvUD8XLf0Yap8Nkl2BH6Fb6K+w2t0OKsRN71Nd4s+/QPZX79k66hdbRJu02Llm19/0XN113/83WcR2Co"
    b"Y6s1fSK4M6xq+lFu7dXWwL5S0LdL4F0MGz4qDnDg2erEuySnnQ6AnLq4IF8m8EhxHLH5i+Kh8/iY2ePXcbNzbr0NU6gxnZLIb7Ozs/Pi5cAB0yff"
    b"nq/JuUO7Rn2Q1DqjJlinndw+MX7OSvvhdFnyo3Ur3H9gsGcedUeUB9y/V9z1NONNtqLQwmAuFz90uuI69yRYoJ1EdBootApRlku/e4TH3JVnwiLG"
    b"e2v5xJmBm53JnW19Ax8aAKOKpXQKVgM8ixNvo1UrBW/b/vn0j8b/VpXkvbqhVSKgX30q2Ud+J09rO1AXLvA4Qm2Yamg5/dfw3dXF8NPLHQ1THUSn"
    b"oFBa63XWM9itUJptq+OU0b6j7eP02o8DX0RORZJh2xZ+LAxkgby/i96l67koXzaeNXuEuMujOhZJvrF1pXepsd74J+0FRb8ZS/NeBWuLkIdO0es8"
    b"P5enlZ7ifNGxWucVgbJn5K9jSnh3A+4715xuW6eIwY7xvpIisiOyKc/tLjX2cRx35AG8lR5hw5V8Jc1zLHN4IeHZbmY8N/zyEes9263rsR0AlTSV"
    b"YXrBCLNfLZ20O8a7bNF//LWl/+/ff/e9I6zLfd8Oj3Oaghxi/FNKT7mnfh0XvjDd7r5JOLyw9up9zb24igcvywZKNF9RI2yC3Q7MO+nx0KnNLljw"
    b"gFYEvYIWcpaLY5yNLjHOhcC6j20/bWD21hDWG/FW1zPUHzncrTRZmliIPej6IgErVh8vD3oRU8LMu1e8q4WirGRstItawYvbdFSeFn9YvP7avCiO"
    b"5+yRd23/dD8Q/bXhcfertOGLhp/pmG2zq8Sz2fWEpF30kPOQMp9ohGO4v0qyXLJcOt2yXE47/WZ3Hv1zNvxDbc+jbkl3Yy/zQ8B0tOUEQyeetCsQ"
    b"ljHbDYeG7Jr6/865M2e5aOos+ze7pDA8tiw59Ns5yzqvs2zP2erBhbVZpcbSssen2zaNoMartAJhimOi61fSWnGy4DsmA75BqGAj77VDp9uU55Rn"
    b"gXuqO1say1plSBtu7AWZ+fZRd9nA9bE8fTASyT8ousJfzFZateNjbSeqdxWJ/pK1TI0JWBLRpkXVG5oTvjwef3hgU9u8K/wcfd+4rKW2IqL8fE3M"
    b"G+Fwir4OOsuuEG1wyLdnCA9zf6aT5An8FpnLWSOJ9mz0DpyX6SXxTHSNsAkg0ifKBqa6R95Kug/0hQylKE9YNzNG+V3cenYsfHzGdqCpIa6iqqSv"
    b"ER46DPeDfp68umTzj4c4X2z8rCRAJ/4P6AdD/eHP1DVlINqKgVaVHvNCq7iEjZt4kCdnb2a0QT3YbdyPXismXTHvtnnZ3hWeZz03OHzHLNA5jBT1"
    b"I+/a+jj93nLJmFiXCs3dB/oNzaeG6nNGs9oX1jL+DquKeAurB3m/2R1bGBjZsD3+8I09gZGp7l+xd5teTZ/trnze9bSp4VF35ni7YZKsp65kRnFy"
    b"WEbUlraD8hxLxa5DO3hyab6sfsHcGVWER7Jbul0fEj5bMjz3tKR6cO/7Y0B3inU7yUn0LloJibEflfXypNb4J8Xl4c/i5XVmnbjbcTLEe6Pn5++/"
    b"oMSrVhZKv2PeNlqmbnaijQkNlpY1/W0TT4zzCSrMoCloJdQSuAL+nTxu+QULoZ4V9bvHL7jlv8En29vNq8C93O4FItR4fDw05P8+HHA0h5G2iQy1"
    b"t4UgHchHlpP6kdHs3nUv1TUH/tnSHDSWDL+Q+LlKV7b+K3jPk6RlW2tCnR0DmFpjEbAta9nSTHbsfR8wPWWIwoNJe0oGRMM3Wb/GKq27TT2WJkq2"
    b"bZzXLf+SgL2AAwTOi/Pa4LAUvaFdNl45IhwuGd4EONvGiTHVl0Y55mCVG85pfUfb+uya4KcH/mlqEA53m3dJRE41oT2fumz7ft/XcSfXXnGN5Ifj"
    b"57R3P5x8S+961B05XDYdbVhmXWDZZG003dDWzaZp4oHOZ5rLALqd9GAuRIOVi6p9w2SYd4ZzOE9pvTijHZ8CfHG+QjseNlk4U6IpNfobRwGrGxk9"
    b"0Ed9dfhpftWJ6uhu9swVvtTZ1mfFGvH6PQkp8cxNAwt/sreht1pHNWnD9fK5541rJps1MaZMY4q+QZs0PTmxH+iIUU2KnmbNQlMcbX2uL74dPLCw"
    b"FzCDkx5rJEWMMMuM+tU0RZmnPA54uWnmFNDJkcDymqlloIMa29HG8zVhVcI60NeMk3ZZLpsWJa/23ji2a+f2a5FlPoh9FW0HxNcPTUUDLn9kElZX"
    b"A83C1/85m6IcHY4cnnuKNkPtrLcz/0yPdaz2tQsJWgz7IzKJZ6dbkeQ8awLX68S6fl2sPkd/Ses5e0jNnlFMy6Z8Rx1GsF756wv1ZY+zK8Of9byj"
    b"69xAvsUvsCzN/GTjZ8u2Ip+GLzztFMe5wFwGdZlSdX/ONmhD9V8ad5satN3K+Yo1/Y29WK9wWDOZNettkFOnRdGemxY5LtrrF+dV7HHFNdSxUhDM"
    b"yIM68F+IOnwLoTbLDZEaCtBfCaOHhurlcT0P2y7Un6/xqcyvau5oGj3BSBWCnQ5IDwFR33RsU1LYmvlzc2RwxxECcOTdmMzKNG+x5OlvqQOmqwen"
    b"uo3tj7qFwy6TA7PzTQG0TsEK9zXzFT67vaucVc4KhzD7BJsdPDbbmVXEcKVvpX4JOVhf6WKVOaPw0Il+24HkToDSdXNPcZ2vqWvfP/EGPc/KcI7z"
    b"Ui6aO18vitoSausjlzba8mwJm06BinuC0UINIuLw7w1iHWeK0x/cGdB6szNeXj4xAHT4BJnAOirOAhxN5PST/bc2vmDcEa+z5QKlWitmCI9yPJgY"
    b"nGUunDk3EvZO17Oia3v7ry2jdXNPYVyo7+/qUsuxPiTCplZc5vNgiWrl8eXXF5/3Pekxdz+o2VXqvFq6XFzMQhEabmcuNYqnc9+7AT4SCFiBZnJG"
    b"7av/01xLOjIWcu7yvMCI49zhbBMeFeeBHpDlwpZOiyrYYfT9UI/FOJs5fmhoqrugq+qNpWXzc3WNR7389bLxGHWNhaQCriopcFf7ngc6bbd3v3um"
    b"V5xXo3e2NyKr9cpwfmB7lXmAcoPM0Xcrz40M9fu/3/YxVtmllml99cuMbeZW63EL01xpXUCUoxFA8x8U7ZLEOG93KXNIFnQyaqEsHDVK1XYTJlBH"
    b"Nzuj2ta9rGk+263/iJmyTYnwGvIhhSFssnF2vC5aLEoWFNvEOta56LzWzN8A8LPKOVN8lQnTRJQG6zpTMKj5c1oXyyGsnswigiw9mihVrJI9U6mN"
    b"NgRg/yF/pvYzs3j9whybKi6VtZQiJ4QWve6y5keldjxk6Mg7v46qNz3vasczrQh9JVVDTwS6wIer4wzyclhJzB3oavZ1UayjwMPNqwKouQqRhG0g"
    b"vckMsgjfSv5D7MQvQ5HUWsQXzaRo8S+N4aAW5+7ML8G+oCqRXxn59DdoC72XrkOG4RpsxKw1rjJc0paq5ivgod29qjcP27a3lwzfUv9M38G7y9ML"
    b"byL32Pn0CFYx6ybjKrOIsULYZnfTLdoz23uF+6+SLi4GLTHdMqViz6G1jF7wdzLGBpqZugEmsSfGHk2eUqoWatotMsoLRj27mLUDvUJarLdMf5pn"
    b"TCuwL623sPkAL/KUHkALBYOon2479iFKJWDZ8G8KcmxQ4K+a/IoaRVmKgt7FvCDMFPu5JroWeyS6rpGEcP+B4ozZpn8RXqiHcFr0jW2CzWK2FWnF"
    b"o6ztBrpuSFupXQJ01XXqEbqCOYn+DIPuozs2e1njqx+zuuEwOWU5oWXPhH8Ie+fVnvKq+1XkcPjst6ww+2CBRGSE6ogVWD+2Gv6d1s+M4a6ztXWY"
    b"e8aiyvkFYF0FzNewxvIJfgw9xgtwiHHudvS1YbO/JzzN1SDb9liUuDtFBWuo+ygJlEPEl/hG8wqwwxnqSpAXz8hP4U4SNR6f2fbxyLuRt34dyZ21"
    b"PS6T4WY3Ds92NfsC098o017V5ekfUiKBTu4T9wKFVW43LarjfcWOZnMZvzJe054xVwh/s6ty9nMdkjCEb9D5BMfKxG9SEukiThynk1FBPYTFmC4a"
    b"JIaN5rkTlyWmUqPJ8qf5keWioVW1TtH6/kCfpLv47fxeb/leVSl+kc0QipB1ZLcybFI+U6S9g0yzh20D7fIBQrRy1jIa4U4w92L2D4ILwgrRVnuN"
    b"fYpjrGOtuIp7k7GPwkWO0O+Bz54JW/jR7CvUPqu/cUgbb1hkLrUOECtIUEYWvr5uNk+5f4KnkIzho08/4qOVI76jZdPXDa+BxjmPduDFoJMETP85"
    b"e82M0N04yYJE/kG2mfoJfso4ov8v9hclhKsX1oqXi4MFXVwRZx9HxJFyQ7iDPKXgpkBgQ/KZoEL6afeoRwCm38c24i+hzZRdSCL1MPQffG5nAnQr"
    b"dO0GpvmcNdPabIkz+mmaNWu0G81fkuGUftoVWEuUGtM0ezRZsybDZctFIh0yEkprt/7YrGmmcCZNs8T0Hq+kZNBW0khqOuUoZRflCLWRFsw4z5Kw"
    b"UU4E6ztmDd0etaFnoQh41aFpdEeGBezWKD2N7oz+TvOheaErmRGsaHYKq4b+A/It5XN4IRwH34Ec4RaYSbGhquDV8DxoP+4AcEStv6Ht0AZrU3W/"
    b"6GTa7bPHZ35U/qgsVQlB/oI9NM6dPS0zRhkPmXLMa6w78TTSCA3DBngl/AbCoLuUWuRb4IcvsDuExNDSgTedDAPzMesrdianjxPDjeH2cVrB0AE8"
    b"nmYfZHez8lg5rAiW4v9OjhF6K3Ka0kv+iY9Z0yyLzIdM801RxkJDnt5D16PpUkepupUpANXkM7B6Rm2c7dGIdWfAKNMpdCP6KOOM6bLlEuBdUXgf"
    b"/op4SPrBvhQJ1UzNRX6nLUV/QyPpNfRkxlw0FoPY6TgZ3HDeMd4gz48fybfhH+P9zm0FXnmz81j9zDLgkYwRRlfRfkUyKVnQFoKH/fR/Pp0yHjSM"
    b"6EP1T3WV2j2aKnWuCmjDmVLVLbWf5pLWQ3dV90rnq3+pv24oNXaZvrfMx6pxBfFfcpIcIP+XFJPJJB/EPoKyleqO3AQDzI8waBgtkf4r8M0ZxGOE"
    b"xQb/otlmdi7ItiquCozD3NMcCVvBfAEQ7w36mvYC0VDZ1FyYASEEjAVZdpueG2L1dN0l7U4wkrVrtHPn2cdmu9TM2axZP42Ddr3upP64Ic4YY9pv"
    b"bgdeFeMzRC9ZBeXBCRQ2dTHVmxpAjaSepf5MvUctoWqoC5GjSC5SifQhQ0gSjQlyKxFgeDCjk5HKXMpqYnmz77Evgj2UgHhdZcoYWWgfcoV6jJIN"
    b"t0E2EIXMwousA2aeSWL45f+8StY2AIR5qRcZvzalm8MsPRZ/a6XVA5MDT64RceQXpJC8RkiJjXgV9jV2CHuKheJ78VP4DBaDSbHPMD6+jnhLfgWP"
    b"UHqpfcgFkNffooPoVvoo/QeGkvEd2LGrTA/gx88gPg9oUcgbSgocAIWRqUQQ0YqfxP1xGX4DlxJPiH+Tb8j90B/QBegQdBEqgvZALtBdMpHsIGKI"
    b"LPwWpgS1esqabP1oibSUmzFTlwkD+X4QsOvPsHT8ayKGlJNHIRQWgEqKhp/Buyhh1Bbq3JMdm5EW6gsKk+IFy6GTUCGpIEqJL4nrxEfCjvxA/gJ9"
    b"AR+GMbD3v1FKqPuQufv1+5ASqgf1LmUhpRGugmMpSynX4e/AN11AJ7BYldYM7BX2CxYAXhw8HE/Gq/ESAif0xAhRTBSRVpIGdUMRoALDKWspf8OO"
    b"lAfwNWgLtJxcg5daU7EUvAP/jPgXUUhWkLeJJGIVMUH+P0gEm+E4yiRlhIKBvQdICPXCRykh1K3UpaB3OMGpkAu5i0RIDRFBbsfT8b3kc0hPRpEZ"
    b"WBx+B6oiz+E8OA3kHgL/G8Q3i7xCVsFyqoK2lGWgNWLfG97jFdB6TIMJYCqqozyydJks1jKsj7gIX4WXQjzqKzDbS4JFeNBG6XUErudh6WgR4zTl"
    b"f6Ey4gG5jtaOHTItwgvgAsjFMmKOIe3RA+R8bB25jXka+VGfbfqDXMmcheRYFMmmutIzicPkBVoavYKKEQE0IxpEsgCSquC1ZC70b9ATUeQUvoBY"
    b"SA6YLbg70k05C9+AHMgEwop8AXkQ0dQ6SgXZSWosKeZJSj59FVluniGaoVUWD8AVvjTeRJpYXxK/6K5QvdAuolgfpZqyFDFg7k1oBZZEy6futC5E"
    b"WqAfzXNn9xKLM+Urahq8zjRmPY9upZ4hHsCptH7iKaZDmGaZ1ZHhyFhKOWWsxFNYp6H95jFrDRTPjqHxaHLLMqOc+h9IDDIm0pJKK2Z9MFWpe8hB"
    b"9DbOJ4UWk8UXJckpw11KHsTDihhnsCWm1+QV+k3GKXw/SVr+RVTR+ozV5sesfHqr8R/CFT5LtVLSzd7kPiQC7bDGmJaBtT8GvO8UYUQrqM8NRvxH"
    b"UE9+dAlVikVTnWi+UDXgRzZ8I3rdkmxdATyup34LPTHGEFOEL8qjrbJssYwR/QDLM62LzM3EYnYi1eNjtimcl8rsJn40/4D0QpjpKSY10QkNvYkV"
    b"QBVZVxmuUO8gVigXdEIetcNqRS5B3XonwI2WQKeMZ4GP40gOzpyNIVzp7kiJJprazTph9dN4G1r4Q4xCw8/UJLiB2Id0kI0mV6oz6w6STiwznqWu"
    b"pDnRtpJS7JZpKXwbv4n0M/P0MZgzGsAcJZ8bXCwXaOOUUmsKStJPWPn6pazDtFyVDNnGjIY6kXJ8wKyxOOM19CfW4wYSzkGV+A+Qs/57i5Q7zik3"
    b"31IrrfOJLm4WXmLxxVcIlZRSVSONisaYaGQiv4oWC+21zmASwzR7ESRVdzJG+WxornvvQBtt55ssUz/Tr4v+i93QiozByB3OEfqIOYwKWBWC2UrV"
    b"A7MZ3E7BIfWoZsBcQXW1/0juVS2nvEEvEzLtfzEZo9UagEmoV+B4WKMpwEbpuTgEMuswt4SP60OVBmYILUC3EW2h7qIMopl4Ka6BpcRu02mogpqN"
    b"hXCplBILRlzV/WRh8szUYLyZ6IXL0fumJkq5+SZ0XUSlJGvvm+5APtxwytDUKWsan7A5ZPLTXJ0+y3Z2vKzxnllmXA6UWe1433iRpEKUomcB7lZM"
    b"OFIUzI9EtX4f7EI0YhdoN8l4eBBt1iDUC8xMPH9ywnxUfFDki0vVHth5EhUXafOUwcgZhyRa4UyQYTmQ3mOqMl2BMIpzzCxVa6iDaJTqb2jEJspo"
    b"0a4ivdlS7iVtl2nA/JZ2ArlG5lqjjK8dVsKlqmzTIdNKppF3SZuFh9GvUBtwkfFzmg4hLYNQC/+/xG0jHQOcDz/MzcDOTF8QbrWPM9aO92OJ/D58"
    b"v5mJrkXCZxeLurhPP4bqbaBacSbgWd7Un+njiLMyirOSmaaJZ4uMwuEr/NNOkRbZ1FVaJyPIwETHrOyZP8lIfiyLjuXgsejX5CbtFNYpWA4HGdoN"
    b"SsExnlpZwDwHAfVObzeEmzczSEs18IhmLRk2os2uB9mxg4vMCTZqZQTFkwyjMnn74G9hE9ajqdZHUXbbukJNpNRkZz5CTyXzlL76Rm8xVqrKgC9b"
    b"vieu0LfPfiDkUg18ol+PxS94CAVMR2q6WVfoD8izYyTh5dLPRI3d5no2T/GZLs8xx2aROU3TjB3m9uHfsk7hh4YiKEMSH5psKk1TiWS51LObRi1T"
    b"4bwwexiTqq9Tw9Gv2CBHpicnYlk/2VdS9pu30caMd0iFT708saMDOsqpFTe7Rg6HvYsW5dun46PDH7HFomvz/ottbw+caLRt9busie5+wQC6hB49"
    b"VjQVi15nn6akoD8RNfQY9W38jviivFpvdHEU2IGsnG9SwVfIutmblGRBkCEOGUR3MdqIVuO3lEiNFy/UUULUy52oTTaPKZnGW+o5dvi9oRhPN1u0"
    b"3aDWxpFGU6PJ39gOuJozUGuOgjrec4MzjhAJepNFBv8v6a/KJRLpEkMU6LzriR8JHbLJOnfvxQfwJYwG085Sh2EqNKr5GdbYv6W9QQuYLdRUbDMS"
    b"x4mk5xrbqRsc9EKR8TKxA4239FFI+jVzkTaSnywosuboUSMyecSyR1Os11D9jX2AC7WP7e69ZSqh182i4z8wqrh5ytz3LEs7OxkgWKhyEF3O0RoL"
    b"LTX0LqCw+ThpUXHT+IvZJF8vbLStEB2wk7AdETdxCPcKf9h2xGarvRSs92dquFmArhD+QW4hLgA96TnrLZdicQhgjkN+Gia6xzIyGjKkHDHOohA+"
    b"mjb8VHebuG8qGa4dh9UazX5zvGHK0K+L1IzoI4nt5krrb2gW7w16ButDmLwRmzSwFl8briTKqdwuEyi6UEeFw1GxitsuOg2upAof2GYB7ivlLoZg"
    b"rIaewf0OLic+mHabLmmfW+pmsxXVyjzlT5bM8YKuePnxmXWKbxQdWpGVp8B6AydyRltVhTO140XaM9gvOs3kJe0p6x/kDOC7A/jP1CHGLkYkmPGO"
    b"GBVfF5Xb/SrxsR136nefO8u56VYo3Wo/95z6a4ef7IskG+1qQVQQuheajKjgL0BHHTB/jXWb/wRRpes8PjoPrpoZmD03wumXdNf2MD98OT467Dta"
    b"qhpTCYcP9P00uWUyRTmiL9J6zt42cvBzVik2ZtxpvUp7zBJx7rFjuJnin+wP2DXapjhmuSS7pbpnek15ts2b+z+WWS5XHaKc6lykznlAVybYjHMq"
    b"2EoGYNYwk/QA3KkaH5h1G984sWx84INwWP9x4MPocGYP9VVDy5bmMwM8Rc2k76j+Y9Po3vdF/Wv6Jyf+P0lfAtfEmf89k5lMMrnICSEh3Mghiihq"
    b"8aBSVv6o67FYqqW6rK7VRXlVVktrUepiqZbierxWVutqWdRqrfxRqrJYqlIUQRQR5BCI3IRASMidyRzvM32dT4QP+mGe+T2/4/t9fsfcJSbopUg2"
    b"tdCRRVcDfHDHcxUnVZvUm9SfqdiTn2XaIL8OzeqwBbM0c2Rx92O6IjPC+SHXtXptke6F/zKtVpcWkKHERKfQG9BcqIGMArgz+PeKm58MpW9FPape"
    b"9M2NnuOtHc/NL6+/OPVsb8OK3ueT5cZ6fX9PS7el78FY5ESw6wAj523h5aF5gMOuhPTCe4p+9cbAtmA277Ldt8uvLbg4vCDaM3NrbGUcPjs5Shqa"
    b"FuDre1N12Pe6NjxwY+Ad36MCOa8Q5lI9gLteIOKhJOah/ePxI0NH+4ZeJ7RVvJ7oaGvb9KzxcWh91uO2tvt93wx/M1w5uKJX1btvIGvkhHMucxVX"
    b"iPJ5f0MIerlAL7Qra3TS0MRIdZgayLwpaCh0VuyZuUmzdTHbZ7CXOkwaWhfYr96sCpVVS0NlIz4lOMw1wOsZGCDBjdP1YP/TTcRE91joMJv9u93i"
    b"2xgJnn5vQ2j9+qbizqQBi+naQHLP6S5Db+jwVvM3ZB4aI18rFQrF/DTUxG9VXNceCBVFWWIKojdHxAZlBxeGlUeWxDviU+MKopeEbAk6G0Sog5UP"
    b"lA4ZW2Olwt/ntaFchq0wzHEY7KH2g+aIKeVk/Hjw2Na3xZ3mly+a1zelPE15ml/nqFe05A9qLSsmUwcLepN78gd/mC52Gbgx8u2+Z33SRGzNX7cy"
    b"R9MTQkZYYiJmqqLjZ0iBDQyFWmL2zW6fVQ6kEht0KGCz6qK00scszhCVA95+lRsLt5K+ngpHlkNkO2K7Za6fujP+maF7bMNwvT677fqL7obDjRee"
    b"dDdceJLQph6VWXvsR4bwgaremJHj0zkeDX9Scc5fotoljhD+ItihYM89yQhRVGlsf1R0RM/vZ6gNEclRETNPR/BDinQq/wp5uOS26ByeA9BSMXqF"
    b"UwuFklPuahvHEWeXWa0AHSw09U/cGS8c3TB8o4fsYntc2M7Q/Lr1TY7hapsHeEnS0DjS1vZ4Yqcli/O5vMq/IrTF16z7UJIgLVQc9mWCVocZom9E"
    b"rYxeGc1mH1eH3Q5A/TarNquuKOP8F2re96v0+RzzBbG7yF3qCmOWkFmcAvpjz1V70nSH6dzkuUnRRJnpI/BJGmj//dzwRTOrgSN1J/TN5nDsF4F7"
    b"6ojtfHfWiH7qnH2H0CEbCi3TtAUT6laFRMVeWl0u8D/lkZsj7scEh9vDm4Kk8i0+K3E5L000BPzkZlWJDOXNJZpdOy0cxy2Xzfsn6DR5Cpa4Dzg2"
    b"ThPg6UnD4XHUiBo3DLeOkl2rO4xABvl1Hc+PGbu9duUtl5J8AHao0xo27QO9xx8Du3ovzBW4JKRM4wqMVkWq6wJ3+y0JuR1QHhkdcTTmdESeukgs"
    b"xWoZHrSFt1iU73NFKfdJ5yioatuUZd80YZty7/FmQsXUB+R/iOvOUnM8WMHlsbyJu6OHx5vfHu3LbTc23gRa6D/0eELuMwRJ3B2efQOEt8jyklMD"
    b"h8qkcomKAdp9D9j+8tAGVU/IpKLA/45vje5B+L2wWbGxQV1+jYIu5t/efwOvvR2zAp9dy/sc66H/4fRh6+0cH9lWO9cTTz1PqXJmyKMHayg3fmaQ"
    b"GDYMx4wc7TvfXdda2+TbeKil1ujriZH/5vSndhuN47OoS+5Y3iosWpUmSgsQajPCa3RoJKFepo0N2qHQa8/Is4NrdOw59u2Aq7JE3jg1x8MjjzE3"
    b"mDtYIq8bXYX9nblP3ffEOGosNZZ862NbMJDtEnoDNEHonWHTmVN7xkxDrBYUd7Id290NR/uAJ+TdFmW4lHT10LfWRd5/MHHcC8IF4muStIDjgazV"
    b"bY4QA0/Yr66QqxVrpema7OD+KDLihjpGvon/grlLhnlQ4qT3EVQPR6JWYIVfwmV0hyfCecu8b/rElMz6LtFETJB/ovK8Ga6vHOuNl8fq9as7Yl/d"
    b"fOrbWFJ/tO8zw25eJH8b+QmybbKXXk2UQ7OYR9wqbqHwmJ8rcGW0KnrBrLNB22cc84v3TQLWdkGRp14dVhdY4H9B8QzgzRHeQqaJEACUucI+y/UB"
    b"+YxJQP+GwNwT8J8oyvEX61bzOsvG6Vtmpb3CsZ74FHCtKnvexKX+B51st3zmr/oXht4odx6KMjuEH3mviAz4POEGrg6KI1cTfK5WrNUtCdk3O37G"
    b"w/j4GZsjFmoAu5HqgZ1swA34RX6CNFe2WLlEViaQI4dhvZNnz7desqyxnbTNJwtoPhLCQeEv4WPMT2SxKwzIo90yyyyzLjR1mCSGmBG3Xvr6+ouO"
    b"50f7Hg7rncrJn9z/cB6C2wEGilYNCWJ93oHE/DLOLvFygUTFxn7WCorDzbryyITgs0GY0i4ycxleFfc19wn6OaceUcAoT8ppRseZH+gV5AHPHteQ"
    b"Y5ZrkWu+e8p9x3PavRpwk1DyJ/JbgnRfsnSYHoy196t6v33lamU7qrZN5ls/su13+jKxvOOSq7I+yffiErwfvYGe4djRH5HD2Ne8o4LZoi0+JbIu"
    b"v+va61qdBlN+Lo8Wh0t0gk38UGQVZx3Uw/zCGeNsQr/glnDjuKUoA//CmYSuQzglIdnnI2x/cLDZxwa3yyPy/oOYQ7k8dzzVtjTzQlOs9Rs7e/7X"
    b"4vmWOMA0o6k8TLQNz8V3cf/MzeE0098SW10VwMI2Trun5ltSrQsdpJtHzmDEnHKEZbLpgi/w9wCG+g4zoVYgez1cx5EgC5ATyD6sCm8W4ZJ1Yq0Y"
    b"E0UI2fW6sE+QSPgClAsngBV/jXjRWJ4KcHVEIOYfx1TcNlSMlnHucMTgs49zCu5g3qWzKCWZDbh8q5PjqLTCQIZ5wMNFGe6OqsG1Z4w0JE/cN9VY"
    b"eHa38z8ESc5mOqAv4EJYBb8Dh8Bd0EvoZ9jF8aII9j7vS34VTgtWCxeLSkVFYhxIWyJuFWaB+7/AYwTTAAM8EK0T14B/kfuk+pz1cUl2iSdBZOLj"
    b"Z3lF3LVoKpILFzB/og56z3t8Pc0udk2MNWmaxZjpIO50ApR3ftx3/DTAoGyVrM6kME9Zsm2UY8B92TtKJTJS6BX0Vw7gxqgJXcDVYXVYKi+Rdwbb"
    b"jr2DGbjLsTNYPi+PvxIvwVfiX+BL8VC8mn8RoNRq/jbwMwO+XLBDqBApRPXCSaEHMA69UCgsE5TgX/J387KwldwEID899JbuJP29+zyw+64z3fHY"
    b"VmndN10E7EA4VWZKN+lMbM5NYZ5vabfIrGtsWY5FLtyzg0j29pB/pA8wP0GfwXs5J5BJJBJ9hhQiDzgv4DPwYngXfAJY1s/gOylshgLgm3ANfIaz"
    b"GlmL1nBRINseXC2cLeoW1QBf9sxnrXSt9EspmxPZIFsLOBEs/lGICDR8lj9fQPw4h6AMxkT9i0z2tnhSAH6kHAAb2H4A6xw1s2fV16f0Uwd/X+MP"
    b"06lWxnrSxrPnOP6/ZeGej4EGRxCAxxBp3s3k36n5gFdV0jzmFpMGfQD9CH0OL0XawJ73YRr+VbwCSG0HkNgVkQRwrv9/lp7vM+JzUboErG6JrE36"
    b"zKdOYhbPFpUJluIMrw9bwO1CvuMMwmPQM0ZGa0kZ8ROI9jtAtLECW7hkOWjOBEjj3OS2SeUkMdE/8XzyK9P+qVFz0vSIdQlYp95Jurnef5EK6iQV"
    b"R1fRFUwJFA8vgyWwB8Lg/wGSs8I3OH9D0tDT3D4sks/HnfhRwS8CWnBCmCbaJf4QaGCljwbI8CL4MD5yH1xSJI4W/1XUKMjFNXwj9j2XQRo5V+Cb"
    b"0DDDYZT0aXKR9ynwOBL3IleE87n932DXWbvdaWk2z/r97H8W+Kq1HJ/2t8XZz9kPOO46te4cz3+Iy94PSF9KSU/R5xk980eGx+BMEnOCuc18DG2B"
    b"s4ClF6MbQHzQYdewl8CKunht/BjBkKAQaOIDUTvY7bNgranAWtirTrJPggNZfi/uFu0QVuEJ/DvYn7mVSDjnPBTFjFID5C3vXwjcsxV4yiV2f5tr"
    b"ep2lfurdqQ7A4nJMC4Fu5pjumywm/RTbmRBpc9gvgHVWePy9S0gOlUWtoj6izlMuag9N0C+ZKGghVAWthFdxUOQsUor2cF0AHRB8qWCesFj0PbDk"
    b"a5JKH1aKF6XZQJIjPs/Azsf6XPt9jRLxCeELsN91WDRXj4xxPPA+eCX0LqOmfyN/9e4ncgDGuwWs/IzjoZ1nF9nqwM6z3Y0nwGp14MoxvTu11bwT"
    b"yLTSGmqPcbAdAC2ePd7nZCZdw7yE9PA+zjTnE2QEWNJadBL5GtEji4F353O/4OIAQTzhl+DvCLKALD8RfiK8JwwWjYnM4uNAgmbghWrEC8RponnC"
    b"DgHblbCWfxj7DHjIC4gZzoOuMsuZUDqS0gJpbvXmA3lOAEuPs6/5vUr9lnmr+SDYbQW4bgEbwqdlVv/fsxqlrgE3SszyzicPU+toNXOBCYTEcAM8"
    b"Ar+Ay+GrwG/WwrM5DzhitBto5ndYF+8LvAysLu33vNj34nZgP+3ga5F4nRgWXxEtFmFghUcFj3ATX8MP4hm4t9ER5BCQ5DwYh+YzEXQ7meEd8rS7"
    b"m10ngPX025qsvdNh01pgQSemhFMW4Inqp0qBDHunk23f2NnoudMdSGR4T5OPKTWjBXGsFMY5ZzjRyD3Eg2jQxegTNJp7k0ty/bBY3lp+KH4GaGKm"
    b"8ISwFfj1YKCRGaJiURrwkIfAZ7FoSNAIJByKW3nXMB32BfcUmoaqEAPMQDzoA2YONUEOE+sJlsGmOwrsjJWtHC8FPGb/VMQU27OdCfTwElidyJYL"
    b"VpcB5CcD6KsIyO/vdD4zxXwDPOFJiI98BF1AXmJtfAPYqRvAG+uREd5VcNcrIg9YRTkvWCQVmKQJ0l1ik/SCcK8ogb+W/z7va+BrNgF96BAsx9JQ"
    b"F+cVtBlC6RJmgr7KBNLzgb38QF0C7HIrQHKd1mZzkUULrltgXw+CSwYsPNvm45jr3Ak4+D+IBC+PnEPNogR0Ny2GEpFDqJNbzd+A5/OMGB8/ilXz"
    b"t/AecVN5d8C+NgpYKQXxSvB0LJwTg53izAORcJC7HXijQiQBxLo91G/Et8SE85WNRbjHPZnOPa4DngH3K+9uopf6O/WQ/o6poN56fT0XnF852Lyn"
    b"zmQ1dhpZ/rPTss0+5ZbR8xAjdk/4oYQPMH6CdLmcL8sFaC4X+NwSEBUUIjYrZ+W9x38E+Ge9cISXju3i3uAUIgHwVmaE2UynEge9wS6275dj2jaZ"
    b"POE7/vH4buNJEGnvm+qm01xpgBGkcSLRAG4lkGU+j889BWfRueRBF2HDp+db1gFZVdvedZ70vg+/z0uSpKgWamKD2G6NDMCrNgYimir/06q10hrx"
    b"Jn4W8G2VvHgQk4vRpdy1nJvwfKad1BOHPR2OBNs6S/JEoHFnf4QefVPYoe642h7VtbkLfXNt4MHYOkuGK4reAmQaI3+gDPIr8BerE/16ZFdEqUAP"
    b"+pg4upk6TeZRJqYB/pIv92lQrdMV6Viucy8sI7w4nGWYW3wqBBvwR9xqNBMeYlrpzWQY1U0tIZtIiXu1sxfopGHSOJ41Uq+P797YmtaS8/xF8/4X"
    b"2pd1rZu7MvW7jTpHBQ10XFKsTAuoCLWHd0UOhfaE1AVW+e/200j3Sdi6lt2ILxSCqrhsdVWReINst1+R7mLw8tCmoKagsQCtrtYvRi4VCJF8xuYy"
    b"2Q6aPzOcNmSNUCNHhvIHjwzNesv2iBR3Mq+0Lze2LmnntW95deD17jcbhstMNe58woQeEg2qDoQ+CC+NXRnNniJ0Rd6I4odsCbIrHbLjEoKfIyjh"
    b"svp+DSvB94GVlvt1aJZpbwekaw4FHPO7p1CITiA/UNedndZy454xuH9B/9E+tz5Cn95n6Ut8k9xT8frA63Uv28Cf4M67HdLX9fojQzUWzJUD1SP7"
    b"JDmaA6EnZibNXjOnd3bMXFnctdkF0YVhioBTalreJ0kTreV/ydegGn4O1iEIB2g7Q/lIFq1aIssCmtmDtyInvZlOrUVnah1NGnDrC3rv9xl6j/ZF"
    b"6Mt/74tZ3bHlVUJbA2ByVb1X29v7L4xOWZopLR2HfyIs0hWGlcaWxKfGnZlbEn9h3ob49lnnZ5wNEmpVgDNlS0tFKjyVl8BnNZ1FbaWidEGE8Ak/"
    b"F4/lrYYXeZ/bWYZimCwc7QV33tnf/Lb07cjgjR5d3+au011L2utaE98sac/U89rT+4ZGbky8YkLJe0Infl0bP6N+pu+CfbO7ExzxN+djCb2z86LC"
    b"A5dpd/s1yovETvw4Noae+T0DXYWniS4IaUEV3s8XAxnkQT94km3vTiknV42fAbyIfdL2/p391UOX+i19mfpOIO+LbexUlllvy9+c7040DhhOQvvp"
    b"L/mzRe/79Ufdj1m/UDPnzNzWeYsTLiew0+AOBRz2TVG5JDGCFO7fkC7IzmkDMW8pvlooEbM1ATeAx9vNuwHN8cy3KCePGbvHGkdK3xp66/W9A6Yh"
    b"3/ENw/mDMLi3ro+tj+t8kzRQ2OHWW436qU3oH+lfAA9qCsqcWT1n/UJ89uKEh/Ep84/MWRndFLRZ5ZB9KCnBM5Ez8C/MGuYZiBLLMYWoT7LFZ6+o"
    b"BESmTfwF3DQq2VZuXDS2aMwxXD1UBXY2dXBk0AB8SpThwijcnz8o6kkdbH7bDFbU9CoFaP5HdCIsR4TCIfnW2PZZ2xKr5xwBz+uI3zHvRlRPSLdy"
    b"i8+k8BS/FnExKfAKuhB5DTwrO7OkUb5LPCTAMfCs6CjVaS0eezi8YVg9+s1w6VtL3zfDq8bfncq2nZvMm3gIVsLqtgzstVu/7MW+AWxsq+s11wnv"
    b"EpfI4FlZc9OWHF5QPSdm7pE5a+aw09jqJHn8B+gC5Ad6DlXB/Bl+xKUFWhBRGlTb/Gn5GIgzORwS+tiTbroGNKlev2+A3c99A8bxfGuPXUludb0C"
    b"fvHj8cpBtropuLO/p+N5WkvvgMTAAKS/QCyVG6JPvlOXtCQ5ay4GdlUWNxRa6/cl/yQ9QNaQUWSU+w/UXznVfFo+qEL9hFqzrkyTK7PyUPpjT4It"
    b"fryqV90R1eUGdnkZSPrE1DfkA6iG+wmy033OHjnRO3CxrejlshfXwTVSp+r9ZriLqfQpVhbpMmfeTSn+g3sVK2VRlD38urZIHA6zXVU5jlFvnreC"
    b"2YaDeBFwFXiTusC6wIWaPsk+OMF2YwIbu9Sf0Wl+yc4cPGY8CaJhE7ELeLgPJcGiRV6tJXSY7Dr1rKS+u8FRf/1FSX29PnPKxF8Sog6rjNsQn74S"
    b"/Z/7K2/Ot4eX+7kky4RcSuFaNHZjotqmRt7j75Mc81MEoJEG4EcOBazybRdX0hunq4d0farelu7TXeqO9n6d6TRpxGp584RnfRIAz+nhgqg8eLzV"
    b"t7G8ZvYD+GF3Q9HL6y+22f8vUxgmi5s7z7gg8p3O/9Ev1i++HZDv8zUDvLyX48i190889ezmnVKbddnB22ecjkiMXB46T9GDD9FnHHdHLX0POrd3"
    b"rxnKGqk1Wkx7vEG8R7J43zqJWmhH19PvEg2G4M69DZm/lteI7y98XvQydBjuZ6wJ0k+0xDu9sy/NuhfWPqt9VnF4lb+OU0OWeW6gLowGqGhacMwv"
    b"OqIq+kF4dnAtiFifCDPpj2yGyUDjmZER4PNrjcEuLZPF2Qa9g7UK+wCa/hIddaVa8ybYM97VHftfsBMuU57mtlcOnpw4ZzeO96NmcWyQJUYRcFqV"
    b"Jb8XtiVIHdaqeITPEyZIl2k7NGbdkLxBVeB/PDBd45AtEG+G9kGdRIwDtlxw7nCmmZNt/7Z9SioASl5HrydWUTmwjlNBP7Q3m9mpzxbTN8M3era8"
    b"Wvj8XHPZ830DD4f3TR8Z0k+txENl9TNdgezcwM0R/VHbZ1wMlgCUGi457ButivNvVeTKJKoyzUp/E+B64dgL+A6jtK+zfOX4yW2ysYj0rnMTJ4in"
    b"4OCev1MN8CQyzVnl6Z3+YXrF5C3zZsOK3otthxvZXEbz29RB2NI6mmgsFMb64LOXhBTpFiubghIjLwbHBv0i0Ale4J/LJQBnJKtTVN/5Hg/8RBut"
    b"ipHn82Kgy95Oa7opbJpyZDrDpvNsGz1O7l8BEvwjwPLP4Dj4EOeWK8183zR3tNOYNaLr62n3bdzbkPW4qvfMyGNbimH1aBtfIy2NvRF1KGBQtSXo"
    b"/IwDoeqwfZJ6EFNCZXd8b4MY3qAK8tNr0zWFIO4sx9TEb07h1MfjvWyXrj3bttr5G7EUZ+sW3jAc6jm5gkYghavUnGiMGXk+uXq0vT+483Aju6f4"
    b"QPHYZVf+4OOJQmGjXDOnMOw2uOcQuN/y0I2Bi0WsjyuRRao3Bgq1h30P+yoCUlSszZ2CZcRHtkRjrXGRK8F7yV3nId2tcDvgC0Xcq2QTMct1yV3j"
    b"dk1PWYgJiQHo8ljqYMXr2qasx8bG5reBRsoBoo/ztsjgvziBjKjRqfyTo5qC7oW98E8H7LhR8EgW5McElWkaVIimQ3NRmi5I5HV7Lzi3mitGCibD"
    b"PFzmLvGrFyYDuOzEGi290QO7DfYU9z+cCx0KV9100jRsGTDIBsNbjY2JNXHNnW+Iia3mWW+Bvok9M/ckVEXXBd4OiI7YpG4K2iVey4/kpwsWK+sC"
    b"z89wBRbpEoK3+ReJjdg/oSzHlCV4DEQsy2EmAGC8zzljzOeCMVEap8bNnq0Zfu9HbnaR7hrLCvt908fjht5tze0P8+43vYL7Dzi+Gf7Wyped89+W"
    b"+DD+dIRO0xOS6Deo2u77Pu+C8HPBDkVagCUmcyZbSS7ULhBfgn6gchz3Tcbx9v68CS3dBjiGC6uBcZiPf8oY7DmmO+O+4/qpdEcVWYsME5XEXecx"
    b"gFb1L9of8n+u/q2wo9TMs4+aG+VpAd0J+xcbolf6k8A+1/Jdks+4UkGqzypfJmjXrJT5huih0Ej1IzzJ02R1A805N3na0GEqYkJl7AQmlPcpeZ46"
    b"QWw1B4+1jgaP6ad+cj9DfhHY0Wwoxb1njJ3o3PLfHyvYpzwxtZ1Jd2z3zQ3ZMa9s0emIIXkJniWQML8IdvOqgS9fEhIxc8c8/eJdsw6EPvMZgaYs"
    b"DYYc0/nxc4Bpb3XpsE3qbf5mcQynyLLV3GG6MJo/eHlMNGFxfA3/KIyR0wKcuWqf9ZbXnl+3/M7Y/4rvJ77JtbdJMbRMUxxeP/PM3Bf+1fxM4g6n"
    b"2TsmcsjWgRiTOZPFK+sXno5YrMxjVgBvlTHG1oz+k+PkorwxkdG3UJGAUo5KgAOODO0ZqzUq7anEEOe2qE1aIrvNOWd/MLbl1eHGzF8n77Jz9rJG"
    b"9Eicv4Zf60eoFQG5IUXiq2SwC+EEcFkNSo1bv/BhfEn8pVn9UfG+k8hDe7vl+lTddD28DyuRzVOkAf4lETOwyWYbY7vX9ow1m6fcpfA2bgSw50Oi"
    b"11zGGjOCvtn0LOXp2t9KH1x7dOB1qnWXWOUfBB8S/Si8BthMLtfkvUybxZgyPSY03neB74Lm2O0zloRsDLwgfMCEea4Thyk54pIskXX50fLD2P9C"
    b"1dQ5+53xI0PJPUeGRqyZxHccBPOiIeg/mK/ofzjZbElue21TznN2jmvK030DP3j2KtXCNJcUoLodCrWiiLuG2iVu8a0L3JNgmsPOAd4+w6xjc3Nn"
    b"eQvgfwP0dRtl+7k2yFb59vNb6BvUTKJ+KspwZGjNkNZyxlNMMUwa5yGtBax2j8swiQ8Yfj8PN7889Wzuk1PPHoxdIgsVW6koUswXo9t9n/nE8gBv"
    b"8d2kfhDeOo9Fm3kAfeUAxvBA+SEWzS3nfYHnAHu5olyt+FzeBYu8ZzylLuFUg2Hu6MmJn9yphINsoYKpne7HNpbbt45eGyh/E97a9CrneXfDrofJ"
    b"PdenzvKOY/22SP6HTJY8VFbOQzBccs6/TLNvdkn84QWaOffCzLqxgA5NgvRLvhPgfbuIluepk9Wfqd7nhZJzibnEkOPxhG3sI6Cd/t4TxJRb4i6w"
    b"HzRzTFrLbuOaoQX9F9suto22GBuvPYp8Nnf0MXVCmG89DD1Bz3GD/GIEezkq3Oq3yvf8jBiAL0PjyyPZ7ncmqNzvmoSdVrJcvlph8H+i7vLrk1ym"
    b"ej0iikvFWr8yfTQhsv2FGHVddh2xpVrTzJET6aaFpqwR2eDpLldr0cvapvw6FmcBzMJ/6pnjieP+SpmAx1yNhGOrFRnKGp1mTmh8N/B5W4JyNBsD"
    b"wwMXK3MBJ6r1YzOiWp1Q2+Ibi3xA/kp3UKuJHc7rU8endwAPbrCftLGZ5gdjPxnKTFEGx3B/j/ZlWsvhxpL6pEdX28+PZzKfQsIpMecy1YephRRd"
    b"CheJxepyv/QYWZxmTtLsi8GI5nZAQvBK/wfKU+oOTY1uSxA70TlHoxUXMX9mfuEEM/6U2lllT/C6nU8dNZb9U6KJlvHGkbwJ5eTD4YfDFa+1L42N"
    b"jY9ldeub1gwlTedwFGbcIyH3O89gl13/9moguQ+QXOiuWQXR92NuA25iBM90KOBQgFnHdsmoohMjH4TX6AZVqT4X0UnhBWECfxI5BX9DdlMA81ji"
    b"Js9NBo/5/j6z8fIYO3NP+OJcs6xu7W+Zv3a++Wa4yH3Dlm/d6ZYYOoBfNtkqHJvQBP4jmTqsMKwi9JjfDhB/z8gVQGt6Qk5HzIpNjjoxUxcjDZWG"
    b"Vsh3+61W3FBvVm3x0QtjBH8GFrWeJmyELXOK3dN1lnOTicaJ0ROA+Sa01byMazY2Nr26O7ptUmm/at83rTOdmHo++XjCNZ1gm0P9D+AK8xTbfaPF"
    b"ZYJ4LJ+3Wljps1dZ4J8dHB4YHH426GrIWECXn0R1zG+hJlId5DckZydaneKv4sxDCCqZUnjZms8Ut8210PHD9PFpxsoirTRz3gRpyBjLmyBsI1Ye"
    b"edc53z3gLnVdJ/xtMQ523tFPboX3/0BR0DhNecI8t7yBxBHvHYqkn3BOc3HMCBj+Fp4K/xrg4u/FdhEsviesFy7F3xGsBJgzB8RsDR/HnvFied9z"
    b"ndwibhZ2Bovlobwt4CexPAmyG4nnTNFpTAXTS/+RPkj9RudQvdTHFEqkEhkuNdHqvOsssPeCaF43vdMyav5her4lbLrZfMmSZmYzCMenV9jVziRP"
    b"K1FHrYQSoHtwCJwB+OheNJ93iv8Fni7IFBYKT4C1mcUuCdA5MS34UbhauA134lX4BWGjINanWzQm+lwg5i/FXdgdzA8zc/eizWgQ8jf4NvQTrSQT"
    b"CTdR7Frk2uG8al9iZ8+G351iswJu8PdBM2wpBStpt/RO+9sK7DucGz27iQ7qM0YDVUEb4B54E/wd5zbnE2QLAr6i1WgQ7w6WwF+JP+GH4rlgDcsF"
    b"iGAD/rngC1wtzBF0AJn14EcF2fwXOAHW/wg/zb2DsWehGvQlVo8Uwcs5zdRLaApwtF5PL9gRXw9KWDzDhM2ldbc6t9nZvsdYqwvIi7H629IdSvt+"
    b"p8Xxq6vMs8pTSSR4bd5Pyae0nl4Ob4YOwy+hLfAInMbRoGa4FN3FXcu38k6hS7k3uezsFivvLG9IEMnvELDnGNOCU/xcfIQXI9gG9rYKzxDlgJ88"
    b"45m5MPdD+Du4gM5n/kX/SgnoKvIPQN86ia885z3dLsqBuXIcEc4Yx1cOh/05iPr+tn4bY2Ur8Seci1wTTrZ/KpU44LF4aoli78fUHXoGo4erOcuQ"
    b"XzgjiB4wbgM3iJfHb+PvEJaBHd0BJPUCrKEOy+ab+Bvwfn4ViA1rgbxK2Ml82FJuN6pCJpGzyEV4M3OdLiBn0vuJy94hT4PbSpDuA55il4xg82EP"
    b"7Q67wV7kPuCIcXS7bK7VhMR92ZtK5JIRIJ5YyQ9oHqRgZkIk3Et/yBniXIHvIS/AZ5qTzT+E7uY5uSXcNn4OBpAVTwfkUsm7hiXy4rjruB2ci5wH"
    b"aCnnPfgUbIVJ5gkng9oFW8l/kXvAOmzejWDf7nsYQk0wZJr3I+oucZps9gZTvp5qqtlb6j1C/4tcjIL/SSV4aeaI93N4nEqi3jLjFIJdpj7HXFAl"
    b"zwo3cGuRQe5LThZnC/ItEc3VQw/QSbgSCYeXIvPpLznLYBl9D/Yw4PfTe2gtsxspIJMhkv4nswyWI2+ZvyF6xhe6jb7y/i9HwuzlfMjk0CR9mf6B"
    b"8ff6cY4Rf2Q+8qZ5/wINMMc9OZyfmaVwEtDsz+BKYiXS4XmHKfaGInuof1MxUAhArmVQOOcV5eV0EgiHQ+1gfmCOQ58yXiYcewMt5dbRH2Ik+Q7Y"
    b"n2TqO+wpXY98guRBhzgv4DXU19Bz8m+IgYzkPPaehX+iWygT9D78C1RJ3EZ/Iybhw9Qf6UwiludDEXQGlcD5E/UruNvHUCFSRj3hU45WYSDRhRyj"
    b"/wCks9Hjx/kC+oxrIF9zF4Cd6OZ8x1HAGs52bCu9Gv6eK3HHY2IYgu5Bl8g6bMihQFPIJM9FtJQKAd/9Ex5B1tjM4se2o8wq6oxDilGO2Yyvh0u5"
    b"SQmCezKFGa5nvP3OVZwRWGb1CHunCb7E3QbQlYPchtcSnyBetJVU4b8xsTx2ph7OHEKjufuYTTAPEvP7bXoh5mKQG2ipqw/LQyeR34gA7v+Bsjmz"
    b"oEtMituK4NSo6yzP7axHrpJ1jBba482mcexHWOd4jx9BH6fjwJoPQP8iP8euO/fQa6Ey+A1zx3Oc+jP3vGcV1ju9gVvs7aWfQQnoH+nLrnZxzEix"
    b"cmLUJF1hL+J+Q1vpsz4bhrOD+ydIVbPrZ7iKKUXnEqs8Y6KTEybpJcuHwKNvZXKwKXeEsMiyxYdHpwLI+xW49+fQNvI77ASS4fqr6FviR3g2YLnF"
    b"aAAXgkLpbH4nsLDfoG4QI2J5zS4b9R7qT92HCsgMFwPj1E/0ceoJ2u29Cr8PXyJRYj7dQ14lc8ljRDV/tbOFWskN4HIcx/wqre/SYs5uZA20m0jl"
    b"JXlCOH8herirPHmcOZ59khR3An8tmktvgy7TSdgUuYt7xCvm11Ez6bX8nWQ5lCmMmGoU7Hd2cAzMdcgJ3/f8CCtc3co1Q3blU4faGcRT2rfhkd6j"
    b"nEt0POdP0BBnym3Au10xgktuKZZIaFAJvcK+SW019kmSPN2cdXQR1AOVelN5tzl7gJ4vQMbQHqjZZRYLp2Bxs7mfHwA3u6LFTx2RfJ49hauBDkB9"
    b"WJljG94FuPbXADHmE8+gLPD9UcEoddm1HIsBlm3yXuX+lbOCfsZLtsVgWRwQg0W3XGc4tyH2RGmVbxORb9VrD5rvIYu8Zzj7ndGqHc659HGJcvKZ"
    b"zySSa/9SyoXUxI/IJbLUaxe9S4R5IoT3TRrpRzYvZ5Bbac3F16IN7n7+GYcfJ4iXaxdzevAErxnuwT+ybcP3eZS0iHmEm2yfYzCto6YZnHkGH3QV"
    b"i3DPOvEK+2KIz211qhEtPUotQ454x4BVRABd7IL/4ZwURgJ7+FIqcP7C2WY/66NwVUKJvF+B/GIcCm8oPscT5U6QHjQbmA8lsLvUi0um3N3eFfRV"
    b"yIi1k4uBx9RP/VVUCs/xaPgF5HvoR7ZVWBz8ATnqBT91HfQuE37BrXFfQd9SOPUVLedtY/5OTQse2vdJ5ltqxKnWRILVYiknkUYEvxG7iS7oa7ib"
    b"U82c9K7j/ofxt30DMcg6UoF6OV+ZFKLdyAlnhijXvpdzkX8IPmYsVrqd5+yfqbaafxTqgd+sJMKmT6tg9yvbHd99Hhz6DrtDdQPsYXMtELNVKFfx"
    b"HExJzrfohUXuGmYDdBg74s3CaKhumhY0m03STNpk+1CiJXGAQknuf4hkZi36FZXIu+DUoA57PazDFlFVTDhczssE/yZg9mEUfZ1o46sJMUePXIRW"
    b"wltdfPw2Z4ezGM3j70Y2et7jFzAfe0z8Pa4K4B/1cBtzBU6aPiRKhze7T/FhchmsdauFw0SvJ5VXS2d716Ie5L6ngBQ4XVg+/RP5Ht/t1FEX+ZHe"
    b"88AKbTTBz6N/9Z5F1kI5TDz2KeRDFYsu0VPkIor1QdPQl9I7nqvcDfhGah15GmLjWLX3a+Y78NS/EWFQKmCUn8DriW7X14DxV1rzoFz7AU82RNhS"
    b"wLo4jkyAJZKmNehaZoeTzfqHeQxwOGc30wXidBfvPfBMH0ouSt8BDDhbWodtkKX6PBAlSeokfxUFixCAG15iCRwJdIZ2QZtJO8pxbJsccANOaLF4"
    b"8mxsx/pmA2lQTu60wJYLowfNOY79U5csVfa5o6F2ypHluARlABw0iVxBlyEYYIRsPWW6pkjH9sELtWeDtvlvCdodmRD8wv+69pokRn5V1iZle1FT"
    b"eaOuUtcBx/Fp/dTlsfb+I0OLxoRTOpOh926HerT8TfmbI0O9Aw/GHg6PDOYPto4eMzabz48Lp4YBNj1NP4OjEQS7KturfKLeEtQWXPh7/XB/FD67"
    b"ZQY8qyuyIaI/akuQTrNO1xb8RD0kP+uzTvxf6LT7N6fAme4gDUkDJ/Su1p52sutBp2xw1tvYVx3P1R1stqm9X9QTMxIzcm1g7miicb3xoV3gjHJv"
    b"wH8RrAQoux3wcH5IcfjK6FmxF+bNikUj4VkX5pmXXk4oiN4a2xx7fsZQ6MVgtjM7zt8lyeM0kcep3umqyVpje//27i2vsAbfxrLnKGDDxLO4Zkf9"
    b"7RbhC7Kr842qd2TwzMiRobujbN6x1fmMWcr9UgqL28UlMvYMkK2L3pa4cFHv7CNzFiekzDcu0C++OX8kbnFCxMwDoYhmm3+N7rRqxOcGP4PaOB03"
    b"yeY52PcwpLWwb5+6+TS77fGzvQ2yOl3tpmc97as74rvzena/cQxHTmROPQS4/YDnLMAGT9TLtBtk3cp+tT385vyT7yxcFPtuaHxz7Ml30pYULSXe"
    b"2TUraTY+m81yVoRKVHKfElkMFs6hPP0T3wzv7E/vi+oKbw2tz/y1/353A/Oq7Dk7MyPp0fqmjM6tbxf0Jw2w2ZYO05Q7ACbJDDiBL5VvDLwYnOi3"
    b"0p8fkjRbuFi/mH0/25E5BdFz521MWpJsXGAP3xi4JKQ8MjbopoqPN3C7kG5vqzPBtmP0fDc7H+DxM9/G+l91teeav32laKn/VXx/7hPzS/SNbLBx"
    b"ZLeRrYo9N/kzw87FJPi3RYSarTFXBAyF6mJG4rYlapemLTEusMRURXcnbEtks3pbgs75n/MPVq70r/TZjh1i3nWOmudbgJT027s7nt98ysoQfri3"
    b"AXke+6q26Wjt3CdbXiW+iQK8rdzodlbbFjpG4AqBS5It3awqDFszxzPzeODGwMKwF4mvlhUtfZGYMj9iJvvuivJIWRxb99qgKla2i1MAUoizL3Ts"
    b"d35rtRqb30pfO+p1tVW/rPwl63HFa0vf6a7uhnWVWY+LO01DddMnpjBXPMcKTblno2ym/7DvgdCS+IWLSuIRzSPZvbCU+dnLvn23duFIXEZ4XaAi"
    b"IDv4YnC/uk/ySPZIpsK3UufHC0dvTCTbfnInTd/va3rFvieJnaxiqa15uduYNB05kVhDVq972d7vZDZwv8OuKIuVcSSKbPFZrFymdQX2zg7+w+bl"
    b"K6PjcFpwNWQDuPOtJaWxS0IGVU/QvaJEv3wfmJuNZqMX+XF0g2FFb72+ZVzt/Iu1caT8TeNjdnJOy3/X/mbp+xeJ8iacpQ9KHyS+2ThtFp/1wSV1"
    b"gdtnsHV3cp/VCrF6dVho/JJk9H/s4anMdeZ9v+QoLGHXrBzNBlmxKBv+GjnLm2K2uubTbwDW/hN1YTSqK7778PgwYIlxk1W9WEN+XeavSY8ULWHg"
    b"t5fIUtwl9bntnxmy6CG5RqrXVsZVRTsB3yvB832ClXzwJEuS9YsTpCdtm924ZJ3udERCcLV0SLAS3uj5if6WPmJ7bPuF+Yz7ifCy95th9M3O/hrL"
    b"+3AZlW9NGuh4nvL02qO9DeVvTqHbgAadnMh6rOuLmArF5ym2+JwNSpkfG7QcsKQsThfvuORskCP+1bJrs+VI/Pgr2wZ8mVYdlq6ZJyS5HdRhz7d0"
    b"K7HOMuH8gvuhxCzGPWdGIvQVI90ApUYxS+w7+8uer2+a+6S2qV4vxdjTjo8muhvc+qTpDkGrIkmSG3J4QUIw29GUCCfy6oVC7bXZse9em50Crxn6"
    b"yvSI+0QdHrhDUc2P5S2ABtz5RJkjzXzfIeFmyWn5fyDjeOnbVeMWzx2sCwbxxUB2uVrXNznqR1v+4FjlWxH6Gfd2y+ku1LiJ062sk5RpHsYfjVEr"
    b"dghHkDjczD0kYoLYN4Yl+jWbV48udCACq98VZYfgKDbEOeKd4znhPD691dxEfi5Y5Sv3aXVSwM+OmkOhZnTc8621vX/LK7Z75NSzmBFM1BSUo6kc"
    b"vN2SMeZDfefL1mc1RKxfOBTaqtjCW4494r6HSuXpMfsXr4y+TlcO3hnvJJIkGulh7G9IF28pvJl8bu8wPZ9UuBBssRLRRAjP2dl3T6wnDmN1EOZa"
    b"Z7k2cLU95Sn88HDjiantvg0R68R3OzZ3tYy/5tqVemG8777ZG+L5Ief8EcEubiLBYWr9fBeULdLq/mKtHDw3meHdzdvCE6OrsEe4ApaQ5+yocdU4"
    b"ShSLinRaXT//L9bHE7HWIUrCneOptm014wMVr7Me99+vbWqy1vrlRWWjue31+nxrhihZvVd0WjV33sP4zRGfaFuF/wuxE2XTNd0JF+Zt8fnM4D9U"
    b"Zir2WuG/U01EJULw/8zlQdm2zYbz4xNEqGx1WFNQHF7myLdWeErRZk7S9Femgsn8wfjukvqMeylPFzoaVNLQn0h7JzbW6vxeXCFPkjBBxgWXQIzs"
    b"CemRvYZSrWuoGh3xDj7biO0ZGxoRTtlcaoJl4JPwS8zKWwBQKDZWPBbsLVayUw0RQYcHc7mJechWL8f0eGLDsFs/9FpWJ77f9Krby06oCzT2Dohs"
    b"XyOJfuy89v4o/eLS2PSYjYHHJTvJdMcH9O2AknhXYLt7w/DD4eQJdkKTe2rIIUbP4UOCTZx0R7lRZr2BpmsSI+sCkyRx3EGoBr4Hv+tk53EUjkbo"
    b"i16W11ysQp6Petl81MmJ/MEjtgjhOt1y+TOf8shbS7oTNsQzQUtkM4EVWTwtvpkzl2l9PaahykHScNCcN/F44pUtEj4qANFLEOm9b/rGvgo7FFAe"
    b"WaTbIIsQXkFz4EbmkmWz4bQB7r/RU/Qy737uz7dbSr01unRNpxEbK3I/kl0N2aF45nNiZl1S7ULTHEVAhPCEM8dU4cgF/jdadd+BD7T3Lxp7Pvnx"
    b"+PnxPzi+5+KSaNUznySmwP6u04DXBZ6OCA9kc7FbeD8DXrl/KnVwzVDpW7b+I/PXLbf3Njjs4YEPwud4iAkZUyFnZ+uO+JyfcWvJzfkP44dC00Rn"
    b"HBljx4zbOVX+bdJce/5g6iA18niCjUMi2wN0UnEoANHw8QlyFsXwdvvxQ+oCaXm+TzW/EmaIWuOK3qN9KoCz9C9a/ruu0rdxPaEOWxm9kaqfioWD"
    b"/I7GrNNVS6uizUuNCzaAnfqSn2qVDZqG1lDL5TVijoOdiDV3tNZIGu6ME7ZaXpdfT8jZoA0yD1wKZ2E9sk+0Bf4OGVvftYbBPagx8U1LN4iRXexb"
    b"RZffGal7ZavRVc/RirNtg9x+df3MGl272BX4IjHynd7ZtwOcOOvj0vuuT73PKxO4PD+Bu5Qb352KnLCNFVlSeQX+q8PuhRX4F4tQ5AG6TBgj36G4"
    b"JjkjoAX5yBkPx7SiF/inN4UdzKvQ+uV3Mn+9MaHVbUss06xzozyrX/3MqyGheIZyT8L6hUmzm4LO4ZG29L4l7ZWDHMaAf0VvNY+a66Y5jlLzMWPd"
    b"tJmr1+ZFWWKuhlT6vI+8A/cBTubEc3GdoEOwnHPAU2re+jaqaze4W3Dnpmcrfyl98HD4ijLynaroFGYp/sKf7am6wc/F8dmHF6TH1AX24AddC/rr"
    b"WqO6OhwGroGumz5nT/D+RGY6O0yM9SZ3k/pqiCjqXthhXyd+D/6310EnwCGcvyHA23EOenc4L4wW9LI56m9f3XzKTkKTGLb7rl9YEl+PPML12sKw"
    b"7ODl2FdQYuS2REuMOqxD4LA3v615ebENn9ZxpqEot5s8i6yD5hIHzbfMNzgo2De2aqrFl+XuGa5P3XtcpV4nM4ZeRFfQl9wFk81vC4A0c9tznrc/"
    b"DK2nRoL8ahe2zrsK4vML/+WhZ4NK0QmCjW0ro5eEpAHmODK45dVoS6BxiP4Xc8fzI+DgQbyFzL5p13Qr9Ln8eGBeFBpZppkWBMHBriFHhJN0H6H+"
    b"l3OIQzDfMv226qF6fXHnxbaFzy21ulq3fp5iccKLxItShWhjYAVAbU64xi3Url/I7kesz3X6tOFq+7lmfKDGPUQNk/2cVuFKfC9H73xu19J64W4/"
    b"MqIrktWtTDjDm+5ItsXZFa4q+iuok0ylP/bUGrNGtnfXvNz0bPaDo7WG3gTpzfm3lgQrvxcfD2Snme6hRs3dytZ5W2NXh52RxwAm29AV12zoXWLf"
    b"433qiUTP+qyV9uAbPVZrGUULYgCSDQaMJ1f2HfaQnHLn2WosofZIrwT6L1QIt3gypz4eT++ra015SlZv/6+op0icMn//4hvqFBU7O2uZNpNYaOqR"
    b"tc86GnMvbLXCyc23rui9/kLVe9/UY292hSIlsmiVWriNxD3DTKYwSbJZNRag0yyXa8VeJskjcGotldYyz0F2TgBT47Za11n2DbS1Abzz8+Td5J4M"
    b"0eUE/WKV/zb/wrDzMwr8fRy2MbnPrFhLzPkZasX7vAhnKdCTgl6r8Vtrt2sfVqx8oDwkyqZJdwNcKPQIK+QtvkF+diXLaKxEtk1r6bQGu/5DbPVu"
    b"pM570h3fWr8ZHnpd/Vvuz4V30TetwtZ5+xcDi9OREVXRx/w6rXdHjwq2z0iOaoi4ovQIM1yywew2S99mw1Zzsi0Ji/dlazEhKI4sRwqFV/Eromc+"
    b"n6kWK6/KTKia4Diq7AX2fziLXUkeLQM8mqvAHmVY3ZH1+GKV+u7Q6x4uyxzOBq3Tsb27Qq3amTWShJ0G/K8h4qZqUphCVowsf53X0z12fSrVWsZp"
    b"UK30/1J6BRomAhC18A7mwr4Xs92vwcpmNMzDTpO/AVD8c7vN9SP8iJG4z9kvj63ucNQfv3X81pL2OmxrrHDxkhAmaN9scAdVrLV6KBwjI8iI4vAC"
    b"f5P0Kl0xUvFa1Zti2DZ5YkoOt/gKtY3yViSRPoGY+Bc51Sh4fmWi3+fy5dhHVLH3luuIrcmaYHM7bcxsJso95FCPXmyDH/5Ykfvz+e4KgSxu4aKz"
    b"QcHhmjnse33nW0rfwtzoiImw0xEG/ySJlU6eyOis6p07ihq3mvvRcr+FmgZVCjeO/gR5B3sCxXH7+W3SvcpGuVpohC4QO5zJAMOusf3BMZ8epzO8"
    b"F5x3R6WvR+rCb12s2tzVg1+alTI/PPD8DNOc+pmtiueTlYNX0KagA4DvGfwvKOo4+6fyeuB+x3DWSP9EJOeKkp21d4M/yP0z92/IV1QP/CW/WLTF"
    b"J1taLFLhZfSvrkxnjmPftNWa5CkgJWS3ixq527H2N9etBHC3s7yCaM2c61pdDJZQEt+q2Abuxueyk4zZKbBBfnn8XPuC/n0D7Hvaz483kFt8Nqn3"
    b"KmeL2Lc2RSBR9PtIAkpyl+JCIdsBkQUPE3tcxa6PbDLrHxzNrqceyjExWtw590nuzy3/NfRq+Lsj86Ii1XlRKfPz42j5RxOO4XisTFOkSwvY7XfY"
    b"VyGa4+keU49iY47hwtFg7y5xigpT/iiMw4NFH2K1tJJJhkg4B4sAtpchikQ7mEpiPfEUPF2n9QN7jiPBFjwW3723gay+9qh3wIXlhmh1e5VdkTFz"
    b"S2MfyYRT/RPLhIT6ulaoDfK7qfpefAzYOzvh8Zvhy2MD7qMCTMn4LBAvFiVJLvIZ8rJ3HV1NLeZ8yY8RrBO/wA9zCIrrZaum2IzSNvsly4bhzV3s"
    b"m7yNjcZxMf94YLL6c7k9vH2WKCpNVDC51Tzi84l2LCBPXaz8TLVWyqPZaVTExIOx5In5JIhIsu/FfJz1I0bsIHXfM0yE0oc5rcgznkKECFZhKuhT"
    b"8rqzw/GRje0IsZhCwd3Yjtbjrfh0P3+TmgHsTB0miooNOg8ZJtXOOkmw0upHqnI0Bv8seR8nhVzj/cj28bhxPNj7AlcrlgE5tosXK+2iEngr2Jv/"
    b"0mX0N3Qn8z6PzQB60XTooPcrDz7NvpNnZPBoX8Vr5Hlda8ZYmecs7zCW7P1EqNPkaDDRTsv5cTGKAX02SUtkem1CcLTqQ+woVof5UNenPrIVo+xc"
    b"ga95UmyHokOzT0KSemcMFQ6vo3/wrGU6BH2SSt5RWAWlA0Z3zBg6nDpYryeBVz/cmNdzfNqX+h4eclz2jviYpItFbmAboy7G56L0irJVYfBXh10M"
    b"nqdgfBrlm/gXiHP2EPSM/IkaE5m5Iz5jAeV+C7jt7mFiHZNLzvFsdndwevBTqIn6gDbQxd6vTEkDSQNsHfn1F1mPFS1Rhp3uE/AxZqHDylMremQJ"
    b"/GbzacOfuZtVp9TrdFY/tif7bNAZ+WpFhugqnOX4ligUon5D8nTsM64D4KvvxbnkGccZ4O8Jr9vZQJ7lncH6oT3Aphuhze6Hw5f62RqPB53rm/Y2"
    b"tHSnWg96lyK3XCe91dJ5Cr7sI/rj8QpHjDxFVaRbqNFrV4dlhFvBb6fldRhKVFoPcXpkp9QnhKe5ywW1fhLVPUTrDnbN8dgAQvi39yhm4q/lXCL3"
    b"02K4mzo3OevttYHmt+Vv6lovPMl5njWyxD5BjkEF9hMI23tgFmvdDYbdyDG/Mo067IX/7QB7+MXgQoVasUCcjxS7VjvrsAZViy8iOISW4A2qfJ9j"
    b"UJkj00k5Uty7CTs0wrvJ/Tdk8qYwhzmdRMbYvgH25E7UM9rCVkDWGt913mW0pNs5JFgur5a+z1OY08zFokHVoYDYIPZUiYwYC1itqJDn4ndpNkIq"
    b"RGJ1lvwOdg85LrH6BYsSvMm2HjvmyvY2Uw84N/h92P9lMpg4pAFe7QwdnvUWH0jvO931+BmI2131U92uU7DNhXvkPoxPn2QbvGJS75xUxPuGB67T"
    b"3Q7YHIFGWv2+lDpkddgiqtJ6lcz3ua5lfKy809we2TG/OuypoxN4p0/d62mbF+amC9rQp1QkpWPSGHyarbo/oV8BUDk7wwAfiLPvJ7qg5/ZEZrm8"
    b"TSoRb/RETvTQ7AkdH3jjusDyyO0zfH1dkm7RJHKdOGJbxWmUn/N/INKgH2JXlGqFF/rW+hdrmqvYm0A9J49jywVnERl9ncYhCW2YvN+3oB/uL+jN"
    b"bsMayp7HjKQ7ur11VLJtOWZXzlNECHn2kxOxPCFgc3WBVsAf0mPs4YWKi9J7wlp4wknYQrkPlHd8pYKLaCHwaxelMvqSJdW6zu0mmgiSTuD34DA3"
    b"i9Iyqcin5KpxXd8JPduVXvNy7pPRFmyMcnCpbWSunY9Hq67KlgOcGjH1ibBMowL6kafmh1RFT4T1yEZ85gl1kMG+zf4EtStXK15i/ZwLwhxNvs8E"
    b"sXH6G7vLs4ZK8/ZS2fyjgtfwz8x2eDcyTiUaC3pTB9nacvPLkboXzTtGz9l/8LyibthK8N1+OxTfi991lpmy+f1q1G8sgFTxQyJmxs/YodggKxQi"
    b"cIej0jrGUSsWK49j5cg9oVBbIqsij09XOAKJXPKpp4ICSFu4G7FRzcwnyE1mt/FGz4L+nf39PRtbq38jnlEjZ4AkP6DX2Pg4e7qHS8ocVmM1n+0P"
    b"UAQMqmKD6meen/FIli3VC0uhPzjCpv8GsZVUH2L/5LwjMPifkf8EJOkAK/7VKyNuUO/xZ4uk2HKGD5cjEVCZya1v75cNsjNCsx6vb9rZ75qe6/SH"
    b"9js3cCPV7MzRORTHpIcINam6HbDdV6tj3zNrV8p9vhfrOD+53VMuzzpxpNqAV6Pv877zjffFUPYdNs0uCfkV/S8yB9sljuR3QY/gJczHTNL0gv5L"
    b"/Wx9WjDwJBeetHR3mG7YZtKXXVu9wcoW30h1Pu+SpcFdqBCrbwewv60wTBejCHBJAKLCUuhU61PHZ9xJhdznOJaArpXu9qsXziUibbNctUSy97FX"
    b"w0EEFYKlSAd0F9LB3a49Yzv7Nwxvfbu5S/jiwpONrerRnZYKzyyqwV0nMQL8WekDuyutwaKbqmR1juaK8mLw0ZiK0BKZ3EeFf8m576ixpFGpPhXy"
    b"pfha9HNBsvqMvINZY3vqwD21ZLG3gIzkuyR9mAIOgf8IbaOPT+/sTx08M2LoZac1pDw9373emDT9J+a+p5perFzlm6z2CPOtA+5cGYtz2Ekx98Is"
    b"MXpttjRckspzgac7aeMjS2TsfDcFmi21+mWIQskOR6lrJ7mOFBDLOVfxCGEctwnKghM4gCcY2fctVQ/tfsNORkhrgfurJpfYk5nTboByFadV231v"
    b"cJKm1XChIsiPrV/WaU5HtMx4oLwmaRaZ0AF3s/m+42veDkUJnoIcxVoVRl8575brVxdDpNJzqE7Ci7aLdwhbEQPcyKljDrpIw7WBy2PVQw1d2peH"
    b"G/e/yNSjxgOOP9Kb3X5Yo7zWT6cZQUrNTqhQccyPnUcBtDWiIeKBMtbngSiA+6n73anrTj5eIc8R7OM4uXuVvr7VfJvL7cymur1pXh/qNuf/0fSu"
    b"cU1e6fpwzgcSQs4HQiAEwkmQgiiiVGX8y6BulBfL6Gj5Uy3VjXVT3SrVoVqGFm1RNtYXZWupDkNLdagMyqgMDEURpSiCyDEkhEDIgRxIyIGck3ct"
    b"5/d+8EP7gZXneda67+u6131fl5y0mixChqLCsDbEmLPYsHcBozuj7ZqBygsTr3sms+fvLtUATLvKnxdcwNwXfj0kdyXgdlAeM07z+8HzEiLjxYfZ"
    b"0O2ojPCeb/PSmLkJbaQqg75FhyKvh7DZjUHnvVXOFo8Uccy31UvB5pAHyVKsCUlA/w61yTVomtNadAf00F08/XXFQPHgYUmPZq0/A9/hp4dEcCqj"
    b"cqPOYWCMgf4/jnCYE6qj5fxX+Ot4CUruntTBrnLAHihuQj1Si41nVZMr/I9W6h3HEbcwJ1FSLIEGdVIGMXWIVt9O133Tc327ocvYom+aPva64cWn"
    b"T3b8q3iwWrNCvB7xIVcR50vdt8n0fjfH4crG72RPhMJ7jSaOgqsKSbPmG73aizOnhkhDlxb60BTWWPCXgOXAewYNhgw44it8Eb2Inh4K6/S3CM/c"
    b"523ZFqZBLD80a9H1Ll+zFKkaAQOvuf/Tz68edM0wMHCmYShDtou4y5i3aXU04uQyGk46CvMEQnDW0zBz2qo3NSMVAwPPU18cmm1ElcZ+mqSPgi7C"
    b"pZzskDuoYYSN3MCADju3hEX0TkSqerssf4an5Ck3aPLtHFQJ5tuAQj80OPzP/2xu+6uia625U3DoP4i7bmZn787MurKexH+uPzmHQRApUK2FQNMF"
    b"Bk0lo/t/VfU2vNgyJJYjENLIqvcbN/REw5qcjRxL+Am8T9hhnRhxl98adApwtJoR/NiYgmFa5d6CPk16ShshxXoGVMf7Xz14ePfMHXM3w5QZKduV"
    b"V1iyJSczO7kyKk9Q4PhKKUAIQlNiuhI6qM6VpFn2wK12c7djZNMc0qzCp8RUvZ++YVRowaf6u/H7SQ/IJ2hb+L3hLyPKQ5KR903DknPD0jH7wnZv"
    b"a1AOQNoOSmPQWXuRqvNNWZf0H477BY8zprfR5RuT//hoqyChPT4QURmlCrltnnOCryIcjnnIfug6BNbkPmrqxEyTlgYdiYhYblKibp1SdBAfcN/A"
    b"7gW4Ca54LmyE8SFhqzPJBF0jqie3al8FSqhUOo5MRDECd93P9aKFbeOivtU97f+63Jc9HwjZmMbLG8pISuxbZYs2J1ymJdgD7iPgZG7h3yC2WNtl"
    b"7IHgro5ng7M/L1e4vkR+yK1PHEgdFZJIJuQ6wFR28E6/YxZjwXH+7bZ2w8m5dln9bLKhAZyjO5SJoHj0SGDBfWrJB2I5dC1HPun79dZosp8Vvzb3"
    b"2mZyHDKpJ7pvVW/4Uec1yzmykFnMawupd9xWkIaQT2i9F2eilvUr7/kINEwsLq0n+i/Bf0ddDMJw+IJjoVAzxkauRkxaWvQgXivGFBPG1wF6yKuQ"
    b"YuILBMNn9Wxa/lHzZEE4uWXI3qfoSn0Rq4/gBDaLd44lnVzdFJsSkxKDw5iNKmQzbZjt5j5GFhuEkwPPL3ab3nyyGLTCdZ8g3hLaU4irh9lK1AMM"
    b"VOV4EEbit3BLqJEYQMuXrmo7lF0zRSqi62JQJm2Q3Iau8d30feSWL53RctX9U51vGl70/VoxkGPS8qAD/SB4x5mRSpFS9D/IzUssbAcVZpONqJ2L"
    b"mWMdz1b3CCdzTErXbe9pUpqwLbklLoGe6Q/GSGnnebeEjvAmTnzwxkC2pdMcrktQ1c/Oaf/bd4eSRv2SeCGQ5MnyHHPVLGfp4X3hrdGtv336pOPZ"
    b"k4WDIUMZtTsvp9QnQiZdHV1GkC2fQIxS2WxGWDHWuRQ31fAC7uJ0Y73nr4Fv8VMcclx7fAZHhKUiiZRuTpowTYgO/Yn8jT9q+b4JZZRodimtGpnr"
    b"FuEk5QaxFJnpLfD85kpyDJr2L9WpUsAux/WrepvHHL72+K4de9KhvpYmDBP7AQecGUcNpYGRHpodkuOgzVe9ofVWDJzRCn3/RFQj95Nywshx58Iu"
    b"Bv0Pspn4PRuqX5H42SFFqCL7IdN9U+3Sw8Uj6jbLDGI56F9B7yPVHqGH7LG4j9nHzPuXNs2VjMJua1x/nepVSE5mS055MvQwiw7nRrkJeBsDU0T/"
    b"gIMO/RT7halMyh6g9W4bly1LkTuRp9HlIYkRVFEP81OsBV1CBZg5whH+IXc5aJW/ynx3yWLpMmbo8o3/x96HLgZcuNhL9ojdSR7o0PmRJd9onsl7"
    b"s+dl0fN7v1G0PczeTWtzbydlRiq4WVzA7fEokDVbuMW8F9yt2CTT5HTFQHlv3NTdlTc4HOY0+i/BD8I6BR3Ux8inyBJqMm9feE14MW8NacLnWL5t"
    b"tlgOWJMN2w2/OGvRLYRv0dWeky6eZ5dH7j61kmwYU1S9Ke+Fb7BSjeHczyz9vS/1KmsidCNziHeZhvc24aG6UDfHTShSwTed+uLq1JGVbvxxzApy"
    b"C6mf5acfJwt8cmQuIzfqYkJZnCYsmlLvgR4dk5Y2sDLU8ctHlSNS3QELEfzfT1zhgTln77JE0zsy8HzsCVh7PphbsuXIHkna19QjjFGqnH+edxLx"
    b"PS4QkSY8F4YO8qlIQ/t//fRJ4ZR+JRt/Gft94AQRqqhZ8Bn+r1EWTlYcnFQ7GHGc7PZELSeZXloU1jp7p/Ohrxtx1n/BnmRKNzYaG+1x/k4n3rZV"
    b"m/cGrmvvO6K+y1f+Lnxv7PpXIaPU8hBY2TiH+RKbJhwV5oT5g3LV7IGMzvZ/5U4ccgTwHBw5cB1PpGjIH2J4PiJqiNe3KnVNUWpu1E/kBTfsK/nz"
    b"itXxkZvvTQ/0B2pcfUsZuq3aA/qz9hrfX92tdomG/waeTFx/odYkwPz+wL4r668DlCIhu7nR4duCDCTYkXCa7yb4VJL+w/8UdMdN/dndTJSjyzyN"
    b"iFGMCNvlq/bEY/MEd1bfWytJG44hUr7wOJZjrTf9PATef8D/m2/ErbU9XCxSPVnYqiVbt3qVrrfWr5RDg7ufwf6FPboSYVbOsf2nNqZRBUH5QYLQ"
    b"lxF2WgHzqvisqDE0H/dkQdLf81jQ7Z2SeP4U9B3G4drk+tll9cw5r3qLiZ2CsSQ4J6KIexWi9py3UZyrMRj87zCxKKLvN/COW1VfKUULj9Q1y1hP"
    b"vzPRMqbQgdNRDrjLhPGWsPT34Xt16+rJVdhgwCIOxxTztvDb42HNeAUrWrj3m6KL1lsr/6u/NciFnLTULnUZVZYie5YnIeh6hGvVyJqB1J5oAm0r"
    b"ItctQh8EX+svwWmYVYDlZ+n3LlxaqFNt1d43nVqB/y2W6wZUvZf7igfntN+BffV5wamNNZTfYSx4vmDXe1AVrQuwwC18apBu8e7QpqeX+wQzLZ5e"
    b"XKEXMBylfaHYIFvme7cFMcLK4gYT76zuF3MZRbiPURNBcPKgkPUQZ3ZVmT9ZHFFTtOzFPbrXBvlSuG6XclgC9fIu9yUP6tVrGMUZxF26dZeJe5Gj"
    b"BKVoKKM8OSUGmXQzhhG2iUJcvjq152Xsq8HZPG8KrsJ1Z65n0jbJUw6aHrk7CBgO7MzpF2dG4phFQXLSRqYtugWcqj6S3v0F2MnpRobJuQQdEXWL"
    b"u5S18rPjA8/htMael7K5EZLxvcJtxNUejMSfTCyLC2zuTl+XtOu9wzE14ceZVzw8Zdpo4ttctQ1BwV6z2CZJQ/sA6hAv/dkNXUI/4JD4p0FOsgMO"
    b"eYIGOZ5r1VlRXvBWb529ZrnEKnEkv5umrFN1zRyWPBg+3j/w3N7X/RJgKHx7/Gdp37M7PJvdLlJdqvX/FGccWQPnXwiRpZwKVKMR8r1HKzeITWjd"
    b"Iv8NnG0dU3QZS923UFqijbyf5KDcoh4LMgVncLhRd1YPJmrC/kb6D3/DylGnxHc3cM2dbOvRmGcU0tHR2FcNL+483f2sf8ri3RdeGvsh4b6p3vQU"
    b"u2l1YHPseklax3vxYlh3EtFciN7lTvMAai/g5kkm6diWIcdIrVxraLbhvX9EcN2/eHsCNYF6zPqgUWpiBCY2N2oidDW5B7MaycB8R3hKLEb+Zv9G"
    b"N6ZIkeDHhgZTX6Bfdygz0BLmDSycSN65WEvKiO1KYMVPxV6PSIyA040FzFBCJfpYENQmEBHrTdnzY4oWfbHt0cp+d5XTbc0zX7MccrBdBR5bwILP"
    b"pIVSYwmxmBzUf6J7cXuxmQijT7zy2lCkcsrhfdwxIxFXyqknf2FSzX+mMQXaeXf5cJbnMaOIvpV1giYIAhgX9TE5JyxN6KBscmkNKGOc8wM0Hc8i"
    b"ypGHHFnWK9Y6106f0bMXMIMpfAb+ob/OVe62gKcXoy8juW6LpVpzcg7OCFPHjcq/IxhhVYJTbp5ynaLZdizUnCCNjA4vZHUG25gp7OshJ3EpgVz0"
    b"VRYhsp+1wYPRFak2gcwHlWhwGJ8dKncIPd+iD6Mm/DYEdKguxbsQ9z1FPmmAi8bg9wXaLN268vnbCrHcNlk9KdGcQH7DqQpuNMrmfKqHvsooVrxJ"
    b"QOInhmwLOhaqCbvKGiSnobLxE6GjwkxamodpSDcGuQ/iJ4K+Jnzjh/OwybakABH3X4EDnhJfFCIUsw2F9P/gK/QzvQjEVr8XZFWoT5A0C29uR9S3"
    b"Azp2D3OtuWsme77eoQGnu1MA75234aCWZDdnN/UvWAz+PK9VVMH+faDTnGiJ8ybicWQCkYI8CjAw0/ZtoB5Z5b/gO+rc6t2GWoto80v8R51I50uv"
    b"3pvhLrPCDheFNGO6RZpu9GJ7mKvJZL1q/kfNNwHYq3UubCJ0LPg7wgC9lBPMNQUXE3spOWHR4bupL90jK5+4KpBFQdXk94kNyFMrNEuVszYQjDrg"
    b"L/Zu8Az7JL4j7rXOXx3clWRvv7ffecMm0QhmJqdtkymSXLXD56fnMgKWk3NGZZZVxz4cEx2u5a1hnMTdoZwBDBXWFi7TBKEmQQMD479hO+F1oXdT"
    b"hczHJDoiyP2RpdB5DPk15iD6CuJzr94d511yMhwX7F84zrr+7Ib+xHsXWDKoiXlYQpv32WMJadRm223FEXWHtY6eEuMIz+AcYYxjPyZnAEyLDq1k"
    b"dFBT2HDO2ICucYWidhAzaWsYOHJHoN17d2XO+TXmMtGDOYwQu/UreG+Fa5+r31nlpDi77NsN4TriXOl06XTrOHdicPaJzU1IDLlgLJPematZtjEL"
    b"xe28n5jQwwYZ3M5LjNgXDtg3rYKdJiTxv8WrfQRsXvA91kP230hYhN57yJHkyw96QL6HLPFobQ0rrYEu33uudluL9S04F+0GjA468qZImsdOjInl"
    b"Ly3Z+C2kOa1gRjb30rKROSp8yJYwt9HTMJTgUs4oQASn+T8xdwD0/ILbjS9FnyOvYQzxzrC0RL1f7bnt3I2EukszCJwD6qOeQEr9Y87n1u22S7Yq"
    b"c7KhR5M/Uzq9bbxmBLrSWNzbcFnWs+PbZY/UtzB3+cPs06R6EHeMGArLJKiMMgmgK+PBCELkT8wviddDHrKrBCbBAP0NjoOEszr8YAItjSBxMEx8"
    b"86Dn9wi3p9ziXFKDyFyqs+h4yiwp7NFMG82eZ9r2Iz4L1MoDb82A/cAZXg35KdaBmvOOkIp5mZGZkbAC1cIlROYJTtDuUBTcEmFBtElQQ0nGdmBc"
    b"6Hjw7FIaDsWz7tG124JRVJTQwzCF68J1DerPNP1a6OzUPHZ3qHoyZXHzyv/6zcZt4/kzV7XvIyLAeTqNJqL6vRdRPcwHYY7wKfCXchnnwkqE33Ac"
    b"FCETej1xo7K4OLIgSEIm0JJ5gtAR0jOvyFZkL0U/xP2/gRO2A/qKRYhnCjSwF6hyYuL1qaF22QUjw7HkPC87N9w141xqIFUy9mKfeYP8m91aYgYH"
    b"Tuq10qGPH7zfLGTRQ27wKqOgIy6XQQnOpMFbEJPge3YGPtn7ies4UkPeTfjZ17sM/XjTjRWLukXavG1ydDT99YNhhbRMf8J23jYsGRr0TrUbWEQH"
    b"ZR4pdNx3PAMIuIdJ4qeHXg/5G/gFjvASoYWTQL/LbxV5xQcjcMxb1O/ZN3jQm+whu5jYhKhFXMe3hdSSbgb+YOs00yxp1gkj0+BTnZcVTvWO8N/Y"
    b"JkULXcaPLEmzz1+9fAu1t9eQNKgy61rzBeMVz9eA301xeshS7PogN/dE5L7wflYZt0qQGblNBPWvoaKGIzxNOBF6MCSN8IKwmgx3727MIYfI1myr"
    b"dR/yEJdLwd4ok2KmoVdziuQrJUaXbCBLu19ee4tU5Dhc6FPuZEOp7qq23rGafJxZRN+GWwo8xR5mQ4+zQtaHXJhn4E4h8V9GZEaeFfWLX0ZUMkZI"
    b"laQ6uiasmzNKUHsKHHHOXt//Rfpcx4wJKoWULEUqtsvipi7ONKi1hkLtqaHul3FTnyz+P75i7xW9aGFAdVVr9D0gz1DmsT8C9BAAEfhcWDxrgB7L"
    b"JfEPRkSH8wXQzVMYnRITLz4XZmBcpm1lRYO3bWBwcCWeZL8WQUd3oB65XxuqNXfmbivqVNB9iiVTqh4uUrQnxooHCyb16rsrPvuctn62fL5Hc9Xp"
    b"wWTgbwYm7Gb7ZeRlmpe1jV4V/BREktN8vqA3/GBEvLhQ3BONic2MJPG/457mNwNEFsz9G+kVOg97BDxvMVbm77A+1z/Xl+r26ISaPjlURTmjjdV3"
    b"KDvfkIYw03HaMuv+pfJ58wx0Xvzcafa3eyfsNMuzlQkUVCW/GNRMvEOJZ5H4OWHQlzQzslXUE30zpjo6D+wYqGbdKirm/ZHyEzkx5FXI19Qm/OeA"
    b"UxywtllQ9k6zbnGdYlgimPlFm278UfNoYmhQOT6mkC8dMkEdcbGcp1SbPnJTnAesSPPPywWebPy2oFJ8M5ZA/BqgvGDueZ6WlydQig6D9c6K0oS9"
    b"4dB9DPqDs9kiWis9g5PCrqGsYD8F8UbubnM32qE278m5WvmduavaDF21ZlhS9ebRRK185+INw94FrWy//KgCRDbLDVus9ah503Lqyr4AC3sGy8Jq"
    b"iZ3Baxg9TFhfTwQxDdYsXkZAjsWNKosbjkmMOM+Dt08tXAtnG30iKAw7iioM3PfA26D7JozOqOQplaqdixaAsQsmt42XTvOUFYuP1PCmqX5WtHBA"
    b"v9ZcszxmJi3lmZHOtEAEug1djob6BNkh2+gD9AhOdDhVdB2sWCJMjKiMgg53/eISoYKrY3/AkfNh/0l88Dx2AlWLNvrTPJ87jxlhD/uduXDdWjN7"
    b"kSzlvzk7Xivv15aB/VomVUgvzqjmG43llqjlG4bXhqPmekeRbx0yAVVGWBe8mryGRA+pA5HWFn0i8npEIIIv2BeOid0Rv39VvHiIB+PTPrCnLRyo"
    b"3/07Qhi2MLDo87l+Xk4G+/e2okOpAxGoQX11at9IxjRSIdHcXCTO7Zd3zWRJLy0cMm0C/DbZ0GV8a2105fjUvm/RPWRk8AhpE0UVspMN3y9UBkuM"
    b"yAlrjsyIhb0xUH8D4ql94TlhH3BEtMagO7i/IJABvPeSjWGK026aEy3MaR8ufrI4LMl7kzF9aLYVvO1Ds2Tp/nf+l7VLfUvQOTxD51g+5trqTfb+"
    b"V2A34X1iAkDrIlo86zQf7leo9M4IGxWy4mtXdSX0REMn6VvgjfcCJLKNDrI/gYUOIPWBAseg6ZNFqKheqiPrHy52zUBXQ7H8K+UvWtlcllQwMyxB"
    b"Kl4bkkzQ8X3nYp757grN/chd53uDUxBYxNXkW9THAK9BFTSlKDOSL0iMaIo9BJ6zOhrq+2RGSiNHhVpeJYMesj6IiEvDLAX6nT8vZ+ggK76id+t/"
    b"0e6XR4M8XAvW7NG0zZOlTdNXwelt0W9e+kanV5/Ripe+AlzniqfKn4+LwJ/E1ZKM1FxGMu9BWE04NypNCJ2ToU/1/lVeMSESOjhXRh2MuMufZ5WH"
    b"CIIu4sow/4WIc1aZby7aF/q1m5e2GzZohJOOEYV0cDYVsMb8Ge8UZrpw6hKI97H6BnWRKk671txoP+v6q/uYPwH3b53q6yFrGFv4d/lQSx16FnOj"
    b"zsevSzInQNU1R/gtoS26Muo030+Xk+7giLgK3HGE0HFq6YhaNf9wsdFYpk9QQYdhlgypKNAoVfvl52VewCka1G59mf6qNk7LNJxcTrBXOck+Haob"
    b"34T/jvCX4BKA3EwgAhLAOyTx8wRCwDzLk/MT0oTQI7AZxKhOQTB3gJ5LCsZcR1ORf3YbrU26vQsSjdlI1lO0KZLRUZbs0Cz0DYArssCau5TP9ecN"
    b"w4sbNOG6PPMlG9/51nMHFUz4EnsMl0sKpR4GUTdPAH0ANWE5YZVR+Qm1qxRxZ0WJETC3ZUY6wpN5jxkPyAWYegwGzQBY7rn+0gJOA10+wnXnZdKx"
    b"yemuGdFCqvqoQjBzHuQa1XyWXmDM0uM0KWD/vLX2O3N8kcgyQh3OhD1NSgyZZ8Gb7oOAs2nCTAJulCIuKbErQR/176gEuFR4O4hIR0jVqE6kCUH2"
    b"1Nmv6HlKnKZM36KHihvbAHKrldepGtSCmXbZeVnpNFctAG8c9trC6XqzfZU72XsVMP8IfAQ+Png3tZDVGw69B15GQC+EfvGOeNeq8/FK0agQVicD"
    b"EefCXnCp9ATcdbQLme0edNw2VwJ89VwfrqtY3C47MdY1MzjbAaLgoVl4B90/RZuHkWePTqL5ZJFhumSTOLZ7HYhE/GrMVuxy0NfUe6zG0JywTpBX"
    b"+IIHYWdFYnAmFXG26MzIE5GESJMgJ2wLX8J0E1ajIpH1nl+ciZat2q3aLuMVsDO0MvwYVBZ7snBEfWi2dBoqurXN9y1NGH/RKlU/avqWDjn07kFf"
    b"q68brUJ/iv2J3Ew7woBzUdCzXs6HHYQtcYKEsjioQXNLmBlZInwAng/qY5RgvgfrWR3OJXi2L7zbM/1TBZNO+W2FT3VpoVZuntHKMqaFGpRx89In"
    b"izhNrH7f8ln7NfdD/59QJuwfUYn4dcENjHkWi5cfug+80dN8OKPVlaCNPxyjBOuNCiFaORf2HTc+2IGrRs16HrparN26bh3fnG7ULbbLYM9e9rwe"
    b"vF/oa6GV3ZTsUk4YSeCUVqo3aBqNHdaHLkPgNQKHSUOtR+WQ6+jwZiKLmx/qCGeAHZoL9kt+QmlsK9ibo8LrEQ/CHoQN8e5QZnAR6BPebHc72J8t"
    b"eiRAbXt0ghn8WK28fD5V/QnI2JjpdlmKRDW/1gwVN+C5Rxm5K7967gTkiIPoi0gSeg1JSdexoVtAO28LeJMaEMXPx2vjoZOGSQCruudADPqG82nw"
    b"FH6f73Pnz65EC8x7+5fK9Hq1fiIFPIto4ROQHdtlWlm7rGn64eJtc5JpUlcHvtx9U+0KOTCFzEGdRmf6SzCqkJ+YH3K38Mu4x0IZYaf5veHDMfkJ"
    b"LWCfBMBTVQk6wYl8EEall+I9iCPuCtcXjpPL+5eqwHuESKp1HHJAnOZHzVFF6bRT3i6jzeeY1pqLDY/UR9Tpxj+vzHk3IUIRcnQZsgM1EIRjTnHy"
    b"Q4+FurlDPNjXohRdTICKbbeEnQJ4OhhhJP6f6DuIHZgfPHlOoaPT/Npw33R3KUtvVCrHtbJcNdztHQDfmGf65OsUF4ww5xdoUtXbDQL7Bg8X2RS4"
    b"jDyI5qD6SD3MJo4ArGTh8AV8cAr0UeS4HfGFYqjcWRNeJbjLR4dephGI3egcj8Tx55Uls3jpqLnL2KSTzeVOHJptUFeq+7Xl8ywZVN4jzkHX2wvG"
    b"zzRWTZex2Zbp7UHYAsEYPyoY82kwhWXhuLnFPFgd3AdwqR7E6ZsxuVGwWx2uReIHc/8SnIH/I0rpYrveWjeDlRItZL1EkyUtmCxSQT0kqBIimLkz"
    b"x5IVqaAG7wH9BhC7Ni1/5uj2liD9iDLM70DE5DIiOGdY7bx2HpwHNAFcnBLTFHsVIFWogQIdU7UgbuUHVeBCfL86UldgTfqlpcr8cLF8ftu4eeYz"
    b"zWeaHg3sKYHqmH3yZMOSecKoVzeon+vbbWWewcC6gBS5GuPBmMBT6dgZnGOh8B4QnuBMgCagv3YliJKdAsh7vuGcpGTjN6LGnCMrbRb5UpKJB1i1"
    b"Xg0nH+0L1WCtBNXgbNfMmKJd1qE8tQTVSTZodIv3TQxHobcN0YwsxpLQ7xOL6BgO9MlpDDUJqCIp4KT6qKnYeHG8+KwIKrugQx+ym2lFQV5sgk9p"
    b"T7OeWho0nbetNRdqiXMlo2K5V4vTeLWqeQyIVGYQHeG+SDfGafXqK/p0e72HifgFcQ6Fw3ixMxQ2eKYysNIWwGAqo86KtokwsYdjhmP0Udcj4IxZ"
    b"FlfI3EJ6iHuBWut8YutdnjBCZW4yOFtQyfMJ7KnU6NVdMyzZIIjEI+rb5nrTHt0RtW7xmuWmy+z7A+JrRDF2CNsaRAVP9SE3PfQuYBTbREKAsvWA"
    b"g94EaylF+8BKN3gV7K+pLCILO+k+YWuz5Ji+MLVZtAacZp1i2/g6cLKOqCEeVEjrZ8uk6xTHjNAd9DMNTnNqyW6rcKUiKpD3sLEYEbYt5DA7GKxE"
    b"4j8IOxHZHMmNGo7ZEQ8dEM6KboF8pgFPZWDsJfZgdiN/dWxeiVpGGZ3gFGfoHqnJ0tbxr5Swkn1pAbq7DM4qpE8WoFJ1C8ixj9TZllr3R/57yO7A"
    b"dXQJ5kviRmY7bweI9BMAT8In8opZ8XCtlBiYWQIgu33I3Utrw/+EEfoa7TdsfUvpRiSIToXavQvciZsS+wLEP23zTdPbZWI5wHoge6GMPRo7QPEo"
    b"u9n1ReAzRBuCgL2KpQR3c9p5xTwNiEvR4QXRtmioWNoS5xVfFcOsGQAIt5tDD8nB5KOqvM9WdllRIAN3AUYtAZiuFfDbDqVRCdFQ03SLNH9mu8yr"
    b"hdFkq3ZAdUDfYS3w7EAeQ+5Ap+D+L/Yk5QMORFp5AgbArFfFKeArdSWcBxkFE6sUBd7t9ynOXtoN7FPEn91PbNmWZMMVfY7JbIRTQy/f3pQMALwD"
    b"3hvgZAoprPSE65Bms3GDpk6l0Lfac926wEZUG/oiTostoZ4HkSILMPeacFu0V/w4qlBsBrmZHMeKLwCxcAs/lvsNR8K8jrcgg9wHrMTl8waFHupx"
    b"t6qSZntHuBPQ4bdOdWcOqgibZwCb1xw1y5egOunNxWTbCe9DxD+QJ1EReC/YGVOc04DfaADDLIiG08TwZNWu0gKMnhIzKoTVOh27jDtDCUUd9dpt"
    b"VeBLKfS6xc1LKYuDs3FT/Df5M/AtQu8j2yRL1g/Wu2A8ZOoy2gH+Ypigh0ctugndi9uKVRDiWbDCeQPEpuZIGJX6xVOxfWCt9vhSEDekkTlhUNu4"
    b"h0kNikFMACZ7G0RUOJNtNlZrkmap46eG+uRPFkTv3mL1ZP5M/xT0PUoyFRueAHxZZQ64DwRyMLdQNbin2Afk77gPwGrpoVWCs6Id8bBLvim2PrE9"
    b"/mKCIAE6AJkE86wMzlZWMVEe+MJTZh0EO7pSXaBhGijadYrW8WOvs6RHFW3zkHPkTmRJKwGXhc7aNwwJqgFV39Kf3bsRn2I/QEOftePkbwCHfAAw"
    b"E6y3YGLN72r++wGCE69KSrwZA9WSm0AMq2D/JTgYVeYptxwy5YMIxFVbdD+CM6yfiH1VOHVUAX19MqZbx1ukwsnJaTgF3giib676gnHzCtKvwORg"
    b"AviHuB3EedaDMNhjAhHwVOxUrCJOvKp2lWsVdDcqi4sHnGMLP4NzmD1A94BzxncugSgEI+ARNezOEszkDJOGWqRdM0hF10zBpH4ibursuGo+2bB5"
    b"qWLxyULFYrbF6PkHkoW9B75aHe5gSBYXTp1XAQyeG9USp43HxEJGJUioT3StIoMTlxiRHqrgsnj3WB+TMYEkT6NdbVLoZXMXAUq0ap4sDM7GvqoY"
    b"ODGmkJbPQ//tRxPNY1VvNs2dWjJajxmHF0fUX5j2r/wNPUrQkOWkbvwdSjEvMeKWEPYi34xhgbeIic0CT3YecGTiakVcT/S+cKg4NcXxsnopcnSS"
    b"54mt0ajQdyhr5ZBbQCeou0PH+6NH4Jw7rD7oJ7aNM4YV0j26SUue+Yr+jFahL7GqfSdxPeRQ6ncESnAh698xXylqiu1KGI4pBSuWxmLAnmlL/jQp"
    b"JaY3/AX3O247rwzs0WiK09todywfMsmXnixkScVyWIPok7tffffq5ds48CXvzJVOw4mic8NOeayeZpkwWnSF2mLDdttZxAf4seB68ibcSQqGA9eE"
    b"sb8FPN1NkKvbQazMiB1MpCXXroIaYjd4csDsujls9quQh4gvHFrbpKVmWbdYBpABUmFUquZTJBUDpKFboxnT6xTZAI/YJk1vmscuLahBtthuKDZY"
    b"dLfNEsd/oo8F3aIOBEmJT2nneXxwAnuioQtUS1wG2D0sgEf2r4KOaOfjt4mqBLBDVcv7nv0nei2pzlfvCFqpWT61lKC6OqUH2GcXOPGPJnD9H756"
    b"MHxT0javAqe/cCpneHS0QwmdLpdAZMPoGKajzu8wyOCntAfkejLsIc8TwE64UnA68gGuS4mBTmCwJwdOA52IPBa6gwe7F4K5fnp8sDvQaG+086xQ"
    b"J3I7YHBN0/WztHmtLHlwz0vGMHX8qKJ8HlYCMscOvgWsznjAenKZtJRsYJjWOv8HxSJmh7SFbCTbacHcu3wCwAu2aPGqiwlwD5WBSDAMnvZ2Uu2q"
    b"3Ci+4AUXdk24ufdYY8GV6H2uOjvDobJAPhc35RgpnEqazZ7vmvnu1b3f0K+3jR+aLZ9PmtXKWsfTRutnr+hf207YPgII6prlvuMi8k9BuYxchogG"
    b"fevzBCXCxyCjr0tCJgkSMLFlcXB6RpDQlQC5Aawv72RXM6+ytrJOUnZgi73XLLLl++9weJn05dsTYxdnjirqZ9NfN7wYGoQK3bT5+tl2EGET316c"
    b"idVzVzY4rljHzNmWagcauRy0BjCeBPpjRgs3J8wRfvWds1ktiD8ZsTAeXAVZWJBwMaEn+lxYBjgzcO2NzDuUL7Fb/XdXyi0qy+alHwGuODt+brh1"
    b"HOpXs2R7XlYMDA1uAxj+yUL9bK28Z7Jy4tKCcylo5ZjdbL9k2+BI8lRhxSQJE3Z4wL53Rpg0Es4m1a7aEV8W1xQLo/pV8c2YrLir4hIhI6ydl8Ku"
    b"ZCTQv6aOkI7h8vw5jmuWQRNZn6o+OdcDdu2tUYXUKe+aGRrsfvlgeNv4fnmRSjYH0U315FfK/UtJYB/mOX12ijPHY8PUkmzMUo6SHsG5wYOVpIzY"
    b"lJiLYD+3xMG9BbVkU8DKXnFmZKegkDVAV9Jb6QN0eogE0+o76uxdzjEdM3q1TxYU0t4R9XDhFBLE+tyJPS/PDQfelkl3KfcutM2Xz9+UdM1060S2"
    b"Xx2fOeacfCfZ4w8oCG0hGE4uw8Y8FsoXVAmkkUKQpyEvIsdhAA9LE0KVfEwsVAYZZkuYT2lGKlSCXx8UgTzlzl0JWI6a2w0+FW2+dDrxbdrodhlx"
    b"TjZHHf/wVc1I8xj0j2pQ71LeVqRIjiryjakrt53OlX2AGdz2/i+imRhK1bGhRvax0E7B9YgSoRScZEECzKKFACt0Cm4J48WwSrwv/CfmCdo2OqzW"
    b"OihlhPGA0bPTdcFebzpvsC/cmdPKlOOjo5PTSbNJs5jp5MGakbOAQ2XPc9V7F3YpYRWhSddmiXJ95oBdHm7Pbz4M3hS8lXWVhWPC3MoXwFpXblR7"
    b"PGQzKTE90aNCqgjiy+roEqEgtJKxl6YKCaVmhwjJK9jPAw9d+1eyLc4lt74IYJPJ6eaxtNHSach9D0uOvU582/qOwUEc+AQgzfpZlLHL/rOr1zXn"
    b"rHNVedGoL4m9lEJWD/Mxw82Ft11UwOUfR0EfAAxAzYUg50W/q3lJIxMjFNw6sMvSqAdD0qhCcjb6B8/nzn6nwM43l+nBTpKTQTbPnRDMwI52lmzL"
    b"ELx10wJm1a/1qVpVRxXmmVLdV9YMd8C93dvm/tGz6OvEmoLZ7FjuRsCH0aFwnkopKojeEZ8Vx43qiY4XQw/FW0JCJKy9pYduZJaHHAxZF9xLcVAy"
    b"8DGBTme77ZhdAZjJNzraPDzF3Anb5G2QJTbNVU+ShraNe6dOzkk0Dxc3aJQqsXyXkmEqdMZ59W6jR+Kh+KNRT0FEy+DAs5bMmwAcOTGiOdIWXQpQ"
    b"VEE0rDMkArwLVw9EaMIaGF9T99JEtIPg7RsJf0cteCnOz52wp/yCcasW6uDHTQknS6ez5+EOLxlVD+dOkKW5gON9oxtQQYdJiaZmWeg55Cn0Cj2L"
    b"rqteJFpMItCG2XaajQlVTG7w4P2OLbpfrBRRRdyozMg8sBdhJed6xA3eceY2ejlYW0rbTc0PuoUie6JcXudmt8jGN+9cPKo4L8uY7p86L7MvQOVW"
    b"Kog5XPAtlCqyvlQn1OwF6/tUh0y/OK+5szxZnp9dDpfVF0s4GHKVZaT66SnsbzjwHjkQ8Riwi1YRdDQcFULtzVvCsyJCJF8A9WhfhXRQb1Gh/sW3"
    b"+D8EGl1WR4Yb6bxmUZuKVHDa3TsFK9eV6hH1oVnGMH4sbgoq2aMAJoPvXzADGcCvnkJnqvvICtF1121EUYPstGbaJoqBQWE1cSycTsE+gM9zo6SA"
    b"15QIqwQaEINORLaKYDVSwixgttIT6H7wb13wGWxCoMF9yl3ltTqgyzTs/VdIm6ahSv1nAJV3zTS+bh6DGux7dBeMsM+zRbpdlmxosR719ju/cdtt"
    b"PrvQ8R3qONlPf0r7NDiBXsCsYDeBX1AFUDs8c1Jw6u7yoQIKVeQVN4OvIWHW0TNpjxleVgo7jZqBHwksOWnuTb7bALf0LleqzTMtUsh7yuehd51s"
    b"jv/m3HDlBLwvIi1d1RoBjoqbUqrugxxe4drp2rySbz/kKPLRATJT0nspItoRRjzrMFvOh1i+UAzfwlkRvMlIjGgVDYNYAB1lh9m5jK2seJYX5Ict"
    b"pAj0PYTde8Jb76l2OJZfGyBW08papC1SqIismhfLHwxnjgknu2agNmoDiEL5M5PTQk2Oaatz0LHPVe+4u1LlVPqCCXtpDYwTtAE6jgm1e/+NKuLB"
    b"TpBGUkWwLk0FrF0pgrdWjLBh9ghDyITTcn56PfljTKO/1D3ixnt/cRKXn+tp83CN0mmF9OTcLoAZydLkwWtvcyeccq4a1lxUIA9mTIMzYxa7f3TE"
    b"Ob9wWB3Drs8RCUF19GpmKLWScZU1xYG3xfA0FERDzXRhNLxVDkScFcWLK9/dBcCJ4o3MSvAtjjA6g4uxg37ANzxH3IVOmiXf+AQ8Z5YUM900bZ4Z"
    b"U0BEnvfG9IY6njH9lVKoubRQPt8nn5xWqrqMZ+0NK786Bh2/OP/q3oHIxsO9OEptAH/3Gw46FPZCcqOqox9HxYttICaUAGavFMEb9LOi6HALYDoS"
    b"pg28sY3MP1Lu4MKQV71rvcXeR+7ttguAX8OpJZasaRozLZZfnDEDbpUzfGv00USLlPZOr0k2B900qjVfmBrt3JWP3GzXHvf/ej9E7SAW0RsYI4xh"
    b"sB+LeVCpGt4ZesH36ImGO7FECN9IIfg6iRGMMAV3nmVj3mMNs0epCUElGIdf7fnV8xWIzkfNcdo7gC90zZDB2cyYzp85L4OZ+QHYldWT5hkVQJnE"
    b"uZNzZdKvlNsNH1me2BiOOhfRlebDBnpxyOACZhHdy/qOe55H4jvC4btviYNxWQi+CszPheLq6MooQqQmLD8UqsrfY1UzCQCZlhEcqBOBEt9m9+fO"
    b"Fmu60appmzeDN3FTIpzsn1JI4f689nYfyMuVE7AqbFR+pYT1qksL3bpd1jo723XI81d3s3cdogkP/Sb8dAznOy6sFAQipJGwcoSJhTPTtmh461YI"
    b"8JBS1BveCHDDaX5+aAU7k8YPRgfV4MKwfchL3k5nOmAVV/SwQiGWQz/f5rHqSYW0XcaS1YzsG0kbhb8CVt73LhDnzssAl9LhbbUrE65Bj8W9yycD"
    b"2CQ7hMJ6zIjl5of+u7J5VlQo3hE/DH4JGWDfyiiYN+Ev2SaCMSOWW82k0ovoVPrfSBi8A/UHL9R1PQUwIax2Q66YJe2ZHB3NnRiWlElhtToP4LSS"
    b"0TIpT2lfSADZ4uIMT9mt27d8d2WDZ58vyjfmdyHo+MSQeBab3cKFns414ZmRuVEQjUEMDHNmSow+CtbG9YBtXY+oAcyqmllDuQ5y5qfBtwhfow54"
    b"KCBbp1mN1gnjGS08l7bJgknpmB7w8CzpeVnmmBwwnrOAJ7eBL1KkgnVE+CtOLutXnO49/lT/B4FuZCJ+hjL/7lfA73EQZKzHUTdjWgDPmoo9H78D"
    b"YON/xwzI+ZojGWHfcH5ivgrJDukMziWV43ejjGBf4m00gFl0i3Wq+tk4wOcyx5rHJqf75Jjps+PJg0ODZ8cx0/A3tAFWACvBv2jLLbkrrS6L+5L3"
    b"v32bUPNYeshG5g7eQ/YWfk34dbAn4O0yC6C19vj6RHLccExl1GPATs7Hx4Moqgk7A9DVCIPLMFJrKNtw+xG/uX50KO0TdvgbvlKWSYWTJaOZYz2T"
    b"++Vl0puS4sGKgc43JaNaWds8nPEVywun7sw9139ksdvinCUgg5/w/iPwO8IdChvgUDhR0CnoBBFbGJ0Rq43PT+hbNZjYHg/jxXAMrPlkxJ6INAlS"
    b"2DaAM86wlHRT8N/Qi745J8NR7fjIIjAeUWtlwknleMmofoIla5dhAH5NfdH4eh/gSRDDJs2K5SmSw5KrWvHSW2um7TdXhtvqeeZdh95PqqPbQBw+"
    b"FwbzpkmQC1BTfgLknCdX1ydOxQqjyXGChNtJ4lWwM/NY6EM2BeSXrSxVyCv8x4g611aAgV9aGo1zWhibToyVjEJOKJjJADgy9cXzV1uG9BMwSiAV"
    b"FwG6eTSRoNpu+MF6zXLS1ekUerLdFUgR8TLtOFPIzAmDvUZ54BcIwS9wAR5IS6Yls+Iro+CukK1el1QWlxmZHroTvIVCFoaTQP8dQYf4xHV35Rlg"
    b"wZuXrBo4+QV15c+OwzsUlixnOPVF7CvS0E3Jprm2+UMgkkrHMqYb1F3GgKXZ9h7Iny0eq8cFGLidVsk4zK56p0ieGAFnJC6CZ1Yld7z3aZJXDCuY"
    b"5oRd7x1KhD3IGZw1DAnIGxuZB0PCsNu9XueRlUTL/qWKxTEFZlo6BnXmm6a1su0y/FjDC90A+nXrOPR2WqfYLxdOwrvjdGO5pcWKBBmc4r3gex/d"
    b"TDSCjAWnxNIAUoN3tY+jSt/VNxJSQ98bjrFFXxXDus7tJOhJ+5AtZDYAtnaZ9hM5GocPxDk7rJuWiw0F4PkLp/BjvSPXwPowTteMiPoqBiZeY6aJ"
    b"IIvK5vrA+oclSlW96dRKw8qkG+lN9m/2h2EpwRAzlHFrwreJqkFUVor0UWVxY0nG9+wpJ1fDnFUJEJ14lXiVDfBUITMxhEiB/+qCytGT7j/YzMZk"
    b"A5z2uykZHT03zH/jnYK9m2fHRX3w/dsAR9SDnL1OoZ9oHbcv3DYf8NDcvwL8nOof9JuwRMpOdjGvhdsbDp3IH4OvD9lDfaIoZW+KKhkTC/XMc6Oy"
    b"4s7H50ad5vcw/UEkUgOJRFIQ1iAXXVesB/TVAKvB+krnm4nXB9+2SGvltXKoGLP1t/TXTjlZX7GomnfKM8dYsud6q2OtHxn4CpHs34+sRu0n/Ymu"
    b"CYPfHaqgwFyUEnM4xrVKlXw5pS25PhEip2YQiSCP6hQ0MGpJGzFfYncTyvGPkbXuNsuPGqMSquNJQfTdMpQ5Jphxykun7X2q3q2/XXvbqso3kvU+"
    b"VbtsdLRtPmp5feAhqgr7AvMxyo/ai30VAh1A4K1Tv/hwDKwoH44pjXWtCn3vSYps9VXxRCi8mT0RWRl1IpLFyw9qQx5A3EA2oANIiafLfnMR5lzp"
    b"GPQYKB50jGhlMAt3v9z/6/H+B8OiBehRW6a3L+ROJM3SLBXIbvz7RKjBHkxowqtC2nn6qP//DiDj3Y1NvNic0JZcnjyYeFUcy4U4tjE0TRgdnkB/"
    b"hf99YK233bvTV+frdcmXilT75c1jjhH06z0vYS02G2S9s+Ore3Y/0w2I5bfNOAfNckUPe21ql8r9T4mtQaqQvGBTcF2QkbqD1wp2mFeclAijS0Zs"
    b"dbQSvFtBAnH1ndUtcUO8W9RACPRZSA8ton9JrPLnOHx2/covzkb7dkOdKkvqGEl/jesvek4acsp/1OxcRL9e3aPqvTFYpKp2HAFIcP/SxZkNGoF9"
    b"K3Y/SQo4UQ9zDYjYcM5JCFBGe3zHe77UsSRFXCAiGuy2mzGHEqETCZfBJf2OsC6YQMuknSZVo1pdUluemWaJWg7XjagFM9DVHmr57Xm5XVaqc+t7"
    b"R1S9x/vPDeM0FKfVc9/z3Fqkci498ioIH5NHqR9wWrhZ3DJuThjUTTkYYYuWrW5YczklKbE3/EPuDp4jvCl2R/yosJmmwDSiSvGXiReDXmASfIDP"
    b"L0OH3j06O+AhyvGXb9Gv7X32vhNjdaqaZdGCpH/rb4zhO3NCx6rAPwODPrWpb6nKv5cIHU6DwWr7wu/yo0Em00fdEvaGs+ITUn2pSYnSyJ8A49Gx"
    b"o8OhLmgJdQdaAvb/A1QHZgjZ7f3Nft9UbHhtqFiE95jUcTgZoOqtGKDNJ1ruOzBgJ7tf6SdolgnUDqwEI/PnmR2uRHwRYDuP3/WDQl4biOgNTxOW"
    b"cR3hSYlH1shWV0YdYSQTuaQRBuxcsjF1qFPuX5wjbmJgfWDWc3el0wwdK7zaoncRAc5sdTw73g/wtd2AFGpSXyQPto5vt9WTE0Pqgh7ifrMXexnk"
    b"e6wMTj8LYlaIm6WRDwCrLGA+ZB+O2fXe7aRtouyQh/5fAi8INmYTh0AbC9TZTy4HLEmOj9xQCSnPDJX4rJofNYdAVIoewfV3PDv4dsyMQb8gtMuK"
    b"npvejCnycQru9+y9tFuEHx1fEoVMvqCCzeJVRmFi2+Nt4Cu2cH9iDhHnWV6xKvlmTASn0P+DtdEVjx0L3k19H1sMGPTmJZWl1S61qU0TxnrTNQvK"
    b"uN0Az9/LtxXgCc8NXzCW4nfwXtvYA/w3GdMtgUDEywioWWIPfIuP4EyEWgAbGRX2RCOTWPHNkRKmkfoP5BtceijERRmcl/7zhiXzZ54OzENcKKrN"
    b"At0Gfnin6d8IYsxRc46DaZMtY3SlAP9sGUp9kTPcaRaSS4TD/rPjwkmtLCQAKzM14Vv4tzD84GJeY2gdnR7yIEwpcq3CxCZGUOkMcql7wn+Z1hwJ"
    b"e0P7vd26viWffau/HvmNP9vSZpm0DAKWlWmbMKJA/iIC/HPIkWwQgJwb+0rUVzC5313KqYxqsbIA+uhQdhCiw3vDmyO/407hYWXkA44yiEixcM6K"
    b"yuIKxWBdei+KZlF7NOScsGOhdyjV4OwizakrS84q7+aVNsvIyg8eFKLd67ZCh5Pztn4n153tztJvmsscuwxOhWq+FA1yBbPi3STND9aNTFindoSb"
    b"gu+xcqOqBLeof8TlkCvYrYD15EZlcNpCnrlly1hfHwmi6lz0eVu7bcKe49CvBCynln6wZnpN2I8xf/BfsZqNJ5ehY9Vab4u1H2S1zje7n50aKjYE"
    b"QpojW3xl+lR1oZaCvcoqZEWHf88OhMC+tS18Awn61EOPs1aRSdDE+ZDAXcHbev1DxHrysSCk94L9AtgbeNtvADHuW77voCF6cSzsBp/IBuK0tcyK"
    b"A78k3ahXCyc7njW8UKrK8WdFEfgD+l+0FYsDKDZAXTd4sVx6CCESev1cDwkljIEnhTEmOtzNXU2+C95Zv1OFrsNdxP3iPWu32+odCXaRjWG6YPzC"
    b"IUe4Cc3ESMyw67Vtu+2GbYPjCwfDtHOxabroeXmvWN6AbBV1Bg+anuuFmo/eqQ+QAAvqpYB9H3c45ifm14QdxLYQqF57S3iaH035za42HbDKfDtR"
    b"I2i9l+Gw2wYddfZES5JJaxDYP0blkgbJ/wq64P/VUWxba75kewlYy1WtfmL3M0l/+XwLITNyBmU2piw26XYQ5Xw4Rfc9O42aG8UCZ20NA6rbqUJ2"
    b"8K5HDPHusfqxvcv3Tc22td6XgUVf7soJ2wV7ofMseJvOJYYp2+3AESkEWjOx0c/0/sEWtfwDYIuw8zL2Vd+vd4eQ5lLOaX6R/YYhVV1se8yAXbtK"
    b"kZA5xIMTj2nCQfJeopiUy2CEHYzo5uylDToO6OVLv9n/4MX7l5zXLEX2Q459ri57uSXZ4LYeRawmD9DttDs4BCIOcGOa5YahWkObv/Z201P2gFBT"
    b"A95YwPtwsUDTt3SS8jIC5lA5X8eGN2W5Uc20p0QL/hb1Bm9fOFSTsHgzdMUGqFpy1fmZI8mktLe67ntuO7+yvjZYLI2IHjJE2n8JfoX+a+CS7Zpl"
    b"8xJXfWiWOn7n6aanTvkWJF9wFfvawF7cbujEkt51K4wKz/Oy4gYTWfHfs4uCFIRq8hkWvJfOZWiRB/RntMmGgEVp14IY9YM1193sLwc5E/qthwdu"
    b"EAuYLdwO6pfET5GvbdkWjG4XQDbnhlf3FD2/tNBAKhEKEUxDg/qKvpgIe62ro7eBfX47qR5g4hO03QQ0zkCSMBtDv+FcD6F447R1qk8Wx8wfWUS2"
    b"etNR5xF/b2DQE+ckLotXCOjrIbArq5V+MehbpMJ6wchTJs0KJ7tf9v363avzhgS6lnfI0W74ZFFqW8OAvYX94jSAkopSZatBBKPU4eaxJFIPM4Oz"
    b"m7qXmGl7pNarKxYFRrWpdolvxnrCkG3oTQiHK9NW6/4Wn8toDC3j7qYaCXngPO/RQRby3Stz96ank9Of+TsFj0n1pu2Gbl0lMj30QRhUP2yOlK1m"
    b"r3OtiuDEEvrQEkxe8AhjDeMvwe0B3aIIMOsz2lKdeOm1ocOaimjHPsCMI+sdvzjLMMfJsD/lDOtgSAemwIE0ywAeVg/feRrclTwoX/oTvTF0n2v/"
    b"ktZAcTaA3JkngFWoiwnu9T+m6aMGyROovyOIuE2UTNoW0tcYtWnvQp1qQFWtydBl6ZNMed7L2EpSIr4Y8ZnnBUoIvqqCmwEyXTf+kOeaBfYcy4dW"
    b"95z4x+5nhdpNFKpok+8UOBs0SwlVzj8Xti7pK8BjYtdvTGPF36IeRhQ4/sPvIh1h5JIQiDL95HStHN5Y/qiBz7QJBb3/PiZTsH2Bb9GbKG6ALASh"
    b"FFYx1mc3G9vmCyZJQ4qumvuivoeLLtJdfq0bIAhbteME7VwYX6BKjl1vfG9POi5NG7+RqQo8sSldLYSq4G/RFKdEA+slWtk6BeyeS7C3YEqoBUw/"
    b"4LK9OH/Qn+jQETiLq6SXok+tbF4yzyS+xfXfamf8nT3QaHxKm2c9t/4BRK64wIfc8zxCpHv9UIZuHWljUWpGLD3kZ1eSaZNrHjuDQ/lirWOK0mmo"
    b"335bkauuXerwQB+qidB+8GXWB2WHjDBu8Ip586x68i/ebMuASjl+Y7C+59zftz1sHvvMwwirJvvsjS7og/AyghFGjqt6/8r6xg1DGdnJjLBbmPum"
    b"LP2S8zpS5H9rLdSWScnSYYlWdmfuiv6JLQejY8N6/4OwNYzrIfGsYfaH3J0AUxRgrA7SklYmH7rzNPr+mTv1PUWqzuApznRAiqT53+DgvcHLiO50"
    b"/vukjab3761tio2mJDmKVAf0WhvFqbVtXto0d152WAIVnyvVg6ZffUo6IRI6XpoEW1lcBlR2GKC30kvxi66oZagr3/GM8feEn5o6B2f5wY2hDehz"
    b"mOXA+1gtb4h3mr91LVynZMuV9Tvi06hQKfbSAtJcZD9gFS+p5s0z0AUYqRBqopZvBM6wKqP+PUtawc5lnKRcDzlBs5H/hj7kuGDsk1e9UfWe+7ux"
    b"6WqHUz4Q9CBshOQP+h63mnw9QhOmCatLTd+QvsH0/p70ptix4HJLu8w8E6cFudyQsnhbUT+bNAvrArH6C/YCDIZDjjuyBiqSn+YfYWyjHwzJJb3B"
    b"Nbhrlh8uZkyfGhJ0n7mT8JOgW6hpYHzHHSQ307ikUk5KTJ5AH7Unnb3uynrSxoHUbaKD+E8WH000TRuVW7Vx2g4Qwe7MjSmeLFh0NIvI/xO5U9CW"
    b"vHWtKCUr7gU3gc4P/pJYjK3xEQFTIs7hx9gDrQ/rfjp2b+L1mBMqMxXRNzL/RNdH3YypCd+/ir2uLpW9bmPa/lU72b84J6ejR0rBOgmq8nmx3ClP"
    b"UI2oyfprFoq3F5fM2xG/de2e9Ozkx1EP2UTKsaDjGLy/3FKoNSp7JnOGNz2duPf0x+F/HpodJJ+ITGFreVMcR3jfKsh+iwBqh57DY0mtolK8Xk0a"
    b"kg9hpk/OIRXQr1k1X7FYu5Rvx/sP4i/TqCJV8lDGlfWuVXmCBHo2/hhqAZzGOhVx7rDk5dvul1c7KHeO3WMMu31nRY5wyA0SI1TJu97jRnUlGN/L"
    b"T4C99wXRr0J+Xn75NvXFXbBOmRRWLjbNlekDlnD3TtT6oL20aPDsxRn3Mzem9UTjmKEEBmIDyFXZ86XTKZKaEdIQ3Gvf/u1y33M9OhR28uYnFIqh"
    b"O7VXTI776j1MbL+4IHpUeJzJdhVOXe7D9R98GzeFATGnQylfSnKUBx7iYGWUEaaI604/tfHe2uGYXMYH+Cuejyzf6MwzKZIewOuhhsat9ol7l/vy"
    b"jXmClriUmMHE4Zgja4ozCkEUXZfUHAm7AKEy12eO1nHkk93PYOXLOwX7krKsSH8vLj74DKuY9zIiP4G97tTGrWsLojNp19EMR+0S1BY8+PbWKP/N"
    b"tbekoR3/6myj9W7QtPMup5Qns9fRkivW9W5yrQLYLw46rVYzB+gNpLsrBZOC7ovdsa8eTaRIkIoj6jq7Be2gYDiwmtkceTGhYU3s+oRUpSia8t+B"
    b"bEvF4qHZW6Pnhhtf3xgMvJUP7f+14PGel45lYbQkbWOaG8TM9A1V77eA3BMvrmAfDDlHbg16jGw0Phhu6qzvYQzDDski1XmD05sflMKGnSmVUbAm"
    b"ZU/Bpe2In+LsxuBtDxd5ymFJyWjVm/TXnW8yx7pfCrrhZP4fKQOp0I0zdj30ieh471wYVPN4TCIQe3Hd6JEVsfzO07IuSf+jiUOzj9THjLXuIrDG"
    b"qDAl5ua72a1DiR1grzwIa8Pn2yd1tPmm6bTR6BHo/Scd63wj6tv9zDb5n4hNq93rizOq3k8Ap/7K+usA+Zzm95HisX9DG5Cdzr0L7IHD/yzvhS7q"
    b"c9qo5ZsuAnGYnSYsjRUk9EQ/jsqKO5S4I/5c2GWi1AbdYbOk0jHI1M4Nl4yeGoIOfKXT41hRSgU46fz3N6bdz9yTfiz0MIivCUEm7G7MfyHkK7uU"
    b"W38r6xp4/miCOBeuK7ds95qC23m5UWVxpbGwun4zpm/VVXEw9zhmzNyqug1yROYYdfza28S3jyZOjG397Xh/n/wNLiFVDmLwvk1H1rjXf/WehXME"
    b"5H4d7iTymv++r8V6W3G8P7gL1186rVevNdPcBrSfXiXwis/HK+K2idIAH7ZFw2nFTwPP9fBmhgv+snAy8JY7cXb8w1eX+/aNTFoyI+G3uLa5ccOe"
    b"9PQNlVEOyl7a+qAHCA4izk/2nDeMjtb3IJ/kvWmbf22QrzSirofI+f1iyAKpoolQONFGiMzifkdoszxZqJXbJk+MFU4px3Mn+qf2jbAH5EO/aJ/S"
    b"7q3tTm/ckJM5Ap7idtJTWg+5LmjBX+6f9RV7j5qzpKkvxp7Ih2jzV/R42+cIfvBpfvw7B2WlSMv7hnMuDKqffEyudjxSE+eapk+M9UzGTTWPxU2Z"
    b"3lQM5L35ZDExBDqAsNdVvS9Ji10vStlG/wB/g+jzYX3b/T94xsy1cvZAeS//Tfl8suGSbQhZQ4FvqSUuXtwcqeDCuVVG2BnWU2Lqig98Ccz0tvEU"
    b"Sdz/V9OXwEVVrv+/Z5l9GBiGZQBRRAhFEEFEUcSFJLRQ0khzidwv5tX4aZap5O69pNfyb5Fpdsm0vKQXNZQwXFBzQwFBEFlkG0C2GWZfzjnv/3mn"
    b"38/zGRgP7/K8z/N9tnPe5fmFZ+QZ3uqK2c/2G9b6OSd/CdeTRF0MObMiwaObzRAZnVrhvrDFuWWwsDHlftZdSW1Id5Bh0P6L+IF30kgytyV91OLh"
    b"U30s6nu+vgGfeX8qahoa6PihtbKh49lRaP/Cs766nZUtTxY0t3B5YfppEYCmiMnzxldPqAk5Js5kd6M2+0o+26WxmbrT6+L+7H1Q2DizL9fchE8q"
    b"ngTcAzkrR+eM7AmI95Kq1/qd8DMrc4X63qa2a82zQQKZ9Um12rqop8crOp6NGmrwITLoTVidWBTzIM4xdoXnV7SD+cC5kq/g1c4d+gXNZQ/j/gR8"
    b"dGeb+iBSnerTETp3DMn9Pw564P2NZ57PachHMPODYV4H1Upm+Zjrz9ZeeJZd89WjjCpVzwV54HjF1Ib4J4lxE/i4yLi1fm/SVbTdudVlECTcXtP2"
    b"9iCwmqVVJR0/GNZZBwBHUWD9wsdmhmUE79GkepJ93iZoiiQXLFe6toNWdwBv4mtWPLVVL3uUVvkAMlDH2C1Tp8avThTHh8Yei9sQWM1sZ3bx8a5m"
    b"fJNbYLF0xteI72kqN7dV6NOtOlTqsT+YnErDhUNe4uvtSU4rz/IukpyzhnRDtv4ipD6zvrx6cXXLk4Z7M56Yupco5o1vmVo9oWxSVlwW0L/R/ypT"
    b"xOzlhws6iuZzzPM6yJOa/UD/4qEWazwd5blixJKxR8YSjDaqx3iQc2JC1YfFR6wpPbp2MvN0T52+KqjqScX5+w+fBhkueIsBmw/idiXsHR83ISEa"
    b"aGHeYc5y4fjvKJM3GpPb0ipT7m97NqUbG/fb+5lD6guhZIbUNyP+4d+sSvD4zHu5b41XIPvU9GlPU1vii8QXktqdlasrsu4eusM9tzs7QlcnZsVN"
    b"jbfEBo4np8lHyq2iNPqsQPZILeCvDSS+WPgwpqK1cWNvvn6x47zoni/ZN+xGmCIoRz1VSVa/V/rpPX4QuvS/9qx86dt0o77lCTnpovbmpMc+/d6e"
    b"e8efnPBDtCWWig6NTR533jdQiiWnaJ3kI2W5OMiuay+tWvgwvW6gI7G3Qr+fW6LQB1e+tjwc8gpfyEI9232PB5zxOSFebt8yeEwX/XJrY8uT8/e3"
    b"lxvKTv5Z0vFMtHV0ZNzcMUUx0VHqmJLxHwdtkB9RFIvXKTq8VR5/4sTe2c+cj5Jq77RM6T7dm2uuYM/7eoUeDW8JyvSxAW+K/ZjABp90RTCOMJX1"
    b"lnRcbuqq/OgeOVlFfE/blS1VjnaM/e618LHE5kZHeWjHePyiKpBP0BRCfM/Qc/qv1J17oq2rbb2g+7VHZ/w7Wqch0clMrVT9sSLVk/XfEHjUd4Zi"
    b"Cb4POcenPcHNW56E3ln7+9rfn1TYB7d7zh0zBiKl2Nfywo4Amju8ozy3e5Jz71sgdnyFF/aa6y88UzbWts7rCOnea0qhZnuTU2YnaGSqC5BnRGh3"
    b"+aV6rhVj7nVLkGFK99oG5jF188bV+bd/acuiV4zYFloa3DjyVIhy9NHwBh8KKN/vEROAR5wL+reHzEFmwOe/LGpf1Lm3Q9k3xfZIclVzGrzETuVl"
    b"mcpjgoY8aUqV+FM7bAOmi3pZW2PtrgfEDye+WG4/70vW0ncPIztSnY4o9muULVH8IScnye8PPuNDsr5jur4ucXdI90DHnq6mobHCVOVHPqmeq5SC"
    b"/JBsvpdWQ3k0iylUbZVbvzbyupmNiieH7ix8uKQlxU5286rWxAQcDyBvU/N8+hUfK87KHni3AFdu+OhFK232wS2DK/WX+6d0vwmZ+RdcvHSqEtpX"
    b"lkhXy84o6+Spkiqa4tJsJ63rDXFdvk36qmWPJLWf9izEx7xDfMhq3JlafXBdYLLKKmPkB+VkTmMERNGJknXOSZbj5iLjRAM5p7bVdEQIFi+Q98iM"
    b"krXidyTfSMLEtyi5MMpx2exjjuknb0vja+Jr1O0bLGdlU33I/uCxfjO1RC+2SuOl2yWrlFc1b/ql+GZ47GGUrjcdE+0Gy6BhvwEbdzmuUjZxjTRb"
    b"Ol+qEpWwOqYG/cxvdQVbIkyLh2b2ZelaG79+mlR7TLecI2u1H8iT1Eb/jOCN/jmyaSLwskqyPyfZl4vznStrRmLqI8rkWm9QDFrMRUI68zEjpe4w"
    b"u8R6aisf7jzsGOWwmJcMLhkMHih+pWv/rkELMZLa6GAmKMrF02T7vMgaLOz5vui5JMMj28uizvMhb7TbfY/JR0iOyafJRDzZPfGiy5spQwOujYJK"
    b"NJIt5K/bGmzbnSetTvcTmS/7InWxDWHVV+qmdEfbPmbOsONYlUe6JjdgqzbDI0dWrrqlHuML34NzRh4efsOnG8ZATsj+1a42ZtqC0G/kXELnNvwm"
    b"PY+PtoWa063nrGn66q62nqV967oWNH/9NKNqZuOCgZtclTifDRYHepX5Lx4+U+slL5TWeLX7kvVq5cNPhZAc4kOwqoFes9gl1iKI/9OZVvS1M9lR"
    b"KPRTM/njZvLW8gOjs0/btbyH7bV0KoHXh6sPNmv0PsJx0S56heSBN9lh4CjwtkVRrSn2I7NPa0K2hV4aVuIV5Umeaf9CnzW3msbzRYxc2G+/7vob"
    b"xVIHHKlGnfG+JcrI9SzqXN6j6pG1hdR3VUY9zX9Za8gRKtjfqEOAlP3BNSHVmmD5ZhUH3p2c1k0irpagfV45apVvoNdsasA0yRIuvEmv5E22hU4Z"
    b"VSBssh0e+nloqynIUN11DDLq2Fe/tJFzR/DT7e1fG1dgGR2C/5Cv9SPrUqRq8i76Ky05p+DjIDJjZlKgt+dsbzJTaykqNMVZU9BcZjS3yUbO42nh"
    b"jljVxlRjvEmj3wNtR/TteiVrS69LqyTY/tpYJrxH78RaxXN/Mhv0rLpEWuLloXVqgwM1w8i8i3NBp7yyvO/52lQn3LvEjsLFtIn/xN7h2IY38elW"
    b"cjJz09CRwczuY7rCvsReWVtfXUZVfE1t635DhWsjlYg65In+5N3LMe8s+QC0XQiUK9w7HlwaJlU3qtvBf1XRueYFljX4n0yqUGp/5ViEI/mzZgq0"
    b"STZ0brCvq6SjrHdpH9k3I6jKVn2nZcngRqc340XNl+7yKwc7BZyWmZUR2oLASYFzA8i5MTkjH4DFJU9uiiRxgBMV18oep0Y5rljXcxeF0fYd+mj9"
    b"D4YM9ynoDd1z+uO66l+Qk8nrX8zsa7ClUMH0ItEY39LgPcCBnUqtgjzZbtVeDtgfHBJ2IfQE2OapPlc1PbL19gxDip2hh9DPji1Wivsn+sC53Tho"
    b"sIE8nX0lHX1d4YNtPQua8dO0yrx6XnfX1IzTIUK54J0RfCOsI3SRukaarqkL9A0gXP9mhHZUXeAvqlNgRa8qKlwX9RGmn4U8uszpadnmmIEkOMNO"
    b"pKk0kf0SrnTl9s/sq229UhdWjZ/eaUnTZ3D72FY6TTkjiMxuPO+rk6R6boC2l/ue9yWrrW3DN6sylf0QVzEoWr9Sf5NbxW4DTl+0ceg89aNTB7qz"
    b"zaI2zunPBJ5o9GT//MXVGVV59XFdHZZl7GlJsfgo+NgFkY0j0xXnRed9u4f1+l2AGCRn5NFw1r9Ikqz6zDtSfs66sXe1uYWJZz+xZ5uWuuazJ5HB"
    b"MmrosvlLwOHp3sTeDMOWwYTWkPrZzxprYxtOdplsVpkgH5Ce8OsIrYhKGtkqHWDv+e4cdsKvxCvEh8zMbfApFu9URnmelviYN/YGW2IYDb3f/oW5"
    b"jPMVNaPd1rum3dYvgS8+/T39aqNGT04S1NYlQYY2r+OxWSdxKArkrdq8sM3jpCMXyFdIzvueCwrxOQPcmA0xw3nfRpFCEeXpIQ0wLe/JNuWjTKrB"
    b"BvQKB8VnqCm2eaYdtiNWsoZTox8wFZqmdF9rrmwgZyGubSjrXYHylV9JvbzLhy+IhKxaIxOv8FwQSPao8fZUBOWFdQ8LlrNgfUOUS/nWPsPAPNcd"
    b"apOr0fyJfSedzWZwkyz5Nj9HoSnDUGrINt22RuuL2u0t7IuHT/dX5TYlD50Q/yl9IvtTOyZcF5M+6mNFoLQB4u4ktUb5mffDEVdHZfqclpxUHFYV"
    b"SSJMXE+RMUX4QLhtDTWrBU60h9nt7LJddIU7401d+lTjNUuftac/oIOsqi2t2lmZ27TXtEKSKLmqyA1Y+1rJeOnIFoVGCU7Qp8jTocgD3p8KGfA6"
    b"JSUxRgR4/zdfPTTWc07XfUu1dRlVKtpJr+b2ul7ycc6JhpX6YEu4Nd06aWBR56LOg80ZkOWTHeEXiR5JaqROLRc+b/zpiBw1eQqf5xPlmaZsVJMZ"
    b"RR3exBOJlflsqvFG97WBe/YdrnQrb3kfDxMFsuHCz/wyJBGOWWRD5K3KRPvhIVM3ryNPwyIe2arjutYIWLJRctRXO6pkfG305YBkVZb3Rz6HVV5y"
    b"maoVtOqEX7b0lPQzeZjYYp7SrepRG1V2sodxKv5MHC/9JzOS1jH9VKHLx5xvm+katOeYJw2kd5GzYR7cDb0z+5l98DNxlGelX2ZYQvT5iSuj/tQG"
    b"ei1Sh6lqPWQqcm7a6oAPPVbj6UI9d9O8qTuhdaDj8NAax9/wOKqZDpSGyrzERZJHkncYBcUJGlrFvIX7QMah4JsUT5JvjbuxuuKYLpUx++iDo6Pm"
    b"jSe7zJ0duUfTqK710Cr2KLzBjqX4Fkofm3foNwzU9+a/TK/zbTowMIqvk4/xyFEn+pNZPtgzRy1TzZfGUDJKzGIqyhjSPacp6unChwfLpL9V/r7l"
    b"Scvged8jY3sTvp6+OPlKStT00xFzA65qJihKRRx1EC1hTLgHYl6vZ6dfkP33Musf6AYF8p5y5ugjY2ujK1+bBNH0GZ+pyn1Uiv3noXpjrYGcZDTp"
    b"8aTH5LnEoTslt59UhHbGs9tjjry5N+Pm2z1zVr618Y2VUSVeCUyk5cs+S+f29nkdNztjG7Lu+j0Y/XwALO+Wwft8RvCuhI5ZIa9vmxU07ZdxqwPS"
    b"FdVMit3YS1boBDevb41tuFT51aP4mpmNPU1k9f7R57WtBkfSyKL5r6/csKQtc/nsszPLJj3yVAxGv4yvSatcXP3wqW+TveXe87rHV+q29tF8IjND"
    b"ETVCMXXKO5plezOipudHrdNc4Yb3Hmwm51OScyqPPk9t/6Lzgm7Nqw0D2HmG7aXXCIeH5nVs6j5I5YUtmFs0/+vpX05OjNgWWux3ub+0ipx1EFQV"
    b"3vLmqwDTPXvT0PDeaNsDOZlhzfkuD2+ZOjMt73V1jG/AZPHmIRLdFDz2e3C84kpdSPd12/uir6SHxcdlyaqdygEvymMpD3rTXPB4y5MvOiFKc6/5"
    b"qYi6EJo7Zn9wl23XK79Xqe3kWdEU21Zej7NNsa8gisXh1I9CPtvuGz52deL5iemjYv0SJSG2yle1rTMb7z0vbNzUPWCaimZJJ4tDRRFShSJL/lzy"
    b"J8s67/bJ2vZXzb/NPA7p7lZaYklue35iQnTg+NwAsS1Nf7SHrMokuwrmu9rsDd2RukLTSSFfkNF18sPDp8anJfklbIxI9I8RNQ3t7ch/SfbaK2zc"
    b"24GN8+nnklDZLOlcWZ6yXHUGYvZnlNEYqdPWnfxz/u09dRbz4eHzxjfEt0zdO/5m7OUxjbLr5L1e65GWSF344DnrFuvdPl17Ym+yowLtp2aDtTZE"
    b"TpqSlhQZFxJW6mGyVXflQv4pqV3xtP7Fxt5KR4zsG88oz1B1uuaB9zHvBmWo6JywH9o7VRN65871SY/9XlVrDsXuSoia3ptwKPZB3DLtFD7K2NTG"
    b"vkhofaArGNhvKOsd6Oh9VWErZKWyUo9JgQsiyyZFTSfcHPBKsZO1VFFPZzzpqpTUftHp54Bx+bRql2kXQGzk1F7VkPdaOuO8DvJMPrgssbTu8bnB"
    b"usBJU8qTv0vNnkFOSo3QHnOQ0wguPNv4Yn1rdVflq8xuXXtu/2H+keSSMsQnZ2TchItJF5MWxYYNPya/a7rTMvtZV6Xz0eLq0c+P9qzmEjxO+J0L"
    b"sg0nszBmBGV5e0inOxcMpLaTU0Tyb5wuJW9YR0jE8blzZqb9kN4xq2BK8rhHkuU9v0BGF1ORXbPxhaztZBfZCaLDEim/4bMg8ELowHj9tLMzC6YU"
    b"jl6nieFKOsqrie6S8y1ym7YbvcRl/mSWaWIEecsdFDzbexmrsSX2JrRmgy28c33t74mlmsoks214bKpsHtHy9JQniStGrDb3NCXVkp3U0yoz65Pb"
    b"vnuV23/AEiP7h/+KEXtGhY/1S9BPe5IoG5cbUEDX916pa7inK9eVx/3Z8ex0L0MXgme7FqmL+SHadwweodVUM1Ns9b3kjIPsmpT7ybc+vPnhTX2V"
    b"p6U0ODb12/faMovfZd8om9Q4ss+aXkfeyM79o+Fedo2s7cBApEXC7feADDaCrC+dN35XwroJvmM43wL+Sld8TdZdXXnJ7fP31zYsGTwovjRsydjq"
    b"CeR84ODIjOBF6jLmA2OWbkHztmf46eLqu496QWP3V81pWs/1jTryZteyu4s/ybySoovRDOvSL3tUe3N28YpL28uza0I7p1t/QzpJoXZBJJkN+GE0"
    b"WUt7eUxp8AN5PMj0UmUc4D/lvr5K1mayUR5nR66bsHDSroTIuKPhcwO6lfe4nv7a1hv1Z2vJE/6Q+m3PyMrr2ta7fSfEraN/SP99+Zvvbp4XMVk6"
    b"8o4iS0eeMRy++OiS5U5lw0r9SJbMGz87sjbaElsyfu6YnJHlw+sCZ3snMEsGCxvTKhvunb+/HzKruoF+XK15HkGeGJdNCo68NGyROpY+aS3siwYu"
    b"Z9Yvf762oadpe/vejszuAwN3Bo9Z/u1xZOzMtHULe+Z8PR2w4GPCc5rm3z5duudK67VzT650afhk1Z/aoODY14piAsGrLx5+1LfIs1zVK+bsMf3h"
    b"LTU15dVkZ5nYVytt02QR2u9euxk7MD587NmRs72LxW/zsqFfe7a3r3y58mVJx8Le4/2bh8i8Gt5xzLHeoG4np8Z2eE+aUv8G+4Z+2lWwbqmSkO6w"
    b"6oZ7l//Iuru1kTJo6DEeOk/Be25AfAhZNVca/CRgl59FPUMxHu/QJ7eR+dZkXd7dvm+5abJKiCvZiI0R5Pwxb88qcra5lZyUnaUL6AjtTO9a2veB"
    b"McX+LoJoQJLGlrgauvvq0iHXvapIiC6blD0jZWLsa9tC05R1A75NxytC7wRVHdN9aXqCBXmHvMhzoz/JasgzmxH+J/zG+Oo9YpgLFrJXxejnp180"
    b"tX3Z1+lslH3qGx+SFxYSVj4conEPvahc2GEzGnP7l/f4vQrp/rWnYGDzEGWfg1aLguWT5aUUZVf2kfeKjbXnBvN8tsdsmZo0s3qCY2xImId0NXA4"
    b"rdLvQWa9tmu7caLgYktFU5VaTaGWvDeeEVQAMYnYZ7J8t7B46GZnT9PGF+EtizoXD1HCV1JyvgrZCSMj+ITfI89msSefbTo3uLXPDzzN1j6yP7HB"
    b"kubaRaeIpsk8pMX0aG4UWPrEF4urD1f/2hOu2BiRPeO71JapN2PvhZeryh1fdF4CmxUEmqLsO2qPxKHM57JGdaXfzmErRpBZqzOCyPkcFJNlSekp"
    b"bCQ7zya3FQwUO8axSepzQY0jyeq/GUHfeH4jeSjcd9y33BlM6bF0ftFZ/CpNH2+67awWhugCeaayTj5X5sIHLEsBs1fqLjwb/Xxh72XZttDzExcn"
    b"P0lMHjc79JZ6k+un7oPNHc9C6tXtM/sCTOMdAchDWupB5tKQ3Wdbgp77d3hbZa14unXXq9DO0M6SDr9Xm4c2OOaKpBBJtQSRXcwyfZLUt2SBLOYu"
    b"WIIMhX1L+x73Hxn8wLjFetFVThNvWievke6jaV5uZXuL2mc25tRm1l9rLuybxdYFpoKk9NPKJh2MrAtsFAUZCBZt1dq6g83arhhzojBCku1+ukH2"
    b"Ejo8nKz3+7dHNhtkJytpyFqZSN3w3qemXrRZFaHVDMMjyN5fcwNuqbEkRfgacrN7PX1dfq/+0VswkG2qc2iZZdKPFZeUs6THRSdoJ8TN5wanQAwa"
    b"29ABXie0c6KB7Ol9KPZi0papWXHaUbO9Y5iCgSMtZJ/GnqYOXYXe6VrGtkrfU4l9CrXknbgiKBhoOqM8ybDOQcO9nkWdAR3ariODhx0pIoua7BxQ"
    b"Gnxp2Jt+UZ4rJDRfbW0asg8GGchc1FzzF5DHL3ZMFFbRt0Tx0mzpIpGLjua3WUoNbK+uvbY1t2kBRHRfdNYa3kHxXuYwv4SFk9ZNOBgZFLwO9LZC"
    b"b2je+CK3aX3rwl65dRe/im1R9GvIDolhw8k+I+s0tcCpbNcGy4GBT3tUPcWvggwRrgf0cZmX9xmfSr/jATd8vD2D5R70TP4D521rq2nx0EV9lHGe"
    b"6ZxV61RxSXgc/R8mRnSaMQrRrnNWtbFl8Nzg8h5eV9JBtS4CxHXp81yrlIuHk73Xb8ZujCBvUxfQ9sFfe8heM0UQh9mGkrgUkSA/pD7ht9zX6J8b"
    b"0O77pt98rwXi96i7rsfm9Ya7fWTPwPuWs1yp6I7iG89D6g5vi5qc4LJEEc/eRdXOK9YOyyRLjjkVcvl3zRW2NfxC5EWtoq8LIj6X8+Fq7S1AG9lt"
    b"dU7/pz27Xt3o/qIzeOCh0R+ZfTLD7owNjT0yNm1YQaDO865LMUjWPwd0HO8fNAzwsfQv4mTVCb+YgLkB93yT1DrPU149snbqE3uE6aGRMjQNXbGW"
    b"2iv5tWJBPkHD+pM5Jo886+S99DGe7EQ201RiCrcmO3iHhLvrKnOO5tKd++1K112XJ/4BXcRzuBDbcXO+/lfAYFNbU9um7l7w9IWmNvvfmAma7mF9"
    b"kC0kjTzq+5W2xsuDvcllGIra2d7wQXqArLyewi+T5rjPplgdsFWr8l3hmeFxSPQut96utX5v2g4ZxeahC446erZcqzH6/6ltCfINKPHKkr9P7bAV"
    b"mpKHjgzaB9NAnretL13FQiL1nMqHbOoG205dELqA9z8PTTT8ozf21ckuckbSnP7yIbn1NuBzq2ut2KIms4wmaMhzm1NeF7xXSI7aZUM3zdmm1y0p"
    b"do3tmCWNHpJ/48n6k7MHP/L5xjNd0Sv+AKXgd2HM0bZtjgjXp9RW9rLoCcSKjep+zTHvDz12id8XzaLf5T6xXzZ/bxLbMuzkSfB1W6ld4wrmM7CW"
    b"2o3/Iex2UvYY8/TBawMbBhJ7H/dX6JuGioyFJttQ8tBukEcmnyKaK/P2PAO5JNl12KxUiX7gtjhDbBbzu+Y2+3v0KnauyCl9IG9RBHpVK/6jCPLo"
    b"VxyT17D91ApqAf1KmMPl84V4FWsTLxBnS8E2SY/Jz8rKJL1iBbOEyaA6+BjgcpqNzODss1ZbR0OGHcG/hpPpLHoV/pY7YEnT9/S3gI0LH8ztT9M3"
    b"mvdzn6Mmx2UzZYjWHzdvsPQ5V9Fhqka12GetXyRYUA+pi+5Gp5lEYYszA7eLGkUORbN4tBCMqsRrxemKPOUi2SrlKuV8aY9oA1XB/4rP4Fb0Eb1d"
    b"QuZdP4BsJJu9JRrJvoFO4NVCFv8UB1L/wOuFma4vXT862yA/n2lqGtpvoAxbTT3mi7ZB+wbHTFcoF+LCgEly+l2S+fAQeeZNdrI7Zw3gB1jyzrYg"
    b"8Kiv2SfEZ4G8hB7rXOyYZBkw/WBfTQ3RWfL50jxWq6j1iPcKU1EeNZCZL5LZxEdFs1gjs5O9Q2nYk8xllE9twleRhn1Hcll2TD5ZTIny2VCUw5Vx"
    b"NkefcwvIcr39iFVjS7G32afY7tmx8xV/jf/OkWMOAt0nu5NGWn6y5Zg32Xbj90VZ9PeufH1E3689x827BW/mluyg/BfVed9dfsV+VxUtzpX6I9Zh"
    b"TI6IrBbRKmyqk5oRktNI45JwLcxl0SHZJeVZmUPRoDwqamVXoQiUwrXZA1y3qLXiW7KzQN8yKeRBktkoTrjoKhHmUsPg2zzXSlucNdVoNK4264xq"
    b"43FziC3ROYdL4fKFGO6iqxMs0PcmshJTZV8JyF889PPQOutxs4853vS1sRKyk1NekwJZ/82qHHWxOJ1JlExjklGXq8IWhxn5CXGZJFT0N+Y45F+C"
    b"d4jPfK8gj2PydyTPmS7+pDVfn6bXuMIZRlwkeYdhJQ4YE1nJLBNvwT9hJ79QgNzdbDR+D3nzZWE6fpv/1f610Wna4Eh1HuY1rp9sG4UEUbA4Fc8z"
    b"KQYPDOSYIXex7LdH2xY7LroabI3mYMugfZcj2fGTax8V5WkT96NyVCAnb7j2eaUrIqTf40Ih0VlAH4PY7D16EZWDQ2WbVVhykztpfSxUK8jauPH4"
    b"NbRHscLzgbxcrBJdZfLY1/m7rh38f5jP6EYqGn9O6UVFeLFjm8UE1rkFUdRwFCTIhUqgPV9/Z3AURKvbLCt5LzSIi4TDjkaw5avNSeYWiGFZ54Cw"
    b"VAjiGlwQDfFHwRpIzOesDBWqzvQhq+L6mV7xaplZuVo4yr1BDUi1ij/oSjQg/cazQnlZVOSMdv2Biulk8SlpoTRM9W+PG8oF4rGCDzeRKxK2Up+K"
    b"TohXMP2MTDxAHxUN0BfwBcHIPaLiWQfVxxU71lmvWfLce2NEg5U5au8U0thl0ifg8ybiSfxmx9dGyFlNQfYk7iE33LmYT3NdFsq4RvPq/p+H2ux9"
    b"zgiq0PXKQc64ZoXPRZdlWs093xAfzpeciDJXVsslD/GWYrqBzaI1bDdqFDWLD4lK2ARRoXSPwimNImcDMO8wdY4ptsfCTnYzjPQbiY55QC9HH2Ab"
    b"2MbL3Go8Dd9hMlkv8VxRCzNc2G193ZI8tNR0EixTAL+BV/IcjEPFtTivOZaAJciwSziOy6dPsQKtomh+DYzheP968GXJQ9jI2S+LPmKX0U0YITLL"
    b"OkLqDZizqB94h6l0kjUOzj4WUB5ty7TlcP7iBuUlZYNPS9By8D3vUC2A+QZbNVfNkDP9Ar3+w2TzXzsp4R1kdx6wRLv2sQ8grvhY8RUrF+zcLuEH"
    b"brdVa/0JfMF11wFHk6MW9D/N9i2nYsqYG/Qp6m/UVvo5I+HkzrPmu31tPecG6xxb0H/pGPwGShBtlAj0XVNr32WIJX8ekg1NsR1xerAqD4u63fcq"
    b"cHm+l01cxkTSG/jrrkrHfLyPXSLM4zn8i7hE2s9MpeOlkXKw+uIM0XFZsXgNrrA95VfR50U9XAznS30jSfAgO2DmiI7JN6s65KnCSlu4dSvYkXzb"
    b"Fetu52b8jKrj7c41jnv2FO4ecOUt3Eo/Ec1D+bzI1WVrsBkct1A3ncbqmIWA8xR709BKPVkF8K1QjIYLGHC50XnSWg7RntG423mQokSLZGKfBoi7"
    b"yEyKFmYGs0RQC0dxMH8b/cxvcvk5Uqhycau0SmyU9CscCg9psrgS/YGOUmOYUODSoH2TaxfezkyGEd1RWGVY4qAu4C6+2jnP9SXfS+skt2SnJQV0"
    b"qLDQmWOuNYwaOmBpsX7v+t6VJUwAr/o6/x2/npvENwjfYT11lqoSz2eP43LHAku98aw515xn2+yIBr8x4FrO/czbHOvte13J/DT8b/CT+6RLFN6S"
    b"fdIFgMF3JHNF3wuRfLHwoWiGYo/isuwGMggLhUfUP9E0ANhI+jP5VcUTWaC0jDGi33GKUMCPxRyVRTeKYphm8WfyCQqZ+HN0jd+DX+c7nWTXkRv4"
    b"BPUO04/UKFQQ4VLqGFXiKnak2S5YCizbjS3OycD5f4sGhA7HFWuLdaL9nDXEdgrPcr8xPufssGQYyOlGGYYCS4ZQKO1Whqkq2M8Ar4eHIkxG5y4+"
    b"mz4or3G/TcvyDhbrURrYdx9zhIl1nmEny28owxU6Sbx0GmhGF/9f9DHai6676nEG+JNM5ToFZDaUi85AI9lZ6C3hsXCQ/hr3UyuFX+3h1pvmaNc1"
    b"9Jk4VqyDyKGFaac2UtXObZYI00+2vS45xDIFjkwX71iDfsQ/8eUOkQs7DwuxuIczOGjeIuwXVNx06wXLNssByxrHDrCBbWCBVnieVeeon8h8Rcch"
    b"jimRqnE9l2S+CfbyZ8cm1xInzcfITmqK/RrVn8mLxTtZneQG+yf7DH3Hy/j51H38Shgr5IEHCBV0kgHpdslHLOBdNEw0mQrldju1Tl54G0/Ey4VA"
    b"ejLEQxvwaGEvaGiZ8228CP+O/cB3/cCtc25w5Nmm2CJMEM+5/ktfkEtl2RARtFOLHRJz+OBEA7ESyY4BlxEdEZbgcmSlDlIb0RHqK6m3Z7aXznOt"
    b"eC6lxYP2x+YecnG+kHttlKxT1HgtUncrr6Lrwja+gGKZrfROegwznyb7yZUJGcIB4Sv8GI9Ev+BUJozOEaWILrGHRD8isHT2QfsW0KynENl8LWjY"
    b"FiYVHSWxovWovYNvYJvF+VAykl6EXrp22LZDvvCJ3e6sQrPoHKoZ3+Wf8l18iKsNok4lfsQE0hKcwzldO9EefNt5zbLDVoHPUzshRpwtZsEyz2WO"
    b"4xTRMuls+XaJVfSm+CtpqoShuyA2m+L6FWzZSlsQ58E+h6ixQF7rkaSGyIJxuuKEFNTJ7eDjXYX8WpxGlaBSahXbK/ZlClELpWBmsVexyn7SqrIH"
    b"cZtcea4N/G4UxSxFPaiLH47m8Q08BRaxju8QdlKn0X3+mqMOrEucs0x4KezlOaEfNVICknCAPECYL1VNSbguF1n/fpJRiT5AbWBRHguJzHZmrbhU"
    b"9JmYE2VLz7BnUC4uEfzRBvqZyEN6gw2mu+keajbV5TLZOp0vsAfEwMXiFqaB/lzUz3wiJDu+58uoMolKpKfkQoxwBqmFUIixp7jWOLJdGtdKTKEw"
    b"ejszQO9D6/FWQM9S130+k76F8umvkI3ejGKEVGc1+JIj4K/IPvnfu46Ji8XfSCLpt4Q8/kdscsU5Y4QWqlmsg14UTDTKhXGkQ96Zjqayc2WXZSMk"
    b"VeI/QcaZNAc93+V/hVzPn/4YtCyNnYgK8I/IA6LOw+I8Kgv1UMSv/o0x4q38/+BVkOnswO9Rf9AD7DKWo+Kc6dY6y2NzuvWkM5pfwiSLrSIXe4qy"
    b"8UZurFDmvOhKxjdoGa1jpuOHXBInc2QC8qNtJvB2r+O9uIcayVIiM/sfpgCtE9ZSE9AiKhw4PEyUg9ZDhEnZt7pE/Nv4FD1fOlnuIZ1Nr8R5rhCX"
    b"ivvRGcmPQKfY98Tekh6RmX4HdGCyeC3dwR/j89BmOpP+UuCE1ZRRkipJZ6Io8tY6FyLnJscJ/BZ+App5kQ/hi5x3wZs8FTYyZ0UHxbdEYWC7x1FG"
    b"brOjy1boOsz3cG0CDdmJHv0M9qTLtdI1muMFNYqhcoWzuArauYv2UL/j68Ia4SfBSiH0HbT+q/C1EM3nu9Y5B+0HHBwqZA+Lh+gSepEIS2ZJ9RTm"
    b"bnJXqTOsgzlBf0y9R0eKV7H/oUIFjUsFMf14RxL3lHcKkdR2xltyh8HoPD5E1bC+os20hsrDKuY4IKkKPFQAX8p1QKa+nLNADbnwu/AARaMv+SvO"
    b"D5wpkPPls/tFCaJUiVOaJe7BFxw/2Sba6xxfcPeEf6F+yJmMTAQ9WjjnXG4/al/oPMuV89+hMiZU9J44RvQ7quQrIAryptKZeLaa2cp20ztZf/G/"
    b"6PG4zrHG8coh4ovx5/hf6DnUyIQcbA+OxDNQKC5BMcw+NkVURx9AAbiDnwn5nVGYhhYAr1iqEQfgLwUDHw4YNjolQiW+jzhs4FVYQb1DDSAWvyV0"
    b"ckv5Z3g2qkP3KA86hvqNOiv8jyDjrws70XPcjkdQt9H/g3ZABuAb/46S8XxKDHFgId3A+3DXHBvBkmUIMlxG9dJR4H8+FR1hXgoz0E7qcxEDVr2G"
    b"5tBHyC40gKbc474XOvDvQinKoxJg5FeZhfhHIRLfwG9QyXwZWBKt8HdswRv4HG4x/zkejTB6DxD9iMmim+l99N+oFNDfma4BfhL/GH5vhFFN5KYL"
    b"fqiImowW0FV0qUgqqqCXC4WuXI4GS3mFqxa0VDYbKy5iWtAzKpYW8EI8in8Lv8MUslV0Jd7FfwHWcxN/V/BG82kPiqOWooVoHk7js12pwmS6DPQj"
    b"H/DwEfsRWwB5gkXw4zcJT/GveB2uFOKxja/mBrlXjjcdBshVUoQ4NJ/qoT5Fe3E+9kGfYxbLhVF4HMpBv1E5KJ5aQv1CLwMrqQWv+U+qiv6Ibqcq"
    b"6Ah6HzUcYp5w53jHB84D/CqqgNaLvpGskDwTFTG/oQ9AMyhcThcxgewsdiTbQb9Jj6N+F5R8rlCIvam1UL+dukVFIxt/nf+Eq+cozsjlw/cU4TYO"
    b"p/5NNUCs6kE/wzHCDbyd2k7tol4DfzwebEcmnwH5YRnouAZloLU4FIfw+7mtwLsv+TzBm3pAU2BniphpTCNlEO7zO/hR2IxfR6cpKzpDeSGTUCbc"
    b"wj+hrygZLWWeM1LmfSqCOoN2CMWCgP+gM9lQURnEFX/Q80F+aRAj1kImwvNfITFwdxY7A+KNSiHPFeD6grvAz0N3kB70IJBeiuTCdbAb30IW5CMg"
    b"ZETZ1E1Ug/+OMN4mrBfeElahqeg9Ko3CgPUI6hrS4r1QOppfzLcJb6N/ovVoBHUIvNV7dDIVgWTUeZDuVcqA36c20BTTQo2hluIm0I8MLoIPB3/N"
    b"QQ/3cAVqAY39ECcKFP4c1dFXYUyHwKPOQ4tRI/4O7vqi79EotAydwSfwGfwD3itMFPL5GOEYPwX63iTMQvsAQ5/hn4R6YRwlptpxBvDCC31EFVEj"
    b"0BJhN3BMgsejg2gyeoofAXKrwToocTZoXR1gORk4ewtl03l0GRqNX/I+Qhpeg3ZARvoBuojep4KpRXiAH+CX8qMFpzAJRwLdzXQCaMlN9Ctaib6D"
    b"GLQcT0O12Iq7hCIhFqmoMjQdrxOW406ch+8K7wrrcQS1F+3G/8NH8wVgffYLn+CrVDFtpreCnv2G6yAaVgk3cTZEjRuZOrqVtlLLqDrhCy6Uexfk"
    b"8btwCX8I/v400uOF6L+4B+cAd8qBY8FUBD2SvkrtRNX4LmSqwfgabgE51aDZFAdSmIKqhS8FG58v3BfGoZ9B2mfoQ9R/IO7+SagDC3aRPyCEA3c8"
    b"KEyNg5aew3jOYR5PRVmAzddxCfZCvpQaFUI2ADmHUIRXQrQbTiVSWZQDcvNNQqiwg1/DhwqbBAlQyFJhaCm6Dp6imM/jdwn78Wk0jNJR/nQos4D+"
    b"jUpCR8GWcmgu5U89QGnoR1SINXg1SCwA/x1n4yP4LcB6D5UDUnmOSGyVRbWjfyAdvoV34iHgwhWUh2LRI5DPfFSBj5M66AGag+LxB/gUngA24HcB"
    b"MnahRVgJrRYKr+Gf8Sig7BnQ4U21oPtoOVqEXodRDgoPhcMQnb8lvOSThG1ChVAtjMW/4Qyg4F/0Knoz7YD4NJnypd5ASswJWzENtT9Gw1AqkqLh"
    b"iEXPMI3V+ByeA9hPpt6nHoH1HYU8UDY+CUhBaBzEWg6Kpf6FfNFmPBp8xvd8IsTyu8HuHgXpDKBMVISjcTj2wz3gaUNxI/4vvoyvABes6Cb6CrKw"
    b"scIHwmq8GJB0CvpJpx6BNVmJvnX3+xFKpJ4CriPRe8gKunGNjEX4J96ChuAv08Dv9IIXMeJciN1P42/Aw8yHsc9AYTCKKrQW7QDEynAASKEO5aJC"
    b"sKb+YHX9qVj0Npbg7cIcIUn4TrgsbMR6/De0FVHIhFk0D0aZjFpxBApBn4H2zUHH8Vycgn/CvdiBY9F49APYgxXoG2wHS7oa78MPwbtsRaWoF/2E"
    b"VqGZwA0XoNWKl4KuqKh+sDZS6gskRn/DIfg+no7WAH9FyBtloyVoJCoBfv0bFwM/W3EIGgOcf4qP4uV4B/4e38ZyGFEpug525AQaDVpwCX+Jv8Lb"
    b"8Gc4B7+L5+H3IW5JwgahBKxAAt4DXGzDEEugu0DNVaClH1r5F7TfC5Tnot9RMdoPCFsJGGvBhWBxisD+jkRz0QigZAxKQe+jt6DWR+g3VI1uQ421"
    b"aD6gCSQDnPgH2Kn34f+zoHQ3Pog34l9wPW7CpdBKE2hSApQcDvIwgLfCuAJ/C9zZArguwFehZCHI+BB8duLtIMsnWAZyHQd9OoGCTlwHGnAaZP4n"
    b"rsGDQG0PYEUHiPRBSehtsICJQFUCmg49D+KxQIsRMVQR+hcg7A2wUB9jLSBmHWBLBxRJoJY/0qCLML6T2I5noZPoW3QY6tcB/vKAu4TyW/g9VIBu"
    b"gGV/HcqKUAzwdw14gbeAqpnwvzDUAdSUQbTohHZP4y9AzhRIrhek8hwPg57fBmwmoDiQ0Ar0LnxigH8paDZwKwX+ugDwcxWfBVyeAukeAX6dA1q0"
    b"KAKNhVFMROvQJ+DJt4C+fgjygLgZTQOOYBj/H4CSx5B3XgW+XsO1gOsBjKHHOEDMIpBcCGKgBU9UD63vAztpBYkHQoT1DOr9CSP8Gfh7FfhgBrw+"
    b"hd43AFZy4fdvcDViKfKD0t4wYhkyYxf2BOl/jFaDbDOAE1OAc89BooTy70GCx2Dku/EKQNpioN+MISZBRFeOAu+XAZ/bcTX0a8Q2zCAH9H8JrnJ8"
    b"B+62A8XToc31KAtwngHUy9AAfgAj+h04WYVbcR9IqwtK3wWqHwFP+6GNUBhfJNIiGnSxG1BxAeSkgww8EgUBQsNQPJoA8nYCR8hlBlvuDX/TIDnq"
    b"wy+hpX+CZhyEb6PBw34IvU5DAQihLqDsJmCuC/gfBeXHQmsecJ8HrLYATbeAiodA9VWIH2/Dtz/weeD9Fei/A/SpCWjVg+xlwDM/oGIE0CeG0Zrg"
    b"/nXQrt14P/5/bkobgZ9+bk0KRAokgRp+0FMIRPcT3eidBsiajibBKCYD0ghW4lAwlLTAWExgAQJAf8bB36eBHCJgnByM0ILFIGsttBoJtVMA72lu"
    b"hE1EROoyt/5wWAU1g0EeFqDpIfC4FKh55rZYKvQatDUaWkBAsxMsCqEoFO6Gwz1vwJITpKeHD4cVYP3HAI5HwX05tDYcyoRA+XC4lwiSCYa7AmCR"
    b"gvHLkRf0PxaonQGjeQ3a8oRaRPP8oZVAkAkGib7AlYDlatwM0rZATReg1Q5j7QG+t4CEbYBHLZQl0iBUvIK/6OCjB0wRK9AGuHgEMrmDG+COCuiO"
    b"BAs8BpAwDPoSAe0WuC8Aj5TQhhQuT+D5MOBWOJRLBG2eB/YqBur5uCWCAFkyGNN44P9k4OAYkGYA1JFCbW8Y72vAqTEwTm+gXg+XAbyyDbiGwB/S"
    b"YNdtgDgE/Urc/yf/BBiPHixYJyC+DbjfBiMdglHagDKDe0Sv4LcLE31TQC0X0DsIJUzujwVqc3BR0KYcWmXAC0E6CpLXQ3tNcL0ELvUCJ/uhtAtK"
    b"CtCyDWohKO0JvB4JVxD89gQOMG5EDwIHdVC7GXhXA7xvdHO0D+gYdP/sAVrb4O9E+wiHddCXHWTjcPOSUGVz/+6Hv3dBe4Q6DCgjdYlcDG7OGN20"
    b"OOE3GSEZswHqCZhwmHGPQMBkLGK3VFRAHfF6HJQ3u2sboX0i4QG39fhLjgagg/BaDGNTAr6Ubnz3A60v4dMOvfRDKStQaoWyfVCboKUf+v6Ln3+1"
    b"a3VbPgT89AQdCgA0jHD7txEg30DAgRfc9QKKpECn1M13FVxqN27+rwy5AgCZAYCFUNCf1wAz/m6KlFDWGxDr60a6P5QZBpc/lNe48e8DP1XuUp4g"
    b"bw/4JofxEI5Q8FMEFwsfMfwkmJK5aVTBbxaQRPSTB74iKCmBen/xDMMdInkMHOWAQ2R8xv+9HHCHhwvD5y/e/9Uy75aNGTjrgm9/SYTglXFrrgQu"
    b"KXxE7tZd0KYFWiUlXf/bGkLYjXOxG5H/R7vYjXyJG2cOaN0KXLe7+6WAekK/HVpwulv8C6UmtzfXAcqaQYYEcYNwz+GuQ/rg3SgRAW3YTbH1f3Fg"
    b"cMuU6N9fqPhrlA64SA3erV2kB4IEJ9BLw6gVbjkSjivcPCDIU7r5L4U7ROJyuGRwKd0yl7t5IHVz/q/xMvATuylj3fz/v5Jqd7tyaEXh1nsacW47"
    b"gNzayrjlqHJfxMaQfmk31whdf0mEyFzqRqQGKCGWkuirp/ub0s1XUuIvXjPu7wgshcPNUc4tib+QR2gg8qPQ/wdo0Kxc"
)

# Mandarin recordings: digits 0–9, 十百千, numbered suffix, generic phrase, full room 8 phrase.
VOICE_LENGTHS = (4613, 3706, 4022, 5446, 5030, 4492, 3784, 4885, 4234, 4315, 5459, 4113, 5435, 25292, 21897, 27640)
VOICE_PCM = (
    b"eNrsvXeXXNlxJ/gFdGbP2dk9+8fMrNZoOKIociTRNdkku5um0Q2g4YEqoLxN783z3pt86X1llveFQsF7dANotO9mk2xaSZQ0ErUzs7tn9+joA2zc"
    b"97IKhTZUS6Lmjz18pwBkJfLFuzdu3Ij4xY2I5Pl/uUvo/en9Juz7L879i9t9zbkXetl779dRlWRJlCRJliVZkUX4F34XJVEQRBE9A/5w/C5JjmUf"
    b"/+k9xX2Q+xiB40SRZUXZLOQ0q1goVCrFSrXglCsFx7FN09RUVRE5+BzD0CRJERhB4RiGkySBkTRFUjTNchSN6MCDFYXhdYlRDI7XeGlxp2q1F5Yu"
    b"7nRaGxcW55bmms1W0anmRUEVaBZP4FQkiKX8ibQvSKYn43QiipEZnM2mRZ1NMbbBMYquaTInl/SsUNAZTtC3X5thuvdfvnd3vnPn3Ztra53W/MKM"
    b"QWREKR32DQwmQif7J4fPBaJj44lUnJDotFwx+VzDULst1phz6HydIfNqkjdTUZZLJpiknyhsXGxKrXd/+eb5hWt/+XevNebuPri8oOB6gZ6YGDx2"
    b"ZuDY9w5+99vnxo69OBBMUcmI1JlxSrMbW2tLS+d3FprzqzUjn1dFOpLko0P+yHgg0ddHCMWNQnj+V6+v3bp66+/+fnH+F2+df+UyqZ23Y9j4i9Pp"
    b"g198/vgLhw499+xx/+RLp1gxTBRUdWXemLm2WL+wUZ/dnreK9aohcRjJsZPn0lRoZHw8plerkjD/+pury9ce/fIX1+bu/ez2ynK7UGqJ/kl/eLLv"
    b"+W8fPXn029944ezgsb7h8aRA+KTZmlWa6yxdWip2b52vlBuddlmCFbJjI0k+NhwLnvMRuNagya1XV1oXbz1898H2tbcfbq9urtZKNS0Zz4YHB/qP"
    b"Hj175OnDw2eeP+6bmAjFk1xOlMqdVm1hvrOyMV+fX2rW6nnNsRiKwjLpSCASCgYm/Hi1msFnX77cqa+//9Pr7fPvv3exPrO13RVxzuIn+scCI6eP"
    b"Hjo+MHj0YP+Ub3IymGFkiVOqs/Vyubu1XK/NL3bbJSM/kycIRSEy0VAKi0+M+zAQe0bvXliuLFx/5eblizv3Hl6eW7iwUi/pvKrHB/2pqdOn+s8N"
    b"nDp+ZnhyYNiXTIUIWRaMcrlWaix2a63ldq1TK1TrGmvZTIZkMtF4Mu6PRANRrFCkuO6N1fby+TuP7qysP3zj0kx3c6NpSZwhBUaD4ZH+s6dP9g/2"
    b"Hz81HpocCaVIjqHkeiNnNVZm683uXHemUmmU86aiaEIap5PxVCIYSsZCwRhdb6boiw9XCsv33r6/uX77rTurnbXtTslQBYYMjU9MDA+eOnhmpO/o"
    b"yYGxgG9iGlM5jC51y0Zhab1Z6S7Oz1XzM11LLTksq/KZJElGIql4KJmeDpJYorQkUBuPtuprd157cGnr8quvrlSXLnd5Lc/H4/Gp0bMDwyePnug/"
    b"0zdwajgam5jmVIbWK+VSvdVpdRa6nXqt3SlLernAJkiZikUjESw1PpagYqMRCo+yCx0udwsGvX3nnbevLV9798FsaXM7L5pyKhGfGh7s7zt15MjJ"
    b"4yfPneoLBoaDHIuxVqlQbM605pdarbWFUm2upukgHRhJ4PFAMJbwwRaJ+cJpLJ3hBA4UT/3CxXL7tQ9ubt565dGjG6uLO5s10xDSybTv5PHhoSOH"
    b"Xnqpb+zcS+OZWIwQJKtSrTdmF5eXurOzc/OVfD6X08gMTcKwA75gYDoU9MfSqRSGizonmIW8Y9uV9vWHrfy9n76yubp18+ZWU3NmrWgMnzgVCh9+"
    b"5uTU6PEXB8OhWCRElXK81Z5tNBdXO5XZ9XbOzlccLplVWd94Iusf98dD00A7SbCYWFBIu5W37Fy5XpS1XK64cqmurb12fXZudmV7saIrlp2NEP7T"
    b"vuzoC/2BqbGxqVA8K3C4Ws4V2rV8fWG+aha7VUU2JZqjM6lYLJ2N+ENpLhNIiwIr8KKdV6VCRVedgi6ppkIxuZXNujNz9eH1dnXz4lKjoAkii8cn"
    b"zg0H/MNHj0xj4YFJimc4RTcLtXqtBBLfrcpioSSQFIul8XQskkglYfhpUuKzlJXjpIKtmnnTsGTFUESJyUoK1bozJ3QfvXzpwkJ3c7NtyzwRCaUD"
    b"R14cjY4cO+2LBeMESSvA0kapUJ+fLVmlVh50NEuwLB6LpjLJeCyWwbNgGcAaSJYlCoWSJpmWpquSyPMinyU4af7OdrH18sNrVy40c/WKyUWHTk3H"
    b"xw+9MOgfGwpnQiEm5wBfKu2ZilXq1A274YDAOkwiRbDZaCxLxGNZlkpkBIPHeLBPmqI6lqRYpsBKmkIRPE9zs3e2WrOXrl+5ujGTt1RexEaPDQTH"
    b"+vrHRgYDGTKVAl1hFIpGvlZ2qlXNKOY0WZE4sGM0DJ7AMCxLUATOsCyYPVnnOd0QBE2RVYkHLcVJMkmoSzd2lle2z1+6fn7eEShOSE+dPD02OjAY"
    b"nBjypzma5mRbN51CwXacvKPphqkJMthlBswwSdAUDYwkGYIGs0wDYwQgKvKSjH4ESWI5kVNmL+9s76zPL22szDZsDkuAiPrHR0fGfeFEhsxgYOUV"
    b"SxVVWZRBjyiKICqaCp6AKoqyLLI8w3A0RTEMSdI8S7OuPyCJ8HhwAxiOZxmxvra6fmFjfn5ptjtT1hkiFQuHY/6p6XAkBkuI7hVESYCVZFhBhGEB"
    b"XVk3VcXQZBU8D5GhBY7mGQoYRwGj4IcV4Q2BZQQeTaq8tLy8sTbb6bRajZIlUalELBaNRiPxWBIcCJplaBgLC34FQwEf0LwlXdctyzQNVdFlURR5"
    b"9Bn4AA0fc70XNHaYAbzHSPnOwtLqytxMs1arVhyNBREHhZfMpJNZHCcZ+AzcTYGjguPoaRw4SIqma4ZlGLqqyBJ4S0CPhzH0vCoOcYVhwaNhKVrI"
    b"NbsLy8tzrWqpXCo4hkBmk7F4IpnJZoE8ToHrg6jjGI5lcYpmeOC/rOi6Ztq6qsMiSAJaVtcd43gJuYHAexqRh/kIZr0zv7TUbdZKxVKpYMoMAaNP"
    b"o3HCh0AOKZZjwNtKJ1PpDAH+lQj7CQTQMMEjUmAvAeGetwdrBEYR8YqDYXPATYa36u3Z1bXZVrPk5AuWLjNYKhZNZjGKFxH/aApYQ5FYOgXzwQig"
    b"BbRlTdPQdlJho3IscjIFQZZYGDonCfA7SYIogQ8o5GrN7srqXLNRKRTylqEwWCYeSWEEg+aLeM7AOMhMMhWPpTGMhkGCkwos0W1dUSUklkxv0BJ6"
    b"LLiXIDUMjaMNYVTrzfnFdq1WBM1ugXIkMvF4CqMYHkSX40EakFATmVQymcrC7kFkwPkFyVdBw4gsA2MXQTY12BUKIg9CBMJPg0LSipXaTAvcW9Ny"
    b"LNOQWAZLZnCcRoINdwHH3fXMAsszWZyBp0mS62krICsScBd8apiIAqIDo0ZvwprARmc4rVCqtBrFYh42vKGbMjjEaZwiWVggYB4INzAcBp1Nw4WD"
    b"Nva8cyAvgGsC0sHyaAEQYVVBT0Ojhnc5QXOK5Xq16NiGZpiw6wSOwpEwCKIM3ODc5QDCWDadQTqXYdHKoZ0koL3Du6+AoOLShBfwA/8FHNJz+UKl"
    b"7ORyug6bzZDB5IAIIzmAZ/DoNeIFgWeBLkYggXWX1dspnPuv6GKP3oU4hNCHnnPy5ZKTs2C4BsgdyA9iJIwG6HLAY6SOgBNwYQRBAWuANPAHPgX6"
    b"CqkmYBmiKyEGA0fQEyTJcBBZsOUmLJxlwpu8OwT4LJBlKQoNlsCxdBoGjBMkPAP2PQ1rwyBVAU8WkFL0aMKlAWHVyDmFchlE2LZyIGomMlGii6Vk"
    b"tL/QhCmCJIBiBnEBx5EewQlEHXQKegSNeO0x2+WCJOuW7cB2LhScXD6fd3K2ZYDqB+VvGrqmulyCVWGQUkKE4C/cvZDFQTzBXPpA2WW2iwcFGdbe"
    b"ztm7F3AAlCRQBA6DLoDZ9CQRATyYLe1dFOKAe6FXlEvSu1geJolY63JCQyRAQNxXLjVXXNzlRFcPRvZ07i51mt4jhyhySNK9y5MH75VLSd59R+xR"
    b"9Ijy3B5Zlt2lzu5dPRn2LnRv78Xu5b0nPEFxP9GPXu5KffgSn7z2/9c+oP5J1z5sv3uD8MnXEwj+kwnufvBjCQi88OFYAPcEwY9ECj7leD40rl8X"
    b"e/hUdFxKnzZG8mvp/JOiLr8RckhNC3tLLDwRwfm09L370XB6Pzwv/HOn5oZ5entB9jaDJ7u7fP+I6O8tKfqMiPySxzsAqS3Y9j2dgi6kX0ANuErF"
    b"tYlIS2Hogn+Q+kPaCdkWdxRuDErxdDbYLcASpmaBBixXy5VWq15rtaqVaimfs8HKyBy4S2DQwZMNR0KBUCwWiqbBXQM9y4m8CJ68Cf5fTjfyhmLn"
    b"FNE2WcHQ82Xd6c7WG8uznY3V7uz6Smem26rWCjBiBdxoPJ2IhsORsD8QjEQBbAMIyZJZgAEUh/ximJAlmyVLMfK6mjN4xTGrDaOwupZv7MzXVi62"
    b"K5vbtcLSnJOvOophCTgjkckoRkYDcTwyncYDAQYPpHg8zfNZ0WIp0+H5osUbJYOzKzKXK3B8fbkszl5erCxcnZ+5dGGmuXO+VF3oOvmiaYqKgmdo"
    b"JTpJ034flRhJ074JjPZHwINJIV2f5kQCEzWS1SVe0WRNES1bMC5s0/Yb93Ktty8XLr+5rF942DRbK03NdPIcacvBWI4/51eIET8WD0zHM1PjGXpq"
    b"BKODfhyLEWQCF0lMFjNqlUxUZ7DMTINfuWNarz1qzL++M/PK3Xr7ylatXi03qwJdddK0zoRZLTBOy9P9aWJyJBwbGY/FxgeSpH84rCTGsjIRZlSG"
    b"EG2JVfJ5Ucy3SvOXmq2br2/N3bu9c+vKyuLlnUppFtCwAXqepzMYRSWnEmR00h/zTYSnh0ajoQEgOz0Nvj9GRNKSiFO6LBiOJFQbIt1tazt3HeeH"
    b"P8l3//yV5ss/nKm/dt3Ob9bUqoypdjLAA/uzE5NU9Nx0bGoyODgS952biI1PZsJDES01RObwlKyIgP9M2Zkz2cJSXn10i5n9T28oF//mRufRe/ML"
    b"93eqjU69ocXVemqAMYaH2WT/KO0/FfRP+icGx1PjfeHY+EQq6M9G0lw2IpdSRMWh823KWikylSW5/MGl+Pm/vyk9+NvzSx+80557+2XTWN9S404x"
    b"Hhbos6Mcdup0MjXcPx7wjQwFJ/unscnDId1/PGGkJgmDwiULZKVUtuQWQMXKWlm/857t/Nl/Ks/8X++2bv/ycvXWzaWWVVwtDWTWUt8jysefN/Bv"
    b"9inTz0+ExyZGBvzJ0wOC71DCGnnJMAf8jurnKozgOIZdses1vdxduny9s/zD9zcuf/DGlVffubR27c6C1Vio4KSKJ6IBX2ByMDD10iAx9syoNPDd"
    b"aLbvHBY7F86mktEkn4tHZ6pxYTOXXlwSzfNNYnE5d+u9ivmnf91a/YuHy+/+tNt+60ah3tULjdiwbPafTkyfHQ+8dDwzdng4MDiYmjgWpoND0Wyc"
    b"zgR4K52s2WF91U6U1kytXivVampt+9LF9sqjt69vvvrg/qu3Lm9cubxc1Lsddgq3IwPj0enTI2OjfceDoWNHU9iRATIyFiGCITGd4FlMKNB4uSpI"
    b"1XrOqrZsY67NaFfe6KqXfvRg8eI79y/ff+Pi/IVX1mVtbTbmV4yxvkz4+Ono5MFTY6GxY6dCbP8JDJ+eEPFxWuQwXFZLPFZu55k8bPVio2y1Ko7V"
    b"eHhTy/3kz0qzP3k0f/cnS7V7D6vSQlcHvJkI+2PTB4ew4W/2YwMvTUyNTMamR0G1kJkwUeTCRKmMM1bB1my9UHYcs1AsFSR77saW1Hn3zZm5d++d"
    b"v/v6TvvGK8umszFDJRXNF0hPnJlI9B8cnp7oOzUenj4bzYwGJWY4UeYijCUKhiDkijLrFMG/tXKlHGNWmyvrhcqjR3NLr9y78urtlcv3d2bmFyqN"
    b"Kp2W9cBAKDF1ZnB0cHBg9OzAVGBqKIglp+MiFSd1AN+GyfGmo4i6paumKsNe43LlxfVi7uKb263zrz68vnP11pXt8xv16nKTz6pmciKQnB6cGDvd"
    b"7588fjoQGR+cymanIwIV40yGUGzwDLWSKeUrCl+rCErR5p16Z7lZWn11u3714aXz9+8ubLxyqVZfmzU1QwBPPDQ56Z/s7xueGDg9NDExPuULJ+Jp"
    b"UHiCJnJmyRCdek7JVywT7AJMWJXF3NI8b1y52axcvrl96erO+UtXzy915pbaJq9bdCwQjfmGz40MD4wMnDwb9p8diaeiqUyKtwVMr9uyUykAzjWK"
    b"JV3ULF0kKNmqFUV9dada2rq2ef7qxe2L1y8vdLe2q1qlKpFMJhBLjJ4Z9g0ePzM62j84NTkZBHBPguUEPaI51aJVqJcLxXLeKdu65Wh8bmFR09au"
    b"LjVWL168eOXC6vkbF9uNlaWSYQCyT437Er4zZ0YGTvef7esfmRgf90cAbBO0YmqKXSkXc6VW1S6AzNl5AIiarNrVVtFurW90ZzcuXr5wfmP74vr8"
    b"3FyzmLd4ksiEpibHR86eAWKnz507NzY16YulUgQHtjBnWqVaKV+rF4q1km6XDVHVOUYWjYot5Rdm653F5fUL55eWty8utmc67bIGsBkL+4KBsYGz"
    b"5wYGzvadGx6fmpwKZ/AMwSu6YRiFGsCVUrVasJxiztBV5LVbJVsrddvV9sLi8trK0tra4txcp1YpmeAv4JFgJDA2ODA0dK6vf3hkZHzSF0nB6ADg"
    b"yXbedsqlQqlWdorFAgI/hqZqwEKz3G7UZzqzSyuLcwvLC512s1oqGgDdiBg6LBgZPDc02N8/MDI8OukLRFKAZXkAJCZQKRZhbCXYXeBA2KYG7zmW"
    b"VayBS9HozHY6szCwdrsJq28pIkdkktHA9NT48Mjw4CAa29R0IJJIZUiAPIpu2o5TgHEVigXHRajgGJhmDlyVYqVeb7RaM52ZVrPZqAHeNjWRIbBM"
    b"PBgITE+MjY6OjY+NwdCCQC0LOFtQNA2gXg5dTg+RAYA0coV8vlip1RvNVntmBgbW8NC7IjAklo6HQwEfiNrExOTUtC8QjsaTGRTw4REcU3WE5uBy"
    b"EZOKXKEcjLdcqwOt7uxst9sFttUrpYKlyQJLYql4NBz0+XzTcPkDIZcahsJePAoPIK/MPRSEJUMOIlprK1colSu1RrPZggsmWi0X8zYKK7AUTDaJ"
    b"onMRuKKxWDyZSmeBGoU8vT1vGHmRyIFE0A5AKWBdWJhSuVypVMqlYhEFbIAaCgLRJKDxbCadTmfSPfTsYtA9kLf7woU8MFxYbh1RBJ46LlttFAXU"
    b"drEtgrWPEa0LkHcBKMvsEfUGKPRQvOIhXPdSeoGEnpv8yShxjwzfA/biY1TrAc9dmPgPYMN9QErYR0j6OCKfikoPJ4nix2LWT4NVPwHFPQF7Pw4N"
    b"8tynA3C7JP5Z4MuDuQLP/3OB0m+vf8FrT7KfFJWeKEgITSo8lU3EUzinWg46g6EILwrPo9AhqE9N5kgskyFoQYZfFBRxY73dzHKAIuENXi002s2S"
    b"kgaH6ayfdjrLyzMOn42FY2kSBYgAMIJOtzUuG49EU6Ro5PI5TeIZUBRenIqTkFYFbOAAArXY+MTZM8Mxqbqwuty2qKjfF05RghsL1NCJgEil49EE"
    b"xml2Hui440UxUYRz0QglQdCqc0tzFT545vlvHx7j2js3rq1X2eDI8Hgow8qgYJExsVUWi0xPRzDBLtereY3FUGyWYGETIRtk6jLLaM21Cxt1ZuKF"
    b"L/3Rs6Paxv03H14oZUZOnBgMZMHEO3nQqkVbzIYmxyajTK7RaddsmHYUcDKLDklkZHt0DsOUzuXbV+bEkW/83u/+8Vn9yvs///71WrLvxcN90xle"
    b"B+VcqjYaBTE5NXh2NCZVZpdmKwoej0Rg1t65gWrasDBYLC4v33/v0YZw6vP/+r/7zCnn5T//m5/drsZOPf/CqYkELZuFamt2YbbMh86dODkc19qr"
    b"q508nw6HEwQvSzxNs5JmObbKpKIJZeXRB29fkE5+9l/9zu+dMO/+8j//4k491ffCgeMjkSynl9oLqytdBxs7dvDEFNfcvLTVliKjQxMx1iqVbJkh"
    b"KU5WFYHOplJ06dK7P3/nPH/kM7/zO//+uHbjF3/z83szxNBLh44PTicopdBe3libc/DRY4dOTtGV5c3VppqcmgikOCOfN0QU7pcVmafwLMaojQuv"
    b"vvtwlT/zxX/3bz5/lFp946c/ur+shc4cfun0aJhQy7Mr60stE5vqO3HWTzmdpcWmScWCwViGFtBxEYqKSizg9TTBKnZz6+5rL6+po9/69//zZw8k"
    b"Og9+/NM3zucip184cGw4ypi12eWl2ZpBBof6BnyY0ZhfaOf5ZMAPk1dNU3MPEURJ5GgSDbC0cuv1B9vW5LP/4Xf/4EC8/fIHHzzatGP9hw6dGI1S"
    b"enlmcWm+blKhkf5zU1lEa8alFQZalmUoPAPCic4tYAEEWS8tXr1/d92Y/O7nP/PHB+ONW+99/8Gmkxo6fuTUSJiQnMbs4lzL4eMTAwOTKbk8020W"
    b"JCwajmXZ3d2HDDxDkRQrKppZnLt49+aKPnXgT/7wK4fjtetvvXV3LY9PnT3dPxpIUnK+tbA8V9PxwNDZkRBt19uNks7h6QxOc2gbwwaHbSVxFA6C"
    b"LyHza7XO37m1ZgC9z3/1aKp1++03rs/q6enhwRF0Ls4YtYX15bZNBQf7BgOkUW7UCrqIDspY8JsyWUrQbCdnSAyRzaJTJnT6lVu6+drdBfr0U5/9"
    b"3LeGla3Xv/9go0BFJkdHx32hOCY43Y3t1ZoQGT7TN5YQC/VG2VZdRwKd4iWyvFEo5U1EECMY2AsswwngghhlwNJrVujIt5567lSseOHBg0szSgb2"
    b"4dhUKEkKZqWzvNQ2cP/I0GgIk/PVWimnyyJHYelEIp4kRBvAWR4UQDIOWIeVwP9A5zYKR2BSfev6ViXdd+DZ5/sSxa3bN1YKVCIajccTqTRGCWat"
    b"u9DOUaGJMV+cVOxiwVLhbl1hs9Ew7FfZKdfA+wZ1iSMnClw8CfauqQnolI2wlm7ev1iKHH32GcCrxdVL5+dsjiAYMh3x+UMZ3m7OL3UcNubzhdME"
    b"iIysgeOWzxl8NhIIJSiAiBZgHiQCNDA7naXhHdvWZc49/qAZcFCdhct3t0uxE9/77snJrF6enWuX0EGtToWH+ofCrN2Y6c6UdCqVSOF4NhnPMGgJ"
    b"i7ZEpyLhOI6OtiVZz+UshSPR8RrOKobpQg1JADcbea1oQuW5ze05I9J35OhgkFCceqsJCN0wRDwEOiLO29U6KFSDp7AsDDMez7BmqVbN6wKNg6Pp"
    b"Hn8JCtga0N1EFjhF0JyAQptIvt2bvDeQKyhKZnV2viHHhkF+MR5c7Tx6kmHIZGx6MohJuYJjwwDB9wQhhsXFWB0I65IbXaVJdP7LSoZlGzKPHFEW"
    b"JcLBHBQdbhLQ+W3PuRXQQQvcJTvNubaF+cam4iQK4suqgeCDIWCRQCTDa2CkBAkWwnA1TQokXgUDKSLDo/BkNoMOVyXF9YbRmRe4/7CzRNn9HfmA"
    b"PDrORafE6OzQc8MAxVULKpmIJmHRGRgd0IIZqgKVAUTEiejsW0IHvhJHUwSBmIPuREfkqsiQBDqJdo2f6/3CM9EU3axCFwB4R2RMDx64xz9gsSWj"
    b"UCloVDKWIoApSJmoCGdpEoujrcuh02kBRBeGASOmXHwBTwHLCMABNBra8eigER4Bm0dG5/+ub++eWqH5u25CDz5wHs4BH0TSc3lLpjJpjOEFdCQL"
    b"4oQ8DAHNA97iQZeg+cMz2D0EAvej1YFnuC4/Ou9D8uECjt5BkvcQyX0HuaPeOx4wQBZU1q0caBEcLQ+PTjaRx6GBCHC9YYMkoLfQOy7r0BvARNE7"
    b"Y0TeUu8t4bE7v8fXPX9f8Ca952GBegVBE1nvBJJ1+YUASu+DXI9fkjeV3XGzXsS+Bzw4lwO7vrsLi7wM0SdOZJ44mBLRCTKaGst5z+HdVRcEfjfP"
    b"FL0l7uMWy3L7j9147xH7QMNjx3H/uc0+uCJ47O/dxu1OYndsvbsRhnnSD+U/hK6eSMj98CM+ikF6k9r95IehEfehI6ZPfdT160+sdgfVY9rHQqPf"
    b"4BHZk2d0wr803PrwA//F8Z3wG1mZ316/vf7/gto/sj147mP+g/uEXzhvR+3TgbtvCo/LGbiPbmthr8TB/UvwXgreLYL7rsA//nET8XaPyj9GXQio"
    b"GIEX0Q8HxlsQOO9zcA/QZr3/d/PuwMVByU5edQUCvK7BAGvi/u4mNj5+ioBG5tVD8B4FjtvNAOC8p6D3EF1k/8DgCGBjEVHWezr6gODehD7tjUwQ"
    b"UIIhIg1keyP24mkCtzdvzi2v2Ju36H7aI+eqTU7oUXdv8vSo+yzenS4riGjSHk/geWjiHn1EWnAZ0qOJiHG8R49zbxfc/DN3jugvVnBHC3eJPOMy"
    b"iu+Nbf8Eud6IXcPIsbucQ2OBe1A1CXqJbhHRM9DE4Td216h5FFkvM5ITPc9I4HvchjcYET4vssCr3eV2F1PwHgk/DIfyEtG0EAdcUqK35C4l92Eu"
    b"M3jeYzvcIkjIR0PZjEhKBW/k6G/emzfAQBg9g37Qo3iXab3BwgBEb9787hr0GIXYwrofFT0u7A2Yc6fiUtqVa1c2UHY3jAYeI3HuargS0aMlcD3Z"
    b"BIqs6PLUW5qeMKE7P3F07g38vtEJu6Nge0uFJu4mpbKcJytoiVzqiL8c2g6C+HiJ0HL0aPQ2MGKXu76c5LEXbkf7wV0UV2o418q7z3b5vLex3LvZ"
    b"noD3hsShPFOUjcK7/7pyIvR2sOCuHt/ziwSXTG/YaFXFHt0PD9sDKIibvVFKMFyQKMQdN7EeLcruYnpyvJt25b5AWeqPH+Ml7fSUALfrJXHuBtnb"
    b"WV6epTdMrlcIJfRUG783J08/PfZJ3bQg7rFy3L1F4PeUjesVIgWCZuvKrJvky3uChZ69q4q5/QlK7ih4T7T3du9jb8hzNb18pJ63z/W83J4K9rSE"
    b"t47uKHh+3xxdBLKrvTgPp+y6sD1vfPcNLx11txTNIyTptm2binuqAjjTLRZwEwvd2KaIoIp3gxtG2oW8CHe4SZEI3SCYJgmCUe3OtksqsERSuHRw"
    b"aiqcod3kVdGw8zlNYNy0aQ4wICtphqmiYYkA2Eksg6NgAY9SwhH0lnMzK2tzJYHAKY4nQiPnhvxZXkb5+Ga50SzpPEKRHIOnUxlKMi1TExHQViUA"
    b"nOksg7jNooiGbYpCbmZpbS5HpRJpik37R88NhWjVyhmqka82Z8oKnY0nSRLH0tEkq1jFgg5PkXSVo7LxOEaxkgT8kbWcY0qCPb+zPZ8jIuEESSeH"
    b"jx49F2atUiVv5mqzy7NFiYj6QykCi4eiadYs1yuODEBTldlMLBzJoNNTWZCBDXmNoc2V29cXzdjIZBTj8cEDL56J5GaaMy1Tqy8sLJQy01NjY0me"
    b"SqciSaPZbM/YFE7Sik7FwsEIqTuFvMoKumlbQjatrt1/cN4MDI74s2x64MB3jkac+dWVTjFXm19dcOIDfX3DMYanUzEyP7e80LbIWBwTpGw4EIwz"
    b"dr1d1ThOgoVgEr6AcesH7142J/tGApQSPfKNp19KtzcvnO/k7Mbyxpw4fuSFIyOYhoLcYn3jwlqNDUz4UwyXDfkiuD6zvFCVCYKTZB4LjATyD//q"
    b"FzfNqdN942kqcPipr50WV27cu7GQ053GTD5x+nvPHRxjqzM1Sy90luerUrj/WH+I0xSBk+3a3GJDTU6MBLIEzZIY7Vz567//+Wr60FPfODTsHz1y"
    b"cES/8OYP3rhUyvqjJB7sf+lQX8zeunV53uFFw1Rw3+mXTgeV9lK7YOm6Vczx8eG+0ThnV4u6JDoXf/5XjxrjX/uPTx/zYampaax89Z03r7TIoTPD"
    b"oVQ6PDYelzuXbm7X6Eg4jtFZ/9DgFNXc2FysiDjJijI+PTQeIu1mt2UztL765vdvVSa/9eXvDGIcFg5gxQsP7287sXN9UykSj/mmU0Z35/KShYWD"
    b"GZbKxqbGY1J5bqFm8CQlqCIemfbFWbtcK8o0Zyy+9t6NSujQtw+PJOnUxFgqf/7enc1SZmIygjOpyZHJhNzavDBvUjjBCmw6MDoSFssznaqlSKJm"
    b"yRn/+HScUpyiDRvHKi/fvrddjp853j8WSkZ9vnRu7caVhSIXj6QIPD45PJmQavOL7bzMCorMpAJjExHaqlQcTdFzBVulwlP+OCUpEjpjsasrt+9t"
    b"1bnJvv4hXyw4Mp42Z7cvbzQ1PEWymdDE8Bjwoz3XLJg6CBGHRSbHA1lYB5RdbRdKOSETi8ZTOIuiBbJVWrx5/8aiHBgeGpkO+4YHfXTjwpWNrsNT"
    b"aFYTfeemM3Kp2SiahlPOK1TSPzkdY9CxMezVYrGgkalkMusmO9KcXpi9cu/GRjE9OTHhj/gGz47EzOWLW3MlRVB1iQ6fOzMS4eyCY6Laq1oeJD4I"
    b"86dpkuLUXKmU0wUUIKTwbBY0jKRXVq5cuzBrErFQNBEZ7+8fSxmtxfm6rVuFosXGJoYnorSsoITIfLVW1Oh0MouSxbNZUtBzORPFxUD30ng6jXSG"
    b"M7u5c36xopKZTCY2NdA/HGacZqvq2E65kpex4MR0NAtTpjnFrtRKpkhiBEWhSC/OygYoMxllkQosaCXYA4LZXNrYWKgaHEw9ExwdGA7gWrGcN41c"
    b"qVoy6HgwGMMYliIo3iiU3UMbmuNgKCkYnGboqOYC1BCPQv80J+iVzuLyfD2ngCHA476xMV+K0+CZmpUvl20RT8SSOEmROM7IFjo7E10PkMqmMjgj"
    b"umnoqHBE4lHlMUwgV2t3YGYGmAUejwX9oSTJS2AbFdPJ2wqLo6oiFJ0leRR2VN0SExHNDB1MIIOHBqeIboAMdn+l2W6WHSQ/KpuJhsJJwi2hEVTT"
    b"sdEBIKohogkMZ2CVYWYi2CM3V4JAgVDX7UMFG4L7UjIL5Uq5kLMsyzZEGku5iSIwbkZQ4GYBVRWhzH+4GR1vIqOGyhGQWWO88KMXsfPOv2Ujl0fl"
    b"DoaBjno4uItElQwUMBsl7PKekXTDzizvRgjdWKjoDsULlPF8rxgcHbdaqG7AzfA1VPdgBY0fFV4IXvAYDQEFZN0jJddb2I167vkNvRiYW45goSok"
    b"VNigSLyXq895Icd9xGi3MvxxfO6xS7AvJCgpmu4WMaB/ECt73kkvDrmbpOEe5zK9YoEPZzTs5TEghnq1DL2iCK9yYJfo43L4vUoD15/Yi63u5Wu4"
    b"RHdLGdwDA3kvcWM3YWLPj+tFj3dTR9j91B5nbuzla8t7tPaqGsQnqiJ+fQ7HXsHJXkJJ78XH0Po1xJ6IdT6m9vG5JcIn1S18XG76hyo2PpnUP5yg"
    b"In7C9TGpKv/QsD6e2K9Je/n05Q+fqhjin0DrnxBA/k3Q+ViKvw2d/fb6bxGdFD45kP/JSWj7Smp2I3kfDhw+zidzAw7CLljdi0AKj2/n+F4LFa8b"
    b"i/s/ohs08UI0qLjZi9WIAusGMNwQoOhFKASGfxylcIMJLgRnZQGgJQPoUxTBZQOTzDE8Q8nwO0t5VTkMI0vwQ6K4luBGuCSJAl8IXDMZqFKiSosc"
    b"wbvHhgwNCJhjBYzVWckA34aEe8EhpGXVPSxzjzQFRpApRUNhEJGUWVomRZ4CQCBzlALPQIfhGkvzOCcD2mBYhedlmI4gkRQgZZVjFI4QWV5iXBdC"
    b"ZSSRlhlOIVklw1kZ3iEom8dUlRBUhhUlWpGyipCB8UsqwaLR5PGsRbMmRwo8xiiMYeEsT5C2gqscQWkaYbJx+JggsbQkMCpNKfAwjWAtFqgRtE6w"
    b"Og3jEuCfjKaCb4lxKo2OyTMcS1qyqKQ4g1WNLCYS4G3quKBRqsqQqphWJdLisrrMaDKAc0zhCY3gLEo0CcYC3yurAHbDOR4XJZZVGcYC2gQsmIzh"
    b"hsRZNGPipEJKIqEAhxSdBI5pmKhjooyxPKODi5pVRFITgEWYoGQ0I66IhIbzDhBMsQogD/D4wPfVJcwUs8BZ3qJJOUsroqZRJEsoHG2QjEKrMEaR"
    b"00lMFwUNB0dQS6t8BlbEFDCLj5saJUkscJMGZ4hhdByebyvgTZKcCetHcJSsyRqR0WDlkOuTkLREQSSdOOakRT2tMLitcjpDWBjvZAQuxYngFjEg"
    b"MrJCqhSmgtOsUZxOg1DyWYMiDZA4naMsLGFpuKRnWI0RWBAgAS27bGCGjMNQVBDACJdLqTlMNCVFSLJ8Shf4XJoywdEWOAqmAIBfKmZ4La6xbB4X"
    b"LBh51HYiMhvTbHBLAbcrsqZQOPjwsGyiIKZMKmPTdI5PFfiIoxGKxFKiTqHWAKyOSXLGUQhGwFmLVGQc5q1LOpnSGSZHsyqe4VmDJxwK9olMybxE"
    b"0mpGlzMmTVsEq4Ksa7Sg0SLDUbRNpgtC3BEjjhwo52g9LVKEjXMMYdO4xWO6SREsg1GWJOayuM1pSho1PcA0WBUBzynxnBi0LVgRDpc1GnYOzRiE"
    b"oGCmRRAKRjjwHIKhJUPWySTaPhIsAcMU05iCMeDcsiQGIzVlykgSDsZrSU7M5GxaYzGdYfNZRozykmLKsHFxtNXZrKgCDKBIC5jBcZgCUqFgkh3H"
    b"Sim6hAlSRmZloC9mKDMjqxFHiucEQpd5kuFoE6SCwhmNZ4EPOs/DDqMUJYsBeYelLCIrUYJCE0lQPAXZEFISy5sYa8GipwQDk42soqcYiRJhoQDD"
    b"0qpgSJSZxAtZXk/wPJazWNUddiFDSxFeli3YSiwhyKCJMM7hiBybymWyrQxbiWeKZChHpYucpcRNDmZO5rOwXcgcS+VJeCQugVJRVJYgWUmweNqM"
    b"48UsZ8U5CbY9q8JzYE/SejajirypsBKbIXJSMq/HVBAeiyU4EhM0mANGMhLN6hSlgWRz4MsyGCMRYiHNWlHWolhdoUHdiK5aJEkZJQJRtMmgoDMh"
    b"8ZQG+lqRSIMNazbG26ALeNmUxTgppIo2a6RwW1BtLMHARsVzBF4kpSIG6lFRcIqHnSgBwCc4A3Z4WmEFg1VkFtB1VtXSsIkV4AnJqSmQJNHhBJXA"
    b"GUPOmmoKBJMDwRMITFIU0DMWkzRZSktzJq5IKUkmVdgMeoqVcIB2BoMTtCyYMoNGAzKS5lncNHmNxWGvOKDqUiLoK1CoYFpkiqcJSYIHyrB9QTB5"
    b"MUkYLJtjaQswSIphsxJAVoJUQKMCIFTEDCdkRAssVJZnOBuQO8nJCTWf4fk0o4roTIRhVJBLKSaqKU2nTYmSKQZMB0uAfZN1jgPELICVg60GPOVU"
    b"mdbZOOxUUQezxCm6JmI0nTUN+B20tGLA+hAiTWggBIyqYWA/ZA2dPNGSKgCCpNA5EqyVweMSTYCOAUMBNlDROQzsH8IXMknLhKjR7hIyJiuqWVgR"
    b"0ZIY2MSqSBsijgw+ahjF8WCcCAuWmSZkReAVjgEFKIPdRttPxlQlJSlxOcfLDGBsDWYARoUAsytRtEHRMk7A7EXQs6DjRE6gCYJ2MTKQJ2g3Cwdj"
    b"RUYSOLAO4CsovASbU5dQjhsNYMiCbckCd3QRliyTTmE0xVJZPIuTFOBlEH2aL7easxXDVPVStYIibYykm3kbZU1nKZbhyWw6mkxnKRSNSCbdx6Oe"
    b"FmCeATqjcUmKCtJnNDd2bt+9stGtFCqNZqsG+zAWjOPwaTzmm0BJjKl0MjDtmw6lGEC4PAUz1ZxyIZ83NcNyiqWCkzMljlNnr99/882bswbHGM2Z"
    b"dkX0nz41BHrf0anR46fPjic5Dk8MnxzwxdlSzTG4LM6r+dm5RhFuVqxyd7bmmBJN8Vpx7da9B/cvdKrlcmtlqZ0nRvsGhoKkyKX9506eHYuQopAN"
    b"jA6PBgnVdkweRqoUOvOdRl5Vdc1ptCq2jlqDCIYhSPXNK7ce3NuaKdq1hdlWwwj3n+wbD6VwHF6cGglnBU0jI5FwmjeL1aoBvptsV1utZg7FS+S8"
    b"Y5oicDyVEiSCFEqrN199++1b63MzSxcuri6Wo2dPHT8xEZ2cHHvxmwdP98dU2B1kDFf12spKu1bVZLtUbnXyoERSGAiVwuHJeDicAaXFEGmieuXR"
    b"B3/9iwfXt+Z3Xn/11t2l9NCZFw5P+ccmB57+3FPPvjhOgQbO+lKqUb5wfXW+m1cLtcrCek3XmVCMBG+JScYiE+MRnAJrjGfi+NxbP/yLv//b+xd3"
    b"lq786N37DzZTZ/oPnwzFA8Hhr3/2i88eHsEFFguM+nAxv7qz0iobcr7WWt2ed0whTQqCUZCTqdjEeBQjORqtdyBrrL314z//1Y+vrW1duPX2O4+u"
    b"FgP9J48OR5Ip35Gvfunp756JCRITnfBHM+rsxspcxdAsu7x6Ya5cUbMU2NeykiXT4+OxDEbRWDoRCmbAq9WLy3fe/Olf/emj61fO71y/ubNoRwaO"
    b"Hz81MD01ePz5Z75zbCAA+jcDDJfz1YX1mUKtbDidufZMTZclUHg67JxMOBQMpck0rGEqkuFhU5oiCPT82z/60X/51b3NlVZ3a3uxnQseOnDw4Jkp"
    b"/8TQ0eeePzMaFHMyJ+BZo1ha2upWagXNKpVKFUekaDyRYUiMxBKpTBIknGZkETQ8L2ngYhk8I5mt7VuP3nu41a3n85V2qyQG+44ePdYXSEWmp4bP"
    b"jkdxrVa1LVsWc/V2t1vJgbLlQXGBBxtPxOJZAsNIPJ3G3SRaBQXiNNTVRhNk5DzzDNgGiiPpyur61ftXFmbLmtNslkp69Fz/6RPDkXgsFhga9Edw"
    b"s1yr5DVVt0r1bqdqqWCyQWcoDIbFQ3EMozi3qB08L9ABqoRSEnVNM9HZCWpvI6I0SZokuMrKysU7l+ZbFatcr9bKcmio7+SpwUA8HpoaG/VFKbvR"
    b"KBXhOblqc2amYqlsFulDniUTkUgihYF3xVFZggNVbxuqJqPeNpphAPhhSYp3kwgpdBLEMWJ9fmHr8nq3WbLytVLOFoJDA339o+F4MoYaD6aEfK1Z"
    b"K+RM3S43m7W8IRBZzM1+xOLRWDJLoYNP9yxORjnLKE1RlBVNhR1K4yToP9TkiUJKikf+vlTszG3sbMzWbBS1tHU2MtR/9uxwKJVKxIKBBCHkZzq1"
    b"StHSzGKlVsmpLJ5I4BRJoxZHkRSYYxRVhRUSVMO2DFDIbmcmFPQlQHxp3u0pRcKgeFlFWAnWemZxea5iaTAo25Tp6MTwyKgflGwGngjGr9BoVIq2"
    b"Ius5p5A3RCqTTOPoOJDIJpPgdciobwz46KKio2NNmConq8BLFqVPu2UqLEmC4y+KImoxBrOWtEINJTfnTRkpbYXPRnxTvmA8jRMgthjJG8VKMW/p"
    b"mqrZedtAhTQYQaEzUiKbzpIAt1TZhaWoqk9DXY9Q6BgFT1FCLWq3I6AsWtaNCfeAtayaxWKxWjQNFYWdRQZPhkLhSBJzW9CA76XbhYJt6agPjGEo"
    b"IkPAIqJ4MEWSKJMalejJCPK67YQk3uuahSK1KDTL9vAyy/dSQr2De1HSTMPOAVVJRv2wONAeqVQ6S6CePzBAtyDG0FSvkxCqi9jNCPbOenfzS70k"
    b"UC+7tRcF9VJLhb2jZ1Hcl0C520NotysG55UDMXslgl7oVPTyXoXdMDO32yKVf1zIJuwmZnJPVDk9ESN7HJvwcqV7IWe01ximF97v3edGRvelw3qP"
    b"5R8n2fZCy/vybz+U1rovffOJaInXjEN8XAi42/Rm79hf3A3C8/ui4Y/zYx8H+vaycD8hHPqRgGAvS/lxo5ReLvD+ZFbhI8/en5srCB8izv1jUms/"
    b"NrS87/Z9//vbWOZvpPiP+5SR448PT/9Dwetf/2juUzzfVQBuSbHpNcpCpQMC7/UDdLt3kb2OWB8t/t3VH73yYa8blleOjgrhVjY2NjbXl+dmqo4m"
    b"EMmof3JsdGR4dHxiOhiJpzGc8vLiez3i9vpsoVZb7rGUW2Dg5p7Img0ewMr25Vsv37//4OWblzbnqiaXCoz1HTt88MALh44c7xse98XSAGQVZAvz"
    b"qLq8mM+7pfBu0RaqOXC7VWZRZx4wsapVbC2sX7rz8I33fvD+99959fal5ZrBxMb6jnzv2W8+/fQz3zlwpG9oMpIGf93IlcqVerPRbLcaYLar1WIO"
    b"rB86fE2DIY1GQuCwoPmwml3uroHf9Pb7P/vFT3/ywVsvX1trmHRk5NTB577xta8+9fQz3zt8cmAimMCREQEegW2bmel0UcF6q1ErOaYCdj4Vj4T8"
    b"6ApFwCWgZbvSWb989/X3f/rnf/HLP/vZ+6/e3GpbTHTk5IvPfO2rX/7SU9/89gvH+kZ80TSJinNKtUarM7+wuLyyvLy00G3VSxaq1kxE/VNT46MT"
    b"U5O+SDSWYWWrtrB57eF7P/nlr/72V7/6yx+/9fKFjsOEh45/9+tf+qMvfOGPv/z0dw4eH5wMJADaWvlSvd2ZX1pdW9/YWF8FqvVSTuPJdDToGx8d"
    b"HR0ZnZz2R+IwVNEsz6xeuvPGj//8b/7r//1//ue//vk79863DWL6zIvf/OIffvb3f/8P/+SpZw6ePDcZSQHUtUsw0sWV1Y3t7fPb59dXFmdqBUOg"
    b"0hH/5MjQ0MDAyNj4dDiayIKHpeWq3bXLL7/147/6r//P3/39//tf/uqDBxdnjfTEiWe/9Ln//Xf/l//tM1/46jMHT4+AI8JpuUK1NTO7tLK+tb19"
    b"4eL25vpSt1HUBTIRnB4dOHf2TP/g0Mh0MJwAd00CiGzniq3ZpZ3br7z1s1/+5d/+H3/5pz9+/epqjY+OvPStL33u937vM7//BUAlZ8aDGU4F37HZ"
    b"mZubX1peXF5dWlxagDUrmqqAg2CPjw4PDA4Nj00HIikCBmwA04qlarnU6HQWtq/eePjeDz74+c9++N5r19fbRmbqzPNf/+M/+Mx/+IMvfOW5Q2cm"
    b"orhkFeszs7PzC/Nzc7PdzkwLpKFccFDJVDYRDU5PToxPTAGTE2lU3KShdgKOV/hv6JoOz2ourO/cevj6O+9//+3XXr68XNcx39nDzz31J3/0R3/y"
    b"1LMHjg/7E7RqFxsga0C/22mjB1QrpTx4fTxNZGLhoG9qemoKRC6eIVH9j2Hlcg5qyme53fhQm0UJ9kG5vbBx6faD1996+81X715Za1p0ZPjEgW99"
    b"7Stfeeqb3z0MgCPNKLBTWzOdjtciol6tVlC3A1TiCF5nKAhy6PMFIvEUDk6NZqByMlRRZlmoWSdoD6HXwoBHnT9mFs9fu3P/9dcfPbhzcblpEOHh"
    b"4wdA6p/6+jMHjp2djOGCBavd6XRnUWeLeq1aKhUd8MwkgcXTqWggAA/z+wMR8EKBbbppOYUC0gk520BJCig5gEMl0KAQsAyG0us42Si2l7auvfL6"
    b"2+99/+1H9y4tVdXsdP/h577+5S996alnnj96diKK8ZpTrjXbM6htBXCy1ajXKiXH0sBTRHtianwMVisQBk6imi7byRdLxULea/ngFcqh9AQCVFEm"
    b"jTqkIk+UFw1YxaWN7Rv3Hz5687VXbl9ebuaYyNiZF5/7xlNIcRztHwtjvF6otbpzSEjazQbqSZGDFUSJFngmEQ0HA/5AMBRNpDHarXrMedO1UI9Y"
    b"2Xuq22oihZpNZMFXdSvFNK+7h9tBQnSb17M0hepkC/Xu8vbVW3fv3b1xab1bkLL+geMvfvuZZ7594KUzo4EUo+bKSKJ2m23kbaChoKJyHDXICMMF"
    b"WiGFwVMUXTeB6zmPBahdGnKBGRRBoiivTaTXPkNyqxDdLAeU9siznl/odtV0EzlkM1fpLm1cvvPyyw9evr6zWjfo8OCJF771ta8//S2QiakEJTvV"
    b"Znd2drYDijpvAyZQALsAEmRQv+J0IpmMJ2DyJM0KqLGloRuG10kE9bh97JF5bSEp1PwVpXW66Qhun1oUhUJ4EPUc9VLbxV52qptPAiq4Oru0eeX2"
    b"nXsv3wKu5YXk+OmDzz39ta9947svnRmLURJgqO78wlx3Bq0fMMU1uWgJsWQsEgRxDYbjKYwRZK23BRFXERAUelmlnmXGERzxyuEQzxQ3jQMBRu+r"
    b"DdxMfFhw2mtoiRACKoaTELyDfxQ7X+mubF66fe/u3Zs7Ky2LCg8e+e43vvJl2MbHBv1Z0a51F5ZWVhaAjW5HOlNHxZkMKgkOB3w+nz8Ug5UF8Xab"
    b"wuQRfHTLC71sXd4t/UT2FsdRdSQw0O2bB3+5fT29XHS3R7HbyIBCvj+MV0ARQdQ72cvTcTuXKqZTnV3evHr7zt0717YWqgrm6z/87afBmj538NRo"
    b"mBCtCur60mk1YRfmHQcUQM5EdegklopGwsFgOBrPAGQGx8Dt1uc6FT2nR9O8jUG7XftwkvSQoOt57KXkusvv5tXyvcYLqNWBlyTVO7X00kcE3c43"
    b"Fla3r92+e+fm5TVUSDx6/PlvfhV04/PHh4KY4tRnFxaX5jutWgHQPYgfal6jKALDEKkk7N8Y6vtEMjA0HWQCNftF9FHDYa/hKMqCJ0ikrghUYIqq"
    b"UN1uxr1zWcHrcii6A3VbvaAOye4prXfm6n1jhlcEWqjPr25evn792qXN+aqBB0dOvPCdZ5797sGTw8E0ayAjCs5OtVSALQs2AH5QiSiRgX0dRH4J"
    b"yqZTdXgfNUF2k9JdOUQJbSjlCpYeNYBl0HmnW2jr9lxGvbQFN5sL9WHkUH9iBnVvRuhVEFEWH496TCNuurcpZj7fADdy88LW6tJMXiYCw6cPHfje"
    b"gUMnBn1JVss32u1uB1SPYyLR0lW3dTpHYOl4BLyyOKByEVUPm4apK97WkFwXE0kqTZBZ0L7ICXUzlN0sKJSf73bXhg/Krv5hd9WA25kXweReLYH7"
    b"EQ2cuEZ3YXl9c22xUzHo+OTZYwcPHDh84pwvxejFRgdseaPsGJrkzlsBT1SVOWBjOh5LJFIYCdscebyygEpxaTdYBmYKuazwMRJ0NYyQcmuxkUh6"
    b"y+o6zYjVqC83Ktd1x8d63YvQUqAkMDBkuVp3aX17Z2t1tqLioeHjhw48/+KxgekkZ5VbSD2WcyrPgO6lBXCD8mCDdRH1NQfOxVI4ai+h6V68xs23"
    b"U5DXgVIgURk6siCYG+pADrvs1lTDHmYFF0kgO4L6GgF2oGhPMIBbqm4W623wzJZmW0UZj4DrfuTIcbCnpFoA5wfGY8s0nkmBDy9quVKlUs6bErg/"
    b"kVAQDYhBhc+wKyQvDRANCKXoaShdEPn1mGvNvGLhXkadW1KuuT3AOXcd0X2oahucG9AToCVkngJhiUai8VQWFSSDPHu9o91Pu1n1updtx9Jeb3TK"
    b"JbGb3+ZVBghir6Ti8TfG7M+wEnqCs9dNCW1chJLc9uRuQym3xzMIInpXc/MkvdpuzsvU6/kMvSnsFVV/uPvth5K7eO6j/78/BtLr1CTyXpNlEATP"
    b"mChyr5EU2yuE7kWAPL+M9uqtvSmJ+4MjT1RCsx9+8zEWFnYT6Dxj5rWk4vYiI8Iexcf5g9xu5uETFPc1jdrfKHnfm08W5u2ltu2WV7P7i7g/tsvu"
    b"Exj64+qMPxpG+WTE/g/0DP5Qp6x/do30E+R+G4r5R1ZD/yZyAX9teObT3PyPyyf0QrS7CZufqvva43sVL00ZIQGU/qyj3gxekLSXoAyOpNsgHb30"
    b"gkFelRt6IuqyA25CzkG9102kpxXXFrnfWNFrOY+atbsEmF4rDG97S4pVQg5mvlwpo/6A8HTVdXV51tNKBJ5NZQhQ8ZkshXLEwalBQSuU8q9JarXT"
    b"ruaLzfnZqm0VAEpqPIUKVYkkqgPIJuPJdBasaAoMmjsD3h0WGGLA7YrdXl8o5+rLmytVzag2iwaHE5zMYfFwDGeyoUA0jWOJaDKTJShkyjh0MoLA"
    b"t6aivs2zWwvlfH1lZzUn5meaOZEgOY4mM+FQksSTPgAiWAQgoPudACROazpABM0pqIJZzkl6aeXqat5Zv3Zh3tEqC2VRpFOYQMQTgYkEn5rwhyMY"
    b"EZpK44kslc0KAqE4CmfmYYKaXqvKSnnz1mbJXrxycd6SrGaRATgXi4Oh9PsCsXTUF0xi6Vgsy1AYxipgIFUH/HOnWHbMXMnRZLW4fmOr3ezOLS03"
    b"CzkFS2bToYmxicmpiclgPB6OJEmA6gT6Gg4JnBEdUF7RcgDe5R3DtFWBFbTmxlKjVCx35muWJtBEJplMhAASBMNJDHwqnBRUkVdUQdLcAxLUMgxZ"
    b"blVzv3iNIUm+vLa5BI5bs9Os1x02E49EYxG/b3pyKphGXxGC2jSpwGfU3FHTTNtAUUXwM2VVpElWYAlSKCyfX19dnq2VK9UqINPI9NjouC8S9k0H"
    b"E25XHkORdVRmpmsS63lurkHjXP+NASkiGaW6dunq1Z3ldjUHDiKX9g+fOdU3NB1JpTOAbDSn3igXcjpq2C3JPIGBBLCo6MCtZUb7iycxki9tXLvz"
    b"4N52xxHBCwHeD504dKR/LMLo4F84+VKt2W6WDB5LJdFJGAJEBAO7JYf6XPY2II1hTH7t5qP3f/hgvUQFhs/2DwwN9J841jcZZeprG5tbS81SDlCz"
    b"SCZCkyPDkzGcR8jQMmyEDg2Fyybgyrjf2lLdvvXohz96daeGjR17/rvPHxkYG/NFU4RYXNzcuX5xqe2Q0UhgcjIQjYYicIfsVJozzUoB+VlZPB1P"
    b"45l0lkDRVqu8dOXumz/+wd31Uubs89/42rcOnoPhSLxkFWrt+fWtpUZBTEwOnR0YD2XBES/kcuBNgYsIawSTTcXCSZzidQd9rYPOg89izp6/+eb7"
    b"b1zrCL4X//gPPv/F587G5drcyuribLNcKBYsyxKzEd9wX9+QL8HkmnMLi7PVnEqnEql4IutFBxhaAAVVKAEekWgCFQGqrfWb3//pew92CuGDX/g3"
    b"//p/+MxzA3T3yr233rl3YbGqUcBz2MPBifGpSX+S0ird1c2VxW6ezcYmRkanIklMBPDv2LoGTiTKDOFZMpPKpJNpvtjdeuWDn/3grRv17Okv/tv/"
    b"/nf+x/94OJTbevDDn7736MacySSmRkdGJqamgtFIkqDlQq21uLLYqVpi2jc+NjLqS1KinnfDXiiZhWPBsQL9gaPCJFbUqkubN954++HtzVL6zDc+"
    b"++/+p//1Ky8F7LXb7/7k+49uLjl0eHzgTD9Qj4LA8SD7RZCgVrNoilgsMDE+6Y+i/JFarVotWYpAEaj8BwSIozn0FTQKOixWUZ6SXqzPbV+7cnGj"
    b"KQVPPvtHn/3cU4fG2NbOK+/AFNaqXHj87KnT5yZCKRKYiiQpXwL9m7dULhsNTE5M+uI4j9z1dr3syAyeQm1OM6Tn36MG9qiqE8E1sAJyvtI9f+Xq"
    b"5fNdPXHu+a98/nNfen4gW9p4+Z33375/sSXFRk4cPHT83FQS5ZrUqijG7QFwkaNAUcYTySTGSkYeHP6irQkwoWgUcBkDW9+0kHsvcKhHoYe4OVRJ"
    b"1Vm7AHhwxsqMHfv2V7/49QP9UbV76ZU333xwdTFP+s8dO3j49EgQ1wrV9kyz7OioQROBMBSPzgAI4BbJ8Iqeyzuw9rBrERRLZWleMZH5MhQe1DUq"
    b"PkNnruiLZlyNIZs5FBBZRB3rQkPHX/jei8cGo0Jpcef6rWvb8yUhMTVw+nT/SBBl1NSbjWrBQpVIOOaG9lCoy3Xd3eZNFjrYR8krKAhHoJIn00PX"
    b"qFoKfWWN1/PI6xrlVvCqplNtoSOCkk7HpwdOHj/ZPxalzcbixvmt1W5JwSMTQ4ND415Erl6vIj7S6PtocMCXgtsEC3nuqGWTW0MEZgzZBtw7rEZ9"
    b"HwFycG5UyQU9HuRAPe4YrzOkka/W66jRHI9Hp0eHhkanY6SMkPnCXKuoI5HxTYO1dHvP5R1Q1wguob597kxQXXGPtIt6EIZzIy5Iowoe5JFdWEd5"
    b"qE18jDdcZIAQm50vFPI5Q2bxVDTg94diGVqyitVGo1bKqRyCrRHU9JFHXyvj5jLwjHtC3usN1evh5AIvd3IIEJIe5PH6nLmYy4U3Pcizr5eUe8yF"
    b"jBGqv0LYFpUnuqEDt8TLRI0zQbZwN9jFuZVzqCOX+xD3+2k+ggH3ITRh92idfwxy9k6Jd8/ZdwtzvMM2dwIohIxYyLgxXL03MJB1kn4c0fC46taq"
    b"7bG112zqw42ZnsRQT8I5dv87grgfErrk3QgfkhrZA6puLEPofdlqr0sX8/iLaoT9QOjj3eTHkGvfqPgPH4/v59velzmJvf5cj995DCqfPGH/5+Ms"
    b"/mOQnfDRdl3/DeqCPgr2fluM9NvL/RakD0V+9rUP2g0SCbsdMPZ/C7Owv7vJXu8itw0NKzxuytHrJcTt9f1gvS/x87q3eD1Zdjv1eL2E3Jcy6vPh"
    b"NZORGJTKDKaAliRGEkhFoEVXWaBcKdSYhJU4CuUMgilgULMdtw9iD6gzXqMWnpVRXx+J4VRCEgmd5HVMlEhJcmt6WIWn0KjhTpUWVFxhaY2UJUzQ"
    b"wP7Ch2iwkDAgmeZRr0e51xGG42mVyRaITEFMibk0Y4Ies4lElUw2MUpPFkmslo5X6WgrzNanq3R4JpuoatNyOaPYCTyvYYKUUDRG89nFsaY6XpPj"
    b"Rj5CK2J9qCGcuT1FFseb8Yo2UUrVyfj8Obs9WOQwkzLJZJENz2V9M3FNjc2MSIuDqi0HhY2T0vzRbuPoMjG8RQ6XzKEFcfLCKXn1TEs4uWWe2IxO"
    b"Xh1lF85qM+NSZVqqBOrayeU4fv6FrjR16ag999KMMl3LZus0ZeOYYU8Utf4rI6kHX65tPH1RPrk9SS2fa1hnusp4gwsUc76iObgWD118qbjw9YX1"
    b"A+3CqR3y/2PvvZ8kOe470X9AT+ako06KO4V0FHW0EgkSFAXCEVj4XWD97szs+Pau2pX33le1N9M93dPT43dm1i8WC+8NAdG7k0iKpHQ23ov3w/0B"
    b"L7N6ZnZhqEfdKS6eXrADAew2urOzsrIyv99vfszkUoJfP65tPt51oovhCpvvJHWZsFmWEByJkRGpN2/oyQHINiRrZoWduDirLBy+pBx6Pju+k0Pr"
    b"HK1zIkGuxmZeSJ/bYBMlK6VRkjm7ao5XjKS6cEpdmq3gUueIv3Xcbx/2L4xb0uQbp5iLn37eeOh6Duknci8fnvz+49LuY3UV60eQjjA1tB54Fpl/"
    b"9ZTAY90iIVSnF9wjV1BkacJeeqpWmVviw8xGPHn1iW73sy+V7nhn/ujf3kO9dqjdfGy9ffd1585vTh9756S2eqQ0POysP9roffV89fh2VGmND/nJ"
    b"ytIJ7sa99aWjaym9cvQS+dBztbv66w92StHqTKd7z8rK3b2FqFXoI+nL5+jFqKZMLGuHr9PHr0jJdnF6A5+98lTjwsevrRyuIXZltl84ftO4a2fj"
    b"c+dLj775kPXS77918TdeHPzhz7WPfX8q+o1HibXHS+uHFrpP9pyxm5lzzx/ptZ9q5HpIth3z7EJuLXX6WQpxCmVU645RdS1Fbz1S6p3dSeVEroax"
    b"6eV8bnm83IjXk+iVp5RLjzZqxzwnvTSR+OGD6evzqiCTlbjUeOKdyFf/4Xjy5fsqvVAFMW0O51eO+v6ZV06e/snh+XcfTH73gcn/9BS39Ol/yPz5"
    b"f7sveWOykaCGk8xF9uHSylGrGrE1N5W9VszI+sLJNf2Bt5CT2wWuMs/dODL5nbH8hWN1I7Myn++y063lO1daj75UmCwXXQ1h+uHCzlnt/Km6NPnc"
    b"RG47xMmdaWfj8+vuyd2x0s6X2/7ccqKES+e/tLT1cDtPLJ/Ut+bN8jl/7aS8cbyDnbkRYXtxvo7PbbITq7PE7rhZyTi0I+OEa46fR08/n50Z2k9Z"
    b"y6e64viNk/lX7mlsHKotRBRvuqkeeyF55M3Z1NPTrJf2JEHBUguNs3U1tplO9lKaihhpFdfKsbWp7Asn7MYj5xsnF/FYj8p0pbFl8DTg88soNzjF"
    b"NqItERP01qny0tE6kVs9qQ1DDXmu2gwJw3OueHangPWjUjOb6dLzNTLdFROqLeTNpLV8ZKl8ouklMt0E1k0vJeZfmMJ2nzCG8zpLGELBL423Kqdq"
    b"dsyXKQdnbUys0aijFoQSQSq0TeVKImpRqKCIhC3RICFAfSvuVou0bdKGSoqsQrN1LmGBhackcXLR0nCjQFbIlOHlaJPicMpCeSdDaQTL6yTlk5TG"
    b"KRjtFkkXfFcQLJDPk7actTQeFjkUztAogybKVF7naIjDxXAV4yREkLmSJxolv1FTK227VdOrFbvka7al+RLtarTKcDpOwBAYZ+giSeE0VgRBOWiC"
    b"wEWGgke7cFtgJbvVMe3B+eXWcH1tfWurt7yx1O9VKq26xesuj7J0HisWMwl4gJdMF4vRDFnM5WgSZWgO5GO8wvO2Lksgax8MK/W1q1vrm5tXLl3Z"
    b"WtleW1nplGtNSwscRZFsEQE5bHw+mkxEo6kCEs1QaA4laOjJCvJW2ZQFzxEUr7bcdbvbuytrF7a3oT3xxs5WD2onW6IssPBAHgHfD0WjsXAonsgk"
    b"YwiGIShLUBzYdzRZ0STdMUTLU731dbN86fLK6tbGhWu7a2ubw96g7Tq+zdIMrI5FYvFQeDYcD83FkFisUMjkWbrAKGBn00UZiv6armWC3KW2suSU"
    b"d6+vdM9f2r1w8fzK5vpw0HC9uk1jFJVLRCPRyPRUaHoykpieSuHpuSzH5AjYjK2Ilu0ZqumVLFVzWys9u7Zzebi0sbVz5ep6e/XKWrVar1YNklLo"
    b"FJKIIamZsVgyHJ6bi2O52QRHITSH8ZZCKa6mgTG2qhZvlG1rsGZ7m1eWF7c2ti9vr6ycX1nsL1bMsi+AhK6YSiRToelYZGYODFAsgYDUHdxujASz"
    b"X1RNxzAMxzIdkB2ZtUHf8LcuDlrrO+tbu1v9/tZaq1areI5EcGw2lU/ORxPzk+Hk/HQsAzqXzxFgJoFNWNNE3bMV3Yd6MabheP0Vy9q8vljduLC5"
    b"tr25tDIc9uq+37ApViLT2WwsFp+fi82fi2bmpxA8HsVYAgMpmSazIshyDUU2PIuHEsitRcdf2R101le3rm73hxdXu4NuudT2aFZhskguFk1EZqfC"
    b"0dDcbDyZSSdzGAMyK8nSBNmBmA3Dqzu66bn+yoptbl7rt4abWzvnh0vLw7We59QbBqyY46lQMh85F4pPTyXiM/PpPNTcgYfenAXmqQWmh2mVXMv1"
    b"VbW6NtCttSuDVm/1wsW1/vrKYLVXdepNmyvyKhYJZfORyekImEHzc5FULhNPMwIONWksVfSrluWXLLfmKkq12e74Tvfi0O9urg02NhqtjdWaUy35"
    b"Hl9gNCISy+UgliwWC89FE8kcguRIgQGXDH1trRroTtm3yi4Y7mqr5xrDC53q6vrSxs7Swupap9Wq2X6JI0QhnSimIrHQbDgyPQdmdLKQihZ5ukCD"
    b"xF6DOlqWX3dtMNeMsussrvnK0rVlf2l7ONzeWuisDzu1il+qSBTPY5l8JhJJxKenw7HIfCiegeNDshzNG1D2puR6JRd03fdsrbI2NLT1a/3qYGtt"
    b"Y3ul218dLtRKXtmXi5REp0KpXHJ6Jgq6lJibRQqpZJEEWakIMmXHAU+E69V8vdS0eK/d7ZWs7uWNamd9c2Nzrbuwcr5ruc26LRCUSMcjmUQ4Ep2Z"
    b"CKXAPUvixXgSlySSUm3Tck2j1nLAyJR8WzYWVtu6t7K93O0ubl7d7rZWttYXHK/ZdkhckNFEIpEEQ3xuMpyZPT2fR5LpZEGWMcKwdcfV7WbbU53O"
    b"giXZ5frKQNO3n+5U1taXL13pNjZ3e81Wya1X2Byn5COp5GwoPnVmOjw7PTsTyaajaYqByAuIdvA906uWdKdWMiSnudyzvOHFtU5/9cLl82srq2AF"
    b"qvvVdpUr0hIWhZi7qdPQ0n383HwkEk1ncgQN1mTDd1S/XfWrjWqtCSkrjcXVptO/utXqbZ3fvTBsr+wuV6utsmnIOIrnwc2em586PTZ9bmxqZjKU"
    b"AisZXqBUiTFqnua1mtVytd5qeFCwaHFYMRcvrrcWhlsXtsH8AUt+o+G5ZbVYoPHE7NRceOrU8TPnpseOT0SioVgqQ4CJKNmeB4vmnZZf7nZKfsWt"
    b"rKx65tLu6kJnaePi+V5ndWupWYe3AEx/Mgcez+mpyTMnT42dO3t6Yj4cjqezKNhsRAvMGtiXVr1Wa7VKVqnZ6dbc5tpqu9lb3Vhd6vYGgw6YhiVb"
    b"JAmyCE3EoIvY2OTE2NjULFiLkggG61Wq6zt2tdmsVWrNVq0EmVDditMcDpq1heXVQbvVGyzWypWKZ8jQIxyJRuOR2XMTE9Mz42enIpH5SDJXxCGL"
    b"2zDAg1GpVsvlerMKLrHSbFe8Rr9br7X7S91Wu7cIlsNq2Q0kh6hiJpmKg3s+PTM7dW5qLgKhn3kUI+CM1sF6AY25qjXonVyuN8p+rd2qVevtThta"
    b"c7VrlUoZVspA+kWieQRJR0PhSGh2di4UhgDPTDaPgXsPwSgWPEGANl/QiatWKtWaYLhqjWazUW80G6A7Plh2IUCKpXG0mMskE/FYFKJEwSuRQbK5"
    b"YgBdhA4WsKzp2IHLle9X6rVqrd5sNUF/WqCxWrUCcYp6UBbE0UI2A3b3eDwBH5NkGrRTQOHpSiCKJAX1LS1wgobniRA8Wa2C5hqwbzXIuoQnDTKs"
    b"t0Ez73wum80iCOxNDpqR47AEdyAJH5A9wbNijboGmqrV4atWhT71rhMg6wILLhxFi4V88CoUihB2A2trdOCKfYuQElgkmKAx6DxTKgcvsEJBizRD"
    b"HynuB2W5PY9qbOSFTR4g6PePTfesAoJqqGmB3kEpLBvi743A+3rPpRqeno7wR/TIxut9VtIHpmDCfmFw36V636ha2YepfKSL1wijwe9LMB2Us97v"
    b"v7UvnHS7VNI/wX1rz3FX+p+y8frlvtO31wl/WQu3yV4JH/Cw/pWNpn9V6aCPLGCOVFH4X12E6H+h9PdrAaJ/ibrit5PGDm6e+AEeGL+v+CPuU96E"
    b"oCJ/655Lt4h3t/STb7NxF8T9WX/AMhNGy8uBn0eAjZOhV+NoBZKFEVtR3D9wgMhSgQ8OOSioNqNBmBrHjhYm+LHROVLA2IGtB0aFihgA+DJFRvPg"
    b"bly2VA7PpeKJdJEzys12s6QxxUwKKZAChKvDdVQV4dEYSkKzJQPaQEFuY3CSAVZpmhvZjoggDF9Yv3h1t6elTj1036ETEcbvLC3327USdOnKROZm"
    b"wxla9xvtZtkJFAVJkFKmMiirenUQPziaCFHqhXw2h9IgsQVbpiMzjN7euvbMhSZx5u6/+MLXzjGt85cvbnTLFtiT8XRo4uxUnLA6w5V+w4KOZyDL"
    b"zaWSKZBo1zvdlq/ShWwBEovAbsJAfG3J1gUsWzBWn37p1WuV+EOf/fjnHku42zdv7A5qBrh/VD4+O3EuXNDaq+vDtsViuRwO8udCLo9SagmEG77O"
    b"wL+QI/1d0YQbhAo/RpZ2Xn7nzQvaxFf+5N9+7ijZvfHqi5cWbejkU8hEZ6fnM2J1aWOzXxKKMImGCHuCZNRSo93wFTwZS2QhgsCG7pMQ6wcuLp9H"
    b"+fbNb3zrjQ3qyCd/51/fMaGef+Obr203FMhKRlLR2bk0bS1s7Kw3FCwRCidRTpYhotv0Kr7OYUg8ladUz7ddU4CA+YAOTRGMufzSN957oZO65w9+"
    b"4w/virZf/N73X1u30MjMfDKDpFNZUqkub20uOmR86txskjEd14eQTF2XGDyTyuVJrQwjPREHs4GmOREeLSnO8OWvv361NPmFj/3WHz/C7X7rpz94"
    b"volPHT89myxCDVEQCfdXlspscurUWJw0m9123eJBkAIHoVjEGRmE1iB4xLLpHAHSHkM3RJDIL95449WLzvSdf/h7/+G4duU7P/3uNTd+8omnZnKc"
    b"DlJz1am1FhoWGR47O5sRKv0AiQzt+lhBZElWlM1SyQG3H8nkacUASZ3EMwTffvq1V65UQnf929/71An10rd/+t0rZvjYY0fOFTQPBGeyZpcbNYeO"
    b"z07NZ6XqYr/l8mgWKTISeMpYhhV0EOaoXBHEWLQCQitTZgiMaz/9yms3auGv/tG//uQx6eJ3f/adq3bk8KHDkzkFPjqGU65VPSkL8o4o6S0O+3Ud"
    b"TyfSGBQUkSFRXbctQ2GLSA4XNdt3NJ7CMErpXH/j9SuV+L1//AefPips//VPvnfVTRx9+IlzOblcLzm2pjmWLqDJUCzHWGA8fQHNpLOEZDugLaiu"
    b"odmBORhKcBCyI0E8C612rr/++rUaaPTffPIpYedbP//hDT/2xD1fO5lWW/1eu2zKUAc1m06jvFldWCiDlCmcKPBuvVnWmEImi3GGawWuaBC3DwG9"
    b"NCMY3WuvvXatmXngTz72iUeJzW/8/U9eaSNP3v3VJ+a52tKg33IUEPDC1QaX3WavUxaykbkwIlS6i02bzcdjWTCSnmeBoSBhQQpqRXGy1bv22ls3"
    b"2+n7/+hf/dHX0I1v/qefvzVAj9391UenCa+71AO5g8Ji2VQsCXq3MFisyrn5czNpvrw46Pp8PhZOYiDZgOsJQwd+TBQBVi5n6cZb7z67gDzwx7/1"
    b"h/flV977xS/eW6HOPHDvIxMFo9HttKATF5UHqSbC2O3lQVMrhM5NJxhvcXmxLKHxaBLlIYlRA/EkGCcUxUhO9ZprN1579Uot+cDHf/9PHsguf/1n"
    b"P/v6Bjf2wN0Pn81qjV6vU/cMgcinotEMbTV7/aaJR6dn4qTd6i9WVTwVSxUYWHOwoL4sB4NU6Kvn9a++9s6LA/KJT/zO798Zar3xi//8vYvq9EN3"
    b"P3AyLVcWOhDIoPFEJhKKFaTq0kqvBJ6s8dmc2lgatG0GicYQUrag31wQcHGwAEjyZvfqO99+c4N54uP/x2/9xWzrzb//7z+8qk8d+urXTiYl2OgI"
    b"6IGAu5OTKv215SqfnDw7jcj1wbDrsiCJyuASWO0MRQCrPZhQBIbirN69/va3Xl9njvzZ73zsznDrtZ/+/Js7yuzjDz4+nhHcKjTVBTOazcXmQxne"
    b"7wx6ZT4zNxPDFL9etXi8gII12TZlCi0SvGq5FhQkB/O0ffnVN59f4U9/8Y//9L5o6dpff+e1DSM1dvTEVBo+ytCzt2xLWDISy5B6rR14SyIob5d8"
    b"UwBrIwRc+I4BVl4cpGaaIrAkhD01t2++eGPAT9zz2b94KObtvvrmsysGMj02Gc5SEEADvZo9nSskExlctMsVB7pxYeDm2AZY+VCcDsSBhcASTFGh"
    b"oC9J82p5aX1zpS4mJ46fmM5rjeW1pZpGgQ0oUyAhWA5kcjbYW7NIjhDA5gMxESBhZGXoyLgHmIfrJx/snyP1AE7xFpaG/ZqSmxsbn89J1d5yt6rT"
    b"+TRIokle0S2Q0RkSjeZyRVKCqsGaQBTAGipq0AGUC5DgI1n8kaMZNPViJbcdtJmfHx+fz8ugzcUq7Gc6C8EZUA/X1GWWKIDcEaxxvmuIJFoYGWxD"
    b"Gz2INxnZnQSsgQBHwghgPg96NQ2NTE1FCnK521sog/U2k85hFDcC7YP8Gw8cVHWv5Fmg0wUo2axDNWF+lMIFTB4ZEhl5qEmkllq9XtOi0vOz0bzg"
    b"ggXek6k8EhAsIXgCwmR4CvrLsarte7bC4qBJFnqWQfhMAGANYiy4h0JJaBLsPdV2p25z+UQ0WRTsWrPmqgyaL2B7ZnogNVMESBnGGNmEyzsPV01I"
    b"dBxZugYZQ+C1BrsJLx3MJb/WqNoikU0jGLi2cslWOArHRu6wQXIL4iXQDE4LKrRPFBlyhOoJONx76gZsYKMGYzqwL4PZ75cDZgXYViFdzTZkaLJJ"
    b"s3sedkowP0gcym9Dx1eRDdzsxH1rt8AxI3B7CyIxMBYQFOsE/n7kiDsaIHxYljswOgumRyAGDRFBewYFB5oUAcp//5Mj3BMUYjagKx3svBjY+Uni"
    b"gQbDqKMjjnpAyBh1ac9h7xa05UDBYtRzaR/XBOk7+zn2vp/FfuMjQzn+liwE/2HphX1ewiiL3xd/lvbhNQdK0LcEOEbtHNAY+A9BT26zmN7DHu0b"
    b"ukni7cqe+925XTr5wyLKH8gwD0gPH5Cf+Gi5gPeLKP+yrFW6pVMtSh+ddt7epf93KYLbs9d/JJH9pwF2bm/l15nxr1//ossF4i+jjez7D31Yg+ag"
    b"IrdXWBBH9lv7HlkjRqh40HCA4RH2TbfEW28c2PTcphgMGmFBbKFAvygI/xF5WaDBJqDxvEQrIq0JpCJRKsNppCrjukgoGslqAq+yDNiVoYgvxxmY"
    b"YBZ1FdN5SpNJ0KCDy0quTFN2QRFFlZZoTaRsTLCKmkjLIy8fqJ+rc5RJqizh4qzFE4JX5P2k6cfLUqImx207UtaTXYRoxW0zUjZTPperY0Q9y9aS"
    b"QiUrWqipp20ebWZEN1cqsLWEZmRtEQPhF8hmTTXjyKlWEV2KcAuzTm2mJKfbKFNJ6E7KUdOOnvPFVIMsLCTExrS1MK+XwjVrrspnF9PoIKSUUyWS"
    b"0zGXplVak3BRYcEV8IKJ83ZR14qKQZA+g1byXH22Ujm+rJ0d8vEmVyjTmINaarjHRbo4XkZ5FVdVxC7FpBKi+DGtnLSlYhPJrmSxzow0DBnG7Do9"
    b"ux6jFyf9cqhORS5lT18pJDbCZCdl66G6e85tz+h+uKnFXIqp57MdItvIi5WULuYH6fiwyJQQuk7mFpL82hP6paNG/UzHmWzJ8T4+u4OF10NCd8x1"
    b"0zUuWnWjnpJo4qlFHKvmqZqY00TeSatOsiJkyhrK2Cxu84Qqs4xkcJjkkuCuCBpr5E03baiMCoL5jFBL0a0sWaVlIV2RExU+V+byrkmyrGYyIFKT"
    b"aUGmVDHnyZiJSrUc7SClyoxi5x01q4kFU6AsGoMCb1DRC+yImK2ipkBYIubwWUeibJIweFktshbL6hSjU6qJ0zIrmxijM7JEaQoNppwKC1cg/2NV"
    b"lSMFkLNAFzMeGtARosILNKeLzMiRSQZZElSmFCRelkAOyggSJalBxhgEabzCggahziUPonSW4WmGg/4SAg1iO52X4DGBotu6YYFwCLJoVNW0DVFS"
    b"FU2CBCaJx3GK4kByh1PBOQNNQd1sGPZAdjSIu6DbkQZJImpzqaYbIJDu+Hap2S6pwQ5Ow3MKDEUS6QKBQ44ECN8YDrKCQchm2LYelPJUESRQUCMM"
    b"/gADY2kYN0DvOaO+eWWjs3T+4uWLq0sryzVT4gUiGY3NTkycGZsLT03Gc0WUEi14/lLvDxqV7pKvew7Y9gsFOh9FCkkkn8jQZJ4KUL6G55m25zqe"
    b"Kromoey89vyNK2vLO7uDwfrQRyPR+NzM7OTpUyeeeGo+n0MIEOPp5QWQw3QWuzXPrVZ0gUOz+VQYIXOxDLREJljTgsyhki+bCz5nOhTrMFlZLxSo"
    b"PL388htvvPnilfWFen9tsaIkzpx85M4Hp2en4rG5ZD7LN5e3dgaLw5buNUteSSwUkdnZZKZIFbI0lSU0xWxWNK8q8bYm+SbKGfkUTyGSliMsKqeo"
    b"hOrqa9/77td/+jfX1zpolCbDofCpx+77izuPjMfkWr2/2vB7a0urF9YXyhISnZuOgDwOTSdz2bxg+61Oo1E3REMHYTBLMoV4Op8jeYoHYbthy0bF"
    b"km2bJhQ6Q2rN577/3b/9xevrzfzJUOrMRGb66LH7vvjYuYjWX7/5ynpr2NL8mlupMIno5LGTEyEMmu1Y0DLZX2iWa2U+l03Ox/NFBqQKqsSCuNku"
    b"e5ajQWpMgcQZKE0qEJLGSo5ubr3zje/94sevb6mTRx67+6uHT47H556czEUL7Y2LX3/30taakUfCoQISRelEEktl3bLe212oNOUCgcykiSyuUJQh"
    b"EaqjeTXX8yWCKSbyWJYAz4ylcKYJMknw8yIpMDmMLRIyL6+98vaP/s+//+ur+tjd//43fvtPv3ya0KrrW/3BcHl9fWW1axDhww889OAj05TT2di9"
    b"vN0peQqBE0gWTc7GkRjCqZVev7/c9VTo/B6JFCmUhEwFzYJSMRZ4hoq5Qi6To8AzbYLMF+qO8DSkB5IYJVfXb3z9R3/z7tU68sRn/uBj/+6O42l1"
    b"eP3y5asbnWbZtg0Gzc6cOnbk6FSKrqxffvrGldWqmA1Pnh2fjhdI0XLdUtnzfNsAOSUJyeHpHA4WEq9UqXggwaJxkFtiGAlVE41AQAKqBoDECuRr"
    b"IP0oLW9cf/vd158eKPP3f/x3f/tjn34i337+P/7X//4P377g5U/fc8cddz0+llbrvbXN9cFCxdJEkIcV0olYJAmuRi/V+8tL/YbFo8m5yZlwIs+Z"
    b"5Uaz0yqbModDrkygmqOMRLICWQWQflEjXroAK/CmpYP3aIIkcSoo6EN3M2j7Yze7G9dvXDnfkaKHv/in/+6Pv/BEyr/0zZ//1//8/ecW2XP3f+Ez"
    b"n/vK4RBbG1569tr5lZZOFdPRWKC+BCkSsqw5lVKpDqYvj2fi0WgCiuD4zYVmDSSnUGcjm8dA7g+zZi0glAfmgTLM2PaZ9KoO8l8oLQkN1GH6Ku8R"
    b"GSA9jDNqnfWrT1+7uGQVJx6845OfuuPQNNO58e4PfvyDV7bK6Nihu+686+HTabkx3L2ys9b1JAxJxFJIkRJkWB6Enu0gGYaiSDaIJIqZdDIT1ALK"
    b"1UYFHghkM8lkFqVl2wNPjmspNIbmIeU/0FKygskDpg7DstKIxABBMWDBBEsyyDwhsQJkmppfXb5w5cqljSofPXLXZz/xqb88EtXXX/rez3/xg9d2"
    b"nNSJe/78U1+493hC7u7ceOG5y8tlOT8/OTkdypCKAw2cVIEu5osELVilcqnsazSWT4TjmQKl+I12Z7HlalwRgk9iCCWbpUarUXbBbgomeaZAsqLh"
    b"uNDxHtxZHMMhDwsekGsyB3L/QPlA1syRjIzmeK3h1u7O1qDMxE49eOeff/Gew2Fx4cob3/3ht1672GJmn7z3S1+678gk6iyev3bj8lbX43ORmZnZ"
    b"SJaSLL9cgv5beLGIUbxqeZWSa8pMEUknU1mch8JOzVrZVqgikkwksxitWGCEK66hQLklaAHGwfG0oXgFJD/hdKC6AjVXwBNC4hAtICoBBUkzbKfc"
    b"WOh2Ow1XxBOTp48+dXw8gqr14e61a5c2uzaTmT51/Pjp6RShljtLy4Nu3ZaoQhpKjxC8opkW1NQIqkOsEJzxKwLPEPDYnmJlw4CFXk0VINogjxIU"
    b"D00NwQAq0AoMJwmC5qEOhB7UWVh4iAUR5dBuCNzrwCY+qBZBjQ+weZdq9Va7BW4hk4vNnRs/Nxsv8E6jt7q+2m96Eg65p7ORDMYbpVqjWS9ZajAc"
    b"BUjugsIt2ogONdJ3GMlJ8AwZcMxGD60VDBANGVEkC6Vy9OBwbY+6E1BrRo71AYuLDXqmBHo0Adcm0PYBwUKg2eXCuilPY7lMOoPkAymNMlTFslSe"
    b"wvI5eJ4UUM6sQOeCY0fcSn6P8bTPWRE/QEgSD9zruX21Bkm6jSLFve948nYRBvCpAJcAwREcPaJIsSPIiAGXTlgVCkzCpIDrG3xsRER7P4Fojwom"
    b"fLQJ0S/j4ryPw8R96K3bCDsHyIDRb+3RlW4x0UbXLXyAGrbXpfdTjD5CZfOfjePzq1/QBxlO//uQAeIHmWS313N+rUXx/1+qkfjLpDT491mhf+gD"
    b"+9+D+tPBKUVwArDn3S3u85dG2lDinncQSNygwDekELHQ6AdMKxgMgX/D8jxIKDlojgPPpASQ2okSCyUueEZgGLBrgu9ANAPIEOGnRYYSDQUK6+ga"
    b"RUIDH4HloKS4zlLQvFihaVvNM4oIkllGIDhXEwWcBHmVrjEMToONiEQNlTS0vGjjnC3TJPhdh2XFoqzyJkUaIFvMGo0cLRC6qaJFQwFRplnIa7jV"
    b"yeAmZshZ28SZImc7ejHL+TpOcLxmY7yeNsuEhPNWwZfSJq7p+Sob1xXJ4QgStcuanMiYsuPn8iqIgjmS4g0QBsRiCz0OS6EtL09zikFCLhavkqaS"
    b"twiujeQqKW4lmlkhwk1vXlyg8hrIRzyeNdKyX+A0ITAFriqRJfZUu8FxGMraImaquh1JK65uGnFS1kl5NZKUMwtL1Ey6ZGhOFueIsi9mRS4zrMVC"
    b"ZiNTVmYtDQyCOuM6JxefGzvRsPCqgbOKclbZTHads1LK3hEodApvl/uxrw2s/PkU0gnnV+1zwgD1pFM1h+yw5/Bq2Ts3u8PlN+byF57MvJWI29P1"
    b"ZnYRO1uuUKifE1rHusqJ7yS/+DQfeQafUSLVgaZOToLIaSl5qq1iW+QUyP6tmvPg+LsXxvFU+rp6xhZ0I+rxsoZVQsuNh5sF/4W/Cl9NFWqsb6Rj"
    b"satr00nG6ShPaVsTfvce91oOf7LyN1+bGsy4O4VQk6G6M6HB9fRnLrzwRH6Ryq3yDzklYaFI+HM5RzkfOzwk8W0eCU1dX07Y56afrXD0o2s1ovrQ"
    b"SuWhNbu4Hrr/hcahy40j5GJjgt3NnsU3pdDW2czm7PnafamhSixFOSlSY+q9UDGS+FbpRF7usvbj7mtfOS8++d7diZ/eJ27cVfapZ6mvqS7xfDh2"
    b"5W65E27bTjxH2usnzcHhMjnzbDmCaiHprfRcoVx+7LJ5ZiWNSDvyoWvRu3588S9iV7OpJS0Trm2eZDbCcq6x9cDAOrmOut6jpeUvV37wpfwzx/jL"
    b"Ljp+dGfjyXVpcvsQ8iNrfMxoMrvEHfaFGHv9MWTz0Q2FvvkJ6ntTgvn5t1/7Xbl67trFI48bvsaWSkxsmnjj+tjZp9av1gqfuaGduJHM3Yx84fXS"
    b"vW8bh6xu+Sz6LHGaaeHo9aOF7sRLyoNUlyeXJkvSZL3QX57Fp+N/az5ZmVNXphItu3fi0A/laV0yp4cimlRv3FcunXg+krgyjvasXGIdo8rhBkEz"
    b"xefH7v+R+smX6594xf3kTzsn+XtfqI7dOBoRym/fe/r1/JH1KxNPlcpzzo142Jxxn2OIqbGXShL/8JIxO5TiO+kvfKf+6ZcXHtE76jl1hzqdulhI"
    b"Pf0k2Zq9Zj6RXS4y58c8caJBdvshdDr9bf9kzmRTL4eR65+hz6eWzYR8Du/ZrWmPm3nhYf77f8mUDl+Tp19Jne2Etafn+dUv2Mtn1hWFj+S8jXPV"
    b"0qEOEXtOmxeEmHmDmos3wKfVYxfx0/4Ld0V/9mXt6Qf78cjrs+LwaHY7Jl36Usf4yv+IfvmlJLJYT81YXLOfSkX4ltrIne1yhWvYZBkhO2X//pN/"
    b"05i3J8TtXMiRy/zZXPZpd6IcvYr/1Q2l3P6E+cp0hT60vJg0+dB6657iqmPkcwvFsCV0wCoSvjht3LiXd8LLefQaOSGQ3uU5ZO0RZ+GpPoj/p5DK"
    b"elhVJhtCorIdOrZE5i+Ooy8/Kuw8iTzPf35dodZPb6Uee5Eq9Mewa7PRtRS2GibWZpheFG2KMhuumjnFYvClCfSFJ/mlJ+tWfLGQKptCnF0V5jU2"
    b"1/QoSlBYM4K9Id1dWioIFl8oOfGibFgOQVFZQekU5heQ1IKjJJGS6RHTej9HrUylB2F+QcjR1bxapsSsVOL0bLrq0JyZxRZ5hheMtK7zHoZjfg1x"
    b"mclSn0YNlpA5z9apM2qN6fJZMSU2KwYZjVuVOhNhcdbRbJGMI4tNDY2q1RJL2bjmEbqlge6u2AU8SbZsls8xtoDSbXOerWhgVyFLZYj+MMtgQ0hJ"
    b"Zccu5AxW8am8KBcVnTGbSyrtVJb7huxXPd9WTZ2VDEPEcEYSiBxKYiAqBukCKlE5imAkWFcXVMuQBZCheIYgjw6IOUoEuS0B5ZMISlvcXfK8xesv"
    b"Xxt2F9evX1+pqma1URdSsRTJFc+dmkmkk8m56USG4PFcUdAM31Kg9Xm9XKpVKqWyLZuGInEQr4AX8WKmSBVzKNu6tObog+fffGmju3H12rWn1wyh"
    b"tjKw4xN5hUiGJk6Nx9PJyMljKZkvxhKcD64XZKXNQb+q661h2xANOzhvR7OYQKeiGYIqptKE2Lq45jnLz3797QuLa9dffPWZjukvLA/MyAzK4tmZ"
    b"p47NROOJ8SfGc0Qxj2QIzSlVVMFfXm16frW1UCuVNU73dQpDUZrOpovZRJbEspksu3R96LgrL3zj7QvDresvvvl8z/IXh4smMp/CieLME4fPReam"
    b"zp4MbG9y8ZwG7XqsSq+3sLDQrDY7nbIqmw5EMGHZPFbMRKMIVkynChjburLlm8tvfP+N7bWLz7765nNDz+lt9cVkLEsVQpPjJ45OxsLnTpwI03Qq"
    b"ScuyDWWe3fraZtOrg6ZLlgkNmAQUyRfyuXQiiYC+olixwC7e3HGNzfe+8+qFjUvPvfTKs2uO2lpfFObHk0xx6uixk6fHZ0Ig5w0LSjGBm7UqdF2p"
    b"NtfOdz2vvVi3FVVmQZ6ExsIImo2F4/lCKkNxeJFW/bWbFxbaF9/7wdu7w0vPPfvMxYYgehWzOP7UuURs6thDj5wOhefnJqbyhiMxYqm33O0sdVv9"
    b"9ZWWb9uVsogRkGSXjieiEQRFohkS5JS8AsIao9LafPHmUnP7tfde3Wp3t3Y3Fo1illbY5JkjJ8LpueNPnZ1LZPOFYo5wF9uGVl3e6NebvVaputBU"
    b"CFZTSSRXROKJApqcT4AfKdIcaNguGaJWbVZdValfe+NyxVl+6e2bg0qltbKzLMUipKMnjz85Ecskp06dmUozfDGelcr1imOXWlBo2LfKNd9QwbPK"
    b"EWghESviadCHXAGlRInAYYVVd0u+5VTKCle6/NoFWxu8+Nb1jlvpLm8uS9E4a+nI8admksl05PTxmQwpYpGEUK5VHMVq97rdluvUGtUKCNtkhcHR"
    b"TDxTwIqJUIpiikWGozndBvm1VmqWDNN1DXfjjRuusPT6O9dadqO/NBxasTnMKxePHJom0PDExORsglSYeJRr9iqKWl3strvdim60ehUmzxoSmkdz"
    b"8RiY+PFQmqIJaJUiQYaQ6lQrHlRSs+zS6ks3qmrvxbdvdg1/uNpr68lIkVfIsfufyuDp6WPHYhSO8WSGrnY7dU3rbg9q9ZpXqpVtlUYpnswhqVgc"
    b"yWdSmXSGEGWOYvRazdTLYCGq1UuGotumsXjzepUtPf3ucy3ZWlxfbcnZWFbx6DMPn0D4/PjxqVQWYzkyi7rDRV1w+4N2o1UFz1K9JBUwRUJzBSSF"
    b"IAiGxmKEyFMoZfqy4FQ8y7TrdYXzahKlDV9/ySu23/zrG30XTMDlZT81iWg2fuaho1Fo635mMkaCMDiOust9k3faCwuLC74qu906nSU5miUzqXQ8"
    b"zbLJMPirzJOMrDhVV1bdUtm3dAPa0djdp59Z1KtX3/36pm72N9cHZmIuL6nE+KHD0UJqduw0mEuyhCNUddgru6Xa4tqwaalOva5TBIFiZBHKGufo"
    b"fCSB0ZzI0JqtGvWarpdrZU/XfIcivJ2XLtls9+V3nh26RnWwtaJOncroeu7ofUei2VTs3LHxouaohbTSGy61wahu9LttHQyEY3HxOM3mESQ0m0JR"
    b"vBBLspYpgXSjVKlUbdVp1KDeqwyC8JXnrta0hWfefWe35HaW1zb98Jk4I+MnvvLIfGQuMn3idITxS3iMH2z2m7VGt9dfXfY4uVLXsTQCHsNMKhGO"
    b"ZKGseJ5QbU0Fc7RS9stgTYKkGRbX1l5+oS9ZV77z7et12ezvbLiJk2cRnpp58C8fixTTM6dOhrhKVSXZ0trFtbpX6w2XO57MCYbDxUMIVFOOJxLx"
    b"LMuhGMNrZRD7236tUbIscA9slRE6L729oZgXv/nd51qKubC6WkkePprmCqfvvfvwTDIVHj8bE6t1W1Lr69sbg7rfWh4seCwmGGIxHYvGk0ghPT2L"
    b"SQyG06qjG9WyZtagvI/slBWC1pZfe6Vvty689f1Xe4ZWWd/2w08em88j4xBYGC8kxs9ERTAnbasyOH9+bbFc6g4WfJkgBRZH03MRJJksZkMpKK/M"
    b"UZqr2zVPc+v1WslQbd/Qh2++PjS9nW9+e8c3RLm7Kk089vgUnj1+6KFHz2SZQmgqqXaXG7pRX1rfWak6XqnZK+MZlJG4TBjsighBItE0pTk6TWle"
    b"uV7WVdP2q45IkcrG119tc+bWe99/pkSS7vKKNf/wIzMoFTn0pUciGJmfn8qojcWmJduLW+cHnuI0202bBJsdKxGxuWieJjPxVJYQFTAwtFMHj4Vm"
    b"O7brqrSw/PV3+pK5/uZ71xoSwdWHpegjD0/k8NjRQ4+O5WQhOZOUGv22ozvl7tZaSZLtWsOCADRa4ZBoosAKJHQYkk0V5NKKaZswGQabIiPUrzy/"
    b"7rqD6y89PXAkxWtWyYljU5l8cvLYsfE4KaCROFNq1SzNqbW6izVDMUtVi0FJDtouFXIFUgAbE8HDEiEPRf4NieU1XRLkyualYbXc2X72Wt9V9VLL"
    b"p6JTM0k0Hz5zYiJD0/lkCtdAcKIIarXTdBVBtlywjhVQXpWoQp6AhQEaB9m6LkLUmaZBrDSvGOWl1U65snj+8ka75MBhZ9KReAHLhKZnIlmSKOSL"
    b"jObAQyLDq5YsVZZ1KMwWwIAZCie5UckX1nuh1Bcs7/G87HSWO75TH26ttDxdtcuukIunMBAuxCOJAs3TKNh6A8F71XA8S+KlQCA9kKfkAu2rwPcJ"
    b"ykZDvIQcHIbIXqcHdt3KYGPQsCTV8Uwul0iBCDCbjKUxBp7lsCpUq5aDCrcSKI8LoxovLPVyASyNF0egMCkolohOe7HhWuXFlUHT0VTLdyU0g2AU"
    b"Wcgk03DPIkBMCUurkqzb0CQNyqvzI3geB+LWAHUYqMPDwspIlVcySxXfMr16u1mxDcN2LJkhQJ5F4wWoWk1TBElDbK4IFZIDdW95NHjCqDDK7xX6"
    b"xBHYLoCOKLDOrRk21F2Gx1JgssHrYulA9Ixl9hCBIziptIcwuyVD82HwFw8dHaFuQXDCEOgZSyNpK4gLDNhxLPdhDeQDoaSPLGKNCt0BWlLa68KI"
    b"J8fdQtz9MuOej37t0c2kA1Cf8FEEs1v2XL+KzuvINUsSPyA//P7i6j+t4HsAgPyXL9z7aw7cP2tB92Cm8vtv3fIluyXRPXKUG/19NI9u0WZH5hVC"
    b"AG7ePycKkL4ivwfm3UOYjdaOoAmoGaWMfBiCeT6SCBdGSobB4hWAf4UAra2OFPC0AOEMMdnw2GjE/dUguhmeOI9084NlKlCoo0estcACYk9SD34w"
    b"gDoH35ZBD8zm8sbWWksrRqYn5+JZHHxFd6vNRs2VCSQOzX5YqBIJVrWSZykMmkNy0MQRnm1rJjQfEUgQHwdCgaBLwUoFjXBAvMnujYBS333prTeu"
    b"tvDTX7v7gWOzGUa1Su2VnYvbfTM3dfzJk/N5TrNtp1xfWFpesMnE5JmJaIEFb0FF30azJBPpebjLiQZ0CrEc3zMFIp+MpjAO7CS2oRkG6F/j0tvf"
    b"evuSH3/ws5+680iUMqvt3srG9vllHz135NEjE2mp0m41Go1ms2qy2dlTJ2fyvNXotioeJDYLaDo6H84wVrnRqoAdBLoigBQ8k6ckp1bzHRXKW7J0"
    b"oVh68e/+y98+rz/58d/83TsmOb+3sTpYu3htt8ucuuvzX3487q5d2B7UPR+SxlKnH31srGD3d3aWygpD8SKdT4Wn5ovGwspaz+OhXyRNFtIIypr1"
    b"3lJDxbPpbJESJLBj8ZrbvPqT//unT+sn/sNv/safPoHXlnZuPnfjyu7AiD78uU999TTauPjCjbWFsqWy+fD48aNnMu7yzoWNBZ3MpXMouG0ILpSW"
    b"1gcNNZ9IpNOkIjCsBGKZhq+zmUiywICNEsbjkmVrLEY0Xv/5z97uzHz2t3/zkyel4cXLl84PlwYLWuyxL93xQLS0+9LLu3UhnysW0czcZLRgLl++"
    b"3HPJ+cm5HAc1ThnFrnVbNhGbjWRZs1wxOFiWNwwBzJ8cp5fKnsYSOCVoqkCTFK5e+N6P310pPPapf/+F43S501vZvrC72pBC93/uK8ew+ubNp1cq"
    b"Eslwucj01FxMWNy5tFIWkGgsTQgshtFqqbHQdqlEKJEH8wjcKui0aYoESNBI2SpD2iOIczQJKpwyiuXYKk8QrChy2vDZV55dFScf/PLdR1NKeXF9"
    b"e2utX2Hnjx56+Gze7m3tDGuWSGYTkflQkjKbw0HL4TEwAzAMmomD2VmxBCyXRSHAXxIkeKYNwlUMJQQJBH5g9sPNmSNAKAKfNVGAJzQSC6ELgrP+"
    b"0qtXW8Xxxx86OomworV44frlFR+bePyRE3HGKDUXF1uNqk2Fx8ZCWdattRsumNMajaRTqTxrVWueHpgWQR9YSrA93ZAhDQtkiSDXlQXVhIA/hoFO"
    b"PdBaBKwWUJaTBQ/ySK0ORjEcpXavPHuhSU4dOzYWzhGcWlu7dAF0Yubk6akkzmt2baG31LSI+Px8Mk+L0HC6WimByDQNHm7QDIwBXRBGExhKQxsg"
    b"Hqw9liEzwTE2BMpC0I4C1TLB+gUReawIBkGC6s+Bhh03OuWSYI8kfqQQAOOb1oXLmxUiNjMXiiZSCFFavXxpyWezsRD038kxXm9l0PIEkJghxQIY"
    b"fJCsNqsGj+M0JLcStGi6vi0HtisQXcCAFQGyPqFtDdTthOQZJfCGAW/w0OhVUYQ9XxuwSkGkATRHkaAlKjTQ4zkoowul8nTQU7W1tT30iHQ4nErG"
    b"ojHSX97d6roiJNrGw6EUbUP1YFcTQUqAJEHnJbtaLZtgZZTpYhbCczTLVmTDNMCw4SicRjIP5VShOO7IKJwDMb4KHU+h6wlYnQM/DEkFOwLHwytg"
    b"4UGgrEBRQeg5wwvBCi9w4ugQkRebW9srNlhFspnY3GysaPc31xpgmRapbHRmNkZoXq0MTQINHiyYMQTjZZCruL4L2WnFYjFwxJAgQMiAGhE8hRPQ"
    b"zlgNDEUUOL9IGGZKKhSxD9RXoZERD8ZHGG0gQuBqCzY9WQ3EUSGsRGCgQizoNrSEEWSRoYXq6sqCK9Ega8+EZiI5vdltlkolHzy2yXAoiXLQB6fS"
    b"qDqQ0lXEULyIsYptm+ARg9ZFFIphEHgmaVDGOtjtKEjnEWAUC9FYImR70RyUUIY2LJBRBivMsKsgQwNPZuAYFYwuuMWCsCdTO9qagwwmMMaSy2DR"
    b"c0TQDpqen43kFK9Sdvx6q6oSILVGinBLU91qxQn8yCiIu4G8J+hnYwbWwgwd+C6CWQ22XGj1BvsA4ScBegUMoKLsSfAykFYVoHHgUxE4GXF7Lrmw"
    b"b0F2EfA3g7gDzs+R3W2glyyXe0ttH05zOj07HUYYCLkpdxZbjkCgKJpLJhCUN1zXtsE+BKl7aLFYKEC8E8iqoTizAjIm8CZOkpDpBjoPtdehSQsO"
    b"u8+JEL9kBC5HDB1QmtiAbgUvQA76SoPrDnh2UMcDvMdAySeagUfaAVtIDlx7WMFptcsWyIhUJh+LpAokSO5kp7FQs6BlMASxZQpgqZFV06+UwHvg"
    b"xuLFPOhp4D7teA64Rgizgg8PLYDR0y2IAINMXygMDFZWiF7SA4MpLiBAg30DDJgKLbDgahx4Y1OBMJsM86hAJxpChQP+00gDJMioRKvkQC1+DYIQ"
    b"iyREOjIilNgPPJBARk7A/JSmhMD9SQJ3DnLGINQYgngCjnlg2LDnG8GzAry3o7wo8LkJEtC9zEscuUawI3IdfGcUPY44dxwrjPSHxf2bvg/02bdH"
    b"E+HeDfslQm9wBl4QlPtW9lJUFnQfeiazYnAroIEWzK+5wFhpj28VKGbDHowIZUH8OjIQYPcQUWDERGHkUQYfkb33pANvZS6IV+EsEPeNikfsvkAd"
    b"dfTeKJZWdOi5JwfazaB1MDE4AQIQxeAagxUDriBw/EYwJSEIooPBEfd1TEaVBvi87nmAiJJ4i8wlSHv+zPtJ3l5mLnxAR0UIwBLifmo5IseNSgN7"
    b"D9oom9/7zygslw7yfm5PdWfvPWHf1Hnvgve4cUGTe+8FI7uXYXB7jMoRGXAEGeEPAF+33jvwSg5gV3tElNvevMV63Pf2gb+yp6px8MH9DHrPqmik"
    b"cysdVAf2WXbCBwfol6WX/+SMU/zVvyX+av404q8pbr9+/TLymPgrV3b4EbuLF/f/cvDu3p/3iGO8uPcZURA+YK8OPyDtsbhhMBaol4C3Rn9koSz0"
    b"QaUJfhLqSYNlDS4Zo4/e5hoP17WgdCCNCGe8zIgio4AdhBYlkEKPuGzy6Fvwfwcq0jynsJIENkXwk6PfA78BOhA88dKo46APUFbaYChTJEWdgtgn"
    b"DqRiNku4NKsQJks7FG7zmIdxTt7m0RKN20pesilJJxgDSkUTksIred1EPDnrSIRiYODH3LQjxfp5xkI8wlKzFumyWDWplVIWT2usxpAGj/ls3iNF"
    b"FfOyQi0t6xLKtWJCLVR2Q3Um3eJSppGoSUg3IjUjJSncMsINMrOYoxtJsZoRvKzo5R09XKeI7pyrIwsxtRzxpKJFs6bIyjylGhlTjXdy2Mq41plo"
    b"GOEmStYzlpF0tJyh5jUna5qJBpXvxJT6Oac7Z/rhphwrk2QrwXTnTTfvYjrHOAWdoy1S4ElLpjSUq2cFK++LmKgKuSqbaSFyaWZRmVjFYx2cdHhG"
    b"A7cKb5CRNTLa5oumisocZ2R8N6LbWbkUlappi6NrIX4QEWtzWi8paYmVfKF/tuLPNISCT2CDZGg7n++mOZtyyIKrJr3ymYY1v4JlDdqQcaaSkerz"
    b"npsskVgnKtQQU8dyi1To/Kw8eGi59fAmM345ntpE8FZcXD1przze106vMrk6irVzmdVUen2SW5synYIFdn4232DntlLJzRjnEQrhMEjFRKgmlmsw"
    b"RZAxI2o5oYK0JLucKayEVD/ps7GmMtM2p1s2UsHTLbTYjahLJ4zVGCNzDqYoCdcPS8tzeCtdKhJLk9bwjNE81/YnHQav81mDzfs05eK0Sdl6Vhc0"
    b"0AOkWyw2EdHL8Y10vkkLatHhiEax4HOo7sVUK9cgUZXQVYJxMcZFFbto8LlOHuukFDfDK6yFFjtE1oVTkbAo2srWhHBbKHi4pPEi4YAoGy9jhI15"
    b"ZLJPJ5t4rkHEelpRSy1Icx2iqAl2VnKTus8VsQqe93hKtlGyTZESW8lqXqiipy2Jkymmgse6Qq5ECCpjkZQqo1I9LNRSvp6FSS5L2zR4MMgqSJmL"
    b"FfC4sBxTQtnGvOIiDi7WYoJBGaRJyrVZs5bUaMZH2BrBmwWphjC1rM5k6xRjMazO530lY1NkGRVMWuQ1kSNVE3FEpMbnLRNhfVyUcK9I1RN6JSG6"
    b"OKtTOoXWCLRCEp6E8TrLKjyYnFZRNnBJYlWOl0leExgQRIFQl9FUSgBZnWSAWJBjRAFKwuKMCoI8Bu7snMwxIEmjGUVjOB0kbHBpYQRDosDnKHC7"
    b"QDwIkiAapMW8qIK0FKwisNIB5pIQ0ADB/wJZvaSCcJcRZBhcghE1REHlWfAJlpbgisUqIsOBoAWkRSB1ZWGMKEt8kI7DBAvSdCQhCJ1kESRr0KiK"
    b"PQhGWMhXlEXIqgH/BCmZonDcyDBbkvaXeXDdmiGJGrR8BpmKFhReJMibFQMDFJgHBjE3uPTAYZIbqR3A9RqWAqC0FlTS18t1z671FtvNVmuhUwcJ"
    b"aQn6uoAVD8cpEiQiORRHkSyGY8XA2IqBB2jQrVbWNOj1qUGBMN1qLLX85trW8mJ7cXmpXfNtz1NpEiRThWQiC4XAUpl8IZ1GGSiSyCmGxEEZFE01"
    b"PUszLF2xTHB9qtFYLLmNlbWlTr2z3G/4JccwFLZQIIpIPJrIIPFYIlfMFnCC4sEWA2lZo1KoralOSQMjArIUipGV2qCmlc/vDHut9sr5fsmyy55G"
    b"Z7M4kYnMz8eRNNSyxfFCkVItcBFOueRbtlvyXUvWbANsIjSvUHlcbq02JX/36s7aQn3zmTVo8+SWmEgsm0fCJ4+H8vHxiWieIgqoZJtu1bOqvU7N"
    b"thodDyTDiiqgRYbKFbAsWt9dELwLL93c7vauPn+hW3c1yxUTY2PRfOiR+0/F4+Mnp1JFjORkRasudTx3YX1Qccu1ui9zgsxhKFZIZclCPN++OrC8"
    b"3dffembQu/TClX7dIClNCj3+6NnY3CN3H56ci0VmE6Ts1yy1dX5nve4PLq96FhSLpvPFfDpPpCdCGJbLFKov3qzXrr/3zbeurqxevn6+hodjNDN1"
    b"95ceHZ8+ce89J9NoMZdjS0uri/XG8MqlpUqt3W67LNTrxVPhdD6bSmey+QKlDF64trJ5843vfOv60uLmzrKVOHsunjh9/xf+8ujMxJEnzsQlV+H0"
    b"5vLubq/dX93YaKuK46o0mk7k8HwsHE2TVD6DUpy/+9bLOzsvfOtvv321s9Dvt6XZJx4+NjVx35999tFQfPLUuaK9sNjwa+vXr28teNWVlTLI70mZ"
    b"S4XiKQQn0tEsLStMNssY5fPvvL678/y7//H7V2tefaHJjt1/z2MTYw98/rP3x+jMfBJzty4u1VtL29d36rJSrttUJpOFszuWLHASUywKliUwIBW1"
    b"L3zvW1c2rrz+o29uuRpP8eT0X/3pHSfCp+++83BG801RqQ6v3Fy3tdawX6YTOVEk0Vw8xRiGUMhLlbJEEDys2JCZrHbt7765vvbCez/+6fMtAeV8"
    b"beyT/+aLx8ZPPfTl+6N6Z+DR+vZrr543KKvXc9DwTJxS+cx8VGg2TI6WKg1Xo5G8oDHZWJS9+JMfXt+4/OZP/8sbVTRPC9TEp37nzx4dmzx+96F0"
    b"dX27b7q7rzy/CbYfxVSLMyfP5jQxlynKzU6jYqlmuWrhCQRMsnwsigjbf/eLly48897f/cNrDSoNpvDkp3/r9+8cS0w88lTK237u2oLXvfL8lXo2"
    b"UiBIInr8RIQyXZXhKqsb/ZIsG4ZEI6GZaBFHkil65x/+2zeeu/n6j3769jJ65mw8O37Hv/q9O8+m0/Oz2dLua6+uu97ShU07OTkVRvLpubF5tt5r"
    b"20ZzZaVXg8ZtJJGaPD1XwFGwve3+5P/62TvP3Hjn+y+3s0cfOTlz9r6P/8Hnx1mFzFOVi2+9fbGimPWunz5++HQEJbORGNPc3un41VanV+Vz0blY"
    b"MTd7di7HmI5iNK/8+H/84tXttWsvX/Kjh+56fHLuxFc+c2/IXKhqgrN285kNlyhyuloYf/JUgpE4glTqq1vL4OH1qh6TDIXi2TzU0WLtqmf4O9/5"
    b"xQ9e2FrdurBZx47f98hUcubhv3pohitVfVWqbF09XyMRShHJ1ORYCFUslaKd3rDfcHRNUTUqMRfJ4HgOwXnF9MvllVe/+503LiytXdhscTOHnxgL"
    b"h8cee/h0wW5UTdlsra13tEKywLJYfHIyyZqeraruwgA86RwsXGCpcBQh4Hm3qHuV2uD662++cGllMBwsmMjY8bOhdGLy5HhSqLQrqqSXOl0HT8YR"
    b"gsEyiWRRqdQ9XTHKjaolghWLZslCBnYK8s81w1+6+vzz188PhyvDnoeFzk1Fs6n5qakoYZZLliRa1aoN1eDAfMDzSJEzPN+FQrtl3+ADx08cSpfx"
    b"kMSlanZr5+ZzT28PlobLvZqQnJmNIoVUaC6GKhDwIUqG50h4Jong4GvFIg0Wbt82Tdt1IA2Xgi72FBQ2gkpAil5ZuXTl4kav01vqty0sEU8XCSwd"
    b"i2cZ07dAUMJrIHrLp6DGHxQy4lTHD+wJTVMTWWgGB3V1A98sVVa8xfWtzeWF1kJ3ccHjirkiyVBFJJMlFSjGTDKQxkpmkTxGshBKwSuWY8KbaMDK"
    b"DUMFdQvoXA9PG+3G4mDYb7fAytgsaRBdC75ThFpUMiQBQvwGR2GFAkqQwZmkECgsweKhBolvLD+qPgRW6la51el2WoGGctmSg8ITZDjC8xqBG+3d"
    b"DDRsxMGQQVFOMNDwSDEwOJNGzqyj4omimSUox1xvtKBfGiwcwjIqNDUNyksjeElgQ40H0sU4SbPcnnbSSNBzz+0Z/FV3SlUoodwEF9moghseMAml"
    b"PRmlQDSUgeRPqH2MYdhIkXnEMuRu98OGgsWG4/klP9BlroJt1LED+21YnlT3aX9cwAYkgxeBB1rKo9ZAp5k9TmBQ0FEDhmegzOx7Iy1ly4RnwvAV"
    b"uNFKB05k+6rKzPuUlZmRovJI00sL3HADP3DTMAIDUz1QVw7UmQ/sq4P60YEg8+3yzPsiyyMB1UA3GrY0EliFN31Ef36/5zW3xzNkuduaOJB3EvbE"
    b"WDXYNdjKntTzflsfbuz9es8HptzBiMn7HdODDt1Sjd5vS7yN0zgC03yoQ/tFN6hlvddY0MptbSkH/TqAEnAfaug2G++A83nQlrb3GrV0q2wsfNQ1"
    b"flg5Wg6Ys+qIgbr/GtmeH4haf0S3PqRlvWdZvtfYB9q5vSXhHzFZvl3ga6+xg9eBzPY/rrP9QSaotC+y/X6t7o8Qyv5Hha3fLxT2YbXtf0wo+1cS"
    b"tv5f07j+Z2vo169fv/6/UZW9TYr7/WX7jzpbEPc/eTu/fR8yyN86gOAP9tfA5DNQ5ry1Vh58HZ5CjXi1wp4sZgDRCuyxhRHuaQ+ptc+H3/9zINLI"
    b"jQ5i939P3Dtzed/5yKiGzPMfuCL+faiy210F9xBjBzJmo/Neec/J8+BaA1H/0clZQO3l938tOKjeOycMugvPJqGEObykANAb7MXi3uHVqKQSVFGg"
    b"dSEXOMMGVxsIDfAjw/DgXG8PrsbfGgZ5pAcAr1wenUvtxUp7xqNB+VoS9w7PYElk/3watsUHRW14ERK/d5dEaa+De07l/P4wy8Ft+X/Ye88uy87r"
    b"TOwPjGUvL49nLFlr7JFlJY5FCaQYBEYQBEBkdKNzqKqueOvmcHLO5+Yc6lbuqs650cggCIKZYAApBkV6qNHSWv4wyz/Be+/3nFtVDYCSHMZfWKvR"
    b"3aiu8973vHGHZz+PSvydmJ7VI95Nyq+hkRDNsMki5RQ4IuMQk7YscUomhU7tTjrKvuJ8IXYEk+n04ZZlTOY4+k/fo4SwWL6M6SlEdd1MA1KP13Oc"
    b"VoxD/CT6qLGUm0XZS8z3WgwPpGoIzInF2dlQRGq9uh6vM32yAiLd2Kg2nBYZU5TEt6ARYJlPslXoWqSXVKPZoZeLUoDx+jUY8EaPpC0n4xPJbzAO"
    b"CNPcW8wmW3BGxEHKlgzbdVHS0WRbiMylvbvL2FtAsWUbqdOy142Xh7mPs0Hft/sn/KN6/DaU9mVTFb8ay1fjIyxpHierrTj1eoAdlX3HisSR0bqk"
    b"NYavHb+cHZGOEAnJ3go02FlAUsl2rPmrxq9jRhLDWtxNna2LaAjiYYtHxCAJ6krZd0ykMkI/xo1JU0jfWI/HTI9SuuYeZQcuT8uvtPrDXt2Tc4uz"
    b"84mijpxJ7Yop5JYTyRyveRWSkALPL1K8RkyRNZlrJ6g0Ot1W1VEKyaVEuqR61UaD0eCAnyYjlxuh581YjnqSEmMdcMqtwdrGuO2U5k8cPjqVNppr"
    b"Oztrbbu0NDN1LsmZ1e5o1GuGOhbZlQQViZBIbZvx2jqm4VS765eu7I7czPFHP/v5p2bV3uV7L9/arAmLJ58/Pp2Sgs7KeNStOapQKvEywg2YG2hX"
    b"2oNht2bLWnlw8d6rt4b84Qd+69/87mcXe6//9O9/8d1rleXnHvrMw4cX5HJ/bW2ATjbhUi25kJw7N5/kg/7mhUvnBwG/OJ3Qh3e//e7XL+nP/Yd/"
    b"/Ru//eBi5+Uf/e3P3r5Yzpx4+snDUynFr7fb4EFbETutKhISRbX9SqNVCxxdKHHO2t23f/i9l7qJh/6X//Zf/8GjuZVXf/AX77y+7eenjx05PpPi"
    b"Db9Sr1fKqFMNg69KfAneRtIdVCGq+LYhc5zob7707Z+8+1o/8bl/91/91//+oczw5R/+1Y++crlRmj7y7KFTC3nNr9br9VoQ0ckoIlcs8aiKVC5X"
    b"amXX1KFV0d948Ts//YuvjDNf+Pe/8a9++9OLrRe+95c//cbNnrJw9Omnnz+b5J1Gb9DvNiuuockYyM7nS5IBi6SF/F6IsSogM3J997Xv/fRHb67m"
    b"vvi7/81v/LtPLzTvfPcnP3r7WltaOHHo0InZjOTU2ihshGLnBLiBxUVIE6RCRhELdH0ls75972vvfOflYf6JD/3mv/2DR1Lde99+97uvbnrZs88f"
    b"OnYuI7m1dqdVr/pEMUU8gIxxywvK5cC1NIkHp1fW7ObW7Te/9Y0XOsmHf+c3/tX/9MXSzjv/+J9/+fU1/sinHvjYI2e5yuqFC1ujpm8gIgnljIqI"
    b"RFbdxnBjc9wJpOWzJ09OIyZvY+fqCy+/fO9qXzz2yd/5t7/9kWP2zR//4//xN18eZJ76+Ic/8oUzQn3j0tWLa+3QUkRw4Au5bCZblKxyZ2V13K9b"
    b"3PLs1MxiXg27tCar7dHmhYtrYebwg3/4ex99pjB+66/+099+c1c78ekP//GDhzLh+vU717a6vgw7iZewOCifzfF60BptrA9qFpeYPjuzVNDL3ZWV"
    b"QTs0Ja2+sn39zoVG7vCn/uB3HnimtPHWz//hb9/eVE589k8+/Lnj+fLG9ZsXV5uOWCwKcCyoEpdLZ0ta0Bxtrvfqdilxbno2UTQqHRTPCE2hiDDf"
    b"q3fvbIfJZz/xh3/0mZPq+a/97K9/+NKQO/q5jz/4xDRX27x0YbNftVAjENMxUj6dgQb99nh11K8ZxcT83EKKONo7bVguksALznD74s3rq07iuc8+"
    b"8JFHprSt17/zw2/f6Yunn3zoc0/Pcv5g8/xau+qrFFpRFQkR4aLuNvqjYQeBuImFREFU/WazjrIKsiyLklEdb164fqFnJZ9/+JMPPjmtrt796re/"
    b"emuoLhx59NHnz+Us6A68kAsLhCwemSNZEBN5qToNX+WyqRQqR/i4kzyqF4KzLeivbOxu993C9DNfePjZqVLj0suvv3p7zclOHX7myExKqfb6/V7d"
    b"NzEDZFi6InHFQkHA8tx2uxmaMnQ8UxRVO6xWkLIdVycyjHRXYMxGZWH20CMPPX4yG27cev21W1t1gc6+ZcGtd3rtWuiwC9+AKYK+crIV1LsdOFQ1"
    b"vpBFqjhioApQ30AlvRA97PTHO+eHNSVx8slHnjyWMHuX7r1050LXQm76s/M5NaihWpvH8HMW27hFQXUr9WarHsCJVMoX4e4wib8N8WbMptLtcqO3"
    b"tjZqutziiUPPn5jjgv725Utbg7KWX04kknlJZzEuBzccvqdQQJIsGUcTThrc3CjfFSnlIBLWgwMcYZBwZLRH42HLE5NTx0+eXeTc1sr66qjlGyLK"
    b"hyHdJjLdqU5YRxUBFL7JwJ6E04pxgNH1SqcY8rmriDUsh4jfVEy/Chdat2LySdhtSwXVowsKjgO6ylXYRhmUzAnqcHbUPANZREXC1pFt5YWVaiWw"
    b"NSyZR644VsyEB7cbomxZI7SkYiaZTBcE/EcPOUMpiIcrCwGGmu0xESBmsSmygBFBDa5lVDmzmG2DYT4Zdg2MiE8toFpbYKsw4TAxis4MJWRqIzo4"
    b"uLGQAM1i1VUOEbprVJghMzvBsiMudarrUGL/w7LhzIf7OLThRIVbT6IjEm5lJDlluFIWdVMQWoqcboyBUKPRQNU1wnyzMBSDpLFIH4YMw1oDA8Ow"
    b"nCRSyREIkE7M8wiMRtMFIaqiRAT+cZzGYrzzaPAwFJptT6KVGJSFhWIHKGaEpRJkMFNoFaVMogAWkdyrCvHqRwzqBBC2jEkUavL+kR0e8Y0xwkKU"
    b"raOgE5yBjEwxgqtZscOwR72/L4qzZ/zt9yVjb4zEBOz9bzP5J2Niv+qTANl7iNg/KEJjMhI3K6bHv4+JbBJI0n61+tr7RICsPWG698aDfoU83T+f"
    b"wey/DEfWr7/+ixW06RMm9D0wG0LDDIpk4H4xNYNKRXTyYU3wI8lL0gifRig2G10uTbHtCMCG2XgCr7IHEaOhmrZOvqdlI9m5jCTSOiJE8BnV0VVX"
    b"V/F6RE9No/iFo0uuLZqObFmC6yu6apuIY9N1V5NdeFizfFlBsInmKpKPgDlLlU1fkzxTNj1JDcFtUh1NccDBkOCvpi3ZphAYAvg99FK66ZDPCv+j"
    b"QNsOweg115bhKd2VbV0MoTFdM+FtVAt/SifqMNWGDsMwaPDitiSXbRGRJzK8FRyOFHuxFccWHTjaOSNUoSH4liMZrmaqliMixE5TEWznwYvgsDum"
    b"YAR4QPmSHMAII+O26pqc7/Ao/8FLNYs3HFtWPBxGTbADFV7B46wyOPKi5Wu2Ivi67qmmJaqhKyEORzeJcFZFuuuS42kW/BwYiEgApyKFtgpdVDQH"
    b"QTCGQT6uQ5T1imUrtgW3Ca4MVUPgCwyLYnq6Ypqq6SsyktlrYB6haLgCo2A5MnQZBp3VSdM6Uk34ANuGGcAYFEwyrA8YM4lCLhhggs/UFVeXEBiP"
    b"p7RiuPAsOrb4k3gpWR4ykPrw0QhixMUD9xCuELzToAn4vgUrwaDeG6pK/Ha0HGGlIgrSspCtFl4K6z0MFtjCPyg6Ai3SJUvLW6d7jTx/fBSr0nWZ"
    b"wmCku6KrVB5CvYYhxT1gM7vDIHS+y/40GLodjUeTbR8KquhxbTr+iT9C0TKTQZYMhBbhFLgOte1Q1MawqWobBddRyMg3Ucmm7DtIaRu4SMWO9LwK"
    b"RvbgLlYpIYg3HpiOBktTWVQmilpJDIJvUKUXU4QBhwxWnRNWy5jRLlfBS8SaFBurAvD6xIiAJuPvZItS5Y5JRe2OzS4upjSjMQZSVUZqHNgmKKUV"
    b"OE5QqdUCcOHD0NUkrOXCfLOEkBiwvKBFhawP7BxYSZRxI/VCPIHinKEsq3Y5gMUKxllgO0hdiy0GZV/DInsD3H5kdwdrTtSoclWnSnd8C7QiXXSo"
    b"KQhLQRisQQKzwkaKBCNoNMs2StLVQ1gbftnXRQkhuDzaiwqajYqBQVI0TLCmyWOAMQwSMMsAea0VbFGxggDWUlBvVsH7Rr1xlGcIfeRNhsMKnV1J"
    b"lQV8d4qNYZAFxhBZXgOX3psOM3JyyZw2XB9WuV9vVT0U2mogBMCFTmPKXMNIB7LjilhdSGE5tLudSEOJpblYRFdTWPZWNYOKC+01Oo3A88Nas+bi"
    b"kekb2CUFvINikZNhVrASl4WOPOSfdYlqF9chGboKAQPAKlXsctUzDL/R61RcF+zsBkw5rEQTZgE6hr4S2Lg40ghJwB65AdYJUYN2FCYlA0+h361y"
    b"PbRNr97rQfeQAgErymB9UKURx2POvcQTFYOGclAwsfASIWwCh60XmlqKDWC6Gnm2YHvUOl1kKQ+r4G9R9F5Gv78IHRQxhS+prJCPWMp9mgkaO4vB"
    b"B6hn0DXdQ94PO2y0GtUyZrqZ6hJ4PQoWERY5zLiLke1OmsWRRHEEMyBDkxLqOAuwZxEawexqlnlH3xIhAAwTIJJJjperHaVRI6HiuBIkzqZriI3A"
    b"Jij5TpVNLNpKwxB/yZFWU5zrneRA97RQaJ1YcaI1IiOO08j7kvcs477HoHt/FnQf+4K9P+V6MPf7QTly432M4/ekbw+ItL5fYx+Ut32f1K35noz0"
    b"fpko/V+UbP0gk/qfNqP3NfhPqdv8+uv/16zkJMmzNyt7zuJ7J3uSPzD3Z/gOJCkmzU7qt+ISsT3+bGMvaTBhjTCifEZUTWYcVEs7QHF9QCL5fvdq"
    b"P4LjPrfw/ShVIkBGDOzRJrWFBzb2fR8eVcbZyGqP+COMalEtHzKdY/ZCYXkdg5FOyCyywdx9hKTE8QBCLyF5O6ZBNKKtz8PZi4xwjOwdrW1FYU/b"
    b"eAYTIAlroU0648sUGUfNTEUo5jLpdCZX5JF2giBLNjOemI4fMs6XKZJDMDIdMyB1JIlvVMCu5fJpDIxlCpiqCDDYgKwaEuoOEP4uqFShnxibpvSq"
    b"Zrrs6WY9dHQs/l5OLKeRBIMiFWUWQaPACv5omT3sWcyYw9xNvd3rdzuN0Fb5bHJpfmEpiUEyD4YDbTZdFjGMJWLYjNBi1bKP9Pk83Osa3FrdwcoY"
    b"0yuGkFuanZmemU8VJLCk2t1Oq+pbCpfPZjIFHq5MRE53240ykuPns9mCoLm1/urWzs7WuB2o+cWzJ44eO3UOo73dldXxqFOxpXxycX5hOS+aYXsw"
    b"XlsddaoYxEth2FC2a6PtS9dvXttZbRq5uePPPPnUcycXilZjZWt3Z3NYt3gESk7NpSW3Cd+6cH6tVzG41PzMzOxiRnQbK7vXb92+eXm97XKLpw8/"
    b"9fShE7M51BTYPr/er9l8auHc9OxyQQ07KxuofVCzkXthbn45y+the2Xr0tWrl3ZW276cnTtz/OjxswtZ2Wv0V8bDNrI0LM3PL6ZKetAcrq6tDluB"
    b"IeaS0OksB1Zco7eyvr27e35zpQVvvXD25LFjZ+ahR/XuYATGCQxjKpnOg4dW7w4HvVbVUYVCNpNFbQewOMuNNiIcd3e3Rk1HQFa9I8dnkpxVbWMC"
    b"LjClIgvvBtUm6rEGUd20wNB/dljvb1y8dvPGpfWWmZ06/MSjXzp0NqVUB+vbWystH/NvS6m8ZJcbnV6nUQULFo0GgSwLRYW+D7evwqhdGAXC/NEn"
    b"Hn3s6ZMJwe+ubm6stEOdy6Wh32BK12AfhO6ENYuZRYIetlYv37n3wo3tlp46+fRjjz5xZLZowQoYD9oVRxPZArVRZhIPCxstTc8hLfJCntPL3c2r"
    b"d+7e2B343MLJw4eOnEItV3AnYHsEAYvn4q5FiWnTrcAyrYU2FsEXiiVBdRrDjcu3bl45PwjExJmjh4+cmF7mwINA+j8aJluHgUunszDuXqWBCSHU"
    b"cMDmYOnDZ69dunX72vkerpVjx05MLaRL4Bi4YbXR7sLOQY3WbCqVRXlSFOKMDhGw3uB5JexuXLl5/cK4quYTc+dm5xcXl5IZTJoM4dVbZZu2Nkeh"
    b"YpT8aDZRKkLBVAfPCVrQ2bh888bFcQWVdaem4WtmLlkyqyjIOmpXUBwUo9HpbEEE56CFL4O2KMv0iF5v69rta9s9XynBPkwvz589M72YN6r98Uqv"
    b"WcE0nq3BpoeVqbmVWiVEFCLqrgoF2LRadbRz6cJGv+4h921x+dyZU2cXC5pfJZwoWJhVT+NymJ0yqMYFI/ihZ8h8EXNNTq07WttYW+k1UHI+k5if"
    b"nVtM0ZkWwjGCsVlaXVGCGc9EplqKNf2CZMAm29hcW+m3YRnqpdTC7NzCcrYIPp3lgX8GT2PgOfJlDCbGguFypBDiBc1vDEYjeBZ66hvw4YtLqVwJ"
    b"KdNssIzrJGxM+RQ8wyh+zixllvGWjbDRgXmFr3bd13k4rHL4VaQDmeDCEwVVk/wsHDQSqWEGPc1is0XLCLN4XKmQy6Eaic5Anw6lXVRmh1vMIqas"
    b"LIWO4ZzFi6yGR21AP4qpWg4teNIiiS5HdaLgajvsJqPgvWlTGiPEZVhmOGMSl4Uv/F2JMLKath+6OzGC4Q/mN7LfYxOdBcQZIHYfsla/DwoZoUfv"
    b"t8sn4M77oswfCICM9Tze3/D9Jwxe630Qiu9Ve/2nTe9/Vv34nullHrTljD3p1rg+17zPVJs8xqI1GP20KByKUZ1J87r5HhEH0o7U6J+o+pZKgal2"
    b"N6q1xb/i/5HOHLhxsmUpFEWlnJCKVcAYZMVgnIWVugbG4BT8IVN1FdMWfU11kAbbVG0Mg3qK4ZIQA/sgDQOYGD6zNc2FZzRbZQAkjUKbtuwYqk0F"
    b"v7CewXSxLE13NIxy2oqFnVHhPDGoFBmL/UTbETG+ibFGCgXDflZ0VzZc0fDgjJcdU/QN2dUUz5A8HX7Jnqp6GGA1PNS2dBzeN1RHsh3ZMmXPFFxb"
    b"gJ8rw5XDuV4J/jkwuVBVAkV3FKxbxh+VbEt2MJarefAWqg7vbSkYaWWF1TSCFtZKqxSyxIGGobRU9loYPDMo4olxTxaW1m2aLiv6R/r3PWQd8kRG"
    b"wW/2J2K5zCiuB9alTVWFGOMzWEW2bkYhcTP6KxV9QxcMhi6K/c143+0jVjR0hrmz6aQiLH+UN4vgTQz9pKmTdNm+bFJkUdtB6CGnUqUchJVqSMB7"
    b"yuqyyoe9IyXO5ukqRTpZoQJ8lhNWAjesIX9ZWMHT2SY5cSQJkiVFpfgGXAAsiUkEIIiZs3AEyQ233Uq94gfNTqOMRmvZs5EjRccMvIKKjQoCM2QZ"
    b"OWHwf1jsBkNElmHhAWbZfqtd8SvtXqfql2tkkcCoaAIvG5oAZoIqglXLKhtkIg4yHFgQduhTLhopTPxmv+aGrV6v4diVRtlSZcU05UJBkMHEL1AL"
    b"nKypJCyFn46BKOh3GDioWuXbhtMa1l2/3hs0HCuoll2V41RTzqdzvCLls0UYOwkrJjFRQer1puvT52KsBQwgS7drnbrrVpqdumdafgj3bYHXdC6V"
    b"LMoKXyiIuFAVzcGIkelVQlhGru/RooJtq+JCDhu1wK91ei1kCK6GFnygqnLpVF4QS7k8jz2XVTfED/TBp2D4elyA6P9BE2bQafp+o9vvVx23Ug0M"
    b"uN0luZROpguSVMyXFNvBuD2FymyvjBWqFC+m2DpyxVmVfjdwUaquasOi8s1SKs3JpeTCMr5DSVAcGC9Ybo06la0GcEwQ1BKDohZSxHrNQbcSNoar"
    b"gzJsLM+R0kuJHM+ll1PISqsoFryib1nw2WA2wQ1NsWrHtVQFY4pgfOr11dVGUOuvr7cxg+BY/OL0YlERUksZ2Q3h6DDLrVZZk4ygbMsClntauizb"
    b"lQD7AA4Q9KGytt4ul1vjjZ4r8bJpcgtnZ7OilE9kJLeCcc+w2SqbkuIGtirwWMkMa9EKwNdBojEYdCUYgV8R1obrg1Au8qoupmamErwqFnKc3WhV"
    b"XcurNuq+IiimA9Ykrzk+PItIBQdfBwZCsrtro1al2lkZNMxSjleV/NzUQk424KeNsNWt2mAZ1UKN4yTYYiIakwEy/oJlZCFLFmwxq94fdJr1Zq/X"
    b"9KR8QRCLy3MLqZIGpqoG/kcrxGC2b4olmBUddqlqB2Vcy57vmkw/zWn2uq1mvdXr1l2pUOCFYnJ+IcWpyE3mVtvtKvFsWTCvGDEHb9n0Qp8K7pBs"
    b"Fg0Yu97tNBvUgqdyJV4A2w7pfBHLaJebLXBiaf2I6O0iNMWwUc7eYSYX7FYF9gQa7a1utwFOR6FYLGSTiRTsBQxAgouKwVi0gNGCxpyOzjAJZMwY"
    b"CHhQHNgP4Im2OuD0Gjw6+vl0Cn0uNMX8EAnmiRaJUvt4lDpMQ88iOAKK11lwrPQ6TUTqgL9XzOWLRbASi6LukCVJJJMqnY9onpKJR9pqZOApWEhn"
    b"V7sDmAzsRN0D67yAhdzwOwJooiKbKGLAMhjUgocgyDhnYVVaCD8Cb6OCDggy8GMcm1AOrhOhcCk2j+KPURGPw8ATrHAL3EHwf1C803fJ0cJ4h8LA"
    b"zrGJy053MlPjuO2eCJ2JqQ2KCJDxTK6mRNJ9USQrVpLTotopCkebe/xABkJA0JzHGaYJZvJ0kyiTzlpgNMKsxI8kK40JftakFFAl9BwWnUY2Y2rB"
    b"iE1OlfoQwXtZCsi2zD2QAbVQhzvOZnAbRNsIKCVsTIAcdOOoDKJu7XuPCF8LNjc4Rej00UXMBEHpLShCs9cHw5q0gFM0ka6DYahQAxY1QFKEGHli"
    b"eYe4AUnRGMj9/Ruoxg1Yk1EwD/bgQAPugQbs/Q3AY0rUgMmyMsT2ijicqAE65eOZIGosGwNTkx6YlHNAtsJYIlHfC4BF2JFJAyye76LrDAuBZQbw"
    b"pyNgTfQ8A8AxF8gktweTWhEpF6oc4s6FdeCy7AOaKGwtMrYFjWW+JLYQWLyRHDlWEcaEJhmyhxY5pfEUxtjAXB9iy5PjhIdBAUs7Iqm2kcg2xOeZ"
    b"g2jH2Swt8tS06PMp/qixeoc448DcJfx8RIF5kSyrPomf0CZkDcSPx+DuyOfCdlgP2Od7lBoi8w7NKmXSUtxAJK9osgoDi5lcFENlz7OkHMN7RyOg"
    b"6XFX1MgZjOmII1uUCl0JukUNRAuU7XV2XkRjsZft0SM3aeLxUdgH3XE3yl3FtSpa5HaqB1rQ9ikushaIdHivcJGtkKiJuIBSZfQb75dxYkUb1AYV"
    b"ZXoHXiQeiWhSlf1tTPzPyVfcSBxdiOtV99bTB7QR548mZ8W+Vpx9reytr9gpV/d75QezURbTffUnI8tmd9/yOlDyuidsaUWrY9KrSUMUdmB54Hid"
    b"Rsskep9IoHOv7nLvvRj9XKRFG/eJNcXuyP1N6THr374u2VFTE1+ddnCwV3A8SS3GQX+mYboXR5hM+AEYW5x2sd2oxpeVHEfJfZXllBVNj/AIk9wI"
    b"W4DRdj6I+KMUDJ5vFPX3mSJtTASjRu3FCqcH2rP2tbe/xozVInt0ZEOT2E2XIvrkS0XqrdFS0/Q4F2PF8McICThJrmixYgDex3ij1zA2SHIKBJyU"
    b"Cd+psLqT6EqKCAzjiyRi82MjbOzV67AaLLANh+NRrxHCHBsk6o0ZCiMie0QRYKo8UXWaClrxGPtlVKRqxAzpRNluIh5HRCj6Wu3x1u72sIrcx9lM"
    b"OpVM5WWn3u22awE5MFjrD+a2Qz4sQX6ZSLEMzhpFzGym60subFwfh+VQmu53t65cO98xcwuz84lkMpkumo3VnZ3Vhi2SyZgD9wkM736vWbaRPUck"
    b"ZWjdLdeqnoGEr8gZBJY3mp9YbqJQrRfV+VhubXzx2uXVoDR/+vT0PFivSjjYuXJpvaHllhYWl9OI+K90Vsb9mi2hdYnRP80p15vwWgrWOZBYg2lH"
    b"ZL3KhJHSwZVqhOMrNy/1taVTx04vpAuc7HbPX0U96sTUmdkEiqlX2qPVccfjk4tL6aJsOgiJaNZ8g8+RZDGDBSDrqsghUbrDwLjEygneUG3rxq3d"
    b"Jj938uTMcq7A6dXxxSvnO0Z6+sxsMi+CWdkajIYthwgheM3CdFetVnY1mKOihNQWHsYXHYTq8Fjeg9QLJl25BCRx2+dhbPzszJmzc8uwTPz++auX"
    b"xkFpcXpqPl2UTIqcd0M1u7SwnJfA+AIjtFHHzAl0ngGqcc/CQJHAs03xD4w9yEzUmLXvZs+dmZpPQo+8/u7ViyO/lJg9B6PFK259uL4K7eeRVVeU"
    b"VdNvtNt1X+PzyKgLq9nxy5XQNWQeeX9j29gxZJGhieEbje3rl4dmem52KZ3JZAt6Z/f6xaHPp5PLKWSV1esrG/AJOvgeBcxuoLQ5cuGiApXEY2WR"
    b"D5YMxvYJ+yNjXsSHrYOmOTvm7eb21QsDO5dIJNOppcWU2tm9ujMIdVksZuA9knKIyiHVwDMVPpdMZnkjwKA9MvRrYglj0QyTjY6ZJgkSmaZUCYbU"
    b"sajdYVVXL5wf+ArP5VOLs7MJoTLeHHeRm1nNLc3NJQq6X6nWYGSqjsIXYOhFTEWCHVxGZ0LkWWCfYFcOFevRMiWmVbKSNT0cbW92Xfg0sZCcPbdU"
    b"Qk2yer3ZabpCJrGUKgiKZvq1drcJbrSCNMElXkSJ+zKYWRT+h6HiWfIAbxCXeGSjnYHkxU5tdWez68EgSvnFmZmlktNoNxvN3qDty7k0ZntgbdsV"
    b"1JeqYAYI/J98ASuifErPYjJCjFJnTKcA7HsDo09ImQynm1Mb75wf1eB9lEIC1n5G8SvlGhx0AySTLmAOGCuAYEjAxakgDzePYCNYQrglMGfg4DkR"
    b"QfBJRQErJyirizC3YLi1NaqHYWiLy9NnZ1McnClOfbg2apfhM1Wkj8lyio4grjYWJ+AK5xnrs67bAbiF7HZGVJhMeuo0GfgtOJac5mjUqVWb7apR"
    b"hGWZhROtIDqNTrMCN0DV0wnIhKgozUWbEGzjwNYwWkd+tY53uYPSBkQ0S749hRNhgsud4aDX6fZaFUvCzEcWQzUaarmHjVYNSYtNWHLFAo/0HxrG"
    b"GHzKOlkq3oQSuJBE2Y7mE8McYcRQ1r16q16rt7FmBgt0JS6XyhR5OMwlJBzDBH7gksemYAkWeRl4PuIid1gyUlXIA4r4XbCEF3qE79vE8hCCtMkc"
    b"4q0EhPrhZQaHh8XuRYNCEZaumeRcWxGKkNHuEnRRxWAwHMEebIGwjBsDMV+Y5cL4JJZfKBj01IhQm+BuWiRNZBHfsE0wOJRFJsZgAkOiE6DZIVxd"
    b"frVRL6OBH9C/s1CICl4aDBZxPRuRlBD2E5Gf2BJDZqJzhrPOIIq6jQg+WJWwT3EZ2mQFYaxGIzAmRmZlRr1ssN4RC7hNGEfGK8x6TYkoPLxtrCVi"
    b"jVGQF0WYmLenoM/IYk/UNT2iXWZeU+xBGxFpMaHDEHtHy8Eneg+LAqtkCMgs5CxHpUCRN287++pCYiWUqMSF2oupSxh4LTacWfFM7M1Mio6ZbcQs"
    b"LmYtOfR85EswvEgEldMjAz6msVEm3sTEEbDtmAGFdWQfk8qklbiZPQ6cqNRJ32NRiToTUZ+wNjw3YmMxo1CHuq+dg55N3A6RnsRtuPvIYSa1wfu7"
    b"stcRfeLaMNoU5EtyJ+wyTsxVE1uSB+B8+1ow4jKjCAdI8xMzwezBnCb1N/uRd8ZeqpJiONQNZz8BzD5r+304aSYDwZ6P6F9YxZMdyV0dYH1hjsgB"
    b"xF5UHR/56/TRH8w/o8XFOvsen8juREGovd6bB3hw9PftvjlBWjMUsxMtRvsAic57KIf2Pc1qnOIE72Qt3zdwauxIMq9AZ8kkM7qfKA9Ef2UgYHPP"
    b"g4ipk5iwWaxBRlo+rKAc7wuksfeZWBjpf5iE+o6sg73k8sTHcZFKHuEdeCvDw36kNGZTSbsegcJpG6sTOs1JMRZtGjyXkHoMjz28w83JR5O3or2H"
    b"MyriQUerFzHw8DQecA5JY5hkYmuU3WBpLyaUQTa4GnldjOHARfUX1FxzwVIKKL9CFeDwuGayD4/FlMiF11lBP2OFgJsA8eoe3eJBNXrexudtIlrQ"
    b"WYcj7x1FA7AX0cBhVAdlBmwfHETXCes1H8XnAps8BEQ+gxtGkSCVHVx4/GNnCOxNuRvdcDEV5sNt5jpBrYYdwEwNnNM2o7tnL60SOogc9n3+NUt0"
    b"oiSG46D2JRKK1nzbwQsHLzlEX0fBh6gTqBMgE2Ifw5aaGlFMkN/hwdXuQjOVwC/X66HrwKxgohauGrz0olDdwbsmZtK32F1Dv9MMghtVB0O43GiE"
    b"0J9yQA1ZGt4rGJkXWQk4lTcjVp+Sinh70n0at2RioYRlo4wFvBqi8Z0Q6VlxdDSZgc5JVk+Obmi04U3NYPoTk63LglPkAhOGEDnyKtAkSkl4NixB"
    b"5t1RDaRIDHyCjPUXWFGk01yit7xHXxURXdiYBCQ9Scer1mH+oDlWWWhQBQXmHeGqxxgvWLIKVfBE4hjEXsfupyg4iyS5vmcadlANUfoS1gNLh9DH"
    b"YZxVZuUWiirxmDjC7lFYkV0VtkvkejYFeyPIt467AEspsYflKq5xjIoQiR1ae1i7K/AM+C4p0YVPN7MzAa1HRY1RPAwlGlC/hDYsJnFi7jkKGkQ5"
    b"YzRdGYNdRIbHSDViTjEngtCY+wJ1FLKnwCayqjESuih0zgIRLMsjMuOEOeKMuWNCMBbNjHXggjOiUJoXZXYiBE9sWSiKuo8b76CNcj9aff+1ZcTR"
    b"fWZyRG/FVgYD8qhRjcUHmxrvw18WJw0iA8Jx3H0Xd5zN0e6H8msHiOX2In9x01GiP7rRojuJfPU9urr3NKtqky6/P1aeLiv74D05YQx8387utzN+"
    b"VaNRV2PDw7H3EevtuwMPXr7vC+o32K5n16pLdTVeZBNFazpaKnTE08W2/3B9P6wTO0gQh0cJ2yiG5npRTfEEU80ujD0jcQ93Pgk87696tpzJ9c2q"
    b"z9Erc6MlzV6ZEBwRjiMOYe7Fn6OAY7xSserExrOO6LHpdmTQkljghRFOKlHtzl6WIKLDYXOwz+ZyUA0KIzJ4T+Jt6ZC0KY2PHt1QVPAUSVrF2if7"
    b"wqt76x2TgX5AirJw2MHvKEOHsSqTWQXkQGpyhBiRlcjQYXt7/1UzGUMPFV+9SqNRduC2qHrI8I2SRPQsSrrquixgnpqcuChiTuoxuIixgN+JW4V7"
    b"0wNDwnErzSa4q3C1+1h7aFMAR0OYIC9RmxiVgp6qVB2IVaNmnNFlo0+OnKEZiOeAexXhBxhL9i1ibdIlJFmFXmEBHTQtIjEHdI58Uo05gnTC0PlF"
    b"ambYUa8Gt6pfabVqHp7B4PeiO6ohRAYa40qSjnlRbAzfFMsSUbkLM9oYsHPYQWAxAVzTRXUlr9Jq11xw4n1bRVoiVUGZcM3UROS0NWRszNSJR9bB"
    b"wlEPVietB4el90wGSYLXrFdD6Fm76qFQGPIYYBWUVCoKcL9DM7pD179BsW2magzGT+jibYIZd7IGyTCxfUw1V0i5HcUkXZUvcpIqlfIFQSXUBfre"
    b"cAGalGdHqScLy+oCl5X1o9WGFYWkm+nWGrWw0hoMoC0wlCx4vRKWtuXzvIqBdxnbInErmkCMAFIC3GHO88RuRtPRb7RrlXpnOOxWEUtq60Iux4l8"
    b"MZspSJS4VUkUCl4goNfCSjSaRJKXMlEfK7YljaDdRZDI6lq/jlepq/HQCs/n08mcqBBnLZq2YGCiAJqNWCmX9SjSccKNG5nyZrk76LY6w/WNUauM"
    b"u1zlUol0oZiD30syLXkLzWIw6GrV2DUggSXMYEenQCQPZFeHq6MeqnCutgPEyor5xNxCmtAfJTQ7UIi6jNVvIdms0C9SylQpAobVdGTVUQjCqY+3"
    b"Vgf94fr2uOkpPC+U0rNnpxMFrpTPi1YAe9a0ES5lqygV6ZgMn6VLomIYCqqoqczicFHUuTLa3hh2O/2VYdMRsulsIbswNbVYxOpEzak0YUNY+JKm"
    b"hFKl1BYuMdTBgu1FGBXSV8EzttJbWx/3251+t+aI2WQyk1men13KY4U2HiJNLGLEeIwiiioFj0jkzEQ5RYLkKVqMcfCqvTEMV7vThT0kZZeXU5nk"
    b"4sJyXrbQeCvXmo2Ky/AV+JhOJcYoMGbG9YS0H5i/WkauoX6n04GDQskvLyVSqeVEqiBb4NfAVw2Dm5qiTNAqZFNFGXAmFRspyVp22B6tDLvNBvKB"
    b"qYXlxaVUJpPNl7BgodGolpFyCZpiVE6MaC9C/qjqxGKLRGm9eg+We7OGOXtDyFLJTAkB3eBwIKLEtRl7CB7W7PhjAmRazG7CoAt4XLvVdn/Qb9fB"
    b"v/AsBbH8yDatMPARQgLMyCvGrWYxkTW69DWK/sSgCrLoiGyGKjmRzwVLCDhK19DAsLT+5NaNwNaR+69NEN3sfsf3aCA6B+9wKuIU6IpgdyKDSNCA"
    b"k5ttxagU1hFd28cfiULdyKQcRIEjxLlLykSNQp+sA5ZqZZAnl5H4MB8l5kKh2CQmdAgxyMZTRtdEjZ1gsoWilFTkh9uRCcru2ki8jBnZeN2SZ844"
    b"WUw2Oax4N2pC39M1Y3GMOF4SG0oR87U+qSJgliTGw6NFw6ptI9lCdULIF9tgcSnohJ8lomPB1wxiA92J6ee0vYSyHt3WUXo2fr8YWhQbazTVrh+1"
    b"5u1vjbFry7J6gHMmBmUws93ca21Sf4doFwbVYPZY3Jwa78I4PW3E1ra1F2iKigFjKTriyJ60N8nE77VHLxuzaU+A/ta+NPf+ksMoAuHQKplwdrMW"
    b"owQ6a1KbwAMm0I1JJG8/xfQkmoZjiBqRrFFM+LCJ3cvxRzE7LaKQNOPsuXVfNn4voodj6ZdZuTRajejSIfQJy+gnWnYx9445MRbNmDRSi5PG+9Lz"
    b"Mbbfr7d7vVbZglOghMzpeBIRy1QQKawqtMipRBDz9/EA0YHikmoj09lkM8nOsIip02t0+2CEaEIxT6ce0SJUa9UQbymRohgk/on7wWImMG0oYlan"
    b"5RdD+8hNpyR45AtRTYlb6w1HvapRTC/BhS0q0FSl3myAySkVsrkiZYAI8RRR7WFtInOTYWIMRWZkfJbFfDpL1+LbN4KiU2bDb/ZG/ZrDY/FUSdIw"
    b"0FOt1yuuLiIUEj+C0cDD+SsKSEVAkRKMPxKwF/NwJisstyKgGp6GNOVM2pzeyKr2VsaDmlFKLy9jhZrllRlnmVLKZQusri6kWSE6AA7NypiCigHp"
    b"kNkfX4QqdNj1YVjRoaZj2A+NeTPKDGAZVrsZ6Bzyt2G9UoC1okx1HGu8LNqx0WGHgDSD0HxEWqAxTv2IsYkxoDJABVt5xmTPxOcEuUxutdFu1Ryp"
    b"CO+D7+cTq4KNdaw0ai6FayJEKOXAHbbJmWPJItvsMI8oTCOXPQ4aGLEq5L5Ig2n5VcTrWmIhmy2IOq21iBYSoflga+LJbjIflvWa5eI06kMkcskI"
    b"Shmc1IqvhxhVE//zweIdBDrXa6EtI7hD0CyG0LEY6BeXnU3MHKxSISI8JfeHrlhtX8XzfoZWK+Zy1o0YHbSfC3bCrAwf3qiDIYQFdpxC04tGKwbC"
    b"BGKK9AOyGFhEVN9TotWpfFi3rD3Z0JjN1YnI8oxYMdScUD/HwVRWPITluuBL2jDm6RwpOFdCptpLHBFUPAauRGTVsSABW0t0QlI0PmZ6iOUR6Myd"
    b"YL4MY29k9Ai8FWsFYnITP97i85lMXjTBRC6DlUNYadre0ZQrMA60+yP/mmaGMvV4KxPDLZ2erHI7In2eDDnTAdXYmUdUN8hGTRy24P+CY6jzBdi3"
    b"qhtW8CTVooAWEVYEiGdQGOp6cj9RdlbVJwS6Woxeiml4tX3s0ZH24QHq3xhujIwYCO2WBXKo0CxjXWdctiypHJlxlr0Xxjk4o5p+sCR+En4z3oey"
    b"++DCp/3DFIJNOyImYUmaiQnD9MRi4l99r6Z/n0nyPvVtk+TVryh5o/Gja4KBV6P1uZ+xTY9Ylfdxpu+nANgjcf6XU4fF9OARqd59x8J+G+S9r7f/"
    b"0/9vCyBM3s4y3/vhB4gR/l/mTLuPQf59eTs+eOL2v/p9f/2Az3nfdzgwhP/8VzzY7Q/s5a9Z+X799euvg/vgPlaXD9jayCHHtBhIlR0OR7B/8ObB"
    b"8xK1GEwD06roYBvEhoipOMX04S5TJF2xVM7RFB8MC1X2PfBD0WBQTFNDtmOjDI2rrmG4lq0oWNNqIxkiVu5qNvKgG6LtC1ZZEso274lyj5daRb6p"
    b"pQODC5XQylVNucKrVUH0VcnTlaqmlAXeNxXTcAzOcE3d1Y1yQWkUNZ9zDL7iio6nip6qOcVAK3TlXEMVapps85ZnurJkgfukyp4uVU3RQ8FQp1iq"
    b"lwXbVEOZC03dFJD5Tw+4MMx7slXPqA2Bt6zQlhSx7AtwhThqyasX9XLWaooK5w4zxaqMWqUVVQ5FsdwQl1rtrBh6iqOXfE0MDS2QSqYVKsVQkwPd"
    b"0gvlQHIVqWwYNl+xJDdfCxKeq1alTMtNVBuc6PlFo6kX+bLLB6IW5sqNDF/V+IpumQXTDn3JFLiuX9IcV7S4oD9nBlIrLY5yYoWzLbluZtyK5Mhm"
    b"KyUFuqP6imRYlaJW48Clb9pZpSZLbZXTPDdX9niHM4KqvNzRF4ftBb4lCYFjCWIAdrbs8HpLQCFUePGS6WTsQUkIRR2MRang1ngjMLVlfd1PF/xA"
    b"9uyS4UgGqi6n3YoXLkp9VTG5TuWM0rMNmys4MIKq60lZo1/PpfRmaIrZRpB1XLMsL/ktyTWKehjwYtUvlvzQNPNKVfGDbLEW8LCaDKSN97CmsBUU"
    b"wdsxEWJpZYudKs+pIVaNazCncDlUhFIZphUWH9jTlgyLVTeqSrpc5XVbcN18WAd/JvQVWLiq3tDzjqvKdqiWNFt3HVUtqm34FwETaSIsJsuHb2at"
    b"iup4smAEsIgNiXdCy+QUT/XKUs4MNAc+ldecsi9LglyvqrziKJ5veKWS4/uWIXGaG7iY8gk0PRQFWK+uiEXkpglrxlNVrKR3YP8o4G046G64gSEb"
    b"ioK8fPCPtmNYkmxb4BDDTvNgc6qqYzmtoCRXqmHZUG0rDKlUX3cDldcNx8XMt2GBD69RGEwWUNRVpWJYQ2UEw/jjjoM8l+XhMDTM5vqwFYIx3O2V"
    b"TdUMyr4po5tpScVSSTZUDnwkrFLmSiI8KAtwmBAiF3GAaMn4FVM2vOHFvmnWVi9eaOtOc7gxckuc3Wg6ubm0Yhj84lxa0AwhmeAs1zV5zqo3kMex"
    b"3KhWyqbiIt+4IDkOeBglsXdpoPHW6ou3W7rb3ri6E3K82RzX0mcXeNstTp1eKsoan1zMGWHZliW72W3WAidst+t12HUV2/DVjGBKgpLLdq50VdUd"
    b"vfxyx640Vl+85RcErbnbmj22VNDD0tEj55JaWDg5UzKqDQ1OkOrKet2w66ONjgVte4GvgcMtmVpqrti9uqGmzN3XXloPvP6lO7dWjYI53mkVZ2aL"
    b"lp5ZnD4+I2i5xMJsMYTNA9t+ddBolr3Oarfe8HUPQffFoqoWcgW+vLtt582tL7+1ZTnjq/fujsScOdgZlZ5/PheWiyeeOpFV5FLizDmp3nDFgt4Z"
    b"95tlN+wMh00b1lk1UIu8Cu4Dly1Vr9yoJaVL3/rarmOs3LwBPVzkW6s9/pkns66aO3foSFJQjPzpOaPRrinFYNjtrdSsSqs16mucG1ieU8jwPKfJ"
    b"WXP3alszh69860Y1GG5dvr3jZvNWf6wefXauJInzzx2Zz0oWP7co+p1+oLrNznijG4TVRr8XgM8E20/O5/K5gqh4azsNzVt98ZsvNpzhpZt3No0S"
    b"Bk+0k0dml/P8/KETc/NZjV9O56X6qIbSE+PNUafhh/1Rw9UlxdQloZRO5kpiuLHb0fX+y999fRxU1+68cjEsZaVaW5s/cXQqnV+ePXF4qgjuaj4j"
    b"B7XesGrXer3xagtcR79RN0VkC4KZyyWz3ublFc9oXP7KV64N643165d7jlgUVCGbnD97Zmpqdjm5tLCYEjCA4vpEgYTFxe02kv8YugyLXyhmkgXF"
    b"HZwfBW5t9e5r11f7rdbKxqAeyLlsLpMrJGdOnzy7mC3kM8k0ZyJsJCzX2v0+Vtai+iXy8yBiROQK2by5cnmnV6mNr7947+bOsNPrd1s1T82em1pM"
    b"p5emjh87ObOcL2CVgGZXWp1Os97oDEbDXj2kojhTlWEvciXeaq8Mql55ePHG1Z21YR8LiZvgUycXEtClxemz07OLyVwRRSVlq9xsNWu1ehOaa9Ux"
    b"G41uJdXq8mZjOGqHfmNle/f8xrAFBwqyzss5zKpkM8nF+fmFRKYokXoMeM71Jgk8Ik1ZNXQJh4sxC81vYL6i1mh1+oN+pxFgXhAzF4VcJpsrlJB+"
    b"KV8k2RNWtenvhXUZaQ2LoVaqNHYEdseoAAuGUbk0ErGJjI4tKgVmWAoGuokRKhYr4IqEEEnyZQLajSuZ96Cp94FL9iM1nInkoLsPa2vuQVzfgyW5"
    b"XyFwD2Rzn8KgEQXM3wOxfH/qxjiufb8a4K/iRb+PguaDVff+BaTq+5r6tYn9/6ntfiDC8L4z894YhLnvj0n8ydijgmQKYDGvI9FJk0QaLkydlUpQ"
    b"NITqtgmxhkRWpCjF8GAYEqfFj+wqTI0LZZNsMyJWNpi+moHwDitC1RHMgzFMMw5tFqtklM4m+hIEYjARnMDku8yJeBmaKYyCAENFE3iRtQcZirW3"
    b"KIhkGHFl5iT6qKsRySwLFEeIa8zulZmIawTA24fjUmJJWUKURvG2PZycTSyJ3cFoZbwy7DWrRLSYSSWTqUyexGzoOFQj4VwRIZGUbaqS+gqKx8IB"
    b"2u6hFjAqgVjIypdKLifT2QJWmbEsoxylXlgmsoLPkt4S0i42e0NUS14f95BTLLN07uzp02dm5pOUkMCgLaV4qe6fZaRarRYmpQhmA5fbYHVrZ3d3"
    b"a9ytmlxy9tSRw4eOnJhazCFhHZ7sRMooEdgUzuJas9VuNvCYx9XhwdNr27sXLmyv4tOp2dPHjjx/9NTMUk40MJRO3AcRbgP5JesN+ELNGQTpWl6t"
    b"u7J54crVKxc3B6g/NHPi8HPPHT5+diEjYLFjrYa6KDqhq1iSiPLfIX4PBtGv91fPX752/eruei9UcvMnDz/z1NOHT0wvl1S32kT5lLJrRLJjJASG"
    b"MIN6GWxlXF4ePn3l+rUrF1ZbrpA4e+Tpxx9/+vCp+ZyMHB79fruK9ZBcqcijLDTML7JyVHyiAuQVw2utbl+6defmtd1R1cifO/bslx59/NljM2nJ"
    b"qXeHK6NuPbSkEoayOckKa224qwe9JnJwovKYZATt1d1rd+/dvXFxXNNz5448DY8/d3Iur/pNWEdIW6gg3WYyx6lOpTVcXV0dD5oVVxNLWcz8BP2t"
    b"S3deeeXF2xeGobBw7ImHPvOZh548Pld0moPNna3xoGYKWEm3sFyEBkebuxd2t8cdUk2bm1vOi/7wwu03vvb1t165OvJyJ7/06Y/+yUc+/fipjNnZ"
    b"unLz5pWtni+mzp06fmo6AYb6ePfq9euXNvoVrZCYOXP67ELJau2+/Pb3/uJH33rtUkOYfuzjf/yHf/TRLxxJWR0U7r623TILcyeef/74TEapjHav"
    b"37l97QJYl/zyuemzZ2eTRau1dvW1r33rne9+9d5uS5o/9PmP/ekDn3zkSEJvrl+9df3iBjy+cObEyell3u1uXrpx8+r5lZoOH3369NlziYISDndu"
    b"vfGt7//w+9949XJbWXzus3/2pw88+NjxlNFc3b14frUJq2jq1JlzSd7tbBKH56hulpZnzpwBk64o241VePNvvvP97339xd2OPPvcQx//yMc//9SZ"
    b"vN0crW+MGp6SWwLTJq+F3Y1LVy5f2upVYEvMn5s5t5jKC5pTGWxfe+Xr33v33e+8cW2gLTz3+Y898Geffeps1qwPVla6VVvMpVOZErI67ly8tLve"
    b"LRulJPKCLiznweL2GsPNq69+4513f/z9r9wYWQl49z954FOPHUvBA6trg0Zg8Jg1VIPWcOP89vq4E2hcBqZxPpEuiqrp1Yfnb735zo9//vMfvHW9"
    b"w5955IHf/70/+thjp/P+YPPChQ2c9GIO6T1bcByswlmgFFL4NhlO0l3fC8D3uvbGd37087/84ZuX69nn/vz3/8ff/N2PPjqtdLav3755YRBqeaTo"
    b"1Cqd8c7F8xujlicXs8uLiVSmgGVzZtjfuvX2j/7qf/+7d7+845x7+EO/9d/997/ziedS4eaNl165fWEUKsVMpoDKaf1+p2KJ2eX5uaVsScUzBBkZ"
    b"db+zfutbf/mLX/7inVuN5Jc+9G/+1W/85n94dEbuXbh249aV9UELTLsKsnvCICzPnltczkp2udlutao2GLdFwR1e+fKP//4f/+OPXh4Jz//Z7/zW"
    b"//A/P/D4nFhe2d3ZXB3AVi/DkYgZ6uxSYnkpq1hhu9ftNjxDLuXzeU6rbt756k/+/hc/+db1aubQJz/0v/7+A58DH8aAn+oPV9bWN7Y2x72ayWXm"
    b"zpw9t5AW7XK13qr7dAsib3t948br3//rn/3gKztB8ulPfPhD/9snvnhkMS95tXp3BQ6hSxcvrrU8cRl2zenZZQ6mqtOoYRGAY5jQhBGOdm597Yff"
    b"/sq9sbH07Gcf/PPPfOnwdK7EO5WgMYJzZPf8FrhPucXp02fmkiXdrYBhjsh1y3ItcK8lp3f+lXf/5m//8puXwsTjH//Q7334U48dTxRkB1yc8faV"
    b"6zdv7Awq4sLZo88cnVksufUuOAadOiq3Y5lpPiM1Nu794Be//JtvX68mn3nww3/8sc8+fvTcMhwtsCB3b7zw0guX1xrK8tnjR46eXiwoTrXRAl+n"
    b"BWPqGVIxuSzWt19595e//Is3z9tzT37mk5966EvPHp+anssoQX/n5suv3oWnjey56enTUwlo0w5qrTZyXNbgkC+lltNy99pXf/73f/PO3Q4/9cTD"
    b"X3zkSTiljxw7m3OHV198480XL43rhphLLC5AC3PJoux3hqvr40G7bOuw/lIptXf5jZ/88q+/e2+gLh1/9tnnDj39yBcfffxo0lm7/eqbr986P6x6"
    b"jlrKzJ8+evj4XN6o9VbWRvDpyPak5Bbn8vWLr/3gp99+YUVNzs8uLScWT37xM194/LTQ2r19+/LmsNNutrpVJTVz/Mip+aJZqcI6qje6KyudAI6C"
    b"uUV55c5b33r77mbIw02ucMtnnvrspx49mfe665srnXZvZWNzpWEVZk7gvKkkWBl2x6tjPC1TyUzJGV2999Lt3XHLdzxXzc8dffKxJ47McRZews3e"
    b"6tY23D2wU5aSeQ4lE2Uz7IxW+s0A+UvhxrU62zdffunGdseB27+Ymj/13DOHTidlj1ytNnwO3HuFdDpXFCQEeBphs9drV1ELxjRkrqTWN26++urN"
    b"rQ5W6+ql+WNPfemZ08sCpi+9Wm91fVizxAI8K4vFbI43wyZcmUjHF/i2Ukxn1fbOjZuX1gfd/spKy0xPHTsGazuVTCzn1HJ3NOrWXPSqXBWV+jgN"
    b"y7tNF2m2yo6GwhF+azBeXRmtbmysdss63FuZdGJuZg5JAkwq8IUV7sBNzsp0NDKKQiY/gHIhbqM3HPZ6AzCquhVbU2S4+pYTSfCriUsqrgiK6GoI"
    b"l8hINQKi9PJR6BOMJLAhQpfwGjKSKAik5ShFvp62j0XE2qfabjOmU0JXhCyUxfBAUU1mTHWq7nGV7mHSiemUcANMAMG29ml8HSBCOVjAGDt2rHZj"
    b"omnvTCBV2q8oPjzgzVmRabq/LuFfoJdlvld4K66T/OeQ+v8/9gV1I1aV3aON30sq7neFzH0JjD21bX0PN8W+x+hJ9QMUqRPPaEJySmXd+v6GGCMq"
    b"Ep3qNvwixlH43SKWUvgGUpG6ouWKjqk4mu6opq3AL8uSkZNUtWwV1aMcBWlSTc1GAK0h+RYfaJJnkNaUpZqo0FNRZU8jZwz8Kdl1JNSkckXNl+AT"
    b"fcHyBE+VfV3xjFJNKzYE1Vcc3VQMn3d1KeDKJldBOlLPEkI729CzA05qZX2j1BakqqQh24lvwp+64HiS4XNanXM0fpg1mgtt+HlRr+b0fkoYZsx2"
    b"wqiWqmKxV5KqmmKEvFUuuoZcE/IdLdNR8k3ogwAtmPWMV1+sVYo2X/aydS3dtVJ1L12X+fGsvXq82zvWLs+tS3M7qeLOgjhe0odp0+aqZsl3sk0z"
    b"1ZP5GhiCS25rueEmgwovVzkzKNSMZM9aWJESA0n1RRvG1Sk09NRQzddlrcJrPq9VJL6iyYHkGlxFl1HIqlZSaiXPLlZUJRRseD/H0CzJCfN6nVPL"
    b"vFrlhaZqGLmBlu7wchlGUqwJfKdU7Be1xlJYTrW1bFsp1mzO16WaIJQVy+ENV9NsyQzBLiwoKGSlwxooS1JDVAMBrPCyLJdlwYflIdekUt2QXF1x"
    b"LEVxPFm2HFnzDBUJch0VmWcV10JmWkygWTZKhcFCgmWl2KYEP2Ega66B1ZOCCS9ta7BYfAX+T4ffbc1SdV/FVUfLz7Q0x1A8U0XeW1yJpqNZloSL"
    b"DhaahvpkRP2KtfiwBBHcgs+BAaPhD9uqRTS08D0X9atsGzlhbZsYfhHrY3oozI5+uuNYWIpjOVFJAFZ1YtUDHJpwAEoEeac6GixuJFc8Kql0G50a"
    b"MlWsDDqdAdxlNbjpai74nUiAidcYWLilQqGQLwl8oSgSVhHJWYllLGyN+q3exs7mymBlfXXQBlezWg6JI4kR+JUK+VwBjOxcPpdJF0vFUgkRwgqc"
    b"zqYT9jeHzdGFKxc2h/317ZVmBfyuBoxP4FuawGuGkE7lObhFF/Ncbmm5KIhYYIHnqKKBc7myM+6tXb5xeavbW1vtVnzHqVQ9WYMTHAxSWcuhWZlI"
    b"Ls4vww1Uyhcw+yHpWHlpOGH9/AuXuuMXv3xzowfucM9G5aDQ53Jq6Inp5QKXPjc1C97Y0tJSBqldea1c0eG2rnkG0uZffuHieOfF1+9uNhqjcRWc"
    b"TgmmScjnJEtNzS7msufOzMDDyXSmICjIQRs0weSpgLkc1uq9y6/dXV+79dYbu2W7MWrwi4s5TuCSC8u8BRbdQqGwdPb0XCqVzHKcUoaxrHbWVptB"
    b"bdivOU65ffHlGysrN95883rTDNo1ae7IkZlk8uzzxxZFnV9a5G1byCRzsq6U8nLYalTKzdUtGNZ6u1szOGV092bP79/5yr2+pvi1gD/1+DNzXObY"
    b"Y0cKvl1KZa12x4NRrzQDBazvbtO3/PZKL3TcciXUhPqVuzu93oXX39gNVLsagh/49MlUfu7ws7N6xUjMlcKmJ2YLeqXuS5zZXR/4eriy3vV00web"
    b"obZ59dqFnWsvvHxzNdA1lV8+9shjJ+bnTh09lTLLjgxeXq/hwmaslsF6tqqdVsUPG71uqCFta+P85d2tnRuvvX65W3FVMT9z+PHHD0/Nnjlxrugg"
    b"G2jQ6KL9ZaKOmGaVm2BHVxqNigeOv6g1L1zdWd+9+5W37qzXYE2K888+/MihM9OnTp7LmrVGGT6m261ZkmJ5jiJpHuphlMFWqzgqz6nti9d3ty/d"
    b"eeOtFzfKuiIVZp956OFnTs1Mn53nw96w22wNVkYtW5JhC0uFouIishPFzVwNTLnWlbs3L19+4e1vv3GxqfNcYQ7ciEePz5ybns3Z7WG/WW30Bi1P"
    b"KqEYniBoXqOJdSqVRijnslLj8r3bV67cfft7b19paYVMcvqpT3/sU09NLSwmBX+wvbM+7Pf6nVDJZ4uixBdLsoM0LQ7WbanForfzyut3r9985Rvf"
    b"fGlVX5pZmDvy+Y989JGpPBhR7ujaCzc3m+VGM1RT09PLnCyVikp5sNLxLfCgXCmnDu+89eUXrt16/e03LngLx46dOvHEJx948LmEYplue/vmncuj"
    b"WrlSdri5MzMpUROLnF4brjRdpCuGo7G58+Ibr929fv3W7QuN3PFnnjtyBIz/5+blarfd6oPPO64aqOBbSCymeJuK6WtdsDVFTlANr726e+Pevds3"
    b"Lm6P68ry1NHDR46dOD29ULCqKPncbtZCW+HyReQVhTMCkZfIJW2pQilfsns7127euH7z1o1Lq2FpYeokfp2dS0tIlIXRL3A0+SKcYiUxouTHOBnc"
    b"lFyxUDKaqztXrl66eGl3e1yVM/Nnz05PTc9CFzGeVsdECp5lPNiisgHtNRqNepXpgXNFXq8M4cXOb66vYRSnlJw/NwcueDZP2sIorqKKzI4VZOg1"
    b"yecSoZChiByvBp3x5tbGGBM/dV8tpZcWlzMF+GnUv3Bc1I9hTKxw5mIsr46f7DPNAUzHrW7vbK2Ouu1mxdG41OICPl2ix9FEUvgipmuwfMawvHKt"
    b"2Wpi9RuWrNhetbuyvrE+6rUbVXAbxUKaxS85fJoqGmFYEU4usaeZUAMpbPh+udkbra6u9Dv4rcA1xGIum8NnUYoNI6Yi/AUeJgZZdBQoeFrGaC1m"
    b"1AYrq2vjPnh8KCpjKqhzXESFC5TIwIHikFCtiFRzRGzmEZcnCnvAw53BeA1GuttqwvT7lsrTJwoC6XNw4CygSnoOP5qKRyws3CiTl0EPj1bXVga9"
    b"Ni0JMMVQVgOuOIGDewlagcby+DBPkVuNFaSQhxKUa63eaIzx4k4bhrEC80q5QHD6OHpWQJkglHaguUZKOirCIQZguNdwwMajQa/Xw5CmYxBVgkxa"
    b"xPgAV0JlCRiyEslVq7FGmhf4IX7y6nhl1O92YRvBw1hgRRSkIqtgh6cxLwfvj20RG57FqrN9nCsYstXRsN9pYxay4hI5EManeVop8HQxn8vjyJM4"
    b"jKqzslqXidSV6/g4vDaTR6k4jLpZAf+1QMUGIox8gUjpWKVWzLTh+Thl0eMw5KRKROxdWHwv4mYscTDOPEezHpX3EyuCw4TtKLMY1jvDlTF8fAs1"
    b"NGoBDbtMH5+nJSJhfpg2CDHC6hbjePMi+lKU2cZgbh9WDLxBs4bcW6SAR5uDE2WaQV6IuR6Ifcth7M9hQAVEjotzMMRNCr2APeQhBxlOOUdtCETc"
    b"xfNY+qTKlGIlGD/8In0+j1KaqCO+sgIdaVM/wHjlGKsWQuZLAn68SMUbGisLY9UZWPRAb0KZS/DfqxhuWYO9B8uwgULmuHAKxDmNpRgqqQVKRFmM"
    b"dBUWQfEDJjmIhLomQ2/bfr23AlsYNiF43XCylnK4/XEPwHTIiEwnjjzNZFVjlMVA5n6i+4lKloj4QzXLnTGeQ/12C1VSPKWYSWXAWhOR0o6TsZRW"
    b"RpFLxWCIZNrQaCOSEiUr8STZXeL9rg7Po0TOWq8BB69eSkyfnlos6CiqAhNSrYWWmE2mckRM6CBNMBYcIvk80ZrBqyHVBWqcSyLWQWPFvN25/o2f"
    b"/vydF4bKwqmjzz3xxYefOMO3rr7+5kuXhmVTyC5OHX/+2LlSACbo1ogSBnCSzs8nSlYF8+0VOG+xhBatOZ3ILuBIcU27ff2bP/3J13bkEw9/5gtf"
    b"evrw6bS78er3fvDVy+XsmSOHDx8/M5MQqxs37t0639YziwsLS4lEqqjBXbE1bjrICFeE/woi2CudTsPTcOVhwkh2zr/7n//Pn1/OP/LhP/jIo0dO"
    b"TRVad3/yD3/39mru8U88+Ojz00s5o7P70lffvFbPnnj20KmFnKiCmbZ99cLQLy1OzyQ4DY3jSrvfb7pSeimZFwnn72Oi3++/+uOffGW0/NCf/PGf"
    b"H07ySnXz5e98/2u75qlP/+mDhxZ4p7WyDXfobj134qknnl+QwK5qY4Vm3cjPTk0tCG69DqYckoXZcj6ZlSy/jDXnhhugsE2Jk72LP/7Hv3uzeebT"
    b"D3zsocPT87naje//4uevt5ef/PjHHjm2CO1v3nj1latD+cyTjzx7jrP8Rnd9Z3erYy6fOHIywZnEINjvNlx+eW4+KcJdGWCmLfBtPpvKCFboWeWL"
    b"3/+H//TV8PkP/+6HPn8yKRidW+/83V+8VJv5wh//ycOnS3als3njpZev9bijX/jC4YRKiba17a2Osnzm2FRG8yuBF9ZguH0hvZgoyAguwBKi0DMk"
    b"Ll+Sdc93TPf8D/7jz+6ohz75iYcPzyws5cq3f/BX373qzT/3yBPHpucTXLj5wst3dur8zKmpuUQyzdnt8cZaz5fymTwH569kuLU2lsYicx0V3htY"
    b"9Q+mgoyrUyU5Atdwt7/27neuGaefePy5E2fPnE2Xb7zz47cveNmpo0ePnzh5dtnZuPf6ne2mmpmbX0ImSrW+vnN+pWpwuM9hJUp+vTto+chAT+JQ"
    b"khbUqwFiLOBi0GVOMn3fMbytr/7ku1ft0489fvj0qWMnFtybP/jZd66XszNTU8cPP/v8grl+78svbDVNIZMAm2dqSa6tX9gZVmxVgUNlOZEW/Pag"
    b"A9vLNMEaKOaKKoKWHMsDu81SuQIHjrelKt75H/ziB1e0qcNHT585/Ngjx63b7/787d2GJRcTp5/4zMMnldWbty5urXSqrpw4dej5mZLXwbxps11z"
    b"hOTCXIIz0COrNeFotpRSgVdQr8DyAzhvXINJ6IqSs/n1n33/pgfW7MKZJz7zueflC99855Xz/W4nLJ569NMPHyvVV9bH4+0LWy0jN3f61PRySbGC"
    b"+mA87NQDLZ9MZUsCWFtevYkFM5qsGlIeLDQECwUBsQKaQoE317767jcue7lMKT/z2McfPCSff/nla5urG1t95fRjDz1+Jifpbn188fqV1bKSSyZh"
    b"ZuYzClxQA7jealSJkkrlSljoXW+gqeSo4P5yXInkCMC3CFxwU0avfe/ti4GgONrcI3/24LOZ2vrWeLR779Vr9dTxY2fPTZ2eToi1jYsX18FKqVqF"
    b"mdOzS6m8qHt4D/bg9tKkfCpFZdJUIFer+Ej1iFcwloHD6wT1rS+/89blBhyohTOPfPKzzyw4g5XB6pWXX7/W5BbOnZs+eRRcJ6+3sbW2Ml7tBXxi"
    b"fn4RTqeS5jfhTeBCCPUiLDKS5YNbq9FshLAzNJGuK1GF5RBuf/Mn37w+rNWr4umHP/KRR86JsItW7nzt63eHtlTKzh178vHnF9Vqo9HfvHR1q67m"
    b"0+nU/OmTs0WnUqu3euO1fsXkC8VSdmkBEVt+WGm02q3QxKQ1GkIla+0rP/z6nfObOxvBwqMf/fgjx+YTSb5+9a23723DoVQunnrqicNn5lN5wenv"
    b"Xru8CkZVVUvNzszMLS2nOT3sjkb9TrdddaRcKpXKZNM52S6j2V5vNX1NKIq1a6/fWm31z1/qlo4/8dSJ2YWZYydL/SsXh43B+Qvr5RLWtScXp8+m"
    b"nFarWm6tba3ULeQmzaQW51IyFiJVeqNeDcsbVamYWs6KuNWdSqtV8dzy6t17u+1Kb2stSJ86mchn5s+cTen1TsV2m+ubLY0XDYtPLS3lZERv2I1+"
    b"t+7BGLgqGhOiyJUEDc4+uNtqVTBwEbANTpqMMvdwmDQ2797eWd++fGXd51LL6eWZk0eOzZVgf2r10XjUAW+l7Kmw4AulQiYnmOC7g/vfaRI9iMQV"
    b"0pkSXPCShcceJu9839NlTRVg/Ri93d211fPXbl8deaqqiukzhw6dXU4vzSaVerddrzYG464vC4om5RLLBWQXMYJ6q9Msh9WKp6MuGVoypItt+0EF"
    b"3PAAy00VtX5+q13rbl7aavuGFbhSamZ6uVhYmpoXXBfcfaTdDCzD8W04UyQLzgDexvpbG6kXbIrsyqWSpMMClBGoosPCd024gHfO95udtQvbTVO3"
    b"PVfB0AtfTM4lRMdWBdmp1V1VsVzfEgqC4ZpCSfHgc3RYCFUHGdVcHRtE00S24UiAH0XmzdraxrDZXIF7yTO9WlmFzVYSS6mFBKcbUgFsgrLJC6bv"
    b"gZ+twmPoucPb6y7YIbZho044YjYsmRM1C1w88FRtvOnA7u+PVjDtCeeNhoraXDGbyXFkNqpUlEaUI8SziXxxSApGxeFgyrrE+RFXaCoSQvgwU9Lq"
    b"wXZtNMCs9rA+FDy2Eo9pKU4kDiqVlXNbRlTjHtWN2ozlMFJrt6IIPoZSwFqHcwuhKgHh7dBJQRcF3SHUVppwpzNigpheyY4K9imZEhVyutCCX8aK"
    b"xKCMmBnKERFyT6KgIrKNESmoyvJBRlSIZu4n4omgdlhcjJR/iPbB//y4+pbohmQi3GJa3Mo+FqMDanRxkza1xbjh/UiegGRbdcaeEvFsTRg89bie"
    b"blIDa+6RVqGWvM2ghYyO33EjyrAIi6TsCRTEPFUH5aGjslpGgspoMSJGRm9CyEjUEjGl50StYB/xlblX346V4jZTy/SIS4G5DpHYizXRgaFpFWPV"
    b"bnxt9UBejYYJnRd0nZEsIsT6fZ+JvlByiyBWhHASyZuK9AT3BMDjASd6SCYSgG1gBCBuiFUUU3ekSHwraihixYglFJgkBjrTRMNP0hi0GihnF6vQ"
    b"RD26v52JekGsw8C6g8EEaoZFNOIOTfTTJ7rmDEWm7hcbtpxJI8RrwIIE8ShHWLSYWFbeR6+2Ty6ZuL4iNQeCsZFcgRv5ihHO9QA57UGKNsYUGJPk"
    b"kix7EE92zON6H5+sup8MVmNQPjvylf1ILySaHSacYhmxvORBKlhNPcDKSWg8Nr+wSJgW8kTWfTIY/1d7b/4k2XVeB/4DE+EIeUYejUTTGosh2lLY"
    b"DFKmSBGiSBACSGLrbqD3tfYls3Lf376/fLnvmbVvvVRvQKOxECAgkCAhiqYo0aJEW5YVnrHGMbYnJmJm/oK557v3ZWY1AFIKh8O/sEigqwuV9713"
    b"37332853jjJFNhbygooBHILzkbePPE8QULAnNOYn+hac0HsskyGeAo8AOk68hwCMTJzcxAUVmFjyfHEo45chT3YQTj6wkXqVWrXsVxrNahnMCfi8"
    b"T0xGnKoipPYrCWo/QWWDuBgnnVOus0M4qLfb7N+1Rr1MhGvEO6ZRQoBzNo63G/JavH/UdNm5i955Fu02oGLFHOF6GRxInqEQpRWyHcg2ID5kjn5I"
    b"ycypy5iJYja81h0ww98cjDplv84MMsTXfAP8nSoxHVKaCOmJIlFnSRDzAecDO/SrFc9v9IfderU12uwGXr3XrVq6W6uapZJuG6ByZK5ANksJE3YT"
    b"4OQGbxczQoZtanatVfWrndF6O4CcWcWpdvs1S7OrVUsqaZYBEnvcfY5Q31CPQFGIyI6QYgCjaCVo9IaDdq012upX/XqvV7PZjyu2LBskdV2kzyOn"
    b"VsxnMAsF5uiC8lqxTEUtt5nHVRnubdb95s7BsOzUR+t1XfUbVbPIvAUW2OVKXHsXqro8Q5jPS1yGxzA11az122W/vbW/2fA7h9d7rttaH1Z11WtU"
    b"9UJJZzY8l4G0ID5clPI8UVMsSJqhy5IG+jbFKLd7Da8y2N0b1qt9Fm+6TnPYK6uKXa3o+bxiMv8lnZWUQiqZKYLsPFuU2YBFTo+lWcxH0ky33mt6"
    b"wXB/f1ivDw8OOrbbXWf+kubVymoB7U8I9Ir0KJlcgcVnWVkCbTpbDwWJ3aYCqTrDqff79Upv/8Z2u8FGGQTMpe8FYDDzwKiuGVoxkymwTzI/sFRI"
    b"rsVzpUKahSxIJUoccQxLbnuNwaBZ7+3cOOg3+vs3NutudTBqGCU9YI57pqDpUiaZYpFaKsYcvmI6lkAhIZXlCgUaJwmH1IXhVLrr/Vpt/cat3XZj"
    b"49bNge+01ruuVNQ8O8eimFweyaJULpeCzoVcSKVLuiGziSeeEJv8EIefJxaKjd1KdXRwuN1kYdhhv+x3Rh0PTh6U29LZTCq+Folns6l4LCOrxUxe"
    b"A7+tDiVCpKA5vSDzLAnXrBlBtx34dQgPVNu7N3cbXn04aruK5vlGkaqdmdjqWjqXSa7F8gpbhAXNBWWfW6l6yCpXA5vujLmogE6XlHK77ljV0c5G"
    b"q9rZu77ZBAVbu0yMgWwLpdL5fHx5NZHOJKORDAux2TSiVmv6tQpOTiKzcYlAjS0pWwd/XFD3DKsx3Bg0G72dg+1OvTPa6NdcsPeqLBorMMd0JZJI"
    b"J9ci0USuWEizyeNM9hgLWgMVbm/JxQFPPHMK7WpgWUF3NOw0Ohu724N2p9fttCrULCllY2uJdGJlYTkSXVuLoBQB6QbVAHe+X22wU6paZ4F6EJBO"
    b"HHGEaBywqzuuZfn1dq/T6gw2NkZs0HabRcXAZsuFdCKZSkRXI5HIWiwWi6ey8CbxGRaGBBBcq7BDl9DVzI5yIhXSWcNiAs0yu3a9Wmt1u61mswGN"
    b"OI8YvSDfkqO0ewoF6gxlv2VSjiHDKBxGn4ib7GNU7VD4tMDtWGPXbmDUGu6gTFZDV8hFzbG9hv2WpbQ6UTwanKKQsvpku7kHGdpsIgGyccegnmWu"
    b"b43701XCfpMjzxXk0AOTpy9K4ZOrwokyxy0rE1J2wdUEQ2nZIN70yrjVgBR/uEfMmTzIzpEDJBptisWJYzbmuJqmO+diY+7YgFZhQDG40FG3OBEn"
    b"7B8fE2Uw7vJJXJZJ0HtO06CT/8GHhQw4hq2SXSYiXk54I/T8JOIx5t4fN45T92oe47clfSCHiLDJRSCZPYQY+IvHRT803i5A/M9FbrGlcY/QhDQ+"
    b"DC+EXB7uyGVPjT1Tr1fK1DwlBMN0baLWRizOXOhWndzlmNzftgRdqm6ApBr493q1HNQpiUySfpwsWDjPfCZRgCpJgoENLRrWhCxY0N9yWQSblB8q"
    b"jVY9qDa73WatXgcHIHmNJokWSWRh2T+wcphOWTCScR5ncokcwdaOm3RwkHnVTqfGbrLTrZNQOKkygbeSnT+yxLZADiUuvq9ACW6iScNyONm0wzUe"
    b"OP+rbno1tjGDZn/YqVVbg2EbS6leddCObmlFyIByML1UzGbyqCGVRM5eI9F4gxPN8dgXmLyg1a4FVaA7qkFrNGq4phNUXB3MixpX3VULSWZ6ZKRv"
    b"ZTowZFoBxDVl0ZslzWOwSVtubTBoBHVmpkfNWmu40Q1sCBM7UiYrm3ohwWyGUkjGWExeysNSKyBRlQzHACbIKxMpN201p0y6wM3trU5QG924MQyc"
    b"ymBY0ws52XXlRCQh6UoWZ7xWTEYTBZXdZKqgmYbMPBIf3XaWBy5ZlOsDB7zovqmZje3dLhvt5s0RG63PbC0bzfH11GpMcszc6kpG04uxlbWcKucS"
    b"8axq22q+YFZqPKFR96F5W0Oq1gWm2mzu3xhVaxtHtzfKhtfqBnJiLaOacmJ5NWfahehKQtbl1MpKWtFKmWRedSsQza6222UT6rUVE3KggQ3f2Lc1"
    b"rbZ3fVSr9g5vb3qSXmn6xdjSSk6T4/OzcdNX4ksx1bPysWiGmVs2mXq1VbcUszHqBYbh15uBCXJM39Xyec11jPL6wVanvXHzznagua2GkY2vJQpK"
    b"KR1by5iBlY6kDc/IRqJ5dJDmCZLh6Fa11yvrOrOUdkjBrkgKW9f13Rs7g8Hu3Zf2m6ZVazi5yMJyqliIzc/FFVtPr8Zk1yklEwXNckyZ2dN2t2LZ"
    b"tW6v5hBjq6kWC8zNlJh3pqtadfdofzC48drD/RbbEBWjEF+YXc0WYjPXYoopJeM51SCSTsVmDyMb1S46reH4g9GcbQEln5U0pUjiLmrjxr2DdSp4"
    b"rNcrtYojr10+v5hJL128uFyEP1iQTT+wigWj2iqzuW906pBuC1CLZ56vreaSbF2ThqpUMnp37h3dOHr4B99+9aCLmnlp+fyZa8src+fOzsQKJeZH"
    b"lcxyYCuqW283yo5X73ZrKJ0GAEcgYZdNpZATwvGl2MP7r7985/433v/+O7d6QOAXFl545sVrC1dPnzi7XFDzqYzkNLrMCS+3R6O64yOocdFhZkJQ"
    b"KFNknkwqUyIdSXYmbb7+rTdfefUP/vhP3r3dDyxdSl756pe+dubKpReePb1SNPAoQX9z2AiC9uZGJ/C8aqPiG4W8xPZvIhJLF5j3mWHbGR6ju/Ot"
    b"P/nu6w+/+cd//v6tmpxOxFbOf/Gff+75a4vXzl6M2c1u07f9ztZmy9Hteq9TcaFHUPGUdKogFclTK5Fdt6qNwPa23v7h99966d4b7755oxw9f+by"
    b"3LnHP/PZr81m2IFWLDNvdLtm+Z1BXc+lixbb07qi+/WaDQZW5oMmEmDdheoBO758f+PN77//1stHL73x8KC8dvbEmUsXnn7sC0/PZg3bsGrrh0f7"
    b"bcfyUauMpyXA7zQD5M66YrhgGchLOlrwJNVlr1ZtvPTd733rwc37r75y1M2ce+a5cxdPPvF7T13MuCxqbAwP79wc+eizU7KxaKpkgd7XodVDhWG0"
    b"7esupC+coOz6nVvfeOfNB3eOjm7udZXZ558+cfbM88+cvLSmN0Ybg/7m/sFW02ZnGKSE2RszXSLZLjsawQbgHqCew6wScirdm6+9+frLR4f7u+t1"
    b"denU15994cz5i1fm42p9Y293czTot6uumkcRNAe6PyJ0RHZXIhZ91N0FqyjbWI39l99448GNHfaxlpW49PyzJ89dXVyJJkt2c2Nna9Spejbbv4VM"
    b"KpUu6g6yvOTpMLc/k8oUuBtkM9+p4ltmsH708I2HRzuDdqvhS9Erp184c3U5AU1es9zs9TtVyO1JClcYMrEby+Dn1pkHB/mrkkoZMcoeubXR/tG9"
    b"uzd319EXZuTWFmdnF5n3jHI3Wt08C2zXIm2q2z4RrvqUROCtyySNwIm0rKC3fXjz+s4QDmmdxQuoybCwDmiEPFFRM5OUhBEhJk8E2nBabZ7GIs0M"
    b"EP8S/53qNJAablfh0lTLtloAtwBCVPbuQJito76D8o5KUTuLFQFpcTndMoy/yOOQoKBTa/cHvRZqp8QtCTrqHPwrFjlmEXlzx1qhlDA8Dk44aZFk"
    b"rGAeFG2XEnLz3cGg24D7Uq9VQSZBeeBSARLTUC8TRhe+AA/6OIG70B0gjkJqYiX9b7/eGQz7rQab2XYHpIucNl0t5dJJDEdgDmCXTK7FS6JinsuT"
    b"1lwGV1G5FrMYjj1quwGdOLY8yhan2ZP5cFmgMrDKp4cjLsDJcPzuiLNOUiygdNjSqKPDvtmoUtuhJB4W43EvlTS8OYEw5d4cm3vUIiOtCb5aWVbR"
    b"WAO4T5M5agAcoSuTBKKAjkrzAfEla0aoMuW4gg/SCgklVVULtVFYiA84DQTVms1Wm6BA2Mxw8wGZSiCs4p70eEiSKyeXW4gEhbKZ3AmFZwyp9f7G"
    b"9uZ6v82ioGoZ3bBsAlMIe4AFgSwIJ3rjjIGceNzzeYaPsrhClkAJ1Y0p9WhUhru37t3e69cckFXK+fjK8ko0DdEz4jOBdgzyOyy85AoeRI7pmWOB"
    b"YCwOktzgt2w6YVbTae/efvDKzWFZTsUTsbVYZHE5ltXKjU4bLUyqyhx1tvtysoGekgrxQeL6SJwoOhUTuE4KWkyK1Lgs+vtNsPprzcMH33j9ZluN"
    b"L7E4eHV1ZSVesNubO8x+MRcvn8+lE4lkVvVafXb8eMRSnE8Dr6Z47Pip+pyhuphOMwfaZi61j1wqmxSJJCjRgbv14Jvvvn5Yjl06eer81cW1nGw3"
    b"t27cPBiUpej8whIzi7mSFbQHG8MaGqVitFTYamJuf7NsoqacIU5F9CTTpgRuiJl5Fvey3Vf2XF3S2ndef+PBjrVw+uSZmZVEwXDYgbW/3WEO0uy1"
    b"5RRzMNj5Vm10uxUtn4AkJHMoofqNE1zP4d0XDawWlPBcSyllCV5D9Q0XKnGaVMrlFXP02rvffnXHnHvh6edOX4nmTfSe3tnvmvG5cxdnlnLM5DUG"
    b"w41Bq4zWrCVmoU2/jGbmWsUoZdZi8UxRBYUECzo9Sy+kmXHJKtikdLxBOJJFH8yy+Mw6BLuvvvPm3X72wtefevbcUkavj/Zu3rq5VSkuXTp7biYu"
    b"2YDYjQadiplfW5pfieU0p8p2SYPtESWfirHTWWHLAeE4iwUojYbyP8Q72aGHHAblJQ3aLg6EEtXa7t37tza9+OXT569F8la11WLHQ5OtgdjC3FJS"
    b"dqqtTgNi98yvz6XiqYLqBEBDEuljkZqWiN+3jAeRBJM1VjquxytMpMMFkQ6SZmc2VFOd/o279+9uOZFLL566sFT0WBjFbG/N0fLRuZnFeMnrQDrX"
    b"YeaFan3Me3WrLai1ltiqAGyLkGfE+g/p+hIRCjtEAq4R5hC+OAth0LOvIvAEVzDUPDpb+9d3ulZi9sKF2ZgS9Eb9NjugVfZo0UgsCxvVbwe2zCnM"
    b"QWnJ3IZqYANAm2U224btsOEHs6ctQjTC9ohTSJUFETOMp0saAzhskY/i8n8g4N/au35jo5JduHz24mKOPfOg14RoRDG9thKJZdTKgP2E+ePMVLMn"
    b"ZkOxia3Uaj67OMwG2LkdiAhZNhGQA3KGk9kkDl1i/mUhKCp1nImVT7wQjtes1tb+jesbbmzmzKkLq2p9tLXZq2CC89m1tWSmYDZwO54MlF4BbE9s"
    b"p/ggNTGK2PSS6VeYR0aikDLOE5mFnQGkeHEMyQhv2X6xQfbPjGGpCM5X8CYhXiYaaXb5O9cHTvTyi6euJu3e1t5mw0XBP5thrnGeuZKjQTtQC4DU"
    b"KYbt4ahkM8s8r0w6VVTMoAx+G/R4YI4hdekAkAVtXmwdnjbRoTfFXXaLJz+JEQLnqtXa3Lm+2dCWLp27tFoI1rfWu2xzspVVYEd/vmRVGt1OzZay"
    b"zPMrkmIEptFkfkUhzVxbFsmykJhFRSy0x7kP+lrmzZksDEKRgc0VKAugnKUrdEkE5mNCV3R6mbXeYMgC1NjKUiSj19rdFltlbAWVOEc0m2pmN1W2"
    b"XwsKX8ohXy0oAWxSKUB2StUEKTGEa8Nr2VDG4LS5xjQ5PPkQxHOhs4OxWq84zOdKs1dZhqSKLguSc6JWR85OzCWnsRCsvER/HnK8KmPS4LD5Tg3p"
    b"ikOxpmMsmBPaTPi5ZSARcmwre1CWM4SWzJipmFS1CNfK2XGnZPw4A3hIYm8cu8KEmVR7pIduzPlpkDdqAiuJo49T2I57g8gscr5cTsccUuJOOGz5"
    b"ZD7Ksjquc+v6T2lbJFoQywjJIjgSVAj2TRPYKuqEwFYki8aEKB9F8Roy2P6Ulkc+d+GzCUmkY62dunaMwFbTtf9a/tPJazA+kiF1/GhhOV4895hz"
    b"lsgcj//CB8llPjjrY+XHkEl6Mm1T15uiJZ7MqqF/OJmu9rchiv0ZhLR/F+bbj6b0/Vu+Ee3nvEQ///rvwQV1rCs7bLfmcCJNm+6NPrbCjZDnWh8T"
    b"aAtQh2hiD/nDhbawJao12lRHuGlwCISA5gga/zBQ5TIlHAgmNhiXjjGVQiYRT+XBy4NmBd9mLkkiFk8yn77WZnGWo7KYh8Upmu2XA6juoBuKBAYg"
    b"aeDZ/D64+AyhHQzSdNPNoL93dO/Wupu49NzXnj2/qtT6G5vrPbD8QLdnYWElqXiNXh9kFFALkBF8p1h4Umm1GlU0YslIOZm9Gw/ffP1mJXLid//F"
    b"YydWrPVbd27uDgHeV7LR2UuXF5JafWNna1CH/ARzjnLJtSgLCVD2bFfMEuERFH94cPvuzb4yf+KJrzw7U2of3rl9MKqbpUI+HVuNrMWyRr03Gnar"
    b"psS8D1LcLCBrW200a65WzGZZOGe2b735zlsvdZMnPvsbn/rKJWnjlTdff3Bz6MvpyPyVC5eW0mp183B/o+3JGRYzFiBjJcl6uYE4US9mMvlCyezf"
    b"f+e9bx4FC1/65Cc+/XS0+fJ733nzaOgV4itL89euzSWY97t/Y69r5eORaFJCOynKMDaLNVzoshFWevTyt77zxq52/rP/6OO/dVra+9aPfvjWYbWw"
    b"cvXS1bmF5YRS6W1fP1gPSmtLS1FQZkDgviAZblDxmPNUzMu6s/7ae99+uJF95p99/H99bL7y8r/88x+8smFGrpw7e2F2NaXU1veu7w/9/MoMGIZq"
    b"XZpD5vZbHsS/VBIjGLz87ntvbOSe+ye/9A8fm6+98eO/+pPXhuriWRbizqxk7M7u0e3rQyd25ezFhYw32GFTImXilJhHzQcJGqt7753vvLmZe/qT"
    b"v/ixzy903/rxX/7oGwNp4fzJE2cuL2Ts7uFLr9wZ6pFzJ8/M5yqbu9sdrxSPJZmzDzSW6weuobdufeMPXtsunfjNX/r4F+bqb/z4r3/8zR1z+cwz"
    b"X3/u9EzSXb/z+ut3R/rSi8++OJutbBzssoA7xXz8vGq5HpvPsm23b77x9oNR5uv/5Jd/7fHo8O0/+4vvvdRBhHnm7OXFpN7cPbp7vW/GZi5ejcrV"
    b"/qjjK9kkCywtl4vWW0737tvffnWUeuoT/+BXvxxbf+fPfvJHL3Wl1WvnXnjx/Mya1rv16mu3++rimVPnI2pza3sYlOKr0bTiovYPR9Ns3njjnYeb"
    b"0guf/tVP/N5C7aXv/eiPHq5byYWLZ05fmIkUq3v3HtzZcJNXz5xfLAXd9UHDKqSS2aJKeTd2E8HwzjvvvbaVf/Y3/udf+e3Zxut/+pc/emPTiFwB"
    b"w9fcWqmyefTS3Z0gM3Pm3FzW629vNK1cPBov6EDUeZbp9O+/+4dvbqaf+rX/8WOPrQ7e/vG//qN7zcLS1UtXZhdX1nJ2d//2nd16ce4c2mUGO5st"
    b"M72yHCvatVajbGtIOnz7++8eys//+t//pc/ONF7/0b/54atDfW320qXLV+eXU1bvxoMHRz1l6czJc8tybWN3vW7kk4mMZLo+i7iN5tG7P/zeg8ql"
    b"T//iL3zyhHbn+z/5s7e3regM++xqIpVDp+TOVtfLrczOx6Ryu98J9GwyXVDtgMXcslzee/P7P3hrGPnix37h41+Obbz7Fz95/04jh1aApWgiUzIr"
    b"/e3d9YaRWppbSunVTrfpSqlYApzJ9Yrf3Hvtu995tRf50sf+3i8/tjp676//w49f72avvXjq3Owqi/r0ymD3xsHIzyxcubZaqgw2en4hurAYV+tI"
    b"bnR27n7jmy/3Y49/7H/4nz4zO/j+f/p//vd3B6kzTz154vIKW55Gubd7dLTbkFYunptJOr3NUV1em5uNyvXNvd1hb+Pg3oPbvTR7Y7/8mUu1t//6"
    b"v/xv390tXn7mayevRNKIomuD3UMWl6cXrs7F1Uqr6UuxhcWE3tq9cbjR6w23D3Za+Qu/95u/8dhl5/4P/+on39pVZk4+8+JMAnhxwy63huv9qp6J"
    b"rLDXVK0H7LulaMHr7+5vb+7sXT867Gszv/+pf/pbzyRH7/zZv/7Bg1bm0omTFxZSEolA1VrtZmAWU4l0yUSwLyUjkZTsd9a3dq/fPLqxVS/MPPPF"
    b"LzxxLtO6+857YPdaZSfOEtvUNkc++JaKwEa1/KBso1EN4zQ66/s3b98+6OmrZ5768pOno+72S2+8ejSw0oszMwtrbDcha8fOR6Qh03kcuPgeJSxk"
    b"WLqbuweHe8NyYfHs88+dni/Wd9gZvllVEssLiysJthzK1O/r6VCiyZQMDw1iusxMk6TZ9fXr9166iyV88qknn7+Wq+3ee3DvoGOll69dvroQK1i1"
    b"3vrmqO2rmejySizHDup2q0rY9nxJ9Tpb128f7XWM+NUXT5yeSbv9vRuHmw0jt7a0sLyWkaiVq1339UIaplNzUVxxdQUYBM2p9zZ2dzdaTiE6d212"
    b"NWfWukMW1xulNOBP2ZLmEFzHM+Q8MyylsV4OEsaKWa53h6N+w1Nz8bVYmh6qBq2lYo6gKTLUsAAcCkvg5kQPGcpx7V6/W3PVXCKWyEqIMtlnVeC6"
    b"87zRmLLhPKlOcWsIucCnvaBGHF8os2gElbD0sRKt+ACH34bKbAJrSyh2j/kGoA4EDaKDMoMRKteSuhH9Pgdeq1Nid/QnUB7onII8qmaRWrwxVqgT"
    b"jhTSZrLEdZl5slwEo7bnlX3mxUAxEjI4vtDgEcB1Eg/B1JIOH2WHS6TKTcUZajhSdAqODdKLlFSTpGXZrXLpGjsUfRaRk0EoL6AS2ZD0PVU8gGwn"
    b"94pjXSc8sFwphvIHJhdv17jOk87VFg3OuUmUSUKYTgj0gC8Ef6I/U+Ha0WPfkNhwYIuNsWASjxnpsro6FePRZw2B0NVDoT+L8iVcURD0IlwFiQ1r"
    b"EH0owfQVXECI+RmcjzSk8TUMQG3Zb4OlhH6MxRT6qQDfgxUE3KP8JRuTaF43QqklJIUoCUC/rSokHUQa8YqsU6XFoB4IVHUooQePihA4mi4QvRal"
    b"FQlDRo9uc8ZSje5MPBRPZHAXGSU2qveGN4VbIGeYvHCwyfAJ4rrE1KeKFRrKg9Nvc4k4kjMCESoyKVgq7CDlwCwhWi5yX4YuahnT8bVhimZbISwT"
    b"pqrCn+r8ZpHc4r0WlFfVaPFzfXKLtKWoWKSTYz8OLzhB00SJR8QeYwEspElF7CESR7RiOfgIuqkaB9CHqjuGOckvCaA+jSfkwfSxXJURyml9MFEU"
    b"vvowtRNe+REVnYkEldhC01JMIdA9fKaJStfUr3F+LmxQyq1x8TwhSarq0yKIx/pGeM4ALKggNrWpx6nAnGWScNOlAshhJSHQRmt1SsBQ9BtQNQNH"
    b"kUYqeJTossURIwnppFBaTA/1FMcZOsMJGr3R+rDlSvGFa9cWE0rQ29wcNZ1ibGl+YTUlO+xs7zYhkpdFAyDK2OCWQFaNBP68endjb3+r4+UXz596"
    b"4eKKVN++dfv6elBcvXrh0lxcLneYvetWrRKakbKS7qDNA7wWOVBdlGud9Z2D6webdSVy/utfefLkgjK4981vvXXUKc6eePKpkzO56tbt+3f2u052"
    b"de7aXCSjlZtd8Nkp6G3OK5Zf7axv7x/ur9fYAE8/8dTJebl3561337rTkxdPP/30i3O58ujw1uFGw8xFl5ejaQnsGujxR4OUBBHDKlCfo+1deH5z"
    b"J5984mvnE8HB69/+9hsHQfLiM089fXZFbe3cvLU/DBSI0caZ2a1w4UMEo6rNXl3FB7lcd+vw+k5HXz39lS/87tdnlI3X3v/B+w/XldlnH3/8mSvZ"
    b"yvbte0fbDT21PL/AHsOvt1p11FTQkKexlwCQj+NX0bC809ZWXvjy5z7/1BVp/bU/+tPvv7lrLZ38yu89eXpFa+8dHR0yrzYXj0SYmWYLhc2mpZMQ"
    b"nWpS17tjsHcyPLx3/+bQXHr2c//sn//u2cL6m3/6b/78vVvlyMkvP/bl52YLlY3Dm4ebbU/JpRIpLDiiRiYzyYyLB5iFB1k1s755/61vPty155/4"
    b"jY//6qdP5La/9Zd/8+//+KX62qkvff6xr16MWx12v7ujVtkoEUFEgQr1iM0VEC14JBinFiW7ufPy2+883DGvfvETv/SxT50o7v/hv//Pf/OnD+rR"
    b"E4/91ueeOB3RWzs3jm7uDeuOlI5FI2sphH5liNoq4CVhnk7FM2XQCkrV3df+8E++//ow/cxv/oNf+Ie/M1N5+OP/+B9/8vZG4fzjn/v8E2fXrP7B"
    b"LTZSRc8n40gwEAyCb0zS9OT8feBXgB/kDG6+8Z0/fPuGN//4r/8vH/vUyeL++//ub/7te/vqpa/89mcfP5vwt+7cv7PXsXNrq6uxnGKXoRnMIlrm"
    b"q7Bdi7tSwO1RVAyHaAEMp7V19Oqbr2wbM49/8pc//ltnzfs//r/+3//w3c3EV3/z4//4sy/mhg/fe//t2x155fL5ywsptp5bdTiiWSzmeqsRWFIG"
    b"kOu85jf7w26jrDGPLF8e3Xn7O+wmF77yiV/8lU+fNl/6i//7//s/3t9IfPWf/sqv/otTmf7D77z/zt2Btnrl4uX5hOLV4NwCaqS7VbbOmMMIQslk"
    b"0ayQo+aomBqUr91yuTrYv3n/4f1tP3bq85/8tU99dbXzjZ/8n//pJ2/1ol/71D/+9d95MdnGhry/acXmL1+YWSs41XqzhupVQVYdaBO6ejERicZZ"
    b"BFTvtLudigX8ICpZdlAuV6rN9d3rd2+u+6lzX/70pz7/zGrzwQ/+6q//1Ru91KnfYWvzxXjl8OGbb9xZLxcj80SIA0Agc2klFFObkKCWUtHVyFpW"
    b"devdfr/JYgR2kiQyecUG+hmcXP2Nvdu3tirZy1/97U/9zjPL5dvv/+Tf/ugb68ULX/rMZ373xKq9df/11+7tNNQ4c+BJkpodkDpQCU653qiyC2Ti"
    b"0ehamvn+rT4ImbVcMpFMZUGUDZSuqYF4cvP6ze26vPri4194/MScuvX6+//ye29sm0unvvLF3z+1qLT2ju4e7TStYmKViHkhf04QHIcQr5ZWTMXZ"
    b"nDC/utZstapwwjPgzYHX53O9WmYmnOZg62B/o6GuXnj6ia+empe7R299651Xdv3k5RNPP3N6Me/2dg/21ttllXgvgHPQaV0rphdAjdVUihl2mbyE"
    b"QjSQPmyVF/Kg7DCEHDXcO4QRo93dQVVPXDv1zPOn5wrVbTZF9/daWvTaxQsX5xLslGx22iRSC9e1lCf2nTw7p3D61jwWVCQBYQM+L2D/c4StE+q9"
    b"hsXJLtHzxKa0VTFykZlLl66u5K3m5t7+9qBmFpKx6FoKj2BxJD3A4Q5NC43rANkcAL9TAh4IiHuqiwr2S+YkFwsSBRaEjnerjVav364YebZKr8wh"
    b"+umtE2e2CnXQQoFDE9kRCbpxND2jH5nQSlwbgmD24DQvhBaXXwmAa516TsiY2iy47A36rcAspdcikbUkewK0+GP6a9XA0aQcmG7YiWq5vEeSoCEK"
    b"CHTy0F51uDyxKbR/uY6lTuhpLm7Bi6iy7ga1VqvB7K5EJDolwRxDBiuAsScCIZkEWw2L+uscIfHKuxJJVZtwV4YW6lnAqTRDfWy4UgYQHqSCrvCm"
    b"OaDaKTLx6NXzSqjCZbKFqLMp4gveIif8ICF/Gcp8apMmTZTAYQcCfpYrGldJZ5NBdWKhhq0LBe6w8VWIP06TmorRwkR36PxNCu0u9SmEkslaKLyu"
    b"hdWmUP9U+GyhGvd0IXFSkZr21iZKjtCZ9jm+3RaNC1w1XBPof00d9wePq2fTYho/TVxDfMdB6pRvD4Xf9eka3HGV6o/gbjU+7GuqMspz8iZHV33I"
    b"72g/5etD2V0fGWXqvXxorezvICfyM3RGfv710wuQ2iPfGj+7mDT5QBjNHa+985iV64WMmXVZ6KuzU1pXw057CnoNU6hskKQuKe2S9AV9HggVUPCa"
    b"LGBSwWbKNhR2JNpKsUjZzyySETH5j1isif+gg2iX/SGbjgTNOfxAcQyAhtlvK2wQC3LqNnP3NDCcQjkQUbcBglSFDctGwfPIFhh4dUPGDViGbDiy"
    b"6rIRWFzCDBDa+iQpUGVbBYcGeFp1SzbskqWXfK0EAmnTBOEUlSeQu1BMA4yuJkSuTEnyTRndn0hZuEZe99j4BdOV8VcVvByGrQImpKiQWjM1W897"
    b"tsweh92FrWkW7sKxiia0lD0HQSSbDfZXmT1XpSh5JdspsKuxjSabpmrKlpl3jJJrlCy7yMZgF2DW37JLbHJsSS7Lmi1hnlyt4BvQJrTySiAZdsEz"
    b"ci4bFHDNssmcdkeWLFeRLFMyKtlSraQ5RUcvOSzwK6i2arJbMIqBVmCfUW1TYW/SoYQM4EmmojiYfwnnryRbmFzmaBkkDanoHrsPg11ItZyCBpJa"
    b"TZWsQCqSNWGzIeP1O2qR5PVQ1mO/jOcAuBckYZpk2iR1rCiIyRW2HiwTZom9I/a6FKQSFMI8oe2WMMHsQ5bC3jOWJZJFDpIQbO3gAhpJ4VECBbS5"
    b"eCM6h14TLzSIXOlTAJSxSyEphW/IsXNI6gQCN/R++fGMq2pkbTEZKmGS2dga8UQjsYCJ0g1gt2kXmQTwgYwmdOaJ6cEBK4nDMU1oWTLRYs3rcTx7"
    b"Kkm6VmKOlqajtwl4KMIwkVgftxKcsjrMKfHUkVu2DZNFqj68Gi/wbVhL10CMBjwq6Ha5ZDbp88BHIMpxyvCSkTbCPnmyeJQztH3X0G3EZYDqV1gg"
    b"BCF0S0FukXsniioX8sRAI9SwKVkB+gE0HZrCyDKPgNDRaE90mCdioPDowy+p1zwT5HKOUoK4uIwcuayg35pg6pQ/ZXNHiVsL2CL2pnQCAgOjLSty"
    b"keRpHDC21Rqgma3V675JqtoanCkDFFPoHmdxIBwTChBdC9g+cl+BRLP4QYXkM2iNqb818NgaLjdaFcf2WXxVZvPgVzy1AOYiGcEg7jLDvFgds0FN"
    b"bEibULciEPr8UKV0MfnMMhutbIFZtl1DEqDRrNgIHTwN7fiaXMimWYDJ/siV+MoyXWINdMvEcUewLfQAqKEmEbtVs1JzdcNv9ZplzwsarbrDFrnn"
    b"6UXAreViJgXwMHpHeL4W2Ogyl1kjBg5dtDlyogpiHLSAA7TKLRZAetQl6CC/a+kFIm0qZFKCYlAmJKQjyD2IuoRyYYQeRFJK8BuodrVRsa1ye9hv"
    b"lD2wEvg6VORVAE0BDeRIUJlnQl0u1oaGW1eUDnjoI0+YQaygUfNsv9Hrtyqgaqj6Fu9XJfrKTC4PClBgcE2O/EerqEdNi7bIkMHRl0JCDIDhq57t"
    b"1Tos5kGPKZIrYFxD9yundiTiA54+Ef3A9GIcSoEIipaQ60VWDL9WC1w3gAReha5tE3Mh+Ew52SXbNISiMPnrIIZMhAuhbBUPsAhWz44500cJzCP+"
    b"2Rqmmtx6GaktcJziD+JWJS13ChFcwSMTotEEAQh35VHGII6MgPpoPVtkYznpyZjLZUJUYo77Z6dE58b4QMMSPcC2EN0L3XchjMchI49IHny4N8lj"
    b"BGu6XVdcLnQlP1ID4aOgXrxLd/J17N61v4s2wk/3tf8O4xxHmhkfLZqg/Rxm9t8RazUNWvyQ9xICsLRxcSJUkDB07bgchhC6m4ZshdoW08sqhECO"
    b"fXlBixPugsnPplCtIfxqvBwn62+69nB8SR5fpdMKKGNNy2Nf07vuwwQpLQiw4DSpULuFRoJ3eUFBGwJOwxOSYLJ2SHTF41+Xn0ZAf1lA3pNcXiE0"
    b"CvxM5ORJ+uTDnBcI2Q8SCK0RlF4p5TOpJLqsSLmKV1TIYrITHz9AZjggYiAyBvSDao3Ll6JxMBlbWwN/LW94wNltUE8gL9e6nOzJRyaPUjIo6TTB"
    b"4wwK8GwyFlmNrMXTBcVwqe/QpaR9nriUIRZI6SOfoFfUQOGDrxD9V8z3zibX8GnwPgoRGqjdIbFH5R4vALVFgCG5E4ckV6vX63ZARJlPRleWllai"
    b"wIm4mI4K8OdFYAAKMvyWWoMZD3THKMQUoJrooVvfGPWhu51cWZi9NrsYTUuAVXQ7rRqy8Kl4LJ5i4zEvoM2xe2opn06mciXNaw629g4Pdtdbnpxa"
    b"unrx/PnLC7G8WelA/aEdGMVUdHlpGX06aD/a3Bh2qraSTyKXlpas2nDv5p37tw/W63py4cKp555/8dJS1mqM9q4f7kANMLpw9fLMUrzoQsDucI9E"
    b"hNaW5mbnV+Ilp7l+/d7LD16+td22s8uXXnj+uVMXFpJqldpU+3UrH1ueZU+SUcvt9Z09KBtahURkaWEpksjr7GfsynduHW61PTm+cOXcmXNXFhOS"
    b"2xysb446FRP8pfNLbBqcWndET2LJ2cRalNBhLvvZ9sGNG4d7gOElF6+cP3vu8iK7I1TW+q2yjnewGs/I+PDm+qAFUEYsEokmMkUVcon99d3rN2/e"
    b"2BvWjMzSpdOnTp2biRZcSPyN2mW9AGRhqqh7tTY0rHzIDRIBA+0Z5ocO9o7uP3j5aLuprV0+8dXf/9rJq2iq3T882Or4Wi4OalLZ8iv1eq1Ma0SQ"
    b"ZMEX0/3G6MZLD1975ebIz8yc+toTTz53MSIFg5393Y2WDzxHHAAoQo5g1REkg8gqkE41Kv29O69+47V7u3Vp+ezTTz757LnFvNscbm0N2xVLQeYV"
    b"XrYlUnoOuUemaMbM67XBwf1XX71/0LWSc2dPnjxzZSmlOmWUFLDhsQ+R/AShPvM96y0sNFPOZ6hTUmGve//OKw/uHvbd3OKFF06cOj8TYUF2rQVF"
    b"xyawK1I+HceGlZkbB2Lyqkv9v6BALxq1Ia790mHXTM7i2pcXEyUDtP1s17UbVd+Ucqm1KFvlmLka8cGg34aYyPNadXR4/9WHd7Zranz+0oVLV9nS"
    b"SGZZLMte2QaKnWzDJ1BYk1ADo48DvUbMSllgvQ7uPnjp5kZFSa7Mz8zMzs7MLbE9Uh9s7Wz2gXODsBVaxCH0CIJoem1Elx9PSeXB9Zce3N3ruhL7"
    b"nXh0ee7KldlIzmoM1gedGp0/ciEFyUHZrjRIwABHmlZE1SRddNpb12/d2l9vsXijkIosXLtyZS6a04mDtQ6uV5eo9tnupnYmOtUIZEXOpGxVelsH"
    b"JAsKVv3E6gJtKdnEoUZHmKsTR2SJ+lWAmQwg9ikJ7hUjaK9v72wO2vWKb8mZtWVIEaLxD6dYtUYyCCGFGq/V+XQao6O4kC/qQWed7R800AYOEFTs"
    b"XIuDV56OtoC4x5nhlanh1eJ6W2iBJrsDaox6i51hnU67VXM1dFQmk3wxmcSDztPRCrYVZcmJy8mlAx0mSnMr6LKlY9kHxTtbm/h4kffmUMFf8MAB"
    b"iWHzVL8TsuagEScIIFjaAMUxuJLYIUy09EIPlgcMImtNxpMrftlEiEI59Ao0Eni/J/BV5JUTuQ+l6IUGmeCB5Hl+m3cSc61rCqKE+pjKeR4nbHfK"
    b"lCnXjomPcc4giye9BSZFH7sAk39/wME1wozERJr6I5LMP8vlMif3Mpa11v/WetTGh6eiNX06gzkG0guHy5huouECZHooeaaNvTRdpEMn/hxlQrXj"
    b"gmImpZTC7igBxDfEaJSuCfXGVEqO8lvRoMFk0l/xy+O0DsmXYdTxd5YKITLDVPBT1TQkW5ccTTNl5rowD8K2SraquiXbzLtm0dEVJDJVDGxRykqy"
    b"LElHslS3JMsumjb7RBGfYLtQMSxFcxSFHUu2prjM4ki2XbTMkoU8q2ZrGkSmkExhMb7FfgniaIapUXJXI3gY83WQKqM4FBlRFRlcZHV5ZlmlpLEe"
    b"TgPSaMi8UQKL9rNFz4URkCtlD2pSzphd3VJ0Ez+ge0HaFJdGHhb/R0IWCWNbhZaWCZ5a9IQix0xZ5/Gkovucxf66ztfy+PVqIs2NexOvULwalQPh"
    b"dA6+I3SjYLsS/eqik42oIelf1O0Xcr2KRUb9F44X5l48j512xMeFGzXoUyEhK1dE5OqGYv2YovnC9cEtFXABBpcoYnESUYFRQas6pa5kTijFuzoI"
    b"0ifCXsv2KmXXr0E0hiik2F24RLUgEixgWJQkTkzFvGVZ45BBrDTeFOJUW1UvaPW6tTIzV1X0HzsQmFM0QgmAXJF9FiBHZC4lhdcQAD80OVeU1+zV"
    b"3aA76tV8UDW7QNGZSh5twMVUqgikBkYogUFQA0QFwD3ThaajBaZmq9zst7xyZ4AGYr9JYgeKqaUiqZJUSMbSJbmUy8AkqSXJclFS8HwbPrvH6U1t"
    b"06722r5TaffaHvOoyug9KahKdm2NXT2fSBR1kjRxArBCu0EAHmb427rNLCsvTbrNhuc3mG2oeqC8BJuiIufAmFDIoVbP3gTK9MSpUSY5SnZdXiFF"
    b"3km1qi329M3eoBO4qIWbhUy2JGfBNijlk6mCrFqmqlh+mZ6XXQA5YwKFofNWKql2rdMsAzMC6iEv8NRsMsmuHV9hs8C8JuZLIJEE8Si0EfhlyA06"
    b"yGexY4OtlKLEXIhOwPzBrWGNTU7ZV5OrkVQhG1teTYIaO6+41Zpn2X615lsQCbeR1wWPF2I5XS1KZm00bAS1zvpGw1bZ/RrZ5fkIu4XYalK2XFvX"
    b"gJz2VM0rs+mRsHrYItFsMJBrNjrW1ermVqtc6Wzvti25ZLhGemlmMVNiA0SLfsVh77zSabhsvtzAlgtFjRxS5FfZ5QzH0oo5tbm53qpWWlu7bUfO"
    b"Sw4g3wuJQiEZBXCl6hlmudOBBJjhshHyRcjdKTKkAHAogS2i5G9sdypBfbTd89V8TtFLa9euRfNsHcXzUFhzDYdtFU8pKuzXpXxBQVs4suFlPLOB"
    b"TnyntzFo1aqddYQsybwqJRZnF1PgJS2qfrtTc0EK5gGYUFKBelZsICgQVNoaz/DZzX633Wy2B4OGI2czBXhqC5EsstqqU+u0Ky5K+xZQQyUkQAHk"
    b"oUyrBzp0eFBmvQvakjZEn9RcplBicdJSLAdaObBxIHXN3AtTppsg6hQwvWA3gDsADoVVa0NPh22JOosiMrlcJr66ssYiFpS82IusuXRgKwXQfeJE"
    b"AgFmwNls0DZUYOFcB0/R6feabCqZ45yOra5EUyXE+eTnA6sG/lnq6sJPaeV7nBccSjVGBSEPnDYWMxXSqQwE0KG6De8MmMkyycQQqQvQMAbFGERG"
    b"CWc9x1zGSgsyNuB1rJhF5n9n0gnE4WCaoAQ1Al8EQyGliU3EIzaBcIniz6x1+ctoN6tWkd1DFm5fhr14Ltzj8DwA51+A00W4DzAFClZfxWLnCr0N"
    b"oLKKlDhmkUC+pFmcioXyECXy4rSQXMHliQQO21DZG2NT2aC4CCEQl8AqhWBP3lMt81vg7XXCjGiC0JmdV9DmoiSxDcQ5AUuVSZeuOk7CkOfohGzV"
    b"E+Qw2geY3+3TDXPlxZIskA4ap1osjfM6gpWbAP5h8sqw+Qic85H0zgp8BI731aArRGOOR0BJZ8pzo1iqBjI0DvAgyniSIRK4Dj6NSsgybrvckulh"
    b"8zpExmo0AAfog70HK493F8C4UoVCVjlQmFxwXhsIPVgHtBCBFw5ApE0yf3yZ2toV+dgAfBpC2nmirQenJgkIA/csHx9ADQdQNO7schySJRAVMNdT"
    b"A8AGjwcIETQar4goAkpDpUVOqc7pLh2EahWfJtGghgI+55pgAFLDzwsmcoFGMTgFp0lNE4i1ws8LnLE29Xm+EKY+74Q1ROICFe2cvIhDy0bMvdB9"
    b"FlUONRRRtsNeE5Icc8PPE3EpVak4mUJ4fboBLiMQwnwmH7fohACLON8jAnik8FLN+PM0ZKgEPQbLWIKaiCjZvTA2CyE/ashNJAYIScS18eIRA+AR"
    b"BIU5La8wW/voAMpkgJDUXzAuCekxqubQAGEspgi5Az4pygSjFfYDm2PMuM9vgLTDjDGmSoSBypjJXQmZ8kMwPK1iwrF5/AnELh2PEIpaj+PKkJd+"
    b"OkXMqag8Tox/bAxtfBfK8TGm09LjL/sDg/DWC008+qODTElzW2N1blso0XlTg0xI4RURJofDCQWC6fnkAwkRAvcDowh6f2W8wnh/9XQtalKOsqZe"
    b"jivo0kKCrnChTiuGa/oHJkW8pPB+eFZckJFp4bsNB+LcORMeCiMkrw3H0T84kkDEjcFu6uSOxjy44+kxJpE/cXIcfzwjFEHnCYypu9ImghHh2TFV"
    b"rBOXsJzpN8c343j9quMahfgmBAyaE27eSSVEDEhNYVQZhkNkqByaIIfWLex0n3TUhPclqtLjdpswJQJgIjigUVrlPWYyVawlyorxo1MNW9uOn1iC"
    b"9ZknKMaIPwIJ2j6X6uSyDo5BhybXskIHiuA+5nUSUY0VhZEJF8mYSUZAF4EHRQqU/ATqU0PeL1+UVSElgMBS9OSFBCviAAqryVwzYIqnhs+6U+2M"
    b"tjZYlAc2uVwmGYslgKWHSB/HokpE3a9xg8vr58IykSU1RQeMEqa3SBsa55bT3Ng/3Ok4xXg0lkjE47Fk0ar31/sNX4c3UcwDO4H8ZiNwqIUJniXk"
    b"XXn7I4X6sEHA/Drh+SFWtlnZuHX/zk61uDpzdW55NRrPm82t6zepG2BlJcpiu6LmNvqjfsORMgBIw5DCSakGlP0u8ZklMQ9D4RBa3tPHifeM6vbd"
    b"+4fN4uKlC9dWkrmCWhnduHNj5Kbnr1xbTuRks9zora/3AimxshxNlww4rNV6DeTx4MYnyw4Hg0gy0YHgiFQ7b+XQ7Nb+nTs7lez85cuzq/F00Wof"
    b"3L29Uy9FZq/Nr6YKig1qhGHdSK8uR5J5Iiurt5oVq8SGz5aI4xwpWIs4OGXu0RCNjgaBBzhkjb07tza81PzVmUXUp5zu/tH1UbkQmZ9fWmMussPe"
    b"xHo30NLRKGpfmulVoPWlczVFapOiJg/ivDWoooamO+wQIKgdXdEqO7dvDKzY3NwyMr05vbl76/rAzUWXV9ZS2VxRK/c2NrplNb0WSxfQVGlVGu1W"
    b"GaAUiDOylWqC/tOQWHygcyAVGJcMdM5xeh69tnvn1sCILy5H4slEPKWySbsxcAuJtbUE+8oo5f7mZq+s5aEhyrZDAWLBdY8FblBGKOaK1NKEYFil"
    b"LAGYPj2HYDo6z8GYjd2j6wMzuboaS8TXogm1dXD7cODJbGkmoisr8VK5vzFqV9ABm88k2AI2gwbEY00InLPLltATweHYiPQpuW0Jn5DMi2LU99gV"
    b"7EI6nYqvzs+tFOvbhzu9GgsWSin299WcVSU9YtQ1svFoPAtKAxK5YZF4AckVqHCSGig6I+jwFCKtJrnVklreuL7fc8GblYrMzy7nyoONQbPWAM1p"
    b"dHExklGY3QoanW4dGPg05FpLCpt6KvySn1zi/Yk8YOKKKcqkmU03g+Hedttlb0zKRBbmV3JOq9Os1dvdlldKRNcSaQjH2tV2pwF+aw3tRkBYhTUG"
    b"vNoSyQRo8CxCDlQhBgNAm13bONzr+RApS63Mzi6n9UqtUmsPR52yVsignyGZLuhUTEVcSa0AdPhx0D4JKpO6VFE06JJvb1HmUFLc7tZGt1FrNHw1"
    b"s7q4FMvkMxnZ7/Tbdeas+5aSi8fTeRboShZngUdnEwtQSalK0mwiTkepArZBpqZidC3ZJIRqeK1Bt172yhXfyK2tpfKFfDojOcwL91yvUnE1tggp"
    b"y1bSCFkHQJylUu6viGWPjUvJLhPf0mEHfxmF4vpg1Gs1mu0G0kWpdCoZj6XAy+i4QQ1tEhSZ5gDDYh+gNmfirDco0AIrqDypVEyI/GXNa3aadWht"
    b"VtlEyqV8OhaNZ4rsQCYyBWjXoIQtcZUoGcehxbNiPCTAHGAnhXGcaBPw6vVKUMER5VBDajGbIT1mdgxgJxg2T1vy4xvpXnRK26R7JVxciofJ0lHi"
    b"mf0OGOWDaoONCe8GHSBUU+HimhKJXKthQ3gY01FBxeFc/GGDqiocIRVqpZBPINvseZyKl5PlcaxfGKdp/CY0gbbkJh9tDyHvGYnZqjrlGTzSOCO9"
    b"O+qD5XJHUpGSu9ha1DHMP8XjVeLCIVMvGH74mMgCQooBQiCh5i+1zKtcdZkUeRXam3ww/swm5zMT9ybCCaovEUMw0dTyOE/noahCURgpUIfSVAKe"
    b"EoYx3AEX3R48TBQyZ0KUwgxBefxEmigrCXIiQ3/U6eWy0lMDcShJqHKmqRO1qolqlvqIgBf3NUhd2XHFMFOjTCSvJP7PMdGsiQzY9CBeeCv22KFT"
    b"jwlnPSLfJSpejzzPcbWOMY5OmRpBmUbTGeNOGqoqcB05h2PxRLuOcCqnQpxHxuAUgI8ohkyNIGCEqjL1pX6gB2gyQIgFHH987NhOf4WFPT4AhyHR"
    b"Y4RgJGtSh9T1sACpfhAEqIk8DEciOlOfN6curz1yB9Of5kBoO/w0l2IRF+feoxZGUB8YIfSYaJu43FezBZPzOLWmfvhn+bXDiRNesWNbxwuwH/lh"
    b"IUXHHUTCMgu9P2scqKtjFGYYtAvmSR3kAhyqLWoV+JYq3NTaoYmPKuIf/vyaNq7rULmZCyqGH8aPeU2NB2iTmHwcxXKlNhsFrTLy29DAgNmy6GzE"
    b"Yc3ZuY+tNX7k8r4pLgtPxxp9mrTtcWnHJiIGXcSGsqIeuzjdFbMeeEYiyARjvAfBGvq0DX9F5w1vqggHCQbDHyU8yC1YQM72yyKAssWGKjsALnN5"
    b"D0NIa/JgkjqtNc41Qv0Chk72HoIdUEyp+hban1l8gptXVHp0fnm+TWVJ4R6UxjXYUaB0mXGw/CpYpsr1qoe78S124jsWN2EqT6+R+SejQZaID8Cr"
    b"07DCnmWXa/XAsYNGzTWgN4pOBIc5FKow74owFcTyjpEUnbNoGBpPOuLCDosk64EHwTx2P0ipY3iLc1PQ5TXmnpCcPR9F4jk0bQoxYKIy6RIyHB3y"
    b"gc0GLtvoFbHGz8JHwBAy83Uo2aLBoKFGOEllsGkpW1bQbFZdt9JqlU0rqIK9F3VGjp4oFgoSlTqpFUIRPSdhHwTPu2HvEEWsBdJYujVMlB+UScjP"
    b"MjggHcEYqZBSPA7POmSrt0wqwokTAAYZfLsWSZ4D+F+reFTAsDnZBRkpKoRQ/VXYZXxOlJxxJvCc4pi0VjMd6L8wz5u5WdDfdV1O2IAzg2dWibig"
    b"RGJvtI75IW2J45k8Oa4KJEApmkFDekDzQzK4TBkcvFCYeky+hCELnJJayCsZwqaTyXGdCV2QLrh54NnY5PcB7FUG+ocLO1ocnUKY8wLX5ePqQBxX"
    b"M5bqtCdnmjk+S4lZhneakN4jQDM8QURFIV6lILkhLl5VlLjyJo0bmjh32gHhyUQ6dTT8gA5GR4hzcbipwNNIXGeUkE4lkUEWEc5EcMn+MNszLljw"
    b"s37K1IfkI8cVMqd8jg8ovh6DsxsiXSvMnzAiNs8vGY84ANNSsmGidAKeGYvJhtjesYNC78Ge+CYfNvAxx+L4yKETOBlYeE9TA1vW2GMJ3YVwUGVi"
    b"u7TjNzwZO3QyzfCGQ08gfBvHbeKj434EzD/0jsjE2+Ju7fC98Tc3TomH2eipezX0sE3WnNynPmbbtF2OEvDCOTBDWl4e9CtjMQSe1ta0KXKsyb/F"
    b"SjMFDIxLpvncLxXN0ryNmecLRTllKs0d9kpYj3ZKhEPC9UfvNS9A2+aEKktkdaeDAG3MvWxO8szhaoUN5NGJ46A26/DjiCaKCmRUnJLCm+TKJ2M2"
    b"51DbWTR282obCkVlZoMckoEBiQCHsWpULJQ1kj9VOW0P6XRwXDodCNxzNIVgMf7mwTFwKswgMetaCRwdOSzQW7M4GCOJ8RTeTqeG7FL0bCTexo9+"
    b"k/thpl/FgV9pNALbdAJQueGMUSlqB52PxIIfdvAzK4+QGPkrUh40ObU1P7RJFIVOQMSyPu4OWot2EABICimMUh4FeiWfk3QWM+eLKnr+KBtDPZbg"
    b"5GZmyLW4UC63moidvUbDt+xKux2YmgV8A2TRTI10GUwlny0ZplIEN5xGPgA7zZH95B6XQxbRpDY/k8gGDK9Rx921WoGpGp5vyYV8iQ1XzBVU09IK"
    b"dHe8IY3Np2I4LnwXnwAFuEcylmDmMqgk4jZbge1WW1Au0B3gbbI5xdSLmaxkWnoxW9QJhVDSiPlFQ7eiBpZAtgRswoRCcMog68z8K6feqnp+rQVF"
    b"AnJ2iplMSYOUKXtIDclD4C0LRZW9HUmGoC8sFzBA9ErRfcfGEd6U5tZb0Ort9pplIsMH93tBlvFvDblTdKCxdQIIjK4AeUHeNUAobPExVxdk81QQ"
    b"xh+6U++0alWQwVQdtCcqeTBylnIQaCUfCjOigbEVzYpohxROv80DdWWyrdlu8VtcP3N71CrDdKmAGGWyIAnMI+MhKaYH/wOulkO7GwYZm4G7XOT6"
    b"KRqxjRlW0F0f9XvD7b2NdhmNsaV0ZGE5lk7HIrGcAhcKHQbkS4P3nrSxTSrWcx5BOhmUsCLn1kdbG4P+iI3WchVmpbOxhatzkXQmGUsWdBc3Qr2h"
    b"ps72CjpFLdDggahNk4E3EV41Ict0y2uy0YZ9PGnDApduOjJ3bW41lc9nc5IVoOWBeUlsPbBFS7z08MAtavRUkO8ucekaTl1ouo3Rzuag2xsC1FNI"
    b"JZLJ2NK12dV0iT2A5lTq0N6hN8i2HEcAwvM3aZ54IUNAKxx617XB1ka/3eoO+3Uzn4gnkvGVufnVtAygp1tlbiqbLHZdnd4uX/ooNau8PI++Vjry"
    b"oFXJXNn+1uag02z1eg27lIisJRORpcWVlGxCQrxSB3UqjkagsKn3kdjKbEr60Lqg7lwqzLmWBb6u9W6z0WjWPTm5uhyNx6Or0WQJafQgqNZJtYiX"
    b"w3gimstSUlsBGTjNDJGQ7P5qnX6/26rX2DlnFJNr0TWCa5eIr0YAtoEyRByg87ORjl2NLAZPy3CbjUpPrTvcGHUhdVl2lGw8shJJZPIoEYF6ib1J"
    b"wfxIIYDB6Sq5k8XpFrWxM8ROKDtodvu9ds0nMiApD+0NKGJx/9EhjkYq2BDi1uKyThzVq4k5E94h+5MZmGar1UATDgBYEgBNBS4LKli0BaJAFOLc"
    b"KfHyMcV2SCUHritUC7kisfCvhQdxHGjDkwT2xI6LtKE+yUvqnPCKN6VyYVBq9lYFmFSfwC4maImwnhl6qWN5AoxGYr/cdTKp3MF9RtGRGtYoQ8II"
    b"Y0z+LW5Pn6JvAZkKdxu4Zqg+BlIQbEoUlolc0pzqAZ1gYXRtTIkyGY43MXvHS8uib1UN4RTm2Ce0xlx6E4oVkU8yKAkhYBKPDCiVQgdEmeZ5Mc3x"
    b"gMfkKcZpGVuARzy6R1egR2gCSahLmYKdGKY5Vfj+YCefoMChEogoWYu+NFWkh3nHbnifU7c5zqCZU0HZmFRGdCBDpTfwPQElQ+WJH9khk9AUp6Ax"
    b"gbeE2HnR2SgAYuGbsstVqDNRwAy3kwJHiSDNAoEQsvSMXTnylY4981iqYYKxN71Gu9djjo8qlI9z1N7mcZiuJnqnZZULkthcaoR7vKo+nYsOLyH4"
    b"Q2nhqZrX6A76TV9DxUGQ2oI1uFK2dVmSxbvjlLowwtyZhlMUOrAU84qyGpdSFgBtelSn2hutDxp2MbUWA2IYBySzAg2UkUmFm6if0NEeUJUQRI/g"
    b"4iRAATTf+GsmNRmyZYroiDe4kcTV3FZv0K3oWfD7FqhLsMxO8wDtfCmgOnEuusRjK6MvUZ7I+qJVEeNTtMPfB5dA1sJcN2aJSPjN2nBjs1/VUmhY"
    b"TBXwGK1Op+7p0HFP59DUw/x64vJjD4aKP5DE0I+zYSbZtCocfohXBMeNQI5jDJpK/gLXinHqw/VhJ5Djy0tEhehWaq1Oq+oouSSeUCHhmwqv/WaZ"
    b"0QEzoYtmKMcmdwFiiySwB3YClZ5QVuGxQmbcJNpfCYcAxcqWHXR6vaYvJ6ORtURONVzqUwtsOZdOJLMlHeRTlLzQCc5aVIgAjFBAGsmMyzhOsJUM"
    b"vj1J4Upo8Ok8KykEdyx+sDEnkj0O8zXiiVReRYdSmdAjMtYg8wo4Xhf0IypnE4ZquG0ZYYEC64MSwBzZx0teggyUpzLHZQYjPPF0swygKbtqco09"
    b"Jnt91G6KDq58Ns1WCYQhqceMEDEImUyHeqQ4S/JYqds0xmCQ47kOfvjq+iN9QqZbrTcbFVvKJuPJHKgfmafO7RU1yaoQgYCvJgk3lowyhyKI/l34"
    b"G/yAVFXuBnKxiqlagFiqgqWYn1I8DIOTZBZT8bVkAazaFerEZcuvmGfr3nSpwgzQQ0kRJzPZP2w89tqYQcdfNIE3InwHpy8D2lofM39Rukw9TkOL"
    b"v3goP5aNYmKN+bkGO1ag8EdrpEgRl0cym5zjk7mVRMpC1LykrcZhK7rOwV2ExeXQGEEibEwONvGOxRsXxg5UgVB6yCeTbOZtenhD5TUytCIjDQ6E"
    b"STHUMeTHPDz4ksIByHhPqkAJ6iFvMMXYPAtLvT26OqUPFPLpsv/iBpVq2dEg213UXHrL2jgRRdk2Us8jVUzLGjfXcHpr7nuGKpsTZ2WKQXjCmzYl"
    b"uyTKh0jnej7XZSUADdaycENUob9F8liC/s4U8CA64fFfuTyWOmGOm6x0Y/paH0auJfBrFBJxiSprLAcfZohM7iDz/naRUdKmWIvNKYmqiQbMNE/B"
    b"R6tj8QwOInTec87dbG2CTOQ5FX47IQ3yB5r7xlf/cBYxTf9ouSRDbMexuT8uJmb8DEGm/zoqDONDhv/Am9L+2zBtTPNLfyQh2885Pn4+Dz//+m/3"
    b"9f8DfrILyg=="
)


if __name__ == "__main__":
    main()
