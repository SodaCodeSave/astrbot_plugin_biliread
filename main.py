import re
import json
import time
import random
import hashlib
import urllib.parse
import aiohttp
from typing import Optional, Dict, Any, List, Tuple

from astrbot.api.event import filter, AstrMessageEvent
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
    "1.2.2",
)
class BiliRead(Star):
    def __init__(self, context: Context, config: AstrBotConfig):
        super().__init__(context)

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
