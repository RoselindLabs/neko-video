"""Official video metadata/summary orchestration, independent of the SDK."""

import asyncio
import re
import secrets
from urllib.parse import urljoin, urlsplit

from bilibili_api.video import Video

from .bilibili_text import fetch_subtitle, read_failure
from .cache import TTLCache
from .media import ALLOWED_SHARE_HOSTS, MediaError, media_url, share_target
from .parsers import basic_douyin, chapter_douyin, generation_douyin, stream_douyin
from .transport import request_bytes, request_json, ProviderError, UA, IOS_UA

BILI_HOSTS = {
    "b23.tv",
    "www.b23.tv",
    "bili2233.cn",
    "www.bili2233.cn",
    "bilibili.com",
    "www.bilibili.com",
    "m.bilibili.com",
}
SHARE_LINK = re.compile(r'https?://[^\s<>"“”]+')
BILI_TEXT_ID = re.compile(r"\b(BV[0-9A-Za-z]{10}|av[0-9]{6,16})\b", re.I)
BILI_VIDEO_PATH = re.compile(r"/video/(BV[0-9A-Za-z]{10}|av[0-9]{1,16})(?:/|$)", re.I)
REDIRECT_STATUSES = {301, 302, 303, 307, 308}
AMBIGUOUS_SHARE = "检测到多个视频链接或编号，请只提供要查询的一个。"


def _bilibili_id(value):
    if value[:2].upper() == "BV":
        return "bvid", "BV" + value[2:]
    return "aid", int(value[2:])


def _official_link(url):
    if not media_url(url):
        return None
    parsed = urlsplit(url)
    if parsed.hostname in BILI_HOSTS:
        match = BILI_VIDEO_PATH.search(parsed.path)
        return "bilibili", _bilibili_id(match[1]) if match else None
    if parsed.hostname in ALLOWED_SHARE_HOSTS:
        vid, _ = share_target(url)
        return "douyin", ("douyin", vid) if vid else None
    return None


class OfficialVideoService:
    def __init__(self, settings, credentials, client):
        self.settings, self.credentials, self.client = settings, credentials, client
        self.cache = TTLCache()
        self.slots = asyncio.Semaphore(2)

    async def resolve(self, text, expected=None):
        if not isinstance(text, str) or len(text) > 10000:
            return None
        # Pick an identifiable link before considering any ID in its caption.
        # Repeated links to the same known video only count once.
        links = {}
        for raw in SHARE_LINK.findall(text):
            url = raw.rstrip("，。！!）)；;、")
            if target := _official_link(url):
                platform, identity = target
                links.setdefault(identity or (platform, url), (platform, identity, url))
        if len(links) > 1:
            raise MediaError(AMBIGUOUS_SHARE)
        if links:
            platform, identity, url = next(iter(links.values()))
            if expected is not None and expected != platform:
                return None
            return identity or await self._resolve_share(url, platform)

        # A standalone Douyin numeric ID belongs to explicit requests only.
        if expected == "douyin":
            value = text.strip()
            return ("douyin", value) if re.fullmatch(r"\d{19}", value) else None
        ids = {_bilibili_id(value) for value in BILI_TEXT_ID.findall(SHARE_LINK.sub(" ", text))}
        if len(ids) > 1:
            raise MediaError(AMBIGUOUS_SHARE)
        return next(iter(ids), None)

    async def _resolve_share(self, url, platform):
        for _ in range(4):
            async with self.client.stream(
                "GET", url, follow_redirects=False, headers={"Cookie": ""}
            ) as response:
                redirects = response.status_code in REDIRECT_STATUSES
                location = response.headers.get("location", "")
                response_url = str(response.url)
            url = urljoin(url, location) if redirects else response_url
            target = _official_link(url)
            if target is None or target[0] != platform:
                break
            if target[1] is not None:
                return target[1]
            if platform == "douyin":
                match = re.search(r"(?:^|&)modal_id=(\d{19})(?:&|$)", urlsplit(url).query)
                if match:
                    return "douyin", match[1]
            if not redirects:
                break
        return None

    async def summary(self, text, expected=None):
        async with self.slots:
            target = await self.resolve(text, expected)
            if target is None:
                return None
            kind, vid = target
            if kind == "douyin" and not self.settings.enable_douyin:
                return None
            key = f"{kind}:{vid}"
            cached = self.cache.get(key)
            if cached is not None:
                return cached
            result = await (
                self._douyin(str(vid)) if kind == "douyin" else self._bilibili(kind, vid)
            )
            if result:
                ttl = self.settings.cache_ttl_seconds
                if result.get("platform") == "bilibili" and not (
                    result.get("summary") or result.get("subtitle_excerpt")
                ):
                    # Metadata-only is not proof that the video has no summary.
                    # Brief backoff avoids request storms without hiding recovery for 30min.
                    ttl = min(ttl, 30)
                self.cache.put(key, result, ttl)
            return result

    async def _bilibili(self, kind, vid):
        video = Video(bvid=vid) if kind == "bvid" else Video(aid=vid)
        info = await video.get_info()
        result = {
            "platform": "bilibili",
            "title": str(info.get("title") or "")[:2000],
            "author": str((info.get("owner") or {}).get("name") or "未知")[:120],
            "duration": info.get("duration", 0),
            "description": str(info.get("desc") or "")[:200],
            "url": "https://www.bilibili.com/video/" + str(info.get("bvid") or vid),
            "summary": "",
            "subtitle_excerpt": "",
            "content_source": "metadata_only",
            "summary_status": "disabled",
            "read_notices": [],
            "part_note": "文字资料仅默认首P（P1），忽略?p；基本信息可能属于整条投稿，不代表指定P或完整合集。",
        }
        if not self.settings.enable_ai_summary:
            return result
        try:
            credential = await asyncio.wait_for(self.credentials.bilibili(), timeout=2)
        except Exception as error:
            result["summary_status"], notice = read_failure(error, "B站登录状态读取")
            result["read_notices"].append(notice)
            return result
        if credential is None:
            result["summary_status"] = "not_logged_in"
            return result
        authenticated = Video(bvid=info.get("bvid"), credential=credential)
        try:
            data = await asyncio.wait_for(
                authenticated.get_ai_conclusion(cid=info.get("cid")), timeout=2.5
            )
            if not isinstance(data, dict):
                raise ValueError("invalid summary payload")
            data = data.get("data") if isinstance(data.get("data"), dict) else data
            model_result = data.get("model_result") or {}
            if not isinstance(model_result, dict):
                raise ValueError("invalid summary payload")
            text = model_result.get("summary")
            if isinstance(text, str) and len(text.strip()) >= 30:
                result.update(
                    summary=text.strip()[:6000],
                    summary_status="available",
                    content_source="platform_ai",
                    coverage="平台AI摘要，可能存在概括误差",
                )
                return result
            result["summary_status"] = "not_provided"
        except Exception as error:
            state, notice = read_failure(error, "B站AI摘要读取")
            result["summary_status"] = state
            result["read_notices"].append(notice)
            # Do not use another endpoint to bypass login/risk/rate-limit rejection.
            if state != "temporary":
                return result
        if int(info.get("videos", 1)) > 1:
            result["read_notices"].append("多P视频暂不回退字幕，避免把首P当作整条视频")
            return result
        try:
            data = await asyncio.wait_for(
                authenticated.get_subtitle(cid=info.get("cid")), timeout=2
            )
            entries = data.get("subtitles") if isinstance(data, dict) else None
            if not isinstance(entries, list):
                raise ValueError("invalid subtitle list")
            entries = [
                row
                for row in entries[:64]
                if isinstance(row, dict) and isinstance(row.get("subtitle_url"), str)
            ]
            entries.sort(key=lambda row: not str(row.get("lan", "")).startswith(("zh", "ai-zh")))
            if not entries:
                result["read_notices"].append("平台未提供可用字幕，当前只有视频基本资料")
                return result
            excerpt = await fetch_subtitle(entries[0]["subtitle_url"])
            if not excerpt:
                result["read_notices"].append("字幕有效正文不足，当前只有视频基本资料")
                return result
            result.update(
                subtitle_excerpt=excerpt,
                content_source="subtitle",
                coverage="字幕文本抽样，含近似时间范围；不是AI总结",
            )
        except Exception as error:
            _, notice = read_failure(error, "B站字幕读取")
            result["read_notices"].append(notice)
        return result

    async def _douyin(self, vid):
        cookie = await self.credentials.douyin_cookie()
        headers = {"User-Agent": IOS_UA, "Referer": "https://www.douyin.com/", "Cookie": cookie}
        info = None
        # No implicit cross-host redirect can forward the caller's cookie.
        for url in [
            f"https://www.iesdouyin.com/share/video/{vid}",
            f"https://m.douyin.com/share/video/{vid}",
        ]:
            try:
                raw, _ = await request_bytes(
                    self.client, "GET", url, headers=headers, limit=4 * 1024 * 1024
                )
                info = basic_douyin(raw.decode("utf-8", errors="replace"))
                if info:
                    break
            except ProviderError:
                continue
        if info is None:
            return None
        info.update(
            platform="douyin",
            url=f"https://www.douyin.com/video/{vid}",
            summary="",
            chapters=[],
            highlights=[],
            summary_status="disabled",
        )
        if not self.settings.enable_ai_summary:
            return info
        info["summary_status"] = "not_obtained"
        official_headers = {
            "User-Agent": UA,
            "Cookie": cookie,
            "Referer": "https://so-landing.douyin.com/search_ai_mobile/pc",
        }
        if cookie:
            try:
                data, _ = await request_json(
                    self.client,
                    "GET",
                    "https://so-landing.douyin.com/douyin/select/v1/ai/generation/get/",
                    params={"key": vid, "aid": 6383},
                    headers=official_headers,
                )
                info.update(generation_douyin(data))
                if data.get("status_code") != 0:
                    info["summary_status"] = "error"
                elif data.get("business_data") == []:
                    info["summary_status"] = "not_provided"
            except Exception:
                info["summary_status"] = "error"

        async def chapters():
            raw, _ = await request_bytes(
                self.client,
                "GET",
                f"https://www.douyin.com/jingxuan?modal_id={vid}",
                headers=official_headers,
                limit=4 * 1024 * 1024,
            )
            return chapter_douyin(raw.decode("utf-8", errors="replace"))

        async def streamed():
            params = {
                "count": "5",
                "cursor": "0",
                "token": "search",
                "ai_page_type": "ai_chat",
                "search_channel": "aweme_ai_chat",
                "enable_ai_tab_new_framework": "1",
                "need_integration_card": "1",
                "ai_chat_message_use_lynx": "1",
                "version_code": "32.1.0",
                "enter_method": "offline_summary_card",
                "enter_from": "general_search",
                "search_type": "ai_chat_search",
                "aid": "6383",
                "device_id": str(7000000000000000000 + secrets.randbelow(10**18)),
                "keyword": "总结当前视频内容：" + info["title"][:500],
                "ai_search_enter_from_group_id": vid,
                "aweme_id": vid,
            }
            raw, _ = await request_bytes(
                self.client,
                "GET",
                "https://so-landing.douyin.com/douyin/select/v1/ai/stream/",
                params=params,
                headers={**official_headers, "Accept": "text/event-stream"},
                timeout=25,
            )
            return stream_douyin(raw)

        jobs = [asyncio.create_task(chapters())]
        if cookie and not info["summary"]:
            jobs.append(asyncio.create_task(streamed()))
        try:
            results = await asyncio.gather(*jobs, return_exceptions=True)
            if isinstance(results[0], dict):
                info.update(results[0])
            if len(results) > 1 and isinstance(results[1], str):
                info["summary"] = results[1]
            elif len(results) > 1 and isinstance(results[1], Exception):
                info["summary_status"] = "error"
            if info["summary"]:
                info["summary_status"] = "available"
        finally:
            for job in jobs:
                if not job.done():
                    job.cancel()
            await asyncio.gather(*jobs, return_exceptions=True)
        return info
