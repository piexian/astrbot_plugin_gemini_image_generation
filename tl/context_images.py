"""当前消息图片元数据的内存索引。"""

import re
import time
from collections import OrderedDict
from typing import Any
from uuid import uuid4

_MESSAGE_ID_RE = re.compile(r"[A-Za-z0-9_.-]{1,128}")


class ContextImageStore:
    """按会话保存近期图片消息元数据。"""

    def __init__(self, per_session: int = 20, max_sessions: int = 256):
        self.per_session = max(1, int(per_session))
        self.max_sessions = max(1, int(max_sessions))
        self._sessions: OrderedDict[str, list[dict[str, Any]]] = OrderedDict()

    @staticmethod
    def _copy_record(record: dict[str, Any]) -> dict[str, Any]:
        copied = dict(record)
        copied["images"] = [dict(image) for image in record["images"]]
        return copied

    def record_event(self, event: Any) -> None:
        """记录当前消息顶层图片的元数据。"""
        from astrbot.api.message_components import Image

        umo = getattr(event, "unified_msg_origin", None)
        if not umo:
            return

        message_obj = getattr(event, "message_obj", None)
        try:
            messages = event.get_messages()
        except Exception:
            messages = getattr(message_obj, "message", [])

        images = []
        for component in messages or []:
            if not isinstance(component, Image):
                continue
            metadata = {}
            for key in ("url", "file"):
                value = getattr(component, key, None)
                if isinstance(value, str) and value.strip():
                    metadata[key] = value
            if metadata:
                images.append(metadata)
        if not images:
            return

        msg_id = getattr(message_obj, "message_id", None)
        if msg_id is None or msg_id == "":
            try:
                msg_id = event.get_message_id()
            except Exception:
                msg_id = None
        msg_id = "" if msg_id is None else str(msg_id)
        if not _MESSAGE_ID_RE.fullmatch(msg_id):
            msg_id = uuid4().hex[:16]

        bucket = self._sessions.get(umo)
        if bucket and any(record["msg_id"] == msg_id for record in bucket):
            return

        try:
            sender_id = event.get_sender_id()
        except Exception:
            sender_id = None
        sender = getattr(message_obj, "sender", None)
        if sender_id is None or sender_id == "":
            sender_id = getattr(sender, "user_id", "")
        sender_name = getattr(sender, "nickname", "")

        raw_timestamp = getattr(message_obj, "timestamp", None)
        if isinstance(raw_timestamp, (int, float)) and not isinstance(
            raw_timestamp, bool
        ):
            timestamp = raw_timestamp
        else:
            timestamp = time.time()

        raw_text = getattr(event, "message_str", "") or getattr(
            message_obj, "message_str", ""
        )
        text = " ".join(str(raw_text or "").split())[:60]
        record = {
            "msg_id": msg_id,
            "umo": umo,
            "sender_id": "" if sender_id is None else str(sender_id),
            "sender_name": "" if sender_name is None else str(sender_name),
            "timestamp": timestamp,
            "text": text,
            "images": images,
        }

        if bucket is None:
            bucket = []
            self._sessions[umo] = bucket
        bucket.append(record)
        if len(bucket) > self.per_session:
            bucket.pop(0)
        self._sessions.move_to_end(umo)
        while len(self._sessions) > self.max_sessions:
            self._sessions.popitem(last=False)

    def list_recent(
        self, umo: str, query: str = "", limit: int | None = 10
    ) -> list[dict[str, Any]]:
        """按时间倒序返回当前会话的匹配记录。"""
        bucket = self._sessions.get(umo)
        if not bucket:
            return []
        self._sessions.move_to_end(umo)

        if limit is not None:
            if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0:
                limit = min(limit, 50)
            else:
                limit = 10
        query_text = str(query or "").casefold()
        records = []
        for record in reversed(bucket):
            if query_text and not any(
                query_text in str(record.get(key, "")).casefold()
                for key in ("sender_name", "sender_id", "text")
            ):
                continue
            records.append(record)
        records.sort(key=lambda record: record["timestamp"], reverse=True)
        selected = records if limit is None else records[:limit]
        return [self._copy_record(record) for record in selected]

    def get(self, umo: str, msg_id: str) -> dict[str, Any] | None:
        """取得当前会话中指定消息的图片元数据。"""
        bucket = self._sessions.get(umo)
        if not bucket:
            return None
        for record in bucket:
            if record["msg_id"] == msg_id and record.get("umo") == umo:
                self._sessions.move_to_end(umo)
                return self._copy_record(record)
        return None

    def latest(self, umo: str) -> dict[str, Any] | None:
        """取得当前会话最新一条图片元数据。"""
        records = self.list_recent(umo, limit=1)
        if not records or records[0].get("umo") != umo:
            return None
        return records[0]

    def is_foreign(self, umo: str, msg_id: str) -> bool:
        """判断消息 ID 是否已出现在其他会话中。"""
        return any(
            session_umo != umo and any(record["msg_id"] == msg_id for record in bucket)
            for session_umo, bucket in self._sessions.items()
        )
