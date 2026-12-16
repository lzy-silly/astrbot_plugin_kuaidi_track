"""按会话隔离的快递跟踪状态持久化。

数据保存在 AstrBot data/plugin_data/<插件名>/tracks.json，
不放在插件目录里，避免插件更新/重装时丢失跟踪状态。
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any


class TrackStore:
    """轻量 JSON 存储。并发写入由插件层的 asyncio.Lock 保证。"""

    VERSION = 1

    def __init__(self, path: Path):
        self.path = path
        self.data: dict[str, Any] = {"version": self.VERSION, "sessions": {}}

    def load(self) -> None:
        self.data = {"version": self.VERSION, "sessions": {}}
        try:
            if not self.path.exists():
                return
            with self.path.open("r", encoding="utf-8") as fp:
                loaded = json.load(fp)
            if isinstance(loaded, dict) and isinstance(loaded.get("sessions"), dict):
                self.data = loaded
        except Exception:
            # 状态文件损坏时以空状态启动，避免拖垮插件加载
            self.data = {"version": self.VERSION, "sessions": {}}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_suffix(self.path.suffix + ".tmp")
        with temp.open("w", encoding="utf-8") as fp:
            json.dump(self.data, fp, ensure_ascii=False, indent=2)
        temp.replace(self.path)

    def get_session(self, umo: str, default_interval: int) -> dict[str, Any]:
        sessions = self.data.setdefault("sessions", {})
        session = sessions.get(umo)
        if not isinstance(session, dict):
            session = {}
            sessions[umo] = session
        session.setdefault("interval_minutes", int(default_interval))
        tasks = session.get("tasks")
        if not isinstance(tasks, dict):
            tasks = {}
            session["tasks"] = tasks
        return session

    @staticmethod
    def new_task(
        number: str,
        phone: str,
        company: str,
        interval_minutes: int,
        signature: str = "",
    ) -> dict[str, Any]:
        return {
            "number": number,
            "phone": phone,
            "company": company,
            "signed": False,
            "paused": False,
            "latest_time": "",
            "latest_context": "",
            "last_signature": signature,
            "error_streak": 0,
            "next_check": time.time() + interval_minutes * 60,
            "created_at": time.time(),
        }
