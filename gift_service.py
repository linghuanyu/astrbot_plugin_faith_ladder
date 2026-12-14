"""赠送的发起和结算；所有外部通知在事务提交后发送。"""
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Awaitable, Callable, Dict, List, Optional

from astrbot_plugin_faith_ladder import constants
from astrbot_plugin_faith_ladder.db_manager import BEIJING_TZ
from astrbot_plugin_faith_ladder.item_utils import format_item_display, parse_item_full_name
from astrbot_plugin_faith_ladder.lottery_messages import ITEM_AMBIGUOUS
from astrbot_plugin_faith_ladder.messages import PLAYER_NOT_FOUND
from astrbot_plugin_faith_ladder.text_utils import chunk_texts

logger = logging.getLogger(__name__)


class _GiftAbort(Exception):
    """赠送事务内中止：抛出以触发 transaction() 回滚已扣道具/点数。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class GiftSendOutcome:
    """赠送发起结果；成功时手续费已扣、道具已从发送方扣下并写入 pending。"""

    ok: bool
    code: str
    message: str = ""
    item_name: Optional[str] = None
    grade: Optional[str] = None
    quantity: int = 0
    cost: int = 0
    balance: Optional[int] = None


class GiftService:
    def __init__(self, inventory):
        self.inventory = inventory
        self.db = inventory.db

    async def send_gift(
        self, group_id: str, sender_id: str, sender_name: str,
        receiver_id: str, receiver_name: str,
        raw_item_name: str, quantity: int,
    ) -> GiftSendOutcome:
        """发起赠送：扣道具 + 扣手续费 + 写 pending 在同一事务里完成。

        手续费按**实际扣下的等级** × 数量计；无等级/非标准等级拒绝。
        成功后才写入 pending；任何失败整体回滚，不留下已扣道具或已扣点数。
        成功后手续费不退——拒绝、超时、接收方接受时容量不足都不退。
        """
        if quantity <= 0:
            return GiftSendOutcome(False, "bad_quantity", "数量必须为正整数")
        if str(sender_id) == str(receiver_id):
            return GiftSendOutcome(False, "same_player", "不能赠送给自己。")

        base_name, input_grade = parse_item_full_name(raw_item_name)

        # 过期 pending 的退款先独立提交。若放进本次赠送事务里，新赠送因储物已满、
        # 点数不足等失败时会连带回滚旧退款，旧 pending 会继续把接收方锁住。
        pending = await self.db.get_pending_gift(group_id, receiver_id)
        if pending and self._expired(pending, constants.GIFT_TIMEOUT_SECONDS):
            await self.settle(group_id, receiver_id, pending["gift_id"], "timeout")

        try:
            async with self.db.transaction_savepoint():
                receiver = await self.db.get_player(group_id, receiver_id)
                if not receiver:
                    return GiftSendOutcome(
                        False, "not_found",
                        PLAYER_NOT_FOUND.format(name=receiver_name),
                    )

                sender = await self.db.get_player(group_id, sender_id)
                if not sender or sender.player_name != sender_name or receiver.player_name != receiver_name:
                    return GiftSendOutcome(False, "not_found", "玩家信息已变动，请重新赠送。")
                pending = await self.db.get_pending_gift(group_id, receiver_id)
                if pending:
                    return GiftSendOutcome(
                        False, "pending_exists",
                        f"{receiver_name} 有未处理的赠送，请先接受或拒绝后再发起新的赠送。",
                    )

                # 同名多等级又没写等级：不让 _pick_item_row 静默选一行（尤其是
                # 无等级行），否则扣下的等级和玩家以为的不是同一件。
                candidates = [
                    i for i in await self.db.get_player_items(group_id, sender_id)
                    if i["item_name"] == base_name
                ]
                if input_grade is None and len({i["grade"] for i in candidates}) > 1:
                    return GiftSendOutcome(False, "ambiguous", ITEM_AMBIGUOUS)

                success, msg, base_name, grade = await self.inventory.deduct_item(
                    group_id, sender_id, sender_name, raw_item_name, quantity,
                    commit=False,
                )
                if not success:
                    return GiftSendOutcome(False, "item_not_found", msg)

                if not await self.inventory.inventory_has_room(group_id, receiver_id, base_name, grade):
                    used = len(await self.db.get_player_items(group_id, receiver_id))
                    raise _GiftAbort(
                        "receiver_full",
                        f"{receiver_name} 的储物空间已满"
                        f"（{used}/{self.inventory.inventory_capacity()} 种），道具已退回。",
                    )

                unit_cost = constants.GIFT_POINT_COSTS.get(grade)
                if unit_cost is None:
                    raise _GiftAbort(
                        "ungraded",
                        f"{base_name} 没有有效等级，不能赠送；请先由诸神定级。",
                    )
                cost = unit_cost * quantity
                status, balance = await self.db.update_faith_points(
                    group_id, sender_id, -cost,
                    operator_id=sender_id, reason="赠送道具手续费",
                    commit=False, require_sufficient=True,
                )
                if status == "not_found":
                    raise _GiftAbort(
                        "not_found",
                        PLAYER_NOT_FOUND.format(name=sender_name),
                    )
                if status != "ok":
                    raise _GiftAbort(
                        "insufficient_points",
                        f"信仰点不足：赠送手续费需要 {cost}，当前 {balance or 0}。",
                    )

                items_json = json.dumps({
                    "item_name": base_name,
                    "grade": grade,
                    "quantity": quantity,
                    "point_cost": cost,
                }, ensure_ascii=False)
                if not await self.db.save_pending_gift(
                    group_id, str(receiver_id), str(sender_id), sender_name,
                    receiver_name, items_json, commit=False,
                ):
                    # 并发下另一笔赠送抢先落库：连同已经扣掉的点数和道具一起回滚。
                    raise _GiftAbort(
                        "pending_exists",
                        f"{receiver_name} 有未处理的赠送，道具与信仰点已退回。",
                    )

                return GiftSendOutcome(
                    True, "ok",
                    f"已扣除 {sender_name} 信仰点 {cost}（余额 {balance}），"
                    f"等待 {receiver_name} 接受。",
                    item_name=base_name, grade=grade, quantity=quantity,
                    cost=cost, balance=int(balance or 0),
                )
        except _GiftAbort as e:
            return GiftSendOutcome(False, e.code, e.message)

    @staticmethod
    def _expired(gift, seconds):
        created = datetime.strptime(gift['created_at'], '%Y-%m-%d %H:%M:%S').replace(tzinfo=timezone.utc)
        return (datetime.now(timezone.utc) - created).total_seconds() >= seconds

    async def settle(self, group_id, receiver_id, gift_id, action, *,
                     is_god=False, daily_limit=0, max_age_seconds=constants.GIFT_TIMEOUT_SECONDS):
        """按原赠送编号结算，拒绝过期请求认领后来同一接收方的新赠送。"""
        if action not in ('accept', 'reject', 'timeout'):
            raise ValueError(action)
        async with self.db.transaction():
            gift = await self.db.get_pending_gift(group_id, receiver_id)
            if not gift or gift['gift_id'] != gift_id:
                return 'stale', '没有待处理的赠送（或赠送已被处理）。'
            if self._expired(gift, max_age_seconds):
                action = 'timeout'
            elif action == 'timeout':
                return 'active', ''
            # 身份冲突群只冻结主动接受/拒绝。超时退款只用 sender_id/名字写库存，
            # 不依赖身份解析；若一并拦下，隔离群的 pending 会永久冻结、道具和
            # 手续费都退不回去（命令和删号在该群也都被禁用）。
            if action != 'timeout' and self.db.identity_blocked(group_id):
                return 'stale', '没有待处理的赠送（或赠送已被处理）。'
            items = gift['items']
            name, grade, qty = items['item_name'], items.get('grade'), items['quantity']
            display = format_item_display(name, grade, qty)
            sender = gift['sender_name']
            day = datetime.now(BEIJING_TZ).date().isoformat()
            if action == 'accept':
                if not is_god and daily_limit > 0:
                    count = await self.db.count_gift_accepts_today(group_id, receiver_id, day=day)
                    if count >= daily_limit:
                        return 'limit', f'今日接受道具次数已达上限（{daily_limit} 次/天）。'
                if not await self.db.get_player(group_id, receiver_id):
                    raise RuntimeError('接收方不存在')
                ok, reason = await self.inventory.receive_item(
                    group_id, receiver_id, gift['receiver_name'], name, qty, grade=grade, capped=True,
                )
                if ok:
                    if not is_god and not await self.db.record_gift_accept(group_id, receiver_id, day=day):
                        raise RuntimeError('写入赠送配额失败')
                    message = f'已接受 {sender} 赠送的 {display}'
                else:
                    action = 'full'
                    message = f'接受失败：{reason}。\n{display} 已退回 {sender}。'
            if action != 'accept':
                if not await self.db.get_player(group_id, gift['sender_id']):
                    raise RuntimeError('发送方不存在，保留原记录')
                ok, _ = await self.inventory.receive_item(
                    group_id, gift['sender_id'], sender, name, qty, grade=grade,
                )
                if not ok:
                    raise RuntimeError('道具退回失败')
                if action == 'reject':
                    message = f'已拒绝 {sender} 的赠送，{display} 已退回'
                elif action == 'timeout':
                    message = f"⏰ 赠送超时自动退回：{sender} → {gift['receiver_name']} 的 {display} 已退回发送方"
            if not await self.db.delete_pending_gift(group_id, receiver_id, gift_id):
                raise RuntimeError('赠送记录变动，取消本次结算')
            return action, message

    async def cleanup_expired_gifts(
        self, max_age_seconds: int = constants.GIFT_TIMEOUT_SECONDS,
        notify: Optional[Callable[[str, str], Awaitable[None]]] = None,
        on_refunded: Optional[Callable[[str, str], None]] = None,
    ) -> int:
        """清理超时的待处理赠送，退回道具给发送方。返回退回数量。
        notify(group_id, text) 用于向原群发送超时通知，可选。
        on_refunded(group_id, receiver_id) 用于让调用方清理自己的内存缓存，可选。

        通知按群收集、循环结束后每群一次发出：同一轮里退回多件时不再一件一条，
        文案过长再按 `chunk_texts` 拆成尽量少的几条。
        """
        expired = await self.db.get_expired_pending_gifts(max_age_seconds)
        refunded = 0
        notifications: Dict[str, List[str]] = {}
        for gift in expired:
            try:
                code, message = await self.settle(
                    gift['group_id'], gift['receiver_id'], gift['gift_id'], 'timeout',
                    max_age_seconds=max_age_seconds,
                )
                if code != 'timeout':
                    # 身份冲突群的主动结算会被冻结，但超时退款必须放行；这里只在
                    # 退款也被挡下时留痕，避免清理任务无声地每 60 秒空转。
                    if code == 'stale' and self.db.identity_blocked(gift['group_id']):
                        logger.warning(
                            f"[GiftCleanup] 群 {gift['group_id']} 身份数据冲突，"
                            f"赠送 {gift['sender_name']} -> {gift['receiver_name']} 暂缓退款"
                        )
                    continue
                if on_refunded:
                    try:
                        on_refunded(gift["group_id"], gift["receiver_id"])
                    except Exception as e:
                        logger.error(f"[GiftCleanup] 内存缓存清理失败: {e}")
                refunded += 1
                logger.info(f"[GiftCleanup] {message}")
                if notify:
                    notifications.setdefault(str(gift['group_id']), []).append(message)
            except Exception as e:
                logger.error(f"[GiftCleanup] 退回失败（{gift['sender_name']} -> {gift['receiver_name']}）: {e}")

        if notify:
            for group_id, lines in notifications.items():
                for chunk in chunk_texts(lines, sep="\n"):
                    try:
                        await notify(group_id, chunk)
                    except Exception as e:
                        logger.error(f"[GiftCleanup] 通知发送失败: {e}")
        return refunded
