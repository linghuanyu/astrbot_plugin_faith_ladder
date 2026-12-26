"""
Tests for batch score entry functionality.
"""

import pytest
import tempfile
from pathlib import Path

from astrbot_plugin_faith_ladder.db_manager import DatabaseManager
from astrbot_plugin_faith_ladder.ladder_service import LadderService


class TestBatchScoreParsing:
    """Tests for parse_batch_scores()."""

    @pytest.fixture
    def service(self):
        return LadderService.__new__(LadderService)

    SAMPLE_TEXT = (
        "【正在评分，并结算奖励……】\n"
        "【玩家：阡陌 表现评分：A+】\n"
        "【获得道具：重点线（b）】\n"
        "【登神之路+16】\n"
        "【觐见之梯+2】\n"
        "【当前登神之路得分：1128】\n"
        "【当前觐见之梯得分：115】\n"
        "【玩家：惜字如金 表现评分：S】\n"
        "【获得道具：噤声骨刃（b）】\n"
        "【登神之路+18】\n"
        "【觐见之梯+2】\n"
        "【玩家：胡斌 评分：A+】\n"
        "【获得道具：无】\n"
        "【登神之路+14】\n"
        "【觐见之梯+2】\n"
        "【试炼通关，即将退出】"
    )

    def test_parse_sample_text(self, service):
        """Test parsing the exact sample text from user request."""
        results, err = service.parse_batch_scores(self.SAMPLE_TEXT)
        assert err is None
        assert len(results) == 3

        assert results[0]["name"] == "阡陌"
        assert results[0]["ladder_delta"] == 16
        assert results[0]["pilgrimage_delta"] == 2

        assert results[1]["name"] == "惜字如金"
        assert results[1]["ladder_delta"] == 18
        assert results[1]["pilgrimage_delta"] == 2

        assert results[2]["name"] == "胡斌"
        assert results[2]["ladder_delta"] == 14
        assert results[2]["pilgrimage_delta"] == 2

    def test_parse_ladder_only(self, service):
        """Test text with only ladder score."""
        text = "【玩家：Alice】【登神之路+20】"
        results, err = service.parse_batch_scores(text)
        assert err is None
        assert results[0]["ladder_delta"] == 20
        assert results[0]["pilgrimage_delta"] == 0

    def test_parse_pilgrimage_only(self, service):
        """Test text with only pilgrimage score."""
        text = "【玩家：Bob】【觐见之梯+3】"
        results, err = service.parse_batch_scores(text)
        assert err is None
        assert results[0]["ladder_delta"] == 0
        assert results[0]["pilgrimage_delta"] == 3

    def test_parse_empty_text(self, service):
        """Test parsing empty text returns error."""
        results, err = service.parse_batch_scores("")
        assert err is not None
        assert results == []

    def test_parse_no_valid_data(self, service):
        """Test parsing text with no valid score data."""
        text = "这是一段无关的文本"
        results, err = service.parse_batch_scores(text)
        assert err is not None

    def test_parse_colon_variants(self, service):
        """Test both full-width and half-width colons."""
        text1 = "【玩家：Alice】【登神之路+5】"
        text2 = "【玩家:Bob】【登神之路+5】"
        r1, _ = service.parse_batch_scores(text1)
        r2, _ = service.parse_batch_scores(text2)
        assert r1[0]["name"] == "Alice"
        assert r2[0]["name"] == "Bob"

    def test_parse_space_after_plus(self, service):
        """Test that spaces after + are handled."""
        text = "【玩家：Alice】【登神之路+ 10】【觐见之梯+ 3】"
        results, err = service.parse_batch_scores(text)
        assert err is None
        assert results[0]["ladder_delta"] == 10
        assert results[0]["pilgrimage_delta"] == 3

    def test_parse_negative_ladder_score(self, service):
        """Test parsing negative ladder score (e.g., 登神之路-3)."""
        text = (
            "【玩家：幾點，表现评分：C】\n"
            "【获得道具：无】\n"
            "【登神之路-3】\n"
            "【觐见之梯+1】\n"
        )
        results, err = service.parse_batch_scores(text)
        assert err is None
        assert len(results) == 1
        assert results[0]["name"] == "幾點"
        assert results[0]["ladder_delta"] == -3
        assert results[0]["pilgrimage_delta"] == 1

    def test_parse_negative_both_scores(self, service):
        """Test parsing both negative scores."""
        text = "【玩家：Test】【登神之路-10】【觐见之梯-5】"
        results, err = service.parse_batch_scores(text)
        assert err is None
        assert results[0]["ladder_delta"] == -10
        assert results[0]["pilgrimage_delta"] == -5

    def test_parse_mixed_positive_negative(self, service):
        """Test mixed positive and negative across players."""
        text = (
            "【玩家：Alice】【登神之路+16】【觐见之梯+2】\n"
            "【玩家：Bob】【登神之路-3】【觐见之梯+1】\n"
        )
        results, err = service.parse_batch_scores(text)
        assert err is None
        assert len(results) == 2
        assert results[0]["ladder_delta"] == 16
        assert results[1]["ladder_delta"] == -3

    def test_parse_bracket_name(self, service):
        """Test player name wrapped in brackets like 【吃鱼】."""
        text = "【玩家：【吃鱼】表现评分：A+】【登神之路+16】【觐见之梯+2】"
        results, err = service.parse_batch_scores(text)
        assert err is None
        assert len(results) == 1
        assert results[0]["name"] == "吃鱼"
        assert results[0]["ladder_delta"] == 16
        assert results[0]["pilgrimage_delta"] == 2

    def test_parse_mixed_bracket_and_plain_names(self, service):
        """Test mix of bracket names and plain names."""
        text = (
            "【玩家：【吃鱼】表现评分：S】【登神之路+18】【觐见之梯+2】\n"
            "【玩家：Alice 表现评分：A】【登神之路+10】【觐见之梯+1】\n"
            "【玩家：幾點，表现评分：C】【登神之路-3】【觐见之梯+1】\n"
        )
        results, err = service.parse_batch_scores(text)
        assert err is None
        assert len(results) == 3
        assert results[0]["name"] == "吃鱼"
        assert results[1]["name"] == "Alice"
        assert results[2]["name"] == "幾點"

    def test_parse_faith_points_only(self, service):
        results, err = service.parse_batch_scores("【玩家：Alice】【信仰点+100】")
        assert err is None
        assert results[0]["faith_delta"] == 100

    def test_parse_faith_points_negative_and_fullwidth(self, service):
        results, err = service.parse_batch_scores("【玩家：Alice】【信仰点－20】")
        assert err is None
        assert results[0]["faith_delta"] == -20

    def test_current_faith_points_tag_is_not_a_delta(self, service):
        results, err = service.parse_batch_scores("【玩家：Alice】【当前信仰点：1128】")
        assert err is not None
        assert results == []


class TestBatchScoreDB:
    """Integration tests for batch_add_scores() with real DB."""

    @pytest.fixture
    async def service(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db = DatabaseManager(Path(tmpdir))
            await db.initialize()
            svc = LadderService(db)
            yield svc
            await db.close()

    @pytest.mark.asyncio
    async def test_batch_add_scores(self, service):
        """Test batch adding scores to existing players."""
        # Create players
        await service.db.upsert_player("g1", "u1", "Alice")
        await service.db.upsert_player("g1", "u2", "Bob")

        parsed = [
            {"name": "Alice", "ladder_delta": 16, "pilgrimage_delta": 2},
            {"name": "Bob", "ladder_delta": 18, "pilgrimage_delta": 2},
        ]
        success_count, details, skipped = await service.batch_add_scores("g1", parsed, "op1")

        assert success_count == 2
        assert skipped == []

        # Verify scores updated
        alice = await service.db.get_player_by_name("g1", "Alice")
        assert alice.ladder_score == 1016  # 1000 + 16
        assert alice.pilgrimage_score == 102  # 100 + 2

    @pytest.mark.asyncio
    async def test_batch_add_skips_missing(self, service):
        """Test that batch add skips non-existent players."""
        await service.db.upsert_player("g1", "u1", "Alice")

        parsed = [
            {"name": "Alice", "ladder_delta": 10, "pilgrimage_delta": 5},
            {"name": "Missing", "ladder_delta": 20, "pilgrimage_delta": 3},
        ]
        success_count, details, skipped = await service.batch_add_scores("g1", parsed, "op1")

        assert success_count == 1
        assert "Missing" in skipped

    @pytest.mark.asyncio
    async def test_batch_add_empty_list(self, service):
        """Test batch add with empty list."""
        success_count, details, skipped = await service.batch_add_scores("g1", [], "op1")
        assert success_count == 0
        assert skipped == []

    @pytest.mark.asyncio
    async def test_batch_add_faith_points_only(self, service):
        await service.db.upsert_player("g1", "u1", "Alice")
        parsed = [
            {"name": "Alice", "ladder_delta": 0, "pilgrimage_delta": 0, "faith_delta": 100},
        ]
        success_count, details, skipped = await service.batch_add_scores("g1", parsed, "op1")
        assert success_count == 1
        assert skipped == []
        alice = await service.db.get_player_by_name("g1", "Alice")
        assert alice.faith_points == 100
        assert alice.ladder_score == 1000, "纯信仰条目不应写 0/0 积分"
        assert any("信仰点+100" in line for line in details)

    @pytest.mark.asyncio
    async def test_batch_add_faith_insufficient_keeps_other_data(self, service):
        await service.db.upsert_player("g1", "u1", "Alice")
        parsed = [
            {"name": "Alice", "ladder_delta": 10, "pilgrimage_delta": 0, "faith_delta": -50},
        ]
        success_count, details, skipped = await service.batch_add_scores("g1", parsed, "op1")
        assert success_count == 1
        alice = await service.db.get_player_by_name("g1", "Alice")
        assert alice.ladder_score == 1010
        assert alice.faith_points == 0
        assert any("信仰点不足" in line for line in details)


class TestCompactBatchParsing:
    """紧凑格式：逐行「玩家名 [道具...] 天梯分 觐见分 [信仰点N]」。"""

    SAMPLE_TEXT = (
        "玩家1 道具1 16 2 信仰点100 \n"
        "玩家2 道具2 18 2\n"
        "玩家3  14 2 信仰点-20"
    )
    GROUP = "g1"

    @pytest.fixture
    async def service(self, db_manager):
        return LadderService(db_manager)

    async def _parse(self, service, text, group_id=GROUP):
        converted, conv_err = await service.convert_compact_batch_text(group_id, text)
        assert conv_err is None, conv_err
        assert converted is not None
        results, err = service.parse_batch_scores(converted)
        assert err is None, err
        return results, converted

    async def test_user_sample_converts_and_parses(self, service):
        await service.db.upsert_player(self.GROUP, "u1", "玩家1")
        results, converted = await self._parse(service, self.SAMPLE_TEXT)
        assert len(results) == 3
        assert [r["name"] for r in results] == ["玩家1", "玩家2", "玩家3"]
        assert results[0]["ladder_delta"] == 16
        assert results[0]["pilgrimage_delta"] == 2
        assert results[0]["faith_delta"] == 100
        assert results[0]["items"] == ["道具1"]
        assert results[1]["items"] == ["道具2"]
        assert results[1]["faith_delta"] == 0
        assert results[2]["items"] == []
        assert results[2]["faith_delta"] == -20
        blocks = converted.rstrip("\n").split("\n\n")
        assert len(blocks) == 3
        assert blocks[0] == (
            "【玩家：玩家1】\n"
            "【获得道具：道具1】\n"
            "【信仰点+100】\n"
            "【登神之路+16】\n"
            "【觐见之梯+2】\n"
            "【当前登神之路得分：1016】\n"
            "【当前觐见之梯得分：102】"
        )
        assert blocks[1] == (
            "【玩家：玩家2】\n"
            "【获得道具：道具2】\n"
            "【登神之路+18】\n"
            "【觐见之梯+2】\n"
            "【未找到此玩家】"
        )
        assert blocks[2] == (
            "【玩家：玩家3】\n"
            "【信仰点-20】\n"
            "【登神之路+14】\n"
            "【觐见之梯+2】\n"
            "【未找到此玩家】"
        )
        # 每名玩家块后空一行（含最后一块）
        assert converted.endswith("\n\n")

    async def test_single_line_conversion_output(self, service):
        await service.db.upsert_player(self.GROUP, "u1", "玩家1")
        converted, err = await service.convert_compact_batch_text(
            self.GROUP, "玩家1 道具1 16 2 信仰点100"
        )
        assert err is None
        assert converted == (
            "【玩家：玩家1】\n"
            "【获得道具：道具1】\n"
            "【信仰点+100】\n"
            "【登神之路+16】\n"
            "【觐见之梯+2】\n"
            "【当前登神之路得分：1016】\n"
            "【当前觐见之梯得分：102】\n\n"
        )

    async def test_negative_delta_current_score(self, service):
        await service.db.upsert_player(self.GROUP, "u1", "玩家1")
        converted, err = await service.convert_compact_batch_text(
            self.GROUP, "玩家1 铁剑 -16 -2"
        )
        assert err is None
        assert "【登神之路-16】" in converted
        assert "【觐见之梯-2】" in converted
        assert "【当前登神之路得分：984】" in converted
        assert "【当前觐见之梯得分：98】" in converted

    async def test_zero_delta_shows_current_score(self, service):
        await service.db.upsert_player(self.GROUP, "u1", "玩家1")
        converted, err = await service.convert_compact_batch_text(
            self.GROUP, "玩家1  0 0"
        )
        assert err is None
        assert "【当前登神之路得分：1000】" in converted
        assert "【当前觐见之梯得分：100】" in converted

    async def test_missing_player_marker(self, service):
        converted, err = await service.convert_compact_batch_text(
            self.GROUP, "无名 铁剑 16 2"
        )
        assert err is None
        assert "【未找到此玩家】" in converted
        assert "【当前登神之路得分：" not in converted
        assert "【当前觐见之梯得分：" not in converted

    async def test_duplicate_player_accumulates_running_score(self, service):
        await service.db.upsert_player(self.GROUP, "u1", "玩家1")
        converted, err = await service.convert_compact_batch_text(
            self.GROUP, "玩家1 铁剑 16 2\n玩家1 生命药水 -6 5"
        )
        assert err is None
        assert "【当前登神之路得分：1016】" in converted
        assert "【当前觐见之梯得分：102】" in converted
        assert "【当前登神之路得分：1010】" in converted
        assert "【当前觐见之梯得分：107】" in converted

    async def test_converted_text_reparses_to_same_deltas(self, service):
        await service.db.upsert_player(self.GROUP, "u1", "玩家1")
        results, _ = await self._parse(
            service, "玩家1 铁剑 16 2 信仰点100\n玩家1 铁剑 -6 -5 信仰点-20"
        )
        assert results[0]["ladder_delta"] == 16
        assert results[0]["pilgrimage_delta"] == 2
        assert results[0]["faith_delta"] == 100
        assert results[1]["ladder_delta"] == -6
        assert results[1]["pilgrimage_delta"] == -5
        assert results[1]["faith_delta"] == -20

    async def test_validation_error_does_not_query_db(self, service):
        called = []

        async def boom(*args, **kwargs):
            called.append(args)
            raise AssertionError("校验失败不应查库")

        service.db.get_players_by_names = boom
        converted, err = await service.convert_compact_batch_text(
            self.GROUP, "甲 铁剑 16 2\n乙 铁剑 16 abc"
        )
        assert converted is None
        assert "第 2 行" in err
        assert called == []

    @pytest.mark.parametrize("faith_token,expected", [
        ("信仰点100", 100),
        ("信仰点+100", 100),
        ("信仰点-20", -20),
        ("信仰点 100", 100),
        ("信仰点 -20", -20),
        ("信仰点１００", 100),
        ("信仰点＋１００", 100),
        ("信仰点－20", -20),
        ("信仰点:100", 100),
    ])
    async def test_faith_token_variants(self, service, faith_token, expected):
        results, _ = await self._parse(service, f"甲 铁剑 16 2 {faith_token}")
        assert results[0]["faith_delta"] == expected
        assert results[0]["ladder_delta"] == 16

    async def test_faith_zero_produces_no_tag(self, service):
        await service.db.upsert_player(self.GROUP, "u1", "甲")
        converted, err = await service.convert_compact_batch_text(
            self.GROUP, "甲 道具1 16 2 信仰点0"
        )
        assert err is None
        assert "【信仰点" not in converted
        assert converted == (
            "【玩家：甲】\n"
            "【获得道具：道具1】\n"
            "【登神之路+16】\n"
            "【觐见之梯+2】\n"
            "【当前登神之路得分：1016】\n"
            "【当前觐见之梯得分：102】\n\n"
        )

    async def test_faith_token_can_be_in_the_middle(self, service):
        results, converted = await self._parse(service, "甲 信仰点100 道具1 16 2")
        assert results[0]["faith_delta"] == 100
        assert results[0]["items"] == ["道具1"]
        assert "【信仰点+100】" in converted

    async def test_faith_only_line(self, service):
        results, converted = await self._parse(service, "甲  0 0 信仰点100")
        assert results[0]["ladder_delta"] == 0
        assert results[0]["pilgrimage_delta"] == 0
        assert results[0]["faith_delta"] == 100
        assert results[0]["items"] == []
        assert "【信仰点+100】" in converted

    async def test_omitted_item_with_faith(self, service):
        results, _ = await self._parse(service, "甲  14 2 信仰点-20")
        assert results[0]["items"] == []
        assert results[0]["ladder_delta"] == 14
        assert results[0]["pilgrimage_delta"] == 2
        assert results[0]["faith_delta"] == -20

    async def test_item_grade_and_quantity(self, service):
        results, _ = await self._parse(service, "甲 共生噬刃（C级）*3 16 2")
        assert results[0]["items"] == ["共生噬刃（C级）"] * 3

    async def test_item_quantity_before_grade(self, service):
        results, _ = await self._parse(service, "甲 测试*10（b） 16 2")
        assert results[0]["items"] == ["测试（b）"] * 10

    async def test_space_separated_multiple_items(self, service):
        results, _ = await self._parse(service, "甲 铁剑 生命药水 16 2")
        assert results[0]["items"] == ["铁剑", "生命药水"]

    async def test_no_item_marker_wu(self, service):
        results, _ = await self._parse(service, "甲 无 16 2")
        assert results[0]["items"] == []

    async def test_negative_and_fullwidth_scores(self, service):
        results, _ = await self._parse(service, "甲 铁剑 -3 ＋2\n乙 铁剑 －16 ２")
        assert results[0]["ladder_delta"] == -3
        assert results[0]["pilgrimage_delta"] == 2
        assert results[1]["ladder_delta"] == -16
        assert results[1]["pilgrimage_delta"] == 2

    async def test_bracket_name_is_unwrapped(self, service):
        results, converted = await self._parse(service, "【吃鱼】 铁剑 16 2")
        assert results[0]["name"] == "吃鱼"
        assert converted.startswith("【玩家：吃鱼】")

    async def test_blank_lines_are_ignored(self, service):
        results, _ = await self._parse(service, "\n甲 铁剑 16 2\n\n乙 铁剑 18 2\n")
        assert [r["name"] for r in results] == ["甲", "乙"]

    async def test_empty_text_returns_none(self, service):
        assert await service.convert_compact_batch_text(self.GROUP, "") == (None, None)
        assert await service.convert_compact_batch_text(self.GROUP, "\n\n") == (None, None)

    async def test_all_noop_lines_yield_parse_error(self, service):
        converted, err = await service.convert_compact_batch_text(self.GROUP, "甲  0 0")
        assert err is None
        results, parse_err = service.parse_batch_scores(converted)
        assert results == []
        assert parse_err is not None

    async def test_too_few_fields_reports_line_number(self, service):
        converted, err = await service.convert_compact_batch_text(self.GROUP, "张三 铁剑")
        assert converted is None
        assert "第 1 行" in err
        assert "至少需要" in err

    async def test_non_integer_score_reports_line_number(self, service):
        converted, err = await service.convert_compact_batch_text(
            self.GROUP, "甲 铁剑 16 2\n乙 铁剑 16 abc\n"
        )
        assert converted is None
        assert "第 2 行" in err
        assert "必须是整数" in err

    async def test_physical_line_numbers_include_blank_lines(self, service):
        converted, err = await service.convert_compact_batch_text(
            self.GROUP, "甲 铁剑 16 2\n\n乙 铁剑 16\n"
        )
        assert converted is None
        assert "第 3 行" in err

    async def test_numeric_item_token_is_rejected(self, service):
        converted, err = await service.convert_compact_batch_text(
            self.GROUP, "甲 铁剑 2 16 2"
        )
        assert converted is None
        assert "第 1 行" in err
        assert "纯数字" in err
        assert "铁剑*2" in err
        assert "信仰点100" in err

    async def test_bare_fifth_number_is_rejected_with_faith_hint(self, service):
        converted, err = await service.convert_compact_batch_text(
            self.GROUP, "甲 道具1 16 2 100"
        )
        assert converted is None
        assert "第 1 行" in err
        assert "信仰点100" in err

    @pytest.mark.parametrize("line,fragment", [
        ("甲 铁剑 16 2 信仰点100 信仰点-20", "只能写一个"),
        ("甲 铁剑 16 2 信仰点+abc", "信仰点写法不对"),
        ("甲 铁剑 16 2 信仰点+12.5", "信仰点写法不对"),
        ("甲 铁剑 16 2 信仰点", "信仰点写法不对"),
        ("甲 铁剑 16 2 信仰点 abc", "信仰点写法不对"),
    ])
    async def test_malformed_faith_tokens(self, service, line, fragment):
        converted, err = await service.convert_compact_batch_text(self.GROUP, line)
        assert converted is None
        assert "第 1 行" in err
        assert fragment in err

    async def test_block_delimiters_in_name_and_item_are_rejected(self, service):
        for line in (
            "张三】【玩家：李四 16 2",
            "张三 铁剑】【玩家：李四 16 2",
            "张三 玩家：李四 16 2",
            "张,三 铁剑 16 2",
        ):
            converted, err = await service.convert_compact_batch_text(self.GROUP, line)
            assert converted is None, line
            assert "第 1 行" in err, line


class TestCompactBatchDB:
    """紧凑格式转换后的结果走真实 DB 落库。"""

    @pytest.fixture
    async def service(self, db_manager):
        return LadderService(db_manager)

    @pytest.mark.asyncio
    async def test_compact_batch_add_scores_and_faith(self, service):
        await service.db.upsert_player("g1", "u1", "玩家1")
        await service.db.upsert_player("g1", "u2", "玩家2")
        await service.db.upsert_player("g1", "u3", "玩家3")
        p3 = await service.db.get_player_by_name("g1", "玩家3")
        status, _ = await service.db.update_faith_points(
            "g1", p3.player_id, 50, "op1", "seed"
        )
        assert status == "ok"

        converted, conv_err = await service.convert_compact_batch_text(
            "g1",
            "玩家1 道具1 16 2 信仰点100\n"
            "玩家2 道具2 18 2\n"
            "玩家3  14 2 信仰点-20"
        )
        assert conv_err is None
        parsed, parse_err = service.parse_batch_scores(converted)
        assert parse_err is None

        success_count, details, skipped = await service.batch_add_scores("g1", parsed, "op1")
        assert success_count == 3
        assert skipped == []

        p1 = await service.db.get_player_by_name("g1", "玩家1")
        p2 = await service.db.get_player_by_name("g1", "玩家2")
        p3 = await service.db.get_player_by_name("g1", "玩家3")
        assert p1.ladder_score == 1016 and p1.pilgrimage_score == 102
        assert p2.ladder_score == 1018 and p2.pilgrimage_score == 102
        assert p3.ladder_score == 1014 and p3.pilgrimage_score == 102
        assert p1.faith_points == 100
        assert p2.faith_points == 0
        assert p3.faith_points == 30

        assert [i["item_name"] for i in await service.db.get_player_items("g1", "u1")] == ["道具1"]
        assert [i["item_name"] for i in await service.db.get_player_items("g1", "u2")] == ["道具2"]
        assert await service.db.get_player_items("g1", "u3") == []
        assert any("信仰点+100" in line for line in details)
        assert any("信仰点-20" in line for line in details)

    @pytest.mark.asyncio
    async def test_compact_negative_faith_insufficient(self, service):
        await service.db.upsert_player("g1", "u1", "Alice")
        converted, err = await service.convert_compact_batch_text(
            "g1", "Alice 铁剑 10 0 信仰点-50"
        )
        assert err is None
        parsed, parse_err = service.parse_batch_scores(converted)
        assert parse_err is None
        success_count, details, skipped = await service.batch_add_scores("g1", parsed, "op1")
        assert success_count == 1 and skipped == []
        alice = await service.db.get_player_by_name("g1", "Alice")
        assert alice.ladder_score == 1010
        assert alice.faith_points == 0
        assert any("信仰点不足" in line for line in details)

    @pytest.mark.asyncio
    async def test_compact_missing_player_is_skipped(self, service):
        await service.db.upsert_player("g1", "u1", "Alice")
        converted, err = await service.convert_compact_batch_text(
            "g1", "Alice 铁剑 10 5\nMissing 铁剑 20 3"
        )
        assert err is None
        parsed, parse_err = service.parse_batch_scores(converted)
        assert parse_err is None
        success_count, details, skipped = await service.batch_add_scores("g1", parsed, "op1")
        assert success_count == 1
        assert skipped == ["Missing"]
