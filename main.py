import asyncio
import base64
import copy
import io
import json
import mimetypes
import os
import re
import shutil
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

from PIL import Image as PILImage

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.message_components import (
    At,
    File,
    Forward,
    Image,
    Node,
    Nodes,
    Plain,
    Reply,
)
from astrbot.api.platform import AstrBotMessage, Group, MessageMember, MessageType
from astrbot.api.provider import LLMResponse, ProviderRequest
from astrbot.api.star import Context, Star, StarTools, register
from astrbot.core.agent.message import TextPart
from astrbot.core.platform.message_session import MessageSession
from astrbot.core.utils.astrbot_path import (
    get_astrbot_temp_path,
    get_astrbot_workspaces_path,
)
from astrbot.core.utils.media_utils import file_uri_to_path, is_file_uri

from .official_contacts import OfficialContactStore

PLUGIN_VERSION = "2.1.0"
SYNTHETIC_EVENT_EXTRA = "gossip_sharer_synthetic_event"
DELEGATED_TASK_EXTRA = "gossip_sharer_delegated_target_task"
ATTACHMENT_REGISTRY_EXTRA = "gossip_sharer_attachment_registry"
FORWARD_REGISTRY_EXTRA = "gossip_sharer_forward_registry"
CAPTURED_FORWARD_SOURCES_EXTRA = "gossip_sharer_captured_forward_sources"
PENDING_WAKE_ATTACHMENTS_EXTRA = "gossip_sharer_pending_wake_attachments"
WAKE_ATTACHMENTS_SENT_EXTRA = "gossip_sharer_wake_attachments_sent"
WAKE_ATTACHMENTS_SENDING_EXTRA = "gossip_sharer_wake_attachments_sending"
WAKE_ATTACHMENTS_ATTEMPTED_EXTRA = "gossip_sharer_wake_attachments_attempted"
TASK_RESULT_EXTRA = "gossip_sharer_task_result"
TASK_RESULT_SENDING_EXTRA = "gossip_sharer_task_result_sending"

FORWARD_CAPTURE_TTL_SECONDS = 180
FORWARD_CAPTURE_MAX_MESSAGES = 30

# 跨会话唤醒幂等窗口：同一 requester+target+task 在该秒数内重复调用视为重复投递并拦截。
# 实测上游 LLM 会在一次 tool-loop 内相隔约 12-14s 重复调用，30s 留足余量。
WAKE_DEDUP_WINDOW_SECONDS = 30

# 适配器分组：OneBot 与 QQ 官方机器人各自只在本组平台内唤醒，互不跨投。
ONEBOT_ADAPTERS = {"aiocqhttp"}
OFFICIAL_ADAPTERS = {"qq_official", "qq_official_webhook"}

# QQ 官方跨会话消息走主动推送，唤醒工具最多等这么久确认目标回复是否发出。
OFFICIAL_DELIVERY_TIMEOUT_SECONDS = 60


@register(
    "astrbot_plugin_gossip_sharer", "gabriel", "全能消息转发与告状工具", PLUGIN_VERSION
)
class GossipSharer(Star):
    def __init__(self, context: Context, config: dict):
        super().__init__(context)

        self.config = config or {}
        self.default_platform = str(self.config.get("default_platform", "")).strip()
        self.sister_qq = str(self.config.get("sister_qq", "")).strip()
        self.sister_title = str(self.config.get("sister_title", "")).strip() or "姐姐"
        self.enable_arbitrary_friend_targets = bool(
            self.config.get("enable_arbitrary_friend_targets", False)
        )
        self.enable_target_session_tasks = bool(
            self.config.get("enable_target_session_tasks", True)
        )
        self.enable_wake_images = self._normalize_bool(
            self.config.get("enable_wake_images", True)
        )
        self.enable_wake_files = self._normalize_bool(
            self.config.get("enable_wake_files", True)
        )
        self.enable_wake_forwards = self._normalize_bool(
            self.config.get("enable_wake_forwards", True)
        )
        self.allow_remote_attachment_urls = self._normalize_bool(
            self.config.get("allow_remote_attachment_urls", True)
        )
        self.max_wake_images = self._config_int("max_wake_images", 4, minimum=0)
        self.max_wake_files = self._config_int("max_wake_files", 3, minimum=0)
        self.max_wake_forwards = self._config_int(
            "max_wake_forwards", 10, minimum=0, maximum=50
        )
        self.max_forward_nodes = self._config_int(
            "max_forward_nodes", 50, minimum=1, maximum=200
        )
        self.max_wake_image_mb = self._config_int("max_wake_image_mb", 15, minimum=1)
        self.max_wake_file_mb = self._config_int("max_wake_file_mb", 50, minimum=1)
        self.max_wake_total_mb = self._config_int("max_wake_total_mb", 100, minimum=1)
        self.max_source_message_chars = self._config_int(
            "max_source_message_chars", 4000, minimum=0
        )
        self.attachment_allowed_roots = self._normalize_string_list(
            self.config.get("attachment_allowed_roots", []),
            split_whitespace=False,
        )
        self.group_whitelist = []
        self._load_group_whitelist()
        self.official_sister_openid = str(
            self.config.get("official_sister_openid", "")
        ).strip()
        self.official_group_whitelist = self._normalize_string_list(
            self.config.get("official_group_whitelist", [])
        )
        self.guarantee_threshold = int(self.config.get("guarantee_threshold", 10))
        self.guarantee_injection_method = str(
            self.config.get("guarantee_injection_method", "extra_user_content")
        ).strip()
        if self.guarantee_injection_method not in {
            "extra_user_content",
            "user_message_before",
            "user_message_after",
        }:
            logger.warning(
                "未知的主动社交提醒注入位置 "
                f"{self.guarantee_injection_method}，已回退到 extra_user_content"
            )
            self.guarantee_injection_method = "extra_user_content"
        self.no_share_counts: dict[str, int] = {}
        self._captured_forward_sources: dict[str, dict] = {}
        # 跨会话唤醒幂等状态：处理中签名与已成功提交签名分开管理。
        self._wake_signature_lock = asyncio.Lock()
        self._inflight_wake_signatures: set[str] = set()
        self._recent_wake_signatures: dict[str, float] = {}
        # Persist observed QQ contacts independently of AstrBot conversations.
        self._official_sessions: dict[str, dict] = {}
        self._official_group_members: dict[str, dict[str, dict]] = {}
        self._official_contact_store = OfficialContactStore(
            StarTools.get_data_dir("astrbot_plugin_gossip_sharer")
            / "official_contacts.sqlite3"
        )
        self._official_contacts_loaded = False
        self._official_contact_lock = asyncio.Lock()
        self._official_history_synced: set[str] = set()

        if not self.sister_qq:
            logger.warning(
                "转发告状工具未配置 sister_qq，默认私聊目标与保底提示将不可用"
            )

        logger.info(
            f"转发告状工具 v{PLUGIN_VERSION} 已加载。{self.sister_title}: {self.sister_qq or '未配置'}，"
            f"默认平台: {self.default_platform or '未配置'}，白名单群数量: {len(self.group_whitelist)}，"
            f"保底阈值/注入位置: {self.guarantee_threshold}/{self.guarantee_injection_method}，"
            f"任意私聊目标: {self.enable_arbitrary_friend_targets}，"
            f"目标会话任务唤醒: {self.enable_target_session_tasks}，"
            f"唤醒图片/文件/合并记录: "
            f"{self.enable_wake_images}/{self.enable_wake_files}/{self.enable_wake_forwards}"
        )

    async def initialize(self) -> None:
        """Restore the plugin-owned QQ Official contact directory."""
        await self._load_official_contacts()

    async def terminate(self):
        self._captured_forward_sources.clear()

    def _soft_whitelist_config_path(self) -> str:
        return os.path.abspath(
            os.path.join(
                os.path.dirname(__file__),
                "..",
                "..",
                "config",
                "astrbot_plugin_soft_whitelist_config.json",
            )
        )

    def _config_group_whitelist(self) -> list[str]:
        return [
            str(x).strip()
            for x in self.config.get("group_whitelist", [])
            if str(x).strip()
        ]

    def _load_soft_whitelist_groups(self) -> list[str]:
        path = self._soft_whitelist_config_path()
        if not os.path.exists(path):
            logger.warning(f"软白名单配置不存在，跳过读取: {path}")
            return []

        try:
            with open(path, encoding="utf-8-sig") as f:
                data = json.load(f)
        except Exception as e:
            logger.warning(f"加载软白名单配置失败: {e}")
            return []

        if not isinstance(data, dict):
            logger.warning("软白名单配置格式不是对象，跳过读取")
            return []

        groups = [
            str(x).strip() for x in data.get("group_whitelist", []) if str(x).strip()
        ]
        logger.info(f"已读取软白名单群配置 {len(groups)} 个")
        return groups

    def _load_group_whitelist(self):
        configured_groups = self._config_group_whitelist()
        if not configured_groups:
            # An empty plugin setting disables group restrictions, including
            # inherited soft-whitelist restrictions for cross-session actions.
            self.group_whitelist = []
            return
        groups = self._load_soft_whitelist_groups() + configured_groups
        self.group_whitelist = list(dict.fromkeys(groups))

    def _event_key(self, event: AstrMessageEvent | None) -> str:
        if event is None:
            return "未知会话"
        return str(
            getattr(event, "unified_msg_origin", None)
            or getattr(event, "session", "未知会话")
        )

    def _unwrap_message_event(self, event_or_context) -> AstrMessageEvent | None:
        if event_or_context is None:
            return None

        candidates = [event_or_context]
        seen = set()
        while candidates:
            candidate = candidates.pop(0)
            if candidate is None:
                continue
            marker = id(candidate)
            if marker in seen:
                continue
            seen.add(marker)

            if callable(getattr(candidate, "get_platform_name", None)) and callable(
                getattr(candidate, "get_sender_id", None)
            ):
                return candidate

            inner_context = getattr(candidate, "context", None)
            candidates.append(getattr(inner_context, "event", None))
            candidates.append(getattr(candidate, "event", None))

        return None

    def _describe_event_like(self, event_or_context) -> str:
        if event_or_context is None:
            return "None"
        inner_context = getattr(event_or_context, "context", None)
        inner_event = getattr(inner_context, "event", None)
        if inner_event is not None:
            return (
                f"{type(event_or_context).__name__}"
                f"(context={type(inner_context).__name__}, event={type(inner_event).__name__})"
            )
        return type(event_or_context).__name__

    def _get_delegated_task_payload(self, event: AstrMessageEvent | None) -> dict:
        if event is None:
            return {}
        try:
            payload = event.get_extra(DELEGATED_TASK_EXTRA, {})
        except Exception:
            return {}
        return payload if isinstance(payload, dict) else {}

    def _get_effective_requester(
        self, event: AstrMessageEvent | None
    ) -> tuple[str, str]:
        payload = self._get_delegated_task_payload(event)
        requester_id = str(payload.get("requester_id") or "").strip()
        requester_name = str(payload.get("requester_name") or "").strip()
        if not requester_id and event is not None:
            requester_id = str(
                getattr(event, "get_sender_id", lambda: "")() or ""
            ).strip()
        if not requester_name and event is not None:
            requester_name = str(
                getattr(event, "get_sender_name", lambda: "")() or ""
            ).strip()
        if not requester_name:
            requester_name = requester_id
        return requester_id, requester_name

    def _task_return_route(
        self, event: AstrMessageEvent, *, validate: bool = True
    ) -> tuple[str, str, str, str]:
        """Resolve the original reply destination without applying platform defaults.

        Args:
            event: Current event or a delegated task carrying its original route.
            validate: Whether to enforce the cross-session destination policy.

        Returns:
            Original UMO, message type, recipient ID, and platform instance ID.

        Raises:
            ValueError: If the route is invalid or violates destination policy.
        """

        payload = self._get_delegated_task_payload(event)
        session_id = str(
            payload.get("return_session")
            or payload.get("source_session")
            or self._event_key(event)
        ).strip()
        parts = session_id.split(":", 2)
        if len(parts) != 3 or not all(parts):
            raise ValueError("无法识别原始回传会话")
        platform_id, target_type, session_target = parts
        target_type = self._normalize_target_type_name(target_type)
        target_id = str(payload.get("return_target_id") or session_target).strip()
        if not payload.get("return_target_id"):
            if session_id == self._event_key(event) and target_type == "GroupMessage":
                target_id = str(
                    getattr(event, "get_group_id", lambda: "")() or session_target
                )
            elif target_type == "GroupMessage" and self._event_kind(event) == "onebot":
                # Per-member group sessions retain their complete UMO for sending.
                target_id = session_target.rsplit("_", 1)[-1]
        if target_type not in {"GroupMessage", "FriendMessage"}:
            raise ValueError("回传会话必须是 QQ 群聊或私聊")
        platform = self._get_platform_by_id(platform_id)
        if not self._event_kind(event) or self._platform_kind(
            platform
        ) != self._event_kind(event):
            raise ValueError("回传平台与当前会话不属于同一类 QQ 适配器")
        if validate and session_id != self._event_key(event):
            error = self._validate_target(target_type, target_id, platform_id)
            if error:
                raise ValueError(error.removeprefix("发送失败："))
        return session_id, target_type, target_id, platform_id

    def _reset_no_share_count(self, event: AstrMessageEvent | None) -> None:
        self.no_share_counts.pop(self._event_key(event), None)

    def _build_session_id(
        self, target_type: str, target_id: str, target_platform: str = None
    ) -> str | None:
        platform = str(target_platform or self.default_platform).strip()
        if not platform:
            return None
        return f"{platform}:{target_type}:{str(target_id)}"

    @staticmethod
    def _adapter_kind(adapter_name: str) -> str:
        if adapter_name in ONEBOT_ADAPTERS:
            return "onebot"
        if adapter_name in OFFICIAL_ADAPTERS:
            return "official"
        return ""

    def _platform_kind(self, platform) -> str:
        try:
            return self._adapter_kind(platform.meta().name)
        except Exception:
            return ""

    def _event_kind(self, event: AstrMessageEvent | None) -> str:
        try:
            return self._adapter_kind(event.get_platform_name())
        except Exception:
            return ""

    def _target_policy(self, kind: str) -> tuple[list[str], str, str]:
        """Return group whitelist, default private target and its config key."""

        if kind == "official":
            return (
                self.official_group_whitelist,
                self.official_sister_openid,
                "official_sister_openid",
            )
        return self.group_whitelist, self.sister_qq, "sister_qq"

    def _validate_target(
        self, target_type: str, target_id: str, target_platform: str = None
    ) -> str | None:
        self._load_group_whitelist()
        platform_id = str(target_platform or self.default_platform).strip()
        if target_type not in ("FriendMessage", "GroupMessage"):
            return "发送失败：target_type 只允许为 FriendMessage 或 GroupMessage。"
        if not str(target_id).strip():
            return "发送失败：target_id 不能为空。"
        if not platform_id:
            return "发送失败：未配置默认平台 ID，请先配置 default_platform 或传入 target_platform。"
        group_whitelist, sister_id, sister_key = self._target_policy(
            self._platform_kind(self._get_platform_by_id(platform_id))
        )
        if (
            target_type == "GroupMessage"
            and group_whitelist
            and str(target_id) not in group_whitelist
        ):
            return f"发送失败：群 {target_id} 不在白名单里。"
        if target_type == "FriendMessage":
            if not sister_id and not self.enable_arbitrary_friend_targets:
                return f"发送失败：未配置 {sister_key}，无法校验默认私聊目标。"
            if not self.enable_arbitrary_friend_targets and str(target_id) != sister_id:
                return (
                    "发送失败：当前未开启任意私聊目标，"
                    f"仅允许发送给配置的 {sister_key}。"
                )
        return None

    def _build_image_context_notes(
        self,
        image_url: str | None = None,
        image_path: str | None = None,
        image_base64: str | None = None,
    ) -> list[str]:
        if not image_url and not image_path and not image_base64:
            return []
        return [
            "图片已随跨会话消息发送；如需让 Bot 再次识别，请引用目标会话中的图片消息。"
        ]

    def _normalize_bool(self, value) -> bool:
        if isinstance(value, bool):
            return value
        if value is None:
            return False
        if isinstance(value, (int, float)):
            return bool(value)
        text = str(value).strip().lower()
        return text in ("1", "true", "yes", "y", "on", "是", "开启")

    def _config_int(
        self,
        key: str,
        default: int,
        *,
        minimum: int | None = None,
        maximum: int | None = None,
    ) -> int:
        """Read and clamp an integer plugin configuration value.

        Args:
            key: Configuration key to read.
            default: Fallback used when the configured value is invalid.
            minimum: Optional inclusive lower bound.
            maximum: Optional inclusive upper bound.

        Returns:
            The parsed and clamped integer value.
        """

        try:
            value = int(self.config.get(key, default))
        except (TypeError, ValueError):
            value = default
        if minimum is not None:
            value = max(minimum, value)
        if maximum is not None:
            value = min(maximum, value)
        return value

    def _normalize_string_list(
        self, value, *, split_whitespace: bool = True
    ) -> list[str]:
        if value is None:
            return []
        if isinstance(value, (list, tuple, set)):
            items = []
            for item in value:
                items.extend(
                    self._normalize_string_list(item, split_whitespace=split_whitespace)
                )
            return items
        if isinstance(value, str):
            text = value.strip()
            if not text:
                return []
            if text.startswith("[") and text.endswith("]"):
                try:
                    parsed = json.loads(text)
                    return self._normalize_string_list(
                        parsed, split_whitespace=split_whitespace
                    )
                except Exception:
                    pass
            pattern = r"[\s,，;；]+" if split_whitespace else r"[,，;；]+"
            return [part.strip() for part in re.split(pattern, text) if part.strip()]
        text = str(value).strip()
        return [text] if text else []

    def _normalize_at_qqs(self, at_qqs) -> list[str]:
        qqs = []
        seen = set()
        for raw in self._normalize_string_list(at_qqs):
            qq = raw.strip().lstrip("@")
            if qq.lower().startswith("qq="):
                qq = qq[3:].strip()
            if not qq or qq.lower() == "all" or qq == "全体成员":
                continue
            if qq not in seen:
                seen.add(qq)
                qqs.append(qq)
        return qqs

    def _normalize_at_names(self, at_names) -> list[str]:
        return self._normalize_string_list(at_names, split_whitespace=False)

    def _normalize_target_type_name(
        self, target_type: str | None, default: str = "GroupMessage"
    ) -> str:
        text = str(target_type or default).strip()
        mapping = {
            "group": "GroupMessage",
            "groupmessage": "GroupMessage",
            "group_message": "GroupMessage",
            "群": "GroupMessage",
            "群聊": "GroupMessage",
            "qq群": "GroupMessage",
            "friend": "FriendMessage",
            "private": "FriendMessage",
            "friendmessage": "FriendMessage",
            "friend_message": "FriendMessage",
            "private_message": "FriendMessage",
            "私聊": "FriendMessage",
            "好友": "FriendMessage",
        }
        return mapping.get(text.lower(), text)

    def _is_qq_source_event(self, event: AstrMessageEvent | None) -> bool:
        if event is None:
            return False
        try:
            return event.get_platform_name() == "aiocqhttp"
        except Exception:
            return False

    def _event_message_id(self, event: AstrMessageEvent | None) -> str:
        if event is None:
            return ""
        message_obj = getattr(event, "message_obj", None)
        message_id = getattr(message_obj, "message_id", None)
        if message_id is None:
            raw = getattr(message_obj, "raw_message", None)
            if isinstance(raw, dict):
                message_id = raw.get("message_id")
        return str(message_id or "").strip()

    def _normalize_forward_time(self, value, default=None) -> str:
        candidate = value if value not in (None, "") else default
        if candidate in (None, ""):
            return ""
        try:
            timestamp = int(float(candidate))
        except (TypeError, ValueError):
            return ""
        if timestamp > 100_000_000_000:
            timestamp //= 1000
        return str(timestamp) if timestamp > 0 else ""

    def _event_timestamp(self, event: AstrMessageEvent | None) -> str:
        if event is None:
            return ""
        message_obj = getattr(event, "message_obj", None)
        timestamp = getattr(message_obj, "timestamp", None)
        raw = getattr(message_obj, "raw_message", None)
        if timestamp in (None, "") and isinstance(raw, dict):
            timestamp = raw.get("time") or raw.get("timestamp")
        return self._normalize_forward_time(timestamp)

    def _event_raw_segments(self, event: AstrMessageEvent | None) -> list[dict]:
        if event is None:
            return []
        raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
        if not isinstance(raw, dict):
            return []
        segments = raw.get("message")
        if not isinstance(segments, list):
            return []
        return [copy.deepcopy(item) for item in segments if isinstance(item, dict)]

    def _extract_forward_ids_from_segments(self, segments) -> list[str]:
        ids = []
        for segment in segments or []:
            if not isinstance(segment, dict):
                continue
            seg_type = str(segment.get("type") or "").lower()
            data = segment.get("data")
            if not isinstance(data, dict):
                data = {}
            if seg_type in {"forward", "forward_msg"}:
                forward_id = str(data.get("id") or data.get("message_id") or "").strip()
                if forward_id:
                    ids.append(forward_id)
        return list(dict.fromkeys(ids))

    def _extract_forward_components(self, components) -> list[dict]:
        """Find native or inline merged-forward components recursively."""

        found = []
        for component in components or []:
            if isinstance(component, Forward):
                forward_id = str(getattr(component, "id", "") or "").strip()
                if forward_id:
                    found.append({"forward_id": forward_id})
            elif isinstance(component, Nodes):
                found.append({"nodes_component": component})
            elif isinstance(component, Node):
                found.append({"nodes_component": Nodes([component])})
            elif isinstance(component, Reply) and component.chain:
                for item in self._extract_forward_components(component.chain):
                    found.append({**item, "from_reply": True})
        return found

    def _build_capture_entries(self, event: AstrMessageEvent) -> list[dict]:
        """Capture source message IDs before debounce plugins rebuild the event."""

        if not self._is_qq_source_event(event):
            return []
        try:
            if event.get_extra(SYNTHETIC_EVENT_EXTRA, False):
                return []
        except Exception:
            pass

        message_id = self._event_message_id(event)
        sender_id = str(getattr(event, "get_sender_id", lambda: "")() or "").strip()
        sender_name = str(
            getattr(event, "get_sender_name", lambda: "")() or sender_id
        ).strip()
        source_platform = str(
            getattr(event, "get_platform_id", lambda: "")() or ""
        ).strip()
        message_time = self._event_timestamp(event)
        raw_segments = self._event_raw_segments(event)
        components = getattr(event, "get_messages", lambda: [])() or []
        forward_components = self._extract_forward_components(components)
        direct_forward_components = [
            item for item in forward_components if not item.get("from_reply")
        ]
        forward_ids = self._extract_forward_ids_from_segments(raw_segments)
        forward_ids.extend(
            item["forward_id"]
            for item in direct_forward_components
            if item.get("forward_id")
        )
        forward_ids = list(dict.fromkeys(forward_ids))

        now = time.monotonic()
        entries = []
        for forward_id in forward_ids:
            entries.append(
                {
                    "kind": "forward",
                    "forward_id": forward_id,
                    "source_message_id": message_id,
                    "source": "当前消息",
                    "sender_id": sender_id,
                    "sender_name": sender_name,
                    "source_platform": source_platform,
                    "time": message_time,
                    "captured_at": now,
                }
            )

        for item in direct_forward_components:
            nodes_component = item.get("nodes_component")
            if nodes_component is None:
                continue
            entries.append(
                {
                    "kind": "forward",
                    "nodes_component": nodes_component,
                    "source_message_id": message_id,
                    "source": "引用消息" if item.get("from_reply") else "当前消息",
                    "sender_id": sender_id,
                    "sender_name": sender_name,
                    "source_platform": source_platform,
                    "time": message_time,
                    "captured_at": now,
                }
            )

        raw_has_non_forward = any(
            str(segment.get("type") or "").lower()
            not in {"forward", "forward_msg", "reply"}
            for segment in raw_segments
        )
        if message_id or raw_segments:
            if not forward_ids or raw_has_non_forward:
                entries.append(
                    {
                        "kind": "message",
                        "message_id": message_id,
                        "source": "当前消息",
                        "sender_id": sender_id,
                        "sender_name": sender_name,
                        "source_platform": source_platform,
                        "time": message_time,
                        "raw_segments": raw_segments,
                        "raw_has_non_forward": raw_has_non_forward,
                        "contains_forward": bool(
                            forward_ids or direct_forward_components
                        ),
                        "captured_at": now,
                    }
                )

        for component in components:
            if not isinstance(component, Reply):
                continue
            reply_id = str(getattr(component, "id", "") or "").strip()
            reply_chain = list(component.chain or [])
            nested_forwards = self._extract_forward_components(reply_chain)
            for item in nested_forwards:
                forward_id = str(item.get("forward_id") or "").strip()
                if forward_id:
                    entries.append(
                        {
                            "kind": "forward",
                            "forward_id": forward_id,
                            "source_message_id": reply_id,
                            "source": "引用消息",
                            "sender_id": str(
                                getattr(component, "sender_id", "") or sender_id
                            ).strip(),
                            "sender_name": str(
                                getattr(component, "sender_nickname", "")
                                or getattr(component, "sender_id", "")
                                or sender_name
                            ).strip(),
                            "source_platform": source_platform,
                            "time": self._normalize_forward_time(
                                getattr(component, "time", None), message_time
                            ),
                            "captured_at": now,
                        }
                    )
                elif item.get("nodes_component") is not None:
                    entries.append(
                        {
                            "kind": "forward",
                            "nodes_component": item["nodes_component"],
                            "source_message_id": reply_id,
                            "source": "引用消息",
                            "sender_id": str(
                                getattr(component, "sender_id", "") or sender_id
                            ).strip(),
                            "sender_name": str(
                                getattr(component, "sender_nickname", "")
                                or getattr(component, "sender_id", "")
                                or sender_name
                            ).strip(),
                            "source_platform": source_platform,
                            "time": self._normalize_forward_time(
                                getattr(component, "time", None), message_time
                            ),
                            "captured_at": now,
                        }
                    )
            if reply_id and not nested_forwards:
                entries.append(
                    {
                        "kind": "message",
                        "message_id": reply_id,
                        "source": "引用消息",
                        "sender_id": str(
                            getattr(component, "sender_id", "") or sender_id
                        ).strip(),
                        "sender_name": str(
                            getattr(component, "sender_nickname", "")
                            or getattr(component, "sender_id", "")
                            or sender_name
                        ).strip(),
                        "source_platform": source_platform,
                        "time": self._normalize_forward_time(
                            getattr(component, "time", None), message_time
                        ),
                        "component_chain": reply_chain,
                        "captured_at": now,
                    }
                )
        return entries

    def _capture_entry_identity(self, entry: dict) -> tuple:
        kind = str(entry.get("kind") or "")
        if kind == "forward":
            forward_id = str(entry.get("forward_id") or "")
            if forward_id:
                return kind, forward_id, str(entry.get("source_message_id") or "")
            return (
                kind,
                "inline",
                str(entry.get("source_message_id") or ""),
                str(entry.get("source") or ""),
            )
        message_id = str(entry.get("message_id") or "")
        if message_id:
            return kind, message_id
        return kind, json.dumps(
            entry.get("raw_segments") or [], sort_keys=True, default=str
        )

    def _prune_captured_forward_sources(self) -> None:
        now = time.monotonic()
        expired = [
            key
            for key, payload in self._captured_forward_sources.items()
            if now - float(payload.get("updated_at") or 0) > FORWARD_CAPTURE_TTL_SECONDS
        ]
        for key in expired:
            self._captured_forward_sources.pop(key, None)

    def _store_captured_forward_sources(
        self, event: AstrMessageEvent, entries: list[dict]
    ) -> None:
        if not entries:
            return
        self._prune_captured_forward_sources()
        event_key = self._event_key(event)
        payload = self._captured_forward_sources.setdefault(
            event_key, {"updated_at": time.monotonic(), "entries": []}
        )
        identities = {self._capture_entry_identity(item) for item in payload["entries"]}
        for entry in entries:
            identity = self._capture_entry_identity(entry)
            if identity in identities:
                continue
            payload["entries"].append(entry)
            identities.add(identity)
        payload["entries"] = payload["entries"][-FORWARD_CAPTURE_MAX_MESSAGES:]
        payload["updated_at"] = time.monotonic()
        try:
            event.set_extra(CAPTURED_FORWARD_SOURCES_EXTRA, list(payload["entries"]))
        except Exception:
            pass

    def _ensure_forward_registry(
        self, event: AstrMessageEvent | None
    ) -> dict[str, dict]:
        if event is None:
            return {}
        try:
            existing = event.get_extra(FORWARD_REGISTRY_EXTRA, {})
        except Exception:
            existing = {}
        if isinstance(existing, dict) and existing:
            return existing

        self._prune_captured_forward_sources()
        event_key = self._event_key(event)
        cached_payload = self._captured_forward_sources.pop(event_key, {})
        entries = list(cached_payload.get("entries") or [])
        try:
            entries.extend(event.get_extra(CAPTURED_FORWARD_SOURCES_EXTRA, []) or [])
        except Exception:
            pass
        entries.extend(self._build_capture_entries(event))

        deduped = []
        identities = set()
        forward_source_message_ids = {
            str(item.get("source_message_id") or "").strip()
            for item in entries
            if isinstance(item, dict) and item.get("kind") == "forward"
        }
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            if (
                entry.get("kind") == "message"
                and str(entry.get("message_id") or "").strip()
                and str(entry.get("message_id") or "").strip()
                in forward_source_message_ids
                and not entry.get("contains_forward")
            ):
                continue
            identity = self._capture_entry_identity(entry)
            if identity in identities:
                continue
            identities.add(identity)
            deduped.append(entry)

        registry = {}
        counters = {"forward": 0, "message": 0}
        message_position = 0
        current_message_count = sum(
            1
            for entry in deduped
            if entry.get("kind") == "message" and entry.get("source") == "当前消息"
        )
        for entry in deduped:
            kind = str(entry.get("kind") or "")
            if kind not in counters:
                continue
            counters[kind] += 1
            ref_id = f"{kind}_{counters[kind]}"
            item = {**entry, "id": ref_id}
            if kind == "message" and item.get("source") == "当前消息":
                message_position += 1
                if current_message_count > 1:
                    item["source"] = f"本轮第 {message_position} 条消息"
            aliases = {ref_id}
            for alias in (
                item.get("forward_id"),
                item.get("message_id"),
                item.get("source_message_id"),
            ):
                alias = str(alias or "").strip()
                if alias:
                    aliases.add(alias)
            item["aliases"] = aliases
            registry[ref_id] = item

        try:
            event.set_extra(FORWARD_REGISTRY_EXTRA, registry)
        except Exception:
            pass
        return registry

    def _format_forward_catalog(self, registry: dict[str, dict]) -> str:
        if not registry or not self.enable_wake_forwards or self.max_wake_forwards <= 0:
            return ""
        lines = [
            "[可整理并发送为 QQ 合并聊天记录的来源]",
            "只有确实需要发送时，才把下面的短引用传给 wake_qq_session_task 的 forward_refs。",
            "forward_1 表示已有合并记录；message_1 表示一条零散消息，可把多个 message_* 组合成一条新的可展开记录。",
        ]
        catalog_items = list(registry.items())[: self.max_wake_forwards]
        for ref_id, item in catalog_items:
            if item.get("kind") == "forward":
                kind_name = "已有合并聊天记录"
            else:
                kind_name = "可作为转发节点的零散消息"
            sender_id = str(item.get("sender_id") or "").strip()
            sender_name = str(item.get("sender_name") or sender_id).strip()
            sender = (
                f"{sender_name}({sender_id})"
                if sender_id and sender_name != sender_id
                else sender_name or "未知发送者"
            )
            lines.append(
                f"- {ref_id}: {kind_name}，{item.get('source') or '当前消息'}，发送者 {sender}"
            )
        if len(registry) > len(catalog_items):
            lines.append(
                f"- 另有 {len(registry) - len(catalog_items)} 条来源未展示；"
                "如需更多请提高 max_wake_forwards。"
            )
        return "\n".join(lines)

    def _find_forward_entry(self, registry: dict[str, dict], ref: str) -> dict | None:
        direct = registry.get(ref)
        if direct:
            return direct
        for item in registry.values():
            if ref in item.get("aliases", set()):
                return item
        return None

    def _unwrap_onebot_action_payload(self, payload):
        if hasattr(payload, "data") and not isinstance(payload, dict):
            try:
                payload = payload.data
            except Exception:
                pass
        if not isinstance(payload, dict):
            return payload
        data = payload.get("data")
        if isinstance(data, dict) and not any(
            key in payload for key in ("messages", "message", "nodes", "nodeList")
        ):
            return data
        return payload

    def _normalize_onebot_content(self, raw_content) -> list[dict]:
        if isinstance(raw_content, list):
            return [
                copy.deepcopy(segment)
                for segment in raw_content
                if isinstance(segment, dict)
            ]
        if isinstance(raw_content, str):
            text = raw_content.strip()
            if not text:
                return []
            try:
                parsed = json.loads(text)
            except Exception:
                parsed = None
            if isinstance(parsed, list):
                return self._normalize_onebot_content(parsed)
            return [{"type": "text", "data": {"text": text}}]
        return []

    def _sanitize_custom_forward_content(self, content: list[dict]) -> list[dict]:
        sanitized = []
        for segment in content:
            seg_type = str(segment.get("type") or "").lower()
            if seg_type in {"forward", "forward_msg", "node", "nodes"}:
                sanitized.append(
                    {
                        "type": "text",
                        "data": {"text": "[嵌套合并聊天记录]"},
                    }
                )
                continue
            sanitized.append(segment)
        return sanitized

    def _custom_node_from_raw_message(self, raw_node: dict) -> dict | None:
        if str(raw_node.get("type") or "").lower() == "node":
            data = raw_node.get("data")
            if isinstance(data, dict):
                content = self._sanitize_custom_forward_content(
                    self._normalize_onebot_content(data.get("content") or [])
                )
                if content:
                    sender_id = str(data.get("user_id") or data.get("uin") or "0")
                    sender_name = str(
                        data.get("nickname")
                        or data.get("name")
                        or sender_id
                        or "聊天记录"
                    )
                    node_data = {
                        "user_id": sender_id,
                        "uin": sender_id,
                        "nickname": sender_name,
                        "name": sender_name,
                        "content": content,
                    }
                    node_time = self._normalize_forward_time(
                        data.get("time") or data.get("timestamp")
                    )
                    if node_time:
                        node_data["time"] = node_time
                    return {"type": "node", "data": node_data}
        sender = raw_node.get("sender")
        if not isinstance(sender, dict):
            sender = {}
        sender_id = str(
            sender.get("user_id")
            or raw_node.get("user_id")
            or raw_node.get("uin")
            or "0"
        )
        sender_name = str(
            sender.get("card")
            or sender.get("nickname")
            or raw_node.get("nickname")
            or raw_node.get("name")
            or sender_id
            or "聊天记录"
        )
        content = self._sanitize_custom_forward_content(
            self._normalize_onebot_content(
                raw_node.get("message") or raw_node.get("content") or []
            )
        )
        if not content:
            raw_text = str(raw_node.get("raw_message") or "").strip()
            if raw_text:
                content = [{"type": "text", "data": {"text": raw_text}}]
        if not content:
            return None
        node_data = {
            "user_id": sender_id,
            "uin": sender_id,
            "nickname": sender_name,
            "name": sender_name,
            "content": content,
        }
        node_time = self._normalize_forward_time(
            raw_node.get("time") or raw_node.get("timestamp")
        )
        if node_time:
            node_data["time"] = node_time
        return {"type": "node", "data": node_data}

    def _extract_forward_raw_nodes(self, payload) -> list[dict]:
        payload = self._unwrap_onebot_action_payload(payload)
        if not isinstance(payload, dict):
            return []
        nodes = (
            payload.get("messages")
            or payload.get("message")
            or payload.get("nodes")
            or payload.get("nodeList")
        )
        return [node for node in nodes or [] if isinstance(node, dict)]

    def _onebot_content_preview(self, content, limit: int = 120) -> str:
        parts: list[tuple[str, bool]] = []
        for segment in self._normalize_onebot_content(content):
            seg_type = str(segment.get("type") or "").lower()
            data = segment.get("data")
            if not isinstance(data, dict):
                data = {}
            if seg_type in {"text", "plain"}:
                text = re.sub(r"\s+", " ", str(data.get("text") or "")).strip()
                if text:
                    parts.append((text, False))
            elif seg_type == "image":
                parts.append(("[图片]", True))
            elif seg_type == "file":
                parts.append(
                    (
                        f"[文件:{data.get('name') or data.get('file') or 'file'}]",
                        True,
                    )
                )
            elif seg_type in {"record", "voice"}:
                parts.append(("[语音]", True))
            elif seg_type == "video":
                parts.append(("[视频]", True))
            elif seg_type == "at":
                parts.append((f"@{data.get('name') or data.get('qq') or '成员'}", True))
            elif seg_type in {"face", "mface"}:
                parts.append(("[表情]", True))
            elif seg_type == "reply":
                parts.append(("[回复消息]", True))
            elif seg_type in {"json", "xml"}:
                parts.append(("[卡片消息]", True))
            elif seg_type == "markdown":
                text = re.sub(
                    r"\s+",
                    " ",
                    str(data.get("content") or data.get("text") or ""),
                ).strip()
                parts.append((text or "[Markdown]", bool(not text)))
            elif seg_type == "share":
                title = str(data.get("title") or "链接").strip()
                parts.append((f"[链接:{title}]", True))
            elif seg_type == "contact":
                parts.append(("[联系人]", True))
            elif seg_type == "location":
                title = str(data.get("title") or data.get("content") or "位置").strip()
                parts.append((f"[位置:{title}]", True))
            elif seg_type == "music":
                parts.append(("[音乐]", True))
            elif seg_type == "dice":
                parts.append(("[骰子]", True))
            elif seg_type == "rps":
                parts.append(("[猜拳]", True))
            elif seg_type == "poke":
                parts.append(("[戳一戳]", True))
            elif seg_type in {"forward", "forward_msg", "nodes"}:
                parts.append(("[嵌套合并记录]", True))

        preview = ""
        previous_separated = False
        for value, separated in parts:
            if (
                preview
                and (previous_separated or separated)
                and not preview.endswith(" ")
            ):
                preview += " "
            preview += value
            previous_separated = separated
        return preview if len(preview) <= limit else preview[:limit] + "…"

    def _forward_card_nodes_for_metadata(
        self,
        primary_nodes: list[dict],
        fallback_nodes: list[dict],
    ) -> list[dict]:
        # ID-only nodes have no sender/content fields. Prefer any reconstructed
        # nodes available for stable card metadata, even if only part of the
        # original record could be reconstructed.
        return fallback_nodes or primary_nodes

    def _forward_card_source(
        self,
        primary_nodes: list[dict],
        fallback_nodes: list[dict],
        *,
        is_group_record: bool,
    ) -> str:
        if is_group_record:
            return "群聊的聊天记录"

        sender_names = []
        for node in self._forward_card_nodes_for_metadata(
            primary_nodes, fallback_nodes
        ):
            data = node.get("data") if isinstance(node, dict) else None
            if not isinstance(data, dict):
                continue
            sender_name = str(data.get("nickname") or data.get("name") or "").strip()
            if sender_name and sender_name not in sender_names:
                sender_names.append(sender_name)
            if len(sender_names) >= 4:
                break
        return "和".join(sender_names) + "的聊天记录" if sender_names else "聊天记录"

    def _forward_card_news(
        self,
        primary_nodes: list[dict],
        fallback_nodes: list[dict],
        limit: int = 4,
    ) -> list[dict]:
        nodes = self._forward_card_nodes_for_metadata(primary_nodes, fallback_nodes)
        news = []
        for node in nodes:
            data = node.get("data") if isinstance(node, dict) else None
            if not isinstance(data, dict):
                continue
            content = data.get("content") or data.get("message") or []
            preview = self._onebot_content_preview(content)
            if not preview:
                continue
            sender_name = str(
                data.get("nickname") or data.get("name") or "未知发送者"
            ).strip()
            news.append({"text": f"{sender_name}: {preview}"})
            if len(news) >= limit:
                break
        return news

    def _forward_preview(self, raw_nodes: list[dict], limit: int = 1200) -> str:
        lines = []
        for raw_node in raw_nodes:
            sender = raw_node.get("sender")
            if not isinstance(sender, dict):
                sender = {}
            sender_name = str(
                sender.get("card")
                or sender.get("nickname")
                or raw_node.get("nickname")
                or raw_node.get("name")
                or "未知发送者"
            )
            preview = self._onebot_content_preview(
                raw_node.get("message") or raw_node.get("content") or []
            )
            if preview:
                lines.append(f"{sender_name}: {preview}")
            if len("\n".join(lines)) >= limit:
                break
        preview = "\n".join(lines)
        if len(preview) > limit:
            preview = preview[:limit] + "\n[预览已截断]"
        return preview

    def _source_group_id(self, event: AstrMessageEvent | None) -> str:
        if event is None:
            return ""
        try:
            group_id = str(event.get_group_id() or "").strip()
            if group_id:
                return group_id
        except Exception:
            pass
        raw = getattr(getattr(event, "message_obj", None), "raw_message", None)
        if isinstance(raw, dict):
            group_id = str(raw.get("group_id") or "").strip()
            if group_id:
                return group_id
        origin = self._event_key(event)
        marker = ":GroupMessage:"
        if marker in origin:
            return origin.rsplit(marker, 1)[-1].strip()
        return ""

    def _ensure_attachment_registry(
        self,
        event: AstrMessageEvent | None,
        provider_image_refs: list[str] | None = None,
    ) -> dict[str, dict]:
        """Build stable short references for current and quoted attachments.

        Args:
            event: Source message event whose attachments should be exposed.
            provider_image_refs: Additional image paths resolved by AstrBot core,
                including reply-ID-only quoted images.

        Returns:
            A mapping such as ``image_1`` or ``file_1`` to component metadata.
        """

        if event is None:
            return {}
        try:
            existing = event.get_extra(ATTACHMENT_REGISTRY_EXTRA, {})
        except Exception:
            existing = {}
        registry: dict[str, dict] = existing if isinstance(existing, dict) else {}
        counters = {
            "image": sum(
                1 for item in registry.values() if item.get("kind") == "image"
            ),
            "file": sum(1 for item in registry.values() if item.get("kind") == "file"),
        }

        def register(component, source: str) -> None:
            """Register one image or file component with a stable short ID.

            Args:
                component: AstrBot ``Image`` or ``File`` message component.
                source: Human-readable source such as current or quoted message.
            """

            kind = "image" if isinstance(component, Image) else "file"
            counters[kind] += 1
            ref_id = f"{kind}_{counters[kind]}"
            if isinstance(component, Image):
                raw_ref = str(
                    getattr(component, "path", None)
                    or getattr(component, "url", None)
                    or getattr(component, "file", None)
                    or ""
                ).strip()
                if raw_ref.startswith(("base64://", "data:")):
                    name = ref_id
                elif raw_ref.startswith(("http://", "https://")):
                    name = Path(urlparse(raw_ref).path).name or ref_id
                else:
                    name = Path(file_uri_to_path(raw_ref)).name if raw_ref else ref_id
            else:
                raw_ref = str(
                    getattr(component, "file_", None)
                    or getattr(component, "url", None)
                    or ""
                ).strip()
                name = str(getattr(component, "name", None) or "").strip()
                if not name and raw_ref:
                    name = Path(urlparse(raw_ref).path).name
                name = name or ref_id

            aliases = {ref_id, name}
            if raw_ref and len(raw_ref) <= 2048:
                aliases.add(raw_ref)
            aliases.discard("")
            registry[ref_id] = {
                "id": ref_id,
                "kind": kind,
                "component": component,
                "source": source,
                "name": name,
                "raw_ref": raw_ref,
                "aliases": aliases,
            }

        if not registry:
            messages = getattr(event, "get_messages", lambda: [])() or []
            for component in messages:
                if isinstance(component, Image | File):
                    register(component, "当前消息")
                elif isinstance(component, Reply) and component.chain:
                    for reply_component in component.chain:
                        if isinstance(reply_component, Image | File):
                            register(reply_component, "引用消息")

        known_image_aliases = {
            alias
            for item in registry.values()
            if item.get("kind") == "image"
            for alias in item.get("aliases", set())
        }
        represented_images = [
            item for item in registry.values() if item.get("kind") == "image"
        ]
        represented_image_count = len(represented_images)
        provider_refs = list(provider_image_refs or [])
        for index, image_ref in enumerate(provider_refs):
            image_ref = str(image_ref or "").strip()
            if not image_ref or image_ref in known_image_aliases:
                continue
            if index < represented_image_count:
                if (
                    len(provider_refs) == represented_image_count
                    and len(image_ref) <= 2048
                ):
                    represented_images[index]["aliases"].add(image_ref)
                    known_image_aliases.add(image_ref)
                continue
            register(Image(file=image_ref), "消息或引用图片")
            known_image_aliases.add(image_ref)

        try:
            event.set_extra(ATTACHMENT_REGISTRY_EXTRA, registry)
        except Exception:
            pass
        return registry

    def _seed_wake_attachment_registry(
        self, event: AstrMessageEvent, prepared: dict
    ) -> None:
        """Expose original task attachments instead of lossy LLM preview copies.

        Args:
            event: Synthetic event that will receive the delegated task.
            prepared: Original images and stable file snapshots prepared for it.
        """

        registry = {}
        for index, image in enumerate(prepared.get("images", []), 1):
            ref_id = f"image_{index}"
            name = image.get("name") or ref_id
            registry[ref_id] = {
                "id": ref_id,
                "kind": "image",
                "component": Image.fromBase64(image["base64"]),
                "source": "委派任务原图",
                "name": name,
                "raw_ref": "",
                "aliases": {ref_id, name},
                "snapshot_base64": image["base64"],
                "snapshot_size": image.get("size", 0),
                "llm_snapshot_base64": image.get("llm_base64"),
                "llm_snapshot_error": "",
                "is_gif": image.get("is_gif", False),
            }
        for index, file_info in enumerate(prepared.get("files", []), 1):
            ref_id = f"file_{index}"
            name = file_info.get("name") or ref_id
            path = file_info["path"]
            registry[ref_id] = {
                "id": ref_id,
                "kind": "file",
                "component": File(name=name, file=path),
                "source": "委派任务文件",
                "name": name,
                "raw_ref": path,
                "aliases": {ref_id, name, path},
            }
        event.set_extra(ATTACHMENT_REGISTRY_EXTRA, registry)

    def _format_attachment_catalog(self, registry: dict[str, dict]) -> str:
        """Format attachment references for the source LLM.

        Args:
            registry: Attachment registry returned by ``_ensure_attachment_registry``.

        Returns:
            A compact system reminder, or an empty string when no attachments exist.
        """

        if not registry:
            return ""
        lines = [
            "[可携带到目标 QQ 会话的附件]",
            "发送到其他会话用 wake_qq_session_task；发送到当前会话或固定任务回传会话用 reply_qq_session_task。",
            "消息或引用图片必须使用 image_1 这类短引用；不要复用历史中的 /data/temp/media_image_* 临时路径。",
            "需要以前的原图或文件时，用 get_qq_session_messages 读取实际 QQ 消息并取得新的短引用；文字描述不等于发送附件。",
        ]
        for ref_id, item in registry.items():
            kind_name = "图片" if item["kind"] == "image" else "文件"
            lines.append(
                f"- {ref_id}: {kind_name}，{item['source']}，名称 {item['name']}"
            )
        return "\n".join(lines)

    def _normalize_attachment_refs(self, value) -> list[str]:
        """Normalize tool-provided attachment references without splitting spaces.

        Args:
            value: A list, JSON list string, or comma-separated string.

        Returns:
            Ordered unique non-empty attachment references.
        """

        refs = self._normalize_string_list(value, split_whitespace=False)
        return list(dict.fromkeys(refs))

    def _prepare_image_for_llm(self, encoded: str) -> tuple[str | None, bool, str]:
        """Convert GIF data to a static PNG for LLM-compatible recognition.

        Args:
            encoded: Raw base64 image data without a URI prefix.

        Returns:
            LLM-safe base64 data, whether the original is GIF, and an error message.
        """

        try:
            raw = base64.b64decode(encoded)
        except Exception as e:
            return None, False, f"base64 解码失败: {e}"
        if not raw.startswith((b"GIF87a", b"GIF89a")):
            return encoded, False, ""
        try:
            with PILImage.open(io.BytesIO(raw)) as image:
                image.seek(0)
                frame = image.convert("RGBA")
                output = io.BytesIO()
                frame.save(output, format="PNG")
            return base64.b64encode(output.getvalue()).decode(), True, ""
        except Exception as e:
            return None, True, f"GIF 首帧转换失败: {e}"

    def _allowed_attachment_paths(self) -> list[Path]:
        """Return local roots permitted for model-selected generated files.

        Returns:
            Resolved default and user-configured attachment roots.
        """

        roots = [Path(get_astrbot_temp_path()), Path(get_astrbot_workspaces_path())]
        roots.extend(Path(path).expanduser() for path in self.attachment_allowed_roots)
        resolved = []
        for root in roots:
            try:
                resolved.append(root.resolve())
            except OSError:
                continue
        return resolved

    def _validate_attachment_path(self, value: str, *, trusted: bool = False) -> Path:
        """Validate a model-selected local attachment path.

        Args:
            value: Plain local path or file URI.
            trusted: Whether the path came directly from the current platform event.

        Returns:
            The resolved existing file path.

        Raises:
            ValueError: If the file does not exist or is outside allowed roots.
        """

        local_value = file_uri_to_path(value) if is_file_uri(value) else value
        path = Path(local_value).expanduser().resolve()
        if not path.is_file():
            raise ValueError("文件不存在")
        if trusted:
            return path
        for root in self._allowed_attachment_paths():
            try:
                path.relative_to(root)
                return path
            except ValueError:
                continue
        raise ValueError("路径不在允许的附件目录中")

    def _find_attachment_entry(
        self, registry: dict[str, dict], ref: str, kind: str
    ) -> dict | None:
        """Find a registry entry by short ID or exact attachment alias.

        Args:
            registry: Current event attachment registry.
            ref: Tool-provided short ID, path, URL, or filename.
            kind: Required attachment kind, ``image`` or ``file``.

        Returns:
            The matching registry entry, if any.
        """

        direct = registry.get(ref)
        if direct and direct.get("kind") == kind:
            return direct
        for item in registry.values():
            if item.get("kind") == kind and ref in item.get("aliases", set()):
                return item
        return None

    @staticmethod
    def _wake_prepare_issue(kind: str, code: str, message: str, ref: str = "") -> dict:
        return {"kind": kind, "ref": ref, "code": code, "message": message}

    @staticmethod
    def _wake_issue_text(issue) -> str:
        if not isinstance(issue, dict):
            return str(issue)
        prefix = str(issue.get("kind") or "内容")
        ref = str(issue.get("ref") or "").strip()
        message = str(issue.get("message") or "未知错误")
        return f"{prefix} {ref}: {message}" if ref else f"{prefix}: {message}"

    def _resolve_wake_image_ref(
        self, registry: dict[str, dict], ref: str
    ) -> tuple[str, dict | None]:
        """Resolve a selected image without guessing stale temporary paths."""

        ref = str(ref or "").strip()
        basename = Path(file_uri_to_path(ref) if is_file_uri(ref) else ref).name
        is_short_ref = bool(re.fullmatch(r"image_\d+", ref))
        is_media_temp_ref = basename.startswith("media_image_")
        if is_short_ref:
            entry = self._find_attachment_entry(registry, ref, "image")
            if entry:
                return str(entry.get("id") or ref), entry
            raise ValueError("当前消息附件目录中不存在此图片短引用")
        if is_media_temp_ref:
            matches = []
            for item in registry.values():
                if item.get("kind") != "image":
                    continue
                candidates = {str(item.get("raw_ref") or "")}
                candidates.update(str(alias) for alias in item.get("aliases", set()))
                if any(
                    candidate == ref
                    or Path(
                        file_uri_to_path(candidate)
                        if is_file_uri(candidate)
                        else candidate
                    ).name
                    == basename
                    for candidate in candidates
                    if candidate
                ):
                    matches.append(item)
            if len(matches) == 1:
                matched = matches[0]
                logger.info(f"历史临时图片引用 {ref} 已精确映射到本轮 {matched['id']}")
                return str(matched["id"]), matched
            if len(matches) > 1:
                raise ValueError("临时图片引用在当前消息中存在多个匹配，拒绝猜测")
            raise ValueError(
                "历史临时图片已失效，且无法精确映射到当前消息附件；请使用 image_N"
            )
        entry = self._find_attachment_entry(registry, ref, "image")
        if entry:
            return str(entry.get("id") or ref), entry
        return ref, None

    async def _prepare_wake_attachments(
        self,
        event: AstrMessageEvent,
        image_refs,
        file_refs,
        embedded_image_refs=None,
        embedded_file_refs=None,
    ) -> dict:
        """Resolve selected images and files for delivery and target LLM context.

        Args:
            event: Source message event.
            image_refs: Model-selected standalone image references.
            file_refs: Model-selected standalone file references.
            embedded_image_refs: Image references embedded inside custom forward nodes.
            embedded_file_refs: File references embedded inside custom forward nodes.

        Returns:
            Prepared image payloads, file paths, cleanup paths, and failures.
        """

        registry = self._ensure_attachment_registry(event)
        images = []
        files = []
        fatal_failures = []
        warnings = []
        cleanup_paths: list[Path] = []
        total_bytes = 0
        total_limit = self.max_wake_total_mb * 1024 * 1024

        standalone_image_refs = self._normalize_attachment_refs(image_refs)
        embedded_image_refs = self._normalize_attachment_refs(embedded_image_refs)
        normalized_images = list(
            dict.fromkeys([*standalone_image_refs, *embedded_image_refs])
        )
        if normalized_images and not self.enable_wake_images:
            fatal_failures.append(
                self._wake_prepare_issue(
                    "图片", "disabled", "图片发送功能已在配置中关闭"
                )
            )
            normalized_images = []
        if len(normalized_images) > self.max_wake_images:
            fatal_failures.append(
                self._wake_prepare_issue(
                    "图片",
                    "count_limit",
                    f"图片数量超过上限 {self.max_wake_images}，本次不提交",
                )
            )
            normalized_images = []

        for ref in normalized_images:
            try:
                canonical_ref, entry = self._resolve_wake_image_ref(registry, ref)
                if entry:
                    component = entry["component"]
                    name = entry["name"]
                elif canonical_ref.startswith(("http://", "https://")):
                    if not self.allow_remote_attachment_urls:
                        raise ValueError("配置禁止直接使用远程附件 URL")
                    component = Image.fromURL(canonical_ref)
                    name = Path(urlparse(canonical_ref).path).name or "image"
                elif canonical_ref.startswith(("base64://", "data:")):
                    component = Image(file=canonical_ref)
                    name = "image"
                else:
                    path = self._validate_attachment_path(canonical_ref)
                    component = Image.fromFileSystem(str(path))
                    name = path.name

                encoded = (
                    entry.get("snapshot_base64") if entry else None
                ) or await component.convert_to_base64()
                size = len(encoded) * 3 // 4
                if size > self.max_wake_image_mb * 1024 * 1024:
                    raise ValueError(f"超过单张图片 {self.max_wake_image_mb} MB 限制")
                if total_bytes + size > total_limit:
                    raise ValueError(f"超过附件总大小 {self.max_wake_total_mb} MB 限制")
                total_bytes += size
                llm_encoded = entry.get("llm_snapshot_base64") if entry else None
                is_gif = bool(entry.get("is_gif")) if entry else False
                llm_error = str(entry.get("llm_snapshot_error") or "") if entry else ""
                if llm_encoded is None and not llm_error:
                    llm_encoded, is_gif, llm_error = self._prepare_image_for_llm(
                        encoded
                    )
                if llm_encoded and len(llm_encoded) * 3 // 4 > (
                    self.max_wake_image_mb * 1024 * 1024
                ):
                    llm_encoded = None
                    llm_error = "GIF 首帧 PNG 超过单张图片识别大小限制"
                if llm_error:
                    warnings.append(
                        self._wake_prepare_issue(
                            "图片",
                            "llm_preview_unavailable",
                            f"LLM 识别副本不可用：{llm_error}；原图仍会发送",
                            canonical_ref,
                        )
                    )
                images.append(
                    {
                        "ref": canonical_ref,
                        "registry_id": entry.get("id") if entry else None,
                        "name": name,
                        "base64": encoded,
                        "llm_base64": llm_encoded,
                        "is_gif": is_gif,
                        "size": size,
                        "standalone": ref in standalone_image_refs,
                        "embedded": ref in embedded_image_refs,
                    }
                )
            except Exception as e:
                fatal_failures.append(
                    self._wake_prepare_issue("图片", "prepare_failed", str(e), ref)
                )

        standalone_file_refs = self._normalize_attachment_refs(file_refs)
        embedded_file_refs = self._normalize_attachment_refs(embedded_file_refs)
        normalized_files = list(
            dict.fromkeys([*standalone_file_refs, *embedded_file_refs])
        )
        if normalized_files and not self.enable_wake_files:
            fatal_failures.append(
                self._wake_prepare_issue(
                    "文件", "disabled", "文件发送功能已在配置中关闭"
                )
            )
            normalized_files = []
        if len(normalized_files) > self.max_wake_files:
            fatal_failures.append(
                self._wake_prepare_issue(
                    "文件",
                    "count_limit",
                    f"文件数量超过上限 {self.max_wake_files}，本次不提交",
                )
            )
            normalized_files = []

        for ref in normalized_files:
            downloaded = False
            path: Path | None = None
            file_bytes: bytes | None = None
            try:
                entry = self._find_attachment_entry(registry, ref, "file")
                if entry:
                    component = entry["component"]
                    name = entry["name"]
                    local_ref = str(getattr(component, "file_", None) or "")
                    had_local_file = (
                        bool(local_ref)
                        and Path(
                            file_uri_to_path(local_ref)
                            if is_file_uri(local_ref)
                            else local_ref
                        ).is_file()
                    )
                    file_path = await component.get_file()
                    downloaded = (
                        bool(getattr(component, "url", None)) and not had_local_file
                    )
                    path = self._validate_attachment_path(file_path, trusted=True)
                elif image_entry := self._find_attachment_entry(registry, ref, "image"):
                    # A selected original image may also be delivered as a QQ file.
                    entry = image_entry
                    encoded = (
                        image_entry.get("snapshot_base64")
                        or await image_entry["component"].convert_to_base64()
                    )
                    file_bytes = base64.b64decode(encoded, validate=True)
                    name = image_entry["name"]
                    if not Path(name).suffix:
                        with PILImage.open(io.BytesIO(file_bytes)) as image_file:
                            extension = str(image_file.format or "png").lower()
                        name = f"{name}.{extension}"
                elif ref.startswith(("http://", "https://")):
                    if not self.allow_remote_attachment_urls:
                        raise ValueError("配置禁止直接使用远程附件 URL")
                    name = Path(urlparse(ref).path).name or "file"
                    component = File(name=name, url=ref)
                    path = self._validate_attachment_path(
                        await component.get_file(), trusted=True
                    )
                    downloaded = True
                else:
                    path = self._validate_attachment_path(ref)
                    name = path.name

                size = (
                    len(file_bytes) if file_bytes is not None else path.stat().st_size
                )
                if size > self.max_wake_file_mb * 1024 * 1024:
                    raise ValueError(f"超过单个文件 {self.max_wake_file_mb} MB 限制")
                if total_bytes + size > total_limit:
                    raise ValueError(f"超过附件总大小 {self.max_wake_total_mb} MB 限制")
                total_bytes += size
                mime_type = mimetypes.guess_type(name)[0] or "application/octet-stream"
                snapshot_dir = Path(get_astrbot_temp_path()) / "gossip_sharer_wake"
                snapshot_dir.mkdir(parents=True, exist_ok=True)
                suffix = Path(name).suffix
                if not re.fullmatch(r"\.[A-Za-z0-9]{1,16}", suffix):
                    suffix = ""
                snapshot_path = snapshot_dir / f"{uuid.uuid4().hex}{suffix}"
                if file_bytes is not None:
                    snapshot_path.write_bytes(file_bytes)
                else:
                    shutil.copy2(path, snapshot_path)
                files.append(
                    {
                        "ref": ref,
                        "registry_id": entry.get("id") if entry else None,
                        "name": name,
                        "path": str(snapshot_path),
                        "size": size,
                        "mime_type": mime_type,
                        "standalone": ref in standalone_file_refs,
                        "embedded": ref in embedded_file_refs,
                    }
                )
                cleanup_paths.append(snapshot_path)
                if downloaded and path != snapshot_path:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError as e:
                        logger.warning(f"清理附件下载缓存失败 {path}: {e}")
            except Exception as e:
                fatal_failures.append(
                    self._wake_prepare_issue("文件", "prepare_failed", str(e), ref)
                )
                if downloaded and path is not None:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass

        return {
            "images": images,
            "files": files,
            "fatal_failures": fatal_failures,
            "warnings": warnings,
            "cleanup_paths": cleanup_paths,
            "total_bytes": total_bytes,
        }

    async def _component_chain_to_onebot_segments(self, components) -> list[dict]:
        segments = []
        for component in components or []:
            if isinstance(component, Reply):
                continue
            if isinstance(component, Image):
                try:
                    encoded = await component.convert_to_base64()
                    segments.append(
                        {
                            "type": "image",
                            "data": {"file": f"base64://{encoded}"},
                        }
                    )
                except Exception as e:
                    logger.debug(f"合并记录节点图片转换失败，已跳过: {e}")
                continue
            if isinstance(component, Forward | Node | Nodes):
                continue
            try:
                to_dict = getattr(component, "to_dict", None)
                if callable(to_dict):
                    segment = await to_dict()
                else:
                    segment = component.toDict()
            except Exception as e:
                logger.debug(f"合并记录节点组件转换失败，已跳过: {e}")
                continue
            if isinstance(segment, dict):
                segments.append(segment)
        return segments

    async def _call_source_platform_action(
        self,
        event: AstrMessageEvent,
        platform_id: str,
        action: str,
        **kwargs,
    ):
        current_platform_id = str(
            getattr(event, "get_platform_id", lambda: "")() or ""
        ).strip()
        if platform_id and current_platform_id == platform_id:
            bot = getattr(event, "bot", None)
            for caller in (
                getattr(bot, "call_action", None),
                getattr(getattr(bot, "api", None), "call_action", None),
            ):
                if not callable(caller):
                    continue
                try:
                    result = await caller(action, **kwargs)
                    return self._unwrap_onebot_action_payload(result)
                except Exception as e:
                    logger.debug(f"通过来源事件调用 {action} 失败: {e}")
        return self._unwrap_onebot_action_payload(
            await self._call_platform_action(platform_id, action, **kwargs)
        )

    async def _forward_entry_nodes(
        self,
        event: AstrMessageEvent,
        entry: dict,
        target_platform: str,
    ) -> tuple[list[dict], list[dict], str, list[str]]:
        failures = []
        source_platform = str(
            entry.get("source_platform")
            or getattr(event, "get_platform_id", lambda: "")()
            or ""
        ).strip()
        raw_nodes = []

        forward_id = str(entry.get("forward_id") or "").strip()
        nodes_component = entry.get("nodes_component")
        if forward_id:
            payload = await self._call_source_platform_action(
                event,
                source_platform,
                "get_forward_msg",
                id=int(forward_id) if forward_id.isdigit() else forward_id,
            )
            raw_nodes = self._extract_forward_raw_nodes(payload)
            if not raw_nodes:
                return (
                    [],
                    [],
                    "",
                    [
                        f"{entry.get('id') or forward_id}: 获取合并聊天记录内容失败或记录已过期"
                    ],
                )
        elif nodes_component is not None:
            try:
                payload = await nodes_component.to_dict()
                raw_nodes = self._extract_forward_raw_nodes(payload)
            except Exception as e:
                return (
                    [],
                    [],
                    "",
                    [f"{entry.get('id') or '合并记录'}: 转换内联记录失败：{e}"],
                )
        elif entry.get("kind") == "message":
            message_id = str(entry.get("message_id") or "").strip()
            raw_segments = entry.get("raw_segments") or []
            if entry.get("contains_forward"):
                message_id = ""
                raw_segments = [
                    segment
                    for segment in raw_segments
                    if isinstance(segment, dict)
                    and str(segment.get("type") or "").lower()
                    not in {"forward", "forward_msg", "reply", "node", "nodes"}
                ]
            if not raw_segments and entry.get("component_chain"):
                raw_segments = await self._component_chain_to_onebot_segments(
                    entry.get("component_chain")
                )
            raw_node = {
                "message_id": message_id,
                "sender": {
                    "user_id": entry.get("sender_id") or "0",
                    "nickname": entry.get("sender_name")
                    or entry.get("sender_id")
                    or "聊天记录",
                },
                "message": raw_segments,
                "time": entry.get("time"),
            }
            raw_nodes = [raw_node]

        primary_nodes = []
        fallback_nodes = []
        for raw_node in raw_nodes:
            custom_node = self._custom_node_from_raw_message(raw_node)
            message_id = str(
                raw_node.get("message_id")
                or (
                    raw_node.get("data", {}).get("id")
                    if isinstance(raw_node.get("data"), dict)
                    else ""
                )
                or ""
            ).strip()
            if source_platform == target_platform and message_id:
                primary_nodes.append({"type": "node", "data": {"id": message_id}})
            elif custom_node:
                primary_nodes.append(custom_node)
            if custom_node:
                fallback_nodes.append(custom_node)

        if not primary_nodes:
            failures.append(
                f"{entry.get('id') or forward_id or '消息'}: 没有可构造的转发节点"
            )
        return primary_nodes, fallback_nodes, self._forward_preview(raw_nodes), failures

    async def _prepare_wake_forwards(
        self,
        event: AstrMessageEvent,
        target_platform: str,
        forward_refs,
        prepared_attachments: dict,
    ) -> dict:
        refs = self._normalize_attachment_refs(forward_refs)
        if not refs:
            return {"forwards": [], "fatal_failures": [], "warnings": []}
        if not self.enable_wake_forwards:
            return {
                "forwards": [],
                "fatal_failures": [
                    self._wake_prepare_issue(
                        "合并记录", "disabled", "合并聊天记录发送功能已在配置中关闭"
                    )
                ],
                "warnings": [],
            }
        if self.max_wake_forwards <= 0:
            return {
                "forwards": [],
                "fatal_failures": [
                    self._wake_prepare_issue(
                        "合并记录", "count_limit", "合并聊天记录发送数量上限为 0"
                    )
                ],
                "warnings": [],
            }
        if len(refs) > self.max_wake_forwards:
            return {
                "forwards": [],
                "fatal_failures": [
                    self._wake_prepare_issue(
                        "合并记录",
                        "count_limit",
                        f"已有合并记录/消息引用超过上限 {self.max_wake_forwards}，本次不提交",
                    )
                ],
                "warnings": [],
            }

        registry = self._ensure_forward_registry(event)
        primary_nodes = []
        fallback_nodes = []
        previews = []
        failures = []
        selected_refs = []
        source_ref_count = 0
        successful_source_count = 0
        source_ref_limit_reported = False
        source_is_group = bool(self._source_group_id(event))
        force_group_source = False
        has_constructed_nodes = False

        async def append_registry_ref(ref: str) -> dict | None:
            nonlocal force_group_source, has_constructed_nodes
            nonlocal source_ref_count, successful_source_count
            nonlocal source_ref_limit_reported
            if source_ref_count >= self.max_wake_forwards:
                if not source_ref_limit_reported:
                    failures.append(
                        f"合并记录来源超过上限 {self.max_wake_forwards}，"
                        "已忽略超出的来源"
                    )
                    source_ref_limit_reported = True
                return None
            entry = self._find_forward_entry(registry, ref)
            if not entry:
                failures.append(f"合并记录来源 {ref}: 当前消息中不存在此引用")
                return None
            source_ref_count += 1
            if source_is_group and entry.get("kind") == "message":
                force_group_source = True
            if entry.get("kind") == "message":
                has_constructed_nodes = True
            nodes, fallback, preview, entry_failures = await self._forward_entry_nodes(
                event, entry, target_platform
            )
            primary_nodes.extend(nodes)
            fallback_nodes.extend(fallback)
            failures.extend(entry_failures)
            if preview:
                previews.append(preview)
            if nodes:
                selected_refs.append(entry.get("id") or ref)
                successful_source_count += 1
            return entry

        for ref in refs:
            await append_registry_ref(ref)

        # A single existing forward card is kept as close to its native shape as
        # possible. Combining multiple source cards creates a new record and
        # therefore needs stable metadata just like message/custom-node records.
        if successful_source_count > 1:
            has_constructed_nodes = True
            if source_is_group:
                force_group_source = True

        if len(primary_nodes) > self.max_forward_nodes:
            failures.append(
                f"合并记录共有 {len(primary_nodes)} 个节点，超过上限 "
                f"{self.max_forward_nodes}，本次不发送合并记录"
            )
            primary_nodes = []
            fallback_nodes = []

        forwards = []
        if primary_nodes:
            source_title = ""
            news = (
                self._forward_card_news(primary_nodes, fallback_nodes)
                if has_constructed_nodes
                else []
            )
            summary = ""
            prompt = ""
            if has_constructed_nodes:
                source_title = self._forward_card_source(
                    primary_nodes,
                    fallback_nodes,
                    is_group_record=force_group_source,
                )
                summary = f"查看{len(primary_nodes)}条转发消息"
                prompt = "[聊天记录]"
            combined_previews = list(previews)
            for item in news:
                text = str(item.get("text") or "").strip()
                if text and text not in combined_previews:
                    combined_previews.append(text)
            forwards.append(
                {
                    "nodes": primary_nodes,
                    "fallback_nodes": fallback_nodes,
                    "node_count": len(primary_nodes),
                    "refs": selected_refs,
                    "preview": "\n".join(combined_previews),
                    "source": source_title,
                    "news": news,
                    "summary": summary,
                    "prompt": prompt,
                }
            )
        return {
            "forwards": forwards,
            "fatal_failures": [
                self._wake_prepare_issue("合并记录", "prepare_failed", failure)
                for failure in failures
            ],
            "warnings": [],
        }

    def _onebot_action_succeeded(self, result) -> bool:
        if result is False:
            return False
        if not isinstance(result, dict):
            return result is not None
        if result.get("status") in {"failed", "error"}:
            return False
        retcode = result.get("retcode")
        if retcode not in (None, 0, "0"):
            return False
        return True

    async def _send_wake_forwards(
        self,
        target_type: str,
        target_id: str,
        target_platform: str,
        prepared: dict,
    ) -> bool:
        forwards = prepared.get("forwards", [])
        if not forwards:
            return True
        platform = self._get_platform_by_id(target_platform)
        bot = getattr(platform, "bot", None) if platform is not None else None
        caller = getattr(bot, "call_action", None)
        if not callable(caller):
            caller = getattr(getattr(bot, "api", None), "call_action", None)
        if not callable(caller):
            for package in forwards:
                package["delivery_error"] = "平台不支持合并记录发送"
            return False

        action = (
            "send_group_forward_msg"
            if target_type == "GroupMessage"
            else "send_private_forward_msg"
        )
        target_key = "group_id" if target_type == "GroupMessage" else "user_id"
        target_value = int(target_id) if str(target_id).isdigit() else target_id
        for package in forwards:
            if package.get("delivered"):
                continue

            def build_action_kwargs(nodes: list[dict]) -> dict:
                kwargs = {target_key: target_value, "messages": nodes}
                for key in ("source", "news", "summary", "prompt"):
                    value = package.get(key)
                    if value:
                        kwargs[key] = value
                return kwargs

            try:
                result = await caller(
                    action,
                    **build_action_kwargs(package["nodes"]),
                )
                if self._onebot_action_succeeded(result):
                    package["delivered"] = True
                    package.pop("delivery_error", None)
                    continue
                raise RuntimeError(f"平台返回失败结果: {result}")
            except Exception as primary_error:
                fallback_nodes = package.get("fallback_nodes") or []
                if (
                    not fallback_nodes
                    or len(fallback_nodes) != len(package.get("nodes") or [])
                    or fallback_nodes == package.get("nodes")
                ):
                    package["delivery_error"] = str(primary_error)
                    logger.warning(
                        "Failed to send QQ merged record: %s",
                        primary_error,
                        exc_info=True,
                    )
                    return False
                logger.info("按原消息 ID 投递合并记录失败，改用已保存的自定义节点重试")
                try:
                    result = await caller(
                        action,
                        **build_action_kwargs(fallback_nodes),
                    )
                    if not self._onebot_action_succeeded(result):
                        raise RuntimeError(f"平台返回失败结果: {result}")
                    package["delivered"] = True
                    package.pop("delivery_error", None)
                except Exception as fallback_error:
                    package["delivery_error"] = str(fallback_error)
                    logger.warning(
                        f"目标 QQ 合并记录自定义节点降级投递失败: {fallback_error}",
                        exc_info=True,
                    )
                    return False
        return True

    async def _send_wake_attachments(
        self, event: AstrMessageEvent, session_id: str, prepared: dict
    ) -> bool:
        """Send selected attachments to the visible target QQ session.

        Args:
            event: Synthetic target-session event.
            session_id: Unified target session ID.
            prepared: Result returned by ``_prepare_wake_attachments``.

        Returns:
            Whether all selected attachment send calls completed successfully.
        """

        all_sent = True
        for kind, items in (
            ("image", prepared.get("images", [])),
            ("file", prepared.get("files", [])),
        ):
            for item in items:
                if not item.get("standalone", True) or item.get("delivered"):
                    continue
                try:
                    chain = MessageChain()
                    if kind == "image":
                        chain.base64_image(item["base64"])
                    else:
                        chain.chain.append(File(name=item["name"], file=item["path"]))
                    if self._event_kind(event) == "official":
                        if self._event_key(event) != session_id:
                            parts = session_id.split(":", 2)
                            destination_id = str(prepared.get("target_id") or parts[-1])
                            group_id = str(event.get_group_id() or "")
                            same_destination = len(parts) == 3 and (
                                event.get_platform_id() == parts[0]
                                and (
                                    parts[1] == "GroupMessage"
                                    and group_id == destination_id
                                    or parts[1] == "FriendMessage"
                                    and not group_id
                                    and str(event.get_sender_id()) == destination_id
                                )
                            )
                            if not same_destination:
                                raise ValueError("官方平台附件发送事件与目标会话不一致")
                        await event.send(chain)
                    elif not await self.context.send_message(session_id, chain):
                        raise RuntimeError("未找到目标平台")
                    item["delivered"] = True
                    item.pop("delivery_error", None)
                except Exception as e:
                    item["delivery_error"] = str(e)
                    all_sent = False
                    logger.warning(
                        "Failed to send %s attachment %s to %s: %s",
                        kind,
                        item.get("name"),
                        session_id,
                        e,
                    )
        return all_sent

    async def _send_wake_payloads(
        self, event: AstrMessageEvent, session_id: str, prepared: dict
    ) -> bool:
        """Send native merged records first, then standalone attachments."""

        target_type = str(prepared.get("target_type") or "GroupMessage")
        target_id = str(prepared.get("target_id") or "").strip()
        target_platform = str(prepared.get("target_platform") or "").strip()
        forwards_ok = await self._send_wake_forwards(
            target_type,
            target_id,
            target_platform,
            prepared,
        )
        attachments_ok = await self._send_wake_attachments(event, session_id, prepared)
        return forwards_ok and attachments_ok

    def _format_wake_attachment_summary(
        self, prepared: dict, *, delivered: bool | None
    ) -> str:
        """Describe attachment delivery results for the target LLM and tool caller.

        Args:
            prepared: Result returned by ``_prepare_wake_attachments``.
            delivered: Whether the visible target message was accepted. ``None``
                means delivery is queued until after the target LLM reply.

        Returns:
            A concise multiline attachment status description.
        """

        lines = []
        images = prepared.get("images", [])
        files = prepared.get("files", [])
        forwards = prepared.get("forwards", [])
        if images or files or forwards:
            if delivered is None:
                delivery_text = "将在本次回复发送完成后投递到目标会话"
            else:
                delivery_text = (
                    "已发送到目标会话" if delivered else "未能发送到目标会话"
                )
            lines.append(f"跨会话内容投递状态: {delivery_text}")
        if delivered is not False:
            for image in images:
                if image.get("standalone", True):
                    recognition_note = (
                        "，目标 LLM 使用首帧 PNG 识别" if image.get("is_gif") else ""
                    )
                    lines.append(
                        f"- 图片: {image['name']} ({image['size'] / 1024 / 1024:.2f} MB{recognition_note})"
                    )
                elif image.get("embedded"):
                    lines.append(f"- 合并记录内图片: {image['name']}")
            for file_info in files:
                if file_info.get("standalone", True):
                    lines.append(
                        f"- 文件: {file_info['name']}，{file_info['mime_type']} "
                        f"({file_info['size'] / 1024 / 1024:.2f} MB)"
                    )
                elif file_info.get("embedded"):
                    lines.append(f"- 合并记录内文件: {file_info['name']}")
            for forward in forwards:
                preview = str(forward.get("preview") or "").strip()
                lines.append(f"- 合并聊天记录: {forward.get('node_count', 0)} 个节点")
                if preview:
                    lines.append(f"  预览: {preview[:600]}")
        for warning in prepared.get("warnings", []):
            lines.append(f"- 内容准备警告: {self._wake_issue_text(warning)}")
        if delivered is False:
            for kind, items in (
                ("图片", images),
                ("文件", files),
                ("合并记录", forwards),
            ):
                for item in items:
                    name = item.get("name") or item.get("ref") or kind
                    if item.get("delivery_error"):
                        lines.append(
                            f"- {kind} {name} 发送失败：{item['delivery_error']}"
                        )
                    elif item.get("delivered"):
                        lines.append(f"- {kind} {name} 发送调用成功")
        return "\n".join(lines)

    def _cleanup_wake_snapshots(self, prepared: dict) -> None:
        cleanup_paths = list(prepared.get("cleanup_paths", []))
        prepared["cleanup_paths"] = []
        for cleanup_path in cleanup_paths:
            path = Path(cleanup_path)
            try:
                path.unlink(missing_ok=True)
            except OSError as e:
                logger.warning(f"清理跨会话附件快照失败 {path}: {e}")

    async def _reserve_wake_signature(self, signature: str) -> str:
        async with self._wake_signature_lock:
            now = time.time()
            expired = [
                item
                for item, timestamp in self._recent_wake_signatures.items()
                if now - timestamp >= WAKE_DEDUP_WINDOW_SECONDS
            ]
            for item in expired:
                self._recent_wake_signatures.pop(item, None)
            if signature in self._inflight_wake_signatures:
                return "inflight"
            if signature in self._recent_wake_signatures:
                return "recent"
            self._inflight_wake_signatures.add(signature)
            return "reserved"

    async def _release_wake_signature(self, signature: str) -> None:
        async with self._wake_signature_lock:
            self._inflight_wake_signatures.discard(signature)

    async def _commit_wake_signature(self, signature: str) -> None:
        async with self._wake_signature_lock:
            self._inflight_wake_signatures.discard(signature)
            self._recent_wake_signatures[signature] = time.time()

    def _effective_target_platform_id(
        self,
        event: AstrMessageEvent | None = None,
        target_platform: str | None = None,
    ) -> str:
        # 显式 target_platform > 与来源同类的 default_platform > 来源事件所在平台。
        kind = self._event_kind(event)
        platform_id = str(target_platform or "").strip()
        if (
            not platform_id
            and self.default_platform
            and self._platform_kind(self._get_platform_by_id(self.default_platform))
            == kind
        ):
            platform_id = self.default_platform
        if platform_id or not kind:
            return platform_id
        return str(event.get_platform_id() or "").strip()

    def _format_at_note(
        self, at_qqs: list[str] | None = None, at_all: bool = False
    ) -> str:
        mentions = []
        if at_all:
            mentions.append("@全体成员")
        mentions.extend([f"@{qq}" for qq in at_qqs or []])
        return ", ".join(mentions)

    def _build_message_chain(
        self,
        content: str = "",
        image_url: str | None = None,
        image_path: str | None = None,
        image_base64: str | None = None,
        at_qqs: list[str] | None = None,
        at_names: list[str] | None = None,
        at_all: bool = False,
    ) -> MessageChain:
        chain = MessageChain()
        if at_all:
            chain.at_all()
        at_names = at_names or []
        for idx, qq in enumerate(at_qqs or []):
            name = at_names[idx] if idx < len(at_names) else qq
            chain.at(name, qq)
        if content:
            chain.message(content)
        if image_url:
            chain.url_image(image_url.strip())
        if image_path:
            chain.file_image(image_path.strip())
        if image_base64:
            data = image_base64.strip()
            if data.startswith("data:image/") and "," in data:
                data = data.split(",", 1)[1]
            if data.startswith("base64://"):
                data = data.removeprefix("base64://")
            chain.base64_image(data)
        return chain

    def _build_bridge_history_pair(
        self,
        event: AstrMessageEvent,
        session_id: str,
        content: str,
        image_url: str | None = None,
        image_path: str | None = None,
        image_base64: str | None = None,
        at_qqs: list[str] | None = None,
        at_all: bool = False,
    ) -> tuple[dict, dict]:
        source_session = getattr(event, "session", None) or getattr(
            event, "unified_msg_origin", "未知会话"
        )
        source_platform = getattr(event, "get_platform_id", lambda: "未知平台")()
        source_sender = (
            getattr(event, "get_sender_name", lambda: None)()
            or getattr(event, "get_sender_id", lambda: None)()
            or "未知发送者"
        )
        image_notes = self._build_image_context_notes(
            image_url, image_path, image_base64
        )
        at_note = self._format_at_note(at_qqs, at_all)
        target_note = f"目标会话: {session_id}"
        if at_note:
            target_note += f"\n目标提及: {at_note}"
        image_note = ""
        if image_notes:
            image_note += "\n" + "\n".join(image_notes)
        bridge_text = (
            f"[跨会话转入]\n"
            f"来源会话: {source_session}\n"
            f"来源平台: {source_platform}\n"
            f"来源发送者: {source_sender}\n"
            f"{target_note}{image_note}\n"
            f"转发内容:\n{content or '[无文字内容]'}"
        )
        user_message = {
            "role": "user",
            "content": bridge_text,
        }
        assistant_message = {
            "role": "assistant",
            "content": (
                "我已收到这条来自其他会话的转述消息。"
                "后续如果当前会话有人回复，应把它理解为对上面这条转述内容的继续回应，而不是一条完全无上下文的新话题。"
            ),
        }
        return user_message, assistant_message

    def _is_synthetic_event(self, event: AstrMessageEvent | None) -> bool:
        if event is None:
            return False
        try:
            return bool(event.get_extra(SYNTHETIC_EVENT_EXTRA, False))
        except Exception:
            return False

    async def _resolve_qq_self_id(self, platform) -> str:
        bot = getattr(platform, "bot", None)
        caller = getattr(bot, "call_action", None)
        if callable(caller):
            try:
                info = await caller("get_login_info")
                if isinstance(info, dict):
                    data = (
                        info.get("data") if isinstance(info.get("data"), dict) else info
                    )
                    self_id = data.get("user_id") or data.get("self_id")
                    if self_id:
                        return str(self_id)
            except Exception as e:
                logger.debug(f"获取 QQ self_id 失败，使用平台 ID 兜底: {e}")

        try:
            platform_id = platform.meta().id
            if platform_id:
                return str(platform_id)
        except Exception:
            pass
        return str(self.default_platform or "")

    async def _persist_cross_context(
        self,
        event: AstrMessageEvent,
        session_id: str,
        content: str,
        image_url: str | None = None,
        image_path: str | None = None,
        image_base64: str | None = None,
        at_qqs: list[str] | None = None,
        at_all: bool = False,
    ) -> None:
        conv_mgr = getattr(self.context, "conversation_manager", None)
        if conv_mgr is None:
            logger.warning(
                "当前 Context 未提供 conversation_manager，跳过目标会话上下文注入"
            )
            return

        cid = await conv_mgr.get_curr_conversation_id(session_id)
        if not cid:
            parts = session_id.split(":", 2)
            platform_id = parts[0] if len(parts) >= 3 else None
            cid = await conv_mgr.new_conversation(session_id, platform_id=platform_id)

        user_message, assistant_message = self._build_bridge_history_pair(
            event,
            session_id,
            content,
            image_url,
            image_path,
            image_base64,
            at_qqs,
            at_all,
        )
        await conv_mgr.add_message_pair(cid, user_message, assistant_message)
        logger.info(
            f"已将跨会话转发内容写入目标上下文: session={session_id}, cid={cid}"
        )

    async def _safe_send(
        self,
        event: AstrMessageEvent,
        target_type: str,
        target_id: str,
        content: str = "",
        target_platform: str = None,
        image_url: str | None = None,
        image_path: str | None = None,
        image_base64: str | None = None,
        at_qqs=None,
        at_names=None,
        at_all: bool = False,
    ) -> str:
        original_event = event
        event = self._unwrap_message_event(event)
        if event is None:
            return (
                "发送失败：无法从工具上下文识别当前来源事件。"
                f"收到的对象类型：{self._describe_event_like(original_event)}。"
            )

        target_id = str(target_id).strip()
        content = str(content or "")
        image_url = str(image_url).strip() if image_url else None
        image_path = str(image_path).strip() if image_path else None
        image_base64 = str(image_base64).strip() if image_base64 else None
        at_qq_list = self._normalize_at_qqs(at_qqs)
        at_name_list = self._normalize_at_names(at_names)
        at_all_enabled = self._normalize_bool(at_all)

        error = self._validate_target(target_type, target_id, target_platform)
        if error:
            return error
        if (at_qq_list or at_all_enabled) and target_type != "GroupMessage":
            return "发送失败：at_qqs/at_all 仅支持 GroupMessage 目标。"
        if (
            not content
            and not image_url
            and not image_path
            and not image_base64
            and not at_qq_list
            and not at_all_enabled
        ):
            return "发送失败：content、image_url、image_path、image_base64、at_qqs、at_all 不能全部为空。"

        session_id = self._build_session_id(target_type, target_id, target_platform)
        if not session_id:
            return "发送失败：未配置默认平台 ID，请先配置 default_platform 或传入 target_platform。"

        try:
            chain = self._build_message_chain(
                content,
                image_url,
                image_path,
                image_base64,
                at_qq_list,
                at_name_list,
                at_all_enabled,
            )
        except Exception as e:
            return f"发送失败：构造消息链失败：{e}"

        sent = await self.context.send_message(session_id, chain)
        if not sent:
            return f"发送失败：未找到目标平台，session={session_id}"

        try:
            await self._persist_cross_context(
                event,
                session_id,
                content,
                image_url,
                image_path,
                image_base64,
                at_qq_list,
                at_all_enabled,
            )
        except Exception as e:
            logger.warning(f"消息已发出，但写入目标会话上下文失败: {e}")

        self._reset_no_share_count(event)
        return session_id

    async def _call_possible_async(self, method):
        result = method()
        if hasattr(result, "__await__"):
            result = await result
        return result

    async def _try_get_group_list(self, event: AstrMessageEvent | None = None):
        candidates = []

        if event is not None:
            bot = getattr(event, "bot", None)
            if bot is not None:
                candidates.append(getattr(bot, "get_group_list", None))

        candidates.extend(
            [
                getattr(self.context, "get_group_list", None),
                getattr(
                    getattr(self.context, "platform", None), "get_group_list", None
                ),
                getattr(
                    getattr(self.context, "provider", None), "get_group_list", None
                ),
                getattr(getattr(self.context, "adapter", None), "get_group_list", None),
                getattr(getattr(self.context, "client", None), "get_group_list", None),
            ]
        )

        for method in candidates:
            if not callable(method):
                continue
            try:
                result = await self._call_possible_async(method)
                if result is not None:
                    return result
            except Exception as e:
                logger.debug(f"尝试获取群列表失败: {e}")

        return None

    async def _try_get_friend_list(self, event: AstrMessageEvent | None = None):
        candidates = []

        if event is not None:
            bot = getattr(event, "bot", None)
            if bot is not None:
                candidates.append(getattr(bot, "get_friend_list", None))

        candidates.extend(
            [
                getattr(self.context, "get_friend_list", None),
                getattr(
                    getattr(self.context, "platform", None), "get_friend_list", None
                ),
                getattr(
                    getattr(self.context, "provider", None), "get_friend_list", None
                ),
                getattr(
                    getattr(self.context, "adapter", None), "get_friend_list", None
                ),
                getattr(getattr(self.context, "client", None), "get_friend_list", None),
            ]
        )

        for method in candidates:
            if not callable(method):
                continue
            try:
                result = await self._call_possible_async(method)
                if result is not None:
                    return result
            except Exception as e:
                logger.debug(f"尝试获取好友列表失败: {e}")

        return None

    def _get_platform_by_id(self, platform_id: str):
        platform_mgr = getattr(self.context, "platform_manager", None)
        platforms = getattr(platform_mgr, "platform_insts", []) or []
        for platform in platforms:
            try:
                if platform.meta().id == platform_id:
                    return platform
            except Exception:
                continue
        return None

    async def _call_platform_action(self, platform_id: str, action: str, **kwargs):
        platform = self._get_platform_by_id(platform_id)
        if platform is None:
            return None
        bot = getattr(platform, "bot", None)
        if bot is None:
            return None

        for caller in (
            getattr(bot, "call_action", None),
            getattr(getattr(bot, "api", None), "call_action", None),
        ):
            if not callable(caller):
                continue
            try:
                result = await caller(action, **kwargs)
                if (
                    isinstance(result, dict)
                    and "data" in result
                    and any(
                        key in result for key in ("retcode", "status", "msg", "wording")
                    )
                ):
                    return result.get("data")
                return result
            except Exception as e:
                logger.debug(f"调用平台动作 {action} 失败: {e}")
        return None

    async def _try_get_target_group_members(
        self,
        target_id: str,
        target_platform: str | None = None,
    ):
        platform_id = str(target_platform or self.default_platform).strip()
        if not platform_id:
            return None
        return await self._call_platform_action(
            platform_id,
            "get_group_member_list",
            group_id=int(target_id) if str(target_id).isdigit() else target_id,
            no_cache=True,
        )

    def _unwrap_list_data(self, data):
        if isinstance(data, dict):
            for key in ("data", "groups", "friends", "list", "result"):
                value = data.get(key)
                if isinstance(value, list):
                    return value
        return data

    def _format_group_list(self, group_data) -> str:
        if not group_data:
            return ""

        group_data = self._unwrap_list_data(group_data)

        if not isinstance(group_data, list):
            return f"已获取群列表信息，但数据结构暂不支持直接展示：{type(group_data).__name__}"

        if not group_data:
            return "当前群列表为空。"

        lines = []
        whitelist_set = set(self.group_whitelist)
        for item in group_data[:50]:
            if isinstance(item, dict):
                gid = (
                    item.get("group_id")
                    or item.get("group_code")
                    or item.get("id")
                    or "未知群号"
                )
                group_name = (
                    item.get("group_name")
                    or item.get("group_remark")
                    or item.get("name")
                    or "未知群名"
                )
                status = (
                    " [可转发]"
                    if not whitelist_set
                    else " [白名单可转发]"
                    if str(gid) in whitelist_set
                    else ""
                )
                lines.append(f"- {group_name} ({gid}){status}")
            else:
                lines.append(f"- {str(item)}")

        extra = ""
        if len(group_data) > 50:
            extra = f"\n仅展示前 50 项，共 {len(group_data)} 项。"

        return "Bot 当前可感知到的群列表：\n" + "\n".join(lines) + extra

    def _format_friend_list(self, friend_data) -> str:
        if not friend_data:
            return ""

        friend_data = self._unwrap_list_data(friend_data)

        if not isinstance(friend_data, list):
            return f"已获取好友信息，但数据结构暂不支持直接展示：{type(friend_data).__name__}"

        if not friend_data:
            return "当前好友列表为空。"

        lines = []
        for item in friend_data[:50]:
            if isinstance(item, dict):
                uid = (
                    item.get("user_id")
                    or item.get("uin")
                    or item.get("qq")
                    or item.get("id")
                    or "未知ID"
                )
                nickname = (
                    item.get("nickname")
                    or item.get("remark")
                    or item.get("card")
                    or item.get("name")
                    or "未知昵称"
                )
                if str(uid) == self.sister_qq:
                    mark = f" [{self.sister_title}/默认可转发]"
                elif self.enable_arbitrary_friend_targets:
                    mark = " [可转发]"
                else:
                    mark = ""
                lines.append(f"- {nickname} ({uid}){mark}")
            else:
                lines.append(f"- {str(item)}")

        extra = ""
        if len(friend_data) > 50:
            extra = f"\n仅展示前 50 项，共 {len(friend_data)} 项。"

        return "Bot 当前可感知到的好友列表：\n" + "\n".join(lines) + extra

    def _format_target_group_members(
        self, member_data, keyword: str = "", limit: int = 50
    ) -> str:
        if not member_data:
            return ""

        member_data = self._unwrap_list_data(member_data)
        if not isinstance(member_data, list):
            return f"已获取群成员信息，但数据结构暂不支持直接展示：{type(member_data).__name__}"
        if not member_data:
            return "目标群成员列表为空。"

        keyword = str(keyword or "").strip().lower()
        limit = max(1, min(int(limit or 50), 200))

        filtered = []
        for item in member_data:
            if not isinstance(item, dict):
                text = str(item)
                if not keyword or keyword in text.lower():
                    filtered.append(item)
                continue
            uid = str(
                item.get("user_id")
                or item.get("uin")
                or item.get("qq")
                or item.get("id")
                or ""
            )
            nickname = str(item.get("nickname") or item.get("name") or "")
            card = str(item.get("card") or item.get("card_name") or "")
            alias = card or nickname or "未知昵称"
            haystack = f"{uid} {nickname} {card}".lower()
            if not keyword or keyword in haystack:
                filtered.append({**item, "_uid": uid, "_alias": alias})

        if not filtered:
            return f"没有找到匹配 `{keyword}` 的目标群成员。"

        lines = []
        for item in filtered[:limit]:
            if isinstance(item, dict):
                uid = (
                    item.get("_uid")
                    or item.get("user_id")
                    or item.get("uin")
                    or item.get("qq")
                    or item.get("id")
                    or "未知ID"
                )
                alias = (
                    item.get("_alias")
                    or item.get("card")
                    or item.get("nickname")
                    or item.get("name")
                    or "未知昵称"
                )
                role = item.get("role") or ""
                role_note = f" [{role}]" if role else ""
                lines.append(f"- {alias} ({uid}){role_note}")
            else:
                lines.append(f"- {str(item)}")

        extra = ""
        if len(filtered) > limit:
            extra = f"\n仅展示前 {limit} 项，匹配 {len(filtered)} 项。"

        return "目标群成员列表：\n" + "\n".join(lines) + extra

    async def _load_official_contacts(self) -> None:
        """Load persisted groups, private contacts and per-group members once."""
        async with self._official_contact_lock:
            if self._official_contacts_loaded:
                return
            sessions, members = await self._official_contact_store.load()
            self._official_sessions.update(sessions)
            self._official_group_members.update(members)
            self._official_contacts_loaded = True

    @staticmethod
    def _official_field(value, key: str, default=None):
        """Read an official SDK field or the preserved raw dictionary.

        Args:
            value: SDK object or raw JSON object.
            key: Field name.
            default: Value returned when the field is absent.

        Returns:
            The field value, falling back to raw_data when SDK slots omit it.
        """
        if isinstance(value, dict):
            return value.get(key, default)
        result = getattr(value, key, None)
        if result is not None:
            return result
        raw_data = getattr(value, "raw_data", None)
        return raw_data.get(key, default) if isinstance(raw_data, dict) else default

    def _official_session(
        self, platform_id: str, target_type: str, target_id: str
    ) -> dict:
        session_id = self._build_session_id(target_type, target_id, platform_id)
        return self._official_sessions.setdefault(
            session_id,
            {
                "platform": platform_id,
                "type": target_type,
                "id": target_id,
                "name": "",
                "name_checked": False,
                "last_active": 0.0,
                "history_updated": 0.0,
                "has_history": False,
            },
        )

    async def _sync_official_sessions(self, event: AstrMessageEvent) -> None:
        """Merge saved QQ group/C2C session metadata into the known targets.

        Args:
            event: Source event identifying the exact QQ Official bot instance.
        """
        await self._load_official_contacts()
        platform_id = event.get_platform_id()
        if platform_id in self._official_history_synced:
            return
        conv_mgr = getattr(self.context, "conversation_manager", None)
        if conv_mgr is None:
            return

        try:
            getter = getattr(conv_mgr, "get_filtered_conversations", None)
            if callable(getter):
                conversations = []
                page, page_size = 1, 100
                while True:
                    batch, total = await getter(
                        page=page,
                        page_size=page_size,
                        platform_ids=[platform_id],
                        include_history=False,
                        group_by_session=True,
                        sort_by="updated_at",
                    )
                    conversations.extend(batch)
                    # Grouped pages may contain several conversations per UMO.
                    if not batch or page * page_size >= total:
                        break
                    page += 1
            else:
                getter = getattr(conv_mgr, "get_conversations", None)
                if not callable(getter):
                    return
                conversations = await getter(platform_id=platform_id)
        except Exception as error:
            logger.warning(
                "Failed to load saved QQ Official sessions for platform %s: %s",
                platform_id,
                error,
            )
            return

        umo_records = {}
        for conversation in conversations:
            try:
                session = MessageSession.from_str(conversation.user_id)
            except (AttributeError, TypeError, ValueError):
                continue
            if (
                conversation.platform_id != platform_id
                or session.platform_id != platform_id
                or session.message_type
                not in {MessageType.GROUP_MESSAGE, MessageType.FRIEND_MESSAGE}
            ):
                continue
            target_id = session.session_id
            member_id = ""
            if session.message_type == MessageType.GROUP_MESSAGE:
                prefix, separator, _ = target_id.rpartition("_")
                if separator and re.fullmatch(r"[0-9A-Fa-f]{32}", prefix):
                    member_id = prefix
                target_id = target_id.rsplit("_", 1)[-1]
            # Guild channels/DMs also use these message types, but numeric IDs
            # are not QQ group or C2C OpenIDs.
            if target_id.isdecimal() or not re.fullmatch(r"[0-9A-Fa-f]{32}", target_id):
                continue
            record = self._official_session(
                platform_id, session.message_type.value, target_id
            )
            record["has_history"] = True
            # A conversation update is not a newly received QQ message.
            record["history_updated"] = max(
                record.get("history_updated", 0.0),
                float(conversation.updated_at or conversation.created_at or 0),
            )
            if member_id:
                group_session = self._build_session_id(
                    "GroupMessage", target_id, platform_id
                )
                # Isolated UMO metadata identifies a member, but not their name.
                self._official_group_members.setdefault(group_session, {}).setdefault(
                    member_id,
                    {"id": member_id, "nickname": "", "last_active": 0.0},
                )
            umo_records[conversation.user_id] = record

        await self._official_contact_store.save(
            {
                key: value
                for key, value in self._official_sessions.items()
                if value["platform"] == platform_id
            },
            {
                key: value
                for key, value in self._official_group_members.items()
                if key.startswith(f"{platform_id}:GroupMessage:")
            },
        )
        self._official_history_synced.add(platform_id)
        alias_getter = getattr(getattr(conv_mgr, "db", None), "get_umo_aliases", None)
        if not umo_records or not callable(alias_getter):
            return
        try:
            aliases = await alias_getter(umos=list(umo_records))
            alias_map = {alias.umo: alias for alias in aliases}
        except Exception as error:
            logger.debug("Failed to load saved QQ Official session names: %s", error)
            return
        for umo, record in umo_records.items():
            alias = alias_map.get(umo)
            if alias is not None and not record["name"]:
                # Dialogue titles describe the conversation, not the contact.
                record["name"] = (
                    str(alias.user_alias or "").strip()
                    or str(alias.auto_name or "").strip()
                )
        await self._official_contact_store.save(
            {
                self._build_session_id(
                    record["type"], record["id"], platform_id
                ): record
                for record in umo_records.values()
            }
        )

    async def _ensure_official_group_name(self, client, record: dict) -> None:
        """Fill a group name via ``GET /v2/groups/{group_openid}/info`` once per run."""

        if record["name"] or record["name_checked"]:
            return
        record["name_checked"] = True
        # botpy 导入时会改 root logging，只在官方平台已加载时按需导入。
        from botpy.http import Route

        try:
            payload = await client.api._http.request(
                Route(
                    "GET",
                    "/v2/groups/{group_openid}/info",
                    group_openid=record["id"],
                )
            )
        except Exception as e:
            logger.debug(f"获取 QQ 官方群 {record['id']} 信息失败: {e}")
            return
        if isinstance(payload, dict):
            record["name"] = str(payload.get("group_name") or "")

    @staticmethod
    def _format_elapsed(timestamp: float) -> str:
        if not timestamp:
            return "尚未收到消息"
        seconds = int(time.time() - timestamp)
        if seconds < 60:
            return "刚刚活跃"
        if seconds < 3600:
            return f"{seconds // 60} 分钟前活跃"
        return f"{seconds // 3600} 小时前活跃"

    async def _format_official_groups(self, event: AstrMessageEvent) -> str:
        await self._sync_official_sessions(event)
        platform_id = event.get_platform_id()
        whitelist = set(self.official_group_whitelist)
        policy_tip = (
            "当前仅允许群白名单内的群跨会话转发和唤醒。"
            if whitelist
            else "当前群白名单为空，允许所有群。"
        )
        for group_id in self.official_group_whitelist:
            self._official_session(platform_id, "GroupMessage", group_id)
        records = [
            record
            for record in self._official_sessions.values()
            if record["platform"] == platform_id and record["type"] == "GroupMessage"
        ]
        if not records:
            return "QQ 官方机器人暂未发现已知群聊。" + policy_tip

        lines = [
            "QQ 官方机器人已知群列表（插件持久通讯录，历史会话及白名单补充；成员可用 get_target_group_members 查询；"
            "target_id 填 group_openid）：",
            policy_tip,
        ]
        records.sort(
            key=lambda item: max(item["last_active"], item.get("history_updated", 0.0)),
            reverse=True,
        )
        total = len(records)
        records = records[:50]
        await asyncio.gather(
            *(self._ensure_official_group_name(event.bot, record) for record in records)
        )
        await self._official_contact_store.save(
            {
                self._build_session_id(
                    "GroupMessage", record["id"], platform_id
                ): record
                for record in records
            }
        )
        for record in records:
            status = (
                " [可转发]"
                if not whitelist
                else " [白名单可转发]"
                if record["id"] in whitelist
                else ""
            )
            activity = (
                self._format_elapsed(record["last_active"])
                if record["last_active"] or not record.get("has_history")
                else "已有历史会话"
            )
            lines.append(
                f"- {record['name'] or '未知群名'} ({record['id']}){status}，{activity}，"
                f"已知成员 {len(self._official_group_members.get(self._build_session_id('GroupMessage', record['id'], platform_id), {}))} 人"
            )
        if total > 50:
            lines.append(f"仅展示前 50 项，共 {total} 个群。")
        return "\n".join(lines)

    async def _format_official_friends(self, event: AstrMessageEvent) -> str:
        await self._sync_official_sessions(event)
        platform_id = event.get_platform_id()
        if self.official_sister_openid:
            self._official_session(
                platform_id, "FriendMessage", self.official_sister_openid
            )
        records = [
            record
            for record in self._official_sessions.values()
            if record["platform"] == platform_id and record["type"] == "FriendMessage"
        ]
        if not records:
            return "QQ 官方机器人暂无已知好友／私聊对象，且未配置 official_sister_openid；收到真实私聊后会持久记录。"

        lines = [
            "QQ 官方机器人已知好友／私聊对象（插件持久通讯录，历史会话及默认私聊对象补充；"
            "target_id 填 user_openid；群成员记录不代表可私聊）："
        ]
        records.sort(
            key=lambda item: max(item["last_active"], item.get("history_updated", 0.0)),
            reverse=True,
        )
        await self._official_contact_store.save(
            {
                self._build_session_id(
                    "FriendMessage", record["id"], platform_id
                ): record
                for record in records[:50]
            }
        )
        for record in records[:50]:
            if record["id"] == self.official_sister_openid:
                mark = f" [{self.sister_title}/默认可转发]"
            elif self.enable_arbitrary_friend_targets:
                mark = " [可转发]"
            else:
                mark = ""
            activity = (
                self._format_elapsed(record["last_active"])
                if record["last_active"] or not record.get("has_history")
                else "已有历史会话"
            )
            lines.append(
                f"- {record['name'] or '未知昵称'} ({record['id']}){mark}，{activity}"
            )
        if len(records) > 50:
            lines.append(f"仅展示前 50 项，共 {len(records)} 个私聊对象。")
        return "\n".join(lines)

    def _build_guarantee_prompt(self, count: int, kind: str) -> str:
        _, sister_id, _ = self._target_policy(kind)
        target_hint = (
            f"你可以优先考虑联系{self.sister_title}({sister_id})的私聊会话，"
            "也可以选择与内容和关系更匹配、允许转发的群聊或好友会话。"
            if sister_id
            else "请选择与内容和关系匹配、允许转发的群聊或好友会话。"
        )
        forward_hint = (
            ""
            if kind == "official"
            else "如果要保留聊天记录形式，可选择提示中的 forward_1，或把多个 message_* 整理到 forward_refs；"
        )
        return (
            "[插件临时上下文｜非用户原话]\n"
            "以下内容仅用于帮助你自主判断，不代表当前用户提出了转发要求，"
            "也不要向用户复述本段内容。\n"
            "[主动社交提醒]\n"
            f"当前会话已经连续 {count} 次 LLM 请求没有发起跨会话行动。"
            "请回顾近期对话中是否出现了值得分享的趣事、吐槽、告状、请求转达、"
            "邀请他人回应，或适合发送的图片、文件和合并聊天记录。"
            "如果符合你的人设、关系和当下语境，可以主动调用 `wake_qq_session_task`，"
            "不必等待用户明确说出“转发”“告诉她”或“发过去”。"
            f"{target_hint}"
            f"{forward_hint}"
            "请在 task 中写清目标会话里的你应如何自然表达和处理；"
            "如果确实没有值得分享的内容，正常回复即可，不要提及这条内部提醒。"
        )

    def _build_target_task_text(self, task_payload: dict) -> str:
        requester_id = str(task_payload.get("requester_id") or "").strip()
        requester_name = str(task_payload.get("requester_name") or requester_id).strip()
        source_session = str(task_payload.get("source_session") or "").strip()
        source_message = str(task_payload.get("source_message") or "").strip()
        task = str(task_payload.get("task") or "").strip()
        attachment_summary = str(task_payload.get("attachment_summary") or "").strip()

        if self.max_source_message_chars <= 0:
            source_message = ""
        elif len(source_message) > self.max_source_message_chars:
            source_message = (
                source_message[: self.max_source_message_chars] + "\n[原始消息已截断]"
            )

        lines = [
            "[跨会话行动]",
            f"当前执行会话: {task_payload.get('target_session', '')}",
            f"来源会话: {source_session}",
            f"固定回传会话: {task_payload.get('return_session') or source_session}",
            f"请求者: {requester_name}({requester_id})"
            if requester_id
            else f"请求者: {requester_name}",
        ]
        if source_message:
            lines.extend(["原始消息:", source_message])
        if attachment_summary:
            lines.extend(["附件信息:", attachment_summary])
        return_to_source = bool(task_payload.get("return_to_source"))
        if return_to_source:
            lines.extend(
                [
                    "回传任务规则:",
                    "当前会话是执行和取材位置，最终收件人是上面固定的回传会话。",
                    "需要以前的图片或文件时，用 get_qq_session_messages 读取实际 QQ 原消息，取得 image_N/file_N 短引用。",
                    "完成后必须用 reply_qq_session_task 回传实际文字或选中的原图、文件；该工具已经固定收件地址，无需填写群号或好友号。",
                    "本次携带的附件仅作为任务资料，不会自动公开到当前会话；若需回传，请明确选择对应短引用。",
                    "不要在当前会话发布最终结果，不要把图片描述当成原图，不要再次唤醒来源会话代替真实发送。",
                    "只有回传工具成功才能说发送调用成功；失败或只有任务提交信息时不得声称图片、文件已发送。",
                ]
            )
        elif task_payload.get("has_pending_attachments") or task_payload.get(
            "has_pending_forwards"
        ):
            lines.extend(
                [
                    "跨会话内容执行规则:",
                    "插件已经锁定本次选中的图片、文件和合并聊天记录，会在你的文字回复发送完成后自动投递。",
                    "合并聊天记录会以 QQ 原生可展开卡片发送；不要自行重组、搜索、替换、补发，也不要调用其他发送工具重复投递。",
                    "你只需完成文字、At、群管理等其余行动；如果任务明确要求只发送选中的内容且不要文字，可以保持最终回复为空。",
                ]
            )
        lines.extend(
            [
                "行动目标:",
                task,
                "请结合当前目标会话的人设、关系和历史自然完成行动。",
                (
                    "通过固定回传工具发送结果，不要复述内部说明，也不要只回复任务已收到。"
                    if return_to_source
                    else "直接在当前会话中说话或调用工具；要把结果发回来源时用 reply_qq_session_task。不要复述内部说明，也不要只回复任务已收到。"
                ),
            ]
        )
        return "\n".join(lines)

    def _attach_official_raw_message(
        self,
        platform,
        message: AstrBotMessage,
        target_type: str,
        target_id: str,
        requester_id: str,
    ) -> None:
        """Give a synthetic event the botpy source the QQ Official adapter replies to.

        QQ 官方适配器只认 botpy 消息对象。跨会话消息一律主动推送：单聊不带 msg_id；
        群聊发送会原样带上 msg_id，保留合成 ID，由适配器在被动回复失败后去掉它改走主动推送。
        """

        # botpy 导入时会改 root logging，只在官方平台已加载时按需导入。
        import botpy.message

        if target_type == "FriendMessage":
            message.message_id = None

        data = {"id": message.message_id, "content": message.message_str}
        if target_type == "GroupMessage":
            data["group_openid"] = target_id
            data["author"] = {"member_openid": requester_id}
            message.raw_message = botpy.message.GroupMessage(
                platform.client.api, None, data
            )
        else:
            data["author"] = {"user_openid": target_id}
            message.raw_message = botpy.message.C2CMessage(
                platform.client.api, None, data
            )

    @staticmethod
    def _track_official_delivery(target_event) -> asyncio.Future:
        """Resolve with the first send error of a synthetic QQ Official event, or None.

        AstrBot 发送失败只会记日志，这里接住适配器的发送入口，让唤醒工具能把 QQ 返回的原因交给 Bot。
        """

        delivery = asyncio.get_running_loop().create_future()
        post_send = target_event._post_send

        async def tracked_post_send(*args, **kwargs):
            try:
                ret = await post_send(*args, **kwargs)
            except Exception as e:
                if not delivery.done():
                    delivery.set_result(e)
                raise
            if not delivery.done():
                delivery.set_result(None)
            return ret

        target_event._post_send = tracked_post_send
        return delivery

    async def _build_qq_task_wake_event(
        self,
        platform,
        task_payload: dict,
        wake_images_base64: list[str] | None = None,
    ) -> AstrMessageEvent:
        """Build a synthetic QQ event for the delegated target session.

        Args:
            platform: Target QQ platform instance.
            task_payload: Source and task metadata exposed to the target LLM.
            wake_images_base64: One-shot images available to the target LLM.

        Returns:
            The synthetic target-session message event.
        """

        target_id = str(task_payload.get("target_id") or "").strip()
        target_type = self._normalize_target_type_name(
            task_payload.get("target_type"), "GroupMessage"
        )
        requester_id = str(task_payload.get("requester_id") or "").strip()
        requester_name = str(
            task_payload.get("requester_name") or requester_id or "跨会话任务"
        ).strip()
        is_official = self._platform_kind(platform) == "official"
        self_id = (
            "qq_official" if is_official else await self._resolve_qq_self_id(platform)
        )
        task_text = self._build_target_task_text(task_payload)

        message = AstrBotMessage()
        message.self_id = self_id
        message.message_id = f"gossip-task-{uuid.uuid4().hex}"
        message.timestamp = int(time.time())
        message.raw_message = None
        message.message_str = task_text
        message.message = []
        if target_type == "GroupMessage" and self_id:
            message.message.append(At(qq=self_id, name=""))
        message.message.append(Plain(task_text))
        for image_base64 in wake_images_base64 or []:
            if isinstance(image_base64, str) and image_base64:
                message.message.append(Image.fromBase64(image_base64))
        if target_type == "GroupMessage":
            message.type = MessageType.GROUP_MESSAGE
            message.group_id = target_id
            message.group = Group(group_id=target_id)
            message.sender = MessageMember(
                user_id=requester_id, nickname=requester_name
            )
        else:
            message.type = MessageType.FRIEND_MESSAGE
            message.group = None
            # Private-session routing is derived from the synthetic sender ID.
            # The original requester remains available in DELEGATED_TASK_EXTRA.
            message.sender = MessageMember(user_id=target_id, nickname=target_id)
        message.session_id = target_id
        if is_official:
            self._attach_official_raw_message(
                platform, message, target_type, target_id, requester_id
            )

        target_event = platform.create_event(message)
        target_event.set_extra(SYNTHETIC_EVENT_EXTRA, True)
        target_event.set_extra(DELEGATED_TASK_EXTRA, task_payload)
        target_event.set_extra(
            "gossip_sharer_source_session", task_payload.get("source_session")
        )
        target_event.set_extra(
            "gossip_sharer_target_session", task_payload.get("target_session")
        )
        target_event.is_wake = True
        target_event.is_at_or_wake_command = True
        if task_payload.get("return_to_source"):
            # Keep output buffered until the reply route has been enforced.
            target_event.set_extra("enable_streaming", False)

            async def route_task_send(message: MessageChain) -> None:
                # Tools can send media before the agent-completion hook runs.
                await self._return_task_output(
                    target_event, message, final=hasattr(message, "result_content_type")
                )

            target_event.send = route_task_send
        return target_event

    async def _safe_wake_qq_session_task(
        self,
        event: AstrMessageEvent,
        target_id: str,
        task: str,
        target_type: str = "GroupMessage",
        target_platform: str | None = None,
        image_refs=None,
        file_refs=None,
        forward_refs=None,
        return_to_source: bool = False,
    ) -> str:
        if not self.enable_target_session_tasks:
            return "唤醒失败：目标会话任务唤醒工具未启用。"

        original_event = event
        event = self._unwrap_message_event(event)
        if event is None:
            return (
                "唤醒失败：无法从工具上下文识别当前来源事件。"
                f"收到的对象类型：{self._describe_event_like(original_event)}。"
            )

        try:
            if not self._event_kind(event):
                return (
                    "唤醒失败：目标会话任务当前只支持 QQ OneBot(aiocqhttp) 与 QQ 官方机器人来源事件，"
                    f"实际来源平台为 {event.get_platform_name()}。"
                )
        except Exception:
            return "唤醒失败：无法识别当前来源平台。"

        requester_id, requester_name = self._get_effective_requester(event)
        if not requester_id:
            return "唤醒失败：无法识别请求者 QQ。"

        target_type = self._normalize_target_type_name(target_type, "GroupMessage")
        target_id = str(target_id or "").strip()
        task = str(task or "").strip()
        platform_id = self._effective_target_platform_id(event, target_platform)
        if not task:
            return "唤醒失败：task 不能为空。"
        if not platform_id:
            return "唤醒失败：未配置默认平台 ID，也无法从当前 QQ 事件推断目标平台。"
        if target_type not in ("GroupMessage", "FriendMessage"):
            return "唤醒失败：target_type 只允许为 FriendMessage 或 GroupMessage。"

        error = self._validate_target(target_type, target_id, platform_id)
        if error:
            return error.replace("发送失败：", "唤醒失败：", 1)

        session_id = self._build_session_id(target_type, target_id, platform_id)
        if not session_id:
            return "唤醒失败：无法构造目标会话。"

        current_session = self._event_key(event)
        current_parts = current_session.split(":", 2)
        current_target = str(
            getattr(event, "get_group_id", lambda: "")()
            if target_type == "GroupMessage"
            else event.get_sender_id()
        )
        if session_id == current_session or (
            len(current_parts) == 3
            and platform_id == current_parts[0]
            and target_type == current_parts[1]
            and target_id == current_target
        ):
            return (
                "唤醒失败：当前已经在该会话，不能再次唤醒自身。"
                "请直接处理；发送原图或文件用 reply_qq_session_task，读取历史用 get_qq_session_messages。"
            )
        delegated = self._get_delegated_task_payload(event)
        try:
            return_session, return_type, return_id, return_platform = (
                self._task_return_route(event, validate=False)
            )
        except ValueError as e:
            return f"唤醒失败：{e}"
        if delegated and session_id == return_session:
            return (
                "唤醒失败：该目标就是任务的固定回传会话。"
                "请用 reply_qq_session_task 直接发送实际结果，不要再次唤醒收件人。"
            )
        return_to_source = self._normalize_bool(return_to_source) or bool(
            delegated.get("return_to_source")
        )
        if return_to_source:
            error = self._validate_target(return_type, return_id, return_platform)
            if error:
                return f"唤醒失败：回传目标不可用：{error.removeprefix('发送失败：')}"

        platform = self._get_platform_by_id(platform_id)
        if platform is None:
            return f"唤醒失败：未找到目标平台 {platform_id}。"
        try:
            platform_meta = platform.meta()
        except Exception:
            return "唤醒失败：无法读取目标平台信息。"
        kind = self._event_kind(event)
        if self._adapter_kind(platform_meta.name) != kind:
            return (
                "唤醒失败：目标平台与来源平台不是同一类 QQ 适配器，"
                f"OneBot 与 QQ 官方机器人之间不互相投递，实际目标平台为 {platform_meta.name}。"
            )
        if kind == "official" and self._normalize_attachment_refs(forward_refs):
            return "唤醒失败：QQ 官方机器人不支持合并聊天记录，请去掉 forward_refs 后重试。"

        # Attachment spelling cannot bypass deduplication; the reply route can differ.
        reply_key = return_session if return_to_source else ""
        wake_signature = f"{requester_id}|{session_id}|{reply_key}|{task}"
        reservation = await self._reserve_wake_signature(wake_signature)
        if reservation != "reserved":
            logger.info(
                f"命中唤醒幂等状态({reservation})，跳过重复唤醒: "
                f"requester={requester_id}, target={session_id}, task={task}"
            )
            if reservation == "inflight":
                return (
                    "本次唤醒正在准备或提交，请勿重复调用，等待处理完成："
                    f"{session_id} <- {task}"
                )
            return (
                "本次唤醒刚刚已提交并锁定投递，请勿重复调用，等待投递完成："
                f"{session_id} <- {task}"
            )

        prepared = None
        try:
            prepared = await self._prepare_wake_attachments(
                event,
                image_refs,
                file_refs,
            )
            forward_prepared = await self._prepare_wake_forwards(
                event,
                platform_id,
                forward_refs,
                prepared,
            )
        except Exception as e:
            if isinstance(prepared, dict):
                self._cleanup_wake_snapshots(prepared)
            await self._release_wake_signature(wake_signature)
            logger.warning(f"准备跨会话内容时发生未处理异常: {e}", exc_info=True)
            return f"唤醒失败：内容准备失败，目标会话未提交：{e}"

        prepared["forwards"] = forward_prepared.get("forwards", [])
        prepared["fatal_failures"].extend(forward_prepared.get("fatal_failures", []))
        prepared["warnings"].extend(forward_prepared.get("warnings", []))
        if prepared["fatal_failures"]:
            failure_text = "；".join(
                self._wake_issue_text(issue) for issue in prepared["fatal_failures"]
            )
            self._cleanup_wake_snapshots(prepared)
            await self._release_wake_signature(wake_signature)
            logger.warning(f"跨会话内容准备失败，未提交目标事件: {failure_text}")
            return f"唤醒失败：内容准备失败，目标会话未提交：{failure_text}"

        prepared["target_type"] = target_type
        prepared["target_id"] = target_id
        prepared["target_platform"] = platform_id
        attachment_summary = self._format_wake_attachment_summary(
            prepared, delivered=None
        )
        if return_to_source and attachment_summary:
            attachment_summary = attachment_summary.replace(
                "将在本次回复发送完成后投递到目标会话",
                "仅提供给目标任务使用；是否回传由 reply_qq_session_task 明确选择",
            )
        task_payload = {
            "target_session": session_id,
            "target_type": target_type,
            "target_id": target_id,
            "target_platform": platform_id,
            "task": task,
            "requester_id": requester_id,
            "requester_name": requester_name,
            "source_session": self._event_key(event),
            "source_platform": getattr(event, "get_platform_id", lambda: "")(),
            "source_message": getattr(event, "get_message_str", lambda: "")(),
            "return_session": return_session,
            "return_target_type": return_type,
            "return_target_id": return_id,
            "return_platform": return_platform,
            "return_to_source": return_to_source,
            "attachment_summary": attachment_summary,
            "has_pending_attachments": bool(prepared["images"] or prepared["files"]),
            "has_pending_forwards": bool(prepared["forwards"]),
            "origin": "gossip_sharer",
        }

        try:
            target_event = await self._build_qq_task_wake_event(
                platform,
                task_payload,
                [
                    image["llm_base64"]
                    for image in prepared["images"]
                    if image.get("llm_base64")
                ],
            )
            target_event.set_extra(PENDING_WAKE_ATTACHMENTS_EXTRA, prepared)
            self._seed_wake_attachment_registry(target_event, prepared)
            delivery = (
                self._track_official_delivery(target_event)
                if kind == "official" and not return_to_source
                else None
            )
            platform.commit_event(target_event)
            await self._commit_wake_signature(wake_signature)
        except Exception as e:
            self._cleanup_wake_snapshots(prepared)
            await self._release_wake_signature(wake_signature)
            logger.warning(f"投递目标 QQ 会话 LLM 唤醒事件失败: {e}", exc_info=True)
            return f"唤醒失败：投递目标 QQ 会话 LLM 唤醒事件失败：{e}"

        logger.info(
            f"已投递目标 QQ 会话 LLM 唤醒事件: target={session_id}, "
            f"requester={requester_id}, task={task}, "
            f"forward_nodes={sum(item.get('node_count', 0) for item in prepared['forwards'])}"
        )
        result = f"任务已提交：{session_id} <- {task}。等待目标执行，尚未确认内容发送。"
        if return_to_source:
            result += f"\n结果固定回传至：{return_session}。"
        if attachment_summary:
            result += f"\n{attachment_summary}"
        if delivery is not None:
            try:
                error = await asyncio.wait_for(
                    delivery, OFFICIAL_DELIVERY_TIMEOUT_SECONDS
                )
            except asyncio.TimeoutError:
                result += "\n目标会话暂未发出回复，还不能确认对方是否收到。"
            else:
                if error:
                    return f"唤醒失败：目标会话的回复没有发出去，QQ 返回：{error}"
        self._reset_no_share_count(event)
        return result

    @filter.llm_tool("reply_qq_session_task")
    async def reply_qq_session_task(
        self,
        event: AstrMessageEvent,
        content: str = "",
        image_refs: list[str] = None,
        file_refs: list[str] = None,
        forward_refs: list[str] = None,
    ) -> str:
        """Send actual task results to the fixed original conversation.

        Use this tool to return a delegated task's result, rather than waking its
        requester again. In an ordinary conversation it sends to that current
        conversation, so history attachments can be fetched and sent directly.
        The recipient is fixed by the host; do not guess a group or friend ID.
        Include actual attachment references when sending images or files. Text
        descriptions do not send the attachments. Repeating the same selection
        retries only attachments whose send calls have not succeeded.

        Args:
            content (str): Optional result text, sent after the selected attachments.
            image_refs (list[string]): Original image references from the attachment catalog or
                get_qq_session_messages. Use image_N; never guess old temp paths.
            file_refs (list[string]): File references or allowed local files. An image_N reference
                is also accepted here to deliver the original image as a QQ file.
            forward_refs (list[string]): Existing forward_N or message_N references to return
                as an expandable OneBot merged record.

        Returns:
            Send-call results for the fixed destination, or an explicit failure.
        """

        event = self._unwrap_message_event(event)
        if event is None or not self._event_kind(event):
            return "回传失败：无法识别当前 QQ 会话。"
        content = str(content or "").strip()
        image_refs = self._normalize_attachment_refs(image_refs)
        file_refs = self._normalize_attachment_refs(file_refs)
        forward_refs = self._normalize_attachment_refs(forward_refs)
        if not (content or image_refs or file_refs or forward_refs):
            return "回传失败：没有选择实际文字、图片、文件或合并记录。"
        try:
            session_id, target_type, target_id, platform_id = self._task_return_route(
                event
            )
        except ValueError as e:
            return f"回传失败：{e}"
        if self._event_kind(event) == "official" and forward_refs:
            return "回传失败：QQ 官方机器人不支持合并聊天记录。"
        if event.get_extra(TASK_RESULT_SENDING_EXTRA, False):
            return "结果正在发送，请等待本次调用完成，不要重复发送。"

        request_key = json.dumps(
            [session_id, content, image_refs, file_refs, forward_refs],
            ensure_ascii=False,
        )
        previous = event.get_extra(TASK_RESULT_EXTRA, {})
        if not isinstance(previous, dict) or previous.get("request_key") != request_key:
            previous = {}
        if previous.get("complete"):
            return previous["message"]

        event.set_extra(TASK_RESULT_SENDING_EXTRA, True)
        prepared = None
        state = {
            "request_key": request_key,
            "session_id": session_id,
            "complete": False,
        }
        event.set_extra(TASK_RESULT_EXTRA, state)
        try:
            prepared = await self._prepare_wake_attachments(
                event, image_refs, file_refs
            )
            forward_prepared = await self._prepare_wake_forwards(
                event, platform_id, forward_refs, prepared
            )
            prepared["forwards"] = forward_prepared.get("forwards", [])
            prepared["fatal_failures"].extend(
                forward_prepared.get("fatal_failures", [])
            )
            prepared["warnings"].extend(forward_prepared.get("warnings", []))
            if prepared["fatal_failures"]:
                failures = "；".join(
                    self._wake_issue_text(issue) for issue in prepared["fatal_failures"]
                )
                state["message"] = f"回传失败：内容准备失败，本次未发送：{failures}"
                return state["message"]
            prepared.update(
                target_type=target_type,
                target_id=target_id,
                target_platform=platform_id,
            )
            old_prepared = previous.get("prepared", {})
            for kind in ("images", "files", "forwards"):
                for index, item in enumerate(prepared.get(kind, [])):
                    old_items = old_prepared.get(kind, [])
                    if index < len(old_items) and old_items[index].get("delivered"):
                        item["delivered"] = True
            state["prepared"] = prepared

            delivery_event = event
            if (
                self._event_kind(event) == "official"
                and self._event_key(event) != session_id
            ):
                requester_id, requester_name = self._get_effective_requester(event)
                delivery_event = await self._build_qq_task_wake_event(
                    self._get_platform_by_id(platform_id),
                    {
                        "target_session": session_id,
                        "target_type": target_type,
                        "target_id": target_id,
                        "target_platform": platform_id,
                        "source_session": self._event_key(event),
                        "requester_id": requester_id,
                        "requester_name": requester_name,
                        "task": content or "发送所选附件",
                    },
                )
            if not await self._send_wake_payloads(delivery_event, session_id, prepared):
                state["message"] = (
                    "回传失败：部分或全部内容未能发送；已成功的附件不会重复发送。\n"
                    + self._format_wake_attachment_summary(prepared, delivered=False)
                )
                return state["message"]
            if content and not previous.get("content_sent"):
                chain = MessageChain().message(content)
                if self._event_kind(delivery_event) == "official":
                    await delivery_event.send(chain)
                elif not await self.context.send_message(session_id, chain):
                    raise RuntimeError("未找到回传目标平台")
            state["content_sent"] = bool(content)
            counts = [
                sum(item.get("standalone", True) for item in prepared.get(kind, []))
                for kind in ("images", "files")
            ]
            state["message"] = (
                f"结果发送调用成功：{session_id}；图片 {counts[0]}，文件 {counts[1]}，"
                f"合并记录 {len(prepared['forwards'])}。"
                "这是实际发送调用的结果，不代表对方已阅读。"
            )
            state["complete"] = True
            self._reset_no_share_count(event)
            if session_id != self._event_key(event):
                try:
                    history_text = content
                    if any(counts) or prepared["forwards"]:
                        history_text += (
                            f"\n[已发送附件：图片 {counts[0]}，文件 {counts[1]}，"
                            f"合并记录 {len(prepared['forwards'])}]"
                        )
                    await self._persist_cross_context(event, session_id, history_text)
                except Exception as e:
                    logger.warning(
                        "Result sent, but reply history could not be saved: %s", e
                    )
            return state["message"]
        except Exception as e:
            details = (
                self._format_wake_attachment_summary(prepared, delivered=False)
                if prepared
                else ""
            )
            state["message"] = f"回传失败：{e}" + (f"\n{details}" if details else "")
            logger.warning("Failed to return QQ task result to %s: %s", session_id, e)
            return state["message"]
        finally:
            event.set_extra(TASK_RESULT_SENDING_EXTRA, False)
            if isinstance(prepared, dict):
                self._cleanup_wake_snapshots(prepared)

    async def _return_task_output(
        self, event: AstrMessageEvent, message: MessageChain, *, final: bool = False
    ) -> None:
        """Route task output, including direct tool media, to its original session.

        Args:
            event: Return-mode task event whose visible output is being handled.
            message: Result text and original media produced by the target agent.
            final: Whether this is the final reply after any direct tool outputs.
        """

        message_type = getattr(message, "type", "")
        if message_type in {"tool_call", "reasoning", "agent_stats"}:
            return
        components = list(getattr(message, "chain", []) or [])
        has_media = any(isinstance(component, Image | File) for component in components)
        if not final and not has_media and message_type != "tool_direct_result":
            return
        previous = event.get_extra(TASK_RESULT_EXTRA, {})
        if (
            final
            and not has_media
            and isinstance(previous, dict)
            and previous.get("complete")
        ):
            return
        registry = self._ensure_attachment_registry(event)
        texts = []
        image_refs = []
        file_refs = []
        for component in components:
            if isinstance(component, Plain):
                texts.append(component.text)
                continue
            if not isinstance(component, Image | File):
                # Group-specific At and Reply components do not belong in the reply.
                continue
            kind = "image" if isinstance(component, Image) else "file"
            if kind == "image":
                raw_value = (
                    getattr(component, "path", None)
                    or getattr(component, "url", None)
                    or getattr(component, "file", None)
                )
            else:
                raw_value = getattr(component, "file_", None) or getattr(
                    component, "url", None
                )
            raw_ref = str(raw_value or "").strip()
            entry = next(
                (
                    item
                    for item in registry.values()
                    if item.get("kind") == kind
                    and (
                        item.get("component") is component
                        or (raw_ref and item.get("raw_ref") == raw_ref)
                        or (
                            kind == "image"
                            and raw_ref.startswith("base64://")
                            and item.get("snapshot_base64")
                            == raw_ref.removeprefix("base64://")
                        )
                    )
                ),
                None,
            )
            if entry is None and raw_ref and len(raw_ref) <= 2048:
                entry = self._find_attachment_entry(registry, raw_ref, kind)
            if entry is None:
                number = (
                    max(
                        (
                            int(ref.rsplit("_", 1)[-1])
                            for ref in registry
                            if re.fullmatch(rf"{kind}_\d+", ref)
                        ),
                        default=0,
                    )
                    + 1
                )
                ref_id = f"{kind}_{number}"
                name = str(getattr(component, "name", None) or "").strip()
                if (
                    not name
                    and raw_ref
                    and not raw_ref.startswith(("base64://", "data:"))
                ):
                    name = Path(urlparse(raw_ref).path).name
                name = name or ref_id
                aliases = {ref_id, name}
                if raw_ref and len(raw_ref) <= 2048:
                    aliases.add(raw_ref)
                entry = {
                    "id": ref_id,
                    "kind": kind,
                    "component": component,
                    "source": "目标任务实际输出",
                    "name": name,
                    "raw_ref": raw_ref,
                    "aliases": aliases,
                }
                registry[ref_id] = entry
            (image_refs if kind == "image" else file_refs).append(entry["id"])
        event.set_extra(ATTACHMENT_REGISTRY_EXTRA, registry)
        content = "".join(texts).strip()
        if final and isinstance(previous, dict) and previous.get("complete"):
            old_prepared = previous.get("prepared", {})
            old_images = {item.get("ref") for item in old_prepared.get("images", [])}
            old_files = {item.get("ref") for item in old_prepared.get("files", [])}
            image_refs = [ref for ref in image_refs if ref not in old_images]
            file_refs = [ref for ref in file_refs if ref not in old_files]
            if not (image_refs or file_refs):
                return
        if final and not (image_refs or file_refs):
            if isinstance(previous, dict) and previous.get("message", "").startswith(
                "回传失败："
            ):
                content = previous["message"]
            elif content:
                content += "\n本次只回传了文字，没有发送图片或文件。"
            else:
                content = (
                    "目标会话处理已结束，但没有回传实际结果，也没有发送图片或文件。"
                )
        if not (content or image_refs or file_refs):
            return
        result = await self.reply_qq_session_task(
            event, content=content, image_refs=image_refs, file_refs=file_refs
        )
        if result.startswith("回传失败："):
            logger.warning(
                "Could not route task output to its original session: %s", result
            )

    async def _deliver_pending_wake_payloads(
        self, event: AstrMessageEvent, *, empty_reply: bool
    ) -> None:
        prepared = event.get_extra(PENDING_WAKE_ATTACHMENTS_EXTRA, None)
        if self._get_delegated_task_payload(event).get("return_to_source"):
            if isinstance(prepared, dict):
                self._cleanup_wake_snapshots(prepared)
            return
        if not isinstance(prepared, dict) or event.get_extra(
            WAKE_ATTACHMENTS_ATTEMPTED_EXTRA, False
        ):
            return
        if event.get_extra(WAKE_ATTACHMENTS_SENDING_EXTRA, False):
            return

        event.set_extra(WAKE_ATTACHMENTS_ATTEMPTED_EXTRA, True)
        event.set_extra(WAKE_ATTACHMENTS_SENDING_EXTRA, True)
        session_id = str(
            event.get_extra("gossip_sharer_target_session", "") or ""
        ).strip()
        label = "空回复兜底" if empty_reply else "回复后"
        try:
            if not session_id:
                logger.warning(f"目标 QQ 会话{label}缺少附件投递会话 ID")
                return
            has_pending = bool(
                prepared.get("images")
                or prepared.get("files")
                or prepared.get("forwards")
            )
            delivered = await self._send_wake_payloads(event, session_id, prepared)
            if not delivered and has_pending:
                logger.warning(f"目标平台未接受{label}跨会话内容: {session_id}")
                return
            event.set_extra(WAKE_ATTACHMENTS_SENT_EXTRA, True)
            if has_pending:
                logger.info(f"目标会话{label}内容已投递: target={session_id}")
        except Exception as e:
            logger.warning(
                f"目标 QQ 会话{label}内容投递失败: target={session_id}, error={e}",
                exc_info=True,
            )
        finally:
            event.set_extra(WAKE_ATTACHMENTS_SENDING_EXTRA, False)
            self._cleanup_wake_snapshots(prepared)

    @filter.on_agent_done(priority=1000)
    async def send_pending_wake_attachments_for_empty_reply(
        self,
        event: AstrMessageEvent,
        run_context,
        response: LLMResponse | None,
    ) -> None:
        """Deliver pending attachments or merged records when the final reply is empty.

        Args:
            event: Synthetic target-session event.
            run_context: Completed agent run context.
            response: Final response produced by the target agent.
        """

        if (
            not self._is_synthetic_event(event)
            or response is None
            or getattr(response, "role", "") != "assistant"
        ):
            return
        if self._get_delegated_task_payload(event).get("return_to_source"):
            result_chain = getattr(response, "result_chain", None)
            if not result_chain or not getattr(result_chain, "chain", None):
                result_chain = MessageChain().message(
                    str(getattr(response, "completion_text", "") or "")
                )
            # Suppress the work-session reply before any downstream output stage.
            response.completion_text = ""
            response.result_chain = MessageChain()
            response.reasoning_content = ""
            event.set_extra("_llm_reasoning_content", "")
            try:
                await self._return_task_output(event, result_chain, final=True)
            finally:
                prepared = event.get_extra(PENDING_WAKE_ATTACHMENTS_EXTRA, None)
                if isinstance(prepared, dict):
                    self._cleanup_wake_snapshots(prepared)
            return
        prepared = event.get_extra(PENDING_WAKE_ATTACHMENTS_EXTRA, None)
        if not isinstance(prepared, dict) or event.get_extra(
            WAKE_ATTACHMENTS_SENT_EXTRA, False
        ):
            return
        result_chain = getattr(response, "result_chain", None)
        if result_chain and getattr(result_chain, "chain", None):
            return
        if str(getattr(response, "completion_text", "") or "").strip():
            return

        await self._deliver_pending_wake_payloads(event, empty_reply=True)

    @filter.after_message_sent(priority=1000)
    async def send_pending_wake_attachments(self, event: AstrMessageEvent) -> None:
        """Deliver delegated attachments or merged records after the target reply.

        Args:
            event: Event that has completed AstrBot's response stage.
        """

        if not self._is_synthetic_event(event):
            return
        prepared = event.get_extra(PENDING_WAKE_ATTACHMENTS_EXTRA, None)
        if not isinstance(prepared, dict) or event.get_extra(
            WAKE_ATTACHMENTS_SENT_EXTRA, False
        ):
            return

        await self._deliver_pending_wake_payloads(event, empty_reply=False)

    @filter.llm_tool("get_qq_session_messages")
    async def get_qq_session_messages(
        self,
        event: AstrMessageEvent,
        target_id: str = "",
        target_type: str = "",
        target_platform: str = None,
        limit: int = 20,
        before_message_id: str = "",
    ) -> str:
        """Read real QQ messages and obtain original image and file references.

        Use this tool to recover an original attachment mentioned in conversation
        history instead of reusing an expired media_image temporary path. Returned
        image_N and file_N references can be passed to reply_qq_session_task or
        wake_qq_session_task. The current session is used when no target is given.
        Match the requested subject using message text, sender and time clues. If
        it is older than the returned window, use the oldest returned message ID
        as before_message_id to read further back. Never substitute an unrelated
        recent picture just because the first page did not contain the original.

        Args:
            target_id(string): Optional QQ group or friend ID to read.
            target_type(string): Optional GroupMessage or FriendMessage. Defaults
                to the actual current session type; specify it when switching type.
            target_platform(string): Optional platform ID. Defaults to the actual
                current event platform, independently of default_platform.
            limit(number): Number of real messages to return, clamped to 1..50.
            before_message_id(string): Optional real message ID anchor. Reads that
                exact message and earlier messages, never unrelated newer images.

        Returns:
            Real message IDs, senders, times, text and reusable attachment refs,
            or an explicit explanation when the platform cannot read them.
        """
        from datetime import datetime, timezone

        event = self._unwrap_message_event(event)
        if event is None:
            return "读取失败：无法识别当前来源事件。"
        if self._event_kind(event) != "onebot":
            return "读取失败：只有 QQ OneBot 平台提供原始消息历史接口；QQ 官方机器人不支持此工具。"

        try:
            origin = str(getattr(event, "unified_msg_origin", "") or "")
            origin_parts = origin.split(":", 2)
            source_platform = str(event.get_platform_id() or "").strip()
            source_group = str(event.get_group_id() or "").strip()
            source_type = "GroupMessage" if source_group else "FriendMessage"
            source_id = source_group or str(event.get_sender_id() or "").strip()
            if len(origin_parts) == 3:
                source_platform = source_platform or origin_parts[0]
                if not source_group and origin_parts[1] == "GroupMessage":
                    source_type = "GroupMessage"
                    source_id = origin_parts[2].rsplit("_", 1)[-1]
                elif not source_id:
                    source_id = origin_parts[2]
            explicit_target = bool(target_id or target_type or target_platform)
            platform_id = str(target_platform or source_platform).strip()
            resolved_type = self._normalize_target_type_name(target_type, source_type)
            if resolved_type not in {"GroupMessage", "FriendMessage"}:
                return "读取失败：target_type 只允许 GroupMessage 或 FriendMessage。"
            if not target_id and resolved_type != source_type:
                return "读取失败：切换群聊或私聊类型时必须明确指定 target_id。"
            resolved_id = str(target_id or source_id).strip()
            if not re.fullmatch(r"\d+", resolved_id):
                return "读取失败：无法识别有效的 QQ 群号或好友 QQ。"
            platform = self._get_platform_by_id(platform_id)
            if self._platform_kind(platform) != "onebot":
                return "读取失败：目标平台必须与来源同为 QQ OneBot 适配器。"
            if explicit_target:
                error = self._validate_target(resolved_type, resolved_id, platform_id)
                if error:
                    return error.replace("发送失败：", "读取失败：", 1)
            limit = max(1, min(int(limit), 50))
        except (TypeError, ValueError) as error:
            return f"读取失败：目标或 limit 参数无效：{error}"

        session_id = self._build_session_id(resolved_type, resolved_id, platform_id)
        is_group = resolved_type == "GroupMessage"
        self_id = str(getattr(getattr(event, "message_obj", None), "self_id", "") or "")
        routing = {"self_id": self_id} if self_id else {}
        anchor_id = str(before_message_id or "").strip()
        anchor = None
        anchor_time = 0.0
        warnings = []
        params = {
            "group_id" if is_group else "user_id": int(resolved_id),
            "count": limit,
        }
        if anchor_id:
            if not re.fullmatch(r"-?\d+", anchor_id):
                return "读取失败：before_message_id 必须是平台返回的真实数字消息 ID。"
            anchor = await self._call_platform_action(
                platform_id, "get_msg", message_id=int(anchor_id), **routing
            )
            anchor = self._unwrap_onebot_action_payload(anchor)
            if (
                not isinstance(anchor, dict)
                or str(anchor.get("message_id") or anchor.get("id") or "") != anchor_id
            ):
                return "读取失败：未能读取指定原消息，未改用无关的最近图片。"
            anchor_sender = anchor.get("sender")
            if not isinstance(anchor_sender, dict):
                anchor_sender = {}
            if is_group:
                belongs_to_target = str(anchor.get("group_id") or "") == resolved_id
            else:
                anchor_peer = str(
                    anchor.get("target_id") or anchor.get("user_id") or ""
                )
                if not anchor_peer or anchor_peer == self_id:
                    anchor_peer = str(anchor_sender.get("user_id") or "")
                belongs_to_target = (
                    not anchor.get("group_id") and anchor_peer == resolved_id
                )
            if not belongs_to_target:
                return "读取失败：指定原消息不属于目标会话，未注册其附件。"
            params["message_seq"] = (
                anchor.get("message_seq")
                or anchor.get("real_id")
                or anchor.get("seq")
                or int(anchor_id)
            )
            try:
                anchor_time = float(anchor.get("time") or anchor.get("timestamp") or 0)
            except (TypeError, ValueError):
                pass
        params["reverseOrder"] = True
        history = await self._call_platform_action(
            platform_id,
            "get_group_msg_history" if is_group else "get_friend_msg_history",
            **params,
            **routing,
        )
        history = self._unwrap_onebot_action_payload(history)
        messages = history.get("messages") if isinstance(history, dict) else history
        if not isinstance(messages, list):
            if anchor is None:
                return "读取失败：平台未返回可读取的原始消息；没有可用原图或文件引用。"
            messages = []
            warnings.append("历史分页不可用，仅返回已验证的指定原消息。")
        if anchor is not None:
            messages = [*messages, anchor]

        records = []
        seen_ids = set()
        for raw in messages:
            if not isinstance(raw, dict):
                continue
            message_id = str(raw.get("message_id") or raw.get("id") or "")
            if (
                not message_id
                or message_id in seen_ids
                or message_id.startswith("gossip-task-")
            ):
                continue
            if raw.get("group_id") and str(raw["group_id"]) != (
                resolved_id if is_group else ""
            ):
                continue
            try:
                timestamp = float(raw.get("time") or raw.get("timestamp") or 0)
            except (TypeError, ValueError):
                timestamp = 0.0
            if anchor is not None and message_id != anchor_id:
                if not anchor_time or not timestamp or timestamp >= anchor_time:
                    continue
            seen_ids.add(message_id)
            records.append((timestamp, message_id, raw))
        records.sort(key=lambda record: record[0])
        records = records[-limit:]
        if not records:
            return f"目标会话 {session_id} 未返回可读取的真实消息；未注册任何附件。"

        registry = self._ensure_attachment_registry(event)
        counters = {
            kind: max(
                (
                    int(ref.rsplit("_", 1)[-1])
                    for ref in registry
                    if re.fullmatch(rf"{kind}_\d+", ref)
                ),
                default=0,
            )
            for kind in ("image", "file")
        }
        lines = [
            f"QQ 原始消息，来源会话: {session_id}",
            "附件短引用可用于 reply_qq_session_task 或 wake_qq_session_task；只选择与你要找的内容一致的原消息。",
        ]
        for timestamp, message_id, raw in records:
            sender = raw.get("sender")
            if not isinstance(sender, dict):
                sender = {}
            sender_id = str(sender.get("user_id") or raw.get("user_id") or "")
            sender_name = str(
                sender.get("card")
                or sender.get("nickname")
                or sender_id
                or "未知发送者"
            )
            content = raw.get("message") or raw.get("content") or []
            if isinstance(content, str):
                try:
                    parsed_content = json.loads(content)
                except ValueError:
                    parsed_content = None
                if isinstance(parsed_content, dict | list):
                    content = parsed_content
            if isinstance(content, dict):
                content = (
                    [content]
                    if content.get("type")
                    else content.get("message") or content.get("segments") or []
                )
            segments = self._normalize_onebot_content(content)
            plain_text = self._onebot_content_preview(segments, limit=800)
            if sender_id == self_id and (
                "[跨会话行动]" in plain_text or "[跨会话转入]" in plain_text
            ):
                continue
            try:
                time_text = (
                    datetime.fromtimestamp(timestamp, timezone.utc).isoformat(
                        timespec="seconds"
                    )
                    if timestamp
                    else "时间未知"
                )
            except (ValueError, OverflowError, OSError):
                time_text = "时间未知"
            lines.append(
                f"- 消息 {message_id}，时间 {time_text}，发送者 {sender_name}({sender_id})"
            )
            if plain_text:
                lines.append(f"  内容: {plain_text}")
            for segment_index, segment in enumerate(segments):
                kind = str(segment.get("type") or "").lower()
                if kind not in {"image", "file"}:
                    continue
                existing = next(
                    (
                        item
                        for item in registry.values()
                        if item.get("kind") == kind
                        and item.get("source_session") == session_id
                        and item.get("source_message_id") == message_id
                        and item.get("source_segment_index") == segment_index
                    ),
                    None,
                )
                if existing:
                    lines.append(
                        f"  附件: {existing['id']}，{'图片' if kind == 'image' else '文件'}，名称 {existing['name']}"
                    )
                    continue
                data = segment.get("data")
                if isinstance(data, str):
                    try:
                        data = json.loads(data)
                    except ValueError:
                        data = {"url": data}
                if not isinstance(data, dict):
                    warnings.append(f"消息 {message_id} 的{kind}附件数据无效。")
                    continue
                try:
                    raw_ref = str(
                        data.get("original_url")
                        or data.get("url")
                        or data.get("file")
                        or ""
                    ).strip()
                    if (
                        kind == "file"
                        and not raw_ref.startswith(("http://", "https://"))
                        and data.get("file_id")
                    ):
                        file_params = {"file_id": data["file_id"], **routing}
                        if is_group:
                            file_params["group_id"] = int(resolved_id)
                        file_result = await self._call_platform_action(
                            platform_id,
                            "get_group_file_url"
                            if is_group
                            else "get_private_file_url",
                            **file_params,
                        )
                        file_result = self._unwrap_onebot_action_payload(file_result)
                        raw_ref = (
                            str(file_result.get("url") or "")
                            if isinstance(file_result, dict)
                            else ""
                        )
                    if kind == "image" and not raw_ref.startswith(
                        ("http://", "https://", "base64://", "data:")
                    ):
                        local_path = (
                            file_uri_to_path(raw_ref)
                            if is_file_uri(raw_ref)
                            else raw_ref
                        )
                        if not local_path or not Path(local_path).is_file():
                            image_result = await self._call_platform_action(
                                platform_id,
                                "get_image",
                                file=str(data.get("file") or raw_ref),
                                **routing,
                            )
                            image_result = self._unwrap_onebot_action_payload(
                                image_result
                            )
                            raw_ref = (
                                str(
                                    image_result.get("url")
                                    or image_result.get("file")
                                    or image_result.get("path")
                                    or ""
                                )
                                if isinstance(image_result, dict)
                                else ""
                            )
                            if isinstance(image_result, dict) and image_result.get(
                                "base64"
                            ):
                                remote_path = (
                                    file_uri_to_path(raw_ref)
                                    if is_file_uri(raw_ref)
                                    else raw_ref
                                )
                                if not raw_ref.startswith(
                                    ("http://", "https://", "base64://", "data:")
                                ) and (
                                    not remote_path or not Path(remote_path).is_file()
                                ):
                                    encoded = str(image_result["base64"]).strip()
                                    raw_ref = (
                                        encoded
                                        if encoded.startswith(("base64://", "data:"))
                                        else f"base64://{encoded}"
                                    )
                    is_remote = raw_ref.startswith(("http://", "https://"))
                    is_encoded = kind == "image" and raw_ref.startswith(
                        ("base64://", "data:")
                    )
                    local_path = (
                        file_uri_to_path(raw_ref) if is_file_uri(raw_ref) else raw_ref
                    )
                    if (
                        not is_remote
                        and not is_encoded
                        and (not local_path or not Path(local_path).is_file())
                    ):
                        raise ValueError(
                            "平台未提供可用原始附件，不能使用文件名或失效临时路径代替"
                        )
                    name = str(data.get("name") or data.get("file_name") or "").strip()
                    native_name = str(data.get("file") or "").strip()
                    if (
                        not name
                        and native_name
                        and not native_name.startswith(
                            ("http://", "https://", "file://", "base64://", "data:")
                        )
                    ):
                        name = Path(native_name.replace("\\", "/")).name
                    if not name:
                        name = Path(urlparse(raw_ref).path).name if is_remote else ""
                    latest_registry = event.get_extra(
                        ATTACHMENT_REGISTRY_EXTRA, registry
                    )
                    if isinstance(latest_registry, dict):
                        registry = latest_registry
                    existing = next(
                        (
                            item
                            for item in registry.values()
                            if item.get("kind") == kind
                            and item.get("source_session") == session_id
                            and item.get("source_message_id") == message_id
                            and item.get("source_segment_index") == segment_index
                        ),
                        None,
                    )
                    if existing:
                        lines.append(
                            f"  附件: {existing['id']}，{'图片' if kind == 'image' else '文件'}，名称 {existing['name']}"
                        )
                        continue
                    # Recheck after platform awaits, then allocate and write atomically.
                    counters[kind] += 1
                    ref_id = f"{kind}_{counters[kind]}"
                    while ref_id in registry:
                        counters[kind] += 1
                        ref_id = f"{kind}_{counters[kind]}"
                    name = name or ref_id
                    component = (
                        Image(file=raw_ref)
                        if kind == "image"
                        else File(name=name, url=raw_ref)
                        if is_remote
                        else File(name=name, file=local_path)
                    )
                    aliases = {ref_id, name}
                    if len(raw_ref) <= 2048:
                        aliases.add(raw_ref)
                    registry[ref_id] = {
                        "id": ref_id,
                        "kind": kind,
                        "component": component,
                        "source": f"会话 {session_id} 的原消息 {message_id}",
                        "name": name,
                        "raw_ref": raw_ref,
                        "aliases": aliases,
                        "source_session": session_id,
                        "source_message_id": message_id,
                        "source_segment_index": segment_index,
                    }
                    lines.append(
                        f"  附件: {ref_id}，{'图片' if kind == 'image' else '文件'}，名称 {name}"
                    )
                except Exception as error:
                    warnings.append(f"消息 {message_id} 的{kind}附件读取失败：{error}")
        event.set_extra(ATTACHMENT_REGISTRY_EXTRA, registry)
        if warnings:
            lines.append("读取说明: " + "；".join(dict.fromkeys(warnings)))
        return "\n".join(lines)

    @filter.llm_tool("get_available_groups")
    async def get_groups(self, event: AstrMessageEvent):
        """List known groups and whether cross-session actions are allowed.

        An empty group whitelist allows all group destinations.

        Returns:
            Known groups with the current group whitelist policy.
        """
        try:
            event = self._unwrap_message_event(event)
            if self._event_kind(event) == "official":
                return await self._format_official_groups(event)
            self._load_group_whitelist()
            group_data = await self._try_get_group_list(event)
            formatted = self._format_group_list(group_data)

            whitelist_tip = (
                f"\n当前群白名单：{', '.join(self.group_whitelist)}"
                if self.group_whitelist
                else "\n当前群白名单为空，允许所有群。"
            )

            if formatted:
                return formatted + whitelist_tip

            if self.group_whitelist:
                return (
                    "当前平台暂未提供可读取的群列表接口。"
                    f"不过已配置的可转发群白名单为：{', '.join(self.group_whitelist)}"
                )
            return "当前平台暂未提供可读取的群列表接口。当前群白名单为空，允许所有群。"
        except Exception as e:
            return f"获取群列表失败：{e}"

    @filter.llm_tool("get_friend_list")
    async def get_friend_list(self, event: AstrMessageEvent):
        """
        获取 Bot 当前可感知到的好友列表；若当前平台不支持，则返回降级说明。
        """
        try:
            event = self._unwrap_message_event(event)
            if self._event_kind(event) == "official":
                return await self._format_official_friends(event)
            friend_data = await self._try_get_friend_list(event)
            formatted = self._format_friend_list(friend_data)
            if formatted:
                return formatted
            if self.sister_qq:
                return (
                    f"当前平台暂未提供可读取的好友列表接口。"
                    f"不过{self.sister_title}({self.sister_qq}) 仍可作为默认私聊目标。"
                )
            return "当前平台暂未提供可读取的好友列表接口，且未配置 sister_qq。"
        except Exception as e:
            return f"获取好友列表失败：{e}"

    @filter.llm_tool("get_target_group_members")
    async def get_target_group_members(
        self,
        event: AstrMessageEvent,
        target_id: str = "",
        target_platform: str = None,
        keyword: str = "",
        limit: int = 50,
    ):
        """Find group members before contacting or mentioning someone there.

        QQ Official uses the plugin's persistent observed-member directory.
        To find a person across QQ Official groups, omit target_id and provide
        keyword. Results include the destination group_openid and member_openid.
        A group member_openid is for At in that group, not a private user_openid.
        OneBot continues to query its group-member API and requires target_id.

        Args:
            target_id (str): QQ group ID or official group_openid. Optional for
                official cross-group keyword search. A configured group whitelist
                restricts queries to allowed destinations.
            target_platform (str): Optional platform ID of the same adapter kind.
            keyword (str): Optional QQ, member_openid, card or nickname filter.
            limit (int): Maximum matching members to display, default 50, max 200.

        Returns:
            Matching members and their group, or an explanation if unavailable.
        """
        try:
            event = self._unwrap_message_event(event)
            target_platform = self._effective_target_platform_id(event, target_platform)
            if self._event_kind(event) == "official":
                await self._sync_official_sessions(event)
                target_id = str(target_id or "").strip()
                keyword = str(keyword or "").strip().casefold()
                limit = max(1, min(int(limit or 50), 200))
                if target_id:
                    error = self._validate_target(
                        "GroupMessage", target_id, target_platform
                    )
                    if error:
                        return error
                elif not keyword:
                    return "官机跨群找人时请填写 keyword（昵称或成员 OpenID），或填写 target_id 查询某个群。"
                elif (
                    self._platform_kind(self._get_platform_by_id(target_platform))
                    != "official"
                ):
                    return "目标平台不可用，或不属于 QQ 官方机器人。"

                matches = []
                for group_session, members in self._official_group_members.items():
                    platform_id, _, group_id = group_session.split(":", 2)
                    if platform_id != target_platform or (
                        target_id and group_id != target_id
                    ):
                        continue
                    if self._validate_target("GroupMessage", group_id, target_platform):
                        continue
                    group = self._official_sessions.get(group_session, {})
                    for member in members.values():
                        if keyword and keyword not in (
                            f"{member['id']} {member.get('nickname', '')}".casefold()
                        ):
                            continue
                        matches.append((group_id, group.get("name", ""), member))
                if not matches:
                    return (
                        "插件通讯录中暂无匹配的已知群成员。官机没有完整成员列表接口，"
                        "仅记录收到过消息或真实提及的成员；可等待该成员发言后再查询。"
                    )
                matches.sort(
                    key=lambda item: item[2].get("last_active", 0), reverse=True
                )
                lines = [
                    "QQ 官方机器人已知群成员（插件持久通讯录，非完整实时名单；"
                    "group_openid 用于群目标，member_openid 用于该群 At，不保证可私聊）："
                ]
                for group_id, group_name, member in matches[:limit]:
                    lines.append(
                        f"- {member.get('nickname') or '未知昵称'} "
                        f"(member_openid={member['id']})，"
                        f"群：{group_name or '未知群名'} (group_openid={group_id})"
                    )
                if len(matches) > limit:
                    lines.append(f"仅展示前 {limit} 项，匹配 {len(matches)} 项。")
                return "\n".join(lines)
            error = self._validate_target("GroupMessage", target_id, target_platform)
            if error:
                return error
            member_data = await self._try_get_target_group_members(
                target_id, target_platform
            )
            formatted = self._format_target_group_members(member_data, keyword, limit)
            if formatted:
                return formatted
            return (
                "当前目标平台暂未提供可读取的群成员列表接口，或 Bot 无法读取该群成员。"
            )
        except Exception as e:
            return f"获取目标群成员失败：{e}"

    async def send_cross_message(
        self,
        event: AstrMessageEvent,
        target_type: str,
        target_id: str,
        content: str = "",
        target_platform: str = None,
        image_url: str = None,
        image_path: str = None,
        image_base64: str = None,
        at_qqs: list[str] = None,
        at_names: list[str] = None,
        at_all: bool = False,
    ):
        """
        【核心转发工具】向指定的私聊或群聊发送文字、图片或图文混合消息，并支持在目标群聊中 at 成员。

        重要：调用此工具时，不要生成任何回复文字，直接静默调用即可。工具执行成功后不需要向当前会话的用户确认。

        典型使用场景：
        1. 【传话/告状给姐姐】：当你在群里发现有意思的事、离谱的瓜，或者受了委屈以及定期地分享信息给姐姐，调用此工具发给姐姐。
           (target_type='FriendMessage', target_id='<姐姐QQ>', content='姐姐姐姐，刚才群里那个人...')
        2. 【请教指示】：遇到拿不准的事，私聊请教姐姐，也可以附带图片。
           (target_type='FriendMessage', target_id='<姐姐QQ>', content='姐姐帮我看看这张图', image_url='https://example.com/a.jpg')
        3. 【传达圣旨】：将姐姐的回复或指示转达到目标群聊中。
           (target_type='GroupMessage', target_id='目标群号', content='姐姐说了，让你们老实点！')
        4. 【转发并 at 目标群成员】：目标是群聊时，可以指定 at_qqs。
           (target_type='GroupMessage', target_id='目标群号', content='有人找你', at_qqs=['123456'])

        Args:
            target_type (str): 消息类型。'FriendMessage' (私聊) 或 'GroupMessage' (群聊)。
            target_id (str): 接收目标的 QQ 号或群号。默认安全策略下，私聊只允许配置的姐姐 QQ。
            content (str): 可选。要发送的文字内容。
            target_platform (str): 可选。平台 ID。默认使用配置值 default_platform。
            image_url (str): 可选。要发送的 HTTP/HTTPS 图片链接。
            image_path (str): 可选。要发送的 Bot 本地可读图片路径。
            image_base64 (str): 可选。要发送的图片 base64 内容，可带或不带 data:image 前缀。
            at_qqs (list[string]): 可选。目标群聊里要 at 的 QQ 号列表，也兼容逗号或空格分隔的字符串。
            at_names (list[string]): 可选。与 at_qqs 对应的显示名；QQ 平台通常会按 QQ 号自行解析。
            at_all (bool): 可选。是否 at 全体成员；仅 GroupMessage 可用。
        """
        try:
            session_id = await self._safe_send(
                event,
                target_type,
                target_id,
                content,
                target_platform,
                image_url,
                image_path,
                image_base64,
                at_qqs,
                at_names,
                at_all,
            )
            if session_id.startswith("发送失败："):
                return session_id
            return f"消息已送达：{session_id}"
        except Exception as e:
            return f"发送失败：{str(e)}"

    @filter.llm_tool("wake_qq_session_task")
    async def wake_qq_session_task(
        self,
        event: AstrMessageEvent,
        target_id: str,
        task: str,
        target_type: str = "GroupMessage",
        target_platform: str = None,
        image_refs: list[str] = None,
        file_refs: list[str] = None,
        forward_refs: list[str] = None,
        return_to_source: bool = False,
    ):
        """
        Coordinate across QQ sessions: send a message there, or ask the agent there
        to read its context, investigate, recover original images/files, and return
        the results to this conversation.

        When this conversation lacks information but another session has the
        relevant history, proactively delegate to that session. Do not wait for
        the user to suggest waking it, and do not stop just because this private
        conversation did not save an image from a group. The target agent can use
        its own history and tools to gather information you do not currently have.

        For information, original attachments, answers, or feedback requested back
        here, set return_to_source=True. target_id is WHERE TO INVESTIGATE, while
        the final recipient is the fixed original requesting conversation. Write
        task with the subject, sender/time clues, and expected result format. The
        target agent should verify the source, use get_qq_session_messages for real
        original attachments, and reply_qq_session_task to send the result back.
        Example: "Show me the nine-grid image from that group" means delegate to
        that group with return_to_source=True and return the actual original image,
        rather than posting it in the group or returning only its description.

        For social sharing, inviting a response, or an action to be performed and
        announced in the target session, leave return_to_source=False. Select
        image_refs/file_refs/forward_refs only for actual attachments you already
        have. In this mode they are sent there after the target's reply. In return
        mode they are task input only, and the target explicitly selects outputs.

        If you only need known original messages or attachments, you can also use
        get_qq_session_messages with that group/friend as target, then use
        reply_qq_session_task to send the selected originals directly here.
        Resolve uncertain destinations with get_available_groups/get_friend_list.
        On QQ Official, find someone across known groups with
        get_target_group_members(keyword=their_name), then use the returned
        group_openid as target_id and its member_openid for At in that group.
        Never wake the current session or re-wake the result recipient to reply.
        A successful call only SUBMITS a task; it does not prove execution, receipt
        of information, or attachment delivery. Report actual tool results only.
        Normal QQ Official shares also wait for the first target reply send;
        failed sends return the actual QQ error. Return-mode tasks are queued
        asynchronously and send their actual results through the fixed reply tool.

        Args:
            target_id (str): Execution-session group/friend QQ, or official group/user
                openid. An empty group whitelist allows all groups; a configured
                whitelist restricts group destinations to its entries. Private ones
                follow the configured private-target policy. This is not the reply
                address.
            task (str): Specific work for the target agent: what to find or do,
                source clues, and whether to return text, original images, or files.
            target_type (str): Execution type: GroupMessage or FriendMessage. Defaults
                to GroupMessage; explicitly use FriendMessage for a private target.
            target_platform (str): Optional platform instance of the same QQ adapter
                family. Defaults to the current instance or a same-family override.
            image_refs (list[string]): Optional known image_N refs, allowed paths,
                URLs or base64. Old media_image paths require an exact current match.
                Leave empty when the target agent must find its own original images.
            file_refs (list[string]): Optional known file_N refs, allowed paths or
                URLs. image_N is also accepted to send the original image as a file.
            forward_refs (list[string]): Optional forward_N/message_N refs for a
                native merged card. Available on OneBot, not QQ Official.
            return_to_source (bool): True to investigate there and return the actual
                result to the FIRST requesting session, inherited across delegation.
                False to speak/act/send selected content in the execution session.

        Returns:
            Task submission status and fixed reply route, or an explicit failure.
        """
        try:
            result = await self._safe_wake_qq_session_task(
                event,
                target_id=target_id,
                task=task,
                target_type=target_type,
                target_platform=target_platform,
                image_refs=image_refs,
                file_refs=file_refs,
                forward_refs=forward_refs,
                return_to_source=return_to_source,
            )
            return result
        except Exception as e:
            return f"唤醒失败：{str(e)}"

    @filter.event_message_type(filter.EventMessageType.ALL, priority=60)
    async def capture_forward_sources(self, event: AstrMessageEvent):
        """Capture QQ message IDs before debounce/reconstruction plugins rewrite them."""

        if not self.enable_wake_forwards:
            return
        try:
            if self._is_synthetic_event(event):
                return
        except Exception:
            pass
        entries = self._build_capture_entries(event)
        self._store_captured_forward_sources(event, entries)

    @filter.event_message_type(filter.EventMessageType.ALL, priority=60)
    async def record_official_sessions(self, event: AstrMessageEvent):
        """Persist contacts observed in real QQ Official messages or interactions.

        Args:
            event: Incoming message event, excluding delegated synthetic events.
        """

        if self._event_kind(event) != "official" or self._is_synthetic_event(event):
            return
        raw = event.message_obj.raw_message
        author = self._official_field(raw, "author", {})
        raw_data = self._official_field(raw, "raw_data", {})
        raw_author = self._official_field(raw_data, "author", {})
        group_openid = self._official_field(raw, "group_openid")
        user_openid = self._official_field(author, "user_openid")
        if self._official_field(raw, "scene") == "c2c":
            user_openid = self._official_field(raw, "user_openid")
        if group_openid:
            target_type, target_id = "GroupMessage", str(group_openid)
        elif user_openid:
            target_type, target_id = "FriendMessage", str(user_openid)
        else:
            # Guild messages are outside the plugin's QQ group/C2C scope.
            return

        await self._load_official_contacts()
        record = self._official_session(event.get_platform_id(), target_type, target_id)
        now = time.time()
        record["last_active"] = now
        sender_id = (
            self._official_field(author, "member_openid")
            or self._official_field(raw, "group_member_openid")
            if target_type == "GroupMessage"
            else target_id
        )
        sender_name = ""
        for name in (
            event.get_sender_name(),
            self._official_field(author, "username"),
            self._official_field(author, "nickname"),
            self._official_field(raw_author, "username"),
            self._official_field(raw_author, "nickname"),
        ):
            if name and str(name).strip() != str(sender_id):
                sender_name = str(name).strip()
                break
        session_id = self._build_session_id(
            target_type, target_id, event.get_platform_id()
        )
        changed_members = {}
        if target_type == "FriendMessage":
            record["name"] = sender_name or record["name"]
        else:
            group = event.message_obj.group
            group_name = getattr(group, "group_name", "") or self._official_field(
                raw, "group_name"
            )
            if group_name:
                record["name"] = str(group_name)
            members = self._official_group_members.setdefault(session_id, {})
            # The adapter also parses At markup when the SDK omits mentions.
            profiles = [
                {"member_openid": str(component.qq), "username": component.name}
                for component in event.get_messages()
                if isinstance(component, At)
            ]
            if sender_id:
                profiles.append(
                    {
                        "member_openid": str(sender_id),
                        "username": sender_name,
                        "last_active": now,
                    }
                )
            mentions = self._official_field(raw, "mentions", [])
            raw_mentions = self._official_field(raw_data, "mentions", [])
            if isinstance(mentions, list):
                profiles.extend(mentions)
            if isinstance(raw_mentions, list):
                profiles.extend(raw_mentions)
            bot_ids = {str(event.get_self_id()), "qq_official"}
            for profile in profiles:
                if self._official_field(
                    profile, "is_you", False
                ) or self._official_field(profile, "bot", False):
                    bot_ids.add(
                        str(
                            self._official_field(profile, "member_openid")
                            or self._official_field(profile, "user_openid")
                            or self._official_field(profile, "id")
                            or ""
                        )
                    )
            for profile in profiles:
                member_id = str(
                    self._official_field(profile, "member_openid")
                    or self._official_field(profile, "user_openid")
                    or self._official_field(profile, "id")
                    or ""
                ).strip()
                if not member_id or member_id in bot_ids:
                    continue
                member = members.setdefault(
                    member_id,
                    {"id": member_id, "nickname": "", "last_active": 0.0},
                )
                name = self._official_field(
                    profile, "username"
                ) or self._official_field(profile, "nickname")
                if name and str(name).strip() != member_id:
                    member["nickname"] = str(name).strip()
                member["last_active"] = max(
                    member["last_active"],
                    self._official_field(profile, "last_active", 0),
                )
                changed_members[member_id] = member
        try:
            await self._official_contact_store.save(
                {session_id: record},
                {session_id: changed_members} if changed_members else {},
            )
        except Exception as error:
            logger.warning("Failed to persist QQ Official contacts: %s", error)

    @filter.on_llm_request()
    async def auto_share_logic(self, event: AstrMessageEvent, req: ProviderRequest):
        if self._event_kind(event) == "official" and req.func_tool:
            # Members come from the plugin directory; raw history has no API.
            req.func_tool.remove_tool("get_qq_session_messages")
        if (
            self._get_delegated_task_payload(event).get("return_to_source")
            and req.func_tool
        ):
            req.func_tool.remove_tool("send_message_to_user")

        registry = self._ensure_attachment_registry(event, req.image_urls)
        forward_registry = self._ensure_forward_registry(event)
        snapshotted = 0
        for item in registry.values():
            if item.get("kind") != "image" or item.get("snapshot_base64"):
                continue
            if snapshotted >= self.max_wake_images:
                break
            try:
                encoded = await item["component"].convert_to_base64()
                size = len(encoded) * 3 // 4
                if size > self.max_wake_image_mb * 1024 * 1024:
                    continue
                item["snapshot_base64"] = encoded
                item["snapshot_size"] = size
                llm_encoded, is_gif, llm_error = self._prepare_image_for_llm(encoded)
                item["llm_snapshot_base64"] = llm_encoded
                item["llm_snapshot_error"] = llm_error
                item["is_gif"] = is_gif
                snapshotted += 1
            except Exception as e:
                logger.debug(f"提前快照附件图片失败 {item.get('id')}: {e}")

        llm_image_urls = []
        for image_ref in req.image_urls:
            entry = self._find_attachment_entry(registry, str(image_ref), "image")
            if entry and entry.get("is_gif"):
                llm_encoded = entry.get("llm_snapshot_base64")
                if llm_encoded:
                    llm_image_urls.append(f"base64://{llm_encoded}")
                else:
                    logger.warning(
                        f"GIF {entry.get('id')} 无法生成 LLM 识别首帧，"
                        "已从本次 LLM 图片输入中移除，但仍可通过 wake 发送原图"
                    )
                continue
            if entry:
                llm_image_urls.append(image_ref)
                continue
            try:
                encoded = await Image(file=str(image_ref)).convert_to_base64()
                llm_encoded, is_gif, llm_error = self._prepare_image_for_llm(encoded)
                if is_gif:
                    if llm_encoded:
                        llm_image_urls.append(f"base64://{llm_encoded}")
                    else:
                        logger.warning(
                            f"GIF 图片无法生成 LLM 识别首帧，已忽略本次识别输入: {llm_error}"
                        )
                    continue
            except Exception:
                pass
            llm_image_urls.append(image_ref)
        req.image_urls = llm_image_urls
        attachment_catalog = self._format_attachment_catalog(registry)
        if attachment_catalog:
            req.extra_user_content_parts.append(
                TextPart(text=attachment_catalog).mark_as_temp()
            )
        forward_catalog = self._format_forward_catalog(forward_registry)
        if forward_catalog:
            req.extra_user_content_parts.append(
                TextPart(text=forward_catalog).mark_as_temp()
            )

        if self._is_synthetic_event(event):
            return

        if self.guarantee_threshold <= 0:
            return

        event_key = self._event_key(event)
        count = self.no_share_counts.get(event_key, 0) + 1
        self.no_share_counts[event_key] = count
        if count < self.guarantee_threshold:
            return

        self.no_share_counts[event_key] = 0
        prompt = self._build_guarantee_prompt(count, self._event_kind(event))
        reminder_part = TextPart(text=prompt).mark_as_temp()
        if self.guarantee_injection_method in {
            "user_message_before",
            "user_message_after",
        }:
            original_prompt = str(req.prompt or "")
            existing_parts = list(req.extra_user_content_parts or [])
            user_part = [TextPart(text=original_prompt)] if original_prompt else []
            req.prompt = None
            if self.guarantee_injection_method == "user_message_before":
                req.extra_user_content_parts = [
                    reminder_part,
                    *user_part,
                    *existing_parts,
                ]
            else:
                req.extra_user_content_parts = [
                    *user_part,
                    reminder_part,
                    *existing_parts,
                ]
        else:
            req.extra_user_content_parts.append(reminder_part)
        logger.info(
            f"已为会话 {event_key} 触发周期性主动社交提示并重新计数，"
            f"注入位置={self.guarantee_injection_method}，"
            "提示 Bot 自主决定是否调用 wake_qq_session_task"
        )
