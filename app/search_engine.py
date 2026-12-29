from __future__ import annotations

import math
import re
import unicodedata
from typing import Any

ROMAN_TO_ARABIC = {
    "xvi": "16",
    "xv": "15",
    "xiv": "14",
    "xiii": "13",
    "xii": "12",
    "xi": "11",
    "x": "10",
    "ix": "9",
    "viii": "8",
    "vii": "7",
    "vi": "6",
    "v": "5",
    "iv": "4",
    "iii": "3",
    "ii": "2",
    "i": "1",
}
ARABIC_TO_ROMAN = {v: k for k, v in ROMAN_TO_ARABIC.items()}

STOP_WORDS = {"the", "of", "and", "in", "on", "at", "to", "a", "an", "for", "part", "edition", "remastered", "remake", "director", "cut", "definitive", "complete"}

# 高频中文玩家俗称/简称种子表（按 slug 或英文子串补充，确保热门大作零冷启动延迟）
BUILTIN_ALIASES: dict[str, list[str]] = {
    "black-myth-wukong": ["黑猴", "悟空", "黑神话", "BMW"],
    "elden-ring": ["老头环", "法环", "艾尔登", "ER"],
    "god-of-war-ragnarok": ["战神5", "诸神黄昏", "GOW5", "GOWR"],
    "god-of-war-2018": ["战神4", "新战神", "GOW4"],
    "cyberpunk-2077": ["2077", "赛博朋克", "CP2077", "往日之影"],
    "monster-hunter-wilds": ["怪猎荒野", "怪猎", "MHW", "MHWilds", "猛汉"],
    "marvels-spider-man-2": ["蜘蛛侠2", "漫威蜘蛛侠2", "小虫2", "MSM2"],
    "marvels-spider-man-remastered": ["蜘蛛侠", "蜘蛛侠1", "MSM"],
    "ghost-of-tsushima": ["对马岛", "战鬼", "GOT"],
    "stellar-blade": ["剑星", "油腻师姐", "伊芙", "SB"],
    "red-dead-redemption-2": ["大表哥2", "大表哥", "荒野大镖客2", "RDR2"],
    "split-fiction": ["双影奇境", "双人新作"],
    "it-takes-two": ["双人成行", "ITT"],
    "baldurs-gate-3": ["博德3", "博德之门3", "BG3"],
    "resident-evil-4-remake": ["生化4", "生4", "生化危机4", "RE4", "RE4R"],
    "final-fantasy-vii-rebirth": ["FF7", "FF7R", "FF7RB", "最终幻想7", "最终幻想7重生"],
    "final-fantasy-xvi": ["FF16", "最终幻想16"],
    "the-last-of-us-part-1": ["美末", "美末1", "美国末日", "TLOU", "TLOU1"],
    "the-last-of-us-part-2-remastered": ["美末2", "美国末日2", "TLOU2"],
    "sekiro": ["只狼", "打铁", "影逝二度"],
    "horizon-forbidden-west": ["地平线2", "西之绝境", "HFW"],
    "death-stranding-dc": ["死亡搁浅", "送快递", "DS"],
    "death-stranding-2": ["死亡搁浅2", "DS2", "送快递2"],
    "silent-hill-2-remake": ["寂静岭2", "SH2", "SH2R"],
    "ratchet-and-clank-rift-apart": ["瑞奇与叮当", "时空跳转"],
    "uncharted-legacy-of-thieves": ["神海4", "神秘海域4", "失落遗产"],
    "persona-5-royal": ["P5R", "P5", "天下第一", "女神异闻录5"],
    "witcher-3-next-gen": ["巫师3", "昆特牌", "狂猎", "TW3"],
    "devil-may-cry-5-se": ["鬼泣5", "DMC5"],
    "metaphor-refantazio": ["暗喻幻想", "P5团队新作"],
    "rise-of-the-ronin": ["浪人崛起", "浪人"],
    "grand-theft-auto-v": ["GTA5", "GTA V", "给他爱5", "侠盗飞车5"],
    "grand-theft-aito-vi": ["GTA6", "GTA VI", "给他爱6", "侠盗飞车6", "侠盗猎车手6"],
    "grand-theft-auto-vi": ["GTA6", "GTA VI", "给他爱6", "侠盗飞车6", "侠盗猎车手6"],
    "the-elder-scrolls-v-skyrim": ["老滚5", "天际", "TES5", "Skyrim"],
    "wolverine-2022": ["金刚狼", "漫威金刚狼", "罗根"],
    "phantom-blade-zero": ["影之刃零", "影之刃0", "影之刃", "PBZ"],
    "bloodborne": ["血源", "血源诅咒", "BB"],
    "dark-souls-iii": ["黑魂3", "黑暗之魂3", "DS3"],
    "hollow-knight-silksong": ["丝之歌", "空洞骑士2", "丝绸之歌"],
    "clair-obscur-expedition-33": ["33号远征队", "光与影", "远征队33"],
    "kingdom-come-deliverance-ii": ["天国拯救2", "KCD2"],
    "ghost-of-yotei": ["羊蹄山之魂", "对马岛2", "羊蹄山"],
}


def strip_diacritics(text: str) -> str:
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in nfkd if not unicodedata.combining(ch))


def norm_compact(text: str) -> str:
    s = strip_diacritics(text or "").lower()
    return re.sub(r"[^a-z0-9\u4e00-\u9fff]+", "", s)


def roman_arabic_variants(text: str) -> list[str]:
    """生成罗马数字与阿拉伯数字互换后的多个紧凑变体，如 Grand Theft Auto VI -> grandtheftauto6。"""
    base = strip_diacritics(text or "").lower()
    tokens = re.findall(r"[a-z0-9]+|[\u4e00-\u9fff]+", base)
    if not tokens:
        return []
    out: set[str] = {"".join(tokens)}

    # 罗马 -> 阿拉伯
    ar_tokens = [ROMAN_TO_ARABIC.get(t, t) for t in tokens]
    out.add("".join(ar_tokens))

    # 阿拉伯 -> 罗马
    rm_tokens = [ARABIC_TO_ROMAN.get(t, t) for t in tokens]
    out.add("".join(rm_tokens))

    # 英文首字母缩写（含数字保留，如 Grand Theft Auto VI -> gtavi / gta6 / gta）
    eng_tokens = [t for t in tokens if re.match(r"^[a-z0-9]+$", t)]
    if len(eng_tokens) >= 2:
        abbr_all = []
        abbr_ar = []
        abbr_nostop = []
        for t in eng_tokens:
            if t.isdigit():
                abbr_all.append(t)
                abbr_ar.append(t)
                abbr_nostop.append(t)
            elif t in ROMAN_TO_ARABIC:
                abbr_all.append(t)
                abbr_ar.append(ROMAN_TO_ARABIC[t])
                abbr_nostop.append(ROMAN_TO_ARABIC[t])
            else:
                abbr_all.append(t[0])
                abbr_ar.append(t[0])
                if t not in STOP_WORDS:
                    abbr_nostop.append(t[0])
        for cand in ("".join(abbr_all), "".join(abbr_ar), "".join(abbr_nostop)):
            if len(cand) >= 2:
                out.add(cand)
        # 去掉末尾数字的系列缩写（如 gta, ff, rdr, cod, tlou）
        base_abbr = re.sub(r"\d+$", "", "".join(abbr_ar))
        if len(base_abbr) >= 2:
            out.add(base_abbr)

    return list(out)


def levenshtein_bounded(a: str, b: str, max_dist: int) -> int:
    if abs(len(a) - len(b)) > max_dist:
        return max_dist + 1
    if a == b:
        return 0
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        curr = [i] + [0] * len(b)
        row_min = i
        for j, cb in enumerate(b, 1):
            cost = 0 if ca == cb else 1
            val = min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost)
            curr[j] = val
            if val < row_min:
                row_min = val
        if row_min > max_dist:
            return max_dist + 1
        prev = curr
    return prev[-1]


def expand_query_variants(query: str) -> list[str]:
    q_clean = strip_diacritics(query or "").lower().strip()
    if not q_clean:
        return []
    variants: set[str] = {norm_compact(q_clean)}
    # 拆词做罗马/阿拉伯互换（如 "gta 6" / "gta6" -> "gta6", "gtavi"）
    m_trail = re.match(r"^([a-z\u4e00-\u9fff]+)\s*(\d+)$", norm_compact(q_clean))
    if m_trail:
        prefix, num = m_trail.group(1), m_trail.group(2)
        if num in ARABIC_TO_ROMAN:
            variants.add(prefix + ARABIC_TO_ROMAN[num])
    m_rom = re.match(r"^([a-z]+)(xvi|xv|xiv|xiii|xii|xi|ix|viii|vii|vi|iv|iii|ii|v|x)$", norm_compact(q_clean))
    if m_rom:
        prefix, rom = m_rom.group(1), m_rom.group(2)
        variants.add(prefix + ROMAN_TO_ARABIC[rom])
    for v in roman_arabic_variants(q_clean):
        if len(v) >= 2:
            variants.add(v)
    return [v for v in variants if v]


def score_game_match(game: dict[str, Any], raw_query: str) -> tuple[float, str]:
    """多信号相关性打分：返回 (score, matched_hint)。score <= 0 表示未命中。"""
    q_variants = expand_query_variants(raw_query)
    if not q_variants:
        return 0.0, ""
    q_primary = norm_compact(raw_query)

    title = game.get("title") or ""
    subtitle = game.get("subtitle") or ""
    slug = game.get("slug") or ""
    summary = game.get("summary") or ""
    title_ids = game.get("title_ids") or []
    aliases = list(game.get("aliases") or []) + list(BUILTIN_ALIASES.get(slug, []))

    # 收集候选匹配项：(规范化字符串列表, 展示标签, 权重系数)
    title_norm = norm_compact(title)
    sub_variants = roman_arabic_variants(subtitle)
    slug_norm = norm_compact(slug)
    alias_pairs = [(a, norm_compact(a), roman_arabic_variants(a)) for a in aliases if a]

    best_score = 0.0
    best_hint = ""

    # 1) 精确命中 Title ID
    for tid in title_ids:
        if q_primary and q_primary == norm_compact(tid):
            return 1200.0, f"Title ID: {tid}"

    # 2) 精确/前缀/子串命中 中文标题、别名、英文标题与自动缩写
    for qv in q_variants:
        if not qv:
            continue

        # 中文名
        if qv == title_norm:
            if 1050 > best_score:
                best_score, best_hint = 1050.0, ""
        elif title_norm.startswith(qv):
            if 820 > best_score:
                best_score, best_hint = 820.0, ""
        elif qv in title_norm:
            if 640 > best_score:
                best_score, best_hint = 640.0, ""

        # 别名 / 玩家昵称
        for raw_a, na, avs in alias_pairs:
            if qv == na or qv in avs:
                if 1020 > best_score:
                    best_score, best_hint = 1020.0, f"别名: {raw_a}"
            elif na.startswith(qv):
                if 780 > best_score:
                    best_score, best_hint = 780.0, f"别名: {raw_a}"
            elif len(qv) >= 2 and qv in na:
                if 580 > best_score:
                    best_score, best_hint = 580.0, f"别名: {raw_a}"

        # 英文原名 & 自动首字母缩写 & 罗马/阿拉伯变体
        for sv in sub_variants:
            if qv == sv:
                if 980 > best_score:
                    best_score, best_hint = 980.0, f"缩写/原名"
            elif sv.startswith(qv):
                if 720 > best_score:
                    best_score, best_hint = 720.0, ""
            elif len(qv) >= 2 and qv in sv:
                if 520 > best_score:
                    best_score, best_hint = 520.0, ""

        if len(qv) >= 3 and qv in slug_norm:
            if 460 > best_score:
                best_score, best_hint = 460.0, ""

    # 3) 多词空格分词命中（如 "baldur gate" / "漫威 蜘蛛"）
    raw_words = [norm_compact(w) for w in re.split(r"\s+", raw_query.strip()) if norm_compact(w)]
    if best_score == 0 and len(raw_words) >= 2:
        hay = " ".join([title_norm, *sub_variants, slug_norm, *(na for _, na, _ in alias_pairs)])
        if all(w in hay for w in raw_words):
            best_score, best_hint = 480.0, "多词匹配"

    # 4) 容错编辑距离（仅在长度 >= 4 时启用，防止 2-3 字短词乱匹配）
    if best_score == 0 and len(q_primary) >= 4:
        max_d = 1 if len(q_primary) <= 7 else 2
        candidates = [(title_norm, ""), *((na, f"相近: {ra}") for ra, na, _ in alias_pairs)]
        for sv in sub_variants:
            if len(sv) >= 4:
                candidates.append((sv, "容错匹配"))
        for cand, hint in candidates:
            if not cand:
                continue
            d = levenshtein_bounded(q_primary, cand[: len(q_primary) + max_d], max_d)
            if d <= max_d:
                sc = 320.0 - d * 70.0
                if sc > best_score:
                    best_score, best_hint = sc, hint

    # 5) 简介/类型兜底（权重最低，避免压过标题匹配）
    if best_score == 0 and len(q_primary) >= 2:
        if q_primary in norm_compact(summary):
            best_score, best_hint = 160.0, "简介匹配"
        elif any(q_primary in norm_compact(gn) for gn in (game.get("genres") or [])):
            best_score, best_hint = 180.0, "类型匹配"

    if best_score <= 0:
        return 0.0, ""

    # 热门度与平台加权（让大作自然排前面，不喧宾夺主）
    added = int(game.get("added_count") or 0)
    pop_boost = min(90.0, math.log10(max(1, added + 10)) * 20.0)
    curated_boost = 35.0 if game.get("source") == "curated" else 0.0
    ps5_boost = 10.0 if game.get("platform") == "PS5" else 0.0
    return best_score + pop_boost + curated_boost + ps5_boost, best_hint
