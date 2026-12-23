"""
指令入口的统一闸门。

为什么集中：群访问控制、功能开关、状态阻断都是"这条指令现在该不该执行"的判断，
分散在 33 个入口里各写一遍必然会漏（此前 28 个实现体 + 8 个群管 handler 各自
校验权限，逐函数审查时就抓到过漏检）。所有判断都收在 `self._gate(event, action)`：

1. 群访问控制：`group_access_mode` = off / blacklist / whitelist，未启用的群**静默**跳过
   （不回复、也不 stop_event，插件完全不插手该群的消息）
2. 功能开关：`feature_*_enabled` 关掉时**静默**跳过，并 `stop_event()` 阻止宿主
   LLM 对同一条指令再补一句（否则“关闭的功能”仍会冒出 AI 回复）
3. 状态阻断：玩家身上的状态带 `block_actions`（如「沉默」禁止祷词/赠送）时回提示
4. 玩家指令冷却：`_player_cooldown_block/start/clear` 统一键格式与「同一窗口只提示一次」；
   600 档与 120 档的时长由调用方显式传入或默认取 `player_cooldown_seconds`

`action` 是动作标识（见下面的 ACTION_* 表），由各实现体在调用闸门时传入。
约定：mixin 只放实现体，装饰器留在 main.py（见 commands/__init__.py）。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Dict, List, Optional, Tuple

from astrbot_plugin_faith_ladder.cooldown import cooldown_check
from astrbot_plugin_faith_ladder.messages import FEATURE_LABELS, STATUS_BLOCKED_MSG
from astrbot_plugin_faith_ladder.text_utils import to_halfwidth

try:
    from astrbot.api import logger
except ImportError:  # 无 AstrBot 环境（如跑测试）时退回标准库日志
    import logging
    logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from astrbot.api.event import AstrMessageEvent


# 动作 → 功能开关配置键（不在表里的动作不受开关影响）
ACTION_FEATURE: Dict[str, str] = {
    "gift_send": "feature_gift_enabled",
    "gift_accept": "feature_gift_enabled",
    "gift_reject": "feature_gift_enabled",
    "query_inventory": "feature_inventory_enabled",
    "prayer": "feature_prayer_enabled",
    "scoreboard": "feature_scoreboard_enabled",
    "qq_admin": "feature_qq_admin_enabled",
    "wish": "feature_wish_enabled",
    "lottery_draw": "feature_lottery_enabled",
    "lottery_decompose": "feature_lottery_enabled",
}

# 可被「状态」阻断的动作 → 中文标签（用于「添加状态 … 阻断=祷词,赠送」与卡片展示）
ACTION_LABELS: Dict[str, str] = {
    "prayer": "祷词",
    "gift_send": "赠送",
    "gift_accept": "接受赠送",
    "gift_reject": "拒绝赠送",
    "query": "查询",
    "query_inventory": "储物空间",
    "wish": "祈愿",
    "lottery_draw": "抽奖",
    "lottery_decompose": "分解",
}

LABEL_ACTIONS: Dict[str, str] = {label: action for action, label in ACTION_LABELS.items()}

# 无阻断（用于显式清除）
BLOCK_NONE_LABELS = {"无", "没有", "none", "no", ""}


def parse_block_actions(raw: Optional[str]) -> Tuple[Optional[str], List[str]]:
    """把用户写的阻断项解析成存库字符串。

    返回 `(存储值, 无法识别的项)`：
    - 存储值 = 逗号分隔的动作 id；显式写「无」时是空串（表示清除阻断）
    - `raw` 为 None（用户没写这段）时存储值也是 None —— **调用方要用返回的 unknown
      是否为空来判定错误**，不要把"结果 is None"当解析失败，否则不写阻断段会误报
    """
    if raw is None:
        return None, []
    # 整串就是一份枚举清单（除分隔符与动作名外没有别的内容），所以可以整串折半角，
    # 不必再逐个 replace 全角标点。注意 NFKC 只收「兼容等价」的字符：全角逗号
    # 「，」会变成「,」，但顿号「、」与句号「。」不在其列，本来也不当分隔符。
    items = [p.strip() for p in to_halfwidth(raw).split(",") if p.strip()]
    if not items:
        return "", []
    if len(items) == 1 and items[0].lower() in BLOCK_NONE_LABELS:
        return "", []

    actions: List[str] = []
    unknown: List[str] = []
    for item in items:
        if item in ACTION_LABELS:
            actions.append(item)
        elif item in LABEL_ACTIONS:
            actions.append(LABEL_ACTIONS[item])
        else:
            unknown.append(item)
    if unknown:
        return None, unknown
    return ",".join(dict.fromkeys(actions)), []


def format_block_actions(stored: Optional[str]) -> str:
    """存库字符串 → 展示文案（如「祷词、赠送」）；无阻断返回空串。"""
    if not stored:
        return ""
    labels = [ACTION_LABELS.get(a.strip(), a.strip()) for a in stored.split(",") if a.strip()]
    return "、".join(labels)


class GateMixin:
    """指令入口闸门。"""

    def _group_access_blocked(self, group_id: str) -> bool:
        """按配置判断该群是否被排除在插件之外。"""
        mode = str(self._cfg("group_access_mode") or "off").strip().lower()
        if mode not in ("blacklist", "whitelist"):
            return False  # off 或写错的值：一律放行（宁可失效也不要因为配置笔误把功能全关掉）

        raw = self._cfg("group_access_list") or []
        # None / 空白条目要跳过：str(None) == "None" 会被当成一个真实群号留在名单里
        listed = {str(item).strip() for item in raw if item is not None and str(item).strip()}
        group_key = str(group_id or "").strip()
        if not group_key:
            return False

        if mode == "whitelist":
            return group_key not in listed
        return group_key in listed

    def _feature_disabled(self, action: Optional[str]) -> bool:
        """动作对应的功能开关是否被关掉（不在表里的动作不受开关影响）。"""
        feature_key = ACTION_FEATURE.get(action or "")
        if not feature_key:
            return False
        return not self._cfg(feature_key)

    @staticmethod
    def _stop_event_quietly(event: "AstrMessageEvent") -> None:
        """静默拦截时顺手阻止后续/AI 回复。

        不发任何消息时，若不 stop_event，宿主的 LLM 管线可能对同一条指令再答
        一次——用户看到的就是“关闭的功能还在说话”。测试替身没有 stop_event 时
        跳过；stop 本身失败也不影响静默（fail-open）。
        """
        stop = getattr(event, "stop_event", None)
        if not callable(stop):
            return
        try:
            stop()
        except Exception as e:
            logger.debug(f"[Gate] stop_event 失败，静默不受影响: {e}")

    def _player_cooldown_block(
        self,
        event: "AstrMessageEvent",
        action: str,
        message: str,
        seconds: Optional[int] = None,
    ) -> Tuple[bool, Optional[str]]:
        """玩家指令冷却判定；返回 `(是否拦截, 提示文案)`。

        `seconds` 省略时走 `player_cooldown_seconds`（600 档，最低 600）；
        120 档（赠送/祈愿/抽奖/分解）调用方显式传
        `constants.INTERACTION_COOLDOWN_SECONDS`。
        """
        if seconds is None:
            seconds = self._player_cooldown_seconds()
        key = f"{event.get_sender_id()}:{action}"
        return cooldown_check(self.cooldown_manager, key, seconds, message)

    def _player_cooldown_start(
        self,
        event: "AstrMessageEvent",
        action: str,
        seconds: Optional[int] = None,
    ) -> None:
        """开启一个新的冷却窗口。"""
        if seconds is None:
            seconds = self._player_cooldown_seconds()
        if seconds > 0:
            self.cooldown_manager.set_cooldown(f"{event.get_sender_id()}:{action}")

    def _player_cooldown_clear(self, event: "AstrMessageEvent", action: str) -> None:
        """清除冷却（用于失败回滚：失败不应烧掉窗口）。"""
        self.cooldown_manager.clear_cooldown(f"{event.get_sender_id()}:{action}")

    async def _gate_actor_player(self, event: "AstrMessageEvent"):
        """闸门要判定的"发起人"玩家：QQ 绑定优先，回退名片宽松识别。

        识别不到就放行（fail-open）：用弱身份"把人拦下来"比放过去更糟——
        名片可以随便改，冒充者若能让别人被拦住，就成了新的骚扰手段；
        而冒充别人只会把冒充者自己挡住，没有伤害面。
        """
        resolver = getattr(self, "_resolve_self_player_lenient", None)
        if resolver is None:
            return None
        try:
            return await resolver(event)
        except Exception:
            return None

    async def _status_blocked(self, event: "AstrMessageEvent", action: Optional[str]) -> Optional[str]:
        """状态阻断判定：返回提示文案，未被阻断返回 None。"""
        if not action or action not in ACTION_LABELS:
            return None

        player = await self._gate_actor_player(event)
        if not player:
            return None

        statuses = await self.db_manager.get_player_statuses(player.group_id, player.player_id)
        for status in statuses:
            blocked = {a.strip() for a in str(status.get("block_actions") or "").split(",") if a.strip()}
            if action in blocked:
                return STATUS_BLOCKED_MSG.format(
                    status=status.get("status_name", ""), action=ACTION_LABELS[action]
                )
        return None

    async def _gate(self, event: "AstrMessageEvent", action: Optional[str] = None) -> Tuple[bool, Optional[str]]:
        """执行前的统一检查。

        返回 `(是否拦截, 提示文案)`；文案为 None 表示**静默**拦截（不回复任何内容）。
        注意两种静默不同：群访问控制不抢事件（让其他插件/AI 正常处理）；
        功能开关关闭则 stop_event（这是本插件的指令，关掉后不该再由 AI 代答）。
        """
        group_id = self._get_group_id(event)
        if not group_id or self._group_access_blocked(group_id):
            return True, None

        blocked = getattr(getattr(self, 'db_manager', None), 'identity_blocked', None)
        if blocked and blocked(group_id):
            return True, '本群玩家身份数据冲突，请联系管理员检查迁移日志。'

        if self._feature_disabled(action):
            feature_key = ACTION_FEATURE.get(action or "", "")
            logger.debug(
                f"[Gate] 「{FEATURE_LABELS.get(feature_key, feature_key)}」已关闭，静默跳过"
            )
            self._stop_event_quietly(event)
            return True, None

        status_msg = await self._status_blocked(event, action)
        if status_msg:
            return True, status_msg

        return False, None
