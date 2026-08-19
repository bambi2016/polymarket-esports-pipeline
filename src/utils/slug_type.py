import json
from typing import Dict, Optional, List

# -------------------------- 配置词库 --------------------------
# 体育主类 + 子类型映射
SPORTS_SERIES_MAP = {
    "nba": "NBA",
    "nfl": "NFL橄榄球",
    "mlb": "MLB棒球",
    "nhl": "NHL冰球",
    "atp": "网球(ATP)",
    "wta": "网球(WTA)",
    "ufc": "UFC格斗",
    "f1": "F1赛车",
    "soccer": "足球",
    "epl": "英超",
    "laliga": "西甲",
    "bundesliga": "德甲",
    "serie-a": "意甲",
    "ligue1": "法甲"
}

ESPORTS_KEYWORDS = {
    "lol": "LOL",
    "league-of-legends": "LOL",
    "league of legends": "LOL",
    "dota2": "Dota2",
    "dota-2": "Dota2",
    "dota 2": "Dota2",
    "csgo": "CSGO",
    "counter-strike": "CSGO",
    "valorant": "Valorant",
    "ti ": "Dota2‑TI",
    "worlds": "LOL‑Worlds"
}

# Gamma 会给部分电竞市场返回 sportsMarketType / sports_fees。
# 明确电竞特征需要优先于这些泛体育字段，避免 LoL 等市场被归成“体育”。
ESPORTS_PRIORITY_KEYWORDS = {
    key: value
    for key, value in ESPORTS_KEYWORDS.items()
    if key not in {"worlds"}
}

POLITICS_KEYWORDS = [
    "president", "election", "congress", "senate", "governor",
    "biden", "trump", "kamala", "vote", "election-winner",
    "us-presidential", "democrat", "republican", "white house"
]

CRYPTO_KEYWORDS = [
    "bitcoin", "btc", "ethereum", "eth", "sol", "solana",
    "binance", "coinbase", "crypto", "spot‑etf", "halving",
    "xrp", "dogecoin", "avax"
]

TECH_KEYWORDS = [
    "apple", "tesla", "ai", "chatgpt", "openai", "nvidia",
    "musk", "meta", "google"
]

ENTERTAINMENT_KEYWORDS = [
    "oscars", "grammy", "netflix", "movie", "film", "award",
    "music", "celebrity"
]


def get_subcategory_from_text(text: str, kw_map: Dict[str, str]) -> Optional[str]:
    text = text.lower()
    for kw, sub in kw_map.items():
        if kw in text:
            return sub
    return None


def match_keyword_list(text: str, keywords: List[str]) -> bool:
    t = text.lower()
    return any(k in t for k in keywords)


def classify_polymarket(raw_json_str: str) -> str:
    """
    输入Gamma Market接口完整json字符串
    返回分类，格式: "主类(子类)" / "主类"
    例如: 体育(网球(ATP))、电竞(LOL)、政治、加密、科技、娱乐、其他
    """
    data = json.loads(raw_json_str)
    if isinstance(data, list):
        data = data[0] if data else {}
    if not isinstance(data, dict):
        return "其他"

    # 提取event对象(取第一个event)
    events = data.get("events", [])
    if not isinstance(events, list):
        events = []
    event: Optional[Dict] = events[0] if len(events) > 0 and isinstance(events[0], dict) else None

    # ========== 第一步：明确电竞特征优先 ==========
    sports_market_type = data.get("sportsMarketType")
    fee_type = str(data.get("feeType") or "")
    series_slug = str(event.get("seriesSlug") or "") if event else ""
    event_meta = event.get("eventMetadata", {}) if event else {}
    if not isinstance(event_meta, dict):
        event_meta = {}
    has_optic_id = bool(event_meta.get("opticOddsFixtureId"))
    slug = str(data.get("slug") or "")
    question = str(data.get("question") or "")
    desc = str(data.get("description") or "")
    title = str(event.get("title") or "") if event else ""
    full_text = " ".join([series_slug, slug, question, desc, title]).lower()

    es_sub = get_subcategory_from_text(full_text, ESPORTS_PRIORITY_KEYWORDS)
    if es_sub is not None:
        return f"电竞({es_sub})"

    # ========== 第二步：原生字段判断体育 ==========
    sport_sub = None
    if series_slug and series_slug.lower() in SPORTS_SERIES_MAP:
        sport_sub = SPORTS_SERIES_MAP[series_slug.lower()]

    # 命中体育标记
    is_sport = bool(
        sports_market_type is not None
        or fee_type == "sports_fees_v3"
        or has_optic_id
        or (series_slug and series_slug.lower() in SPORTS_SERIES_MAP)
    )
    if is_sport:
        if sport_sub:
            return f"体育({sport_sub})"
        return "体育"

    # ========== 第三步：文本特征分类 ==========
    es_sub = get_subcategory_from_text(full_text, ESPORTS_KEYWORDS)
    if es_sub is not None:
        return f"电竞({es_sub})"

    # 政治
    if match_keyword_list(full_text, POLITICS_KEYWORDS):
        return "政治"

    # 加密
    if match_keyword_list(full_text, CRYPTO_KEYWORDS):
        return "加密"

    # 科技
    if match_keyword_list(full_text, TECH_KEYWORDS):
        return "科技"

    # 娱乐
    if match_keyword_list(full_text, ENTERTAINMENT_KEYWORDS):
        return "娱乐"

    # 无法识别
    return "其他"

classify_slug = classify_polymarket
