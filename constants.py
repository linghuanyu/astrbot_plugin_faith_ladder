"""
固定数值常量。

3.10.1 起，除 `_conf_schema.json` 里保留的少数运维项外，所有调参项都收敛到这里。
改这些值需要改代码并重新发布；WebUI 不再暴露。

约定：
- 这里的值必须与 3.9.10 的 schema 默认值一致（迁移时逐项核对过）；
- 调用方直接引用模块属性（`constants.X`），不要 `from constants import X`，
  否则测试 monkeypatch 不到。
"""

# ========== 排行榜 ==========

LEADERBOARD_DISPLAY_LIMIT = 10
LEADERBOARD_MIN_LADDER_SCORE = 1100
LEADERBOARD_CACHE_TTL = 120

# ========== 冷却 ==========

LADDER_COOLDOWN_SECONDS = 600   # 天梯榜/觐见榜/批量录入/立誓/弃誓

# 紧凑格式「批量录入」两段式的待确认有效期（秒）：预览不写库，确认后才结算。
BATCH_CONFIRM_TIMEOUT_SECONDS = 300

# 玩家指令冷却分两档：
# - 600 档（查询/储物/信仰注册/帮助/抽奖记录）由 player_cooldown_seconds 配置控制，
#   代码强制最低 600；
# - 120 档（赠送/祈愿/抽奖单十连/分解）是固定常量，不占 WebUI 配置项。
PLAYER_COOLDOWN_MIN_SECONDS = 600
INTERACTION_COOLDOWN_SECONDS = 120

# ========== 录入与玩家 ==========

INIT_LADDER_SCORE = 1000
INIT_PILGRIMAGE_SCORE = 100
PLAYER_NAME_MAX_LENGTH = 20

# ========== 祈愿试炼 ==========

WISH_DEFAULT_CAPACITY = 6
WISH_MAX_CAPACITY = 12
WISH_NAME_MAX_LENGTH = 16
WISH_STATUS_DAYS = 3
WISH_STATUS_KEEP = 3
WISH_LIST_LIMIT = 2
WISH_BROADCAST_THROTTLE_SECONDS = 60
WISH_REMINDER_MINUTES = 15
WISH_DISBAND_MINUTES = 45
WISH_HISTORY_RETENTION_DAYS = 7

# ========== 运维 ==========

BACKUP_RETENTION_DAYS = 7
SCORE_HISTORY_RETENTION_DAYS = 90

# ========== 祷词分值 ==========

PRAYER_SCORE_MIN = -2
PRAYER_SCORE_MAX = 2
PRAYER_BLASPHEMY_SCORE_MIN = -2
PRAYER_BLASPHEMY_SCORE_MAX = 0

# 大成功文案总开关：只控制「随机值落在区间上限」时用哪套文案，
# 不影响随机分值、实际计分、每日记录与连续天数。False 时回落普通成功文案池；
# 改回 True 即恢复。（2026-12-13 暂时停用）
PRAYER_CRIT_COPY_ENABLED = False

# ========== 道具抽奖 ==========

LOTTERY_SINGLE_COST = 160
LOTTERY_TEN_COST = 1500
LOTTERY_TEN_COUNT = 10

# 单次掷骰概率；余下 0.04 为空奖。保底会把实际 A 占比抬高，见 README。
LOTTERY_A_RATE = 0.01
LOTTERY_B_RATE = 0.25
LOTTERY_C_RATE = 0.70
LOTTERY_EMPTY_RATE = round(
    1 - LOTTERY_A_RATE - LOTTERY_B_RATE - LOTTERY_C_RATE, 10
)
LOTTERY_PITY_LIMIT = 10

# 每个后台信仰的奖池构成；抽奖结果会带出信仰，方便玩家找对应神明
LOTTERY_POOL_PER_FAITH = {"C": 2, "B": 2, "A": 1}

# 全群累计抽奖消耗：每满 10000 点，A 基础概率 +1 个百分点、C -1 个百分点。
# B 25% 与空奖 4% 不变；4 档 / 40000 点封顶，派生 A 最高 5%、C 最低 66%。
LOTTERY_INVEST_UNIT = 10_000
LOTTERY_INVEST_RATE_STEP = 0.01
LOTTERY_INVEST_MAX_STEPS = 4
LOTTERY_A_RATE_MAX = (
    LOTTERY_A_RATE + LOTTERY_INVEST_MAX_STEPS * LOTTERY_INVEST_RATE_STEP
)
LOTTERY_C_RATE_MIN = (
    LOTTERY_C_RATE - LOTTERY_INVEST_MAX_STEPS * LOTTERY_INVEST_RATE_STEP
)

# 分解价；高等级暂按 200 统一，后续可在此分别定价。
DECOMPOSE_VALUES = {
    "C": 50,
    "B": 90,
    "A": 200,
    "S": 200,
    "SS": 200,
    "SSS": 200,
}

# 单次诸神发/扣上限；余额上限；内部分解/折算只受余额上限约束。
FAITH_POINTS_MAX_ADMIN_DELTA = 1_000_000
FAITH_POINTS_MAX_BALANCE = 1_000_000_000

LOTTERY_MAX_DECOMPOSE_QUANTITY = 9999
LOTTERY_MAX_DECOMPOSE_ITEMS = 50
LOTTERY_POOL_ITEM_NAME_MAX_LENGTH = 30
LOTTERY_REQUEST_ID_MAX_LENGTH = 128
LOTTERY_LIST_COOLDOWN_SECONDS = 3600
LOTTERY_ECONOMY_RECORD_KEEP = 50
LOTTERY_REPLAY_MINUTES = 1440
# 「抽奖录入」改写奖池前的备份保留份数（backups/lottery_pool_backup_*.json）
LOTTERY_POOL_BACKUP_KEEP = 5

# ========== 赠送道具 ==========

GIFT_TIMEOUT_SECONDS = 240

# 每件手续费（信仰点）；按实际扣下的等级 × 数量计。
# 无等级或非标准等级不可赠送；成功后手续费不退。
GIFT_POINT_COSTS = {
    "C": 10,
    "B": 20,
    "A": 30,
    "S": 40,
    "SS": 50,
    "SSS": 60,
}
