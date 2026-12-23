"""道具抽奖 / 信仰点业务逻辑。

不 import AstrBot；JSON 道具库、概率、保底、分解、发扣点、落账都在这里。
所有写入由 service 的 db.transaction() 包住；被调用的 DB 方法一律 commit=False。
"""

from __future__ import annotations

import json
import os
import random
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from astrbot_plugin_faith_ladder import constants
from astrbot_plugin_faith_ladder import lottery_messages as messages
from astrbot_plugin_faith_ladder.item_utils import (
    VALID_GRADES,
    format_item_display,
    parse_item_full_name,
)
from astrbot_plugin_faith_ladder.models import VALID_FAITHS

try:
    from astrbot.api import logger
except ImportError:  # 无 AstrBot 环境（如测试）
    import logging
    logger = logging.getLogger(__name__)


@dataclass
class LotteryDraw:
    kind: str  # "item" | "none"
    item_name: str = ""
    grade: Optional[str] = None
    converted_points: int = 0
    forced: bool = False
    faith: Optional[str] = None


@dataclass
class LotteryOutcome:
    ok: bool
    code: str
    reply: str = ""
    balance: Optional[int] = None
    draws: List[LotteryDraw] = field(default_factory=list)
    pity: int = 0
    forced: int = 0
    converted_points: int = 0
    points: int = 0
    rate_crossed: bool = False
    rate_notice: str = ""
    group_invested: Optional[int] = None


@dataclass
class PoolState:
    items: List[dict] = field(default_factory=list)
    by_grade: Dict[str, List[dict]] = field(default_factory=dict)
    counts: Dict[str, int] = field(default_factory=dict)
    total: int = 0
    complete: bool = False
    missing_file: bool = False
    errors: List[str] = field(default_factory=list)


class LotteryService:
    """抽奖与信仰点。"""

    def __init__(
        self,
        db,
        capacity_getter: Optional[Callable[[], int]] = None,
        pool_path: Optional[Path] = None,
    ):
        self.db = db
        self._capacity_getter = capacity_getter or (lambda: 0)
        self.pool_path = Path(pool_path) if pool_path else db.data_dir / "lottery_pool.json"
        self._pool_cache_key: Optional[Tuple[int, int]] = None
        self._pool_cache: Optional[PoolState] = None

    # ── 奖池 JSON ──

    def _capacity(self) -> int:
        try:
            return max(0, int(self._capacity_getter()))
        except (TypeError, ValueError):
            return 0

    def _ensure_pool_file(self) -> None:
        """只在缺失时从 example 原子复制一次；之后永不覆盖手动文件。"""
        if self.pool_path.exists():
            return
        template = Path(__file__).with_name("lottery_pool.example.json")
        if not template.exists():
            return
        try:
            self.pool_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.pool_path.with_name(self.pool_path.name + ".tmp")
            tmp.write_text(template.read_text(encoding="utf-8"), encoding="utf-8")
            os.replace(tmp, self.pool_path)
            logger.info(f"[Lottery] 已从模板创建道具库: {self.pool_path}")
        except OSError as e:
            logger.error(f"[Lottery] 创建道具库失败: {e}")

    @staticmethod
    def _valid_item_name(name: str) -> bool:
        if not name or len(name) > constants.LOTTERY_POOL_ITEM_NAME_MAX_LENGTH:
            return False
        if any(ch.isspace() for ch in name):
            return False
        if any(ord(ch) < 32 or ord(ch) == 127 for ch in name):
            return False
        _, grade = parse_item_full_name(name)
        return grade not in VALID_GRADES

    def _parse_pool(self, text: str) -> PoolState:
        state = PoolState(by_grade={"A": [], "B": [], "C": []}, counts={"A": 0, "B": 0, "C": 0})
        try:
            data = json.loads(text)
        except (TypeError, ValueError) as e:
            state.errors.append(f"JSON 解析失败: {e}")
            return state
        if not isinstance(data, dict):
            state.errors.append("顶层必须是 JSON 对象")
            return state

        seen_faiths = set()
        seen_names = set()
        for faith, value in data.items():
            if str(faith).startswith("_"):
                continue
            if faith not in VALID_FAITHS:
                state.errors.append(f"未知信仰: {faith}")
                continue
            if faith in seen_faiths:
                state.errors.append(f"重复信仰: {faith}")
                continue
            seen_faiths.add(faith)
            if not isinstance(value, dict):
                state.errors.append(f"{faith} 的值必须是对象")
                continue
            extra = {k for k in value if not str(k).startswith("_") and k not in ("C", "B", "A")}
            if extra:
                state.errors.append(f"{faith} 有未知等级键: {','.join(sorted(extra))}")
            for grade in ("C", "B", "A"):
                arr = value.get(grade)
                if not isinstance(arr, list):
                    state.errors.append(f"{faith}.{grade} 必须是数组")
                    continue
                expected = constants.LOTTERY_POOL_PER_FAITH[grade]
                if len(arr) != expected:
                    state.errors.append(
                        f"{faith}.{grade} 需要 {expected} 件，当前 {len(arr)} 件"
                    )
                for raw in arr:
                    if not isinstance(raw, str):
                        state.errors.append(f"{faith}.{grade} 含非字符串")
                        continue
                    name = raw.strip()
                    if not self._valid_item_name(name):
                        state.errors.append(f"非法道具名: {raw!r}")
                        continue
                    if name in seen_names:
                        state.errors.append(f"道具名重复: {name}")
                        continue
                    seen_names.add(name)
                    item = {"faith": faith, "grade": grade, "name": name}
                    state.items.append(item)
                    state.by_grade[grade].append(item)
                    state.counts[grade] += 1

        missing = [f for f in VALID_FAITHS if f not in seen_faiths]
        if missing:
            state.errors.append("缺少信仰: " + "、".join(missing))
        state.total = len(state.items)
        expected_total = len(VALID_FAITHS) * sum(constants.LOTTERY_POOL_PER_FAITH.values())
        state.complete = (
            not state.errors
            and not missing
            and state.total == expected_total
            and state.counts == {
                "A": len(VALID_FAITHS),
                "B": len(VALID_FAITHS) * 2,
                "C": len(VALID_FAITHS) * 2,
            }
        )
        return state

    def pool_status(self) -> PoolState:
        """读取并缓存道具库；手动改文件按 mtime/size 生效。"""
        self._ensure_pool_file()
        try:
            stat = self.pool_path.stat()
            key = (stat.st_mtime_ns, stat.st_size)
        except OSError:
            state = PoolState(by_grade={"A": [], "B": [], "C": []}, counts={"A": 0, "B": 0, "C": 0})
            state.missing_file = True
            state.errors.append("未找到 lottery_pool.json")
            self._pool_cache_key = None
            self._pool_cache = state
            return state
        if self._pool_cache is not None and self._pool_cache_key == key:
            return self._pool_cache
        try:
            text = self.pool_path.read_text(encoding="utf-8")
        except OSError as e:
            state = PoolState(by_grade={"A": [], "B": [], "C": []}, counts={"A": 0, "B": 0, "C": 0})
            state.errors.append(f"读取失败: {e}")
            self._pool_cache_key = key
            self._pool_cache = state
            return state
        state = self._parse_pool(text)
        self._pool_cache_key = key
        self._pool_cache = state
        return state

    # ── 奖池写入（抽奖录入） ──

    def _backup_dir(self):
        return self.pool_path.parent / "backups"

    def _backup_pool_file(self) -> Path:
        """把当前奖池文件复制到 backups/，返回备份路径；失败抛 OSError。"""
        backup_dir = self._backup_dir()
        backup_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        backup_path = backup_dir / f"lottery_pool_backup_{timestamp}.json"
        suffix = 1
        while backup_path.exists():
            backup_path = backup_dir / f"lottery_pool_backup_{timestamp}_{suffix}.json"
            suffix += 1
        tmp = backup_path.with_name(backup_path.name + ".tmp")
        tmp.write_bytes(self.pool_path.read_bytes())
        os.replace(tmp, backup_path)
        self._prune_pool_backups(backup_dir)
        return backup_path

    @staticmethod
    def _prune_pool_backups(backup_dir: Path) -> None:
        """只保留最新 LOTTERY_POOL_BACKUP_KEEP 份奖池备份。"""
        keep = max(1, int(constants.LOTTERY_POOL_BACKUP_KEEP))
        files = sorted(
            backup_dir.glob("lottery_pool_backup_*.json"),
            key=lambda p: (p.stat().st_mtime_ns, p.name),
            reverse=True,
        )
        for old in files[keep:]:
            try:
                old.unlink()
            except OSError as e:
                logger.warning(f"[Lottery] 删除旧奖池备份失败: {old} ({e})")

    def _load_pool_data(self) -> Tuple[Optional[dict], Optional[PoolState]]:
        """读取磁盘上的奖池原始 JSON；文件缺失/损坏/不完整时返回错误状态。"""
        self._ensure_pool_file()
        if not self.pool_path.exists():
            state = PoolState(
                by_grade={"A": [], "B": [], "C": []}, counts={"A": 0, "B": 0, "C": 0}
            )
            state.missing_file = True
            state.errors.append("未找到 lottery_pool.json")
            return None, state
        try:
            text = self.pool_path.read_text(encoding="utf-8")
        except OSError as e:
            state = PoolState(
                by_grade={"A": [], "B": [], "C": []}, counts={"A": 0, "B": 0, "C": 0}
            )
            state.errors.append(f"读取失败: {e}")
            return None, state
        state = self._parse_pool(text)
        if not state.complete:
            return None, state
        try:
            data = json.loads(text)
        except (TypeError, ValueError) as e:
            state.errors.append(f"JSON 解析失败: {e}")
            return None, state
        if not isinstance(data, dict):
            state.errors.append("顶层必须是 JSON 对象")
            return None, state
        return data, state

    def _write_pool_data(self, data: dict) -> Path:
        """校验通过后备份旧文件并原子写入新奖池；清空缓存使其立即生效。"""
        text = json.dumps(data, ensure_ascii=False, indent=2)
        state = self._parse_pool(text)
        if not state.complete:
            detail = "；".join(state.errors) or "奖池不完整"
            raise ValueError(detail)
        backup_path = self._backup_pool_file()
        tmp = self.pool_path.with_name(self.pool_path.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, self.pool_path)
        self._pool_cache_key = None
        self._pool_cache = None
        return backup_path

    def pool_replace_item(
        self,
        faith: str,
        grade: str,
        names: List[str],
        index: Optional[int] = None,
    ) -> dict:
        """「抽奖录入」单条/整组替换。

        返回 `{"ok": bool, "error": str, "changes": [(旧, 新), ...],
        "backup": str, "total": int}`；任何校验失败都不写盘。
        """
        result = {
            "ok": False, "error": "", "changes": [], "backup": "", "total": 0,
            "faith": faith, "grade": grade,
        }
        grade = str(grade or "").strip().upper()
        if faith not in VALID_FAITHS:
            result["error"] = f"未知信仰：{faith}"
            return result
        if grade not in constants.LOTTERY_POOL_PER_FAITH:
            result["error"] = f"未知等级：{grade}"
            return result

        data, state = self._load_pool_data()
        if data is None:
            if state is not None and state.missing_file:
                result["error"] = messages.POOL_MISSING
            else:
                result["error"] = messages.POOL_NOT_READY
            return result

        slots = data.get(faith, {}).get(grade)
        if not isinstance(slots, list):
            result["error"] = messages.POOL_NOT_READY
            return result
        expected = constants.LOTTERY_POOL_PER_FAITH[grade]

        new_names = [str(n).strip() for n in names]
        for name in new_names:
            if not self._valid_item_name(name):
                result["error"] = messages.POOL_INVALID_NAME.format(name=name)
                return result

        if index is not None:
            if not (1 <= index <= expected):
                result["error"] = messages.POOL_BAD_INDEX.format(
                    faith=faith, grade=grade, max=expected
                )
                return result
            if len(new_names) != 1:
                result["error"] = messages.POOL_ENTRY_USAGE
                return result
            positions = [index - 1]
        else:
            if grade == "A" and len(new_names) == 1:
                positions = [0]
            elif len(new_names) == expected:
                positions = list(range(expected))
            else:
                result["error"] = messages.POOL_COUNT_ERROR.format(
                    faith=faith, grade=grade, expected=expected
                )
                return result

        changes = []
        for pos, name in zip(positions, new_names):
            old = slots[pos]
            changes.append((str(old), name))
            slots[pos] = name

        # 全池同名唯一：只检查新名字是否与其他槽位冲突（同槽位原名不算冲突）
        all_names = []
        for f in VALID_FAITHS:
            for g in ("C", "B", "A"):
                arr = data.get(f, {}).get(g)
                if isinstance(arr, list):
                    all_names.extend(str(x).strip() for x in arr)
        counts = Counter(all_names)
        dupes = [n for _, n in changes if counts.get(n, 0) > 1]
        if dupes:
            result["error"] = messages.POOL_DUPLICATE_NAME.format(name=dupes[0])
            return result

        try:
            backup = self._write_pool_data(data)
        except (OSError, ValueError) as e:
            logger.error(f"[Lottery] 奖池写入失败: {e}")
            result["error"] = messages.POOL_WRITE_FAILED.format(reason=e)
            return result

        new_state = self.pool_status()
        result.update(
            ok=True,
            changes=changes,
            backup=str(backup),
            total=new_state.total,
        )
        return result

    # ── 抽奖 ──

    @staticmethod
    def _invest_steps(invested: int) -> int:
        """累计投入档位；A 到 5% 封顶，即最多 4 档。"""
        return max(
            0,
            min(
                int(invested or 0) // constants.LOTTERY_INVEST_UNIT,
                constants.LOTTERY_INVEST_MAX_STEPS,
            ),
        )

    @staticmethod
    def _rates_for_invested(invested: int) -> Tuple[float, float, float]:
        """返回 (A, B, C) 基础掷骰概率；余量为空奖（当前 4%）。"""
        steps = LotteryService._invest_steps(invested)
        return (
            constants.LOTTERY_A_RATE + steps * constants.LOTTERY_INVEST_RATE_STEP,
            constants.LOTTERY_B_RATE,
            constants.LOTTERY_C_RATE - steps * constants.LOTTERY_INVEST_RATE_STEP,
        )

    @staticmethod
    def _roll_grade(invested: int = 0) -> Optional[str]:
        a_rate, b_rate, c_rate = LotteryService._rates_for_invested(invested)
        roll = random.random()
        if roll < a_rate:
            return "A"
        if roll < a_rate + b_rate:
            return "B"
        if roll < a_rate + b_rate + c_rate:
            return "C"
        return None

    async def rate_status(self, group_id: str) -> dict:
        """供「抽奖列表」展示的当前群累计与基础概率。"""
        invested = await self.db.get_lottery_group_invested(group_id)
        steps = self._invest_steps(invested)
        a_rate, b_rate, c_rate = self._rates_for_invested(invested)
        capped = steps >= constants.LOTTERY_INVEST_MAX_STEPS
        return {
            "invested": invested,
            "steps": steps,
            "a_pct": int(round(a_rate * 100)),
            "b_pct": int(round(b_rate * 100)),
            "c_pct": int(round(c_rate * 100)),
            "empty_pct": int(round(constants.LOTTERY_EMPTY_RATE * 100)),
            "next_threshold": (
                None if capped else (steps + 1) * constants.LOTTERY_INVEST_UNIT
            ),
            "capped": capped,
        }

    async def reset_group_invested(self, group_id: str) -> int:
        """清空本群累计抽奖消耗，返回旧值。"""
        return await self.db.reset_lottery_group_invested(group_id)

    async def find_replay(
        self, group_id: str, player_id: str, op_type: str, request_id: Optional[str]
    ) -> Optional[str]:
        if not request_id:
            return None
        row = await self.db.get_economy_op(group_id, player_id, op_type, request_id)
        return (
            messages.format_replay(row["reply_text"], row.get("payload_json"))
            if row else None
        )

    async def draw(
        self, group_id: str, player_id: str, player_name: str,
        count: int = 1, request_id: Optional[str] = None,
    ) -> LotteryOutcome:
        group_id = str(group_id or "").strip()
        if not group_id or group_id.lower() in {"none", "null"}:
            return LotteryOutcome(False, "bad_group", messages.GROUP_ONLY)
        if count not in (1, constants.LOTTERY_TEN_COUNT):
            return LotteryOutcome(False, "bad_count", "抽奖次数无效。")
        cost = constants.LOTTERY_SINGLE_COST if count == 1 else constants.LOTTERY_TEN_COST

        async with self.db.transaction():
            if request_id:
                existing = await self.db.get_economy_op(group_id, player_id, "draw", request_id)
                if existing:
                    return LotteryOutcome(
                        True, "replay",
                        messages.format_replay(
                            existing["reply_text"], existing.get("payload_json")
                        ),
                        balance=existing["balance_after"],
                    )

            pool = self.pool_status()
            if not pool.complete:
                if pool.missing_file:
                    return LotteryOutcome(False, "pool_missing", messages.POOL_MISSING)
                if pool.errors:
                    return LotteryOutcome(False, "pool_invalid", messages.POOL_CONFIG_ERROR)
                return LotteryOutcome(
                    False, "pool_incomplete",
                    messages.POOL_INCOMPLETE.format(have=pool.total, total=80),
                )

            player = await self.db.get_player(group_id, player_id)
            if not player:
                return LotteryOutcome(False, "not_found", messages.NOT_FOUND_PLAYER.format(name=player_name))

            # 本次整批使用抽奖前的全群档位；本次消耗结算后才累计，跨档下一次生效。
            invested_before = await self.db.get_lottery_group_invested(group_id)
            steps_before = self._invest_steps(invested_before)

            status, balance = await self.db.update_faith_points(
                group_id, player_id, -cost,
                operator_id=player_id, reason="道具抽奖",
                commit=False, require_sufficient=True,
            )
            if status == "not_found":
                return LotteryOutcome(False, "not_found", messages.NOT_FOUND_PLAYER.format(name=player_name))
            if status != "ok":
                return LotteryOutcome(
                    False, "insufficient",
                    messages.INSUFFICIENT_POINTS.format(
                        name=player_name, cost=cost, balance=balance or 0
                    ),
                    balance=balance,
                )

            pity = max(0, int(player.lottery_pity or 0))
            draws: List[LotteryDraw] = []
            forced_count = 0
            for _ in range(count):
                grade = self._roll_grade(invested_before)
                attempt = pity + 1
                forced = False
                if grade != "A" and attempt >= constants.LOTTERY_PITY_LIMIT:
                    grade = "A"
                    forced = True
                if grade == "A":
                    pity = 0
                else:
                    pity = attempt
                if grade is None:
                    draws.append(LotteryDraw("none"))
                    continue
                choices = pool.by_grade.get(grade) or []
                if not choices:
                    raise RuntimeError(f"奖池等级 {grade} 为空")
                chosen = random.choice(choices)
                if forced:
                    forced_count += 1
                draws.append(
                    LotteryDraw(
                        "item", chosen["name"], grade,
                        forced=forced, faith=chosen["faith"],
                    )
                )

            rewards = [
                (d.item_name, 1, d.grade) for d in draws if d.kind == "item" and d.grade
            ]
            accepted, rejected = await self.db.add_items_capped(
                group_id, player_id, rewards, capacity=self._capacity()
            )
            rejected_counts = Counter((n, g) for n, _q, g in rejected)
            converted_total = 0
            for d in draws:
                if d.kind != "item" or not d.grade:
                    continue
                key = (d.item_name, d.grade)
                if rejected_counts.get(key, 0) <= 0:
                    continue
                rejected_counts[key] -= 1
                value = constants.DECOMPOSE_VALUES.get(d.grade)
                if value is None:
                    raise RuntimeError(f"道具等级 {d.grade} 没有分解价")
                d.converted_points = value
                converted_total += value

            balance_after = int(balance or 0)
            if converted_total > 0:
                headroom = max(0, constants.FAITH_POINTS_MAX_BALANCE - balance_after)
                applied = min(converted_total, headroom)
                if applied > 0:
                    status2, balance_after = await self.db.update_faith_points(
                        group_id, player_id, applied,
                        operator_id=player_id, reason="抽奖折算（储物已满）",
                        commit=False,
                    )
                    if status2 != "ok":
                        raise RuntimeError(f"折算信仰点失败: {status2}")
                if applied < converted_total:
                    logger.warning(
                        f"[Lottery] {player_name} 余额上限，折算 {applied}/{converted_total}"
                    )

            if not await self.db.set_lottery_pity(group_id, player_id, pity, commit=False):
                raise RuntimeError("写入保底计数失败")

            invested_after = await self.db.add_lottery_group_invested(
                group_id, cost, commit=False
            )
            steps_after = self._invest_steps(invested_after)
            rate_notice = ""
            if steps_after > steps_before:
                rate_notice = messages.format_group_rate_notice(steps_after)

            reply = self._format_draw_reply(
                player_name, count, cost, balance_after, draws, forced_count,
                converted_total, applied if converted_total else 0,
                rate_notice,
            )
            payload = json.dumps({
                "count": count,
                "cost": cost,
                "draws": [
                    {
                        "kind": d.kind, "item_name": d.item_name, "grade": d.grade,
                        "faith": d.faith,
                        "converted_points": d.converted_points, "forced": d.forced,
                    }
                    for d in draws
                ],
                "pity_after": pity,
                "converted_total": converted_total,
                "applied_converted": applied if converted_total else 0,
                "group_invested_before": invested_before,
                "group_invested_after": invested_after,
                "rate_steps_before": steps_before,
                "rate_steps_after": steps_after,
            }, ensure_ascii=False)
            await self.db.save_economy_op(
                group_id, player_id, player_id, request_id, "draw",
                reply, payload_json=payload, balance_after=balance_after, commit=False,
            )
            return LotteryOutcome(
                True, "ok", reply, balance=balance_after, draws=draws,
                pity=pity, forced=forced_count, converted_points=converted_total,
                rate_crossed=bool(rate_notice), rate_notice=rate_notice,
                group_invested=invested_after,
            )

    def _format_draw_reply(
        self, player_name: str, count: int, cost: int, balance: int,
        draws: List[LotteryDraw], forced: int,
        converted_total: int, applied: int,
        rate_notice: str = "",
    ) -> str:
        title = "单抽" if count == 1 else "十连"
        lines = [
            f"【道具抽奖 · {title}】{player_name}",
            f"消耗 {cost} 信仰点（余额 {balance}）",
        ]
        if converted_total and applied != converted_total:
            lines.append(f"余额已达上限，实际折算 {applied}/{converted_total} 信仰点。")
        for i, draw in enumerate(draws, 1):
            lines.append(messages.format_draw_line(i, draw))
        grade_counts = Counter(d.grade for d in draws if d.kind == "item" and d.grade)
        lines.append(
            "合计："
            + "、".join(
                f"{g}×{grade_counts.get(g, 0)}" for g in ("A", "B", "C")
            )
            + f"、空×{sum(1 for d in draws if d.kind == 'none')}"
        )
        # 保底进度只留在 players.lottery_pity / payload 里；玩家侧只有触发时才知道。
        if forced:
            lines.append(messages.PITY_TRIGGERED)
        if rate_notice:
            lines.append(rate_notice)
        lines.append(messages.DRAW_FOOTER)
        return "\n".join(lines)

    # ── 分解 ──

    @staticmethod
    def _resolve_decompose_target(
        items: List[dict], index: Optional[int], raw_name: Optional[str]
    ) -> Tuple[Optional[dict], Optional["LotteryOutcome"]]:
        """从库存快照解析单个分解目标；返回 `(target, error)`。"""
        target: Optional[dict] = None
        if index is not None:
            if 1 <= index <= len(items):
                target = items[index - 1]
        elif raw_name:
            base_name, input_grade = parse_item_full_name(raw_name)
            candidates = [i for i in items if i["item_name"] == base_name]
            if input_grade is not None:
                target = next((i for i in candidates if i["grade"] == input_grade), None)
            else:
                no_grade = next((i for i in candidates if i["grade"] is None), None)
                if no_grade:
                    target = no_grade
                elif len(candidates) == 1:
                    target = candidates[0]
                elif len(candidates) > 1:
                    return None, LotteryOutcome(
                        False, "ambiguous", messages.ITEM_AMBIGUOUS
                    )

        if not target:
            return None, LotteryOutcome(
                False, "not_found",
                messages.NOT_FOUND_ITEM.format(name=raw_name or str(index or "")),
            )
        return target, None

    async def decompose(
        self, group_id: str, player_id: str, player_name: str,
        index: Optional[int] = None, raw_name: Optional[str] = None,
        quantity: int = 1, request_id: Optional[str] = None,
    ) -> LotteryOutcome:
        if quantity <= 0 or quantity > constants.LOTTERY_MAX_DECOMPOSE_QUANTITY:
            return LotteryOutcome(False, "bad_quantity", messages.BAD_QUANTITY)

        async with self.db.transaction():
            if request_id:
                existing = await self.db.get_economy_op(group_id, player_id, "decompose", request_id)
                if existing:
                    return LotteryOutcome(
                        True, "replay",
                        messages.format_replay(
                            existing["reply_text"], existing.get("payload_json")
                        ),
                        balance=existing["balance_after"],
                    )

            player = await self.db.get_player(group_id, player_id)
            if not player:
                return LotteryOutcome(False, "not_found", messages.NOT_FOUND_PLAYER.format(name=player_name))

            items = await self.db.get_player_items(group_id, player_id)
            target, resolve_error = self._resolve_decompose_target(
                items, index, raw_name
            )
            if resolve_error:
                return resolve_error
            if quantity > int(target["quantity"]):
                return LotteryOutcome(False, "bad_quantity", messages.BAD_QUANTITY)

            grade = target["grade"]
            value = constants.DECOMPOSE_VALUES.get(grade) if grade else None
            if value is None:
                return LotteryOutcome(
                    False, "unsupported_grade",
                    messages.GRADE_UNSUPPORTED.format(
                        name=format_item_display(target["item_name"], grade, target["quantity"])
                    ),
                )

            points = value * quantity
            if int(player.faith_points or 0) + points > constants.FAITH_POINTS_MAX_BALANCE:
                return LotteryOutcome(
                    False, "limit",
                    messages.POINTS_LIMIT.format(limit=constants.FAITH_POINTS_MAX_BALANCE),
                )

            removed = await self.db.remove_item(
                group_id, player_id, target["item_name"], quantity,
                grade=grade, require_sufficient=True,
            )
            if not removed:
                return LotteryOutcome(False, "changed", "道具数量不足（可能刚被其他操作扣走），请重试。")

            status, balance = await self.db.update_faith_points(
                group_id, player_id, points,
                operator_id=player_id, reason="道具分解", commit=False,
            )
            if status != "ok":
                # remove_item 已经执行；必须抛异常让 transaction 回滚
                raise RuntimeError(f"分解返点失败: {status}")

            reply = messages.format_decompose_result(
                target["item_name"], grade, quantity, points, int(balance or 0)
            )
            payload = json.dumps({
                "item_name": target["item_name"], "grade": grade,
                "quantity": quantity, "points": points,
            }, ensure_ascii=False)
            await self.db.save_economy_op(
                group_id, player_id, player_id, request_id, "decompose",
                reply, payload_json=payload, balance_after=balance, commit=False,
            )
            return LotteryOutcome(
                True, "ok", reply, balance=int(balance or 0), points=points,
            )

    async def decompose_many(
        self, group_id: str, player_id: str, player_name: str,
        specs: List[Tuple[Optional[int], Optional[str], int]],
        request_id: Optional[str] = None,
    ) -> LotteryOutcome:
        """一次分解多项：同一事务内先全部解析/校验，再统一扣减与返点。

        `specs` 为 `[(index, raw_name, quantity), ...]`。任一项不合法或扣减失败
        都整批回滚，不会出现“前几项已分解、后面失败”。同名同等级的数量先合并，
        再按合计库存校验；回执按输入顺序、使用逐项累计余额。
        """
        if not specs:
            return LotteryOutcome(False, "bad_quantity", messages.BAD_QUANTITY)
        if len(specs) > constants.LOTTERY_MAX_DECOMPOSE_ITEMS:
            return LotteryOutcome(
                False, "too_many",
                messages.TOO_MANY_DECOMPOSE_ITEMS.format(
                    limit=constants.LOTTERY_MAX_DECOMPOSE_ITEMS
                ),
            )

        async with self.db.transaction():
            if request_id:
                existing = await self.db.get_economy_op(
                    group_id, player_id, "decompose", request_id
                )
                if existing:
                    return LotteryOutcome(
                        True, "replay",
                        messages.format_replay(
                            existing["reply_text"], existing.get("payload_json")
                        ),
                        balance=existing["balance_after"],
                    )

            player = await self.db.get_player(group_id, player_id)
            if not player:
                return LotteryOutcome(
                    False, "not_found",
                    messages.NOT_FOUND_PLAYER.format(name=player_name),
                )

            # 先把所有目标解析出来，后续不再受索引变化影响
            items = await self.db.get_player_items(group_id, player_id)
            resolved: List[Tuple[dict, int, int]] = []  # (target, quantity, value)
            for index, raw_name, quantity in specs:
                if quantity <= 0 or quantity > constants.LOTTERY_MAX_DECOMPOSE_QUANTITY:
                    return LotteryOutcome(False, "bad_quantity", messages.BAD_QUANTITY)
                target, resolve_error = self._resolve_decompose_target(
                    items, index, raw_name
                )
                if resolve_error:
                    return resolve_error
                grade = target["grade"]
                value = constants.DECOMPOSE_VALUES.get(grade) if grade else None
                if value is None:
                    return LotteryOutcome(
                        False, "unsupported_grade",
                        messages.GRADE_UNSUPPORTED.format(
                            name=format_item_display(
                                target["item_name"], grade, target["quantity"]
                            )
                        ),
                    )
                resolved.append((target, quantity, value))

            # 同名同等级合并：重复写同一件时按合计数量校验库存
            totals: Dict[Tuple[str, Optional[str]], int] = {}
            for target, quantity, _ in resolved:
                key = (target["item_name"], target["grade"])
                totals[key] = totals.get(key, 0) + quantity
            for (name, grade), total in totals.items():
                stock = next(
                    int(i["quantity"]) for i in items
                    if i["item_name"] == name and i["grade"] == grade
                )
                if total > stock:
                    return LotteryOutcome(False, "bad_quantity", messages.BAD_QUANTITY)

            total_points = sum(quantity * value for _, quantity, value in resolved)
            start_balance = int(player.faith_points or 0)
            if start_balance + total_points > constants.FAITH_POINTS_MAX_BALANCE:
                return LotteryOutcome(
                    False, "limit",
                    messages.POINTS_LIMIT.format(limit=constants.FAITH_POINTS_MAX_BALANCE),
                )

            # 全部校验通过后才开始写。任一项扣不到必须抛异常整体回滚——
            # 正常返回 False 会让 transaction() 提交前面已扣的项。
            for (name, grade), total in totals.items():
                removed = await self.db.remove_item(
                    group_id, player_id, name, total,
                    grade=grade, require_sufficient=True,
                )
                if not removed:
                    raise RuntimeError(
                        f"分解扣减失败（可能刚被其他操作扣走）: {name}"
                    )

            status, balance = await self.db.update_faith_points(
                group_id, player_id, total_points,
                operator_id=player_id, reason="道具分解", commit=False,
            )
            if status != "ok":
                # 扣减已经执行；必须抛异常让 transaction 回滚
                raise RuntimeError(f"分解返点失败: {status}")

            final_balance = int(balance or 0)
            # 从最终余额倒推逐项余额：并发写入时最后一行仍与实际余额一致
            balances: List[int] = []
            cursor = final_balance
            for _, quantity, value in reversed(resolved):
                balances.append(cursor)
                cursor -= value * quantity
            balances.reverse()

            lines: List[str] = []
            payload_items: List[dict] = []
            for (target, quantity, value), item_balance in zip(resolved, balances):
                points = value * quantity
                lines.append(messages.format_decompose_result(
                    target["item_name"], target["grade"], quantity,
                    points, item_balance,
                ))
                payload_items.append({
                    "item_name": target["item_name"], "grade": target["grade"],
                    "quantity": quantity, "points": points,
                })
            reply = "\n".join(lines)
            payload = json.dumps({"items": payload_items}, ensure_ascii=False)
            await self.db.save_economy_op(
                group_id, player_id, player_id, request_id, "decompose",
                reply, payload_json=payload, balance_after=final_balance, commit=False,
            )
            return LotteryOutcome(
                True, "ok", reply,
                balance=final_balance, points=total_points,
            )

    # ── 发扣点 ──

    async def grant_points(
        self, group_id: str, player_id: str, player_name: str,
        amount: int, operator_id: str, request_id: Optional[str] = None,
    ) -> LotteryOutcome:
        return await self._change_points(
            "grant", group_id, player_id, player_name, amount, operator_id, request_id
        )

    async def take_points(
        self, group_id: str, player_id: str, player_name: str,
        amount: int, operator_id: str, request_id: Optional[str] = None,
    ) -> LotteryOutcome:
        return await self._change_points(
            "take", group_id, player_id, player_name, amount, operator_id, request_id
        )

    async def _change_points(
        self, kind: str, group_id: str, player_id: str, player_name: str,
        amount: int, operator_id: str, request_id: Optional[str],
    ) -> LotteryOutcome:
        if amount <= 0 or amount > constants.FAITH_POINTS_MAX_ADMIN_DELTA:
            return LotteryOutcome(
                False, "bad_amount",
                messages.ADMIN_DELTA_TOO_LARGE.format(
                    limit=constants.FAITH_POINTS_MAX_ADMIN_DELTA
                ),
            )
        op_type = "grant" if kind == "grant" else "take"
        delta = amount if kind == "grant" else -amount
        action = "赐予" if kind == "grant" else "扣除"

        async with self.db.transaction():
            if request_id:
                existing = await self.db.get_economy_op(group_id, player_id, op_type, request_id)
                if existing:
                    return LotteryOutcome(
                        True, "replay",
                        messages.format_replay(
                            existing["reply_text"], existing.get("payload_json")
                        ),
                        balance=existing["balance_after"],
                    )

            status, balance = await self.db.update_faith_points(
                group_id, player_id, delta,
                operator_id=operator_id, reason=action + "信仰点",
                commit=False, require_sufficient=(kind == "take"),
            )
            if status == "not_found":
                return LotteryOutcome(False, "not_found", messages.NOT_FOUND_PLAYER.format(name=player_name))
            if status == "insufficient":
                return LotteryOutcome(
                    False, "insufficient",
                    messages.INSUFFICIENT_POINTS.format(
                        name=player_name, cost=amount, balance=balance or 0
                    ),
                    balance=balance,
                )
            if status == "limit":
                return LotteryOutcome(
                    False, "limit",
                    messages.POINTS_LIMIT.format(limit=constants.FAITH_POINTS_MAX_BALANCE),
                    balance=balance,
                )
            if status != "ok":
                raise RuntimeError(f"信仰点变更失败: {status}")

            reply = messages.format_points_result(action, player_name, amount, int(balance or 0))
            payload = json.dumps({
                "amount": amount, "action": action,
            }, ensure_ascii=False)
            await self.db.save_economy_op(
                group_id, player_id, operator_id, request_id, op_type,
                reply, payload_json=payload, balance_after=balance, commit=False,
            )
            return LotteryOutcome(True, "ok", reply, balance=int(balance or 0), points=amount)

    # ── 记录 ──

    async def recent_draws(
        self, group_id: str, player_id: str, limit: int = 1
    ) -> List[dict]:
        return await self.db.get_recent_draws(group_id, player_id, limit)
