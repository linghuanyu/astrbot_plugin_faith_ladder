"""
通用发送辅助。框架相关调用集中在此，便于三处合并转发逻辑共用一份实现。
"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Iterable, List, Optional, Tuple

from astrbot_plugin_faith_ladder import card_utils, messages, player_ids

if TYPE_CHECKING:
    from astrbot.api.event import AstrMessageEvent

try:
    from astrbot.api import logger
except ImportError:  # 无 AstrBot 环境（如跑测试）时退回标准库日志
    import logging
    logger = logging.getLogger(__name__)


async def sync_group_card(host, event, group_id, player) -> None:
    """按数据库记录把玩家最新群名片写入目标群（OneBot set_group_card）。

    口径：不检测/不读取现有名片，直接用玩家最新记录拼出名片覆盖写入。
    只在绑定 QQ 且为规范 QQ 号时同步；群被访问控制排除、宿主没有 bot、
    协议端调用失败/超时都只记日志，绝不抛出——名片同步失败不能影响积分
    写入与指令回复。

    做成模块级函数而不是 mixin 方法：最小测试宿主不一定继承 SharedSendMixin。
    """
    if player is None:
        logger.debug("[CardSync] 无玩家记录，跳过群名片同步")
        return
    qq_id = getattr(player, "qq_id", None)
    if not player_ids.is_canonical_qq(qq_id):
        logger.debug(
            f"[CardSync] 玩家 {getattr(player, 'player_name', '?')} 未绑定有效 QQ，跳过群名片同步"
        )
        return

    blocked_fn = getattr(host, "_group_access_blocked", None)
    if callable(blocked_fn):
        try:
            if blocked_fn(group_id):
                logger.debug(f"[CardSync] 群 {group_id} 被访问控制排除，跳过群名片同步")
                return
        except Exception as e:
            logger.warning(f"[CardSync] 群访问控制判定失败，继续尝试同步名片: {e}")

    bot = getattr(event, "bot", None)
    call_action = getattr(bot, "call_action", None)
    if not callable(call_action):
        logger.debug(f"[CardSync] 事件缺少 bot.call_action，跳过群名片同步 group={group_id}")
        return

    specific_classes = getattr(host, "_specific_classes", None)
    lookup = (
        card_utils.build_specific_class_lookup(specific_classes)
        if isinstance(specific_classes, dict) and specific_classes
        else None
    )
    card = card_utils.format_group_card(player, lookup)
    if not card:
        logger.debug("[CardSync] 名片文本为空，跳过群名片同步")
        return

    try:
        await asyncio.wait_for(
            call_action(
                "set_group_card",
                group_id=int(group_id),
                user_id=int(qq_id),
                card=card,
            ),
            timeout=5,
        )
        logger.debug(
            f"[CardSync] 已更新群名片 group={group_id} qq={qq_id} card={card}"
        )
    except asyncio.TimeoutError:
        logger.warning(
            f"[CardSync] 更新群名片超时（5s）group={group_id} qq={qq_id}"
        )
    except Exception as e:
        logger.warning(
            f"[CardSync] 更新群名片失败 group={group_id} qq={qq_id}: {e}"
        )


async def sync_group_cards(host, event, group_id, players) -> None:
    """批量同步多名玩家的群名片（限并发 5，同一 player_id 只同步一次）。

    调用方传进来的列表可能含同一玩家的多个中间快照（如批量录入里同一人出现
    两次），按顺序取最后一份（即事务提交后最新的记录）。每个玩家独立
    try/except 记日志，单个失败不影响其他玩家，也绝不向调用方抛出。
    """
    latest = {}
    for player in players or []:
        if player is None:
            continue
        player_id = getattr(player, "player_id", None)
        if not player_id:
            continue
        latest[player_id] = player  # 后出现的覆盖先出现的 = 取最后一份快照
    if not latest:
        return

    semaphore = asyncio.Semaphore(5)

    async def _one(player):
        async with semaphore:
            try:
                await sync_group_card(host, event, group_id, player)
            except Exception as e:
                # sync_group_card 自身已兜住网络异常；这里是最后一道防线，
                # 避免一条意外异常打断其余玩家的名片同步。
                logger.warning(
                    f"[CardSync] 同步群名片时出现意外异常 "
                    f"player={getattr(player, 'player_name', '?')}: {e}"
                )

    await asyncio.gather(*(_one(player) for player in latest.values()))


async def resolve_at_target(
    host, event, group_id
) -> Tuple[bool, Optional[object], Optional[str]]:
    """解析指令参数里的 @ 目标，返回 `(has_at, player, error)`。

    宿主没有 `_get_at_user_id` 或没 @ 任何人时返回 `(False, None, None)`，调用方
    应继续走原来按玩家名的解析路径。有 @ 时优先用宿主的
    `_resolve_player_by_at(group_id, at_id, event)`（已绑定 QQ 优先、未绑定才按
    名片匹配）；宿主没有该方法时退回 `db_manager.get_player_by_qq`。
    @ 了人却解析不到任何玩家时返回 `(True, None, messages.AT_TARGET_UNRESOLVED)`。
    """
    get_at = getattr(host, "_get_at_user_id", None)
    if not callable(get_at):
        return False, None, None
    try:
        at_id = await get_at(event)
    except Exception as e:
        # 取不到 @ 的 QQ（消息段结构不同/宿主版本差异）：按没有 @ 处理，
        # 走原来的玩家名路径，不把整条指令误报成"目标无法识别"。
        logger.warning(f"[AtTarget] 解析 @ 用户失败，回退玩家名路径: {e}")
        return False, None, None
    if not at_id:
        return False, None, None

    resolve = getattr(host, "_resolve_player_by_at", None)
    player = None
    error = None
    if callable(resolve):
        try:
            player, error = await resolve(group_id, at_id, event)
        except Exception as e:
            logger.warning(f"[AtTarget] 按 @ 解析玩家失败 group={group_id} qq={at_id}: {e}")
            player, error = None, str(e)
    else:
        db_manager = getattr(host, "db_manager", None)
        get_by_qq = getattr(db_manager, "get_player_by_qq", None)
        if callable(get_by_qq):
            try:
                player = await get_by_qq(group_id, str(at_id))
            except Exception as e:
                logger.warning(
                    f"[AtTarget] 按 QQ 查玩家失败 group={group_id} qq={at_id}: {e}"
                )
                player, error = None, str(e)

    if player is not None:
        return True, player, None
    if error:
        logger.debug(f"[AtTarget] @ 目标解析失败 group={group_id} qq={at_id}: {error}")
    return True, None, messages.AT_TARGET_UNRESOLVED


def wrap_message_chain(components: Iterable):
    """把组件列表包成框架认识的 MessageChain。

    踩过的坑：`context.send_message(umo, [Plain(...)])` 在 AstrBot v4 上会抛
    `'list' object has no attribute 'chain'`（框架内部要访问 `.chain`），消息被
    静默丢弃——赠送超时通知与祈愿播报都栽在这里。v4 要用
    `MessageChain(chain=[...])`；旧版本直接收 list，所以导入失败时原样返回。
    """
    items: List = list(components)
    for import_path in (
        ("astrbot.core.message.message_event_result", "MessageChain"),
        ("astrbot.api.message_components", "MessageChain"),
    ):
        try:
            module = __import__(import_path[0], fromlist=[import_path[1]])
            factory = getattr(module, import_path[1])
        except Exception:
            continue
        try:
            return factory(chain=items)
        except TypeError:
            try:
                return factory(items)
            except Exception:
                continue
    return items


class SharedSendMixin:
    """合并转发发送辅助。"""

    async def _send_forward_text(
        self, event: "AstrMessageEvent", group_id: str, nickname: str, text: str
    ) -> bool:
        """以合并转发的形式发送长文本。

        返回 True 表示已发送成功（并已 stop_event），调用方应直接 return；
        返回 False 表示合并转发不可用，调用方应回退为普通文本回复。

        这里是**裸 OneBot 调用**：AstrBot 没有「立即发送合并转发并告知成败」的
        高层 API，适配器只在消息链里遇到 Node/Nodes 组件时才自己转换。而
        `call_action` 的参数会被直接 `json.dumps`（WS 走 `json.dumps`，HTTP 走
        httpx 的 `json=`），所以必须给纯 dict。此前传的是 AstrBot 的 Node 组件
        （pydantic 模型），序列化时抛
        `TypeError: Object of type Node is not JSON serializable`，被收尾的
        `except Exception` 吞掉——天梯榜 / 觐见榜 / 储物空间因此一直静默回退成
        纯文本，坏在哪只有日志能回答。

        payload 形状与适配器 `Nodes.to_dict()` 的产物一致：节点作者字段是
        `user_id` / `nickname`（不是 AstrBot Node 的 `name` / `uin`），
        正文用 OneBot 的数组形态。正文只有纯文本，图片才需要先转 base64。
        """
        try:
            bot_id = int(event.get_self_id())
        except (TypeError, ValueError):
            bot_id = 123456789
        payload = {
            "messages": [
                {
                    "type": "node",
                    "data": {
                        "user_id": str(bot_id),
                        "nickname": nickname,
                        "content": [{"type": "text", "data": {"text": text}}],
                    },
                }
            ]
        }
        try:
            await event.bot.call_action(
                "send_group_forward_msg",
                group_id=int(group_id),
                **payload,
            )
        except Exception as e:
            logger.warning(f"合并转发发送失败，回退纯文本: {e}")
            return False
        event.stop_event()
        return True
