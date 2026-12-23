"""
统一文案库。
所有用户可见消息集中管理。
"""

# ========== 权限拒绝 ==========
PERMISSION_DENIED = {"god_only": "此等权柄，唯诸神方可执掌。"}

# ========== 玩家不存在 ==========
# 全库「找不到玩家」只用这一种说法，避免同一个意思出现五种写法
PLAYER_NOT_FOUND = "在本宇宙未寻找到（{name}）"

# ========== @ 目标解析 ==========
# 指令里 @ 了群成员，但其 QQ 未绑定玩家、名片也匹配不到任何玩家时统一回这句，
# 避免各指令各写一种说法。
AT_TARGET_UNRESOLVED = "无法识别该 @ 用户对应的玩家，请先绑定 QQ 。"

# ========== 输入错误 ==========
SCORE_NOT_INT = "分数须为整数。"
INVALID_ITEM_FORMAT = "未识别有效道具。格式：道具名*数量"

# ========== 批量操作 ==========
BATCH_ALL_SUCCESS = "结算完成，{count} 人积分已变更。"
BATCH_PARTIAL_SKIP = "结算完成：{success} 人积分已变更，{skip} 人不在本宇宙，已略过。"

# ========== 紧凑格式批量录入（预览 → 确认） ==========
BATCH_COMPACT_PREVIEW_HEADER = (
    "已转换为标准格式（尚未录入，{count} 人，{seconds} 秒内有效）："
)
BATCH_COMPACT_PREVIEW_FOOTER = (
    "确认无误请发送：{cmd} 确认"
    "（再次发送{cmd}会作废本次预览）。"
)
BATCH_CONFIRM_NONE = (
    "没有待确认的批量录入。请先把紧凑格式发给「{cmd}」预览，"
    "核对后再发送「{cmd} 确认」。"
)
BATCH_CONFIRM_EXPIRED = (
    "上次的批量录入预览已过期（{seconds} 秒），未写入任何数据。请重新发送紧凑格式。"
)

# ========== 冷却消息 ==========
# 统一放在这里，避免同一条提示在不同指令里各写一遍、改一处漏一处。
# 每个冷却窗口只在第一次被拦截时回一条，之后同一窗口内静默（见 cooldown.py）。
COOLDOWN_MSG = "排行榜冷却中，请 {seconds} 秒后再试。"
QUERY_COOLDOWN_MSG = "查询冷却中，请 {seconds} 秒后再试。"
INVENTORY_COOLDOWN_MSG = "储物空间查询冷却中，请 {seconds} 秒后再试。"
BATCH_COOLDOWN_MSG = "批量录入冷却中，请 {seconds} 秒后再试。"
OATH_COOLDOWN_MSG = "冷却中，请 {seconds} 秒后再试。"
WISH_COOLDOWN_MSG = "祈愿冷却中，请 {seconds} 秒后再试。"
LOTTERY_COOLDOWN_MSG = "抽奖冷却中，请 {seconds} 秒后再试。"
LOTTERY_RECORD_COOLDOWN_MSG = "抽奖记录冷却中，请 {seconds} 秒后再试。"
LOTTERY_DECOMPOSE_COOLDOWN_MSG = "道具分解冷却中，请 {seconds} 秒后再试。"
GIFT_SEND_COOLDOWN_MSG = "赠送冷却中，请 {seconds} 秒后再试。"
FAITH_REGISTER_COOLDOWN_MSG = "信仰注册冷却中，请 {seconds} 秒后再试。"
HELP_COOLDOWN_MSG = "帮助冷却中，请 {seconds} 秒后再试。"
LOTTERY_LIST_COOLDOWN_MSG = "抽奖列表冷却中，请 {seconds} 秒后再试。"

# ========== 指令名 ==========
# 3.10.1 起不再由 WebUI 配置；装饰器仍用字面量注册，这里供帮助文案与
# 祷词前缀过滤共用，避免两处各写一份、改一处漏一处。
CMD_NAMES = {
    "ladder": "天梯榜",
    "pilgrimage": "觐见榜",
    "query": "查询",
    "add_score": "录入积分",
    "set_class": "设置职业",
    "register_player": "录入玩家",
    "register_faith": "信仰注册",
    "admin": "天梯榜管理",
    "whitelist": "白名单",
    "help": "天梯榜帮助",
    "batch_add_score": "批量录入",
    "abandon_oath": "弃誓",
    "take_oath": "立誓",
    "wish": "祈愿",
    "wish_admin": "祈愿管理",
    "lottery_draw": "道具抽奖",
    "lottery_list": "抽奖列表",
    "lottery_decompose": "道具分解",
    "lottery_reset_rate": "重置抽奖概率",
    "lottery_replace_pool": "抽奖录入",
    "grant_faith_points": "赐予信仰点",
    "deduct_faith_points": "扣除信仰点",
}

# ========== 储物空间彩蛋 ==========
# 3.10.1 起取消「持续窗口」：每次查询独立掷骰，命中即回一条。
INVENTORY_EASTER_EGG_MESSAGES = [
    "【湮灭】路过你的储物空间，将你的道具都湮灭了，嘻～",
    "【欺诈】对你的储物空间施了小把戏，什么都看不到了呢～",
    "【沉默】悄悄路过，你的储物空间陷入了沉默……",
    "你打开储物空间，却发现里面空无一物……一定是【记忆】跟你开了个玩笑～",
]

# ========== 功能开关 ==========
# 配置键 → 给玩家看的名字。键名与 _conf_schema.json 的 feature_* 一一对应。
# 关闭时指令静默跳过（见 commands/gate.py），这张表只用于日志留痕。
FEATURE_LABELS = {
    "feature_gift_enabled": "道具赠送",
    "feature_inventory_enabled": "储物空间",
    "feature_prayer_enabled": "祷词",
    "feature_scoreboard_enabled": "排行榜",
    "feature_qq_admin_enabled": "群管指令",
    "feature_wish_enabled": "祈愿试炼",
    "feature_lottery_enabled": "道具抽奖",
}

# ========== 状态阻断 ==========
STATUS_BLOCKED_MSG = "你正处于「{status}」状态，暂时无法{action}。"

# ========== 诸神的赞美 ==========
# 诸神列表里配了信仰的人，发出命中**自己信仰**的祷词时回这一句。整句就是它，
# 没有后缀、不随机、不可配置——{faith} 填该诸神自己的信仰名（见 commands/prayer.py 的 8.6 段）。
GOD_PRAISE = "赞美【{faith}】"
