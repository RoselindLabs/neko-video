"""Chat-scoped, expiring media handles; never cache image/video bodies."""

import time
import uuid
from dataclasses import dataclass

from .media import MediaError


@dataclass
class Asset:
    scope: str
    kind: str
    urls: tuple[str, ...]
    digest: str
    expires: float
    state: str = "ready"
    source: str = "douyin"


class MediaAssets:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.items: dict[str, Asset] = {}

    def clear(self):
        self.items.clear()

    def add(self, scope, kind, urls, digest="", *, source="douyin"):
        now = self.clock()
        for key, asset in list(self.items.items()):
            if asset.expires <= now:
                self.items.pop(key)
        owned = [key for key, asset in self.items.items() if asset.scope == scope]
        if len(owned) >= 24:
            self.items.pop(owned[0])
        while len(self.items) >= 128:
            self.items.pop(next(iter(self.items)))
        key = uuid.uuid4().hex
        self.items[key] = Asset(scope, kind, tuple(urls[:8]), digest, now + 600, source=source)
        return key

    def claim(self, scope, key):
        asset = self.peek(scope, key)
        if asset.state != "ready":
            raise ValueError("此媒体正在发送、已发送或发送未确认。请勿补发。")
        asset.state = "busy"
        return asset

    def peek(self, scope, key):
        """Analysis may inspect a handle without claiming/resetting delivery state."""
        asset = self.items.get(key)
        if asset is None or asset.scope != scope or asset.expires <= self.clock():
            raise MediaError(
                "媒体编号已失效或不属于本聊天。本次未提交。若没有未确认的任务，可重新打开取得编号。"
            )
        return asset
