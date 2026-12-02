"""派工领域规则、数据库迁移与权限边界。"""

import json
import sqlite3
from datetime import datetime, timedelta


ORDER_STATUS = (
    "pending",
    "assigned",
    "in_progress",
    "completion_review",
    "completed",
    "cancelled",
    "abnormal",
)
ACTIVE_ORDER_STATUS = ("assigned", "in_progress", "completion_review")
VISIBLE_ORDER_STATUS = ("pending", "assigned", "in_progress", "completion_review")
TRANSFER_REASON = (
    "临时生病",
    "家庭急事",
    "交通受阻",
    "设备故障",
    "排班临时冲突",
    "能力不匹配",
    "派单错误",
    "其他紧急情况",
)
TRANSFER_STATUS = ("awaiting_lead", "open", "accepted", "rejected", "withdrawn", "expired")
TIME_REVIEW_KIND = ("early_end", "retro_start", "retro_end", "team_dispute")
TIME_REVIEW_STATUS = ("pending", "approved", "rejected", "withdrawn")
ABSENCE_TYPES = ("leave", "travel")
ABSENCE_LABELS = {"leave": "请假", "travel": "出差"}


def table_columns(conn, table):
    return {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}


def ensure_columns(conn, table, columns):
    existing = table_columns(conn, table)
    for name, declaration in columns.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")


def _assert_unique(conn, table, fields, label):
    cols = ",".join(fields)
    duplicate = conn.execute(
        f"SELECT {cols},COUNT(*) count FROM {table} GROUP BY {cols} HAVING COUNT(*)>1 LIMIT 1"
    ).fetchone()
    if duplicate:
        values = " / ".join(str(duplicate[field]) for field in fields)
        raise RuntimeError(f"{label}存在重名数据：{values}，请先由管理员确认后再迁移")


def migrate(conn):
    """把历史库原地迁移为具备状态、权限和责任链的结构。"""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS order_events(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          order_id INTEGER NOT NULL,
          event_type TEXT NOT NULL,
          from_status TEXT DEFAULT '',
          to_status TEXT DEFAULT '',
          actor_id TEXT DEFAULT '',
          actor_name TEXT DEFAULT '',
          detail TEXT DEFAULT '',
          created_at TEXT NOT NULL,
          FOREIGN KEY(order_id) REFERENCES orders(id)
        );
        CREATE TABLE IF NOT EXISTS transfers(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          order_id INTEGER NOT NULL,
          requester_id TEXT NOT NULL,
          requester_name TEXT NOT NULL,
          target_id TEXT DEFAULT '',
          target_name TEXT DEFAULT '',
          reason_code TEXT NOT NULL,
          reason_detail TEXT DEFAULT '',
          status TEXT NOT NULL,
          requires_lead INTEGER NOT NULL DEFAULT 0,
          approved_by TEXT DEFAULT '',
          approved_at TEXT DEFAULT '',
          accepted_by TEXT DEFAULT '',
          accepted_at TEXT DEFAULT '',
          resolved_at TEXT DEFAULT '',
          created_at TEXT NOT NULL,
          FOREIGN KEY(order_id) REFERENCES orders(id),
          FOREIGN KEY(requester_id) REFERENCES users(open_id)
        );
        CREATE TABLE IF NOT EXISTS uploads(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          token TEXT NOT NULL UNIQUE,
          path TEXT NOT NULL UNIQUE,
          kind TEXT NOT NULL,
          owner_id TEXT NOT NULL,
          order_id INTEGER,
          status TEXT NOT NULL DEFAULT 'pending',
          size INTEGER NOT NULL DEFAULT 0,
          created_at TEXT NOT NULL,
          claimed_at TEXT DEFAULT '',
          FOREIGN KEY(owner_id) REFERENCES users(open_id),
          FOREIGN KEY(order_id) REFERENCES orders(id)
        );
        DROP TABLE IF EXISTS worker_skills;
        CREATE TABLE IF NOT EXISTS work_sessions(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          order_id INTEGER NOT NULL,
          worker_id TEXT NOT NULL,
          started_at TEXT NOT NULL,
          ended_at TEXT DEFAULT '',
          end_reason TEXT DEFAULT '',
          FOREIGN KEY(order_id) REFERENCES orders(id),
          FOREIGN KEY(worker_id) REFERENCES users(open_id)
        );
        CREATE TABLE IF NOT EXISTS time_reviews(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          order_id INTEGER NOT NULL,
          worker_id TEXT NOT NULL,
          kind TEXT NOT NULL,
          proposed_at TEXT DEFAULT '',
          original_at TEXT DEFAULT '',
          note TEXT DEFAULT '',
          reason TEXT DEFAULT '',
          status TEXT NOT NULL DEFAULT 'pending',
          requested_by TEXT NOT NULL,
          requested_name TEXT NOT NULL,
          requested_at TEXT NOT NULL,
          resolved_by TEXT DEFAULT '',
          resolved_name TEXT DEFAULT '',
          resolved_at TEXT DEFAULT '',
          resolution_note TEXT DEFAULT '',
          FOREIGN KEY(order_id) REFERENCES orders(id),
          FOREIGN KEY(worker_id) REFERENCES users(open_id)
        );
        CREATE TABLE IF NOT EXISTS notification_outbox(
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          kind TEXT NOT NULL DEFAULT 'message',
          recipient_id TEXT DEFAULT '',
          payload TEXT NOT NULL,
          dedupe_key TEXT NOT NULL UNIQUE,
          status TEXT NOT NULL DEFAULT 'pending',
          attempts INTEGER NOT NULL DEFAULT 0,
          available_at TEXT NOT NULL,
          sent_at TEXT DEFAULT '',
          last_error TEXT DEFAULT '',
          created_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS system_health(
          key TEXT PRIMARY KEY,
          value TEXT NOT NULL,
          updated_at TEXT NOT NULL
        );
        CREATE TABLE IF NOT EXISTS staff_shift_overrides(
          worker_id TEXT NOT NULL,
          work_date TEXT NOT NULL,
          shift_id INTEGER,
          is_off INTEGER NOT NULL DEFAULT 0 CHECK(is_off IN (0,1)),
          created_by TEXT NOT NULL,
          created_at TEXT NOT NULL,
          updated_at TEXT NOT NULL,
          PRIMARY KEY(worker_id,work_date),
          FOREIGN KEY(worker_id) REFERENCES users(open_id),
          FOREIGN KEY(shift_id) REFERENCES shifts(id),
          CHECK(
            (is_off=1 AND shift_id IS NULL)
            OR (is_off=0 AND shift_id IS NOT NULL)
          )
        );
        CREATE INDEX IF NOT EXISTS idx_order_events_order ON order_events(order_id,id);
        CREATE INDEX IF NOT EXISTS idx_transfers_order_status ON transfers(order_id,status);
        CREATE INDEX IF NOT EXISTS idx_uploads_owner_status ON uploads(owner_id,status);
        CREATE INDEX IF NOT EXISTS idx_work_sessions_order ON work_sessions(order_id,id);
        CREATE INDEX IF NOT EXISTS idx_time_reviews_order ON time_reviews(order_id,id);
        CREATE INDEX IF NOT EXISTS idx_time_reviews_status ON time_reviews(status,kind,id);
        CREATE INDEX IF NOT EXISTS idx_outbox_status_time ON notification_outbox(status,available_at,id);
        CREATE INDEX IF NOT EXISTS idx_staff_shift_overrides_date
          ON staff_shift_overrides(work_date,worker_id);
        """
    )
    ensure_columns(
        conn,
        "users",
        {
            "team_id": "INTEGER",
            "last_assigned_at": "TEXT DEFAULT ''",
            "absence_type": "TEXT DEFAULT ''",
            "absence_start": "TEXT DEFAULT ''",
            "absence_end": "TEXT DEFAULT ''",
        },
    )
    today_text = datetime.now().strftime("%Y-%m-%d")
    conn.execute(
        """UPDATE users
           SET absence_type='leave',absence_start=?,absence_end=leave_until
           WHERE COALESCE(absence_type,'')='' AND COALESCE(leave_until,'')>=?""",
        (today_text, today_text),
    )
    ensure_columns(
        conn,
        "orders",
        {
            "team_id": "INTEGER",
            "scheduled_start": "TEXT DEFAULT ''",
            "scheduled_end": "TEXT DEFAULT ''",
            "cancelled_at": "TEXT DEFAULT ''",
            "cancelled_by": "TEXT DEFAULT ''",
            "cancel_reason": "TEXT DEFAULT ''",
            "abnormal_at": "TEXT DEFAULT ''",
            "abnormal_reason": "TEXT DEFAULT ''",
            "version": "INTEGER NOT NULL DEFAULT 1",
            "feishu_calendar_id": "TEXT DEFAULT ''",
            "feishu_event_id": "TEXT DEFAULT ''",
            "calendar_synced_version": "INTEGER NOT NULL DEFAULT 0",
        },
    )
    ensure_columns(
        conn,
        "notification_outbox",
        {
            "claimed_at": "TEXT DEFAULT ''",
            "progress": "TEXT DEFAULT ''",
            "external_id": "TEXT DEFAULT ''",
        },
    )

    _assert_unique(conn, "groups", ("name",), "工作组")
    _assert_unique(conn, "sla", ("grp", "task_type"), "同组任务类型")
    _assert_unique(conn, "shifts", ("name",), "班次")
    _assert_unique(conn, "teams", ("name",), "团队")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_groups_name ON groups(name)")
    conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_sla_group_task ON sla(grp,task_type)")

    # 历史状态只迁移一次，保留时间戳与负责人。
    conn.execute("UPDATE orders SET status='pending' WHERE status='wait'")
    conn.execute(
        "UPDATE orders SET status=CASE WHEN COALESCE(started_at,'')='' THEN 'assigned' ELSE 'in_progress' END "
        "WHERE status='working'"
    )
    conn.execute("UPDATE orders SET status='completed' WHERE status='done'")
    conn.execute(
        "UPDATE orders SET team_id=(SELECT id FROM teams WHERE teams.name=orders.team) "
        "WHERE team_id IS NULL"
    )
    for order in conn.execute(
        "SELECT id,date,arrive,minutes,scheduled_start,scheduled_end FROM orders "
        "WHERE COALESCE(scheduled_start,'')='' OR COALESCE(scheduled_end,'')=''"
    ).fetchall():
        start, end = schedule_bounds(order["date"], order["arrive"], order["minutes"] or 30)
        if start and end:
            conn.execute(
                "UPDATE orders SET scheduled_start=?,scheduled_end=? WHERE id=?",
                (format_dt(start), format_dt(end), order["id"]),
            )

    # 日历同步由订单事实自动驱动，确保所有写入入口都走同一条可靠队列。
    conn.executescript(
        """
        DROP TRIGGER IF EXISTS orders_calendar_insert;
        DROP TRIGGER IF EXISTS orders_calendar_update;
        CREATE TRIGGER orders_calendar_insert
        AFTER INSERT ON orders
        BEGIN
          INSERT OR IGNORE INTO notification_outbox(
            kind,recipient_id,payload,dedupe_key,status,attempts,available_at,created_at
          ) VALUES(
            'calendar_sync','',json_object('order_id',NEW.id),
            'calendar:order:' || NEW.id || ':' || lower(hex(randomblob(12))),
            'pending',0,strftime('%Y-%m-%d %H:%M:%S','now','localtime'),
            strftime('%Y-%m-%d %H:%M:%S','now','localtime')
          );
        END;
        CREATE TRIGGER orders_calendar_update
        AFTER UPDATE OF date,team,room,task_type,minutes,arrive,assignee_id,assignee_name,
          status,note,scheduled_start,scheduled_end,done_at,cancelled_at,cancel_reason,
          abnormal_at,abnormal_reason,version ON orders
        BEGIN
          INSERT OR IGNORE INTO notification_outbox(
            kind,recipient_id,payload,dedupe_key,status,attempts,available_at,created_at
          ) VALUES(
            'calendar_sync','',json_object('order_id',NEW.id),
            'calendar:order:' || NEW.id || ':' || lower(hex(randomblob(12))),
            'pending',0,strftime('%Y-%m-%d %H:%M:%S','now','localtime'),
            strftime('%Y-%m-%d %H:%M:%S','now','localtime')
          );
        END;
        """
    )
    conn.execute(
        """INSERT OR IGNORE INTO notification_outbox(
             kind,recipient_id,payload,dedupe_key,status,attempts,available_at,created_at
           )
           SELECT 'calendar_sync','',json_object('order_id',id),
                  'calendar:order:' || id || ':backfill','pending',0,?,?
           FROM orders
           WHERE status NOT IN ('cancelled','abnormal')
             AND COALESCE(feishu_event_id,'')=''""",
        (now_iso(), now_iso()),
    )

    stamp = now_iso()
    conn.execute(
        "INSERT OR REPLACE INTO system_health(key,value,updated_at) VALUES('schema_version','7',?)",
        (stamp,),
    )


def now_iso():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def parse_dt(value):
    try:
        return datetime.strptime(str(value or ""), "%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError):
        return None


def format_dt(value):
    return value.strftime("%Y-%m-%d %H:%M:%S")


def minute_of_day(value):
    try:
        hour, minute = map(int, str(value or "").split(":"))
    except (TypeError, ValueError):
        return None
    return hour * 60 + minute if 0 <= hour <= 23 and 0 <= minute <= 59 else None


def schedule_start(order_date, arrive):
    try:
        value = datetime.strptime(f"{order_date} {arrive}", "%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return None
    if value.hour < 5:
        value += timedelta(days=1)
    return value


def schedule_bounds(order_date, arrive, minutes):
    start = schedule_start(order_date, arrive)
    try:
        duration = int(minutes)
    except (TypeError, ValueError):
        return None, None
    if not start or duration < 1:
        return None, None
    return start, start + timedelta(minutes=duration)


def order_bounds(order):
    start = parse_dt(order["scheduled_start"] if "scheduled_start" in order.keys() else "")
    end = parse_dt(order["scheduled_end"] if "scheduled_end" in order.keys() else "")
    if start and end:
        return start, end
    return schedule_bounds(order["date"], order["arrive"], order["minutes"])


def shift_bounds(order_date, start_text, end_text):
    start_min, end_min = minute_of_day(start_text), minute_of_day(end_text)
    if start_min is None or end_min is None:
        return None, None
    base = datetime.strptime(order_date, "%Y-%m-%d")
    start = base + timedelta(minutes=start_min)
    if start_min < 5 * 60:
        start += timedelta(days=1)
    end = start.replace(hour=end_min // 60, minute=end_min % 60)
    if end <= start:
        end += timedelta(days=1)
    return start, end


def is_manager(user, grp=None):
    if user["role"] == "admin":
        return True
    return (
        user["role"] == "staff"
        and bool(user.get("lead"))
        and (grp is None or (user.get("grp") or "") == grp)
    )


def bound_team_id(user):
    try:
        return int(user.get("team_id") or 0)
    except (TypeError, ValueError):
        return 0


STAFF_ORDER_VISIBILITY = """(status='pending' OR assignee_id=:viewer OR creator_id=:viewer OR EXISTS (
    SELECT 1 FROM transfers t WHERE t.order_id=orders.id AND t.status='open'
    AND t.requester_id!=:viewer AND (t.target_id='' OR t.target_id=:viewer)))"""


def can_view_order(user, order, conn=None):
    if user["role"] == "admin":
        return True
    if user["role"] == "team":
        team_id = bound_team_id(user)
        return bool(team_id) and int(order["team_id"] or 0) == team_id
    if user.get("lead"):
        return (order["grp"] or "") == (user.get("grp") or "")
    return (
        (order["grp"] or "") == (user.get("grp") or "")
        and (
            order["assignee_id"] == user["open_id"]
            or order["creator_id"] == user["open_id"]
            or order["status"] == "pending"
            or (conn is not None and conn.execute(
                "SELECT 1 FROM orders WHERE id=:id AND " + STAFF_ORDER_VISIBILITY,
                {"id": order["id"], "viewer": user["open_id"]},
            ).fetchone() is not None)
        )
    )


def can_manage_order(user, order):
    return is_manager(user, order["grp"])


def absence_type_on(user, order_date):
    absence_type = str(user["absence_type"] or "")
    start = str(user["absence_start"] or "")
    end = str(user["absence_end"] or "")
    if absence_type in ABSENCE_TYPES and start and end and start <= order_date <= end:
        return absence_type
    return ""


def effective_shift(conn, worker, work_date):
    """返回人员某天的实际班次；没有按天调整时使用默认班次。"""
    override = conn.execute(
        """SELECT o.shift_id,o.is_off,s.name,s.start,s.end
           FROM staff_shift_overrides o
           LEFT JOIN shifts s ON s.id=o.shift_id
           WHERE o.worker_id=? AND o.work_date=?""",
        (worker["open_id"], work_date),
    ).fetchone()
    if override:
        if override["is_off"]:
            return {
                "worker_id": worker["open_id"],
                "date": work_date,
                "shift_id": None,
                "name": "",
                "start": "",
                "end": "",
                "source": "off",
                "is_off": 1,
            }
        if not override["name"]:
            return None
        return {
            "worker_id": worker["open_id"],
            "date": work_date,
            "shift_id": override["shift_id"],
            "name": override["name"],
            "start": override["start"],
            "end": override["end"],
            "source": "override",
            "is_off": 0,
        }
    shift = conn.execute(
        "SELECT id,name,start,end FROM shifts WHERE name=?",
        (worker["shift"] or "",),
    ).fetchone()
    if not shift:
        return None
    return {
        "worker_id": worker["open_id"],
        "date": work_date,
        "shift_id": shift["id"],
        "name": shift["name"],
        "start": shift["start"],
        "end": shift["end"],
        "source": "default",
        "is_off": 0,
    }


def add_event(conn, order_id, event_type, user, from_status="", to_status="", detail=""):
    conn.execute(
        """INSERT INTO order_events(
             order_id,event_type,from_status,to_status,actor_id,actor_name,detail,created_at
           ) VALUES(?,?,?,?,?,?,?,?)""",
        (
            order_id,
            event_type,
            from_status or "",
            to_status or "",
            user["open_id"] if user else "",
            user["name"] if user else "系统",
            str(detail or "")[:1000],
            now_iso(),
        ),
    )
    conn.execute(
        "INSERT INTO audit(ts,open_id,name,action,detail) VALUES(?,?,?,?,?)",
        (
            now_iso(),
            user["open_id"] if user else "",
            user["name"] if user else "系统",
            event_type,
            f"#{order_id} {str(detail or '')[:450]}",
        ),
    )


def assignment_block(conn, worker, order, ignore_order_id=None, require_available_now=False, *, starting=False, override=False):
    grp = order["grp"] or ""
    if worker["role"] == "admin" and (not worker["dispatch_enabled"] or worker["read_only"]):
        return "该管理员尚未启用接单"
    if worker["role"] == "team" or not (worker["grp"] or ""):
        return "对方不是可派工成员"
    if (worker["grp"] or "") != grp:
        return f"只能指派给{grp}成员"
    if worker["intern"]:
        return f"{display_name(worker)} 是实习成员，不可独立派单"
    if not worker["approved"]:
        return f"{display_name(worker)} 尚未通过账号审核"
    if worker["blocked"]:
        return f"{display_name(worker)} 的账号已被禁止访问"
    if override:
        return None
    absence_type = absence_type_on(worker, order["date"])
    if absence_type:
        return f"{display_name(worker)} 当天{ABSENCE_LABELS[absence_type]}"

    shift = effective_shift(conn, worker, order["date"])
    if not shift:
        return f"{display_name(worker)} 的班次配置不存在"
    if shift["is_off"]:
        return f"{display_name(worker)} 当天排休"
    start, end = order_bounds(order)
    try:
        shift_start, shift_end = shift_bounds(order["date"], shift["start"], shift["end"])
    except ValueError:
        return "订单日期无效"
    if not start or not end:
        return "订单时间无效"
    if not shift_start or not shift_end:
        return f"{display_name(worker)} 的班次时间无效"
    if start < shift_start or end > shift_end:
        previous_date = (datetime.fromisoformat(order["date"]).date() - timedelta(days=1)).isoformat()
        previous = effective_shift(conn, worker, previous_date)
        bounds = (shift_bounds(previous_date, previous["start"], previous["end"])
                  if previous and not previous["is_off"] and not absence_type_on(worker, previous_date)
                  else (None, None))
        if not bounds[0] or not (bounds[0] <= start and end <= bounds[1]):
            return f"订单 {start:%H:%M}–{end:%H:%M} 超出 {display_name(worker)} 的班次"

    args = [worker["open_id"], worker["open_id"], format_dt(end), format_dt(start)]
    sql = (
        "SELECT id,team,scheduled_start,scheduled_end FROM orders "
        "WHERE ((assignee_id=? AND status IN ('assigned','in_progress','completion_review')) "
        "OR (booking_hold_id=? AND booked=1 AND status='pending')) "
        "AND scheduled_start<? AND scheduled_end>?"
    )
    if ignore_order_id:
        sql += " AND id!=?"
        args.append(ignore_order_id)
    if starting:
        # An admin may have scheduled another overlapping job. The actual timer
        # still permits only one open work session for this person.
        sql += " AND COALESCE(admin_override,0)=0"
    conflict = conn.execute(sql + " LIMIT 1", args).fetchone()
    if conflict:
        return f"与工单 #{conflict['id']}（{conflict['team']}）时间冲突"

    if starting and worker["status"] == "busy" and worker["open_id"] == order["assignee_id"]:
        return None
    if require_available_now and worker["status"] in ("rest", "off", "check", "busy"):
        labels = {"rest": "小休", "off": "下班", "check": "巡检", "busy": "忙碌"}
        return f"{display_name(worker)} 当前状态为{labels.get(worker['status'], worker['status'])}"
    return None


def display_name(user):
    try:
        alias = (user["alias"] or "").strip()
    except (KeyError, IndexError, TypeError):
        alias = ""
    return alias or user["name"]


def eligible_workers(conn, order, ignore_order_id=None):
    if ignore_order_id is None and "id" in order.keys():
        ignore_order_id = order["id"]
    result = []
    rows = conn.execute(
        """SELECT * FROM users WHERE grp=? AND role!='team'
           AND COALESCE(approved,0)=1 AND COALESCE(blocked,0)=0""",
        (order["grp"],),
    ).fetchall()
    start, _ = order_bounds(order)
    require_now = bool(start and start <= datetime.now() + timedelta(minutes=15))
    for worker in rows:
        if not assignment_block(conn, worker, order, ignore_order_id, require_now):
            result.append(worker)
    return result


def reconcile_booking_holds(conn):
    """Reallocate future ordinary bookings inside the same transaction as a capacity change."""
    orders = conn.execute("""SELECT * FROM orders WHERE booked=1 AND status='pending'
        AND named_request=0 AND COALESCE(duration_assignee_id,'')='' AND scheduled_end>?
        ORDER BY scheduled_start,id""", (now_iso(),)).fetchall()
    for order in orders:
        previous = order["booking_hold_id"] or ""
        worker = conn.execute("SELECT * FROM users WHERE open_id=?", (previous,)).fetchone()
        start, _ = order_bounds(order)
        imminent = bool(start and start <= datetime.now() + timedelta(minutes=15))
        if worker and not assignment_block(conn, worker, order, order["id"], imminent):
            if not order["capacity_alert"]:
                continue
            replacement = worker
        else:
            replacement = fair_assignee(conn, order)
        target = replacement["open_id"] if replacement else ""
        if previous == target and order["capacity_alert"] == int(not target):
            continue
        conn.execute("UPDATE orders SET booking_hold_id=?,capacity_alert=?,version=version+1 WHERE id=?",
                     (target, int(not target), order["id"]))
        if not target or order["capacity_alert"]:
            label = "已有空余人手，已重新保留时段" if target else "人手不足，请改约或联系调度"
            recipients = {order["creator_id"]}
            recipients.update(r[0] for r in conn.execute("""SELECT open_id FROM users
                WHERE role='admin' AND read_only=0 AND blocked=0 AND approved=1"""))
            for recipient in recipients:
                queue_notification(conn, recipient, f"预约 #{order['id']} · {order['team']}：{label}",
                                   f"capacity:{order['id']}:{order['version']+1}:{recipient}")


def fair_assignee(conn, order):
    candidates = eligible_workers(conn, order)
    if not candidates:
        return None
    if order["grp"] == "灯光组":
        team_id = order["team_id"] if "team_id" in order.keys() else None
        team = conn.execute(
            "SELECT lighting_owner_id FROM teams WHERE id=?", (team_id,)
        ).fetchone() if team_id else conn.execute(
            "SELECT lighting_owner_id FROM teams WHERE name=?", (order["team"],)
        ).fetchone()
        preferred_id = (team["lighting_owner_id"] or "") if team else ""
        preferred = next((worker for worker in candidates if worker["open_id"] == preferred_id), None)
        if preferred:
            return preferred
    try:
        window_end = (datetime.strptime(order["date"], "%Y-%m-%d") + timedelta(days=6)).strftime("%Y-%m-%d")
    except (TypeError, ValueError):
        window_end = order["date"]
    scored = []
    for worker in candidates:
        day_load = conn.execute(
            """SELECT COALESCE(SUM(minutes),0) minutes,COUNT(*) orders
               FROM orders WHERE assignee_id=? AND date=?
               AND status IN ('assigned','in_progress','completion_review','completed')""",
            (worker["open_id"], order["date"]),
        ).fetchone()
        window_minutes = conn.execute(
            """SELECT COALESCE(SUM(minutes),0) minutes FROM orders
               WHERE assignee_id=? AND date>=? AND date<=?
               AND status IN ('assigned','in_progress','completion_review','completed')""",
            (worker["open_id"], order["date"], window_end),
        ).fetchone()["minutes"]
        scored.append(
            (
                int(day_load["minutes"] or 0),
                int(window_minutes or 0),
                int(day_load["orders"] or 0),
                worker["last_assigned_at"] or "",
                worker["open_id"],
                worker,
            )
        )
    scored.sort(key=lambda item: item[:5])
    return scored[0][5]


def queue_notification(conn, recipient_id, text, dedupe_key, urgent=False):
    payload = json.dumps({"text": text, "urgent": bool(urgent)}, ensure_ascii=False)
    conn.execute(
        """INSERT OR IGNORE INTO notification_outbox(
             kind,recipient_id,payload,dedupe_key,status,attempts,available_at,created_at
           ) VALUES('message',?,?,?,'pending',0,?,?)""",
        (recipient_id, payload, dedupe_key, now_iso(), now_iso()),
    )


def queue_task_operation(conn, kind, recipient_id, payload, dedupe_key):
    conn.execute(
        """INSERT OR IGNORE INTO notification_outbox(
             kind,recipient_id,payload,dedupe_key,status,attempts,available_at,created_at
           ) VALUES(?,?,?,?,'pending',0,?,?)""",
        (kind, recipient_id or "", json.dumps(payload, ensure_ascii=False), dedupe_key, now_iso(), now_iso()),
    )


def claim_upload(conn, token, owner_id, order_id):
    if not token:
        return None
    row = conn.execute(
        "SELECT * FROM uploads WHERE token=? AND owner_id=? AND status='pending'",
        (token, owner_id),
    ).fetchone()
    if not row:
        return None
    conn.execute(
        "UPDATE uploads SET order_id=?,status='claimed',claimed_at=? WHERE id=?",
        (order_id, now_iso(), row["id"]),
    )
    return row


def active_transfer(conn, order_id):
    return conn.execute(
        "SELECT * FROM transfers WHERE order_id=? AND status IN ('awaiting_lead','open') ORDER BY id DESC LIMIT 1",
        (order_id,),
    ).fetchone()


def close_active_transfers(conn, order_id, status="expired"):
    if status not in ("rejected", "withdrawn", "expired"):
        raise ValueError("非法转包终止状态")
    stamp = now_iso()
    return conn.execute(
        """UPDATE transfers SET status=?,resolved_at=?
           WHERE order_id=? AND status IN ('awaiting_lead','open')""",
        (status, stamp, order_id),
    ).rowcount


def active_time_review(conn, order_id):
    return conn.execute(
        "SELECT * FROM time_reviews WHERE order_id=? AND status='pending' ORDER BY id DESC LIMIT 1",
        (order_id,),
    ).fetchone()


def attach_time_review_state(conn, orders):
    if not orders:
        return orders
    ids = [order["id"] for order in orders]
    marks = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"SELECT * FROM time_reviews WHERE order_id IN ({marks}) ORDER BY id DESC", ids
    ).fetchall()
    latest = {}
    for row in rows:
        latest.setdefault(row["order_id"], dict(row))
    for order in orders:
        order["time_review"] = latest.get(order["id"])
    return orders


def transfer_count_30d(conn, requester_id):
    since = format_dt(datetime.now() - timedelta(days=30))
    return conn.execute(
        "SELECT COUNT(*) count FROM transfers WHERE requester_id=? AND created_at>=?",
        (requester_id, since),
    ).fetchone()["count"]


def attach_transfer_state(conn, orders):
    if not orders:
        return orders
    ids = [order["id"] for order in orders]
    marks = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"SELECT * FROM transfers WHERE order_id IN ({marks}) ORDER BY id DESC", ids
    ).fetchall()
    latest = {}
    for row in rows:
        latest.setdefault(row["order_id"], dict(row))
    for order in orders:
        order["transfer"] = latest.get(order["id"])
    return orders
