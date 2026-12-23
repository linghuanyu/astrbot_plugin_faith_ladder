"""
群名片解析（纯函数，不依赖 AstrBot 与数据库，可直接单测）。

从群名片文本中提取具体信仰、命途、职业与玩家名。

这段逻辑原先住在 main.py 的插件类里，只能通过整插件实例调用，测试根本碰不到；
而它恰好是最容易出错的类型——三种信仰来源的优先级、具体职业名的前缀匹配、
非关键词与玩家名的划分。抽成纯函数后可以直接构造名片文本断言结果。

放在插件根目录，与 item_utils.py / text_utils.py 同级。
"""

from typing import Dict, List, Optional, Tuple

from astrbot_plugin_faith_ladder.models import (
    FAITH_TO_PATH,
    VALID_CLASSES,
    VALID_FAITHS,
    VALID_PATHS,
)
from astrbot_plugin_faith_ladder.text_utils import BRACKET_TAG_RE, CARD_BRACKET_RE, CARD_CONTENT_RE

# 具体职业映射表的元素类型：(信仰, 命途, 基础职业)
SpecificClassEntry = Tuple[str, Optional[str], str]

# 职业简称的最短长度：「子嗣牧」→「子嗣牧师」这类缩写要认；单字前缀太容易与
# 玩家名撞车，而且几乎必然对应多个职业名（"守" → 守墓人/守夜人），不入索引。
MIN_SPECIFIC_PREFIX_LEN = 2


def build_specific_class_prefix_index(
    sorted_specific_classes: List[Tuple[str, SpecificClassEntry]]
) -> Dict[str, SpecificClassEntry]:
    """为具体职业名建「唯一前缀」索引，让名片上的简称也能认出来。

    现场：名片写「【诞育】棉絮 子嗣牧」——「子嗣牧」是具体职业「子嗣牧师」的简称，
    只做精确匹配时职业解析不出来，这个词还会被拼进姓名（"棉絮子嗣牧"），@ 录入
    直接卡在"缺少必要参数: 职业"。

    只收长度 ≥ MIN_SPECIFIC_PREFIX_LEN 且**唯一**对应一个职业名的前缀；一个前缀
    同时命中多个职业名时整个前缀都不入索引（歧义不认，宁可报缺参数让人补全）。

    代价（已与用户确认）：与职业名重名的玩家会被吃掉——玩家叫「创生」会命中
    「创生猎人」。表现为"缺少必要参数: 玩家名"，诸神在参数里补姓名即可，
    不会静默录成别人。
    """
    index: Dict[str, SpecificClassEntry] = {}
    ambiguous = set()
    for name, entry in sorted_specific_classes:
        for length in range(MIN_SPECIFIC_PREFIX_LEN, len(name)):
            prefix = name[:length]
            if prefix in ambiguous:
                continue
            if prefix in index:
                # 第二个职业名也以它开头 → 歧义，撤掉
                del index[prefix]
                ambiguous.add(prefix)
                continue
            index[prefix] = entry
    return index


def build_specific_class_lookup(
    specific_classes: Dict[str, SpecificClassEntry]
) -> Dict[Tuple[str, str], str]:
    """把 main.py 的 `{具体职业名: (信仰, 命途, 基础职业)}` 反转成
    `{(信仰, 基础职业): 具体职业名}`，供群名片回写时按档案里的信仰+基础职业找回具体职业。

    异常值（不是三元组、字段为空/非字符串、具体职业名为空）直接跳过：这张表来自
    配置，坏掉一条不该让整张名片拼不出来。
    """
    lookup: Dict[Tuple[str, str], str] = {}
    for specific_name, entry in (specific_classes or {}).items():
        if not isinstance(entry, (tuple, list)) or len(entry) != 3:
            continue
        faith, _path, basic_class = entry
        if not all(
            isinstance(value, str) and value
            for value in (specific_name, faith, basic_class)
        ):
            continue
        lookup[(faith, basic_class)] = specific_name
    return lookup


def format_group_card(
    player,
    specific_class_lookup: Optional[Dict[Tuple[str, str], str]] = None,
) -> str:
    """按数据库中的玩家最新记录拼接群名片文本。

    格式：`【标签】姓名 职业 天梯分 觐见分`。
    - 标签取具体信仰，没有则退回命途；两者都没有就不加【】标签
    - 职业优先具体职业（按 (具体信仰, 基础职业) 查表），查不到退回基础职业；
      职业为空则省略职业段
    - 不读取现有群名片，调用方直接把结果写回即可

    例：`【命运】明眸 终末之笔 1050 120`、`【生命】张三 战士 1000 100`。
    """
    if player is None:
        return ""
    tag = getattr(player, "specific_faith", None) or getattr(player, "faith", None)
    player_name = getattr(player, "player_name", "") or ""
    head = f"【{tag}】{player_name}" if tag else player_name

    class_name = getattr(player, "class_", None)
    specific_class = None
    if class_name and specific_class_lookup:
        specific_class = specific_class_lookup.get(
            (getattr(player, "specific_faith", None), class_name)
        )
    class_text = specific_class or class_name

    parts = [head]
    if class_text:
        parts.append(class_text)
    parts.append(str(getattr(player, "ladder_score", 0) or 0))
    parts.append(str(getattr(player, "pilgrimage_score", 0) or 0))
    return " ".join(parts)


def extract_card_words(card: str) -> List[str]:
    """取出名片中的关键词：剥掉开头的【标签】，去掉纯数字词。

    "【繁荣】战士 张三" → ["战士", "张三"]
    """
    text = (card or "").strip()
    match = CARD_BRACKET_RE.match(text)
    remaining = match.group(1).strip() if match else text
    return [w for w in remaining.split() if not w.isdigit()]


def extract_specific_faith(card: str) -> Optional[str]:
    """从名片中任意位置的【标签】里取具体信仰名；不是有效信仰则返回 None。

    仅看标签，不看正文；"【欺诈】法师 李四" → "欺诈"。
    """
    match = BRACKET_TAG_RE.search(card or "")
    if match:
        tag = match.group(1).strip()
        if tag in FAITH_TO_PATH:
            return tag
    return None


def parse_card_info(
    card: str,
    sorted_specific_classes: List[Tuple[str, SpecificClassEntry]],
    prefix_index: Optional[Dict[str, SpecificClassEntry]] = None,
) -> Dict[str, Optional[str]]:
    """解析群名片，返回 {"specific_faith", "faith", "class_", "player_name"}（均可为 None）。

    specific_faith 是具体信仰（16 个之一，如"繁荣"），faith 是由它推出的命途
    （6 个之一，如"生命"）。

    具体信仰有三个来源，按出现顺序取第一个命中的：
    1. 【标签】本身是具体信仰（如【繁荣】）；标签不在开头也会全文找
    2. 具体职业名（specific_classes.json 中每个具体职业都对应一个信仰）
    3. 名片中直接出现的具体信仰词

    标签里写命途（如【生命】）只补全命途，不算具体信仰——与正文里出现
    命途词的处理保持一致；否则名片写着命途却解析不出来。

    sorted_specific_classes 需按职业名长度降序排列（调用方负责），
    以保证"魔术师"先于更短的职业名匹配到。
    prefix_index 是 build_specific_class_prefix_index 的结果（调用方可缓存），
    不传则就地构建——它是「简称识别」用的唯一前缀表。

    多个职业词同时出现时的取舍沿用了原实现：具体职业一旦命中就定下职业，
    普通职业词则后者覆盖前者；玩家名由剩余的非关键词拼接而成。
    """
    if prefix_index is None:
        prefix_index = build_specific_class_prefix_index(sorted_specific_classes)
    result: Dict[str, Optional[str]] = {
        "specific_faith": None, "faith": None, "class_": None, "player_name": None,
    }
    text = (card or "").strip()

    # 1. 开头的【标签】
    tag = None
    match = CARD_CONTENT_RE.match(text)
    if match:
        tag = match.group(1).strip()
        remaining = match.group(2).strip()
    else:
        # 标签不在开头（如 "Lv.9【生命】战士 张三"）：全文找一个，
        # 与 extract_specific_faith 的结论保持一致（同一个名片不该两个答案）；
        # 顺便把标签从待分类文本里摘掉，免得 "Lv.9【生命】战士" 整段被当成玩家名
        found = BRACKET_TAG_RE.search(text)
        if found:
            tag = found.group(1).strip()
            remaining = BRACKET_TAG_RE.sub(" ", text).strip()
        else:
            remaining = text

    if tag:
        if tag in VALID_FAITHS:
            result["specific_faith"] = tag
            result["faith"] = FAITH_TO_PATH.get(tag)
        elif tag in VALID_PATHS:
            # 命途写在标签里也要认：同一个词写在正文里本就能识别（见下方 words 循环），
            # 只认 16 个具体信仰会让「【生命】战士 张三」解析不出命途，
            # 录入时直接报"缺少必要参数: 命途"
            result["faith"] = tag

    # 2. 非数字词
    words = [w for w in remaining.split() if not w.isdigit()]

    name_parts: List[str] = []

    for word in words:
        # 具体职业：完全匹配，或以具体职业名开头（如"魔术师1218"）
        found_specific = False
        for specific_name, (specific_faith, specific_path, specific_class) in sorted_specific_classes:
            if word == specific_name:
                result["class_"] = specific_class
                if result["specific_faith"] is None:
                    result["specific_faith"] = specific_faith
                if result["faith"] is None:
                    result["faith"] = specific_path
                found_specific = True
                break
            # 前缀匹配：具体职业名写在词首时剩下的部分算玩家名（"酋长张三" → 张三）。
            #
            # 这是**既定行为，不是待修的 bug**：广告型昵称把职业与姓名连写（"魔术师1218"、
            # "酋长张三"）是常态，不拆就解析不出职业。代价是名字本身以具体职业名开头时会
            # 被截断——玩家叫「小丑鱼」会被读成 职业=小丑（欺诈·牧师）+ 名字="鱼"，
            # 「小丑鱼丸」→ 名字="鱼丸"。用户已确认维持此语义，别再"顺手修"：
            # 改成整体当名字，会让上面那类连写名片整段变成玩家名、职业全丢。
            # 钉死用例见 tests/test_card_utils.py::TestParsingAmbiguities。
            elif word.startswith(specific_name) and len(word) > len(specific_name):
                result["class_"] = specific_class
                if result["specific_faith"] is None:
                    result["specific_faith"] = specific_faith
                if result["faith"] is None:
                    result["faith"] = specific_path
                remainder = word[len(specific_name):]
                if remainder and not remainder.isdigit():
                    name_parts.append(remainder)
                found_specific = True
                break

        if found_specific:
            continue

        # 普通职业：只记录职业，不推断信仰
        # （与原实现一致：后面出现的普通职业会覆盖前面的）
        if word in VALID_CLASSES:
            result["class_"] = word
            continue

        # 具体信仰词：补全信仰与命途，不计入玩家名
        if word in VALID_FAITHS:
            if result["specific_faith"] is None:
                result["specific_faith"] = word
            if result["faith"] is None:
                result["faith"] = FAITH_TO_PATH.get(word)
            continue

        # 命途词：只补全命途，不计入玩家名
        if word in VALID_PATHS:
            if result["faith"] is None:
                result["faith"] = word
            continue

        # 具体职业简称（子嗣牧 → 子嗣牧师）：唯一前缀才认，整词消费、不计入姓名。
        # 必须排在基础职业/信仰/命途之后——"生命"既是命途、也是"生命贤者"的前缀，
        # 得先按命途算（名片写【生命】的本意就是命途，不是要转成法师）。
        abbreviation = prefix_index.get(word)
        if abbreviation:
            specific_faith, specific_path, specific_class = abbreviation
            result["class_"] = specific_class
            if result["specific_faith"] is None:
                result["specific_faith"] = specific_faith
            if result["faith"] is None:
                result["faith"] = specific_path
            continue

        # 其余非关键词计入玩家名
        name_parts.append(word)

    if name_parts:
        # 多个非关键词**直接拼接**，不加分隔符：名片被空格切开的名字（"张 三"）要还原成
        # "张三"，否则按名字查找会落空。副作用是两段以上的独立词也会粘在一起
        # （"张三 小明 阿伟" → "张三小明阿伟"），同样属既定行为。
        result["player_name"] = "".join(name_parts)

    return result
