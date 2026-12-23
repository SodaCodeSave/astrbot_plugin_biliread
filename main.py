import re
import json
import time
import asyncio
import os
import tempfile
import random
import hashlib
import urllib.parse
import aiohttp
from typing import Optional, Dict, Any, List, Tuple

from astrbot.api.event import filter, AstrMessageEvent
from astrbot.api.message_components import Image, Plain
from astrbot.api.star import Context, Star, register
from astrbot.api import logger, AstrBotConfig
from astrbot.core.agent.run_context import ContextWrapper
from astrbot.core.agent.tool import FunctionTool
from astrbot.core.astr_agent_context import AstrAgentContext

from pydantic import Field
from pydantic.dataclasses import dataclass

# BVID 格式预编译正则：BV开头，后续为字母或数字
BVID_PATTERN = re.compile(r"BV[a-zA-Z0-9]{10,12}")

# 从链接、卡片或文本中提取视频标识的正则
BILI_URL_BVID_PATTERN = re.compile(r"bilibili\.com/video/(BV[A-Za-z0-9]{10,12})", re.I)
BILI_B23_PATTERN = re.compile(r"b23\.tv/([A-Za-z0-9]+)", re.I)
BVID_TEXT_PATTERN = re.compile(r"(?<![A-Za-z0-9])BV[A-Za-z0-9]{10,12}")

# 请求 B 站接口时使用的通用请求头
BILI_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
BILI_REFERER = "https://www.bilibili.com/"

BILI_API_VIEW = "https://api.bilibili.com/x/web-interface/view"
BILI_API_NAV = "https://api.bilibili.com/x/web-interface/nav"
BILI_API_PLAYER = "https://api.bilibili.com/x/player/wbi/v2"
BILI_QR_GENERATE = "https://passport.bilibili.com/x/passport-login/web/qrcode/generate"
BILI_QR_POLL = "https://passport.bilibili.com/x/passport-login/web/qrcode/poll"

QR_POLL_INTERVAL = 2
QR_LOGIN_TIMEOUT = 150
QR_STATE_NOT_SCANNED = 86101
QR_STATE_SCANNED = 86090
QR_STATE_EXPIRED = 86038
QR_STATE_SUCCESS = 0

# WBI 签名使用的字符重排顺序
WBI_KEY_ORDER = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
    33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40,
    61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62,
    11, 36, 20, 34, 44, 52,
]

DM_RAND_CHARS = "ABCDEFGHIJK"

# 缓存的 WBI mixin key 及其日期
_wbi_cache: Dict[str, str] = {"key": "", "date": ""}


class BiliApiError(Exception):
    """B 站接口请求失败，异常信息可直接展示给用户"""


async def resolve_b23(short_url: str) -> str:
    """
    解析 b23.tv 短链，返回真实的长链接
    """
    timeout = aiohttp.ClientTimeout(total=10)
    headers = {
        "User-Agent": BILI_USER_AGENT,
        "Referer": BILI_REFERER,
    }

    if not short_url.startswith("http"):
        short_url = "https://" + short_url

    async with aiohttp.ClientSession(timeout=timeout) as session:
        # 第一次请求
        async with session.get(
            short_url, headers=headers, allow_redirects=False
        ) as response:
            real_url = response.headers.get("Location", short_url)

        # 处理重定向
        max_redirects = 10
        for _ in range(max_redirects):
            if not real_url.startswith("http"):
                break
            async with session.get(
                real_url, headers=headers, allow_redirects=False
            ) as response:
                next_url = response.headers.get("Location")
                if not next_url:
                    break
                real_url = next_url

    # 提取BVID
    match = BVID_PATTERN.search(real_url)

    logger.info(f"解析b23.tv短链成功：{short_url} -> {real_url}")

    bvid = match.group(0) if match else ""
    if not bvid:
        logger.error(f"解析b23.tv短链失败：{short_url} -> {real_url}")
        return "error"

    logger.info(f"解析视频链接成功：{short_url} -> {bvid}")

    return bvid


def _iter_nested_strings(value, depth: int = 0):
    """递归遍历卡片数据，产出其中所有字符串（含嵌套 JSON 字符串）"""
    if depth > 8:
        return
    if isinstance(value, str):
        stripped = value.strip()
        if stripped[:1] in ("{", "["):
            try:
                nested = json.loads(stripped)
            except (json.JSONDecodeError, TypeError):
                pass
            else:
                yield from _iter_nested_strings(nested, depth + 1)
                return
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _iter_nested_strings(item, depth + 1)
    elif isinstance(value, (list, tuple)):
        for item in value:
            yield from _iter_nested_strings(item, depth + 1)


def _find_bili_target(text: str) -> str:
    """从单段文本中提取 BVID 或 b23 短链"""
    decoded = urllib.parse.unquote(text)
    match = BILI_URL_BVID_PATTERN.search(decoded)
    if match:
        return "BV" + match.group(1)[2:]
    match = BILI_B23_PATTERN.search(decoded)
    if match:
        return "https://b23.tv/" + match.group(1)
    match = BVID_TEXT_PATTERN.search(decoded)
    if match:
        return match.group(0)
    return ""


def _collect_card_payloads(event) -> List[Any]:
    """收集消息中的 QQ 小程序卡片 / XML 卡片原始数据"""
    payloads: List[Any] = []
    message_obj = getattr(event, "message_obj", None)
    components = getattr(message_obj, "message", None) or []
    for component in components:
        comp_type = str(getattr(component, "type", "")).lower()
        if type(component).__name__.lower() == "json" or comp_type == "json":
            data = getattr(component, "data", None)
            if data is not None:
                payloads.append(data)

    raw_message = getattr(message_obj, "raw_message", None)
    segments = None
    if isinstance(raw_message, dict):
        segments = raw_message.get("message")
    else:
        segments = getattr(raw_message, "message", None)
    if isinstance(segments, list):
        for segment in segments:
            seg_type = None
            data = None
            if isinstance(segment, dict):
                seg_type = segment.get("type")
                data = segment.get("data")
            else:
                seg_type = getattr(segment, "type", None)
                data = getattr(segment, "data", None)
            if seg_type not in ("json", "xml"):
                continue
            if isinstance(data, dict):
                data = data.get("data", data)
            if data is not None:
                payloads.append(data)
    return payloads


def extract_bili_target(event) -> str:
    """从事件中提取 B 站视频标识：优先卡片，其次消息文本"""
    for payload in _collect_card_payloads(event):
        for text in _iter_nested_strings(payload):
            target = _find_bili_target(text)
            if target:
                return target
    message_str = getattr(event, "message_str", "") or ""
    return _find_bili_target(message_str)


def _extract_query_cookies(url: str) -> Dict[str, str]:
    """从登录成功跳转链接中提取 Cookie 原始值（保留百分号编码）"""
    result: Dict[str, str] = {}
    query = urllib.parse.urlparse(url).query
    for part in query.split("&"):
        if "=" not in part:
            continue
        key, value = part.split("=", 1)
        key = urllib.parse.unquote(key)
        if key in ("SESSDATA", "bili_jct", "DedeUserID", "buvid3", "buvid4"):
            result[key] = value
    return result


def _extract_set_cookie_cookies(headers: List[str]) -> Dict[str, str]:
    """从 Set-Cookie 响应头中提取登录 Cookie"""
    result: Dict[str, str] = {}
    for header in headers:
        first = header.split(";", 1)[0]
        if "=" not in first:
            continue
        key, value = first.split("=", 1)
        key = key.strip()
        if key in ("SESSDATA", "bili_jct", "DedeUserID", "buvid3", "buvid4"):
            result[key] = value.strip()
    return result


def _build_qr_image(url: str, path: str) -> None:
    """把登录链接渲染成二维码图片"""
    import qrcode

    qr = qrcode.QRCode(
        version=1,
        error_correction=qrcode.constants.ERROR_CORRECT_M,
        box_size=10,
        border=2,
    )
    qr.add_data(url)
    qr.make(fit=True)
    image = qr.make_image(fill_color="#fb7299", back_color="white")
    image.save(path)


async def _passport_request_json(
    session: aiohttp.ClientSession, url: str, params: Optional[dict] = None
) -> Tuple[dict, List[str]]:
    """请求 B 站登录相关接口，返回 JSON 数据和 Set-Cookie 响应头"""
    headers = {
        "User-Agent": BILI_USER_AGENT,
        "Referer": BILI_REFERER,
        "Origin": "https://www.bilibili.com",
        "Accept": "application/json, text/plain, */*",
    }
    async with session.get(url, params=params, headers=headers) as resp:
        text = await resp.text(errors="ignore")
        try:
            set_cookies = list(resp.headers.getall("Set-Cookie", []))
        except AttributeError:
            raw_cookie = resp.headers.get("Set-Cookie")
            set_cookies = [raw_cookie] if raw_cookie else []
        if resp.status == 412:
            raise BiliApiError("B 站触发风控验证（HTTP 412），请稍后重试。")
        if resp.status != 200:
            raise BiliApiError(f"B 站登录接口请求失败，HTTP 状态码: {resp.status}")
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            raise BiliApiError("B 站登录接口返回内容无法解析，可能触发了风控验证。")
    if payload.get("code") != 0:
        message = payload.get("message") or payload.get("code")
        raise BiliApiError(f"B 站登录接口返回错误：{message}")
    return payload.get("data") or {}, set_cookies


@dataclass(config=dict(arbitrary_types_allowed=True))
class BilibiliTool(FunctionTool[AstrAgentContext]):
    name: str = "bilibili_read"
    description: str = "获取一个哔哩哔哩视频的概要。如果视频没有字幕则返回提示信息。"
    parameters: dict = Field(
        default_factory=lambda: {
            "type": "object",
            "properties": {
                "bvid": {
                    "type": "string",
                    "description": "想要获取的哔哩哔哩视频的BVID或是b23.tv链接，例如BV1GJ411x7h7或https://b23.tv/4bdIZBf",
                },
            },
            "required": ["bvid"],
        }
    )

    # 配置参数
    sessdata: str = ""
    bili_jct: str = ""
    ct: Context = Field(default=None)
    llm_provider_id: str = ""
    # 字幕最大长度限制，防止上下文溢出
    max_subtitle_length: int = 4000

    def _check_config(self) -> Optional[str]:
        """防御性检查：确保核心依赖已注入"""
        if not self.ct:
            return "插件内部错误：上下文未注入"
        if not self.llm_provider_id:
            return "插件配置错误：未配置 llm_provider_id"
        return None

    def _build_headers(self) -> Dict[str, str]:
        """构造携带登录 Cookie 的请求头"""
        headers = {
            "User-Agent": BILI_USER_AGENT,
            "Referer": BILI_REFERER,
            "Origin": "https://www.bilibili.com",
            "Accept": "application/json, text/plain, */*",
        }
        cookies = []
        if self.sessdata:
            sessdata = self.sessdata
            # 浏览器复制的 SESSDATA 通常是已编码的，未编码时补一次编码
            if "%" not in sessdata:
                sessdata = urllib.parse.quote(sessdata)
            cookies.append(f"SESSDATA={sessdata}")
        if self.bili_jct:
            cookies.append(f"bili_jct={self.bili_jct}")
        if cookies:
            headers["Cookie"] = "; ".join(cookies)
        return headers

    async def _request_json(
        self, session: aiohttp.ClientSession, url: str, params: Optional[dict] = None
    ) -> dict:
        """发起 GET 请求并解析 JSON 响应"""
        async with session.get(
            url, params=params, headers=self._build_headers()
        ) as resp:
            text = await resp.text(errors="ignore")
            if resp.status == 412:
                raise BiliApiError(
                    "B 站触发风控验证（HTTP 412），请稍后重试或更换网络环境。"
                )
            if resp.status != 200:
                raise BiliApiError(f"B 站接口请求失败，HTTP 状态码: {resp.status}")
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                raise BiliApiError("B 站接口返回内容无法解析，可能触发了风控验证。")

    async def _get_wbi_mixin_key(self, session: aiohttp.ClientSession) -> str:
        """获取 WBI 签名所需的 mixin key，按天缓存"""
        today = time.strftime("%Y-%m-%d")
        if _wbi_cache["key"] and _wbi_cache["date"] == today:
            return _wbi_cache["key"]

        payload = await self._request_json(session, BILI_API_NAV)
        data = payload.get("data") or {}
        wbi_img = data.get("wbi_img") or {}
        img_url = wbi_img.get("img_url", "")
        sub_url = wbi_img.get("sub_url", "")
        if not img_url or not sub_url:
            raise BiliApiError(
                f"获取 WBI 密钥失败：{payload.get('message') or '接口未返回 wbi_img'}"
            )
        if not data.get("isLogin"):
            raise BiliApiError(
                "B 站登录凭证无效或已过期（SESSDATA），请重新登录后更新 Cookie。"
            )

        raw_key = (
            img_url.rsplit("/", 1)[-1].split(".")[0]
            + sub_url.rsplit("/", 1)[-1].split(".")[0]
        )
        mixin_key = "".join(
            raw_key[i] for i in WBI_KEY_ORDER if i < len(raw_key)
        )[:32]

        _wbi_cache["key"] = mixin_key
        _wbi_cache["date"] = today
        return mixin_key

    def _encode_wbi(self, params: Dict[str, Any], mixin_key: str) -> Dict[str, Any]:
        """为请求参数追加 wts 与 w_rid 签名"""
        signed = {
            key: (int(value) if isinstance(value, bool) else value)
            for key, value in params.items()
        }
        signed["wts"] = int(time.time())
        query = urllib.parse.urlencode(sorted(signed.items()))
        signed["w_rid"] = hashlib.md5(
            (query + mixin_key).encode("utf-8")
        ).hexdigest()
        return signed

    def _build_player_params(self, bvid: str, cid: int) -> Dict[str, Any]:
        """构造获取播放器信息（含字幕列表）的请求参数"""
        return {
            "bvid": bvid,
            "cid": cid,
            "web_location": 1315873,
            "isGaiaAvoided": 0,
            "dm_img_list": "[]",
            "dm_img_str": "".join(random.sample(DM_RAND_CHARS, 2)),
            "dm_cover_img_str": "".join(random.sample(DM_RAND_CHARS, 2)),
            "dm_img_inter": '{"ds":[],"wh":[0,0,0],"of":[0,0,0]}',
        }

    async def _get_video_info(
        self, session: aiohttp.ClientSession, bvid: str
    ) -> dict:
        """获取视频基础信息（标题、CID 等）"""
        payload = await self._request_json(
            session, BILI_API_VIEW, params={"bvid": bvid}
        )
        code = payload.get("code")
        if code != 0:
            message = payload.get("message") or code
            raise BiliApiError(f"获取视频信息失败：{message}")
        return payload.get("data") or {}

    async def _get_subtitles(
        self, session: aiohttp.ClientSession, bvid: str, cid: int
    ) -> List[dict]:
        """获取视频字幕元数据列表"""
        mixin_key = await self._get_wbi_mixin_key(session)
        params = self._encode_wbi(
            self._build_player_params(bvid, cid), mixin_key
        )
        payload = await self._request_json(
            session, BILI_API_PLAYER, params=params
        )
        code = payload.get("code")
        if code in (-101, -111):
            raise BiliApiError(
                "B 站登录凭证无效或已过期（SESSDATA），请重新登录后更新 Cookie。"
            )
        if code in (-352, -412, -4120001):
            raise BiliApiError("B 站触发风控校验，请稍后重试。")
        if code != 0:
            message = payload.get("message") or code
            raise BiliApiError(f"获取字幕信息失败：{message}")
        subtitle = (payload.get("data") or {}).get("subtitle") or {}
        return subtitle.get("subtitles") or []

    async def _download_subtitle(
        self, session: aiohttp.ClientSession, subtitle_url: str
    ) -> dict:
        """下载并解析字幕 JSON 内容"""
        if subtitle_url.startswith("//"):
            subtitle_url = "https:" + subtitle_url
        elif not subtitle_url.startswith("http"):
            subtitle_url = "https://" + subtitle_url
        return await self._request_json(session, subtitle_url)

    @staticmethod
    def _pick_subtitle(subtitles: List[dict]) -> dict:
        """优先选择中文字幕，找不到时回退到第一条字幕"""
        preferred = ("zh-CN", "zh-Hans", "zh", "ai-zh")
        for lan in preferred:
            for sub in subtitles:
                if sub.get("lan") == lan:
                    return sub
        for sub in subtitles:
            if (sub.get("lan") or "").startswith("zh"):
                return sub
        return subtitles[0]

    async def fetch_subtitle(self, bvid: str) -> Tuple[bool, str, str]:
        """提取视频字幕文本，返回 (是否成功, 标题或错误信息, 字幕文本)"""
        if "b23" in bvid:
            bvid = await resolve_b23(bvid)
        elif not BVID_PATTERN.match(bvid):
            bvid = await resolve_b23("https://b23.tv/" + bvid)

        if bvid == "error":
            return False, "解析b23.tv短链失败，请检查链接是否正确", ""

        if not self.sessdata:
            return False, "插件未配置 B 站 SESSDATA，无法获取字幕，请先在插件配置中填写登录 Cookie。", ""

        logger.info(f"开始解析视频：{bvid}")

        try:
            timeout = aiohttp.ClientTimeout(total=15)

            async with aiohttp.ClientSession(timeout=timeout) as session:
                info = await self._get_video_info(session, bvid)
                title = info.get("title") or "未知标题"

                cid = info.get("cid")
                if not cid:
                    pages = info.get("pages") or []
                    cid = pages[0].get("cid") if pages else None
                if not cid:
                    return False, f"视频《{title}》获取 CID 失败。", ""

                subtitles = await self._get_subtitles(session, bvid, cid)
                if not subtitles:
                    return False, f"视频《{title}》暂无可用字幕，无法生成总结。", ""

                target_subtitle = self._pick_subtitle(subtitles)
                subtitle_url = target_subtitle.get("subtitle_url", "")
                if not subtitle_url:
                    return False, "错误：字幕元数据中缺失 URL。", ""

                log_url = subtitle_url.split("?")[0]
                logger.info(f"正在获取视频《{title}》字幕: {log_url}")

                subtitle_json = await self._download_subtitle(session, subtitle_url)

            body = subtitle_json.get("body", [])
            raw_text = "\n".join([item.get("content", "") for item in body])

            if len(raw_text) > self.max_subtitle_length:
                logger.info(f"字幕过长 ({len(raw_text)}字符)，已执行截断。")
                raw_text = (
                    raw_text[: self.max_subtitle_length] + "\n...(后续内容已省略)"
                )

            if not raw_text:
                return False, f"视频《{title}》字幕内容解析为空。", ""

            return True, title, raw_text

        except BiliApiError as e:
            logger.warning(f"获取视频 {bvid} 字幕失败：{e}")
            return False, str(e), ""
        except aiohttp.ClientError as e:
            logger.error(f"网络请求异常: {e}")
            return False, "网络请求异常，请稍后重试。", ""
        except KeyError as e:
            logger.error(f"数据解析异常，结构可能发生变更: {e}")
            return False, "解析字幕数据时发生错误，可能是 API 结构变更。", ""
        except Exception as e:
            logger.exception(f"处理 BVID {bvid} 时发生未知错误")
            return False, f"处理视频时发生内部错误: {str(e)}", ""

    async def read_video(self, bvid: str) -> str:
        """获取字幕并调用配置的模型生成视频总结"""
        config_err = self._check_config()
        if config_err:
            return config_err

        ok, title, subtitle_text = await self.fetch_subtitle(bvid)
        if not ok:
            return title

        prompt = (
            f"视频标题：《{title}》\n"
            f"字幕内容：\n{subtitle_text}\n\n"
            f"请根据上述字幕内容总结视频的核心观点，保留关键信息。"
        )
        try:
            return await self.ct.llm_generate(
                chat_provider_id=self.llm_provider_id,
                prompt=prompt,
            )
        except Exception as e:
            logger.exception(f"调用模型总结视频《{title}》时失败")
            return f"生成视频总结时发生错误: {str(e)}"

    async def call(self, context: ContextWrapper[AstrAgentContext], **kwargs) -> str:
        bvid = kwargs.get("bvid", "").strip()
        return await self.read_video(bvid)


@register(
    "astrbot_plugin_biliread",
    "SodaCode & CodeBuddy & GLM-5",
    "告别机械式的视频大纲复制，让你的 AstrBot 拥有真正“看懂” B 站视频的能力。",
    "1.2.3",
)
class BiliRead(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)
        self.config = config

        # 1. 安全的配置读取
        # 兼容 config 是字典或 Pydantic 对象的情况
        if isinstance(config, dict):
            plugin_config = config
        elif hasattr(config, "model_dump"):
            # Pydantic v2
            plugin_config = config.model_dump()
        elif hasattr(config, "dict"):
            # Pydantic v1
            plugin_config = config.dict()
        else:
            logger.warning(f"不支持的配置类型: {type(config)}，使用默认空配置。")
            plugin_config = {}

        # 2. 提取配置项
        bilibili_cookie = plugin_config.get("bilibili_cookie", {})

        # 明确语义：不再使用有歧义的 'id'，统一读取 'bili_jct'
        # 如果用户配置了 'id'，代码逻辑上也可以尝试兼容读取，但优先使用正确键名
        sessdata = bilibili_cookie.get("sessdata", "")
        bili_jct = bilibili_cookie.get("bili_jct", bilibili_cookie.get("id", ""))
        llm_provider_id = plugin_config.get("llm_provider_id", "")
        max_len = plugin_config.get("max_subtitle_length", 4000)
        read_mode = plugin_config.get("read_mode", "auto")
        if read_mode not in ("auto", "tool", "hybrid"):
            logger.warning(f"BiliRead: 未知的 read_mode={read_mode}，已回退为 auto。")
            read_mode = "auto"
        self.read_mode = read_mode

        # 3. 配置完整性校验日志
        if not sessdata:
            logger.warning(
                "BiliRead: SESSDATA 未配置，可能导致无法获取高质量字幕或鉴权失败。"
            )
        if not bili_jct:
            logger.warning("BiliRead: bili_jct 未配置。")
        if not llm_provider_id:
            logger.error("BiliRead: llm_provider_id 未配置，LLM 功能将不可用。")

        # 4. 注册工具
        tool = BilibiliTool(
            sessdata=sessdata,
            bili_jct=bili_jct,
            ct=self.context,
            llm_provider_id=llm_provider_id,
            max_subtitle_length=max_len,
        )
        self.tool = tool
        self.context.add_llm_tools(tool)

    async def initialize(self):
        pass

    async def _generate_login_qr(self, session: aiohttp.ClientSession) -> Tuple[str, str]:
        """生成扫码登录二维码，返回 (登录链接, qrcode_key)"""
        data, _ = await _passport_request_json(session, BILI_QR_GENERATE)
        url = str(data.get("url") or "")
        qrcode_key = str(data.get("qrcode_key") or "")
        if not url or not qrcode_key:
            raise BiliApiError("生成二维码失败：响应缺少 url 或 qrcode_key。")
        return url, qrcode_key

    async def _poll_login_qr(
        self, session: aiohttp.ClientSession, qrcode_key: str
    ) -> Tuple[int, str, Dict[str, str]]:
        """查询扫码状态，成功时返回登录 Cookie 字典"""
        data, set_cookies = await _passport_request_json(
            session, BILI_QR_POLL, params={"qrcode_key": qrcode_key}
        )
        state = int(data.get("code", -1))
        message = str(data.get("message") or "")
        if state != QR_STATE_SUCCESS:
            return state, message, {}

        credentials = _extract_query_cookies(str(data.get("url") or ""))
        for key, value in _extract_set_cookie_cookies(set_cookies).items():
            credentials.setdefault(key, value)
        return state, message, credentials

    def _apply_credentials(self, sessdata: str, bili_jct: str) -> None:
        """更新运行时工具和插件配置中的登录 Cookie"""
        self.tool.sessdata = sessdata
        self.tool.bili_jct = bili_jct
        if isinstance(self.config, dict):
            cookie_config = self.config.get("bilibili_cookie")
            if not isinstance(cookie_config, dict):
                cookie_config = {}
                self.config["bilibili_cookie"] = cookie_config
            cookie_config["sessdata"] = sessdata
            cookie_config["id"] = bili_jct
            if "bili_jct" in cookie_config:
                cookie_config["bili_jct"] = bili_jct

    async def _persist_config(self) -> bool:
        """把更新后的插件配置写入磁盘，返回是否保存成功"""
        save_async = getattr(self.config, "save_config_async", None)
        if callable(save_async):
            await save_async()
            return True
        save_sync = getattr(self.config, "save_config", None)
        if callable(save_sync):
            save_sync()
            return True
        logger.warning("BiliRead: 当前配置对象不支持保存，扫码登录结果未能持久化。")
        return False

    @filter.command("bili_login")
    async def bili_login(self, event: AstrMessageEvent):
        """管理员通过 /bili_login 扫码登录并保存 Cookie"""
        if not event.is_admin():
            yield event.plain_result("仅管理员可以执行 B 站扫码登录。")
            event.stop_event()
            return

        try:
            import qrcode  # noqa: F401
        except ImportError:
            yield event.plain_result("缺少 qrcode 依赖，请重新安装插件依赖后重试。")
            event.stop_event()
            return

        timeout = aiohttp.ClientTimeout(total=15)
        image_path = ""
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                try:
                    qr_url, qr_key = await self._generate_login_qr(session)
                except BiliApiError as e:
                    yield event.plain_result(f"生成登录二维码失败：{e}")
                    event.stop_event()
                    return
                except aiohttp.ClientError as e:
                    logger.error(f"生成二维码网络请求失败：{e}")
                    yield event.plain_result("生成登录二维码失败：网络请求异常，请稍后重试。")
                    event.stop_event()
                    return

                image_path = tempfile.mktemp(prefix="bili_login_", suffix=".png")
                try:
                    _build_qr_image(qr_url, image_path)
                except Exception as e:
                    logger.error(f"生成二维码图片失败：{e}")
                    yield event.plain_result("生成二维码图片失败，请检查 qrcode 依赖是否安装完整。")
                    event.stop_event()
                    return

                yield event.chain_result(
                    [
                        Image.fromFileSystem(image_path),
                        Plain(
                            f"请使用 B 站手机客户端扫描二维码并确认登录（{QR_LOGIN_TIMEOUT} 秒内有效）。"
                        ),
                    ]
                )

                deadline = time.monotonic() + QR_LOGIN_TIMEOUT
                scanned_notified = False
                error_count = 0
                while time.monotonic() < deadline:
                    await asyncio.sleep(QR_POLL_INTERVAL)
                    try:
                        state, message, credentials = await self._poll_login_qr(
                            session, qr_key
                        )
                        error_count = 0
                    except aiohttp.ClientError as e:
                        error_count += 1
                        logger.warning(f"查询扫码状态网络异常：{e}")
                        if error_count >= 3:
                            yield event.plain_result(
                                "查询登录状态失败，请检查网络后重新发送 /bili_login。"
                            )
                            event.stop_event()
                            return
                        continue
                    except BiliApiError as e:
                        yield event.plain_result(f"查询登录状态失败：{e}")
                        event.stop_event()
                        return

                    if state == QR_STATE_SUCCESS:
                        sessdata = credentials.get("SESSDATA", "")
                        bili_jct = credentials.get("bili_jct", "")
                        if not sessdata or not bili_jct:
                            yield event.plain_result(
                                "扫码已确认，但未获取到完整 Cookie，请重新发送 /bili_login。"
                            )
                            event.stop_event()
                            return
                        self._apply_credentials(sessdata, bili_jct)
                        saved = await self._persist_config()
                        if saved:
                            yield event.plain_result(
                                "B 站登录成功，Cookie 已保存到插件配置并立即生效。"
                            )
                        else:
                            yield event.plain_result(
                                "B 站登录成功，Cookie 已在本次运行中生效，但配置未能自动保存，请手动填写到插件配置中。"
                            )
                        event.stop_event()
                        return

                    if state == QR_STATE_EXPIRED:
                        yield event.plain_result(
                            "二维码已过期，请重新发送 /bili_login 生成新的二维码。"
                        )
                        event.stop_event()
                        return

                    if state == QR_STATE_SCANNED and not scanned_notified:
                        scanned_notified = True
                        yield event.plain_result("已扫描二维码，请在手机上确认登录。")

                yield event.plain_result(
                    "等待扫码超时，请重新发送 /bili_login 生成新的二维码。"
                )
                event.stop_event()
        finally:
            if image_path and os.path.exists(image_path):
                try:
                    os.remove(image_path)
                except OSError:
                    pass

    @filter.event_message_type(filter.EventMessageType.ALL)
    async def on_bilibili_message(self, event: AstrMessageEvent):
        """自动识别消息中的 B 站链接或 QQ 小程序卡片并按模式处理"""
        if self.read_mode == "tool":
            return

        target = extract_bili_target(event)
        if not target:
            return

        logger.info(f"检测到 B 站视频标识：{target}（模式：{self.read_mode}）")

        if self.read_mode == "hybrid":
            ok, title, subtitle_text = await self.tool.fetch_subtitle(target)
            if not ok:
                yield event.plain_result(title)
                event.stop_event()
                return
            user_text = (event.message_str or "").strip()
            prompt = (
                f"请阅读下面这个 B 站视频的字幕内容，并根据你的身份自然回复用户。\n"
                f"视频标题：《{title}》\n"
                f"字幕内容：\n{subtitle_text}"
            )
            if user_text:
                prompt += f"\n\n用户的消息：{user_text}"
            event.message_str = prompt
            event.is_at_or_wake_command = True
            return

        result = await self.tool.read_video(target)
        yield event.plain_result(result)
        event.stop_event()

    async def terminate(self):
        pass
