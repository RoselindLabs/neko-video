"""Visual reads and single-media delivery. SDK-independent orchestration."""

import asyncio
import base64
import hashlib
import logging
from pathlib import Path

import httpx

from .assets import MediaAssets
from .media import MediaError, resolve_media, preview_result, download_image, validate_original
from .storage import read_json
from .transport import media_headers
from .video_spool import VideoSpool
from .delivery_store import DeliveryStore
from .dtk import resolve_dtk, target


logger = logging.getLogger(__name__)


class MediaService:
    def __init__(self, settings, context, *, assets=None):
        self.settings, self.context = settings, context
        self.assets = assets if assets is not None else MediaAssets()
        self.slots = asyncio.Semaphore(2)
        self.tasks = set()
        self.closed = False
        self.spool = (
            VideoSpool(Path(context.paths.data_dir)) if getattr(context, "paths", None) else None
        )
        self.housekeeper = None
        self.delivery_store = None
        self.db_lock = asyncio.Lock()

    async def delivery(self, method, *args, admission_asset=None):
        async with self.db_lock:

            def operation():
                if self.delivery_store is None:
                    self.delivery_store = DeliveryStore(
                        Path(self.context.paths.data_dir) / "delivery"
                    )
                return getattr(self.delivery_store, method)(*args)

            try:
                return await _finish_on_cancel(asyncio.to_thread(operation))
            except asyncio.CancelledError:
                if admission_asset is not None:
                    # SQLite may have committed even though the caller was cancelled.
                    admission_asset.state = "unknown"
                raise

    async def start(self):
        if self.spool is not None:
            await self.spool.clean()
            self.housekeeper = asyncio.create_task(self._housekeeping())

    async def _housekeeping(self):
        while True:
            await asyncio.sleep(300)
            try:
                await self.spool.clean()
            except OSError:
                pass  # Retain files rather than guessing paths or resending.

    def enabled(self):
        cfg = self.settings
        return not self.closed and cfg.plugin.enabled and cfg.media.enabled

    async def close(self):
        self.closed = True
        if self.housekeeper is not None:
            self.housekeeper.cancel()
            await asyncio.gather(self.housekeeper, return_exceptions=True)
            self.housekeeper = None
        tasks = [task for task in self.tasks if task is not asyncio.current_task()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.assets.clear()

    def token(self):
        token = self.settings.media.fallback_token.strip()
        if token:
            return token
        path = Path(self.context.paths.data_dir) / "douyin-media-secrets.json"
        saved = read_json(path, limit=4096)
        if not isinstance(saved.get("fallback_token", ""), str):
            raise MediaError("媒体凭据格式错误")
        return saved.get("fallback_token", "").strip()

    async def read(self, link, start=0, scope="", *, platform="qq"):
        if not self.enabled():
            return {"success": False, "content": "媒体读取未启用", "content_items": []}
        if isinstance(start, bool) or not isinstance(start, int) or not 0 <= start < 64:
            return {"success": False, "content": "图片起点应为0到63的整数", "content_items": []}
        task = asyncio.current_task()
        self.tasks.add(task)
        try:
            provider = getattr(self.settings.media, "provider", "legacy")
            source = target(link)[0] if provider == "dtk" else "douyin"
            if source == "douyin" and not self.settings.parse.enable_douyin:
                raise MediaError("抖音媒体读取未启用")
            if provider == "dtk":
                saved = read_json(
                    Path(self.context.paths.data_dir) / "dtk-api-secrets.json", limit=4096
                )
                token = saved.get("api_key", "")
            elif provider == "legacy":
                token = self.token()
            else:
                raise MediaError("媒体解析来源配置无效")
            deadline = asyncio.get_running_loop().time() + 43
            async with asyncio.timeout(45):
                async with self.slots:
                    async with httpx.AsyncClient(
                        timeout=12, follow_redirects=False, trust_env=False
                    ) as api:
                        if provider == "dtk":
                            result = await resolve_dtk(
                                api, link, token, self.settings.media.dtk_endpoint
                            )
                        else:
                            result = await resolve_media(api, link, token)
                    if start and start >= len(result["images"]):
                        raise MediaError("图片起点超过范围")
                    async with httpx.AsyncClient(
                        timeout=10,
                        follow_redirects=False,
                        trust_env=False,
                        headers=media_headers(source),
                    ) as media:
                        register = (
                            (
                                lambda kind, urls, digest: self.assets.add(
                                    scope, kind, urls, digest, source=source
                                )
                            )
                            if scope
                            else None
                        )
                        output = await preview_result(
                            result,
                            start,
                            media,
                            deadline=deadline,
                            register=register,
                            can_send=platform == "qq",
                        )
                        if result.get("source_note"):
                            output["content"] = (
                                result["source_note"] + "\n" + output.get("content", "")
                            )
                        return output
        except MediaError as exc:
            return {"success": False, "content": str(exc), "content_items": []}
        except (MediaError, httpx.HTTPError, OSError, ValueError, TimeoutError):
            return {
                "success": False,
                "content": "媒体解析或图片读取失败，未取得可用画面。",
                "content_items": [],
            }
        finally:
            self.tasks.discard(task)

    async def send(self, key, scope):
        if not self.enabled():
            return {"success": False, "content": "媒体发送未启用"}
        if not scope or not isinstance(key, str) or len(key) != 32:
            return {"success": False, "content": "缺少当前聊天或媒体编号"}
        try:
            asset = self.assets.peek(scope, key)
            if asset.source == "douyin" and not self.settings.parse.enable_douyin:
                raise MediaError("抖音来源已禁用，本次未发送")
            asset = self.assets.claim(scope, key)
        except ValueError as exc:
            return {"success": False, "content": str(exc)}
        task = asyncio.current_task()
        self.tasks.add(task)
        local_video = None
        handed_off = False
        settled = False
        try:
            async with asyncio.timeout(180 if asset.kind == "video" else 55), self.slots:
                try:
                    raw = None
                    download_error = "原媒体无法读取。"
                    async with httpx.AsyncClient(
                        timeout=10,
                        follow_redirects=False,
                        trust_env=False,
                        headers=media_headers(asset.source),
                    ) as client:
                        for url in asset.urls[:3]:
                            try:
                                if asset.kind == "video":
                                    if self.spool is None:
                                        raise MediaError("视频缓存未就绪")
                                    local_video = await self.spool.download(
                                        client, url, self.settings.media.video_max_mib * 1024 * 1024
                                    )
                                    break
                                candidate = await download_image(client, url)
                                await asyncio.to_thread(validate_original, candidate, asset.kind)
                                if (
                                    asset.digest
                                    and hashlib.sha256(candidate).hexdigest() != asset.digest
                                ):
                                    raise MediaError("原图已变化")
                                raw = candidate
                                break
                            except MediaError as exc:
                                download_error = str(exc)
                            except (httpx.HTTPError, OSError):
                                continue
                    if raw is None and local_video is None:
                        raise MediaError(download_error)
                    # Finish reading the file before cancellation can unlink it.
                    digest = (
                        await _finish_on_cancel(asyncio.to_thread(file_digest, local_video))
                        if local_video is not None
                        else hashlib.sha256(raw).hexdigest()
                    )
                    # Analysis and sending share a content identity, not an opaque QQ hash.
                    if asset.digest and digest != asset.digest:
                        raise MediaError("视频内容与已分析来源哈希不符，不以新内容替代。")
                    asset.digest = digest
                    if not self.enabled() or (
                        asset.source == "douyin" and not self.settings.parse.enable_douyin
                    ):
                        raise MediaError("媒体来源已撤权。")
                    identity = hashlib.sha256(
                        ("send-v1\0" + scope + "\0" + asset.kind + "\0" + digest).encode()
                    ).hexdigest()
                    try:
                        admitted = await self.delivery(
                            "admit", identity, identity, admission_asset=asset
                        )
                    except Exception as exc:
                        raise MediaError("本地发送账本准入失败，请管理员核查容量及状态。") from exc
                    # A new or existing unresolved row blocks this handle before any RPC.
                    asset.state = "unknown"
                    if not admitted:
                        raise MediaError(
                            "同一聊天与内容已有未决投递；换编号、等待或重载均不会解除，禁止自动重发。"
                        )
                    if not self.enabled() or (
                        asset.source == "douyin" and not self.settings.parse.enable_douyin
                    ):
                        raise MediaError("准入后媒体来源已撤权；保留发送账本记录，禁止自动重发。")
                    if asset.kind == "image":
                        encoded = base64.b64encode(raw).decode("ascii")
                        handed_off = True
                        sent = await self.context.send.image(
                            encoded,
                            scope,
                            set_reply=False,
                            sync_to_maisaka_history=True,
                            maisaka_source_kind="neko_video_original",
                        )
                    else:
                        # Validated private file, readable by the same-host QQ
                        # client. Tiny RPC; never make QQ fetch an external URL.
                        file_uri = local_video.as_uri()
                        handed_off = True
                        sent = await self.context.call_capability(
                            "send.custom",
                            message_type="video",
                            content={"file": file_uri},
                            stream_id=scope,
                            processed_plain_text="[视频]",
                            storage_message=False,
                            sync_to_maisaka_history=False,
                            maisaka_source_kind="neko_video_video",
                        )
                    if sent is True or isinstance(sent, dict) and sent.get("success") is True:
                        asset.state = "sent"
                        await self.delivery("confirmed", identity)
                        settled = True
                finally:
                    if local_video is not None and not handed_off:
                        try:
                            await _finish_on_cancel(self.spool.discard_unsent(local_video))
                        except OSError:
                            logger.warning("未提交的视频缓存清理失败，等待定期清理。")
        except Exception as exc:
            if not handed_off:
                if isinstance(exc, MediaError):
                    reason = str(exc)
                elif isinstance(exc, TimeoutError):
                    reason = "排队或发送准备超时。"
                else:
                    reason = "媒体准备失败，请核查来源或本地缓存。"
                if asset.state == "unknown" and not isinstance(exc, MediaError):
                    reason += "发送账本尚需核查，禁止自动重发。"
                return {
                    "success": False,
                    "status": "unavailable",
                    "content": "本次未发送；" + reason,
                }
        finally:
            if asset.state == "busy":
                asset.state = "ready"
            self.tasks.discard(task)

        if asset.state != "sent":
            return {
                "success": False,
                "status": "delivery_unconfirmed",
                "content": "已尝试投递但未确认；禁止重试、重开、换编号或等待后重发，请管理员核查。",
            }
        content = "平台已确认发送请求；未核实收件人显示。"
        if not settled:
            content += "\n本地发送账本未确认结清；禁止自动重发，请管理员核查。"
        return {"success": True, "status": "sent", "content": content}


async def _finish_on_cancel(operation):
    """Propagate cancellation after started local disk work has finished."""
    job = asyncio.create_task(operation)
    try:
        return await asyncio.shield(job)
    except asyncio.CancelledError:
        finished = asyncio.gather(job, return_exceptions=True)
        while not finished.done():
            try:
                await asyncio.shield(finished)
            except asyncio.CancelledError:
                pass
        raise


def file_digest(path):
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()
