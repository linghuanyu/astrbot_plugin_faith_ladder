"""
祈愿试炼（组队）业务逻辑。

模型（要点在 `db_manager` 的祈愿试炼一节有更细的说明）：

- 队伍满员即自动「发车」，每位成员获得一条**以队名命名的状态**，到期时间 = 队伍的
  `expire_at`（发车日 + `wish_status_days`）。
- 发车后到 `expire_at` 之前这段窗口里，**名单是活的**：补位、移出、换人都要同步状态。
- 名额按 `slot_date`（= 发起日 + 状态天数）的星期算，目的是控制节奏（本群每天一场）。
  **从不解析队名**——队名由系统生成、诸神可改，规则必须与名字无关。

本模块只出文案与结果码，不 import AstrBot，也不负责发送（mixin 负责送到哪里）。

回执与播报分成两个通道：`reply` 回给发起者，`broadcasts` 发到群里。两者都由这里
决定内容——因为「该说什么」是业务，而「发到哪里」是通道。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, List, Optional, Tuple

from astrbot_plugin_faith_ladder import constants
from astrbot_plugin_faith_ladder.db_manager import (
    BEIJING_TZ,
    STATUS_SOURCE_WISH,
    WISH_DEPARTED,
    WISH_DISBANDED,
    WISH_RECRUITING,
    WISH_VOIDED,
)
from astrbot_plugin_faith_ladder.messages import PLAYER_NOT_FOUND
from astrbot_plugin_faith_ladder.plugin_config import cfg_get
from astrbot_plugin_faith_ladder.wish_messages import pick_wish_line
from astrbot_plugin_faith_ladder.text_utils import render_template

logger = logging.getLogger(__name__)

# 周一 … 周日（datetime.weekday() 的 0..6）
WEEKDAY_LABELS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")

# 队伍至少两人：一人成不了「一起被记住」
MIN_CAPACITY = 2

# 「加开」值的上限（累计）：防手滑，单日最多 = 星期表 + 9
MAX_SLOT_BONUS = 9

# 队伍状态 → 展示名
STATUS_LABELS = {
    WISH_RECRUITING: "招募中",
    WISH_DEPARTED: "已发车",
    WISH_DISBANDED: "已解散",
    WISH_VOIDED: "未能成行",
}


def _utc_stamp(when: datetime) -> str:
    return when.strftime("%Y-%m-%d %H:%M:%S")


def _utc_cutoff(minutes: int) -> str:
    """minutes 分钟之前的 UTC 时间戳（用于超时/提醒的判定列）。"""
    return _utc_stamp(datetime.now(timezone.utc) - timedelta(minutes=minutes))


@dataclass
class WishOutcome:
    """一次操作的结果：回执（给发起者）+ 播报（给群里）。"""

    ok: bool
    code: str
    reply: str = ""
    broadcasts: List[str] = field(default_factory=list)


class _WishJoinFailed(Exception):
    """random_self 内部：入队失败时必须回滚同一事务里先前的退队。"""

    def __init__(self, outcome: WishOutcome):
        super().__init__(outcome.code)
        self.outcome = outcome


class WishService:
    """祈愿试炼的玩家侧、诸神侧操作与调度入口。"""

    def __init__(self, db, get_config: Callable[[], dict]):
        """注入数据库与配置读取器。

        get_config 返回 AstrBot 的配置 dict；类型转换与默认值一律走 `cfg_get`
        （schema 是唯一事实来源），所以这里不重复写 int()/str() 兜底。
        """
        self.db = db
        self._get_config = get_config

    # ── 配置 ──

    # 3.10.1 起除 groups / weekly_limits 外，其它数值固定为代码常量。
    def _cfg(self, key: str):
        return cfg_get(self._get_config() or {}, key)

    def default_capacity(self) -> int:
        return constants.WISH_DEFAULT_CAPACITY

    def max_capacity(self) -> int:
        return constants.WISH_MAX_CAPACITY

    def name_max_length(self) -> int:
        return constants.WISH_NAME_MAX_LENGTH

    def status_days(self) -> int:
        return constants.WISH_STATUS_DAYS

    def status_keep(self) -> int:
        return constants.WISH_STATUS_KEEP

    def list_limit(self) -> int:
        """本群同时允许的招募中队伍数（同时也是大厅展示上限）。"""
        return constants.WISH_LIST_LIMIT

    def broadcast_throttle_seconds(self) -> int:
        """同一人在同一群重复**发起**时的播报节流窗口（秒）；0 = 不节流。"""
        return constants.WISH_BROADCAST_THROTTLE_SECONDS

    def reminder_minutes(self) -> int:
        """缺人提醒间隔；0 = 不提醒。"""
        return constants.WISH_REMINDER_MINUTES

    def disband_minutes(self) -> int:
        """招募等待上限；0 = 不自动解散。"""
        return constants.WISH_DISBAND_MINUTES

    def groups(self) -> List[str]:
        raw = self._cfg("wish_groups") or []
        return [str(g).strip() for g in raw if str(g).strip()]

    def _identity_blocked(self, group_id: str) -> bool:
        """身份冲突群暂停一切祈愿写操作（命令层 gate 之外的后台入口）。"""
        check = getattr(self.db, 'identity_blocked', None)
        return bool(check and check(group_id))

    def weekly_limits(self) -> List[int]:
        """名额表：索引 0..6 = 周一..周日，值 = 该日期允许成功发车的队伍数（0 = 不安排）。

        索引按 `slot_date` 的星期取，而 `slot_date` = 发起日 + 状态天数，所以实际
        关闭的日子比「名字里那个日期」早若干天（默认 3 天）。这是刻意的：规则管的是
        「状态什么时候到期」，而不是「今天能不能玩」。
        """
        raw = list(self._cfg("wish_weekly_limits") or [])
        limits: List[int] = []
        for item in raw[:7]:
            try:
                limits.append(max(0, int(item)))
            except (TypeError, ValueError):
                limits.append(0)
        while len(limits) < 7:
            limits.append(limits[-1] if limits else 1)
        return limits

    # ── 日期与名额 ──

    def now(self) -> datetime:
        """当前时间（北京时区）。测试覆盖此方法即可控制日期与名额。"""
        return datetime.now(BEIJING_TZ)

    def slot_date_of(self, now: Optional[datetime] = None) -> str:
        """名额归属日期 = 发起日 + 状态天数。"""
        return ((now or self.now()) + timedelta(days=self.status_days())).strftime("%Y-%m-%d")

    def create_date_of(self, now: Optional[datetime] = None) -> str:
        """发起日（北京日期）。"""
        return (now or self.now()).strftime("%Y-%m-%d")

    def weekly_slot_limit(self, slot_date: str) -> int:
        """**只按星期表**算的名额（不含加开）。

        取名刻意带上 weekly：凡是「要不要放行」的判断都必须走 `slot_quota`（它含加开），
        用这个纯函数去拦人就会漏掉加开——曾经因此在 join 路径上造出过「发起放行、
        加入被拦、还不被清理」的卡死队伍。
        `next_open_day` 用它是对的：加开只对「今天发起对应的那个日期」生效，
        不影响「下一次可发起的日子」的推算。
        """
        weekday = datetime.strptime(slot_date, "%Y-%m-%d").weekday()
        return self.weekly_limits()[weekday]

    async def slot_bonus(self, group_id: str, slot_date: str) -> int:
        """该日期的「加开」值（没有则 0）。只用于展示，判断走 `slot_quota`。"""
        return await self.db.get_slot_bonus(group_id, slot_date)

    # ── 发起播报的同人节流 ──

    def _announce_map(self) -> dict:
        """(群, 人) → 上次发起播报时间。惰性初始化，便于测试替身直接用它。"""
        if not hasattr(self, "_broadcast_last"):
            self._broadcast_last = {}
        return self._broadcast_last

    def _claim_create_announcement(self, group_id: str, player_id: str) -> bool:
        """这次发起是否还要往群里播报（窗口内重复发起就不播）。

        节流**只压播报、不压动作**：发起照常成功。用 `self.now()` 而不是 time.time()，
        这样测试里那个可控时钟能直接验证窗口；条目在每次调用时顺手清过期，
        字典大小天然被「窗口内发起过的人」限住。进程重启即忘——噪音控制不需要持久化。
        """
        window = self.broadcast_throttle_seconds()
        if window <= 0:
            return True

        now = self.now()
        cache = self._announce_map()
        key = f"{group_id}:{player_id}"
        last = cache.get(key)
        announce = last is None or (now - last).total_seconds() >= window

        for stale in [k for k, ts in cache.items() if (now - ts).total_seconds() >= window]:
            del cache[stale]
        # 无论这次播不播都刷新时间戳：节流的承诺是「每个人每窗口最多一条播报」
        cache[key] = now
        return announce

    def default_team_name(self, slot_date: str) -> str:
        """默认队名：`%m月%d日` + 祈愿试炼（沿用仓库里唯一的用户可见日期格式）。"""
        day = datetime.strptime(slot_date, "%Y-%m-%d")
        return f"{day.strftime('%m月%d日')}祈愿试炼"

    @staticmethod
    def format_slot(slot_date: str) -> str:
        day = datetime.strptime(slot_date, "%Y-%m-%d")
        return f"{day.strftime('%m月%d日')}（{WEEKDAY_LABELS[day.weekday()]}）"

    def closed_slot_weekdays(self) -> List[str]:
        """名额表里被关闭的星期（用于文案）。

        从配置现算而不是写死：关的是哪几天由 `wish_weekly_limits` 决定，文案必须
        跟着它走——否则改了名额表而文案不变，玩家会照着错的规则理解。
        """
        return [
            WEEKDAY_LABELS[index]
            for index, limit in enumerate(self.weekly_limits())
            if limit <= 0
        ]

    def closed_weekdays_text(self) -> str:
        """「周三、周六」这样的关闭星期列表；一个都没关时返回空串。"""
        return "、".join(self.closed_slot_weekdays())

    def next_open_day(self, now: Optional[datetime] = None, horizon: int = 14) -> Optional[str]:
        """从明天起往后找第一个「可以发起」的日子（YYYY-MM-DD）；找不到返回 None。

        每个日历日对应唯一的名额日期（= 该日 + 状态天数），所以「这一天能不能发起」
        只取决于那一个 slot_date 的星期，不会因为名额已被别人用掉而失效——
        作为「下一次」的答案它是准的。（加开只针对今天那个日期，这里不用管。）
        """
        base = now or self.now()
        for offset in range(1, horizon + 1):
            day = base + timedelta(days=offset)
            if self.weekly_slot_limit(self.slot_date_of(day)) > 0:
                return day.strftime("%Y-%m-%d")
        return None

    def next_open_hint(self, now: Optional[datetime] = None) -> str:
        """「下一次可发起的日子」的文案片段；连找 14 天都没有（名额表全 0）时留空。"""
        nxt = self.next_open_day(now)
        return f"\n下一次可发起的日子：{self.format_slot(nxt)}" if nxt else ""

    async def slot_quota(self, group_id: str, slot_date: str) -> Tuple[int, int]:
        """该名额日期的（**生效上限**, 已用）。生效上限 = 星期表 + 当日加开。

        这是 limit 的唯一出口：`create` / `_join_team` / 大厅 / tick 兜底都走它，
        所以「加开」只要加在这里就全链路生效。**别用 `weekly_slot_limit` 去拦人**
        （那会漏掉加开）。
        """
        limit = self.weekly_slot_limit(slot_date) + await self.slot_bonus(group_id, slot_date)
        return limit, await self.db.slot_usage(group_id, slot_date)

    @staticmethod
    def team_is_joinable(team: dict) -> bool:
        """还能进人的队伍：招募中的，或窗口未关且没满员的已发车队伍。"""
        if len(team["members"]) >= team["capacity"]:
            return False
        if team["status"] == WISH_RECRUITING:
            return True
        if team["status"] != WISH_DEPARTED:
            return False
        expire_at = team.get("expire_at")
        return bool(expire_at) and expire_at > _utc_stamp(datetime.now(timezone.utc))

    # ── 文案 ──

    def _line(self, kind: str, **kwargs) -> str:
        """取并渲染一句祈愿播报。

        走 render_template 而不是 str.format：这里是诸神可覆盖的文案池
        （wish_messages_{池名}），未闭合的 '{' 会让 format 抛 **ValueError**，
        而原先的 try/except 只兜了 KeyError/IndexError——正好漏掉它，
        整条播报丢失。调用点都在「队伍已经出发/已经解散」之后，播报一丢
        用户就再也看不到这次结果。
        """
        template = pick_wish_line(kind, self._get_config())
        if not template:
            return ""
        return render_template(template, kwargs)

    @staticmethod
    def _members_text(team: dict) -> str:
        return "、".join(m["player_name"] for m in team["members"])

    @staticmethod
    def _team_line(team: dict) -> str:
        """一行队伍摘要：队名 + 人数/容量 + 队长 + 状态。"""
        return (
            f"{team['name']}  {len(team['members'])}/{team['capacity']}"
            f"  队长：{team['leader_name']}"
        )

    @staticmethod
    def _quota_text(slot_date: str, limit: int, used: int, bonus: int = 0) -> str:
        """名额现状。`bonus` 是当日加开值，>0 时写明，因为名额从此有两个来源。"""
        label = WishService.format_slot(slot_date)
        if limit <= 0:
            return f"{label}不安排试炼：本群不能发起（名额 0）"
        tail = f"（含今日加开 {bonus}）" if bonus > 0 else ""
        return f"{label}名额：{limit} 支{tail}，已用 {used} 支"

    def _open_status_line(
        self, slot_date: str, limit: int, used: int, bonus: int = 0
    ) -> str:
        """大厅里那句直白的「今天能不能发起」。

        玩家问的是今天，而名额挂在 3 天后的日期上——不直说就得他自己算，所以这里
        直接把结论给出来，再附上名额细节。
        """
        if limit <= 0:
            closed = self.closed_weekdays_text()
            reason = f"本群不安排{closed}的试炼" if closed else "本群没有安排试炼的名额"
            return f"今天无法发起祈愿（{reason}）{self.next_open_hint()}".replace("\n", "；")
        if used >= limit:
            # 把「还想今天再办一场」这条路接上：加开只影响今天那个日期
            return (
                f"今天无法发起祈愿（{self.format_slot(slot_date)}名额已用尽；"
                f"诸神可「祈愿管理 加开」）{self.next_open_hint()}".replace("\n", "；")
            )
        # 不用括号包住名额细节：「（09月27日（周日）名额…）」这种嵌套括号读起来很别扭
        return f"今天可以发起祈愿 · {self._quota_text(slot_date, limit, used, bonus)}"

    def _depart_broadcast(self, team: dict) -> str:
        return self._line(
            "depart", team=team["name"], members=self._members_text(team),
            days=self.status_days(), leader=team["leader_name"],
        )

    def _voided_broadcast(self, team: dict) -> str:
        return self._line(
            "voided", team=team["name"], members=self._members_text(team),
            slot=self.format_slot(team["slot_date"]),
        )

    def _open_broadcast(self, team: dict) -> str:
        return self._line(
            "open", team=team["name"], leader=team["leader_name"],
            count=len(team["members"]), capacity=team["capacity"],
            missing=team["capacity"] - len(team["members"]),
        )

    @staticmethod
    def join_preference(team: dict) -> tuple:
        """不加队名时的挑队顺序：先招募中的队伍，再差得最少的，最后最早发起的。

        为什么是「差得最少」而不是「人最少」：名额按**队伍**算、且只有发车才消耗，
        所以这个玩法的目标是「至少有一支队伍开成」。按人最少挑会让人在两支队之间
        交替流动——各 1 人时来 8 个人，会补成 5/6 和 5/6，**两支都发不了车、双双
        超时**；按差得最少挑，同样这 8 个人里前 5 个就能把一支填满并发车。
        """
        return (
            team["status"] != WISH_RECRUITING,
            team["capacity"] - len(team["members"]),
            team["team_id"],
        )

    # ── 玩家侧 ──

    async def create(
        self, group_id: str, player_id: str, player_name: str,
        capacity: Optional[int] = None,
    ) -> WishOutcome:
        """发起祈愿：名字由系统生成，发起者自动入座。"""
        now = self.now()
        slot_date = self.slot_date_of(now)
        create_date = self.create_date_of(now)

        limit, used = await self.slot_quota(group_id, slot_date)
        if limit <= 0:
            closed = self.closed_weekdays_text()
            return WishOutcome(
                False, "closed_day",
                f"今天无法发起祈愿：队名日期会落在"
                f"{WEEKDAY_LABELS[datetime.strptime(slot_date, '%Y-%m-%d').weekday()]}，"
                f"而本群不安排{closed}的祈愿试炼。"
                f"{self.next_open_hint(now)}\n"
                f"（名额看的是队名里的日期，队名日期 = 发起日 + {self.status_days()} 天）",
            )
        if used >= limit:
            return WishOutcome(
                False, "no_slot",
                f"{self._quota_text(slot_date, limit, used)}\n"
                f"名额已用尽，今天发起也发不了车。{self.next_open_hint(now)}\n"
                f"（诸神想让今天再办一场，可以「祈愿管理 加开」）",
            )

        if capacity is None:
            capacity = self.default_capacity()
        if not isinstance(capacity, int) or capacity < MIN_CAPACITY:
            return WishOutcome(False, "bad_capacity", f"人数至少 {MIN_CAPACITY} 人。")
        if capacity > self.max_capacity():
            return WishOutcome(
                False, "bad_capacity", f"人数最多 {self.max_capacity()} 人。"
            )

        team_id, code = await self.db.create_wish_team(
            group_id, self.default_team_name(slot_date), capacity, player_id, player_name,
            slot_date, create_date,
            recruiting_limit=self.list_limit(),
        )
        if team_id is None:
            return WishOutcome(False, code, self._create_failure(code))

        team = await self.db.get_wish_team(team_id)
        limit, used = await self.slot_quota(group_id, slot_date)
        bonus = await self.slot_bonus(group_id, slot_date)
        reply = (
            f"已发起祈愿：{self._team_line(team)}\n"
            f"缺 {team['capacity'] - len(team['members'])} 人满员即发车，"
            f"满员后全员获得「{team['name']}」状态（{self.status_days()} 天）。\n"
            f"{self._quota_text(slot_date, limit, used, bonus)}"
        )

        broadcasts: List[str] = []
        if self._claim_create_announcement(group_id, player_id):
            broadcast = self._open_broadcast(team)
            if broadcast:
                broadcasts.append(broadcast)
        else:
            # 节流只压播报、不压动作：发起照常成立，只是不再占群版面
            reply += f"\n（{self.broadcast_throttle_seconds()} 秒内重复发起不再播报）"
        return WishOutcome(True, "ok", reply, broadcasts)

    @staticmethod
    def _create_failure(code: str) -> str:
        return {
            "already_in_team": "你已经有队伍在招募了。先「祈愿退出」再来发起。",
            "too_many_teams": "本群同时最多 2 支队伍在招募，等其中一支发车或解散后再发起。",
            "name_taken": "队名已被占用（同名队伍太多），请诸神改名后再试。",
            "player_gone": "玩家信息已变动（可能刚被删号或换绑），请重试。",
        }.get(code, f"发起失败（{code}）。")

    async def join(
        self, group_id: str, player_id: str, player_name: str,
        team_name: Optional[str] = None,
    ) -> WishOutcome:
        """加入队伍：给了队名就找那一支，没给就补最接近满员的那支。"""
        if team_name:
            team = await self.db.get_wish_team_by_name(group_id, team_name.strip())
            if team is None:
                return WishOutcome(False, "not_found", f"本群没有叫「{team_name}」的队伍。")
        else:
            candidates = [
                t for t in await self.db.list_wish_teams(
                    group_id, (WISH_RECRUITING, WISH_DEPARTED)
                )
                if self.team_is_joinable(t)
            ]
            if not candidates:
                return WishOutcome(
                    False, "no_candidates",
                    "本群现在没有可加入的队伍。可以自己发起一场：祈愿组队",
                )
            team = min(candidates, key=self.join_preference)

        return await self._join_team(group_id, team, player_id, player_name)

    async def _join_team(
        self, group_id: str, team: dict, player_id: str, player_name: str
    ) -> WishOutcome:
        """加入的核心：调 DB 层并按结果码出文案。诸神「补位」也走这里。"""
        # 生效上限必须走 slot_quota（含当日加开）：用 weekly_slot_limit 去拦人会让
        # 「靠加开发起出来的队伍」加不进人，而 tick 兜底又认为它未超限、不清它——
        # 卡到 45 分钟超时。
        slot_limit, _used = await self.slot_quota(group_id, team["slot_date"])
        code, updated = await self.db.join_wish_team(
            team["team_id"], group_id, player_id, player_name,
            slot_limit=slot_limit,
            status_days=self.status_days(),
            keep_statuses=self.status_keep(),
        )
        team = updated or team

        if code == "joined":
            return WishOutcome(
                True, code,
                f"已加入 {self._team_line(team)}\n"
                f"缺 {team['capacity'] - len(team['members'])} 人，满员即发车。",
            )
        if code == "replenished":
            return WishOutcome(
                True, code,
                f"已补位到【{team['name']}】（{len(team['members'])}/{team['capacity']}）\n"
                f"你获得状态「{team['name']}」，与队友同一天到期（{team['expire_at']} UTC）。",
            )
        if code == "departed":
            reply = (
                f"{team['name']} 满员发车！\n"
                f"成员：{self._members_text(team)}\n"
                f"全员获得状态「{team['name']}」，至 {team['expire_at']}（UTC）。"
            )
            broadcasts = [self._depart_broadcast(team)]
            for loser in await self.db.void_sibling_teams(group_id, team["slot_date"]):
                text = self._voided_broadcast(loser)
                if text:
                    broadcasts.append(text)
            return WishOutcome(True, code, reply, broadcasts)
        if code == "already_member":
            return WishOutcome(True, code, f"你已经在【{team['name']}】里了。")
        if code == "full":
            return WishOutcome(False, code, f"【{team['name']}】已经满了。")
        if code == "name_conflict":
            return WishOutcome(
                False, code,
                f"你身上已有名为「{team['name']}」的状态，不能加入同名队伍。\n"
                f"可以换一支队伍加入、等那条状态过期，或请诸神用「重命名状态」把它改掉。",
            )
        if code == "already_in_slot":
            return WishOutcome(
                False, code,
                f"你已经参加过 {self.format_slot(team['slot_date'])} 那场试炼了"
                f"（同一个日期只能参与一次）。",
            )
        if code == "already_in_other_team":
            return WishOutcome(
                False, code, "你已经有队伍了。先「祈愿退出」再加入别的队伍。"
            )
        if code == "player_gone":
            return WishOutcome(
                False, code, "玩家信息已变动（可能刚被删号或换绑），请重新发送指令。"
            )
        if code == "no_slot":
            return WishOutcome(
                False, code,
                f"【{team['name']}】对应的 {self.format_slot(team['slot_date'])} "
                f"名额已经用尽，加入了也发不了车。",
            )
        if code == "closed_day":
            return WishOutcome(
                False, code,
                f"本群不安排 {self.format_slot(team['slot_date'])} 的试炼"
                f"（名额为 0），【{team['name']}】无法成行。",
            )
        if code == "window_closed":
            return WishOutcome(
                False, code, f"【{team['name']}】的名单已经定下了（3 天窗口已过）。"
            )
        if code == "voided":
            return WishOutcome(False, code, f"【{team['name']}】未能成行，不能再加入。")
        if code == WISH_DISBANDED:
            return WishOutcome(False, code, f"【{team['name']}】已经解散了。")
        return WishOutcome(False, code, f"加入失败（{code}）。")

    async def leave(self, group_id: str, player_id: str) -> WishOutcome:
        """退出：队长退出即解散（他不能把队伍留给别人）。"""
        code, team = await self.db.leave_wish_team(group_id, player_id)
        if code == "left":
            return WishOutcome(True, code, f"已退出【{team['name']}】。")
        if code == "disbanded":
            return WishOutcome(
                True, code, f"你是队长，「{team['name']}」已随你的退出解散。"
            )
        return WishOutcome(
            False, code,
            "你当前没有招募中的队伍可退。\n"
            "（已发车的队伍名单由诸神调整：祈愿管理 移出 / 换人）",
        )

    async def drop_absent_member(self, group_id: str, qq_id: str) -> bool:
        """群成员被踢/退群时，把它移出活动祈愿队（幂等）。

        招募中与已发车窗口都处理；队长离开时由最早加入的剩余成员接任，
        空队解散。未绑定 QQ 或不在队里返回 False，不产生副作用。
        """
        player = await self.db.get_player_by_qq(group_id, str(qq_id))
        if not player:
            return False
        team = await self.db.get_player_active_wish_team(group_id, player.player_id)
        if not team:
            return False
        code, _ = await self.db.remove_wish_team_member(
            team["team_id"], group_id, player.player_id
        )
        if code != "ok":
            return False
        logger.info(f"[Wish] 群成员离群，已移出祈愿队: {player.player_name} ({qq_id})")
        return True

    async def list_open(self, group_id: str) -> WishOutcome:
        """大厅：本群招募中的队伍 + 今日名额。"""
        teams = await self.db.get_open_wish_teams(group_id)
        # 按「不加队名时的挑队顺序」展示：排在最前的那支就是会被优先补齐的，
        # 否则玩家看到的第 [1] 支与实际会被填的那支不一致
        teams = sorted(teams, key=self.join_preference)
        slot_date = self.slot_date_of()
        limit, used = await self.slot_quota(group_id, slot_date)
        bonus = await self.slot_bonus(group_id, slot_date)

        lines = ["祈愿试炼 · 本群招募中", ""]
        if not teams:
            lines.append("（暂时没有队伍在招募）")
        for index, team in enumerate(teams, start=1):
            missing = team["capacity"] - len(team["members"])
            lines.append(
                f"[{index}] {team['name']}  {len(team['members'])}/{team['capacity']}"
                f"  缺{missing}人  队长：{team['leader_name']}"
            )
            lines.append(f"     成员：{self._members_text(team)}")
        lines += [
            "",
            self._open_status_line(slot_date, limit, used, bonus),
            "参与：祈愿组队 [人数] ／ 祈愿加入 [队名] ／ 祈愿我的",
            "（不加队名时补进最接近满员的那支，也就是排在最前面的那支）",
        ]
        return WishOutcome(True, "ok", "\n".join(lines))

    async def mine(self, group_id: str, player_id: str) -> WishOutcome:
        """我的队伍：招募中或窗口未关的已发车队伍。"""
        team = await self.db.get_player_active_wish_team(group_id, player_id)
        if team is None:
            history = [
                s for s in await self.db.get_player_statuses(group_id, player_id)
                if s.get("source") == STATUS_SOURCE_WISH
            ]
            lines = ["你当前没有参加祈愿试炼。"]
            if history:
                lines.append("")
                lines.append("仍在生效的试炼状态：")
                for status in history:
                    lines.append(f"  {status['status_name']}：剩余{status['remaining_days']}天")
            return WishOutcome(False, "not_found", "\n".join(lines))

        role = "队长" if team["leader_id"] == player_id else "队员"
        lines = [
            f"{STATUS_LABELS.get(team['status'], team['status'])} · {team['name']}",
            f"{len(team['members'])}/{team['capacity']}  你是{role}  队长：{team['leader_name']}",
            f"成员：{self._members_text(team)}",
        ]
        if team["status"] == WISH_DEPARTED:
            lines.append(f"状态到期：{team['expire_at']}（UTC）")
            lines.append("名单在到期前仍可由诸神调整；有空位时任何人都能补位。")
        else:
            lines.append("等满员自动发车。")
        return WishOutcome(True, "ok", "\n".join(lines))

    async def random_self(
        self, group_id: str, player_id: str, player_name: str
    ) -> WishOutcome:
        """随机匹配：把自己丢进最缺人的一支。

        仅当未组队、或自己的队伍只有 1 人时可用——避免把别人从成型的队伍里拽走
        （个人随机不该动到别人的名单）。
        """
        current = await self.db.get_player_active_wish_team(group_id, player_id)
        if current is not None and len(current["members"]) > 1:
            return WishOutcome(
                False, "in_team",
                f"你已经在【{current['name']}】里了（{len(current['members'])} 人）。\n"
                f"随机匹配只在「未组队 / 队伍只有你一人」时可用。",
            )

        candidates = [
            t for t in await self.db.list_wish_teams(group_id, (WISH_RECRUITING,))
            if self.team_is_joinable(t) and not any(
                m["player_id"] == player_id for m in t["members"]
            )
        ]
        if not candidates:
            return WishOutcome(False, "no_candidates", "本群没有可补齐的队伍。可以自己开一支：祈愿组队")

        team = min(candidates, key=self.join_preference)
        if current is not None:
            # 退队与入队必须同一事务：入队失败（满员/名额关闭/玩家变动）时
            # 要能回滚退队，不能把玩家自己的独苗队伍先弄丢。
            try:
                async with self.db.transaction():
                    await self.db.leave_wish_team(group_id, player_id)
                    outcome = await self._join_team(group_id, team, player_id, player_name)
                    if not outcome.ok:
                        raise _WishJoinFailed(outcome)
                    return outcome
            except _WishJoinFailed as failed:
                return failed.outcome
        return await self._join_team(group_id, team, player_id, player_name)

    # ── 诸神侧 ──

    async def _find_team(self, group_id: str, team_name: str):
        team = await self.db.get_wish_team_by_name(group_id, (team_name or "").strip())
        return team

    async def admin_list(self, group_id: str) -> WishOutcome:
        """列表：招募中 + 已发车 + 未能成行（**不含已解散**）。"""
        teams = await self.db.list_wish_teams(
            group_id, (WISH_RECRUITING, WISH_DEPARTED, WISH_VOIDED)
        )
        lines = ["祈愿试炼 · 本群队伍（不含已解散）", ""]
        if not teams:
            lines.append("（暂无记录）")
        for team in teams:
            label = STATUS_LABELS.get(team["status"], team["status"])
            extra = ""
            if team["status"] == WISH_DEPARTED and team["expire_at"]:
                extra = f"  到期：{team['expire_at']}"
            lines.append(
                f"{team['name']}  {len(team['members'])}/{team['capacity']}"
                f"  {label}  队长：{team['leader_name']}{extra}"
            )
            lines.append(f"   成员：{self._members_text(team) or '（空）'}")
        lines += ["", "「祈愿管理 已解散」查看已解散的队伍"]
        return WishOutcome(True, "ok", "\n".join(lines))

    async def admin_list_disbanded(self, group_id: str) -> WishOutcome:
        """已解散：单独查看。"""
        teams = await self.db.list_wish_teams(group_id, (WISH_DISBANDED,))
        lines = ["祈愿试炼 · 已解散的队伍", ""]
        if not teams:
            lines.append("（暂无记录）")
        for team in teams:
            lines.append(
                f"{team['name']}  {len(team['members'])}/{team['capacity']}"
                f"  队长：{team['leader_name']}"
            )
            lines.append(f"   成员：{self._members_text(team) or '（空）'}")
        return WishOutcome(True, "ok", "\n".join(lines))

    async def admin_roster(
        self, group_id: str, team_name: str,
        ladder_delta: int = 0, pilgrimage_delta: int = 0,
    ) -> WishOutcome:
        """名单：给分数就输出可直接粘进「批量录入」的文本，不给就只列队员名。"""
        team = await self._find_team(group_id, team_name)
        if team is None:
            return WishOutcome(False, "not_found", f"本群没有叫「{team_name}」的队伍。")
        names = [m["player_name"] for m in team["members"]]
        if not names:
            return WishOutcome(False, "empty", f"【{team['name']}】没有成员。")

        header = (
            f"{team['name']}  {len(names)}/{team['capacity']}"
            f"  {STATUS_LABELS.get(team['status'], team['status'])}"
        )
        if ladder_delta == 0 and pilgrimage_delta == 0:
            # 两个都 0 的话批量录入会把每个块都丢掉（它要求块内至少有一项变化），
            # 所以退回纯名单，别给出一段粘进去必定报错的文本
            return WishOutcome(
                True, "plain",
                header + "\n\n" + "\n".join(names)
                + "\n\n（要生成可直接粘贴进「批量录入」的文本，"
                  "请带上分数：祈愿管理 名单 <队名> <登神分> <觐见分>）",
            )

        blocks = []
        for name in names:
            parts = [f"【玩家：{name}】"]
            if ladder_delta:
                parts.append(f"【登神之路{ladder_delta:+d}】")
            if pilgrimage_delta:
                parts.append(f"【觐见之梯{pilgrimage_delta:+d}】")
            blocks.append("".join(parts))
        return WishOutcome(
            True, "batch",
            header
            + "\n\n复制下面整段发给「批量录入」（分数已填好，可自行改数）：\n"
            + "\n".join(blocks),
        )

    async def admin_disband(self, group_id: str, team_name: str) -> WishOutcome:
        """解散；已发车的队伍连带撤销全队状态。"""
        team = await self._find_team(group_id, team_name)
        if team is None:
            return WishOutcome(False, "not_found", f"本群没有叫「{team_name}」的队伍。")

        code, updated = await self.db.disband_wish_team(team["team_id"], group_id)
        if code != "ok":
            return WishOutcome(False, code, f"【{team['name']}】已经是{STATUS_LABELS.get(team['status'], team['status'])}了。")
        revoked = f"，并撤销了 {len(updated['members'])} 人的状态" if team["status"] == WISH_DEPARTED else ""
        return WishOutcome(True, "ok", f"已解散【{team['name']}】{revoked}。")

    async def admin_rename(
        self, group_id: str, team_name: str, new_name: str
    ) -> WishOutcome:
        """重命名（诸神是唯一的命名途径）；已发车队伍连带改成员状态名。"""
        new_name = (new_name or "").strip()
        if not new_name:
            return WishOutcome(False, "empty_name", "新队名不能为空。")
        if len(new_name) > self.name_max_length():
            return WishOutcome(
                False, "too_long", f"队名最长 {self.name_max_length()} 个字符。"
            )

        team = await self._find_team(group_id, team_name)
        if team is None:
            return WishOutcome(False, "not_found", f"本群没有叫「{team_name}」的队伍。")

        code, detail = await self.db.rename_wish_team(team["team_id"], group_id, new_name)
        if code == "name_taken":
            return WishOutcome(False, code, f"本群已经有叫「{new_name}」的队伍了。")
        if code != "ok":
            return WishOutcome(False, code, f"改名失败（{code}）。")

        note = ""
        if detail["renamed"] or detail["merged"]:
            note = (
                f"\n已同步成员状态名：改名 {detail['renamed']} 人"
                f"（其中 {detail['merged']} 人与原有同名状态合并，到期时间取更晚的、阻断项保留原有的）"
            )
        if detail["skipped"]:
            note += f"\n有 {detail['skipped']} 人身上没有这条状态，已跳过。"
        return WishOutcome(True, "ok", f"已把【{team_name}】改名为「{new_name}」。{note}")

    async def admin_remove_member(
        self, group_id: str, team_name: str, player_name: str
    ) -> WishOutcome:
        """移出成员：撤销他因这支队拿到的状态。"""
        team = await self._find_team(group_id, team_name)
        if team is None:
            return WishOutcome(False, "not_found", f"本群没有叫「{team_name}」的队伍。")

        target = await self.db.get_player_by_name(group_id, player_name)
        if target is None:
            return WishOutcome(False, "player_not_found", PLAYER_NOT_FOUND.format(name=player_name))

        code, updated = await self.db.remove_wish_team_member(
            team["team_id"], group_id, target.player_id
        )
        if code == "not_member":
            return WishOutcome(False, code, f"{player_name} 不在【{team['name']}】里。")
        if code != "ok":
            return WishOutcome(False, code, f"移出失败（{code}）。")

        lines = [f"已把 {player_name} 移出【{updated['name']}】，并撤销其状态。"]
        if updated["leader_id"] != team["leader_id"]:
            lines.append(f"队长已交给 {updated['leader_name']}。")
        if updated["status"] == WISH_DISBANDED:
            lines.append("队伍已空，随之解散。")
        else:
            lines.append(f"现在 {len(updated['members'])}/{updated['capacity']}，空位可由任何人补上：祈愿加入 {updated['name']}")
        return WishOutcome(True, "ok", "\n".join(lines))

    async def admin_fill_member(
        self, group_id: str, team_name: str, player_name: str
    ) -> WishOutcome:
        """补位：把人强行塞进队伍，满员则照常发车并挂状态。"""
        team = await self._find_team(group_id, team_name)
        if team is None:
            return WishOutcome(False, "not_found", f"本群没有叫「{team_name}」的队伍。")

        target = await self.db.get_player_by_name(group_id, player_name)
        if target is None:
            return WishOutcome(False, "player_not_found", PLAYER_NOT_FOUND.format(name=player_name))

        return await self._join_team(group_id, team, target.player_id, target.player_name)

    async def admin_swap(
        self, group_id: str, team_name: str, out_name: str, in_name: str
    ) -> WishOutcome:
        """换人：把 out_name 的房间状态转移到 in_name 身上。"""
        team = await self._find_team(group_id, team_name)
        if team is None:
            return WishOutcome(False, "not_found", f"本群没有叫「{team_name}」的队伍。")

        out_player = await self.db.get_player_by_name(group_id, out_name)
        if out_player is None:
            return WishOutcome(False, "player_not_found", PLAYER_NOT_FOUND.format(name=out_name))
        in_player = await self.db.get_player_by_name(group_id, in_name)
        if in_player is None:
            return WishOutcome(False, "player_not_found", PLAYER_NOT_FOUND.format(name=in_name))

        code, updated = await self.db.swap_wish_team_member(
            team["team_id"], group_id, out_player.player_id, in_player.player_id,
            in_player.player_name, keep_statuses=self.status_keep(),
        )
        if code == "same_player":
            return WishOutcome(False, code, "被换下与接替的是同一个人。")
        if code == "not_member":
            return WishOutcome(False, code, f"{out_name} 不在【{team['name']}】里。")
        if code == "already_member":
            return WishOutcome(False, code, f"{in_name} 已经在这支队里了。")
        if code == "in_has_team":
            return WishOutcome(
                False, code, f"{in_name} 已经有别的队伍了，先移出再换。"
            )
        if code == "in_in_slot":
            return WishOutcome(
                False, code,
                f"{in_name} 已经参加过 {self.format_slot(team['slot_date'])} 那场试炼了。",
            )
        if code == "in_name_conflict":
            return WishOutcome(
                False, code, f"{in_name} 身上已有名为「{team['name']}」的状态。"
            )
        if code == "player_gone":
            return WishOutcome(
                False, code, f"{in_name} 的玩家信息已变动（可能刚被删号或换绑），请重试。"
            )
        if code != "ok":
            return WishOutcome(False, code, f"换人失败（{code}）。")

        lines = [f"已把【{updated['name']}】的 {out_name} 换成 {in_name}。"]
        if updated["status"] == WISH_DEPARTED and updated["expire_at"]:
            lines.append(
                f"{in_name} 获得状态「{updated['name']}」，到期时间与队友一致"
                f"（{updated['expire_at']} UTC）。"
            )
        lines.append(f"名单：{self._members_text(updated)}")
        # "in" 是 Python 关键字，不能写成 in=…，只能用字典展开传（文案里的占位符保持 {in}）
        broadcast = self._line(
            "swap", **{"team": updated["name"], "out": out_name, "in": in_name}
        )
        return WishOutcome(True, "ok", "\n".join(lines), [broadcast] if broadcast else [])

    async def admin_swap_players(
        self, group_id: str, out_name: str, in_name: str
    ) -> WishOutcome:
        """换人（不带队名）：由「被换下的人」所在的那支队伍决定是哪一支。

        一个人同时只可能在一支进行中的队伍里（一人一队），所以这里不会有歧义——
        诸神不必先查队名。
        """
        out_player = await self.db.get_player_by_name(group_id, out_name)
        if out_player is None:
            return WishOutcome(False, "player_not_found", PLAYER_NOT_FOUND.format(name=out_name))

        team = await self.db.get_player_active_wish_team(group_id, out_player.player_id)
        if team is None:
            return WishOutcome(
                False, "not_member", f"{out_name} 不在任何进行中的队伍里。"
            )
        return await self.admin_swap(group_id, team["name"], out_name, in_name)

    async def admin_extend(
        self, group_id: str, team_name: str, days: int
    ) -> WishOutcome:
        """延期：改队伍的到期时间，全队状态同步到新值。"""
        team = await self._find_team(group_id, team_name)
        if team is None:
            return WishOutcome(False, "not_found", f"本群没有叫「{team_name}」的队伍。")

        code, updated = await self.db.extend_wish_team_expiry(
            team["team_id"], group_id, days, keep_statuses=self.status_keep()
        )
        if code == "invalid_days":
            return WishOutcome(False, code, "天数必须是正整数（延期只延不缩）。")
        if code == "not_departed":
            return WishOutcome(False, code, "这支队伍还没发车，没有可延期的状态。")
        if code != "ok":
            return WishOutcome(False, code, f"延期失败（{code}）。")

        return WishOutcome(
            True, "ok",
            f"已把【{updated['name']}】全队状态延期 {days} 天，"
            f"新的到期时间：{updated['expire_at']}（UTC）。\n"
            f"成员：{self._members_text(updated)}",
        )

    async def admin_stats(self, group_id: str, days: int = 7) -> WishOutcome:
        """近期运行统计：发起、发车、参与，以及卡在哪一步。

        存在的理由：调参要看的是「发起多不多、发车成不成」，而这些数只有裸 SQL 能取。
        没有这个出口，「按数据调参」就只是一句愿望。
        """
        days = max(1, min(int(days or 7), 365))
        since = (self.now() - timedelta(days=days - 1)).strftime("%Y-%m-%d")
        data = await self.db.wish_team_stats(group_id, since)
        teams = data["teams"]
        if not teams:
            return WishOutcome(
                True, "ok",
                f"祈愿试炼 · 近 {days} 天\n\n本群没有开过团。\n"
                f"（先确认本群在 wish_groups 里，再看今天是不是关闭日："
                f"「祈愿」大厅会直接告诉你）",
            )

        def by_status(name): return [t for t in teams if t["status"] == name]

        departed = by_status(WISH_DEPARTED)
        voided = by_status(WISH_VOIDED)
        recruiting = by_status(WISH_RECRUITING)
        unfilled = by_status(WISH_DISBANDED)   # 超时/队长退出/诸神解散——都属没凑够
        finished = len(departed) + len(voided) + len(unfilled)

        joined = sum(t["members"] for t in teams)
        seats = sum(t["capacity"] for t in departed)
        filled = sum(t["members"] for t in departed)
        rate = f"{len(departed) * 100 // finished}%" if finished else "—"
        fill = f"{filled * 100 // seats}%" if seats else "—"

        lines = [
            f"祈愿试炼 · 近 {days} 天",
            "",
            f"发起 {len(teams)} 次：发车 {len(departed)}、未能成行 {len(voided)}、"
            f"没凑够 {len(unfilled)}"
            + (f"、仍在招募 {len(recruiting)}" if recruiting else ""),
            f"发车率 {rate}（已结束的 {finished} 支里）",
            f"参与 {joined} 人次，去重 {data['players']} 人",
            f"发车队伍平均满员率 {fill}",
            "",
            "怎么看：发起少 = 没人想玩（考虑给它一点产出）；"
            "发起多而发车少 = 凑不齐人（调小 wish_default_capacity，或拉长 wish_disband_minutes）。",
        ]
        return WishOutcome(True, "ok", "\n".join(lines))

    async def admin_bonus(self, group_id: str, delta: int = 1) -> WishOutcome:
        """「仅今天加开」：给今天发起对应的那个队名日期临时加名额。

        只写今天那个日期，所以**次日自动失效是天然的**——明天的队名日期是另一个日期，
        这条记录不会再被读到，不需要任何过期逻辑。`delta = 0` 表示清除（名额回到只看
        星期表）。加开值累计有上限（`MAX_SLOT_BONUS`），防手滑。
        """
        slot_date = self.slot_date_of()
        weekly = self.weekly_slot_limit(slot_date)
        code, extra = await self.db.add_slot_bonus(
            group_id, slot_date, delta, MAX_SLOT_BONUS
        )
        if code == "capped":
            return WishOutcome(
                False, code,
                f"加开值最多 {MAX_SLOT_BONUS} 场（当前已是 {extra} 场），这次没有改动。",
            )

        if delta == 0 or extra == 0:
            return WishOutcome(
                True, "ok",
                f"已清除 {self.format_slot(slot_date)} 的加开，"
                f"名额回到星期表的 {weekly} 支。",
            )

        limit, used = await self.slot_quota(group_id, slot_date)
        verb = "加开" if delta > 0 else "减少"
        return WishOutcome(
            True, "ok",
            f"已为 {self.format_slot(slot_date)} {verb} {abs(delta)} 场"
            f"（星期表 {weekly} + 加开 {extra} = {limit} 场）。\n"
            f"仅对今天发起的队伍生效，明天自动失效。\n"
            f"{self._quota_text(slot_date, limit, used, extra)}",
        )

    async def admin_clear(self, group_id: str) -> WishOutcome:
        """清空队伍记录，并释放当天名额（逃生口）。"""
        count = await self.db.clear_wish_teams(group_id)
        slot_date = self.slot_date_of()
        limit, used = await self.slot_quota(group_id, slot_date)
        return WishOutcome(
            True, "ok",
            f"已清空本群 {count} 支队伍记录。\n"
            f"当天名额已释放：{self._quota_text(slot_date, limit, used)}\n"
            f"（已经发出去的状态不受影响，要撤用「移除状态」）",
        )

    # ── 调度入口 ──

    async def tick(self) -> List[Tuple[str, str]]:
        """每 30 秒调用一次：解散超时队伍 → 名额兜底 → 给到点的队伍发提醒。

        返回 [(群号, 播报文案)]，由 mixin 负责送到群里（并施加群访问控制的静默规则）。

        三件事的顺序是刻意的：
        - 先超时解散（那些队伍已经不在招募中了，不该再参与后面的判断）
        - 再名额兜底，且**兜底排在提醒之前**：否则同一 tick 里会先给一支马上要被宣判
          的队伍发「缺人提醒」，两条消息自相矛盾
        - 最后才是提醒

        `get_open_wish_teams` 被提到公共位置：兜底与提醒都要用这份列表，而兜底**不能**
        挂在 `remind > 0` 里面——那样「把 `wish_reminder_minutes` 设成 0」会连带关掉
        兜底，而且不报错（有测试专门钉住这条）。
        """
        out: List[Tuple[str, str]] = []
        blocked_groups = [g for g in self.groups() if self._identity_blocked(g)]

        minutes = self.disband_minutes()
        if minutes > 0:
            try:
                stale_teams = await self.db.disband_stale_wish_teams(
                    _utc_cutoff(minutes), exclude_groups=blocked_groups,
                )
            except Exception as e:
                logger.error(f"[Wish] 超时解散扫描失败，本轮跳过: {e}")
                stale_teams = []
            for team in stale_teams:
                if not team["members"]:
                    continue  # 空队不吵人
                if str(team["group_id"]) not in self.groups():
                    continue
                text = self._line(
                    "timeout", team=team["name"], count=len(team["members"]),
                    capacity=team["capacity"],
                )
                if text:
                    out.append((str(team["group_id"]), text))

        remind = self.reminder_minutes()
        cutoff = _utc_cutoff(remind) if remind > 0 else None

        for group_id in self.groups():
            if self._identity_blocked(group_id):
                logger.debug(f"[Wish] 群 {group_id} 身份数据冲突，跳过本轮定时处理")
                continue
            try:
                teams = await self.db.get_open_wish_teams(group_id)
                if not teams:
                    continue

                out.extend(await self._sweep_exhausted_slots(group_id, teams))

                if cutoff is None:
                    continue
                for team in teams:
                    if len(team["members"]) >= team["capacity"]:
                        continue
                    if not await self.db.claim_wish_reminder(team["team_id"], cutoff):
                        continue  # 这个窗口已经被别的 tick 认领过了
                    limit, used = await self.slot_quota(group_id, team["slot_date"])
                    text = self._line(
                        "remind", team=team["name"], count=len(team["members"]),
                        capacity=team["capacity"],
                        missing=team["capacity"] - len(team["members"]),
                        minutes=remind,
                    )
                    if text:
                        out.append((group_id, f"{text}\n{self._quota_text(team['slot_date'], limit, used)}"))
            except Exception as e:
                # 一个群的数据/配置出错不能阻断后面所有群的提醒与兜底。
                logger.error(f"[Wish] 群 {group_id} 定时处理失败: {e}")
                continue
        return out

    async def _sweep_exhausted_slots(self, group_id: str, teams: List[dict]) -> List[Tuple[str, str]]:
        """名额已用尽（或为 0）的日期下，其余招募中的队伍一律判「未能成行」。

        为什么需要它：`void_sibling_teams` 只在「某队发车」那一刻触发，所以诸神中途
        把名额表调小、或对某个日期用了 `加开 0` 之后，已经存在的队伍会卡在「加不进人、
        也发不了车」的状态里干等到超时。这里每个 tick 重算一次，让配置变化立刻生效。

        返回 [(群号, 播报)]。
        """
        out: List[Tuple[str, str]] = []
        seen: set = set()
        for team in teams:
            slot_date = team["slot_date"]
            if slot_date in seen:
                continue
            seen.add(slot_date)
            limit, used = await self.slot_quota(group_id, slot_date)
            if limit > 0 and used < limit:
                continue
            for loser in await self.db.void_sibling_teams(group_id, slot_date):
                text = self._voided_broadcast(loser)
                if text:
                    out.append((group_id, text))
        return out

