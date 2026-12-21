"""道具抽奖/信仰点的用户可见文案。

只做静态文案与结构排版；业务判断在 lottery_service.py。
"""

from __future__ import annotations

import json
import re
from typing import Dict, List, Optional

from astrbot_plugin_faith_ladder import constants
from astrbot_plugin_faith_ladder.item_utils import format_item_display


def _pct(rate: float) -> int:
    return int(round(rate * 100))


def format_base_rates() -> str:
    """初始档（累计投入 0）的基础概率文案。"""
    return (
        f"A {_pct(constants.LOTTERY_A_RATE)}% · "
        f"B {_pct(constants.LOTTERY_B_RATE)}% · "
        f"C {_pct(constants.LOTTERY_C_RATE)}% · "
        f"空 {_pct(constants.LOTTERY_EMPTY_RATE)}%"
    )


LOTTERY_USAGE = (
    "用法：道具抽奖 [十连|10]\n"
    "  道具抽奖        单抽（消耗 {single} 信仰点，冷却 {cooldown}s）\n"
    "  道具抽奖 十连   十连（消耗 {ten} 信仰点，与单抽共用冷却）"
).format(
    single=constants.LOTTERY_SINGLE_COST,
    ten=constants.LOTTERY_TEN_COST,
    cooldown=constants.INTERACTION_COOLDOWN_SECONDS,
)

LOTTERY_RECORD_USAGE = "用法：道具抽奖 记录 <玩家名|@用户>（诸神）"

DECOMPOSE_USAGE = (
    "用法：道具分解 <编号|道具名> [数量] [，<编号|道具名> [数量] ...]\n"
    "  多个道具用逗号（，/、/;）分隔；编号按「查询储物空间」的序号。\n"
    "  数量可写 3、*3 或直接跟在后面；逗号只分隔道具，不表示数量。\n"
    "  示例：道具分解 1,2 / 道具分解 铁剑*2, 盾牌（A级） 3\n"
    "  整批分解：任一项无效则整批不执行。"
)
TOO_MANY_DECOMPOSE_ITEMS = "一次最多分解 {limit} 项，请分几次处理。"

GRANT_USAGE = "用法：赐予信仰点 <@用户|玩家名> <数量>（单次最多 100 万）"
TAKE_USAGE = "用法：扣除信仰点 <@用户|玩家名> <数量>（余额不足会拒绝）"
LOTTERY_RESET_USAGE = (
    "此操作会把本群抽奖累计投入清零，概率回到 {rates}。\n"
    "不影响玩家信仰点、储物空间、保底进度。\n"
    "确认请发送：重置抽奖概率 确认"
).format(rates=format_base_rates())
GROUP_ONLY = "该功能仅支持群聊。"
GROUP_RATE_BROADCAST_PREFIX = "【全群抽奖概率提升】"

POOL_MISSING = "未找到道具库文件。请把 lottery_pool.example.json 复制为数据目录下的 lottery_pool.json 并填写。"
POOL_INCOMPLETE = "奖池尚未配置完成（当前 {have}/{total} 件），暂不可抽。"
POOL_EMPTY = "奖池尚未配置。"
POOL_CONFIG_ERROR = "奖池配置有误，暂不可抽；请检查 lottery_pool.json。"

POOL_ENTRY_USAGE = (
    "用法：抽奖录入 <信仰> <等级> ...（仅管理员；替换后立即生效，旧奖池自动备份）\n"
    "  A 级：抽奖录入 <信仰> A <新道具名>（也可写 抽奖录入 <信仰> A 1 <新道具名>）\n"
    "  B/C 按位置：抽奖录入 <信仰> <B|C> <1|2> <新道具名>\n"
    "  B/C 整组：抽奖录入 <信仰> <B|C> <新道具名1> <新道具名2>\n"
    "  示例：抽奖录入 诞育 A 新神兵\n"
    "  道具名不能含空白，且不能与池内其他道具重名。"
)
POOL_INVALID_NAME = "非法道具名：{name}（不能含空白/控制字符，1-30 字，不能带有效等级括号）。"
POOL_COUNT_ERROR = "{faith} 的 {grade} 需要 {expected} 个名字（按位置改请写成：抽奖录入 {faith} {grade} <1|2> <新名>）。"
POOL_BAD_INDEX = "{faith} 的 {grade} 只有 {max} 个位置，位置必须是 1-{max}。"
POOL_DUPLICATE_NAME = "道具名重复：{name}（全池道具名必须唯一）。"
POOL_WRITE_FAILED = "奖池写入失败：{reason}"
POOL_NOT_READY = "当前奖池未配置完整（或文件有误），无法替换；请先手动修复 lottery_pool.json。"


def format_pool_replace_result(result: Dict) -> str:
    """单条替换成功回执：列出 旧 → 新、整池件数、备份文件名。"""
    faith = result.get("faith", "")
    grade = result.get("grade", "")
    lines = [f"已更新奖池：{faith} · {grade} 级"]
    for old, new in result.get("changes", []):
        lines.append(f"  {old} → {new}")
    lines.append(f"当前整池共 {result.get('total', 0)} 件；旧奖池已备份。")
    backup = result.get("backup")
    if backup:
        lines.append(f"备份：{backup}")
    return "\n".join(lines)

NOT_FOUND_PLAYER = "在本宇宙未寻找到（{name}）"
NOT_FOUND_ITEM = "没有找到道具：{name}"
ITEM_AMBIGUOUS = "同名道具存在多个等级，请写成「道具名（等级）」或使用编号。"
GRADE_UNSUPPORTED = "该道具等级不可分解：{name}"
BAD_QUANTITY = "数量必须为正整数，且不能超过持有数量。"
INSUFFICIENT_POINTS = "信仰点不足：本次需要 {cost}，当前 {balance}。"
POINTS_LIMIT = "信仰点余额将达到上限（{limit}），操作已取消。"
ADMIN_DELTA_TOO_LARGE = "单次最多 {limit} 信仰点。"
DECOMPOSE_OK = "已分解 {item}，获得信仰点 +{points}（余额 {balance}）。"
POINTS_OK = "已{action} {name} 信仰点 {amount}（余额 {balance}）。"
RECORD_EMPTY = "暂无抽奖记录。"
RECORD_HEADER = "【最近一次抽奖】{time}"
RECORD_REPLAY_PREFIX = "（同一条消息的重试，返回上次结果，未重复扣点）\n"

# 抽奖结果页脚：固定文案，不再区分单抽/十连。
DRAW_FOOTER = "请携带抽到的截图寻找对应的神明获取对应的道具效果"
PITY_TRIGGERED = "已触发保底"
_OLD_DRAW_FOOTER = "道具具体效果请寻找对应神明确认。"
_PITY_LINE_RE = re.compile(r"^保底进度\s*[：:]")
_PITY_TRIGGER_MARK_RE = re.compile(r"[（(]\s*保底触发\s*[）)]")


def format_group_rate_notice(steps: int) -> str:
    """跨档提示；steps 是跨档后的档位（1~4）。"""
    a_rate, _, c_rate = (
        constants.LOTTERY_A_RATE + steps * constants.LOTTERY_INVEST_RATE_STEP,
        constants.LOTTERY_B_RATE,
        constants.LOTTERY_C_RATE - steps * constants.LOTTERY_INVEST_RATE_STEP,
    )
    threshold = steps * constants.LOTTERY_INVEST_UNIT
    if steps >= constants.LOTTERY_INVEST_MAX_STEPS:
        suffix = "已封顶，下次抽奖生效"
    else:
        suffix = "下次抽奖生效"
    return (
        f"全群累计投入达到 {threshold} 点："
        f"A 级基础概率提升至 {_pct(a_rate)}%，"
        f"C 级降至 {_pct(c_rate)}%（{suffix}）"
    )


def format_rate_broadcast(notice: str) -> str:
    return GROUP_RATE_BROADCAST_PREFIX + notice


def format_rate_summary(rate_info: Dict) -> str:
    """「抽奖列表」用的当前群累计与基础概率。"""
    invested = int(rate_info.get("invested", 0))
    if rate_info.get("capped"):
        first = f"全群累计投入：{invested} 点（已封顶）"
    else:
        first = (
            f"全群累计投入：{invested} 点"
            f"（下一档 {rate_info.get('next_threshold')}）"
        )
    return "\n".join([
        first,
        "当前基础概率："
        f"A {rate_info.get('a_pct')}% · "
        f"B {rate_info.get('b_pct')}% · "
        f"C {rate_info.get('c_pct')}% · "
        f"空 {rate_info.get('empty_pct')}%",
    ])


def format_reset_rate_result(old_invested: int) -> str:
    old = max(0, int(old_invested or 0))
    return (
        f"已重置本群抽奖累计投入（原 {old} 点）。\n"
        f"当前基础概率：{format_base_rates()}"
    )


def format_pool_list(pool, rate_info: Dict = None) -> str:
    """按 A→C 展示道具库；列表只列名称，抽中后结果才带信仰。"""
    counts = pool.counts
    total = pool.total
    header = (
        f"【抽奖列表】A级 {counts.get('A', 0)} · B级 {counts.get('B', 0)} · "
        f"C级 {counts.get('C', 0)}（共 {total}）"
    )
    if not pool.complete and total:
        header += f"\n已配置 {total}/80（暂不可抽）"

    lines = [header]
    if rate_info is not None:
        lines.append(format_rate_summary(rate_info))
    if total == 0:
        lines.append(POOL_EMPTY)
        return "\n".join(lines)

    index = 0
    for grade, label in (("A", "A级"), ("B", "B级"), ("C", "C级")):
        items = pool.by_grade.get(grade, [])
        if not items:
            continue
        lines.append(f"── {label} ──")
        for item in items:
            index += 1
            lines.append(f"{index}. {item['name']}")
    return "\n".join(lines)


def format_draw_line(index: int, draw) -> str:
    if draw.kind == "none":
        return f"{index}. 什么也没有"
    line = f"{index}. {format_item_display(draw.item_name, draw.grade, 1)}"
    if getattr(draw, "faith", None):
        line += f"| {draw.faith}"
    if draw.converted_points:
        line += f"（储物已满，折算 +{draw.converted_points} 信仰点）"
    return line


def format_decompose_result(item_name: str, grade, quantity: int, points: int, balance: int) -> str:
    return DECOMPOSE_OK.format(
        item=format_item_display(item_name, grade, quantity),
        points=points,
        balance=balance,
    )


def format_points_result(action: str, name: str, amount: int, balance: int) -> str:
    return POINTS_OK.format(action=action, name=name, amount=amount, balance=balance)


def _payload_has_forced(payload_json: Optional[str]) -> bool:
    """旧记录里是否触发过保底；payload 损坏时按未触发处理。"""
    if not payload_json:
        return False
    try:
        payload = json.loads(payload_json)
    except (TypeError, ValueError):
        return False
    draws = payload.get("draws") if isinstance(payload, dict) else None
    if not isinstance(draws, list):
        return False
    return any(isinstance(d, dict) and bool(d.get("forced")) for d in draws)


def sanitize_player_reply(reply_text: str, payload_json: Optional[str] = None) -> str:
    """把旧记录里的保底进度/触发标记清洗成 4.0.0 的玩家可见口径。

    新记录本身不含进度行，这里是无操作；旧记录在「道具抽奖 记录」/同消息回放
    里仍可能带 `保底进度：x/10`、`保底：第 10 抽…` 或 `（保底触发）`，统一去掉。
    如果 payload 证明本批触发过保底，只补一句 `已触发保底`。
    """
    lines: List[str] = []
    for raw in str(reply_text or "").splitlines():
        line = _PITY_TRIGGER_MARK_RE.sub("", raw).rstrip()
        stripped = line.strip()
        if _PITY_LINE_RE.match(stripped) or stripped.startswith("保底："):
            continue
        if stripped == _OLD_DRAW_FOOTER:
            line = DRAW_FOOTER
        lines.append(line)

    text = "\n".join(lines)
    if _payload_has_forced(payload_json) and PITY_TRIGGERED not in text:
        # 插在页脚前，保持「结果 → 触发提示 → 页脚」的阅读顺序。
        if DRAW_FOOTER in lines:
            index = lines.index(DRAW_FOOTER)
            lines.insert(index, PITY_TRIGGERED)
            text = "\n".join(lines)
        else:
            text = text + "\n" + PITY_TRIGGERED
    return text


def format_record(row: Dict) -> str:
    header = RECORD_HEADER.format(time=row.get("created_at", ""))
    body = sanitize_player_reply(
        str(row.get("reply_text", "")), row.get("payload_json")
    )
    return header + "\n" + body


def format_replay(reply_text: str, payload_json: Optional[str] = None) -> str:
    return RECORD_REPLAY_PREFIX + sanitize_player_reply(reply_text, payload_json)
