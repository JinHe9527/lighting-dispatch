"""Browser reconciliation against known orders in a fresh, isolated database."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
from datetime import date, timedelta
from http.server import ThreadingHTTPServer

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def seed(server):
    conn = server.db()
    team = conn.execute("SELECT team_id FROM users WHERE open_id='test:team'").fetchone()[0]
    other = conn.execute("INSERT INTO teams(name) VALUES('其他团队')").lastrowid
    day = server.today()
    previous = (date.fromisoformat(day) - timedelta(days=1)).isoformat()
    conn.execute("UPDATE users SET grp='设备组' WHERE open_id='test:staff'")
    conn.execute("INSERT INTO users(open_id,name,role,grp,approved,intern) VALUES('test:intern','学徒','staff','灯光组',1,1)")
    conn.execute("INSERT INTO users(open_id,name,role,approved,read_only) VALUES('test:readonly','只读','admin',1,1)")
    for index, (status, owner) in enumerate([
        ("completed", "staff"), ("in_progress", "lead"), ("cancelled", ""),
        ("pending", ""), ("assigned", "staff"), ("completed", "admin"),
    ], start=1):
        group = "灯光组" if index <= 4 else "设备组"
        conn.execute(
            """INSERT INTO orders(id,date,team_id,team,room,grp,task_type,status,assignee_id,minutes,arrive)
               VALUES(?,?,?,?,?,?,?,?,?,30,'12:00')""",
            (index, previous if index == 1 else day, other if index == 6 else team,
             "其他团队" if index == 6 else "测试团队", "101", group, "调灯" if index <= 4 else "设备检查",
             status, "test:" + owner if owner else ""),
        )
    server.business.add_event(conn, 3, "取消", None, "assigned", "cancelled")
    for oid, worker, start, end in [
        (1,"staff","11:00","11:10"), (1,"lead","11:10","11:25"), (1,"staff","11:25","11:30"),
        (2,"staff","12:00","12:10"), (2,"lead","12:10",""), (6,"admin","12:00","12:08"),
    ]:
        stamp = previous if oid == 1 else day
        conn.execute("INSERT INTO work_sessions(order_id,worker_id,started_at,ended_at) VALUES(?,?,?,?)",
                     (oid, "test:"+worker, stamp+" "+start+":00", stamp+" "+end+":00" if end else ""))
    conn.commit()
    conn.close()
    return {role:server.new_session("test:"+role) for role in ("admin","readonly","team","lead","staff","intern")}


def main():
    with tempfile.TemporaryDirectory() as td:
        os.environ.update(DISPATCH_TEST_MODE="1", DISPATCH_DATA_DIR=td, DISPATCH_DB_PATH=str(Path(td)/"stats.db"))
        from app import server
        server.init_db()
        sessions = seed(server)

        class Quiet(server.Handler):
            def log_message(self, *args):
                pass

        with ThreadingHTTPServer(("127.0.0.1", 0), Quiet) as http:
            threading.Thread(target=http.serve_forever, daemon=True).start()
            env = {**os.environ, "STATS_TEST_SESSIONS":json.dumps(sessions),
                   "DISPATCH_TEST_URL":f"http://127.0.0.1:{http.server_port}"}
            try:
                subprocess.run(["node","tests/stats_browser.cjs"], cwd=ROOT, env=env, check=True)
            finally:
                http.shutdown()


if __name__ == "__main__":
    main()
