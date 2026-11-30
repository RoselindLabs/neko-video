import asyncio
import copy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from maibot_sdk.components import collect_components
from maibot_sdk.context import PluginContext

from neko_video.config import Config
from neko_video.plugin import NekoVideoPlugin
from .tool_context import host_context


class AdapterTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)

        class Plugin(NekoVideoPlugin):
            config = Config()
            ctx = SimpleNamespace(
                paths=SimpleNamespace(data_dir=self.directory.name),
                logger=SimpleNamespace(info=lambda *a: None),
                send=SimpleNamespace(
                    image=AsyncMock(return_value=True), text=AsyncMock(return_value=True)
                ),
            )

        self.plugin = Plugin()
        await self.plugin.on_load()
        self.addAsyncCleanup(self.plugin.on_unload)

    async def test_new_install_defaults_disabled_and_admin_commands_fail_closed(self):
        self.assertFalse(self.plugin.enabled())
        self.assertFalse((await self.plugin.read(link="https://v.douyin.com/test/"))["success"])
        self.plugin.config.plugin.enabled = True
        self.assertFalse(self.plugin.admin("123", {}))
        self.assertFalse((await self.plugin.login(stream_id="chat", user_id="123"))[0])
        self.plugin.ctx.send.image.assert_not_awaited()

    async def test_components_and_description_budget(self):
        components = collect_components(self.plugin)
        tools = [x for x in components if x["type"] == "TOOL"]
        self.assertEqual(len(tools), 4)
        self.assertTrue(all(x["name"].startswith("neko_video_") for x in tools))
        descriptions = [x["metadata"].get("description", "") for x in tools]
        self.assertTrue(all(len(x) <= 45 for x in descriptions))
        self.assertLessEqual(sum(map(len, descriptions)), 190)
        by_name = {x["name"]: x["metadata"] for x in tools}
        self.assertEqual(
            set(by_name),
            {"neko_video_info", "neko_video_open", "neko_video_analyze", "neko_video_send"},
        )
        self.assertIn("不分析画面", by_name["neko_video_info"]["description"])
        self.assertIn("抖音", by_name["neko_video_open"]["description"])
        self.assertIn("QQ视频附件", by_name["neko_video_open"]["description"])
        self.assertIn("图文", by_name["neko_video_open"]["description"])
        for name in ("open", "analyze", "send"):
            self.assertEqual(
                by_name["neko_video_" + name]["trusted_context"], "neko.tools.context.v1"
            )
        self.assertNotIn("trusted_context", by_name["neko_video_info"])
        # Parameter metadata is also model-visible; a short tool label cannot replace it.
        read_params = by_name["neko_video_analyze"]["parameters"]
        if isinstance(read_params, dict):
            props = read_params["properties"]
        else:
            props = {p["name"]: p for p in read_params}
        chat_params = by_name["neko_video_open"]["parameters"]
        chat_props = (
            chat_params["properties"]
            if isinstance(chat_params, dict)
            else {p["name"]: p for p in chat_params}
        )
        self.assertIn("当前聊天", chat_props["source_message_id"]["description"])
        self.assertIn("不接受URL/路径", props["media_id"]["description"])
        self.assertIn("motion_id", props["media_id"]["description"])
        self.assertIn("再analyze", by_name["neko_video_open"]["description"])
        self.assertIn("原link", chat_props["image_start"]["description"])
        self.assertEqual(chat_props["image_start"]["default"], 0)
        self.assertEqual(props["offset"]["default"], 0)
        self.assertEqual(set(props), {"media_id", "offset"})
        sender = next(x for x in tools if x["name"] == "neko_video_send")
        scope = sender if "platforms" in sender else sender["metadata"]
        self.assertEqual(scope["platforms"], ["qq"])
        manifest = json.loads(
            (Path(__file__).parents[1] / "_manifest.json").read_text(encoding="utf-8")
        )
        self.assertEqual(manifest["id"], "neko.video")

    async def test_host_style_package_discovery_entrypoint(self):
        import importlib.util
        import sys
        import types

        root = Path(__file__).parents[1]
        package = types.ModuleType("neko_video_discovery_test")
        package.__path__ = [str(root)]
        sys.modules[package.__name__] = package
        spec = importlib.util.spec_from_file_location(
            package.__name__ + ".plugin", root / "plugin.py"
        )
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        try:
            spec.loader.exec_module(module)
            discovered = module.create_plugin()
            self.assertEqual(
                len([item for item in collect_components(discovered) if item["type"] == "TOOL"]), 4
            )
        finally:
            for name in list(sys.modules):
                if name.startswith(package.__name__):
                    del sys.modules[name]

    async def test_hook_copies_input_and_skips_duplicate(self):
        self.plugin.config.plugin.enabled = True
        self.plugin.official.summary = AsyncMock(
            return_value={"platform": "douyin", "title": "test", "summary": "fixture"}
        )
        message = {
            "session_id": "chat",
            "message_id": "42",
            "processed_plain_text": "https://v.douyin.com/test/",
            "message_info": {},
            "raw_message": [],
        }
        original = copy.deepcopy(message)
        result = await self.plugin.inject(message=message)
        self.assertEqual(message, original)
        self.assertEqual(result, {"action": "continue"})
        self.assertIn("fixture", self.plugin.references.records[("chat", "42")][1])

    async def test_hook_timeout_preserves_input(self):
        self.plugin.config.plugin.enabled = True
        self.plugin.official.summary = AsyncMock(side_effect=TimeoutError)
        message = {"processed_plain_text": "url", "raw_message": []}
        self.assertEqual(await self.plugin.inject(message=message), {"action": "continue"})
        self.assertEqual(message["raw_message"], [])

    async def test_analysis_is_explicit_disabled_by_default_and_never_uses_preview(self):
        self.plugin.config.plugin.enabled = True
        self.assertFalse(self.plugin.config.analysis.enabled)
        self.plugin.media.read = AsyncMock()
        result = await self.plugin.read(analyze_video=True, media_id="a" * 32, stream_id="chat")
        self.assertFalse(result["success"])
        self.plugin.media.read.assert_not_awaited()
        for options in [
            {"analyze_video": "true"},
            {"analyze_video": True, "link": "https://example.com"},
            {"media_id": "a" * 32},
            {"include_audio": True},
            {"analyze_video": True, "include_audio": "true"},
        ]:
            self.assertFalse((await self.plugin.read(**options))["success"])

    async def test_vlm_adapter_routes_one_bounded_call_without_changing_model(self):
        rpc = AsyncMock(return_value={"success": True, "response": "synthetic"})
        self.plugin.ctx = PluginContext("neko.video", rpc_call=rpc)
        self.plugin.config.analysis.model_timeout_seconds = 42
        prompt = [{"role": "user", "content": "synthetic prompt"}]
        result = await self.plugin._visual_generate(prompt)
        self.assertEqual(result["response"], "synthetic")
        rpc.assert_awaited_once()
        method, plugin_id, payload = rpc.await_args.args
        self.assertEqual(
            (method, plugin_id, payload["capability"]), ("cap.call", "neko.video", "llm.generate")
        )
        args = payload["args"]
        self.assertEqual(args["prompt"], prompt)
        self.assertEqual(args["task_name"], "vlm")
        self.assertEqual(args["max_tokens"], 2500)
        self.assertEqual(args["rpc_timeout_ms"], 42000)
        self.assertFalse(args.get("model") or args.get("model_name"))

    async def test_asr_adapter_uses_existing_host_voice_route_without_credentials(self):
        self.assertTrue(self.plugin.config.asr.enabled)
        self.plugin.ctx.llm = SimpleNamespace(
            transcribe_audio=AsyncMock(return_value={"success": True, "text": "fixture"})
        )
        result = await self.plugin._transcribe_audio("synthetic-base64")
        self.assertEqual(result["text"], "fixture")
        self.plugin.ctx.llm.transcribe_audio.assert_awaited_once_with(
            audio_base64="synthetic-base64", task_name="voice", rpc_timeout_ms=35000
        )

    async def test_config_update_cancels_media_and_replaces_services(self):
        self.plugin.config.plugin.enabled = True
        old = self.plugin.media
        old.slots = asyncio.Semaphore(0)
        task = asyncio.create_task(
            self.plugin.read(link="https://v.douyin.com/test/", _host_context=host_context("chat"))
        )
        await asyncio.sleep(0)
        self.assertIn(task, old.tasks)
        await self.plugin.on_config_update("self", {}, "test")
        self.assertTrue(task.cancelled())
        self.assertTrue(old.closed)
        self.assertIsNot(self.plugin.media, old)
        self.assertFalse(self.plugin.media.assets.items)

    async def test_command_sender_is_not_guessed_from_recent_messages(self):
        self.plugin.config.permission.admin_users = ["123"]
        self.assertTrue(self.plugin.admin("qq:123", {}))
        self.assertFalse(
            self.plugin.admin("", {"message": {"message_info": {"user_info": {"user_id": "456"}}}})
        )
        self.assertFalse(self.plugin.admin("", {}))

    async def test_unified_info_auto_identifies_platform_and_keeps_auto_injection_separate(self):
        self.plugin.config.plugin.enabled = True
        official = self.plugin.official
        bare_id = "1234567890123456789"
        message = {"session_id": "chat", "message_id": "42", "processed_plain_text": bare_id}
        with (
            patch.object(official, "_bilibili", return_value={"platform": "bilibili"}) as bili,
            patch.object(official, "_douyin", return_value={"platform": "douyin"}) as douyin,
            patch.object(
                official.client, "stream", side_effect=AssertionError("unexpected GET")
            ) as stream,
        ):
            await self.plugin.inject(message=message)
            self.assertFalse(self.plugin.references.records)
            douyin.assert_not_awaited()

            self.assertTrue((await self.plugin.info("BV1234567890"))["success"])
            bili.assert_awaited_once_with("bvid", "BV1234567890")
            self.assertTrue((await self.plugin.info(bare_id))["success"])
            douyin.assert_awaited_once_with(bare_id)

            link = "https://www.douyin.com/video/7123456789012345678"
            await self.plugin.inject(
                message={**message, "processed_plain_text": f"对比 BV1234567890 {link}"}
            )
            self.assertIn("抖音视频信息", self.plugin.references.records[("chat", "42")][1])
            douyin.assert_awaited_with("7123456789012345678")

            ambiguous = f"{link} https://b23.tv/fixture"
            await self.plugin.inject(
                message={**message, "message_id": "43", "processed_plain_text": ambiguous}
            )
            self.assertNotIn(("chat", "43"), self.plugin.references.records)
            result = await self.plugin.info(ambiguous)
            self.assertFalse(result["success"])
            self.assertIn("多个视频链接或编号", result["content"])
            stream.assert_not_called()

    async def test_open_source_choices_are_exclusive_and_never_start_analysis(self):
        self.plugin.read = AsyncMock(return_value={"success": True})
        self.plugin.chat_video = AsyncMock(return_value={"success": True})
        self.plugin.analyzer.read = AsyncMock()
        for fields in (
            {},
            {"link": "x", "source_message_id": "1"},
            {"source_message_id": "1", "image_start": 1},
            {"link": "x", "include_audio": True},
        ):
            self.assertFalse(
                (await self.plugin.open(**fields, _host_context=host_context("a")))["success"]
            )
        self.plugin.read.assert_not_called()
        self.plugin.chat_video.assert_not_called()
        await self.plugin.open(
            link="https://v.douyin.com/test", image_start=4, _host_context=host_context("a")
        )
        self.plugin.read.assert_awaited_once_with(
            link="https://v.douyin.com/test", image_start=4, _host_context=host_context("a")
        )
        await self.plugin.open(source_message_id="123", _host_context=host_context("a"))
        self.plugin.chat_video.assert_awaited_once_with("123", _host_context=host_context("a"))
        self.plugin.analyzer.read.assert_not_called()

    async def test_analyze_defaults_audio_from_admin_policy_without_model_parameter(self):
        self.plugin.config.plugin.enabled = True
        self.assertEqual(self.plugin.config.analysis.frames, 12)
        self.plugin.config.analysis.frames = 24
        self.plugin.analyzer.read = AsyncMock(return_value={"success": True})
        await self.plugin.analyze(
            "a" * 32, session_id="other", stream_id="other", _host_context=host_context("scope")
        )
        self.plugin.analyzer.read.assert_awaited_once_with("a" * 32, "scope", 0, True)
        self.plugin.config.asr.enabled = False
        await self.plugin.analyze("a" * 32, offset=6000, _host_context=host_context("scope"))
        self.plugin.analyzer.read.assert_awaited_with("a" * 32, "scope", 6000, False)
        self.assertFalse((await self.plugin.analyze("a" * 32, include_audio=False))["success"])
