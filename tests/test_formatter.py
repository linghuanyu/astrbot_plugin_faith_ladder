"""
Tests for the message formatter.
"""

import pytest
from astrbot_plugin_faith_ladder.models import Player
from astrbot_plugin_faith_ladder.message_formatter import (
    format_leaderboard,
    format_pilgrimage_leaderboard,
    format_player_card,
    format_help,
    format_score_result,
)
from astrbot_plugin_faith_ladder.text_utils import chunk_texts


class TestFormatLeaderboard:
    """Tests for leaderboard formatting."""

    def test_empty_leaderboard(self):
        """Test formatting empty leaderboard."""
        result = format_leaderboard([], 10)
        assert result == "暂无排名数据。"

    def test_single_player(self):
        """Test formatting single player."""
        player = Player(
            player_id="u1", group_id="g1", player_name="Alice",
            class_="法师", faith="存在",
            ladder_score=100, pilgrimage_score=50
        )
        result = format_leaderboard([player], 10)
        assert "1. Alice" in result
        assert "[法师]" in result
        assert "<存在>" in result
        assert "登神之路: 100" in result
        assert "觐见之梯: 50" in result

    def test_multiple_players_sorted(self):
        """Test formatting multiple players (should display in given order)."""
        # Players should be pre-sorted by caller (DB returns sorted)
        players = [
            Player(player_id="u2", group_id="g1", player_name="Bob", ladder_score=200, pilgrimage_score=20),
            Player(player_id="u1", group_id="g1", player_name="Alice", ladder_score=100, pilgrimage_score=10),
        ]
        result = format_leaderboard(players, 10)
        assert "1. Bob" in result
        assert "2. Alice" in result

    def test_leaderboard_limit(self):
        """Test that limit is respected in display."""
        players = [
            Player(player_id=f"u{i}", group_id="g1", player_name=f"P{i}", ladder_score=i*10)
            for i in range(10)
        ]
        result = format_leaderboard(players, 3)
        assert "前 3 名" in result
        # Should only show 3 numbered entries
        assert "4." not in result

    def test_unset_class_and_faith(self):
        """Test display with unset class/faith."""
        player = Player(player_id="u1", group_id="g1", player_name="Alice")
        result = format_leaderboard([player], 10)
        assert "[未设定]" in result
        assert "<未设定>" in result


class TestPilgrimageChosenMark:
    """觐见之梯榜首的「神选？」标记（原文用词，带问号是原著那句本身就是疑问句）。"""

    def test_top_player_is_marked(self):
        players = [
            Player(player_id="u1", group_id="g1", player_name="Alice", pilgrimage_score=200),
            Player(player_id="u2", group_id="g1", player_name="Bob", pilgrimage_score=100),
        ]
        result = format_pilgrimage_leaderboard(players, 10)
        assert "1. 神选？ Alice" in result
        # 只有榜首带这个标记
        assert "2. Bob" in result
        assert "神选？ Bob" not in result

    def test_ladder_leaderboard_is_not_marked(self):
        """标记只属于觐见之梯，登神之路榜首不加。"""
        players = [Player(player_id="u1", group_id="g1", player_name="Alice", ladder_score=200)]
        assert "神选？" not in format_leaderboard(players, 10)

    def test_empty_leaderboard_unaffected(self):
        assert format_pilgrimage_leaderboard([], 10) == "暂无排名数据。"


class TestFormatPlayerCard:
    """Tests for player card formatting."""

    def test_default_card(self):
        """Test card with default values (initial scores = not ranked)."""
        player = Player(player_id="u1", group_id="g1", player_name="TestPlayer")
        result = format_player_card(player)
        assert "姓名: TestPlayer" in result
        assert "职业: 未设定" in result
        assert "称号：（无）" in result.splitlines()
        assert "信仰：未设定" in result
        assert "登神之路: 0" in result
        assert "觐见之梯:  0" in result
        assert "信仰点: 0" in result
        assert "未上榜" in result

    def test_full_card(self):
        """Test card with all values set."""
        player = Player(
            player_id="u1", group_id="g1", player_name="TestPlayer",
            class_="战士", faith="虚无",
            ladder_score=500, pilgrimage_score=200
        )
        result = format_player_card(player, ladder_rank=3, pilgrimage_rank=1)
        assert "职业: 战士" in result
        assert "信仰：虚无" in result
        assert "登神之路: 500（第3名）" in result
        assert "觐见之梯:  200（第1名）" in result

    def test_initial_scores_not_ranked(self):
        """Test that initial scores (configurable) show as not ranked."""
        player = Player(
            player_id="u1", group_id="g1", player_name="TestPlayer",
            ladder_score=1000, pilgrimage_score=100
        )
        result = format_player_card(player, ladder_rank=5, pilgrimage_rank=3)
        assert "未上榜" in result

    def test_custom_initial_scores(self):
        """Test with custom initial score thresholds."""
        player = Player(
            player_id="u1", group_id="g1", player_name="TestPlayer",
            ladder_score=500, pilgrimage_score=50
        )
        result = format_player_card(
            player, ladder_rank=5, pilgrimage_rank=3,
            init_ladder=500, init_pilgrimage=50
        )
        assert "未上榜" in result


class TestFormatHelp:
    """Tests for help message formatting."""

    def test_help_with_default_commands(self):
        """Test help with default command names."""
        config = {
            "cmd_ladder": "天梯榜",
            "cmd_query": "查询",
            "cmd_add_score": "录入积分",
            "cmd_set_class": "设置职业",
            "cmd_admin": "天梯榜管理",
            "cmd_whitelist": "白名单",
            "cmd_help": "天梯榜帮助",
        }
        result = format_help(config)
        assert "天梯榜" in result
        assert "查询" in result
        assert "设置职业" in result
        assert "战士" in result
        assert "牧师" in result

    def test_help_uses_command_constants(self):
        """3.10.1 起指令名是代码常量，不再接受配置覆盖。"""
        from astrbot_plugin_faith_ladder.messages import CMD_NAMES

        result = format_help({})
        for key in (
            "ladder", "query", "set_class", "add_score", "admin", "whitelist", "help",
            "lottery_draw", "lottery_list", "lottery_decompose",
            "lottery_reset_rate", "lottery_replace_pool",
            "grant_faith_points", "deduct_faith_points",
        ):
            assert CMD_NAMES[key] in result

    def test_help_shows_all_classes(self):
        """Test that help lists all valid classes."""
        config = {}
        result = format_help(config)
        assert "战士" in result
        assert "牧师" in result
        assert "猎人" in result
        assert "法师" in result
        assert "歌者" in result

    def test_help_shows_all_faiths(self):
        """Test that help lists all valid faiths."""
        config = {}
        result = format_help(config)
        assert "虚无" in result
        assert "存在" in result
        assert "文明" in result
        assert "沉沦" in result
        assert "混沌" in result


class TestFormatScoreResult:
    """Tests for score result formatting."""

    def test_positive_scores(self):
        """Test formatting with positive score changes."""
        result = format_score_result("Alice", 100, 50, 200, 100)
        assert "Alice" in result
        assert "+100" in result
        assert "+50" in result
        assert "200" in result
        assert "100" in result

    def test_negative_scores(self):
        """Test formatting with negative score changes."""
        result = format_score_result("Bob", -30, -20, 70, 80)
        assert "-30" in result
        assert "-20" in result
        assert "70" in result
        assert "80" in result


class TestFormatHelpOathCommands:
    """帮助里的立誓/弃誓指令名固定为代码常量。"""

    def test_defaults_when_config_missing(self):
        text = format_help({})
        assert "立誓 <玩家名> <命途>" in text
        assert "弃誓 <玩家名>" in text

    def test_register_requires_at_and_supports_at_targets(self):
        text = format_help({})
        assert "录入玩家 @用户" in text
        assert "手动指定全部参数" not in text
        assert "设置职业 <玩家名> <职业>" in text


class TestFormatHelpInitScores:
    """帮助里的"初始之位"固定为代码常量。"""

    def test_defaults_when_config_missing(self):
        text = format_help({})
        assert "登神之路 1000" in text
        assert "觐见之梯 100" in text


class TestFormatHelpPlayerView:
    """玩家视角只显示玩家指令；诸神/超管指令与权限标签全部隐藏。"""

    def test_player_view_keeps_player_commands(self):
        text = format_help({}, is_god=False)
        for expected in (
            "[玩家]", "信仰注册", "[窥探棋局]", "查询储物空间",
            "[储物空间]", "[道具抽奖]", "道具分解", "[赠送道具]",
            "赠送道具", "接受道具", "拒绝道具", "[祈愿试炼]",
            "祈愿组队", "天梯榜帮助",
        ):
            assert expected in text, f"玩家帮助缺少 {expected}"
        assert "职业: " in text and "命途: " in text

    def test_player_view_hides_god_and_admin_sections(self):
        text = format_help({}, is_god=False)
        for hidden in (
            "[排行榜]", "[积分管理]", "[身份绑定]", "[状态]", "[群管]", "[管理]",
        ):
            assert hidden not in text, f"玩家帮助不该出现 {hidden}"
        for label in ("(诸神权限)", "(管理员权限)", "(诸神)"):
            assert label not in text

    def test_player_view_hides_god_command_names(self):
        text = format_help({}, is_god=False)
        for hidden in (
            "\n天梯榜 -", "觐见榜", "录入积分", "批量录入", "录入玩家",
            "设置职业", "立誓 <", "弃誓 <", "白名单", "同步白名单",
            "赐予道具", "收回道具", "清除储物空间", "绑定QQ @",
            "添加状态", "移除状态", "清除状态", "重命名状态",
            "祈愿管理", "禁言", "赐予信仰点", "扣除信仰点",
            "抽奖列表", "重置抽奖概率", "抽奖录入", "未绑定",
        ):
            assert hidden not in text, f"玩家帮助不该出现 {hidden}"

    def test_two_cooldown_tiers_are_displayed(self):
        text = format_help({}, is_god=False)
        assert "冷却 600s" in text, "查询/信仰注册/帮助应显示 600 档"
        assert "冷却 120s" in text, "赠送/祈愿/抽奖/分解应显示 120 档"

    def test_record_is_god_only(self):
        """记录是诸神指令：玩家帮助不出现，诸神帮助带目标参数与冷却。"""
        player_text = format_help({}, is_god=False)
        assert "道具抽奖 记录" not in player_text
        god_text = format_help({}, is_god=True)
        assert "道具抽奖 记录 <玩家名|@用户>" in god_text

    def test_god_view_is_still_full(self):
        text = format_help({}, is_god=True)
        assert "[排行榜]" in text and "[管理]" in text
        assert "(诸神权限)" in text and "(管理员权限)" in text
        assert "\n天梯榜 -" in text


class TestChunkTexts:
    """合并播报时的分块：按条合并、不拆单条、空白条目丢弃。"""

    def test_merges_under_limit(self):
        assert chunk_texts(["a", "b", "c"]) == ["a\nb\nc"]

    def test_skips_blank_entries(self):
        assert chunk_texts(["a", "", None, "b"]) == ["a\nb"]

    def test_splits_when_over_limit(self):
        chunks = chunk_texts(["aaaa", "bbbb", "cccc"], limit=9)
        assert chunks == ["aaaa\nbbbb", "cccc"]
        assert all(len(c) <= 9 for c in chunks)

    def test_long_single_text_stays_whole(self):
        """单条本身超限时不从中间截断（截断会破坏文案）。"""
        chunks = chunk_texts(["x" * 30, "y"], limit=10)
        assert chunks == ["x" * 30, "y"]

    def test_custom_separator(self):
        assert chunk_texts(["甲", "乙"], limit=100, sep="\n\n") == ["甲\n\n乙"]

    def test_empty_input(self):
        assert chunk_texts([]) == []
