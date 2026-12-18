"""AstrBot 快递跟踪提醒插件。

从 WorkBuddy 技能“快递跟踪提醒”移植而来：
- 原技能：Node 脚本 + WorkBuddy 定时任务 + Windows 系统通知
- 本插件：Python 异步查询 + 插件内定时器 + AstrBot 会话主动消息

跟踪状态按 unified_msg_origin 隔离，保存在 AstrBot 的 plugin_data 目录。
"""

from __future__ import annotations

import asyncio
import copy
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star

# AstrBot 各版本暴露数据目录工具的位置不同，按优先级兼容
try:
    from astrbot.api.util import get_astrbot_data_path
except ImportError:
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path
    except ImportError:

        def get_astrbot_data_path() -> str:
            return str(Path.cwd() / "data")

try:  # 兼容 AstrBot 不同的插件加载方式
    from .api import (
        ALL_PROVIDERS,
        PROVIDER_KUAIDI100,
        TraceResult,
        build_provider,
        provider_guide,
        provider_label,
        provider_needs_phone,
    )
    from .store import TrackStore
except ImportError:  # pragma: no cover
    from api import (  # type: ignore[no-redef]
        ALL_PROVIDERS,
        PROVIDER_KUAIDI100,
        TraceResult,
        build_provider,
        provider_guide,
        provider_label,
        provider_needs_phone,
    )
    from store import TrackStore  # type: ignore[no-redef]

PLUGIN_NAME = "astrbot_plugin_kuaidi_track"
TICK_SECONDS = 30
GUIDE = (
    "📦 快递跟踪提醒\n"
    "/快递跟踪 <单号> [手机号] — 开始跟踪（部分快递需手机号）\n"
    "/快递查询 <单号> [手机号] — 仅查询一次，不建立跟踪\n"
    "/快递列表 — 查看当前会话的跟踪任务\n"
    "/快递取消 <单号|全部> — 取消跟踪\n"
    "/快递清理 — 清除已签收记录\n"
    "/快递间隔 [分钟] — 查看或设置当前会话的检查间隔\n"
    "/快递服务商 — 查看当前默认服务商\n"
    "/快递帮助 — 显示本帮助\n"
    "\n支持服务商：快递100 / 快递鸟 / 17TRACK（在 WebUI 配置中切换）"
)


def _local_time(timestamp: float) -> str:
    return datetime.fromtimestamp(timestamp).strftime("%Y-%m-%d %H:%M:%S")


class KuaidiTrackPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config
        self._lock = asyncio.Lock()
        self._wake = asyncio.Event()
        self._worker: asyncio.Task | None = None

        data_dir = Path(get_astrbot_data_path()) / "plugin_data" / getattr(
            self, "name", PLUGIN_NAME
        )
        self.store = TrackStore(data_dir / "tracks.json")
        self.store.load()
        logger.info(f"[快递跟踪] 状态文件: {self.store.path}")

    # ------------------------------------------------------------------
    # 配置与基础工具
    # ------------------------------------------------------------------
    def _config_value(self, key: str, default: Any) -> Any:
        try:
            value = self.config.get(key, default) if self.config else default
        except Exception:
            return default
        return default if value is None or value == "" else value

    def _default_interval(self) -> int:
        try:
            minutes = int(self._config_value("check_interval_minutes", 120))
        except (TypeError, ValueError):
            minutes = 120
        return max(1, min(minutes, 10080))

    def _session_interval(self, session: dict[str, Any]) -> int:
        try:
            minutes = int(session.get("interval_minutes", self._default_interval()))
        except (TypeError, ValueError):
            minutes = self._default_interval()
        return max(1, min(minutes, 10080))

    def _config_snapshot(self) -> dict[str, Any]:
        try:
            if hasattr(self.config, "items"):
                return dict(self.config.items())
        except Exception:
            pass
        return {}

    def _provider(self):
        """按当前配置构造服务商实例。"""
        return build_provider(self.config)

    def _provider_for(self, task: dict[str, Any] | None = None):
        """已存在的任务沿用创建时的服务商，避免切换配置后中断。"""
        provider_name = (task or {}).get("provider") or self._config_value(
            "provider", PROVIDER_KUAIDI100
        )
        config = self._config_snapshot()
        config["provider"] = provider_name
        return build_provider(config)

    def _notify_only_on_change(self) -> bool:
        return bool(self._config_value("notify_only_on_change", True))

    @staticmethod
    def _args(event: AstrMessageEvent, aliases: set[str]) -> list[str]:
        """从消息文本中剥离命令本身，返回剩余参数。"""
        parts = (event.message_str or "").strip().split()
        if parts:
            first = parts[0].lstrip("/")
            if first.lower() in {alias.lower() for alias in aliases}:
                parts = parts[1:]
        return [part for part in parts if part not in {"手机号", "手机", "电话", "phone"}]

    async def _push(self, umo: str, text: str) -> None:
        """主动推送消息到原会话；平台不支持主动消息时只记录日志。"""
        try:
            await self.context.send_message(umo, MessageChain().message(text))
        except Exception as exc:
            logger.warning(f"[快递跟踪] 主动消息发送失败 ({umo}): {exc}")

    @staticmethod
    def _format_progress(result: TraceResult) -> str:
        title = "📦 快递已签收" if result.signed else "📦 快递进度"
        lines = [
            f"{title} {result.number}",
            f"快递公司：{result.company or '未知'}",
        ]
        if result.latest_time:
            lines.append(f"时间：{result.latest_time}")
        if result.latest_context:
            lines.append(f"最新进度：{result.latest_context}")
        if len(result.history) > 1:
            lines.append("最近轨迹：")
            for item in result.history[:3]:
                lines.append(f"- {item['time']} {item['context']}")
        if result.signed:
            lines.append("该快递已完成跟踪。")
        return "\n".join(lines)

    # ------------------------------------------------------------------
    # 定时轮询
    # ------------------------------------------------------------------
    @filter.on_astrbot_loaded()
    async def on_astrbot_loaded(self) -> None:
        await self._ensure_worker()

    async def _ensure_worker(self) -> None:
        if self._worker is None or self._worker.done():
            self._worker = asyncio.create_task(self._worker_loop(), name="kuaidi-track-worker")

    async def _worker_loop(self) -> None:
        while True:
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=TICK_SECONDS)
                self._wake.clear()
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                raise
            try:
                await self._run_due()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception(f"[快递跟踪] 定时检查异常: {exc}")

    async def _run_due(self) -> None:
        now = time.time()
        async with self._lock:
            snapshot = copy.deepcopy(self.store.data.get("sessions", {}))

        for umo, session in snapshot.items():
            if not isinstance(session, dict):
                continue
            tasks = session.get("tasks", {})
            if not isinstance(tasks, dict):
                continue

            due: list[tuple[str, dict[str, Any]]] = []
            for number, task in tasks.items():
                if not isinstance(task, dict) or task.get("signed") or task.get("paused"):
                    continue
                try:
                    next_check = float(task.get("next_check", 0))
                except (TypeError, ValueError):
                    next_check = 0
                if next_check <= now:
                    due.append((number, copy.deepcopy(task)))

            for number, task in due:
                try:
                    provider = self._provider_for(task)
                    provider_data = task.get("provider_data")
                    if not isinstance(provider_data, dict):
                        provider_data = {}
                    result = await provider.query_trace(
                        number, str(task.get("phone") or ""), provider_data
                    )
                except Exception as exc:
                    logger.warning(f"[快递跟踪] {number} 查询异常: {exc}")
                    continue
                await self._apply_result(umo, number, result, provider_data)

    async def _apply_result(
        self,
        umo: str,
        number: str,
        result: TraceResult,
        provider_data: dict[str, Any] | None = None,
    ) -> None:
        """把查询结果写回状态，并返回需要推送的文本。"""
        notification: str | None = None
        async with self._lock:
            session = self.store.data.get("sessions", {}).get(umo)
            if not isinstance(session, dict):
                return
            tasks = session.get("tasks", {})
            current = tasks.get(number) if isinstance(tasks, dict) else None
            if not isinstance(current, dict) or current.get("signed") or current.get("paused"):
                return

            interval = self._session_interval(session)
            current["next_check"] = time.time() + interval * 60
            if isinstance(provider_data, dict) and provider_data:
                current_provider_data = current.get("provider_data")
                if not isinstance(current_provider_data, dict):
                    current_provider_data = {}
                current_provider_data.update(provider_data)
                current["provider_data"] = current_provider_data

            if not result.ok:
                if result.error_type == "quota":
                    tasks.clear()
                    notification = (
                        f"⚠️ 快递跟踪已全部停止\n{provider_guide(result.provider)}"
                    )
                elif result.error_type == "needphone":
                    current["paused"] = True
                    notification = (
                        f"⚠️ 快递 {number} 查询需要手机号，已暂停跟踪。\n"
                        f"请发送 /快递跟踪 {number} 手机号 重新开启。"
                    )
                elif result.error_type == "notfound":
                    tasks.pop(number, None)
                    notification = f"⚠️ 快递 {number} 查询失败：{result.message}。已停止跟踪该单号。"
                else:
                    streak = int(current.get("error_streak") or 0) + 1
                    current["error_streak"] = streak
                    if streak in (3, 10):
                        notification = (
                            f"⚠️ 快递 {number} 连续 {streak} 次查询失败（{result.message}），"
                            "将在下一轮继续重试。"
                        )
            else:
                current["error_streak"] = 0
                current["company"] = result.company or str(current.get("company") or "")
                current["signed"] = result.signed
                current["latest_time"] = result.latest_time
                current["latest_context"] = result.latest_context
                changed = result.signature != str(current.get("last_signature") or "")
                if result.signed or changed or not self._notify_only_on_change():
                    notification = self._format_progress(result)
                    current["last_signature"] = result.signature

            self.store.save()

        if notification:
            await self._push(umo, notification)
            # 让轮询循环尽快评估其他任务，不必等满 30 秒
            self._wake.set()

    # ------------------------------------------------------------------
    # 指令
    # ------------------------------------------------------------------
    @filter.command("快递跟踪", alias={"kdtrack", "跟踪快递"})
    async def track(self, event: AstrMessageEvent):
        """开始跟踪一个快递单号，可选提供手机号。"""
        await self._ensure_worker()
        aliases = {"快递跟踪", "kdtrack", "跟踪快递"}
        parts = self._args(event, aliases)
        if not parts:
            yield event.plain_result("用法：/快递跟踪 <单号> [手机号]")
            return

        number, phone = parts[0], parts[1] if len(parts) > 1 else ""
        provider = self._provider()

        info = await provider.auto_number(number)
        if info.get("quota") or info.get("error_type"):
            message = info.get("quota") or info.get("message") or "识别快递公司失败"
            yield event.plain_result(message)
            return

        code = info.get("code") or ""
        company = info.get("name") or ""
        provider_data: dict[str, Any] = {}
        if code:
            key = "carrier" if provider.name == "17track" else "shipper_code"
            provider_data[key] = code

        if provider_needs_phone(provider.name, code) and not phone:
            yield event.plain_result(
                f"识别到 {company or '需要手机号的快递公司'}，查询必须提供手机号或商家编码。\n"
                f"请发送：/快递跟踪 {number} 手机号"
            )
            return

        result = await provider.query_trace(number, phone, provider_data)
        if not result.ok:
            if result.error_type == "quota":
                yield event.plain_result(provider_guide(result.provider or provider.name))
            elif result.error_type == "needphone":
                yield event.plain_result(f"该单号查询需要手机号：/快递跟踪 {number} 手机号")
            elif result.error_type == "notfound":
                yield event.plain_result(f"查询失败：{result.message}")
            else:
                yield event.plain_result(
                    f"首次查询失败（{result.message}），已加入跟踪，下一轮会自动重试。"
                )
                await self._save_task(
                    event.unified_msg_origin,
                    number,
                    phone,
                    company,
                    provider=provider.name,
                    provider_data=provider_data,
                )
            return

        if result.signed:
            async with self._lock:
                session = self.store.get_session(event.unified_msg_origin, self._default_interval())
                session["tasks"].pop(number, None)
                self.store.save()
            yield event.plain_result(f"该快递已签收，无需跟踪。\n{self._format_progress(result)}")
            return

        await self._save_task(
            event.unified_msg_origin,
            number,
            phone,
            company or result.company,
            signature=result.signature,
            provider=provider.name,
            provider_data=provider_data,
        )
        interval = self._default_interval()
        yield event.plain_result(
            f"✅ 已开始跟踪 {number}（{company or result.company or '未知快递'}）\n"
            f"{self._format_progress(result)}\n"
            f"服务商：{provider_label(provider.name)}，检查间隔：每 {interval} 分钟。"
        )

    async def _save_task(
        self,
        umo: str,
        number: str,
        phone: str,
        company: str,
        signature: str = "",
        provider: str = PROVIDER_KUAIDI100,
        provider_data: dict[str, Any] | None = None,
    ) -> None:
        async with self._lock:
            session = self.store.get_session(umo, self._default_interval())
            task = self.store.new_task(
                number,
                phone,
                company,
                self._session_interval(session),
                signature,
                provider=provider,
                provider_data=provider_data,
            )
            session["tasks"][number] = task
            self.store.save()

    @filter.command("快递查询", alias={"kdquery", "查快递"})
    async def query(self, event: AstrMessageEvent):
        """仅查询一次快递轨迹，不建立跟踪。"""
        parts = self._args(event, {"快递查询", "kdquery", "查快递"})
        if not parts:
            yield event.plain_result("用法：/快递查询 <单号> [手机号]")
            return
        number, phone = parts[0], parts[1] if len(parts) > 1 else ""
        result = await self._provider().query_trace(number, phone)
        if not result.ok:
            if result.error_type == "quota":
                yield event.plain_result(provider_guide(result.provider))
            elif result.error_type == "needphone":
                yield event.plain_result(f"该单号查询需要手机号：/快递查询 {number} 手机号")
            else:
                yield event.plain_result(f"查询失败：{result.message}")
            return
        yield event.plain_result(self._format_progress(result))

    @filter.command("快递列表", alias={"kdlist", "跟踪列表"})
    async def list_tracks(self, event: AstrMessageEvent):
        """列出当前会话的跟踪任务。"""
        await self._ensure_worker()
        async with self._lock:
            session = self.store.get_session(event.unified_msg_origin, self._default_interval())
            tasks = copy.deepcopy(session["tasks"])
            interval = self._session_interval(session)

        if not tasks:
            yield event.plain_result("当前会话没有跟踪任务。发送 /快递跟踪 <单号> 开始跟踪。")
            return

        lines = [f"📋 当前会话跟踪任务（每 {interval} 分钟检查）："]
        for number, task in tasks.items():
            if task.get("signed"):
                status = "✅ 已签收"
            elif task.get("paused"):
                status = "⏸ 已暂停（需手机号）"
            else:
                status = f"🔄 跟踪中，下次 {_local_time(float(task.get('next_check') or 0))}"
            company = task.get("company") or "未知快递"
            source = provider_label(str(task.get("provider") or PROVIDER_KUAIDI100))
            progress = task.get("latest_context") or "暂无轨迹"
            lines.append(f"- {number}（{company} / {source}）{status}\n  {progress}")
        yield event.plain_result("\n".join(lines))

    @filter.command("快递取消", alias={"kdcancel", "取消跟踪"})
    async def cancel(self, event: AstrMessageEvent):
        """取消当前会话的指定单号或全部跟踪。"""
        parts = self._args(event, {"快递取消", "kdcancel", "取消跟踪"})
        if not parts:
            yield event.plain_result("用法：/快递取消 <单号|全部>")
            return
        target = parts[0]
        async with self._lock:
            session = self.store.get_session(event.unified_msg_origin, self._default_interval())
            tasks = session["tasks"]
            if target == "全部":
                count = len(tasks)
                tasks.clear()
                message = f"已取消当前会话全部 {count} 个跟踪任务。"
            elif target in tasks:
                del tasks[target]
                message = f"已取消跟踪 {target}。"
            else:
                message = f"当前会话没有正在跟踪的单号 {target}。"
            self.store.save()
        yield event.plain_result(message)

    @filter.command("快递清理", alias={"kdfinish"})
    async def cleanup(self, event: AstrMessageEvent):
        """清除当前会话已签收的跟踪记录。"""
        async with self._lock:
            session = self.store.get_session(event.unified_msg_origin, self._default_interval())
            signed = [num for num, task in session["tasks"].items() if task.get("signed")]
            for num in signed:
                del session["tasks"][num]
            self.store.save()
        yield event.plain_result(
            f"已清除 {len(signed)} 条签收记录。" if signed else "当前会话没有签收记录。"
        )

    @filter.command("快递间隔", alias={"kdinterval"})
    async def interval(self, event: AstrMessageEvent):
        """查看或设置当前会话的检查间隔（分钟）。"""
        parts = self._args(event, {"快递间隔", "kdinterval"})
        if not parts:
            async with self._lock:
                session = self.store.get_session(event.unified_msg_origin, self._default_interval())
                current = self._session_interval(session)
            yield event.plain_result(
                f"当前会话检查间隔：{current} 分钟。\n"
                f"修改方式：/快递间隔 <分钟>（1-10080）"
            )
            return

        try:
            minutes = int(parts[0])
        except ValueError:
            yield event.plain_result("间隔必须是整数分钟，例如：/快递间隔 60")
            return
        if not 1 <= minutes <= 10080:
            yield event.plain_result("间隔需在 1 到 10080 分钟之间。")
            return

        async with self._lock:
            session = self.store.get_session(event.unified_msg_origin, self._default_interval())
            session["interval_minutes"] = minutes
            now = time.time()
            for task in session["tasks"].values():
                if not task.get("signed") and not task.get("paused"):
                    task["next_check"] = now + minutes * 60
            self.store.save()
        yield event.plain_result(f"✅ 当前会话检查间隔已设为 {minutes} 分钟。")

    @filter.command("快递服务商", alias={"kdprovider"})
    async def show_provider(self, event: AstrMessageEvent):
        """显示当前默认服务商。"""
        provider = self._provider()
        available = " / ".join(provider_label(item) for item in ALL_PROVIDERS)
        yield event.plain_result(
            f"当前默认服务商：{provider_label(provider.name)}\n"
            f"可选服务商：{available}\n"
            "修改方式：WebUI 插件配置中的 provider 字段；已存在的跟踪任务会沿用创建时的服务商。"
        )

    @filter.command("快递帮助", alias={"kdhelp"})
    async def help(self, event: AstrMessageEvent):
        """显示快递跟踪插件用法。"""
        yield event.plain_result(GUIDE)

    async def terminate(self) -> None:
        """插件卸载/停用时停止后台任务并保存状态。"""
        if self._worker is not None:
            self._worker.cancel()
            self._worker = None
        async with self._lock:
            try:
                self.store.save()
            except Exception as exc:
                logger.warning(f"[快递跟踪] 保存状态失败: {exc}")
