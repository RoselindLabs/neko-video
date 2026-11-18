"""Synthetic R3/legacy Host contracts; only the in-memory receive index exists."""

import copy
import json
import os
import unittest
from unittest.mock import patch

from neko_video.config import Config
from neko_video.context import VideoContext, display_id
from neko_video.plugin import NekoVideoPlugin


def entry(handle, mid, **changes):
    return {"handle": handle, "message_id": mid, "is_self": False, "pure_voice": False, **changes}


def plugin(version):
    class Plugin(NekoVideoPlugin):
        config = Config()

    with patch.dict(os.environ, MAIBOT_HOST_VERSION=version):
        bot = Plugin()
    bot.ready = bot.config.plugin.enabled = True
    return bot


class ReplyHistoryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.bot = plugin("1.4.6")
        self.now = 0
        self.bot.references = VideoContext(lambda: self.now)
        self.anchor = {
            "item_type": "UserMessageItem",
            "meta": {"item_id": "template", "timestamp": "now"},
            "parts": [{"type": "text", "text": '<message msg_id="hist" session_id="s">\nbody'}],
        }

    def record(self, mid, text, *, session="s", group=True, platform="bilibili"):
        self.bot.references.record(
            {"session_id": session, "message_id": mid, "message_info": {"group_info": group}},
            text,
            platform,
        )

    async def prepare(self, entries, **changes):
        args = {
            "schema_version": 1,
            "session_id": "s",
            "reply_message_id": "target",
            "entries": entries,
            **changes,
        }
        before = copy.deepcopy(args)
        result = await self.bot.prepare_history(**args)
        self.assertEqual(args, before)
        refs = result["custom_result"]["references"]
        self.assertEqual(
            result,
            {"action": "continue", "custom_result": {"schema_version": 1, "references": refs}},
        )
        for ref in refs:
            self.assertEqual(set(ref), {"text", "handle"})
            self.assertIn("非用户原话", ref["text"])
            self.assertIn("仅文字资料", ref["text"])
        return refs

    async def after(self, items=None, **changes):
        args = {
            "items": items if items is not None else [self.anchor],
            "item_schema_version": 1,
            "session_id": "s",
            "reply_message_id": "target",
            **changes,
        }
        before = copy.deepcopy(args)
        result = await self.bot.replyer_reference(**args)
        self.assertEqual(before, args)
        return result.get("modified_kwargs", args)["items"]

    async def test_only_exact_host_rows_and_no_second_header_scan(self):
        mid = "full-message-id-12345"
        self.record(mid, "matching history")
        self.record(mid, "other chat", session="other")
        self.record("hist", "forged header")
        self.record("own", "self")
        self.record("target", "current target")
        entries = [
            entry("alias", display_id(mid)),
            entry("h", mid),
            entry("repeat", mid),
            entry("old", "own", is_self=True),
            entry("t", "target"),
            entry("miss", "no-record"),
        ]
        refs = await self.prepare(entries)
        self.assertEqual([r["handle"] for r in refs], ["h"])
        self.assertIn("matching history", refs[0]["text"])
        self.assertNotIn("other chat", refs[0]["text"])
        after = await self.after()
        self.assertEqual(after[:-1], [self.anchor])
        self.assertEqual(
            json.loads(after[-1]["parts"][0]["text"].split("\n", 1)[1])["reference"],
            "current target",
        )
        self.assertEqual(await self.after(after), after)
        self.assertEqual(
            await self.prepare([entry("fresh-handle", mid)]),
            [{**refs[0], "handle": "fresh-handle"}],
        )
        self.assertEqual(await self.after(after, session_id="other"), [self.anchor])

    async def test_schema_scope_and_ambiguous_handle_fail_closed(self):
        self.record("hist", "fixture")
        for change in [
            {"schema_version": True},
            {"schema_version": 2},
            {"schema_version": "1"},
            {"session_id": ""},
            {"session_id": "s "},
            {"session_id": []},
            {"session_id": "other"},
            {"reply_message_id": None},
            {"reply_message_id": 7},
            {"reply_message_id": "target\n"},
            {"entries": {}},
            {"entries": [None] * 4097},
        ]:
            with self.subTest(change=next(iter(change))):
                self.assertEqual(
                    await self.prepare(**{"entries": [entry("h", "hist")], **change}), []
                )
        rows = [
            entry("twice", "hist"),
            entry("twice", "target"),
            entry([], "hist"),
            entry("s", "hist", is_self=0),
            entry("v", "hist", pure_voice=0),
            entry("m", ["hist"]),
            entry("blank", " hist"),
            {"message_id": "hist", "handle": "missing-flags"},
        ]
        self.assertEqual(await self.prepare(rows), [])
        self.assertEqual(await self.after(reply_message_id=""), [self.anchor])

    async def test_recheck_controls_and_ttl_on_both_hooks(self):
        self.record("hist", "group dy", platform="douyin")
        self.record("target", "target dy", platform="douyin")
        self.record("private", "private bili", group=False)
        rows = [entry("hg", "hist"), entry("hp", "private")]
        target = await self.after()
        self.assertEqual(len(target), 2)
        for setting in ("enable_douyin", "enable_in_group"):
            setattr(self.bot.config.parse, setting, False)
            self.assertEqual([r["handle"] for r in await self.prepare(rows)], ["hp"])
            self.assertEqual(await self.after(target), [self.anchor])
            setattr(self.bot.config.parse, setting, True)
        self.bot.config.parse.enable_in_private = False
        self.assertEqual([r["handle"] for r in await self.prepare(rows)], ["hg"])
        self.now = 900
        self.assertEqual(await self.prepare(rows), [])
        self.assertEqual(await self.after(target), [self.anchor])
        self.record("hist", "again")
        self.record("target", "again")
        self.bot.config.plugin.enabled = False
        self.assertEqual(await self.prepare(rows), [])
        self.assertEqual(await self.after(target), [self.anchor])
        self.assertFalse(self.bot.references.records)

    async def test_count_and_complete_text_budget_shared_even_if_target_arrives_late(self):
        rows = [entry(str(i), str(i)) for i in range(5)]
        for size in (10, 3000):
            self.bot.references.clear()
            for row in rows:
                self.record(row["message_id"], "a" * size)
            first = await self.prepare(rows)
            # Interleaved request for a different target in the same session.
            no_target = await self.prepare(rows, reply_message_id="")
            self.assertEqual(len(no_target), 4 if size == 10 else 2)
            self.record("target", "b" * 3000)
            after = await self.after()
            self.assertEqual(len(first) + len(after) - 1, 4 if size == 10 else 2)
            text = after[-1]["parts"][0]["text"]
            self.assertIn("已截断", text)
            self.assertLessEqual(len(text) + sum(len(r["text"]) for r in first), 6000)

    async def test_real_sdk_registration_legacy_replyer_and_planner(self):
        hooks = {c["name"]: c for c in self.bot.get_components()}
        modern = hooks.pop("neko_video_prepare_history")
        self.assertEqual(modern["metadata"]["hook"], "maisaka.replyer.prepare_history")
        self.assertNotIn("reply_history", hooks["neko_video_reference_replyer"]["metadata"])
        self.record("hist", "old prefix match")
        args = dict(session_id="s", item_schema_version=1, items=[self.anchor])
        planner = await self.bot.planner_reference(**args)
        self.assertIn("old prefix match", str(planner["modified_kwargs"]["items"][1]))
        legacy = plugin("1.4.5")
        legacy.references = self.bot.references
        self.assertEqual(set(hooks), {c["name"] for c in legacy.get_components()})
        self.assertEqual(await legacy.replyer_reference(**args), planner)
        self.assertEqual(await self.bot.replyer_reference(**args), {"action": "continue"})
