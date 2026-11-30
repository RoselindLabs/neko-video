import asyncio
import base64
import hashlib
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from neko_video.assets import MediaAssets
from neko_video.config import Config
from neko_video.delivery_store import DeliveryStore
from neko_video.media import validate_original, MediaError, preview_result, rich_result
from neko_video.media_service import MediaService
from tests.test_media import image_bytes, fixture


VIDEO_SAMPLE = b"\0\0\0\x18ftypisom\0\0\0\0synthetic"


async def video_chunks(*args):
    yield VIDEO_SAMPLE


class Handles(unittest.TestCase):
    def test_scope_expiry_and_claim_states(self):
        now = [0]
        assets = MediaAssets(clock=lambda: now[0])
        key = assets.add("chat", "image", ["https://image.example/a"], "digest")
        with self.assertRaises(ValueError):
            assets.claim("other", key)
        asset = assets.claim("chat", key)
        for state in ["busy", "unknown", "sent"]:
            asset.state = state
            with self.assertRaises(ValueError):
                assets.claim("chat", key)
        asset.state = "ready"
        now[0] = 600
        with self.assertRaises(ValueError):
            assets.claim("chat", key)

    def test_bounded_metadata_cache(self):
        assets = MediaAssets()
        first = assets.add("chat", "image", ["url"])
        for _ in range(24):
            assets.add("chat", "image", ["url"])
        self.assertNotIn(first, assets.items)
        self.assertEqual(len(assets.items), 24)
        for i in range(200):
            assets.add(str(i), "video", ["url"] * 20)
        self.assertEqual(len(assets.items), 128)
        self.assertTrue(all(len(x.urls) <= 8 for x in assets.items.values()))

    def test_container_validation_is_not_full_decode(self):
        validate_original(image_bytes(), "image")
        validate_original(b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00", "video")
        for value in [
            b"<html>bad</html>",
            b"\x00\x00\x00\x18ftypavif\x00\x00\x00\x00",
            b"x" * (8 * 1024 * 1024 + 1),
        ]:
            with self.assertRaises(MediaError):
                validate_original(value, "video")


class Delivery(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        config = Config()
        config.plugin.enabled = True
        context = SimpleNamespace(
            paths=SimpleNamespace(data_dir=directory.name),
            send=SimpleNamespace(image=AsyncMock(return_value=True)),
            call_capability=AsyncMock(return_value=True),
        )
        self.service = MediaService(config, context)
        self.addAsyncCleanup(self.service.close)
        self.raw = image_bytes()
        self.key = self.service.assets.add(
            "chat", "image", ["https://image.example/a"], hashlib.sha256(self.raw).hexdigest()
        )

    def video_handle(self, *, service=None, digest=""):
        service = self.service if service is None else service
        return service.assets.add("chat", "video", ["https://video.example/video.mp4"], digest)

    async def test_original_sent_once_without_reencoding(self):
        with patch("neko_video.media_service.download_image", AsyncMock(return_value=self.raw)):
            result = await self.service.send(self.key, "chat")
        self.assertTrue(result["success"])
        sent = self.service.context.send.image.call_args.args
        self.assertEqual(base64.b64decode(sent[0]), self.raw)
        self.assertFalse((await self.service.send(self.key, "chat"))["success"])
        self.service.context.send.image.assert_awaited_once()

    async def test_scope_and_disabled_reject_before_download(self):
        with patch("neko_video.media_service.download_image", AsyncMock()) as fetch:
            self.assertFalse((await self.service.send(self.key, "other"))["success"])
            self.assertFalse((await self.service.send(self.key, ""))["success"])
            self.service.settings.plugin.enabled = False
            self.assertFalse((await self.service.send(self.key, "chat"))["success"])
            fetch.assert_not_awaited()

    async def test_changed_source_never_sends_preview(self):
        with patch(
            "neko_video.media_service.download_image", AsyncMock(return_value=image_bytes((20, 20)))
        ):
            result = await self.service.send(self.key, "chat")
        self.assertFalse(result["success"])
        self.assertEqual(result["status"], "unavailable")
        self.assertIn("本次未发送", result["content"])
        self.service.context.send.image.assert_not_awaited()
        self.assertEqual(self.service.assets.items[self.key].state, "ready")

    async def test_unknown_delivery_is_not_retried(self):
        self.service.context.send.image.return_value = {"success": False}
        with patch(
            "neko_video.media_service.download_image", AsyncMock(return_value=self.raw)
        ) as fetch:
            self.assertEqual(
                (await self.service.send(self.key, "chat"))["status"], "delivery_unconfirmed"
            )
            self.assertFalse((await self.service.send(self.key, "chat"))["success"])
            fetch.assert_awaited_once()

    async def test_cancel_after_send_starts_is_unknown(self):
        self.service.context.send.image.side_effect = asyncio.CancelledError
        with patch("neko_video.media_service.download_image", AsyncMock(return_value=self.raw)):
            with self.assertRaises(asyncio.CancelledError):
                await self.service.send(self.key, "chat")
        self.assertEqual(self.service.assets.items[self.key].state, "unknown")
        self.assertFalse(self.service.tasks)

    async def test_video_over_8mib_uses_tiny_local_file_rpc_without_remote_fetch_or_history(self):
        key = self.service.assets.add("chat", "video", ["https://video.example/video.mp4"])
        raw = b"\x00\x00\x00\x18ftypisom\x00\x00\x00\x00" + b"0" * (9 * 1024 * 1024 - 16)

        async def chunks(*args):
            for i in range(0, len(raw), 256 * 1024):
                yield raw[i : i + 256 * 1024]

        with patch("neko_video.video_spool.download_chunks", chunks):
            self.assertTrue((await self.service.send(key, "chat"))["success"])
        call = self.service.context.call_capability.call_args
        self.assertEqual(call.args[0], "send.custom")
        content = call.kwargs["content"]
        self.assertEqual(set(content), {"file"})
        self.assertTrue(content["file"].startswith("file:///"))
        file = next(self.service.spool.directory.glob("*.mp4"))
        self.assertEqual(file.read_bytes(), raw)
        self.assertNotIn("data", call.kwargs)
        self.assertIs(call.kwargs["storage_message"], False)
        self.assertIs(call.kwargs["sync_to_maisaka_history"], False)
        self.assertLess(len(json.dumps(call.kwargs).encode()), 4096)

    async def test_false_video_mapping_not_truthy_ack(self):
        key = self.video_handle()
        self.service.context.call_capability.return_value = {"success": False}
        with patch("neko_video.video_spool.download_chunks", video_chunks):
            result = await self.service.send(key, "chat")
            self.assertEqual(result["status"], "delivery_unconfirmed")
            self.assertEqual(self.service.assets.items[key].state, "unknown")
            self.assertFalse((await self.service.send(key, "chat"))["success"])
            (original,) = self.service.spool.directory.glob("*.mp4")

            await self.service.close()
            reopened = MediaService(self.service.settings, self.service.context)
            self.addAsyncCleanup(reopened.close)
            result = await reopened.send(self.video_handle(service=reopened), "chat")

        self.assertEqual(result["status"], "unavailable")
        self.assertIn("本次未发送", result["content"])
        self.assertIn("已有一次发送结果未确认", result["content"])
        self.service.context.call_capability.assert_awaited_once()
        self.assertEqual(list(reopened.spool.directory.iterdir()), [original])
        self.assertEqual(original.read_bytes(), VIDEO_SAMPLE)

    async def test_video_hash_mismatch_discards_finalized_file(self):
        key = self.video_handle(digest=hashlib.sha256(b"different analyzed bytes").hexdigest())
        with patch("neko_video.video_spool.download_chunks", video_chunks):
            result = await self.service.send(key, "chat")
        self.assertEqual(result["status"], "unavailable")
        self.assertIn("与已分析的版本不同", result["content"])
        self.assertIn("本次未发送", result["content"])
        self.assertFalse(list(self.service.spool.directory.iterdir()))
        self.assertEqual(self.service.assets.items[key].state, "ready")
        self.assertIsNone(self.service.delivery_store)
        self.service.context.call_capability.assert_not_awaited()

    async def test_revocation_after_admission_discards_video_and_keeps_row(self):
        key = self.video_handle()
        delivery = self.service.delivery

        async def admit_then_revoke(method, *args, **kwargs):
            admitted = await delivery(method, *args, **kwargs)
            self.service.settings.parse.enable_douyin = False
            return admitted

        with (
            patch("neko_video.video_spool.download_chunks", video_chunks),
            patch.object(self.service, "delivery", side_effect=admit_then_revoke),
        ):
            result = await self.service.send(key, "chat")
        self.assertEqual(result["status"], "unavailable")
        self.assertIn("本次未发送", result["content"])
        self.assertIn("授权已变更", result["content"])
        self.assertFalse(list(self.service.spool.directory.iterdir()))
        self.assertEqual(self.service.assets.items[key].state, "unknown")

        self.service.settings.parse.enable_douyin = True
        with patch("neko_video.video_spool.download_chunks", video_chunks):
            blocked = await self.service.send(self.video_handle(), "chat")
        self.assertIn("已有一次发送结果未确认", blocked["content"])
        self.service.context.call_capability.assert_not_awaited()
        self.assertFalse(list(self.service.spool.directory.iterdir()))

    async def test_admission_error_is_not_sent_and_releases_video(self):
        key = self.video_handle()
        with (
            patch("neko_video.video_spool.download_chunks", video_chunks),
            patch.object(
                DeliveryStore,
                "admit",
                side_effect=MediaError("视频分析尝试记录已满，未提交模型请求"),
            ),
        ):
            result = await self.service.send(key, "chat")
        self.assertEqual(result["status"], "unavailable")
        self.assertIn("本次未发送", result["content"])
        self.assertIn("无法保存发送记录", result["content"])
        self.assertNotIn("模型", result["content"])
        self.assertEqual(self.service.assets.items[key].state, "ready")
        self.assertFalse(list(self.service.spool.directory.iterdir()))
        self.service.context.call_capability.assert_not_awaited()

    async def test_queue_timeout_does_not_download_or_send(self):
        key = self.video_handle()
        self.service.slots = asyncio.Semaphore(0)
        deadline = asyncio.timeout(0)
        with patch("neko_video.media_service.asyncio.timeout", return_value=deadline):
            result = await self.service.send(key, "chat")
        self.assertEqual(result["status"], "unavailable")
        self.assertIn("本次未发送", result["content"])
        self.assertIn("超时", result["content"])
        self.assertEqual(self.service.assets.items[key].state, "ready")
        self.assertFalse(self.service.spool.directory.exists())
        self.service.context.call_capability.assert_not_awaited()

    async def test_timeout_waiting_for_admission_discards_finalized_file(self):
        key = self.video_handle()
        deadline = asyncio.timeout(None)
        delivery = self.service.delivery

        async def time_out_at_admission(*args, **kwargs):
            self.assertEqual(len(list(self.service.spool.directory.glob("*.mp4"))), 1)
            deadline.reschedule(asyncio.get_running_loop().time())
            return await delivery(*args, **kwargs)

        async with self.service.db_lock:
            with (
                patch("neko_video.media_service.asyncio.timeout", return_value=deadline),
                patch("neko_video.video_spool.download_chunks", video_chunks),
                patch.object(self.service, "delivery", side_effect=time_out_at_admission),
            ):
                result = await self.service.send(key, "chat")
        self.assertEqual(result["status"], "unavailable")
        self.assertIn("本次未发送", result["content"])
        self.assertIn("超时", result["content"])
        self.assertEqual(self.service.assets.items[key].state, "ready")
        self.assertFalse(list(self.service.spool.directory.iterdir()))
        self.assertIsNone(self.service.delivery_store)
        self.service.context.call_capability.assert_not_awaited()

    async def test_cancel_immediately_after_rename_discards_finalized_file(self):
        key = self.video_handle()
        renamed = False
        replace = Path.replace

        def cancel_at_rename(path, target):
            nonlocal renamed
            result = replace(path, target)
            renamed = True
            asyncio.get_running_loop().call_soon(asyncio.current_task().cancel)
            return result

        class YieldAfterRename(asyncio.Lock):
            async def acquire(self):
                if renamed:
                    # Simulate waiting behind another spool operation after finalization.
                    await asyncio.sleep(0)
                return await super().acquire()

        self.service.spool.lock = YieldAfterRename()
        with (
            patch("neko_video.video_spool.download_chunks", video_chunks),
            patch.object(Path, "replace", cancel_at_rename),
        ):
            task = asyncio.create_task(self.service.send(key, "chat"))
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(renamed)
        self.assertFalse(list(self.service.spool.directory.iterdir()))
        self.assertFalse(self.service.spool.active)
        self.assertEqual(self.service.assets.items[key].state, "ready")
        self.service.context.call_capability.assert_not_awaited()

    async def test_cancel_after_video_handoff_keeps_file(self):
        key = self.video_handle()
        entered = asyncio.Event()

        async def wait_for_ack(*args, **kwargs):
            entered.set()
            await asyncio.Future()

        self.service.context.call_capability.side_effect = wait_for_ack
        with patch("neko_video.video_spool.download_chunks", video_chunks):
            task = asyncio.create_task(self.service.send(key, "chat"))
            try:
                await asyncio.wait_for(entered.wait(), 5)
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        self.assertEqual(self.service.assets.items[key].state, "unknown")
        (original,) = self.service.spool.directory.iterdir()
        self.assertEqual(original.read_bytes(), VIDEO_SAMPLE)
        self.assertFalse(self.service.tasks)

    async def test_positive_ack_survives_failed_settlement_and_keeps_durable_block(self):
        key = self.video_handle()
        with (
            patch("neko_video.video_spool.download_chunks", video_chunks),
            patch.object(DeliveryStore, "confirmed", side_effect=OSError("synthetic DB error")),
        ):
            sent = await self.service.send(key, "chat")
        self.assertTrue(sent["success"])
        self.assertEqual(sent["status"], "sent")
        self.assertIn("平台已确认发送请求", sent["content"])
        self.assertIn("发送记录更新未确认", sent["content"])
        self.assertNotIn("synthetic DB error", sent["content"])
        self.assertEqual(self.service.assets.items[key].state, "sent")
        self.assertFalse((await self.service.send(key, "chat"))["success"])
        (original,) = self.service.spool.directory.glob("*.mp4")

        await self.service.close()
        reopened = MediaService(self.service.settings, self.service.context)
        self.addAsyncCleanup(reopened.close)
        with patch("neko_video.video_spool.download_chunks", video_chunks):
            blocked = await reopened.send(self.video_handle(service=reopened), "chat")
        self.assertIn("已有一次发送结果未确认", blocked["content"])
        self.service.context.call_capability.assert_awaited_once()
        self.assertEqual(list(reopened.spool.directory.iterdir()), [original])

    async def test_positive_ack_survives_timeout_waiting_to_settle(self):
        key = self.video_handle()
        deadline = asyncio.timeout(None)
        delivery = self.service.delivery

        async def time_out_at_settlement(method, *args, **kwargs):
            if method == "confirmed":
                deadline.reschedule(asyncio.get_running_loop().time())
                await asyncio.Future()
            return await delivery(method, *args, **kwargs)

        with (
            patch("neko_video.media_service.asyncio.timeout", return_value=deadline),
            patch("neko_video.video_spool.download_chunks", video_chunks),
            patch.object(self.service, "delivery", side_effect=time_out_at_settlement),
        ):
            result = await self.service.send(key, "chat")
        self.assertTrue(result["success"])
        self.assertEqual(result["status"], "sent")
        self.assertIn("发送记录更新未确认", result["content"])
        self.assertEqual(self.service.assets.items[key].state, "sent")

    async def test_preview_registers_hash_and_motion_handles(self):
        result = rich_result(fixture())
        result["images"][0]["video_urls"] = ["https://video.example/live"]

        async def fetch(*a, **kw):
            return self.raw

        def register(kind, urls, digest):
            return self.service.assets.add("chat", kind, urls, digest)

        preview = await preview_result(result, 0, None, fetch=fetch, register=register)
        meta = preview["content_items"][0]["metadata"]
        self.assertEqual(
            self.service.assets.items[meta["media_id"]].digest, hashlib.sha256(self.raw).hexdigest()
        )
        self.assertEqual(self.service.assets.items[meta["motion_id"]].kind, "video")
