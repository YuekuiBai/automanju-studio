"""SQLite 任务库：项目 / 素材 / 分镜 / 日志。"""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from typing import Any

from . import config

DB_PATH = config.DATA_DIR / "app.db"
_lock = threading.RLock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects(
  id TEXT PRIMARY KEY, title TEXT, idea TEXT, style TEXT, language TEXT,
  episodes INTEGER, shots_per_episode INTEGER, ratio TEXT, duration INTEGER,
  dry_run INTEGER, status TEXT, stage TEXT, progress INTEGER, error TEXT,
  manifest TEXT, created_at REAL, updated_at REAL);
CREATE TABLE IF NOT EXISTS assets(
  id TEXT PRIMARY KEY, project_id TEXT, kind TEXT, name TEXT, prompt TEXT,
  path TEXT, status TEXT, error TEXT, ord INTEGER);
CREATE TABLE IF NOT EXISTS shots(
  id TEXT PRIMARY KEY, project_id TEXT, episode INTEGER, idx INTEGER,
  duration INTEGER, description TEXT, camera TEXT, dialogue TEXT,
  image_prompt TEXT, video_prompt TEXT, image_path TEXT, video_path TEXT,
  status TEXT, error TEXT, attempts INTEGER);
CREATE TABLE IF NOT EXISTS logs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, project_id TEXT, ts REAL,
  level TEXT, message TEXT);
CREATE TABLE IF NOT EXISTS replications(
  id TEXT PRIMARY KEY, filename TEXT, path TEXT, status TEXT, stage TEXT,
  progress INTEGER, error TEXT, duration REAL, shot_count INTEGER,
  analysis_json TEXT DEFAULT '', story_json TEXT DEFAULT '', template_json TEXT DEFAULT '',
  project_id TEXT DEFAULT '', created_at REAL, updated_at REAL);
"""


def init() -> None:
    config.ensure_dirs()
    with _lock, sqlite3.connect(DB_PATH) as conn:
        conn.executescript(SCHEMA)
        # 旧库兼容：新增 meta 列存创作选项（画面风格/地区/规格/分镜档/调度等）
        for ddl in (
            "ALTER TABLE projects ADD COLUMN meta TEXT DEFAULT '{}'",
            "ALTER TABLE projects ADD COLUMN merged INTEGER DEFAULT 0",
            "ALTER TABLE assets ADD COLUMN model TEXT DEFAULT ''",
            "ALTER TABLE assets ADD COLUMN refs_json TEXT DEFAULT '[]'",
            "ALTER TABLE assets ADD COLUMN params TEXT DEFAULT ''",
            "ALTER TABLE shots ADD COLUMN refs_json TEXT DEFAULT '[]'",
            "ALTER TABLE shots ADD COLUMN model TEXT DEFAULT ''",
            "ALTER TABLE shots ADD COLUMN params TEXT DEFAULT ''",
        ):
            try:
                conn.execute(ddl)
            except sqlite3.OperationalError:
                pass
        conn.commit()


def _conn() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def q(sql: str, args: tuple = ()) -> list[dict]:
    with _lock, _conn() as conn:
        return [dict(r) for r in conn.execute(sql, args).fetchall()]


def one(sql: str, args: tuple = ()) -> dict | None:
    rows = q(sql, args)
    return rows[0] if rows else None


def x(sql: str, args: tuple = ()) -> None:
    with _lock, _conn() as conn:
        conn.execute(sql, args)
        conn.commit()


def log(project_id: str, message: str, level: str = "info") -> None:
    x("INSERT INTO logs(project_id,ts,level,message) VALUES(?,?,?,?)",
      (project_id, time.time(), level, message[:2000]))


def new_project(data: dict) -> str:
    pid = "p_" + str(int(time.time())) + "_" + data["id_suffix"]
    now = time.time()
    x("""INSERT INTO projects(id,title,idea,style,language,episodes,shots_per_episode,
         ratio,duration,dry_run,status,stage,progress,error,manifest,created_at,updated_at,meta)
         VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
      (pid, data["title"], data["idea"], data["style"], data["language"],
       data["episodes"], data["shots_per_episode"], data["ratio"], data["duration"],
       1 if data["dry_run"] else 0, "queued", "queued", 0, "", "{}", now, now,
       json.dumps(data.get("meta") or {}, ensure_ascii=False)))
    return pid


def update_project(pid: str, **fields: Any) -> None:
    fields["updated_at"] = time.time()
    keys = ", ".join(f"{k}=?" for k in fields)
    x(f"UPDATE projects SET {keys} WHERE id=?", tuple(fields.values()) + (pid,))


def get_project(pid: str) -> dict | None:
    row = one("SELECT * FROM projects WHERE id=?", (pid,))
    if row and row.get("manifest"):
        try:
            row["manifest_data"] = json.loads(row["manifest"])
        except Exception:
            row["manifest_data"] = {}
    return row


def insert_asset(pid: str, aid: str, kind: str, name: str, prompt: str, ordv: int) -> None:
    x("""INSERT INTO assets(id,project_id,kind,name,prompt,path,status,error,ord)
         VALUES(?,?,?,?,?,'','pending','',?)""", (aid, pid, kind, name, prompt, ordv))


def update_asset(aid: str, **fields: Any) -> None:
    keys = ", ".join(f"{k}=?" for k in fields)
    x(f"UPDATE assets SET {keys} WHERE id=?", tuple(fields.values()) + (aid,))


def insert_shot(pid: str, sid: str, ep: int, idx: int, duration: int, desc: str,
                camera: str, dialogue: str, image_prompt: str, video_prompt: str) -> None:
    x("""INSERT INTO shots(id,project_id,episode,idx,duration,description,camera,dialogue,
         image_prompt,video_prompt,image_path,video_path,status,error,attempts)
         VALUES(?,?,?,?,?,?,?,?,?,?,'','','pending','',0)""",
      (sid, pid, ep, idx, duration, desc, camera, dialogue, image_prompt, video_prompt))


def update_shot(sid: str, **fields: Any) -> None:
    keys = ", ".join(f"{k}=?" for k in fields)
    x(f"UPDATE shots SET {keys} WHERE id=?", tuple(fields.values()) + (sid,))
