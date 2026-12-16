"""快递100 stdio API 客户端与返回解析。

移植自 WorkBuddy 技能“快递跟踪提醒”的 kuaidi100.js / check_trace.js，
改为 Python 异步实现，供 AstrBot 插件使用。
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any

BASE_URL = "https://api.kuaidi100.com/stdio"

QUOTA_PATTERN = re.compile(r"免费调用额度已耗尽|额度不足|今日免费|额度已用完")
NEED_PHONE_PATTERN = re.compile(
    r"需要.{0,4}手机号|手机号.{0,6}(必填|需要|错误)|ParamInvalidException.*手机号",
    re.IGNORECASE,
)
NOT_FOUND_PATTERN = re.compile(
    r"查不到|查无|单号错误|单号不存在|无轨迹|暂无轨迹|失败|error", re.IGNORECASE
)
SIGNED_PATTERN = re.compile(r"已签收|签收成功|快件已签收")

# 需要手机号才能查询的快递公司编码
PHONE_REQUIRED_CODES = {"shunfeng", "shunfengkuaiyun", "zhongtong"}

COMPANY_NAMES: dict[str, str] = {
    "shunfeng": "顺丰速运",
    "shunfengkuaiyun": "顺丰快运",
    "zhongtong": "中通快递",
    "yuantong": "圆通速递",
    "yunda": "韵达快递",
    "shentong": "申通快递",
    "jtexpress": "极兔速递",
    "ems": "EMS",
    "jd": "京东物流",
    "youzhengguonei": "邮政快递包裹",
    "debangwuliu": "德邦物流",
    "wanxiang": "百世快递",
    "huitongkuaidi": "汇通快运",
    "lianhaowuliu": "联昊通物流",
    "quanfengkuaidi": "全峰快递",
    "zengsisongyunda": "增益快递",
    "gongsuda": "共速达",
}

QUOTA_GUIDE = (
    "今日免费调用额度已耗尽。可前往 https://api.kuaidi100.com 注册账号获取专属 "
    "API Key，并填入插件配置 api_key（或设置环境变量 KUAIDI100_API_KEY）后继续使用。"
)


@dataclass
class TraceResult:
    """一次轨迹查询的结构化结果。"""

    ok: bool
    error_type: str | None = None
    message: str = ""
    company: str = ""
    number: str = ""
    latest_time: str = ""
    latest_context: str = ""
    signed: bool = False
    raw: str = ""
    history: list[dict[str, str]] = field(default_factory=list)

    @property
    def signature(self) -> str:
        """用于判断轨迹是否有更新。"""
        return f"{self.latest_time}|{self.latest_context}"


def classify_error(text: str) -> str:
    """把接口错误文本归类，供上层决定重试/停止/索要手机号。"""
    if QUOTA_PATTERN.search(text):
        return "quota"
    if NEED_PHONE_PATTERN.search(text):
        return "needphone"
    if NOT_FOUND_PATTERN.search(text):
        return "notfound"
    return "unknown"


def _clean_time(value: str) -> str:
    return re.sub(r"[^0-9]", "", value or "")


def _format_history(items: list[dict[str, Any]]) -> list[dict[str, str]]:
    result = [
        {
            "time": str(item.get("time") or item.get("ftime") or ""),
            "context": str(item.get("context") or item.get("status") or ""),
        }
        for item in items
    ]
    result.sort(key=lambda x: _clean_time(x["time"]), reverse=True)
    return result


def parse_trace(raw: str, number: str = "") -> TraceResult:
    """兼容接口返回的 JSON 与 Markdown 两种格式。"""
    if QUOTA_PATTERN.search(raw):
        return TraceResult(ok=False, error_type="quota", message="免费调用额度已耗尽", number=number)

    data: Any = None
    try:
        data = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        data = None

    if isinstance(data, dict):
        items = data.get("data")
        message = str(data.get("message") or "")
        if not isinstance(items, list) or not items:
            error_type = classify_error(message or raw)
            return TraceResult(
                ok=False,
                error_type=error_type,
                message=(message or raw)[:300],
                company=str(data.get("comName") or data.get("companyName") or data.get("com") or ""),
                number=number,
                raw=raw,
            )

        history = _format_history(items)
        latest = history[0] if history else {"time": "", "context": ""}
        contexts = " ".join(item["context"] for item in history)
        signed = (
            str(data.get("state")) == "3"
            or str(data.get("ischeck")) == "1"
            or bool(SIGNED_PATTERN.search(contexts))
        )
        return TraceResult(
            ok=True,
            signed=signed,
            company=str(data.get("comName") or data.get("companyName") or data.get("com") or ""),
            number=number,
            latest_time=latest["time"],
            latest_context=latest["context"],
            raw=raw,
            history=history,
        )

    # Markdown 文本格式
    error_type = classify_error(raw)
    if error_type != "unknown":
        return TraceResult(
            ok=False, error_type=error_type, message=raw[:300], number=number, raw=raw
        )

    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    trace_lines = [line for line in lines if re.search(r"\d{4}[-/]\d{2}[-/]\d{2}", line)]
    history: list[dict[str, str]] = []
    for line in trace_lines:
        segments = [seg.strip() for seg in line.split("|") if seg.strip()]
        if len(segments) >= 3:
            history.append({"time": segments[0], "context": " ".join(segments[2:])})
        else:
            history.append({"time": "", "context": line[:200]})
    latest = history[0] if history else {"time": "", "context": (lines[0] if lines else "")[:200]}
    return TraceResult(
        ok=True,
        signed=bool(SIGNED_PATTERN.search(raw)),
        latest_time=latest["time"],
        latest_context=latest["context"],
        number=number,
        raw=raw,
        history=history,
    )


class Kuaidi100Client:
    """快递100 stdio 接口封装。"""

    def __init__(self, api_key: str = "", timeout: float = 15.0):
        key = (api_key or "").strip() or os.environ.get("KUAIDI100_API_KEY", "").strip()
        self.api_key = key or "null"
        self.timeout = timeout

    async def _get(self, path: str, params: dict[str, str]) -> str:
        """标准库 HTTP GET，放到线程池执行，避免阻塞 AstrBot 事件循环。"""
        query = urllib.parse.urlencode({"key": self.api_key, **params})
        url = f"{BASE_URL}{path}?{query}"

        def fetch() -> str:
            with urllib.request.urlopen(url, timeout=self.timeout) as response:
                return response.read().decode("utf-8", errors="replace")

        try:
            return await asyncio.to_thread(fetch)
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")[:200]
            raise RuntimeError(f"HTTP {exc.code}: {body}") from exc

    async def query_trace(self, number: str, phone: str = "") -> TraceResult:
        params = {"kuaidiNum": number}
        if phone:
            params["phone"] = phone
        try:
            raw = await self._get("/queryTrace", params)
        except Exception as exc:  # 网络层错误由上层决定本轮跳过还是提示
            return TraceResult(
                ok=False,
                error_type="network",
                message=f"网络请求失败: {exc}",
                number=number,
            )
        return parse_trace(raw, number)

    async def auto_number(self, number: str) -> dict[str, str]:
        """识别快递公司，返回 code/name，失败时返回空字符串。"""
        result: dict[str, str] = {"code": "", "name": "", "quota": ""}
        try:
            raw = await self._get("/autoNumber", {"kuaidiNum": number})
        except Exception:
            return result

        if QUOTA_PATTERN.search(raw):
            result["quota"] = QUOTA_GUIDE
            return result

        blob = raw
        try:
            blob = json.dumps(json.loads(raw), ensure_ascii=False)
        except (TypeError, json.JSONDecodeError):
            pass

        name_match = re.search(r'"(?:comName|companyName|name)"\s*:\s*"([^"]+)"', blob)
        if name_match:
            result["name"] = name_match.group(1)

        for code, chinese_name in COMPANY_NAMES.items():
            if re.search(rf'"{code}"|\b{code}\b', blob, re.IGNORECASE) or chinese_name in blob:
                result["code"] = code
                result["name"] = result["name"] or chinese_name
                break

        if result["code"] and not result["name"]:
            result["name"] = COMPANY_NAMES.get(result["code"], result["code"])
        return result
