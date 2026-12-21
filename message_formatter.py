"""
Message formatting utilities for the faith ladder plugin.
"""

import time
from typing import List, Optional
from astrbot_plugin_faith_ladder import constants
from astrbot_plugin_faith_ladder.models import Player, VALID_CLASSES, VALID_PATHS
from astrbot_plugin_faith_ladder.messages import CMD_NAMES
from astrbot_plugin_faith_ladder.plugin_config import cfg_get, player_cooldown_seconds
from astrbot_plugin_faith_ladder.terms import (
    CHOSEN_ONE_MARK,
    GODS_ROSTER,
    patron_forgave_blasphemy,
    patron_saw_prayer,
)
from astrbot_plugin_faith_ladder.text_utils import render_template


def _name_with_tag(player: Player) -> str:
    """Return player name with (弃誓者) tag if applicable."""
    tag = "(弃誓者)" if player.oathbreaker else ""
    return f"{player.player_name}{tag}"


def _faith_display(player: Player) -> str:
    """排行榜只显示命途：命途 > 未设定"""
    if player.faith:
        return player.faith
    return "未设定"


def format_faith_line(faith: Optional[str], specific_faith: Optional[str]) -> str:
    """信仰展示：`信仰：命途 | 具体信仰`。

    任一缺失时只显示存在的那一项——命途可能被清空（弃誓）而具体信仰还在，
    若直接拼字符串会渲染出「信仰：None | 繁荣」。两者都没有则显示「未设定」。

    录入结果、玩家卡片等所有展示信仰的地方都用它，避免同一句话在多处各写一遍。
    """
    if faith and specific_faith:
        return f"信仰：{faith} | {specific_faith}"
    if faith:
        return f"信仰：{faith}"
    if specific_faith:
        return f"信仰：{specific_faith}"
    return "信仰：未设定"


def _faith_card_display(player: Player) -> str:
    """玩家卡片显示信仰：信仰：命途 | 具体信仰"""
    return format_faith_line(player.faith, player.specific_faith)


def format_leaderboard(players: List[Player], limit: int = 10) -> str:
    """Format the leaderboard display. 只显示命途。"""
    if not players:
        return "暂无排名数据。"

    lines = ["═══ 登神之路 ═══", ""]
    displayed = min(len(players), limit)

    for rank, player in enumerate(players[:limit], 1):
        class_str = f"[{player.class_}]" if player.class_ else "[未设定]"
        faith_str = _faith_display(player)
        lines.append(f"{rank}. {_name_with_tag(player)}")
        lines.append(f"   {class_str} <{faith_str}>")
        lines.append(f"   登神之路: {player.ladder_score}")
        lines.append(f"   觐见之梯: {player.pilgrimage_score}")
        lines.append("")

    lines.append(f"─── 前 {displayed} 名 ───")
    return "\n".join(lines)


def format_pilgrimage_leaderboard(players: List[Player], limit: int = 10) -> str:
    """Format the pilgrimage leaderboard display. 只显示命途。"""
    if not players:
        return "暂无排名数据。"

    lines = ["═══ 觐见之梯 ═══", ""]
    displayed = min(len(players), limit)

    for rank, player in enumerate(players[:limit], 1):
        class_str = f"[{player.class_}]" if player.class_ else "[未设定]"
        faith_str = _faith_display(player)
        # 榜首标「神选？」——原文里这句本身就是疑问句，见 terms.py
        chosen = f"{CHOSEN_ONE_MARK} " if rank == 1 else ""
        lines.append(f"{rank}. {chosen}{_name_with_tag(player)}")
        lines.append(f"   {class_str} <{faith_str}>")
        lines.append(f"   觐见之梯: {player.pilgrimage_score}")
        lines.append(f"   登神之路: {player.ladder_score}")
        lines.append("")

    lines.append(f"─── 前 {displayed} 名 ───")
    return "\n".join(lines)


def format_player_card(
    player: Player,
    ladder_rank: int = 0,
    pilgrimage_rank: int = 0,
    init_ladder: int = 1000,
    init_pilgrimage: int = 100,
    statuses: list = None
) -> str:
    """Format a player's info card with rankings and statuses."""
    class_str = player.class_ if player.class_ else "未设定"
    oathbreaker_str = "(弃誓者)" if player.oathbreaker else ""

    # 信仰：命途 | 具体信仰
    faith_line = _faith_card_display(player)

    # 初始积分视为未上榜
    if player.ladder_score == init_ladder:
        ladder_rank_str = "未上榜"
    elif ladder_rank > 0:
        ladder_rank_str = f"第{ladder_rank}名"
    else:
        ladder_rank_str = "未上榜"

    if player.pilgrimage_score == init_pilgrimage:
        pilgrimage_rank_str = "未上榜"
    elif pilgrimage_rank > 0:
        pilgrimage_rank_str = f"第{pilgrimage_rank}名"
    else:
        pilgrimage_rank_str = "未上榜"

    lines = [
        f"═══ 玩家档案 ═══",
        f"姓名: {player.player_name}{oathbreaker_str}",        
        f"职业: {class_str}",
        f"称号：（无）",  # 这里待定 后续用占位符替换（空）
        f"{faith_line}",
        f"信仰点: {player.faith_points}",
        f"登神之路: {player.ladder_score}（{ladder_rank_str}）",
        f"觐见之梯:  {player.pilgrimage_score}（{pilgrimage_rank_str}）",
       
    ]

    # 状态显示
    if statuses:
        lines.append("")
        lines.append("─── 状态 ───")
        for s in statuses:
            remaining = s['remaining_days']
            if remaining == 0:
                line = f"{s['status_name']}: 今日到期"
            else:
                line = f"{s['status_name']}: 剩余{remaining}天"
            # 状态可能带阻断项（如「沉默」禁止祷词/赠送），展示出来玩家才知道为什么被拦
            from astrbot_plugin_faith_ladder.commands.gate import format_block_actions
            blocked = format_block_actions(s.get("block_actions"))
            if blocked:
                line += f"（禁止：{blocked}）"
            lines.append(line)

    return "\n".join(lines)


def format_help(config: dict, *, is_god: bool = True) -> str:
    """Format the help message.

    两档视角：普通玩家只看玩家指令；诸神/群管看完整帮助（含超管段）。
    段落按功能开关裁剪：被管理员关掉的那块不再出现在帮助里（关掉的功能
    还列着一堆用不了的指令，玩家只会照着试一遍再被静默忽略）。
    段落 → 开关的对应关系写在 `sections` 里，与 `commands/gate.py`
    的 `ACTION_FEATURE` 保持同一套 feature 键。
    """
    # 指令名与固定数值都是代码常量；600 档冷却仍由配置控制
    cmd_sb = CMD_NAMES["ladder"]
    cmd_pilgrimage = CMD_NAMES["pilgrimage"]
    cmd_query = CMD_NAMES["query"]
    cmd_add = CMD_NAMES["add_score"]
    cmd_batch = CMD_NAMES["batch_add_score"]
    cmd_register = CMD_NAMES["register_player"]
    cmd_register_faith = CMD_NAMES["register_faith"]
    cmd_class = CMD_NAMES["set_class"]
    cmd_take_oath = CMD_NAMES["take_oath"]
    cmd_abandon_oath = CMD_NAMES["abandon_oath"]
    cmd_admin = CMD_NAMES["admin"]
    cmd_wl = CMD_NAMES["whitelist"]
    cmd_help = CMD_NAMES["help"]
    cmd_wish_admin = CMD_NAMES["wish_admin"]
    cmd_lottery = CMD_NAMES["lottery_draw"]
    cmd_lottery_list = CMD_NAMES["lottery_list"]
    cmd_lottery_decompose = CMD_NAMES["lottery_decompose"]
    cmd_lottery_reset = CMD_NAMES["lottery_reset_rate"]
    cmd_lottery_replace = CMD_NAMES["lottery_replace_pool"]
    cmd_grant_faith = CMD_NAMES["grant_faith_points"]
    cmd_take_faith = CMD_NAMES["deduct_faith_points"]
    init_ladder = constants.INIT_LADDER_SCORE
    init_pilgrimage = constants.INIT_PILGRIMAGE_SCORE

    ladder_cd = constants.LADDER_COOLDOWN_SECONDS
    player_cd = player_cooldown_seconds(config)
    interaction_cd = constants.INTERACTION_COOLDOWN_SECONDS

    classes_str = "/".join(VALID_CLASSES)
    faiths_str = "/".join(VALID_PATHS)

    # 窥探棋局：玩家一行；诸神额外两行
    query_section = (
        f"[窥探棋局]\n"
        f"{cmd_query} - 窥探自己在棋局中的位置（冷却 {player_cd}s）\n"
    )
    if is_god:
        query_section += (
            f"{cmd_query} <玩家名> - 窥探指定玩家（诸神专用，不受冷却限制）\n"
            f"{cmd_query} @用户 - 窥探 @ 的用户（诸神专用，从名片识别，不受冷却限制）\n"
        )

    # 玩家管理：诸神看完整段；玩家只看自助注册 + 职业/命途参考
    if is_god:
        player_admin_section = (
            f"[玩家管理] (诸神权限)\n"
            f"{cmd_register} @用户 [姓名] [命途] [职业] [分] [分] - 录入新信徒（@可自动提取名片信息）\n"
            f"{cmd_register} <姓名> <命途> <职业> [分] [分] - 或手动指定全部参数\n"
            f"  名片支持具体职业（如 酋长/织命师），系统自动识别对应命途和普通职业\n"
            f"{cmd_register_faith} - 凭自己的群名片自助录入（冷却 {player_cd}s）\n"
            f"{cmd_class} <玩家名> <职业> - 更改玩家职业\n"
            f"{cmd_take_oath} <玩家名> <命途> - 为玩家选择信仰\n"
            f"  职业: {classes_str} | 命途: {faiths_str}\n"
        )
    else:
        player_admin_section = (
            f"[玩家]\n"
            f"{cmd_register_faith} - 凭自己的群名片自助录入（分数取初始值；冷却 {player_cd}s）\n"
            f"  职业: {classes_str} | 命途: {faiths_str}\n"
        )

    # 「查询储物空间」是玩家指令（受 feature_inventory_enabled 管辖），
    # 赐予/收回/清除是诸神指令（闸门传 None、不受开关影响），所以只裁剪玩家行。
    inventory_lines = ""
    if cfg_get(config, "feature_inventory_enabled"):
        inventory_lines += (
            f"查询储物空间 - 查看自己的道具（自动识别，需先绑定QQ；冷却 {player_cd}s）\n"
        )
        if is_god:
            inventory_lines += (
                f"查询储物空间 <玩家名> [玩家名2 ...] - 查看指定玩家道具（诸神批量）\n"
            )
    if is_god:
        inventory_lines += (
            f"赐予道具 <玩家名> <道具> <数量> ... - 赐予道具（空格分隔多个）(诸神)\n"
            f"收回道具 <玩家名> <道具> <数量> ... - 收回道具（不指定数量则全部收回）(诸神)\n"
            f"清除储物空间 <玩家名> [道具名|全部] - 清除储物空间（清空需加「全部」）(诸神)\n"
        )
    inventory_section = f"[储物空间]\n{inventory_lines}" if inventory_lines else ""

    # 抽奖/分解：玩家行受 feature_lottery_enabled 控制；诸神管理行不受开关影响
    lottery_lines = ""
    if cfg_get(config, "feature_lottery_enabled"):
        lottery_lines += (
            f"{cmd_lottery} - 单抽（{constants.LOTTERY_SINGLE_COST} 信仰点；冷却 {interaction_cd}s）\n"
            f"{cmd_lottery} 十连 - 十连抽（{constants.LOTTERY_TEN_COST} 信仰点）\n"
            f"{cmd_lottery_decompose} <编号|道具名> [数量] [，<编号|道具名> [数量] ...] - 分解为信仰点"
            f"（A{constants.DECOMPOSE_VALUES['A']}/B{constants.DECOMPOSE_VALUES['B']}/C{constants.DECOMPOSE_VALUES['C']}；"
            f"冷却 {interaction_cd}s；多个用逗号分隔）\n"
        )
    if is_god:
        lottery_lines += (
            f"{cmd_lottery} 记录 <玩家名|@用户> - 查看指定玩家最近一次抽奖"
            f"（诸神；独立冷却 {player_cd}s）\n"
            f"{cmd_lottery_list} - 按 A→C 查看道具库与本群累计/基础概率"
            f"（诸神；同群冷却 {constants.LOTTERY_LIST_COOLDOWN_SECONDS}s）\n"
            f"{cmd_lottery_reset} 确认 - 重置本群抽奖累计投入（诸神）\n"
            f"{cmd_lottery_replace} <信仰> <A|B|C> ... - 替换奖池单条道具，立即生效并备份旧池（管理员）\n"
            f"{cmd_grant_faith} <玩家名|@用户> <数量> - 赐予信仰点（单次最多 100 万）(诸神)\n"
            f"{cmd_take_faith} <玩家名|@用户> <数量> - 扣除信仰点（余额不足拒绝）(诸神)\n"
        )
    lottery_section = (
        f"[道具抽奖]（玩家需先绑定QQ；奖池文件在数据目录 lottery_pool.json）\n"
        f"{lottery_lines}"
        if lottery_lines
        else ""
    )

    gift_note = "所有人；诸神可指定接收玩家" if is_god else "需先绑定QQ"
    gift_section = (
        f"[赠送道具]（需先绑定QQ）\n"
        f"赠送道具 <接收方名> <道具*数量> - 赠送（发送方 QQ 鉴权；手续费 C10/B20/A30/S40/SS50/SSS60 每件，不退还；冷却 {interaction_cd}s）\n"
        f"接受道具 - 接受赠送（{gift_note}）\n"
        f"拒绝道具 - 拒绝赠送（{gift_note}）\n"
    )

    wish_section = (
        f"[祈愿试炼]（组队/加入/退出/我的/随机需先绑定QQ；需在本群开启 wish_groups；各指令独立冷却 {interaction_cd}s）\n"
        f"祈愿 - 本群招募中的队伍与当天的名额\n"
        f"祈愿组队 [人数] - 开一支队伍并自动入座（默认 {constants.WISH_DEFAULT_CAPACITY} 人，最多 {constants.WISH_MAX_CAPACITY} 人；队名由系统生成）\n"
        f"祈愿加入 [队名] - 加入队伍（省略队名则进最缺人的一支）\n"
        f"祈愿退出 - 退出自己的队伍（队长退出即解散）\n"
        f"祈愿我的 - 查看我的队伍与成员\n"
        f"祈愿随机 - 把自己补进最缺人的一支队伍\n"
        f"  满员自动发车：全员获得以队名命名的状态，持续 {constants.WISH_STATUS_DAYS} 天\n"
        f"  名额按队名里的日期算（发起日 +{constants.WISH_STATUS_DAYS} 天），一周的名额表见配置 wish_weekly_limits\n"
    )
    if is_god:
        wish_section += (
            f"{cmd_wish_admin} 列表/已解散/名单/换人/解散/重命名/移出/补位/延期/清空 (诸神)\n"
        )

    sections: List[tuple] = [
        (None, query_section, False),
        ("feature_scoreboard_enabled", (
            f"[排行榜] (诸神权限)\n"
            f"{cmd_sb} - 登神之路 · 凡人的阶梯（冷却 {ladder_cd}s）\n"
            f"{cmd_pilgrimage} - 觐见之梯 · 神明的凝视（冷却 {ladder_cd}s）\n"
        ), True),
        (None, player_admin_section, False),
        (None, (
            f"[积分管理] (诸神权限)\n"
            f"{cmd_add} <玩家名> <登神之路分变化> <觐见梯变化>\n"
            f"{cmd_batch} - 粘贴结算文本批量录入积分和道具\n"
            f"  {cmd_batch} 确认 - 紧凑格式（每行：玩家名 [道具] 天梯分 觐见分 [信仰点100]）先预览，确认后才录入\n"
            f"{cmd_abandon_oath} <玩家名> [新命途] - 标记背誓者\n"
        ), True),
        (None, inventory_section, False),
        (None, lottery_section, False),
        ("feature_gift_enabled", gift_section, False),
        (None, (
            f"[身份绑定]\n"
            f"绑定QQ @用户 - 为玩家绑定 QQ（诸神；防名片冒充）\n"
        ), True),
        (None, (
            f"[状态] (诸神权限)\n"
            f"添加状态 <玩家名> <状态名> <天数> [阻断=祷词,赠送] - 添加状态（可禁止该玩家使用指定功能）\n"
            f"移除状态 <玩家名> <状态名> - 移除指定状态\n"
            f"清除状态 <玩家名> - 清除所有状态\n"
            f"重命名状态 <玩家名> <旧状态名> <新状态名> - 改名（目标名已存在则合并，到期取更晚的）\n"
        ), True),
        ("feature_wish_enabled", wish_section, False),
        ("feature_qq_admin_enabled", (
            f"[群管] (诸神权限)\n"
            f"禁言 <秒数> @用户 - 禁言（默认60秒）\n"
            f"禁言列表 - 本群当前被禁言的人与剩余时间\n"
            f"解禁 @用户 - 解除禁言\n"
            f"踢人 @用户 - 踢出群聊\n"
            f"撤回 - 撤回引用消息\n"
            f"全员禁 / 全员解 - 全员禁言开关\n"
            f"设置精华 / 移除精华 - 精华消息管理（引用消息）\n"
            f"  保护: 群主和管理员不可被禁言/踢出\n"
        ), True),
        (None, (
            f"[管理] (管理员权限)\n"
            f"{cmd_wl} add/remove/list/setfaith\n"
            f"{cmd_wl} 待审/通过/全部通过 [确认]/拒绝 — 审核入群申请（超过 5 人需加「确认」）\n"
            f"同步白名单 [清理] — 同步群成员到待审名单，再用「{cmd_wl} 全部通过」授权（加「清理」才移除已不在群者）\n"
            f"{cmd_admin} 重置/删除/改名/清空/清除弃誓\n"
        ), True),
    ]

    # 段内可能因开关变成空串（如储物空间只剩诸神的三行时仍有内容），
    # 整段为空就直接不留（连空行一起省掉）；god_only 段只给诸神/群管看。
    body = "\n".join(
        text for feature_key, text, god_only in sections
        if text
        and (is_god or not god_only)
        and (feature_key is None or cfg_get(config, feature_key))
    )

    return (
        f"════════════\n"
        f"诸   神  愚   戏\n"
        f"信仰为局 众生为棋\n"
        f"════════════\n"
        f"\n"
        f"{body}"
        f"\n"
        f"初始之位：登神之路 {init_ladder} · 觐见之梯 {init_pilgrimage}\n"
        f"愿神明不要愚弄你。\n"
        f"{cmd_help} - 显示本帮助（冷却 {player_cd}s）"
    )


def format_gift_request(
    sender_name: str, receiver_name: str, item_name: str, grade, quantity: int,
    point_cost: Optional[int] = None,
) -> str:
    """Format gift notification for receiver."""
    from astrbot_plugin_faith_ladder.item_utils import format_item_display
    display = format_item_display(item_name, grade, quantity)
    cost_line = (
        f"\n手续费：{point_cost} 信仰点（不退还）"
        if point_cost is not None else ""
    )
    return (
        f"{sender_name} 将 {display} 递向 {receiver_name}\n"
        f"接收方发送「接受道具」接受\n"
        f"接收方发送「拒绝道具」拒绝"
        f"{cost_line}"
    )


def format_whitelist(entries: List[dict]) -> str:
    """Format whitelist display（数据全部来自 DB，是诸神白名单的唯一存储）。"""
    if not entries:
        return f"{GODS_ROSTER}为空。\n可用指令 /白名单 add 添加。"

    lines = [f"═══ {GODS_ROSTER} ═══", ""]
    for i, entry in enumerate(entries, 1):
        faith = entry.get("faith")
        faith_str = f" <{faith}>" if faith else ""
        lines.append(f"  {i}. {entry['entry_id']}{faith_str}")
    lines.append("")
    lines.append(f"─── 共 {len(entries)} 位 ───")
    return "\n".join(lines)


def format_pending_whitelist(entries: List[dict]) -> str:
    """Format pending entries（入群后等待超管确认的名单，尚未授权）。"""
    if not entries:
        return "没有待审的入群申请。"

    lines = [f"═══ {GODS_ROSTER}·待审 ═══", ""]
    for i, entry in enumerate(entries, 1):
        lines.append(f"  {i}. {entry['entry_id']}")
    lines.append("")
    lines.append("「白名单 通过 <QQ>」逐条确认，「白名单 全部通过」一次通过，「白名单 拒绝 <QQ>」丢弃。")
    return "\n".join(lines)


def format_remaining(seconds: int) -> str:
    """把剩余秒数写成人话：`2 天 3 小时` / `45 分钟` / `30 秒`。

    只留两级单位——这是给人看的剩余时间，不需要「1 天 2 小时 3 分 4 秒」。
    """
    seconds = max(0, int(seconds))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes, secs = divmod(rest, 60)
    if days:
        return f"{days} 天 {hours} 小时" if hours else f"{days} 天"
    if hours:
        return f"{hours} 小时 {minutes} 分钟" if minutes else f"{hours} 小时"
    if minutes:
        return f"{minutes} 分钟"
    return f"{secs} 秒"


# 一屏列不下太多人；超出的只报人数（完整名单要另想办法时再说）
MUTE_LIST_DISPLAY_LIMIT = 50


def format_mute_list(entries: List[dict], now: Optional[int] = None) -> str:
    """Format 禁言列表（被禁言的人 + 剩余时间，剩得久的在前）。

    entries: [{"user_id": str, "nickname": str, "until": int（解除禁言的秒级时间戳）}]
    昵称缺失时只显示 QQ 号——协议端的禁言列表扩展接口不一定带昵称。
    """
    if not entries:
        return "═══ 禁言列表 ═══\n\n现在没有人被禁言。"

    now = int(time.time()) if now is None else int(now)
    ordered = sorted(entries, key=lambda e: e.get("until", 0), reverse=True)
    lines = ["═══ 禁言列表 ═══", ""]
    for i, entry in enumerate(ordered[:MUTE_LIST_DISPLAY_LIMIT], 1):
        nickname = entry.get("nickname") or ""
        who = f"{nickname}({entry['user_id']})" if nickname else entry["user_id"]
        lines.append(f"  {i}. {who} — 剩余 {format_remaining(entry['until'] - now)}")
    if len(ordered) > MUTE_LIST_DISPLAY_LIMIT:
        lines.append(f"  …另有 {len(ordered) - MUTE_LIST_DISPLAY_LIMIT} 人未列出")
    lines.append("")
    lines.append(f"─── 共 {len(ordered)} 人 ───")
    return "\n".join(lines)


def format_score_result(
    player_name: str,
    ladder_delta: int,
    pilgrimage_delta: int,
    new_ladder: int,
    new_pilgrimage: int,
) -> str:
    """Format score entry result.

    数字保持「+16 → 1016」的箭头样式（一眼能看出变化）。
    """
    ladder_str = f"+{ladder_delta}" if ladder_delta >= 0 else str(ladder_delta)
    pilgrimage_str = f"+{pilgrimage_delta}" if pilgrimage_delta >= 0 else str(pilgrimage_delta)

    lines = [
        f"{player_name} 的积分已更新",
        f"登神之路: {ladder_str} → {new_ladder}",
        f"觐见之梯: {pilgrimage_str} → {new_pilgrimage}",
    ]
    return "\n".join(lines)


def format_inventory(player_name: str, items: list, capacity: Optional[int] = None) -> str:
    """Format player inventory display.
    items: [{"item_name": str, "grade": str|None, "quantity": int}, ...]
    capacity: 容量上限（道具种类数）；None 或 <= 0 时不显示容量行，输出与旧版逐字一致。
    """
    from astrbot_plugin_faith_ladder.item_utils import format_item_display

    # 历史数据可能早已超过上限（上限被调小过）：如实显示"已超出"，
    # 这类玩家只是暂时无法收纳新种类，并不清退已有道具。
    capacity_line = []
    if capacity is not None and capacity > 0:
        over = "（已超出）" if len(items) > capacity else ""
        capacity_line = [f"容量: {len(items)}/{capacity}{over}"]

    if not items:
        body = "\n".join([f"═══ 储物空间 ═══", f"玩家: {player_name}"] + capacity_line)
        return f"{body}\n\n储物空间满满当当，嘻～"

    lines = [f"═══ 储物空间 ═══", f"玩家: {player_name}"] + capacity_line + [""]
    for i, item in enumerate(items, 1):
        display = format_item_display(item["item_name"], item["grade"], item["quantity"])
        lines.append(f"{i}. {display}")
    return "\n".join(lines)


def format_prayer_trigger(player_name, player_faith, prayer_faith, delta, config=None,
                          crit=False, streak=0):
    """渲染祷词触发回复。

    delta 仅用于展示；是否真实改分由 config 的 prayer_score_enabled 决定，关闭时追加「不影响实际分数」提示。
    crit=True 表示随机到的分值正好是区间上限（大成功）；仅当 constants.PRAYER_CRIT_COPY_ENABLED
    为 True 时才走 crit 文案池，否则回落 positive（当前常量暂时关闭）。
    streak 为连续祷词天数（含今天），≥2 天才追加提示。
    """
    import random
    from astrbot_plugin_faith_ladder.prayer_messages import (
        PRAYER_MESSAGES, PRAYER_CRIT_MESSAGES, DEFAULT_PRAYER_POSITIVE, DEFAULT_PRAYER_NEGATIVE,
        DEFAULT_PRAYER_NEUTRAL, DEFAULT_PRAYER_MISMATCH, pick_prayer_streak_line,
    )

    faith_matches = player_faith == prayer_faith

    if faith_matches:
        god_name = player_faith
        if constants.PRAYER_CRIT_COPY_ENABLED and crit and delta > 0:
            messages = (
                PRAYER_CRIT_MESSAGES.get(prayer_faith)
                or PRAYER_MESSAGES.get(prayer_faith, {}).get("positive", DEFAULT_PRAYER_POSITIVE)
            )
            template_vars = {"god": god_name, "delta": delta}
        elif delta > 0:
            messages = PRAYER_MESSAGES.get(prayer_faith, {}).get("positive", DEFAULT_PRAYER_POSITIVE)
            template_vars = {"god": god_name, "delta": delta}
        elif delta < 0:
            messages = PRAYER_MESSAGES.get(prayer_faith, {}).get("negative", DEFAULT_PRAYER_NEGATIVE)
            template_vars = {"god": god_name, "delta": delta}
        else:
            messages = PRAYER_MESSAGES.get(prayer_faith, {}).get("neutral", DEFAULT_PRAYER_NEUTRAL)
            template_vars = {"god": god_name, "delta": delta}

        template = random.choice(messages)
        result = render_template(template, template_vars)
        msg = f"{patron_saw_prayer()}\n{result}"
    else:
        if delta == 0:
            msg = f"{player_faith}看到了你对{prayer_faith}的祈祷，决定对你进行惩罚……\n{patron_forgave_blasphemy()}"
        else:
            messages = PRAYER_MESSAGES.get(player_faith, {}).get("mismatch", DEFAULT_PRAYER_MISMATCH)
            template_vars = {"god": player_faith, "prayer": prayer_faith, "delta": str(delta)}
            template = random.choice(messages)
            result = render_template(template, template_vars)
            msg = f"{player_faith}看到了你对{prayer_faith}的祈祷，决定对你进行惩罚\n{result}"

    # 连续天数：第一次触发不吹嘘，≥2 天才提示
    streak_line = pick_prayer_streak_line(streak) if faith_matches else ""
    if streak_line:
        msg += f"\n{streak_line}"

    # 开关关闭时（默认）只做氛围互动，明确告知玩家本次不改变实际分数
    if not cfg_get(config, "prayer_score_enabled"):
        msg += "\n（本次结果暂时不会影响实际分数）"
    return msg
