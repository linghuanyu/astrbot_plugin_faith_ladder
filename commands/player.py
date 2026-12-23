"""
玩家档案与身份绑定（录入/检测/绑定/换绑/职业/立誓/弃誓）。

实现体所在模块：`@filter.command` 装饰器与指令注册保留在 main.py。
AstrBot 只扫描插件类自身的方法来注册指令，装饰器放进 mixin 会被沿 MRO
重复扫到，导致重复注册并中断后续指令的注册（约定见 commands/__init__.py）。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from astrbot.api.event import AstrMessageEvent

from astrbot_plugin_faith_ladder.text_utils import (
    CQ_CODE_RE, looks_like_mention_tail, strip_mentions, to_halfwidth,
)

from astrbot_plugin_faith_ladder import constants
from astrbot_plugin_faith_ladder.cooldown import cooldown_check
from astrbot_plugin_faith_ladder.commands.shared import (
    resolve_at_target, sync_group_card,
)
from astrbot_plugin_faith_ladder.messages import (
    FAITH_REGISTER_COOLDOWN_MSG, OATH_COOLDOWN_MSG, PERMISSION_DENIED,
    PLAYER_NOT_FOUND,
)
from astrbot_plugin_faith_ladder.models import (
    FAITH_TO_PATH, VALID_CLASSES, VALID_FAITHS, VALID_PATHS,
)
try:
    from astrbot.api import logger
except ImportError:  # 无 AstrBot 环境（如跑测试）时退回标准库日志
    import logging
    logger = logging.getLogger(__name__)


class PlayerCommandsMixin:
    """玩家档案与身份绑定（录入/检测/绑定/换绑/职业/立誓/弃誓）。"""

    @staticmethod
    def _member_card_text(info) -> str:
        """从 get_group_member_info 的返回值里取群名片（card 优先，回退昵称）。"""
        if not isinstance(info, dict):
            return ""
        return str(info.get("card") or info.get("nickname") or "")

    @staticmethod
    def _count_card_fields(parsed) -> int:
        """解析结果里非空字段数，用来判断两份名片哪份更完整。"""
        if not parsed:
            return 0
        return sum(1 for value in parsed.values() if value)

    @staticmethod
    def _merge_card_parses(*parsed_dicts):
        """按字段合并多份名片解析结果：靠前的来源优先，空字段由后面的补。"""
        merged = {
            "specific_faith": None, "faith": None, "class_": None, "player_name": None,
        }
        for parsed in parsed_dicts:
            if not parsed:
                continue
            for key in merged:
                if merged[key] is None and parsed.get(key):
                    merged[key] = parsed[key]
        return merged

    async def _fetch_member_card(self, event: "AstrMessageEvent", group_id: str, qq: str):
        """读取目标成员的群名片，返回 `(card, source, parsed, error)`。

        来源优先级：`get_group_member_info(no_cache=True)` → At 原文 → 群成员列表。

        - **no_cache=True**：OneBot11 默认使用协议端缓存。玩家刚改完群名片、诸神
          立刻录入时，缓存里可能还是改之前的旧名片（2026-12-04 线上：
          `【命运】明眸 终末之笔 1000 100` 被读成「明眸」，命途/职业全空，
          于是回「缺少必要参数」）。
        - **At 原文**：适配器拼进 message_str 的就是群名片；接口拿到的更旧/不全时
          用它按字段补全（两份都解析，不整段二选一）。
        - **群成员列表**：前两者都拿不到时兜底。
        """
        api_card = ""
        error = None
        try:
            info = await event.bot.get_group_member_info(
                group_id=int(group_id), user_id=int(qq), no_cache=True
            )
            api_card = self._member_card_text(info)
        except TypeError:
            # 老协议端/包装不认 no_cache：退回不带该参数的调用（保持旧行为）
            try:
                info = await event.bot.get_group_member_info(
                    group_id=int(group_id), user_id=int(qq)
                )
                api_card = self._member_card_text(info)
            except Exception as e:
                error = e
        except Exception as e:
            error = e

        at_card = ""
        for name, at_qq in self._mention_texts(event):
            if name and str(at_qq) == str(qq):
                at_card = str(name)
                break

        api_parsed = self._parse_card_info(api_card) if api_card else None
        at_parsed = (
            self._parse_card_info(at_card)
            if at_card and at_card != api_card
            else None
        )
        merged = self._merge_card_parses(api_parsed, at_parsed)

        if not api_card and not at_card:
            # 接口和 At 原文都拿不到：翻群成员列表兜底。
            # 取不到这个方法时不算错误——否则"名片是空的"会被误报成接口异常。
            list_members = getattr(event.bot, "get_group_member_list", None)
            if callable(list_members):
                try:
                    members = await list_members(group_id=int(group_id))
                    for member in members or []:
                        if str(member.get("user_id")) == str(qq):
                            list_card = str(member.get("card") or member.get("nickname") or "")
                            if list_card:
                                return (
                                    list_card, "群成员列表",
                                    self._parse_card_info(list_card), error,
                                )
                            break
                except Exception as e:
                    if error is None:
                        error = e
            return "", "未读到", merged, error

        # 展示用名片取字段更完整的那份（并列时用接口的）
        if self._count_card_fields(at_parsed) > self._count_card_fields(api_parsed):
            return at_card, "At 提及原文", merged, error
        if api_card and at_card and at_card != api_card:
            at_contributed = any(
                api_parsed.get(key) is None and merged.get(key)
                for key in merged
            )
            if at_contributed:
                return api_card, "成员信息接口 + At 提及原文", merged, error
        if api_card:
            return api_card, "成员信息接口", merged, error
        return at_card, "At 提及原文", merged, error

    async def _register_player_impl(self, event: "AstrMessageEvent"):
        """录入新玩家。（注册在 main.py）"""
        blocked, gate_msg = await self._gate(event, None)
        if blocked:
            if gate_msg:
                yield event.plain_result(gate_msg)
            return
        group_id = self._get_group_id(event)
        user_id = str(event.get_sender_id())

        if not await self._check_perm(event):
            yield event.plain_result(PERMISSION_DENIED["god_only"])
            return

        # 录入必须 @ 目标成员：不再支持手动输入姓名录入（弱身份、易录错人）。
        # 放在参数解析之前：没有 @ 时连参数都不解析，直接回用法。
        at_user_id = await self._get_at_user_id(event)
        if not at_user_id:
            yield event.plain_result(
                "用法：录入玩家 @用户 [姓名] [命途] [职业] [分] [分]\n"
                "请 @ 要录入的群成员（不再支持手动输入姓名录入）。"
            )
            return

        args = self._get_args(event, "录入玩家")
        if not args:
            args = self._get_args(event, "register") or self._get_args(event, "添加玩家")

        auto_faith = None
        auto_class = None
        auto_name = None
        auto_specific_faith = None
        card = ""
        card_source = "未读到"
        card_read_error = None

        # 群名片可能被协议端缓存成旧版本（玩家刚改完名片就来录入）。这里不是
        # 简单读一次接口：no_cache 新读 → At 原文 → 成员列表，按字段合并。
        card, card_source, parsed, card_read_error = await self._fetch_member_card(
            event, group_id, at_user_id
        )
        auto_faith = parsed["faith"]
        auto_class = parsed["class_"]
        auto_name = parsed["player_name"]
        auto_specific_faith = parsed["specific_faith"]
        if card_read_error is not None:
            # 不再静默：取不到名片时下面只会报"缺少必要参数"，看不出真正原因
            # （机器人没有查看群成员的权限、对方已退群、适配器接口异常）
            logger.warning(
                f"[Register] 读取群成员信息失败 group={group_id} qq={at_user_id}: "
                f"{card_read_error}（已尝试 At 原文/成员列表兜底，名片={card or '空'}）"
            )

        # 从参数文本中提取显式值
        # args 来自 _get_args()，@ 提及已在那边整段剥掉：适配器把**整张名片**拼成
        # "@昵称(QQ)"，只按空白截断会漏下 "渔夫 1000 100(QQ)" 这种尾巴，"渔夫"
        # 会顶掉名片姓名、"100(QQ)" 会直接变成玩家名。这里再兜一次底（宿主换了
        # @ 文本形态时），下面还会把"@残尾"形状的名字候选丢掉。
        explicit_name = None
        explicit_faith = None
        explicit_class = None
        explicit_specific_faith = None
        scores = []

        clean_args = strip_mentions(args)

        parts = clean_args.split() if clean_args else []

        # 分类参数：数字→分数，具体职业名→职业（并带出信仰/命途），
        # 具体信仰→信仰（推出命途），命途→命途，基础职业→职业，其余→玩家名候选。
        #
        # 具体职业名与信仰名必须先于「玩家名」判定：名片上写的是具体职业
        # （混乱·猎人 → 渔夫），诸神照抄进参数时，此前会落进名字候选，
        # 又因为显式名优先于名片解析，被 @ 的人会静默录成一个叫「渔夫」的玩家
        # （职业/命途由名片补全，校验还能全过）。
        name_candidates = []

        for p in parts:
            try:
                # 用 int() 而非 isdigit()，以支持 +500 / -5 这类带符号分数；
                # 折半角是为了全角加减号（＋500 / －5）——int() 认不出全角符号
                scores.append(int(to_halfwidth(p)))
                continue
            except ValueError:
                pass
            specific = self._specific_classes.get(p)
            if specific:
                # (具体信仰, 命途, 基础职业)
                explicit_class = specific[2]
                if explicit_specific_faith is None:
                    explicit_specific_faith = specific[0]
                if explicit_faith is None:
                    explicit_faith = specific[1]
            elif p in VALID_FAITHS:
                if explicit_specific_faith is None:
                    explicit_specific_faith = p
                if explicit_faith is None:
                    explicit_faith = FAITH_TO_PATH.get(p)
            elif p in VALID_PATHS:
                explicit_faith = p
            elif p in VALID_CLASSES:
                explicit_class = p
            else:
                # 具体职业简称兜底（「子嗣牧」→「子嗣牧师」）：必须排在信仰/命途/
                # 基础职业之后——「生命」既是命途、也是「生命贤者」的前缀，
                # 得先按命途算（名片上写【生命】的本意就是命途）。
                # 认了简称就不再落进名字候选（那正是「渔夫」占掉名字槽的事故形态）。
                abbreviation = self._specific_class_prefixes.get(p)
                if abbreviation:
                    explicit_class = abbreviation[2]
                    if explicit_specific_faith is None:
                        explicit_specific_faith = abbreviation[0]
                    if explicit_faith is None:
                        explicit_faith = abbreviation[1]
                else:
                    name_candidates.append(p)

        # 非数字/信仰/职业的词，取第一个**不是 @ 残尾**的作为玩家名。
        # "X(本消息某个@的QQ)" 一定是 @ 文本没剥干净留下的（见 text_utils.strip_mentions），
        # 把它当名字就会录出一个假玩家（线上真出现过「100(2921544554)」这种名字）。
        at_qqs = [qq for _name, qq in self._mention_texts(event)]
        for candidate in name_candidates:
            if looks_like_mention_tail(candidate, at_qqs):
                logger.warning(f"[Register] 丢弃疑似 @ 残尾的名字候选: {candidate}")
                continue
            explicit_name = candidate
            break

        # 合并：显式 > 自动提取
        player_name = explicit_name or auto_name
        faith_name = explicit_faith or auto_faith
        class_name = explicit_class or auto_class
        specific_faith = explicit_specific_faith or auto_specific_faith

        # 校验必填项
        errors = []
        if not player_name:
            errors.append("玩家名（未从名片识别到，请在参数中指定）")
        if not faith_name:
            errors.append(f"命途（可选: {'/'.join(VALID_PATHS)}）")
        if not class_name:
            errors.append(f"职业（可选: {'/'.join(VALID_CLASSES)}）")

        if errors:
            # 留痕：把"机器人实际读到的名片"写进日志，线上再遇到时不用靠猜
            logger.warning(
                f"[Register] 缺少必要参数 group={group_id} qq={at_user_id or '-'} "
                f"source={card_source} card={card or '空'} "
                f"parsed=姓名:{auto_name or '?'} 信仰:{auto_specific_faith or auto_faith or '?'} "
                f"职业:{auto_class or '?'} args={clean_args!r}"
            )
            # 「补一次即可」示例：已知的照原样填上，缺的留 <占位>，让诸神能直接照抄
            # （此前只列缺失项与可选值，补写时还得自己拼命令）。
            # 录入必带 @：名字默认取名片，缺了才要补
            sample_tokens = ["@用户"]
            if not player_name:
                sample_tokens.append("<姓名>")
            if not faith_name:
                sample_tokens.append("<命途>")
            if not class_name:
                sample_tokens.append("<职业>")
            sample = "录入玩家 " + " ".join(sample_tokens)

            auto_info = ""
            if card_read_error is not None:
                auto_info = (
                    f"\n未能读取被 @ 用户的群名片（{card_read_error}）："
                    "可能是机器人没有查看群成员的权限，或对方已不在群内。"
                )
            # 把原始名片与来源一并回显：下次失败时，回复本身就是证据
            # （能区分"名片没写全"和"机器人读到旧缓存"）。
            auto_info += (
                f"\n机器人读到的名片：「{card or '（空）'}」（来源：{card_source}）\n"
                f"从名片自动提取: 姓名={auto_name or '?'}, "
                f"信仰={auto_specific_faith or auto_faith or '?'}, "
                f"命途={auto_faith or '?'}, 职业={auto_class or '?'}"
            )
            yield event.plain_result(
                f"缺少必要参数: {', '.join(errors)}\n"
                f"补一次即可（把 <…> 换成实际值）：{sample}\n"
                f"完整用法：录入玩家 @用户 [姓名] [命途] [职业] [登神之路分] [觐见分]\n"
                f"命途与职业也可写成具体信仰名（如 命运）或具体职业名（如 子嗣牧师）{auto_info}"
            )
            return

        max_name_len = constants.PLAYER_NAME_MAX_LENGTH
        if len(player_name) > max_name_len:
            yield event.plain_result(f"玩家名过长，最长 {max_name_len} 个字符。")
            return

        if faith_name not in VALID_PATHS:
            yield event.plain_result(f"无效的命途: {faith_name}。可选: {'/'.join(VALID_PATHS)}")
            return

        if class_name not in VALID_CLASSES:
            yield event.plain_result(f"无效的职业: {class_name}。可选: {'/'.join(VALID_CLASSES)}")
            return

        # 分数处理
        if len(scores) >= 2:
            ladder_score, pilgrimage_score = scores[0], scores[1]
        elif len(scores) == 1:
            ladder_score = scores[0]
            pilgrimage_score = constants.INIT_PILGRIMAGE_SCORE
        else:
            ladder_score = constants.INIT_LADDER_SCORE
            pilgrimage_score = constants.INIT_PILGRIMAGE_SCORE

        # 检查玩家是否已存在
        existing = await self.db_manager.get_player_by_name(group_id, player_name)
        if existing:
            yield event.plain_result(f"玩家 {player_name} 已存在。")
            return

        # 直接注册玩家：@ 路径恒绑定被录入者的 QQ（无 @ 路径已在入口处拒绝）
        qq_to_bind = at_user_id
        success, message = await self.ladder_service.register_player(
            group_id, player_name, faith_name, class_name,
            ladder_score, pilgrimage_score, user_id,
            qq_id=qq_to_bind,
            # 具体信仰：参数里写了具体职业名/信仰名就用它，否则用名片解析出的
            specific_faith=specific_faith,
        )

        if success:
            # 分数落库已提交：按最新记录同步被录入者的群名片（失败只记日志）
            synced = await self.db_manager.get_player_by_name(group_id, player_name)
            await sync_group_card(self, event, group_id, synced)

        # 回复统一：注册结果（玩家名/职业/信仰/分数/信仰文案），成功时 @ 被录入的人。
        # 曾在此拼过「（对应群名片：X，QQ: Y）」与「已自动绑定你的 QQ」，按需求去掉；
        # 后者依赖的"祷词确认后取消录入"机制早已移除，那句后果本就不成立。
        if success and at_user_id and at_user_id.isdigit():
            from astrbot.core.message.components import At, Plain
            yield event.chain_result([
                At(qq=int(at_user_id)),
                Plain(text=f" {message}")
            ])
        else:
            yield event.plain_result(message)

    async def _register_faith_impl(self, event: "AstrMessageEvent"):
        """凭自己的群名片自助录入。（注册在 main.py）

        与「录入玩家 @用户」共用同一套名片解析与落库路径，区别只在：
        - 不需要诸神权限：名片由发送者自己维护，录入出的记录也绑定发送者自己的 QQ
        - 不接受参数、分数只取初始值：否则任何人都能给自己填任意分数
        - 已有记录一律不接管：弱身份（群名片）不能产生换绑/抢占这类持久副作用
        """
        blocked, gate_msg = await self._gate(event, None)
        if blocked:
            if gate_msg:
                yield event.plain_result(gate_msg)
            return

        group_id = self._get_group_id(event)
        user_id = str(event.get_sender_id())
        if not user_id.isdigit():
            yield event.plain_result("无法确认你的 QQ 号，信仰注册需在 QQ 群内使用。")
            return

        # 参数一律不认：分数若可自填就失去意义，姓名/命途/职业也只认群名片
        if any(self._get_args(event, name) for name in ("信仰注册", "faithregister", "自助注册")):
            yield event.plain_result(
                "信仰注册只认群名片，不接受参数。\n"
                "请把 姓名 / 命途（或具体信仰）/ 职业（或具体职业）写进群名片后再发送，"
                "例如：【繁荣】张三 战士"
            )
            return

        # 一个 QQ 在同一群只能绑定一个玩家：已经登记过的人不必（也不能）再注册
        existing_qq = await self.db_manager.get_player_by_qq(group_id, user_id)
        if existing_qq:
            yield event.plain_result(
                f"你的 QQ 已绑定玩家「{existing_qq.player_name}」，无需重复注册。\n"
                "如需改名或换绑，请联系诸神。"
            )
            return

        # 冷却放在「已有绑定」早退之后：名片写错可立即改完重试，不会白烧 600s。
        blocked, cd_msg = self._player_cooldown_block(
            event, "faith_register", FAITH_REGISTER_COOLDOWN_MSG
        )
        if blocked:
            if cd_msg:
                yield event.plain_result(cd_msg)
            self._stop_event_quietly(event)
            return

        # 与「录入玩家」共用同一套名片读取：no_cache 新读 → At 原文 → 成员列表。
        # 自助注册通常没有 @，At 原文为空，主要靠 no_cache 解决"刚改完名片就读到旧版"。
        card, card_source, parsed, card_error = await self._fetch_member_card(
            event, group_id, user_id
        )
        if card_error is not None:
            # 与录入玩家一致：取不到名片要说清原因，否则玩家只会看到"格式不符"
            logger.warning(
                f"[SelfRegister] 读取群成员信息失败 group={group_id} qq={user_id}: "
                f"{card_error}（已尝试成员列表兜底，来源={card_source}，名片={card or '空'}）"
            )
        if not card.strip():
            if card_error is not None:
                yield event.plain_result(
                    f"未能读取你的群名片（{card_error}）。\n"
                    "可能是机器人没有查看群成员的权限，或你的账号信息暂时不可用；"
                    "请稍后再试，或请诸神用「录入玩家 @你」代为录入。"
                )
            else:
                yield event.plain_result(
                    "你的群名片是空的，无法识别。请先设置群名片"
                    "（姓名 / 命途 / 职业）后再发送「信仰注册」。"
                )
            return

        player_name = parsed["player_name"]
        faith_name = parsed["faith"]
        class_name = parsed["class_"]
        specific_faith = parsed["specific_faith"]

        missing = []
        if not player_name:
            missing.append("姓名")
        if not faith_name:
            missing.append("命途（或具体信仰）")
        if not class_name:
            missing.append("职业（或具体职业）")
        if missing:
            yield event.plain_result(
                f"群名片「{card}」不符合录入格式，缺少: {', '.join(missing)}\n"
                "格式示例：【繁荣】张三 战士（具体信仰 + 姓名 + 职业）\n"
                "           张三 生命 战士（姓名 + 命途 + 基础职业）\n"
                f"当前识别: 姓名={player_name or '?'}, "
                f"信仰={specific_faith or faith_name or '?'}, "
                f"职业={class_name or '?'}\n"
                "改好群名片后再发送「信仰注册」；也可请诸神用「录入玩家 @你」代为录入。"
            )
            return

        max_name_len = constants.PLAYER_NAME_MAX_LENGTH
        if len(player_name) > max_name_len:
            yield event.plain_result(
                f"名片里的玩家名过长（{len(player_name)} 字），最长 {max_name_len} 个字符。"
            )
            return

        existing = await self.db_manager.get_player_by_name(group_id, player_name)
        if existing:
            if existing.qq_id == user_id:
                would_be = "你的 QQ 已绑定该玩家，无需重复注册。"
            elif existing.qq_id:
                would_be = (
                    "该玩家已被其他 QQ 绑定，信仰注册不会接管已有记录。\n"
                    "请把群名片改成与你本人对应的姓名，或联系诸神处理。"
                )
            else:
                would_be = (
                    "该玩家尚未绑定 QQ。为防冒充，信仰注册不会接管已有记录；"
                    "请联系诸神用「绑定QQ」处理。"
                )
            yield event.plain_result(f"玩家「{player_name}」已在本宇宙中。{would_be}")
            return

        self._player_cooldown_start(event, "faith_register")
        success, message = await self.ladder_service.register_player(
            group_id, player_name, faith_name, class_name,
            constants.INIT_LADDER_SCORE, constants.INIT_PILGRIMAGE_SCORE,
            user_id,
            qq_id=user_id,
            specific_faith=specific_faith,
        )
        if not success:
            self._player_cooldown_clear(event, "faith_register")
            yield event.plain_result(message)
            return

        logger.info(
            f"[SelfRegister] 自助录入成功 group={group_id} qq={user_id} "
            f"name={player_name} faith={faith_name} class={class_name}"
        )
        # 落库已提交：按最新记录把名片统一成插件格式（失败只记日志）
        synced = await self.db_manager.get_player_by_name(group_id, player_name)
        await sync_group_card(self, event, group_id, synced)
        from astrbot.core.message.components import At, Plain
        yield event.chain_result([
            At(qq=int(user_id)),
            Plain(text=f" {message}"),
        ])

    async def _bind_qq_impl(self, event: "AstrMessageEvent"):
        """为指定玩家绑定 QQ（诸神权限）。（注册在 main.py）"""
        blocked, gate_msg = await self._gate(event, None)
        if blocked:
            if gate_msg:
                yield event.plain_result(gate_msg)
            return
        group_id = self._get_group_id(event)
        if not await self._check_perm(event):
            yield event.plain_result(PERMISSION_DENIED["god_only"])
            return

        at_user_id = await self._get_at_user_id(event)
        if not at_user_id:
            yield event.plain_result(
                "用法：绑定QQ @用户\n"
                "请 @ 要绑定 QQ 的群成员（不再支持按玩家名反查，避免名片冒充）。"
            )
            return

        target_qq = str(at_user_id)
        player, err = await self._resolve_player_by_at(group_id, at_user_id, event)
        if err:
            yield event.plain_result(err)
            return

        # 检查 QQ 唯一约束
        existing = await self.db_manager.get_player_by_qq(group_id, target_qq)
        if existing and existing.player_id != player.player_id:
            yield event.plain_result(
                f"QQ {target_qq} 已绑定到玩家 {existing.player_name}，"
                "一个 QQ 在同一群只能绑定一个玩家。"
            )
            return

        if player.qq_id == target_qq:
            yield event.plain_result(f"玩家 {player.player_name} 已绑定 QQ {target_qq}，无需重复绑定。")
            return

        if player.qq_id:
            yield event.plain_result("该玩家已有 QQ 绑定，请使用「换绑QQ」。")
            return
        ok, message, _old = await self.db_manager.rebind_player_qq(
            group_id, player.player_id, target_qq,
        )
        if not ok:
            yield event.plain_result(f"绑定失败：{message}")
            return

        self.ladder_service.invalidate_leaderboard_cache(group_id)
        yield event.plain_result(
            f"已绑定：玩家 {player.player_name} ↔ QQ {target_qq}\n"
            "后续该玩家可使用需鉴权的指令（赠送/接受/拒绝道具等）。"
        )

    async def _rebind_qq_impl(self, event: "AstrMessageEvent"):
        """为玩家换绑 QQ（诸神权限）。（注册在 main.py）"""
        blocked, gate_msg = await self._gate(event, None)
        if blocked:
            if gate_msg:
                yield event.plain_result(gate_msg)
            return
        group_id = self._get_group_id(event)
        if not await self._check_perm(event):
            yield event.plain_result(PERMISSION_DENIED["god_only"])
            return

        args = self._get_args(event, "换绑QQ")
        if not args:
            # 别名调用同样要取到参数（此前用 rebindqq 时参数为空 → 每次都只回用法）
            args = self._get_args(event, "rebindqq") or self._get_args(event, "换绑qq")
        cleaned = CQ_CODE_RE.sub('', args).strip() if args else ""
        parts = cleaned.split()
        at_user_id = await self._get_at_user_id(event)

        new_qq = None
        player = None

        if at_user_id:
            # 路径 1：@ 指定新 QQ 所属用户，参数里给玩家名
            new_qq = str(at_user_id)
            if not parts:
                yield event.plain_result(
                    "用法：换绑QQ @新QQ用户 <玩家名>\n"
                    "请指定要换绑的玩家名（@ 的 QQ 将成为新绑定）。"
                )
                return
            player = await self.db_manager.get_player_by_name(group_id, parts[0])
            if not player:
                yield event.plain_result(f"在本宇宙未寻找到（{parts[0]}）")
                return
        else:
            # 路径 2：<玩家名> <新QQ号>
            if len(parts) < 2:
                yield event.plain_result(
                    "用法：换绑QQ @新QQ用户 <玩家名>\n"
                    "   或：换绑QQ <玩家名> <新QQ号>"
                )
                return
            player = await self.db_manager.get_player_by_name(group_id, parts[0])
            if not player:
                yield event.plain_result(f"在本宇宙未寻找到（{parts[0]}）")
                return
            new_qq = parts[1]
            if not new_qq.isdigit():
                # 非数字会写进 qq_id，直接破坏该玩家后续的 QQ 鉴权
                yield event.plain_result(f"新 QQ 号必须是纯数字，收到: {new_qq}")
                return

        # 执行换绑
        ok, msg, old_qq = await self.db_manager.rebind_player_qq(
            group_id, player.player_id, new_qq
        )
        if not ok:
            yield event.plain_result(msg)
            return

        self.ladder_service.invalidate_leaderboard_cache(group_id)
        if old_qq:
            lines = [f"已换绑：玩家 {player.player_name} 的 QQ {old_qq} → {new_qq}"]
            if await self.db_manager.is_whitelisted(old_qq):
                lines.append(
                    f"注意：全局诸神白名单仍绑在旧 QQ {old_qq}，不会随换绑迁移；"
                    "如需新 QQ 继承权限，请让管理员重新添加。"
                )
            yield event.plain_result("\n".join(lines))
        else:
            yield event.plain_result(
                f"已绑定：玩家 {player.player_name} 首次绑定 QQ {new_qq}"
            )

    async def _set_class_impl(self, event: "AstrMessageEvent"):
        """修改玩家职业。（注册在 main.py）"""
        blocked, gate_msg = await self._gate(event, None)
        if blocked:
            if gate_msg:
                yield event.plain_result(gate_msg)
            return
        group_id = self._get_group_id(event)

        if not await self._check_perm(event):
            yield event.plain_result(PERMISSION_DENIED["god_only"])
            return

        args = self._get_args(event, "设置职业")
        if not args:
            args = self._get_args(event, "setclass") or self._get_args(event, "改职业")

        # @ 目标支持：_get_args 已剥掉 @ 文本，@ 后只剩职业 token
        has_at, at_player, at_error = await resolve_at_target(self, event, group_id)
        if at_error:
            yield event.plain_result(at_error)
            return

        parts = args.split()
        if has_at:
            if len(parts) != 1:
                yield event.plain_result(
                    f"用法：设置职业 @玩家 <职业>\n"
                    f"可选职业: {'/'.join(VALID_CLASSES)}"
                )
                return
            target_name = at_player.player_name
            class_name = parts[0]
            target_player = at_player
        else:
            if len(parts) != 2:
                yield event.plain_result(
                    f"用法：设置职业 <玩家名> <职业>\n"
                    f"可选职业: {'/'.join(VALID_CLASSES)}"
                )
                return
            target_name, class_name = parts
            target_player = await self.db_manager.get_player_by_name(group_id, target_name)
        if not target_player:
            yield event.plain_result(PLAYER_NOT_FOUND.format(name=target_name))
            return

        success, message = await self.ladder_service.set_class(
            group_id, target_player.player_id, target_name, class_name
        )
        yield event.plain_result(message)

    async def _take_oath_impl(self, event: "AstrMessageEvent"):
        """设置信仰。（注册在 main.py）"""
        blocked, gate_msg = await self._gate(event, None)
        if blocked:
            if gate_msg:
                yield event.plain_result(gate_msg)
            return
        group_id = self._get_group_id(event)

        if not await self._check_perm(event):
            yield event.plain_result(PERMISSION_DENIED["god_only"])
            return

        # Cooldown（先检查，参数校验通过后才占用，避免写错格式就烧掉 600 秒冷却）
        cooldown_seconds = constants.LADDER_COOLDOWN_SECONDS
        user_id = str(event.get_sender_id())
        cd_key = f"{user_id}:oath"
        blocked, cd_msg = cooldown_check(
            self.cooldown_manager, cd_key, cooldown_seconds, OATH_COOLDOWN_MSG
        )
        if blocked:
            if cd_msg:
                yield event.plain_result(cd_msg)
            self._stop_event_quietly(event)
            return

        args = self._get_args(event, "立誓")
        if not args:
            args = self._get_args(event, "takeoath") or self._get_args(event, "立约")

        # @ 目标支持：_get_args 已剥掉 @ 文本，@ 后只剩命途 token
        has_at, at_player, at_error = await resolve_at_target(self, event, group_id)
        if at_error:
            yield event.plain_result(at_error)
            return

        parts = args.split()
        if has_at:
            if len(parts) != 1:
                yield event.plain_result(
                    f"用法：立誓 @玩家 <命途>\n"
                    f"可选命途: {'/'.join(VALID_PATHS)}"
                )
                return
            target_name = at_player.player_name
            faith_name = parts[0]
        else:
            if len(parts) != 2:
                yield event.plain_result(
                    f"用法：立誓 <玩家名> <命途>\n"
                    f"可选命途: {'/'.join(VALID_PATHS)}"
                )
                return
            target_name, faith_name = parts
        # 冷却只在实际执行成功后才占用：服务层可能因"玩家不存在/命途非法"而失败，
        # 那种情况下不该让用户白白等 600 秒
        success, message = await self.ladder_service.set_faith(group_id, target_name, faith_name)
        if success:
            self.cooldown_manager.set_cooldown(cd_key)
        yield event.plain_result(message)

    async def _abandon_oath_impl(self, event: "AstrMessageEvent"):
        """标记弃誓者。（注册在 main.py）"""
        blocked, gate_msg = await self._gate(event, None)
        if blocked:
            if gate_msg:
                yield event.plain_result(gate_msg)
            return
        group_id = self._get_group_id(event)
        user_id = str(event.get_sender_id())

        if not await self._check_perm(event):
            yield event.plain_result(PERMISSION_DENIED["god_only"])
            return

        # Cooldown（参数校验通过后才占用；同一窗口只提示一次）
        cooldown_seconds = constants.LADDER_COOLDOWN_SECONDS
        cd_key = f"{user_id}:oath"
        blocked, cd_msg = cooldown_check(
            self.cooldown_manager, cd_key, cooldown_seconds, OATH_COOLDOWN_MSG
        )
        if blocked:
            if cd_msg:
                yield event.plain_result(cd_msg)
            self._stop_event_quietly(event)
            return

        args = self._get_args(event, "弃誓")
        if not args:
            args = self._get_args(event, "abandoath")

        # @ 目标支持：_get_args 已剥掉 @ 文本，@ 后只剩可选的新命途 token
        has_at, at_player, at_error = await resolve_at_target(self, event, group_id)
        if at_error:
            yield event.plain_result(at_error)
            return

        parts = args.split()
        if has_at:
            if len(parts) > 1:
                yield event.plain_result(
                    f"用法：弃誓 @玩家 [新信仰]\n"
                    f"示例：弃誓 @张三\n"
                    f"      弃誓 @张三 文明"
                )
                return
            target_name = at_player.player_name
            new_faith = parts[0] if parts else None
        else:
            if not parts or len(parts) > 2:
                yield event.plain_result(
                    f"用法：弃誓 <玩家名> [新信仰]\n"
                    f"示例：弃誓 张三\n"
                    f"      弃誓 张三 文明"
                )
                return
            target_name = parts[0]
            new_faith = parts[1] if len(parts) > 1 else None
        success, message = await self.ladder_service.abandon_oath(
            group_id, target_name, new_faith, dict(self.config)
        )
        if success:  # 同上：失败不该消耗冷却
            self.cooldown_manager.set_cooldown(cd_key)
        yield event.plain_result(message)
