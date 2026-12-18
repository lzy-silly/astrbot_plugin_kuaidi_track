"""多服务商物流查询抽象。

提供统一的 TraceResult 与 TrackingProvider 接口，当前内置：
- 快递100 stdio（默认，兼容原有 JSON / Markdown 返回）
- 快递鸟（单号识别 2002 + 快递查询 8002）
- 17TRACK（Track API v2.4：注册 + 查询快照）

全部使用标准库 urllib + asyncio.to_thread，无第三方依赖。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Mapping

# ---------------------------------------------------------------------------
# 通用常量与工具
# ---------------------------------------------------------------------------

KD100_BASE = "https://api.kuaidi100.com/stdio"
KDNIAO_URL = "https://api.kdniao.com/Ebusiness/EbusinessOrderHandle.aspx"
KDNIAO_SANDBOX_URL = "http://sandboxapi.kdniao.com:8080/kdniaosandbox/gateway/exterfaceInvoke.json"
TRACK17_BASE = "https://api.17track.net/track/v2.4"

PROVIDER_KUAIDI100 = "kuaidi100"
PROVIDER_KDNIAO = "kdniao"
PROVIDER_17TRACK = "17track"
ALL_PROVIDERS = (PROVIDER_KUAIDI100, PROVIDER_KDNIAO, PROVIDER_17TRACK)

PROVIDER_LABELS = {
    PROVIDER_KUAIDI100: "快递100",
    PROVIDER_KDNIAO: "快递鸟",
    PROVIDER_17TRACK: "17TRACK",
}

QUOTA_PATTERN = re.compile(
    r"免费调用额度已耗尽|额度不足|今日免费|额度已用完|次数已用完|"
    r"配额已用完|quota|limit.?exceeded|insufficient",
    re.IGNORECASE,
)
NEED_PHONE_PATTERN = re.compile(
    r"需要.{0,4}手机号|手机号.{0,6}(必填|需要|错误)|ParamInvalidException.*手机号|"
    r"phone number.*(required|invalid)|phone.*needed",
    re.IGNORECASE,
)
NOT_FOUND_PATTERN = re.compile(
    r"查不到|查无|单号错误|单号不存在|无轨迹|暂无轨迹|Carrier cannot be detected|"
    r"NotFound_InvalidCode|invalid (tracking )?number|no (tracking )?record",
    re.IGNORECASE,
)
SIGNED_PATTERN = re.compile(r"已签收|签收成功|快件已签收|delivered")

# 快递100 公司编码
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
}

PHONE_REQUIRED_CODES = {"shunfeng", "shunfengkuaiyun", "zhongtong"}

# 快递鸟公司编码
KDNIAO_COMPANY_NAMES: dict[str, str] = {
    "SF": "顺丰速运",
    "ZTO": "中通快递",
    "YTO": "圆通速递",
    "YD": "韵达快递",
    "STO": "申通快递",
    "JT": "极兔速递",
    "EMS": "EMS",
    "JD": "京东物流",
    "DBL": "德邦物流",
    "POST": "中国邮政",
}

QUOTA_GUIDE = (
    "今日免费调用额度已耗尽。可前往 https://api.kuaidi100.com 注册账号获取专属 "
    "API Key，并填入插件配置 api_key（或设置环境变量 KUAIDI100_API_KEY）后继续使用。"
)


def provider_guide(provider: str) -> str:
    """按服务商返回额度耗尽时的提示文案。"""
    if provider == PROVIDER_KDNIAO:
        return (
            "快递鸟查询额度已耗尽。请登录 https://www.kdniao.com/ 开通套餐，"
            "并在插件配置中填写 kdniao_ebusiness_id 与 kdniao_api_key。"
        )
    if provider == PROVIDER_17TRACK:
        return (
            "17TRACK 查询额度已耗尽。请登录 https://api.17track.net 充值或购买套餐，"
            "并在插件配置中填写 track17_token。"
        )
    return QUOTA_GUIDE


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


def _sort_history(items: list[dict[str, str]]) -> list[dict[str, str]]:
    return sorted(items, key=lambda item: _clean_time(item["time"]), reverse=True)


@dataclass
class TraceResult:
    """一次轨迹查询的结构化结果，所有服务商统一输出。"""

    ok: bool
    error_type: str | None = None
    message: str = ""
    company: str = ""
    number: str = ""
    latest_time: str = ""
    latest_context: str = ""
    signed: bool = False
    raw: str = ""
    provider: str = ""
    history: list[dict[str, str]] = field(default_factory=list)

    @property
    def signature(self) -> str:
        return f"{self.latest_time}|{self.latest_context}"


class TrackingProvider(ABC):
    """物流服务商统一接口。"""

    name = "base"
    label = "基础服务商"

    def __init__(self, timeout: float = 15.0):
        self.timeout = timeout

    @abstractmethod
    async def auto_number(self, number: str) -> dict[str, str]:
        """识别快递公司，返回 code/name，失败时返回空字符串或 error_type。"""

    @abstractmethod
    async def query_trace(
        self, number: str, phone: str = "", meta: dict[str, Any] | None = None
    ) -> TraceResult:
        """查询轨迹。meta 可承载服务商需要的中间状态（如 17TRACK carrier）。"""


async def _http_get(url: str, params: Mapping[str, str], timeout: float) -> str:
    full_url = f"{url}?{urllib.parse.urlencode(dict(params))}"

    def fetch() -> str:
        with urllib.request.urlopen(full_url, timeout=timeout) as response:
            return response.read().decode("utf-8", errors="replace")

    try:
        return await asyncio.to_thread(fetch)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:200]
        raise RuntimeError(f"HTTP {exc.code}: {body}") from exc


async def _http_post_form(url: str, form: Mapping[str, str], timeout: float) -> str:
    data = urllib.parse.urlencode(dict(form)).encode("utf-8")

    def fetch() -> str:
        req = urllib.request.Request(
            url,
            data=data,
            method="POST",
            headers={"Content-Type": "application/x-www-form-urlencoded;charset=utf-8"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return response.read().decode("utf-8", errors="replace")

    try:
        return await asyncio.to_thread(fetch)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:200]
        raise RuntimeError(f"HTTP {exc.code}: {body}") from exc


async def _http_post_json(
    url: str, payload: Any, headers: Mapping[str, str], timeout: float
) -> str:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    request_headers = {"Content-Type": "application/json; charset=utf-8", **dict(headers)}

    def fetch() -> str:
        req = urllib.request.Request(url, data=data, method="POST", headers=request_headers)
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return response.read().decode("utf-8", errors="replace")

    try:
        return await asyncio.to_thread(fetch)
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")[:200]
        raise RuntimeError(f"HTTP {exc.code}: {body}") from exc


def _network_error(number: str, provider: str, exc: Exception) -> TraceResult:
    return TraceResult(
        ok=False,
        error_type="network",
        message=f"网络请求失败: {exc}",
        number=number,
        provider=provider,
    )


# ---------------------------------------------------------------------------
# 快递100
# ---------------------------------------------------------------------------


def parse_kuaidi100_trace(raw: str, number: str = "") -> TraceResult:
    """解析快递100 stdio 的 JSON 或 Markdown 返回。"""
    if QUOTA_PATTERN.search(raw):
        return TraceResult(
            ok=False,
            error_type="quota",
            message="免费调用额度已耗尽",
            number=number,
            provider=PROVIDER_KUAIDI100,
        )

    data: Any = None
    try:
        data = json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        data = None

    if isinstance(data, dict):
        items = data.get("data")
        message = str(data.get("message") or "")
        company = str(
            data.get("comName") or data.get("companyName") or data.get("com") or ""
        )
        if not isinstance(items, list) or not items:
            return TraceResult(
                ok=False,
                error_type=classify_error(message or raw),
                message=(message or raw)[:300],
                company=company,
                number=number,
                raw=raw,
                provider=PROVIDER_KUAIDI100,
            )

        history = _sort_history(
            [
                {
                    "time": str(item.get("time") or item.get("ftime") or ""),
                    "context": str(item.get("context") or item.get("status") or ""),
                }
                for item in items
            ]
        )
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
            company=company,
            number=number,
            latest_time=latest["time"],
            latest_context=latest["context"],
            raw=raw,
            provider=PROVIDER_KUAIDI100,
            history=history,
        )

    error_type = classify_error(raw)
    if error_type != "unknown":
        return TraceResult(
            ok=False,
            error_type=error_type,
            message=raw[:300],
            number=number,
            raw=raw,
            provider=PROVIDER_KUAIDI100,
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
    history = _sort_history(history)
    latest = history[0] if history else {"time": "", "context": (lines[0] if lines else "")[:200]}
    return TraceResult(
        ok=True,
        signed=bool(SIGNED_PATTERN.search(raw)),
        latest_time=latest["time"],
        latest_context=latest["context"],
        number=number,
        raw=raw,
        provider=PROVIDER_KUAIDI100,
        history=history,
    )


class Kuaidi100Provider(TrackingProvider):
    name = PROVIDER_KUAIDI100
    label = PROVIDER_LABELS[PROVIDER_KUAIDI100]

    def __init__(self, api_key: str = "", timeout: float = 15.0):
        super().__init__(timeout)
        key = (api_key or "").strip() or os.environ.get("KUAIDI100_API_KEY", "").strip()
        self.api_key = key or "null"

    async def _get(self, path: str, params: dict[str, str]) -> str:
        return await _http_get(
            f"{KD100_BASE}{path}", {"key": self.api_key, **params}, self.timeout
        )

    async def query_trace(
        self, number: str, phone: str = "", meta: dict[str, Any] | None = None
    ) -> TraceResult:
        params = {"kuaidiNum": number}
        if phone:
            params["phone"] = phone
        try:
            raw = await self._get("/queryTrace", params)
        except Exception as exc:
            return _network_error(number, self.name, exc)
        return parse_kuaidi100_trace(raw, number)

    async def auto_number(self, number: str) -> dict[str, str]:
        result: dict[str, str] = {"code": "", "name": "", "quota": ""}
        try:
            raw = await self._get("/autoNumber", {"kuaidiNum": number})
        except Exception as exc:
            result["error_type"] = "network"
            result["message"] = str(exc)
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


# ---------------------------------------------------------------------------
# 快递鸟
# ---------------------------------------------------------------------------


class KdniaoProvider(TrackingProvider):
    """快递鸟：RequestType 2002 单号识别，8002 自动识别快递查询。"""

    name = PROVIDER_KDNIAO
    label = PROVIDER_LABELS[PROVIDER_KDNIAO]

    def __init__(
        self,
        ebusiness_id: str = "",
        api_key: str = "",
        timeout: float = 15.0,
        sandbox: bool = False,
    ):
        super().__init__(timeout)
        self.ebusiness_id = (
            (ebusiness_id or "").strip()
            or os.environ.get("KDNIAO_EBUSINESS_ID", "").strip()
        )
        self.api_key = (
            (api_key or "").strip() or os.environ.get("KDNIAO_API_KEY", "").strip()
        )
        self.url = KDNIAO_SANDBOX_URL if sandbox else KDNIAO_URL

    def _sign(self, request_data: str) -> str:
        md5_hex = hashlib.md5((request_data + self.api_key).encode("utf-8")).hexdigest()
        return base64.b64encode(md5_hex.encode("utf-8")).decode("ascii")

    async def _request(self, request_type: str, payload: dict[str, Any]) -> dict[str, Any]:
        request_data = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        form = {
            "RequestData": request_data,
            "EBusinessID": self.ebusiness_id,
            "RequestType": request_type,
            "DataSign": self._sign(request_data),
            "DataType": "2",
        }
        raw = await _http_post_form(self.url, form, self.timeout)
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"快递鸟返回非 JSON: {raw[:200]}") from exc
        if not isinstance(data, dict):
            raise RuntimeError("快递鸟返回格式异常")
        return data

    async def auto_number(self, number: str) -> dict[str, str]:
        result: dict[str, str] = {"code": "", "name": "", "quota": ""}
        try:
            data = await self._request("2002", {"LogisticCode": number})
        except Exception as exc:
            result["error_type"] = "network"
            result["message"] = str(exc)
            return result

        if not data.get("Success"):
            reason = str(data.get("Reason") or "快递鸟单号识别失败")
            result["error_type"] = classify_error(reason)
            result["message"] = reason
            if result["error_type"] == "quota":
                result["quota"] = provider_guide(self.name)
            return result

        shippers = data.get("Shippers")
        if isinstance(shippers, list) and shippers:
            first = shippers[0] if isinstance(shippers[0], dict) else {}
            code = str(first.get("ShipperCode") or "")
            result["code"] = code
            result["name"] = str(
                first.get("ShipperName") or KDNIAO_COMPANY_NAMES.get(code, code)
            )
        return result

    async def query_trace(
        self, number: str, phone: str = "", meta: dict[str, Any] | None = None
    ) -> TraceResult:
        meta = meta if isinstance(meta, dict) else {}
        shipper_code = str(
            meta.get("shipper_code") or meta.get("code") or ""
        ).upper()
        request_data: dict[str, str] = {"LogisticCode": number}
        if shipper_code:
            request_data["ShipperCode"] = shipper_code
        if phone:
            # 文档：SF 非快递鸟渠道单号需手机号后四位；JD 需商家编码。
            if shipper_code == "JD":
                request_data["CustomerName"] = phone
            elif shipper_code == "SF" or (not shipper_code and number.upper().startswith("SF")):
                request_data["CustomerName"] = phone[-4:]

        try:
            data = await self._request("8002", request_data)
        except Exception as exc:
            return _network_error(number, self.name, exc)

        if not data.get("Success"):
            reason = str(data.get("Reason") or "快递鸟查询失败")
            return TraceResult(
                ok=False,
                error_type=classify_error(reason),
                message=reason[:300],
                number=number,
                provider=self.name,
                raw=json.dumps(data, ensure_ascii=False),
            )

        traces = data.get("Traces")
        trace_items = traces if isinstance(traces, list) else []
        history = _sort_history(
            [
                {
                    "time": str(item.get("AcceptTime") or ""),
                    "context": " ".join(
                        part
                        for part in [
                            str(item.get("AcceptStation") or ""),
                            str(item.get("Remark") or ""),
                        ]
                        if part
                    ),
                }
                for item in trace_items
                if isinstance(item, dict)
            ]
        )
        latest = history[0] if history else {"time": "", "context": "暂无轨迹信息"}
        state = str(data.get("State") or "")
        state_ex = str(data.get("StateEx") or "")
        contexts = " ".join(item["context"] for item in history)
        signed = (
            state == "3"
            or state_ex.startswith("3")
            or bool(SIGNED_PATTERN.search(contexts))
        )
        code = str(data.get("ShipperCode") or shipper_code)
        meta["shipper_code"] = code

        return TraceResult(
            ok=True,
            signed=signed,
            company=str(
                data.get("ShipperName") or KDNIAO_COMPANY_NAMES.get(code, code)
            ),
            number=number,
            latest_time=latest["time"],
            latest_context=latest["context"],
            raw=json.dumps(data, ensure_ascii=False),
            provider=self.name,
            history=history,
        )


# ---------------------------------------------------------------------------
# 17TRACK
# ---------------------------------------------------------------------------


class Track17Provider(TrackingProvider):
    name = PROVIDER_17TRACK
    label = "17TRACK"

    def __init__(
        self, api_key: str = "", timeout: float = 15.0, lang: str = "zh-hans"
    ):
        super().__init__(timeout)
        key = (api_key or "").strip() or os.environ.get("API_17TRACK_KEY", "").strip()
        self.api_key = key or os.environ.get("17TRACK_API_KEY", "").strip()
        self.lang = lang or "zh-hans"
        self.headers = {"17token": self.api_key}

    async def _post(self, path: str, payload: Any) -> dict[str, Any]:
        raw = await _http_post_json(
            f"{TRACK17_BASE}{path}", payload, self.headers, self.timeout
        )
        try:
            data = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"17TRACK 返回非 JSON: {raw[:200]}") from exc
        if not isinstance(data, dict):
            raise RuntimeError("17TRACK 返回结构异常")
        return data

    def _register_payload(self, number: str, phone: str = "") -> dict[str, Any]:
        payload: dict[str, Any] = {
            "number": number,
            "lang": self.lang,
            "translation_mode": "UseDefaultLang",
        }
        if phone:
            if phone.isdigit() and len(phone) >= 4:
                payload["phone_number_last_4"] = phone[-4:]
            else:
                payload["phone_number"] = phone
        return payload

    async def auto_number(self, number: str) -> dict[str, str]:
        result: dict[str, str] = {"code": "", "name": "", "quota": ""}
        try:
            data = await self._post(
                "/register", [self._register_payload(number)]
            )
        except Exception as exc:
            result["error_type"] = "network"
            result["message"] = str(exc)
            return result

        if int(data.get("code", -1)) != 0:
            message = str(data.get("message") or "17TRACK 注册失败")
            result["error_type"] = classify_error(message)
            result["message"] = message
            if result["error_type"] == "quota":
                result["quota"] = provider_guide(self.name)
            return result

        rejected = data.get("data", {}).get("rejected") or []
        if rejected and isinstance(rejected[0], dict):
            error = rejected[0].get("error") or {}
            message = str(error.get("message") or "17TRACK 无法识别该单号")
            result["error_type"] = classify_error(message)
            result["message"] = message
            return result

        accepted = data.get("data", {}).get("accepted") or []
        if accepted and isinstance(accepted[0], dict):
            carrier = str(accepted[0].get("carrier") or "")
            result["code"] = carrier
            result["name"] = f"17TRACK carrier {carrier}" if carrier else ""
        return result

    async def query_trace(
        self, number: str, phone: str = "", meta: dict[str, Any] | None = None
    ) -> TraceResult:
        meta = meta if isinstance(meta, dict) else {}
        carrier = meta.get("carrier") or meta.get("code") or ""

        if not carrier:
            registration = await self.auto_number(number)
            if registration.get("quota") or registration.get("error_type"):
                return TraceResult(
                    ok=False,
                    error_type=registration.get("error_type") or "quota",
                    message=registration.get("message") or registration.get("quota", ""),
                    number=number,
                    provider=self.name,
                )
            carrier = registration.get("code", "")
            if carrier:
                meta["carrier"] = int(carrier) if str(carrier).isdigit() else carrier

        payload: dict[str, Any] = {"number": number}
        if carrier:
            try:
                payload["carrier"] = int(carrier)
            except (TypeError, ValueError):
                pass

        try:
            data = await self._post("/gettrackinfo", [payload])
        except Exception as exc:
            return _network_error(number, self.name, exc)

        if int(data.get("code", -1)) != 0:
            message = str(data.get("message") or "17TRACK 查询失败")
            return TraceResult(
                ok=False,
                error_type=classify_error(message),
                message=message[:300],
                number=number,
                provider=self.name,
            )

        accepted = data.get("data", {}).get("accepted") or []
        if not accepted or not isinstance(accepted[0], dict):
            rejected = data.get("data", {}).get("rejected") or []
            message = "17TRACK 未返回轨迹"
            if rejected and isinstance(rejected[0], dict):
                error = rejected[0].get("error") or {}
                message = str(error.get("message") or message)
            return TraceResult(
                ok=False,
                error_type=classify_error(message),
                message=message[:300],
                number=number,
                provider=self.name,
            )

        accepted_item = accepted[0]
        track_info = accepted_item.get("track_info") or {}
        parsed_carrier = accepted_item.get("carrier") or carrier
        if parsed_carrier:
            meta["carrier"] = int(parsed_carrier) if str(parsed_carrier).isdigit() else parsed_carrier

        events: list[dict[str, str]] = []
        providers = (track_info.get("tracking") or {}).get("providers") or []
        for provider_item in providers:
            if not isinstance(provider_item, dict):
                continue
            for event in provider_item.get("events") or []:
                if not isinstance(event, dict):
                    continue
                raw_time = event.get("time_raw") or {}
                time_value = ""
                if isinstance(raw_time, dict) and raw_time.get("date"):
                    time_value = f"{raw_time.get('date')} {raw_time.get('time') or ''}".strip()
                time_value = time_value or str(event.get("time_iso") or "")
                translation = event.get("description_translation") or {}
                description = str(
                    (translation.get("description") if isinstance(translation, dict) else None)
                    or event.get("description")
                    or ""
                )
                location = str(event.get("location") or "")
                context = " ".join(part for part in [location, description] if part)
                if context:
                    events.append({"time": time_value, "context": context})
        history = _sort_history(events)

        latest_event = track_info.get("latest_event") or {}
        latest_time = ""
        latest_context = ""
        if isinstance(latest_event, dict):
            raw_time = latest_event.get("time_raw") or {}
            if isinstance(raw_time, dict) and raw_time.get("date"):
                latest_time = f"{raw_time.get('date')} {raw_time.get('time') or ''}".strip()
            latest_time = latest_time or str(latest_event.get("time_iso") or "")
            translation = latest_event.get("description_translation") or {}
            description = str(
                (translation.get("description") if isinstance(translation, dict) else None)
                or latest_event.get("description")
                or ""
            )
            location = str(latest_event.get("location") or "")
            latest_context = " ".join(part for part in [location, description] if part)
        if not latest_context and history:
            latest_time = history[0]["time"]
            latest_context = history[0]["context"]

        status = str((track_info.get("latest_status") or {}).get("status") or "")
        signed = status == "Delivered" or bool(SIGNED_PATTERN.search(latest_context))

        company = ""
        if providers and isinstance(providers[0], dict):
            provider_info = providers[0].get("provider") or {}
            if isinstance(provider_info, dict):
                company = str(provider_info.get("name") or "")

        return TraceResult(
            ok=True,
            signed=signed,
            company=company,
            number=number,
            latest_time=latest_time,
            latest_context=latest_context or status,
            raw=json.dumps(data, ensure_ascii=False)[:5000],
            provider=self.name,
            history=history,
        )


# ---------------------------------------------------------------------------
# 工厂
# ---------------------------------------------------------------------------


def _to_float(value: Any, default: float = 15.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def build_provider(config: Mapping[str, Any]) -> TrackingProvider:
    """根据插件配置构造服务商实例。"""
    timeout = _to_float(config.get("request_timeout", 15.0))
    provider = str(config.get("provider") or PROVIDER_KUAIDI100).strip().lower()

    if provider == PROVIDER_KDNIAO:
        sandbox = bool(config.get("kdniao_sandbox", False))
        return KdniaoProvider(
            ebusiness_id=str(config.get("kdniao_ebusiness_id") or ""),
            api_key=str(config.get("kdniao_api_key") or ""),
            timeout=timeout,
            sandbox=sandbox,
        )
    if provider in (PROVIDER_17TRACK, "track17", "17track"):
        return Track17Provider(
            api_key=str(config.get("track17_token") or ""),
            timeout=timeout,
            lang=str(config.get("track17_lang") or "zh-hans"),
        )
    return Kuaidi100Provider(
        api_key=str(config.get("api_key") or ""),
        timeout=timeout,
    )


def provider_label(provider: str) -> str:
    return PROVIDER_LABELS.get(provider, provider or PROVIDER_KUAIDI100)


def provider_needs_phone(provider: str, code: str) -> bool:
    """识别结果提示是否需要手机号。"""
    code = (code or "").strip().upper()
    if provider == PROVIDER_KDNIAO:
        return code in {"SF", "JD"}
    if provider == PROVIDER_17TRACK:
        return False
    return code.lower() in PHONE_REQUIRED_CODES


# 兼容旧引用
Kuaidi100Client = Kuaidi100Provider
parse_trace = parse_kuaidi100_trace
