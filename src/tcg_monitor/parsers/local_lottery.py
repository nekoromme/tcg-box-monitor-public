from __future__ import annotations

import json
import re
import unicodedata
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from urllib.parse import urljoin, urlsplit
from zoneinfo import ZoneInfo

from bs4 import BeautifulSoup
from bs4.element import Tag

from tcg_monitor.additional_products import (
    additional_game,
    additional_tuples,
    without_additional_contents,
)
from tcg_monitor.classifier import canonical_product_key, classify_product
from tcg_monitor.config import source_with_runtime_parser_profile
from tcg_monitor.identity import (
    OBSERVED_START_METHODS,
    is_provisional_product_name,
    release_title_token,
)
from tcg_monitor.japanese_datetime import (
    parse_first_datetime,
    parse_period_start,
    period_is_deadline_only,
)
from tcg_monitor.models import (
    Alert,
    Config,
    LotteryCase,
    LotteryStartPolicy,
    OpportunityKind,
    Release,
    SourceConfig,
    SourceTier,
)
from tcg_monitor.non_box_sales import (
    additional_sale_cases,
    additional_sale_signal,
    period_has_ended,
    prize_only,
)
from tcg_monitor.ocr import ExpiredImageProxyError
from tcg_monitor.parsers.common import title, visible_text
from tcg_monitor.result_date import RESULT_REMINDER_RETAILERS, published_result_date
from tcg_monitor.retailer_identity import retailer_mention_matches
from tcg_monitor.store_scope import outside_store_scope


def _livepocket_profile(source: SourceConfig | str) -> tuple[str, str] | None:
    """Return retailer identity without requiring it in public Python code."""

    if isinstance(source, SourceConfig):
        source = source_with_runtime_parser_profile(source)
        options = source.parser_options
        if source.parser_kind == "livepocket":
            retailer_id = options.get("retailer_id")
            retailer_name = options.get("retailer_name")
            if isinstance(retailer_id, str) and isinstance(retailer_name, str):
                return retailer_id, retailer_name
    return None


def _yahoo_profile(source: SourceConfig | str) -> tuple[str, str, str] | None:
    """Return social account and retailer identity from runtime configuration data."""

    if isinstance(source, SourceConfig):
        source = source_with_runtime_parser_profile(source)
        options = source.parser_options
        if source.parser_kind == "yahoo_realtime":
            account = options.get("account")
            if isinstance(account, str) and account and options.get("retailer_profiles"):
                # 店舗を固定せず、1回取得した大手アカウントの投稿を店舗別に振り分ける。
                return account, "secondary_multi_retailer", source.name
            retailer_id = options.get("retailer_id")
            retailer_name = options.get("retailer_name")
            if all(
                isinstance(value, str) and value for value in (account, retailer_id, retailer_name)
            ):
                return str(account), str(retailer_id), str(retailer_name)
    return None


def _string_list_option(source: SourceConfig, name: str) -> tuple[str, ...]:
    source = source_with_runtime_parser_profile(source)
    raw = source.parser_options.get(name)
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(value, str) and value for value in raw):
        raise ValueError(f"bad parser option {name}: {source.id}")
    return tuple(raw)


def _status_datetime_option(
    source: SourceConfig,
    name: str,
    status_id: str,
) -> datetime | date | None:
    """Read a manually confirmed per-post date without hard-coding a retailer."""

    source = source_with_runtime_parser_profile(source)
    raw = source.parser_options.get(name)
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError(f"bad parser option {name}: {source.id}")
    value = raw.get(status_id)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"bad parser option {name}.{status_id}: {source.id}")
    try:
        return datetime.fromisoformat(value) if "T" in value else date.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"bad parser option {name}.{status_id}: {source.id}") from exc


def _status_product_option(
    source: SourceConfig,
    status_id: str,
) -> tuple[str, str] | None:
    """Read a manually verified product when an official post is image-led."""

    source = source_with_runtime_parser_profile(source)
    raw = source.parser_options.get("confirmed_products")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError(f"bad parser option confirmed_products: {source.id}")
    item = raw.get(status_id)
    if item is None:
        return None
    if not isinstance(item, dict):
        raise ValueError(f"bad parser option confirmed_products.{status_id}: {source.id}")
    product_name = item.get("product_name")
    product_category = item.get("product_category")
    if not all(
        isinstance(value, str) and value.strip()
        for value in (product_name, product_category)
    ):
        raise ValueError(f"bad parser option confirmed_products.{status_id}: {source.id}")
    return str(product_name), str(product_category)


_SECONDARY_ROUNDUP_MARKERS = (
    "抽選受付中の店舗一覧",
    "受付中の店舗一覧",
    "抽選店舗一覧",
    "予約・抽選受付情報",
    "抽選受付情報まとめ",
    "抽選リスト",
)

# リポストは応募手段なので、それだけで購入抽選を除外しない。
# 無料プレゼントかどうかは本文と画像の両方で別途確認する。
_REPOST_ENTRY = re.compile(
    r"リ[ポボ]スト|リツイート|(?:フォロー[&＆+＋と]?(?:rt|rp))|"
    r"(?:rt|rp)(?:[&＆]フォロー|で応募|して応募|キャンペーン)", re.IGNORECASE,
)
_PURCHASE_APPLICATION = re.compile(
    r"抽選(?:販売|予約)|購入(?:権|権利)|(?:予約|販売|購入)(?:の)?(?:受付|抽選)|"
    r"当選(?:者|された方|した方|後|時|の場合).{0,60}(?:購入|お買い求め)",
)
_GIVEAWAY = re.compile(
    r"プレゼント|プレ企画|プレキャン|giveaway|give-away|"
    r"無料(?:配布|進呈|提供)|無償(?:配布|提供)|"
    r"(?:無料|無償)で.{0,30}(?:当たる|もらえる|貰える|贈呈|進呈|差し上げ)",
    re.IGNORECASE,
)
_DISALLOWED_REMOTE_APPLICATION_PATTERNS = (
    re.compile(r"店(?:頭|内)(?:に|で|の|へ|にて)?.{0,40}掲示.{0,30}QR(?:コード)?", re.IGNORECASE),
    re.compile(r"店(?:頭|内)(?:に|で|の|へ|にて)?.{0,30}QR(?:コード)?(?:から|より)", re.IGNORECASE),
    re.compile(r"当選(?:者|された方).{0,80}店頭.{0,30}予約(?:を|が|手続)", re.IGNORECASE),
    re.compile(r"予約手付金", re.IGNORECASE),
)
# Furuichi's W-chance opening draws distribute tickets at the store.  The
# official Wakkanai campaign confirms that app membership is required only
# when buying a win, so an app mention alone is not remote entry evidence.
_STORE_W_CHANCE_DRAW = re.compile(
    r"(?:店(?:頭|内)(?:で|にて).{0,60}wチャンス抽選販売|"
    r"wチャンス店頭抽選販売)", re.IGNORECASE,
)
_REMOTE_APPLICATION_EVIDENCE = re.compile(
    r"(?:web|ウェブ|オンライン|アプリ|ネット|フォーム).{0,16}"
    r"(?:応募|申込|申し込|エントリー|受付)", re.IGNORECASE,
)
_VENDING_RESTOCK_NOTICE = re.compile(
    r"自販機オリパ.{0,80}(?:更新しました|販売開始|販売中)", re.IGNORECASE,
)
_POSSIBLE_APPLICATION_NOTICE = re.compile(
    r"(?:抽選|応募|申込|申し込|BOX|ボックス|拡張パック)", re.IGNORECASE,
)


def _requires_disallowed_application(post_text: str) -> bool:
    compact = re.sub(r"\s+", "", post_text).casefold()
    store_draw_only = bool(
        _STORE_W_CHANCE_DRAW.search(compact)
        and not _REMOTE_APPLICATION_EVIDENCE.search(compact)
    )
    # 「プレゼントではありません」と「購入権をプレゼント」は有料の
    # 購入抽選にも使われる。該当表現だけ除き、別の無料企画は引き続き検出する。
    giveaway_text = re.sub(
        r"プレゼント(?:企画|キャンペーン)?(?:では|じゃ|で|は)"
        r"(?:ござ[さ]?いません|ありません|ない)", "", compact,
    )
    giveaway_text = re.sub(
        r"購入(?:権利|権)(?:を|の)(?:抽選で)?プレゼント", "", giveaway_text,
    )
    return store_draw_only or bool(_GIVEAWAY.search(giveaway_text)) or any(
        pattern.search(compact) for pattern in _DISALLOWED_REMOTE_APPLICATION_PATTERNS
    )


_APPLICATION_LABEL = re.compile(
    r"(?:販売受付期間|予約受付期間|注文受付期間|販売期間|"
    r"抽選応募受付期間|抽選受付期間|抽選申込期間|抽選申し込み期間|抽選期間|"
    r"応募受付期間|エントリー受付期間|エントリー期間|申込開始|"
    r"申込受付期間|申し込み受付期間|受付期間|応募期間)"
    r"[：:]?(.{0,180})"
)
_X_STATUS_URL = re.compile(r"^https://(?:www\.)?(?:x|twitter)\.com/([^/?]+)/status/(\d+)", re.I)
_MIRROR_STATUS_URL = re.compile(
    r"^(?:https://(?:www\.|ww\.)?twstalker\.com)?/([^/?]+)/status/(\d+)", re.I
)
_AMAZON_PRODUCT_URL = re.compile(
    r"(?:https?://)?(?:www\.)?amazon\.co\.jp/(?:dp|gp/product)/([A-Z0-9]{10})",
    re.I,
)
_FURUICHI_ARTICLE_URL = re.compile(
    r"(?:https?://)?(?:www\.)?furu1\.net/news/news_information/([A-Za-z0-9_-]+)",
    re.I,
)
_ACTION_WORDS = (
    "抽選販売",
    "抽選受付",
    "抽選応募",
    "抽選予約を受付",
    "抽選予約開始",
    "購入権抽選",
    "エントリー受付",
    "エントリーを受付",
    "エントリーを開始",
    "エントリー開始",
    "応募受付",
    "受付を開始",
    "受付開始",
    "WEB受付",
    "抽選申込",
    "抽選申込み",
    "抽選申し込み",
    "エントリー受付",
    "エントリーを受付",
    "エントリーを開始",
    "エントリー開始",
)
_LOTTERY_APPLICATION_START = re.compile(
    r"抽選(?:申込(?:み)?|申し込み|応募|予約|販売)(?:受付)?(?:を|が)?(?:開始|スタート)"
)
_CLOSED_OR_RESULT_WORDS = (
    "当選者発表",
    "当選者",
    "当選発表",
    "当選のご案内",
    "抽選当選",
    "当落発表",
    "抽選結果",
    "当選連絡",
    "当選通知",
    "当選メール",
    "当落連絡",
    "当落通知",
    "締切間近",
    "受付終了",
    "受け取り期間",
    "引取期限",
)
_OPEN_APPLICATION_WORDS = (
    "応募条件",
    "応募締切",
    "応募期限",
    "応募期間",
    "受付期間",
    "販売受付期間",
    "受付を開始",
    "受付開始",
    "抽選予約開始",
)
_POSTPONEMENT_WORDS = (
    "抽選販売延期",
    "抽選を延期",
    "抽選延期",
    "受付を延期",
    "受付延期",
    "実施を延期",
    "延期を発表",
    "抽選販売中止",
    "抽選を中止",
    "受付中止",
    "実施を中止",
    "販売見合わせ",
    "受付見合わせ",
    "日程を変更",
    "日程変更",
)
_NON_PRODUCT_HASHTAGS = {
    "ポケカ",
    "ポケカ抽選",
    "ポケモンカード",
    "ポケモンカードゲーム",
    "ワンピカード",
    "ワンピースカード",
    "ワンピースカードゲーム",
    "ONEPIECEカードゲーム",
    "ワンピカード抽選",
    "ドラゴンボールスーパーカードゲーム",
    "フュージョンワールド",
    "DBFW",
    "ドラゴ抽選",
    "遊戯王",
    "遊戯王OCG",
    "遊戯王カード",
    "ロルカナ",
    "ディズニーロルカナ",
    "ディズニー・ロルカナ",
    "抽選",
    "抽選販売",
    "商品情報",
    "販売情報",
    "予約",
    "トレカ",
    "トレカノ",
    "WonderGOO",
    "ワングー",
    "モリロコ",
}
_NON_PRODUCT_LABELS = {re.sub(r"\s+", "", value).casefold() for value in _NON_PRODUCT_HASHTAGS}
_X_EPOCH_MS = 1_288_834_974_657
OcrReader = Callable[[list[str]], str]


def _game_id(text: str) -> str | None:
    folded = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text)).casefold()
    folded = re.sub(r"遊[☆★※]*戯[☆★※]*王", "遊戯王", folded)
    one_piece_words = (
        "ONEPIECEカード",
        "ワンピースカード",
        "ワンピカード",
    )
    if any(word.casefold() in folded for word in one_piece_words):
        return "one_piece_card"
    if any(word.casefold() in folded for word in ("ポケモンカード", "ポケカ")):
        return "pokemon_card"
    dragon_ball_words = (
        "フュージョンワールド",
        "fusionworld",
        "dbfw",
        "ドラゴンボールfw",
    )
    if any(word in folded for word in dragon_ball_words):
        return "dragon_ball_fusion_world"
    yu_gi_oh_words = (
        "遊戯王ocg",
        "遊戯王カード",
        "遊☆戯☆王",
        "遊戯王",
    )
    if any(word in folded for word in yu_gi_oh_words):
        return "yu_gi_oh"
    lorcana_words = (
        "ディズニー・ロルカナ",
        "ディズニーロルカナ",
        "lorcana",
        "ロルカナ",
    )
    if any(word in folded for word in lorcana_words):
        return "lorcana"
    gundam_words = (
        "ガンダムカードゲーム",
        "ガンダムカード",
        "gundamcardgame",
    )
    if any(word in folded for word in gundam_words):
        return "gundam_card"
    return None


def _alert(
    source: SourceConfig,
    url: str,
    page_title: str,
    reason: str,
    summary: str,
    game_id: str | None = None,
) -> Alert:
    return Alert(
        game_id,
        source.id,
        url,
        page_title,
        [word for word in ("抽選", "応募", "受付") if word in summary],
        reason,
        summary,
        None,
        url,
    ).with_fingerprint()


def discover_livepocket_event_urls(
    html: str, url: str, source: SourceConfig, config: Config, limit: int = 12
) -> list[str]:
    """Find BOX lottery detail pages; never interpret list-page event dates."""
    soup = BeautifulSoup(html, "lxml")
    found: list[str] = []
    seen: set[str] = set()
    # 非掲載の抽選は店舗のLivePocket一覧にも出ない。設定した店舗別索引を
    # URL発見だけに使い、日付や商品は必ずリンク先の公式本文で確認する。
    store_index = source.parser_options.get("store_index_url") == url
    if store_index:
        expected = str(source.parser_options.get("retailer_name", ""))
        heading = soup.find("h1")
        def compact(value: str) -> str:
            return re.sub(r"\s+", "", value)
        if not expected or heading is None or compact(expected) not in compact(heading.get_text()):
            raise ValueError("livepocket store index identity missing")
        if soup.select_one("#list") is None:
            raise ValueError("livepocket store index event list missing")
    for anchor in soup.find_all("a", href=True):
        if not isinstance(anchor, Tag):
            continue
        href = str(anchor.get("href"))
        candidate = urljoin(url, href)
        if not re.fullmatch(r"https://(?:t\.)?livepocket\.jp/e/[A-Za-z0-9_-]+", candidate):
            continue
        heading = anchor.find(["h1", "h2", "h3", "h4"])
        anchor_text = (heading or anchor).get_text(" ", strip=True)
        if store_index:
            # 索引の応募リンク自体は「応募ページ」。商品名は同じli内にある。
            row = anchor.find_parent("li")
            if row is None or row.find_parent(id="list") is None:
                continue
            anchor_text = row.get_text(" ", strip=True)
        if "抽選" not in anchor_text and not store_index:
            continue
        game_id = _game_id(anchor_text)
        if not game_id or not source.supports(game_id):
            continue
        # フルコンプのように検索結果の題名が「発売新品商品」のみで、
        # BOX名を個別ページにしか書かない販売者もある。購入権の抽選は
        # 詳細ページまで追い、そこでBOXだけを厳密に選別する。
        has_box_hint = bool(_box_products(anchor_text, game_id, config))
        has_purchase_right_hint = "購入権" in anchor_text or "抽選販売" in anchor_text
        has_only_excluded_hint = (
            any(word in anchor_text for word in config.games[game_id].product_exclude_keywords)
            and not has_box_hint
        )
        if has_only_excluded_hint:
            continue
        if not (has_box_hint or has_purchase_right_hint) or candidate in seen:
            continue
        seen.add(candidate)
        found.append(candidate)
        if len(found) >= limit:
            break
    return found


def is_livepocket_search_page(url: str) -> bool:
    parts = urlsplit(url)
    return "/event/search" in url or (
        parts.netloc == "tcg-chusen.com" and parts.path.startswith("/store/")
    )


def is_livepocket_source(source: SourceConfig | str) -> bool:
    return _livepocket_profile(source) is not None


def is_hobby_station_news_page(source_id: str, url: str) -> bool:
    parts = urlsplit(url)
    host = (parts.hostname or "").casefold().removeprefix("www.")
    return (
        source_id == "livepocket_hobby_station"
        and host == "hbst.net"
        and parts.path.rstrip("/") == "/category/news"
    )


_BOX_CATEGORIES = {
    "pokemon_card": ("強化拡張パック", "ハイクラスパック", "再拡張パック", "拡張パック"),
    "one_piece_card": ("エクストラブースター", "プレミアムブースター", "ブースターパック"),
    "dragon_ball_fusion_world": ("MANGA BOOSTER", "STORY BOOSTER", "ブースターパック"),
    "yu_gi_oh": (
        "ORIGINAL ARTWORK COLLECTION",
        "RARITY COLLECTION",
        "TACTICAL-TRY PACK",
        "REVOLUTION BOOSTER",
        "LIMITED PACK",
        "PREMIUM PACK",
        "スペシャルパック",
        "コンセプトパック",
        "基本パック",
        "ブースターパック",
    ),
    "lorcana": ("ブースターパック",),
    "gundam_card": (
        "エクストラブースターパック",
        "エクストラブースター",
        "ブースターパック",
    ),
}


def _box_products(text: str, game_id: str, config: Config) -> list[tuple[str, str, str]]:
    """Extract only BOX products from a possibly mixed LivePocket sales page."""
    game = config.games[game_id]
    categories = "|".join(map(re.escape, _BOX_CATEGORIES[game_id]))
    found = {key: (name, category, key)
             for name, category, key in additional_tuples(game, text)}
    text = without_additional_contents(game, text)

    quoted_pattern = re.compile(
        rf"(?P<category>{categories})\s*[「『【\"“](?P<title>[^」』】\"”]{{2,100}})[」』】\"”]",
        re.I,
    )
    for match in quoted_pattern.finditer(text):
        category = match.group("category")
        title_text = match.group("title").strip()
        product_name = f"{category}「{title_text}」"
        trailing = text[match.end() : match.end() + 32]
        product_code = next(
            (
                code_match.group("code").upper()
                for pattern in game.product_code_patterns
                if (code_match := re.search(pattern, trailing, re.I))
            ),
            "",
        )
        if product_code:
            product_name += f" [{product_code}]"
        key = canonical_product_key(game, product_name)
        found[key] = (product_name, category, key)

    code_families = {
        "one_piece_card": r"(?:OP|EB|PRB)-\d{2}",
        "dragon_ball_fusion_world": r"(?:FB|SB|ST)\d{2}",
        "gundam_card": r"(?:GD|EB)\d{2}",
    }
    if code_family := code_families.get(game_id):
        code_pattern = re.compile(
            rf"(?P<category>{categories})\s*(?P<title>[^\n。]{{0,100}}?)"
            rf"[【\[](?P<code>{code_family})[】\]]",
            re.I,
        )
        for match in code_pattern.finditer(text):
            category = match.group("category")
            title_text = match.group("title").strip(" 　・:：")
            code = match.group("code").upper()
            product_name = f"{category}「{title_text}」[{code}]"
            found.setdefault(code, (product_name, category, code))

    # 単一商品のページで引用符がない場合だけ、既存の厳格な分類を使う。
    if not found:
        fallback_name = text.splitlines()[0][:120].strip() or "BOX抽選商品"
        classified = classify_product(game, fallback_name, text)
        if classified.is_target:
            found[classified.canonical_product_key] = (
                classified.product_name,
                classified.product_category,
                classified.canonical_product_key,
            )
    return list(found.values())


def _period_label_is_start(compact: str, match: re.Match[str]) -> bool:
    label = compact[match.start() : match.start(1)]
    return label.endswith(("開始", "開始日時"))


def _compact_application_text(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text)
    # Keep a boundary between a slash date and its time: 9/3 17:59 must
    # never collapse into the impossible date 9/31 at 7:59.
    normalized = re.sub(
        r"(\d{1,2}[/.]\d{1,2})\s+(?=\d{1,2}\s*[:時])", r"\1日", normalized,
    )
    # OCR noise such as "7    9月5日" must not become the invalid month 79.
    # Preserve numeric token boundaries while still joining Japanese label gaps.
    return re.sub(
        r"\s+",
        lambda match: " " if (
            normalized[match.start() - 1:match.start()].isdigit()
            and normalized[match.end():match.end() + 1].isdigit()
        ) else "",
        normalized,
    )


def _application_start(
    text: str, base_date: date | None = None, *, include_sales_period: bool = True,
) -> datetime | date | None:
    compact = _compact_application_text(text)
    first_day: date | None = None
    # OCRは元画像と強調画像の結果を連結する。180文字の期間範囲が
    # 次のラベルを含んでも、そのラベルから読み直せるよう重なりを許す。
    for match in re.finditer(rf"(?={_APPLICATION_LABEL.pattern})", compact):
        label = compact[match.start():match.start(1)].rstrip(":：")
        if not include_sales_period and label == "販売期間":
            # 当選者向けの購入期間は、新規の応募受付を証明しない。
            continue
        parsed = parse_period_start(
            match.group(1),
            base_date,
            label_is_start=_period_label_is_start(compact, match),
        )
        value = parsed.value
        if isinstance(value, datetime):
            if first_day is None or value.date() == first_day:
                return value
        elif value and first_day is None:
            first_day = value
    # 元画像のOCRで時刻が欠けても、色を強調した画像の結果に同じ日の
    # 正確な時刻があれば採用する。別日の販売期間には置き換えない。
    if first_day is not None:
        return first_day

    # Official social posts sometimes put the opening date before the action,
    # for example ``8/22より午前10時より ... 抽選申し込みを開始``.  The
    # label-first parser above cannot see that order.  Use the last date before
    # the action so an earlier product release date cannot win by accident.
    normalized = unicodedata.normalize("NFKC", text)
    compact_normalized = re.sub(r"\s+", "", normalized)
    for action in _LOTTERY_APPLICATION_START.finditer(compact_normalized):
        prefix = compact_normalized[max(0, action.start() - 220) : action.start()]
        date_matches = list(
            re.finditer(
                r"(?:(?:20\d{2})[年./])?\d{1,2}[月/.]\d{1,2}日?",
                prefix,
            )
        )
        if not date_matches:
            continue
        # Walk backwards past product release dates and select the closest date
        # whose *own* suffix says ``より/から``.  Some retailers write the
        # otherwise unusual ``8/1日より ... 8月22日発売 ... 抽選申込を開始``;
        # considering only the final date loses the real application start.
        start_match = next(
            (
                candidate
                for candidate in reversed(date_matches)
                # 「10月5日（月）12時より ... 抽選販売を開始」も開始告知。
                # 日付と「より」の間に曜日・時刻があっても読み落とさない。
                # 「発売」「結果発表」の日付は、従来どおり対象にしない。
                if re.match(
                    r"(?:日)?(?:\([月火水木金土日]\))?"
                    r"(?:(?:午前|午後|正午|昼)?\d{1,2}"
                    r"(?:時(?:\d{1,2}分)?|:\d{2}))?(?:より|から)",
                    prefix[candidate.end() :],
                )
            ),
            None,
        )
        if start_match is None:
            continue
        scope = prefix[start_match.start() :]
        start_value = parse_first_datetime(scope, base_date).value
        if not start_value:
            continue
        if isinstance(start_value, datetime):
            return start_value
        time_match = re.search(
            r"(?:(午前|午後|正午|昼))?(\d{1,2})時(?:(\d{1,2})分)?",
            scope,
        )
        if not time_match:
            return start_value
        marker, raw_hour, raw_minute = time_match.groups()
        hour = int(raw_hour)
        if marker == "午前" and hour == 12:
            hour = 0
        elif marker == "午後" and hour < 12:
            hour += 12
        elif marker in {"正午", "昼"}:
            hour = 12
        return datetime(
            start_value.year,
            start_value.month,
            start_value.day,
            hour,
            int(raw_minute or 0),
            tzinfo=ZoneInfo("Asia/Tokyo"),
        )
    return None


def _application_deadline(
    text: str,
    base_date: date | None = None,
) -> datetime | date | None:
    """Read an application closing date without treating it as a start date."""

    compact = _compact_application_text(text)
    # A reminder's "today" refers to the post date, not the monitoring date.
    # Do not use it when the same post announces a new application window.
    if base_date and not any(word in compact for word in _OPEN_APPLICATION_WORDS) and re.search(
        r"抽選(?:申込|応募|受付).{0,12}(?:本日|今日)(?:で|が|は)?締(?:め)?切", compact,
    ):
        return base_date
    # Grand-opening notices can publish two in-store draw days before the
    # product names. Validate the event dates before reporting missing products.
    event = re.search(
        r"(?P<first>\d{1,2}[月/]\d{1,2}日?)[・、,]"
        r"(?P<last>\d{1,2}[月/]\d{1,2}日?)(?:の)?[2２二]日間"
        r".{0,100}店頭抽選販売", compact,
    )
    if event and not any(word in compact for word in _OPEN_APPLICATION_WORDS):
        first = parse_first_datetime(event.group("first"), base_date).value
        first_date = first.date() if isinstance(first, datetime) else first
        last = parse_first_datetime(event.group("last"), first_date).value
        if first_date and last:
            last_date = last.date() if isinstance(last, datetime) else last
            if 0 <= (last_date - first_date).days <= 1:
                return last
    # 店舗の告知は「10/27 応募締切」の順も多い。先にこれを拾わないと、
    # 後続の「10/28 抽選発表」を応募期限として誤読したり期限を失ったりする。
    preceding_deadline = re.search(
        r"(?P<date>(?:(?:20\d{2})[/.年])?\d{1,2}[/.月]\d{1,2}日?"
        r"(?:[（(][月火水木金土日][）)])?(?:\d{1,2}[:：]\d{2}|\d{1,2}時(?:\d{1,2}分)?)?)"
        r"(?:まで)?[【（(:：]*"
        r"(?:応募|受付|申込(?:み)?|申し込み)(?:締め?切り?|締切|期限)", compact,
    )
    if preceding_deadline:
        return parse_first_datetime(preceding_deadline["date"], base_date).value
    for marker in (
        "応募締切",
        "受付締切",
        "申込締切",
        "申し込み締切",
        "応募期限",
        "受付期限",
        "申込期限",
    ):
        if (index := compact.find(marker)) < 0:
            continue
        parsed = parse_first_datetime(
            compact[index + len(marker) : index + len(marker) + 100],
            base_date,
        ).value
        if parsed:
            return parsed

    # ``応募期間 本日から8月22日まで`` has no parseable start, but its
    # deadline is still exact and is essential when a delayed search result is
    # evaluated after the campaign has closed.
    date_token = re.compile(
        r"(?:(?:20\d{2})[/.年])?\d{1,2}[/.月]\d{1,2}日?"
        r"(?:[()][月火水木金土日][()])?"
        r"(?:\s*(?:(?:午前|午後|正午|昼))?\s*\d{1,2}時(?:\d{1,2}分?)?)?"
        r"(?:\s*\d{1,2}[:：]\d{2})?"
    )
    for match in _APPLICATION_LABEL.finditer(compact):
        scope = re.split(
            r"当選(?:発表|連絡|通知)|(?:ご)?購入期間|引[き]?渡し期間|販売期間",
            match.group(1), maxsplit=1,
        )[0]
        until = scope.find("まで")
        if until < 0:
            # A labelled range need not end with まで. Never borrow a date
            # from a later winner/purchase section of an OCR poster.
            candidates = list(date_token.finditer(scope))
            if len(candidates) >= 2 and re.search(
                r"[~〜～]|から", scope[candidates[0].end():candidates[1].start()],
            ):
                parsed = parse_first_datetime(candidates[1].group(), base_date).value
                if parsed:
                    return parsed
            continue
        candidates = list(date_token.finditer(scope[:until]))
        if not candidates:
            continue
        # 「10月5日12時〜 一人1点まで」の個数制限は締切ではない。
        # 終了日が書かれていない開始告知を、その日の終了扱いにしない。
        suffix = scope[candidates[-1].end():until]
        if len(candidates) == 1 and re.search(
            r"[~〜～]|から|(?:一人|1人|点|個|口|回|BOX|ボックス)", suffix, re.I,
        ):
            continue
        parsed = parse_first_datetime(candidates[-1].group(), base_date).value
        if parsed:
            return parsed
    return None


def _detection_fallback_is_fresh(
    source: SourceConfig,
    config: Config,
    posted_on: date,
    detected_on: date,
) -> bool:
    """Bound guessed starts to newly published social posts.

    A source can opt into a longer window for a known, store-specific format;
    exact starts and deadlines are still parsed independently.
    """

    source = source_with_runtime_parser_profile(source)
    raw_limit = source.parser_options.get(
        "detection_fallback_max_age_days",
        config.system.get("detection_fallback_max_age_days", 7),
    )
    try:
        limit = int(raw_limit)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"bad detection_fallback_max_age_days: {source.id}") from exc
    if limit < 0:
        raise ValueError(f"bad detection_fallback_max_age_days: {source.id}")
    age = (detected_on - posted_on).days
    return 0 <= age <= limit


def _official_sale_start(
    text: str,
    base_date: date,
) -> datetime | date | None:
    """Read a date immediately before an official ``予約開始`` label.

    Product announcements commonly put the release date first and the order
    date on the next sentence (for example ``7/17発売。このあと6/25 0:00から
    予約開始``).  Scope parsing to the final sentence/cue so the release date
    cannot become the sale date.
    """

    normalized = unicodedata.normalize("NFKC", text)
    # 検索の強調タグで「予約 開始」のように空白が挟まっても読む。
    normalized = re.sub(r"予約\s*(?:受付\s*)?", "予約", normalized)
    for match in re.finditer(
        r"(?:予約|販売|再販)(?:を)?(?:開始|スタート)",
        normalized,
    ):
        prefix = normalized[: match.start()]
        scope_start = max(
            (prefix.rfind(marker) + len(marker) for marker in ("\n", "。", "!", "！")),
            default=0,
        )
        cue_start = max(
            (prefix.rfind(marker) for marker in ("このあと", "本日", "明日")),
            default=-1,
        )
        if cue_start >= scope_start:
            scope_start = cue_start
        # Yahooは改行を空白にする。「10/16発売予定 ... 9/24から予約開始」
        # を1文として受けても、発売日より後の予約日だけを候補にする。
        release_end = prefix.rfind("発売")
        if release_end >= scope_start:
            scope_start = release_end + len("発売")
        if parsed := parse_period_start(prefix[scope_start:], base_date).value:
            return parsed
        if re.search(r"本日(?:から|より)?$", prefix[scope_start:].strip()):
            return base_date
    return None


def _lorcana_sale_product(
    text: str, known_release: Release | None,
) -> tuple[str, str] | None:
    """メーカーの予約告知からBOX名を読む。告知の見出しを商品名にしない。"""
    if known_release and known_release.game_id == "lorcana":
        return known_release.product_name, known_release.product_category
    # 「お知らせ💌」等の【見出し】は候補にせず、商品に使われる「」を読む。
    compact = re.sub(r"\s+", "", text)
    if not any(word in compact for word in ("ブースターパック", "BOX", "ボックス")):
        return None
    for value in re.findall(r"[「『]([^」』]{2,100})[」』]", text):
        name = value.strip()
        if not is_provisional_product_name(name):
            return f"ブースターパック「{name}」", "ブースターパック"
    return None


def _notice_range_scope(text: str) -> str | None:
    """Return a loose OCR notice scope only when it contains a period marker."""
    compact = re.sub(r"\s+", "", text)
    match = re.search(r"抽選販売のお知らせ[：:]?(.{0,180})", compact)
    if match and any(marker in match.group(1) for marker in ("まで", "～", "〜")):
        return match.group(1)
    # アプリ画面の青い「応募期間」見出しがOCRで消えても、同じ画像に
    # 「抽選販売受付」と開始・終了を含む独立した行が残ることがある。
    # 発売日を拾わず、当選発表・当選者の販売期間より前の範囲だけを見る。
    if "抽選販売受付" not in compact:
        return None
    # 通常画像と濃淡補正画像の認識結果が連結される。前の画像にある
    # 「抽選結果」で、後の画像の応募期間まで切り落とさない。
    ranges: set[str] = set()
    for scope in re.split(r"抽選\s*販売\s*受付", text)[1:]:
        scope = re.split(r"当選者販売期間|購入期間|当選発表|抽選結果", scope, maxsplit=1)[0]
        ranges.update(re.sub(r"\s+", "", line) for line in scope.splitlines() if (
            "まで" in line and any(marker in line for marker in ("から", "～", "〜"))
            and len(re.findall(r"\d{1,2}[月/]\d{1,2}日?", line)) >= 2
            and not any(marker in line for marker in ("発売", "販売期間", "購入期間"))
        ))
    return next(iter(ranges)) if len(ranges) == 1 else None


def _notice_range_start(text: str, base_date: date | None = None) -> datetime | date | None:
    """Parse image notices where OCR lost the explicit application-period label."""
    scope = _notice_range_scope(text)
    if not scope:
        return None
    return parse_period_start(scope, base_date).value


def _deadline_only_application_period(text: str) -> bool:
    """Detect an application label or loose notice that publishes only its deadline."""
    compact = re.sub(r"\s+", "", text)
    for match in _APPLICATION_LABEL.finditer(compact):
        if period_is_deadline_only(
            match.group(1),
            label_is_start=_period_label_is_start(compact, match),
        ):
            return True
    scope = _notice_range_scope(text)
    return bool(scope and period_is_deadline_only(scope))


def parse_livepocket_event(
    html: str, url: str, source: SourceConfig, config: Config
) -> tuple[list[LotteryCase], list[Release], list[Alert]]:
    soup = BeautifulSoup(html, "lxml")
    heading = soup.find("h1")
    page_title = heading.get_text(" ", strip=True) if heading else title(html) or source.name
    text = visible_text(html)
    expected_store = source.parser_options.get("required_store_name")
    if isinstance(expected_store, str) and re.sub(r"\s+", "", expected_store) not in re.sub(
        r"\s+", "", text,
    ):
        raise ValueError("livepocket official event store identity missing")
    game_id = _game_id(f"{page_title} {text}")
    if not game_id or not source.supports(game_id):
        return [], [], []
    # 新LivePocketのナビには「デッキ」等の別商品名もあるため、商品情報欄を使う。
    detail = soup.select_one("#detail")
    product_text = detail.get_text(" ", strip=True) if detail else text
    named = re.search(r"商品名[：:]\s*[「『](.+?)[」』]", product_text)
    product_title = named.group(1).strip() if named else page_title
    if game_id == "one_piece_card":
        product_title = re.sub(r"\b(OP|EB|PRB)(\d{2})\b", r"\1-\2", product_title)
    products = _box_products(f"{product_title}\n{product_text}", game_id, config)
    if not products:
        return [], [], []
    start_at = _application_start(text)
    if not start_at:
        return (
            [],
            [],
            [
                _alert(
                    source,
                    url,
                    page_title,
                    "livepocket_application_period_missing",
                    "BOX抽選の個別ページだが応募期間・販売受付期間を解析できません",
                    game_id,
                )
            ],
        )
    profile = _livepocket_profile(source)
    if profile is None:
        raise ValueError(f"livepocket parser profile is missing: {source.id}")
    retailer_id, retailer_name = profile
    if outside_store_scope(config, retailer_id, text, source.id, url):
        return [], [], []
    start_day = start_at.date() if isinstance(start_at, datetime) else start_at
    end_at = _application_deadline(text, start_day)
    cases = [
        LotteryCase(
            game_id,
            retailer_id,
            retailer_name,
            product_name,
            product_category,
            product_key,
            start_at,
            url,
            url,
            source.source_tier,
            "livepocket_detail_application_period",
            "high",
            end_at=end_at,
        ).with_id()
        for product_name, product_category, product_key in products
    ]
    return cases, [], []


def parse_curated_store_campaign(
    html: str, url: str, source: SourceConfig, config: Config
) -> tuple[list[LotteryCase], list[Release], list[Alert]]:
    """Parse a narrowly configured store campaign from a secondary roundup.

    Every store name, account URL, section marker, and product identifier comes
    from the runtime configuration.  The generic parser therefore exposes
    the validation method without revealing which local campaign it protects.
    """

    options = source.parser_options
    required_strings = (
        "official_status_url",
        "section_start_marker",
        "section_end_marker",
        "game_id",
        "retailer_id",
        "retailer_name",
        "product_name",
        "product_category",
        "canonical_product_key",
    )
    missing = [
        name
        for name in required_strings
        if not isinstance(options.get(name), str) or not str(options[name]).strip()
    ]
    if missing:
        raise ValueError(
            f"curated campaign parser options are missing: {source.id}:" + ",".join(missing)
        )
    official_status_url = str(options["official_status_url"])
    game_id = str(options["game_id"])
    required_markers = _string_list_option(source, "required_product_markers")

    soup = BeautifulSoup(html, "lxml")
    has_official_status = any(
        isinstance(anchor, Tag)
        and str(anchor.get("href", "")).split("?", 1)[0].rstrip("/")
        == official_status_url.rstrip("/")
        for anchor in soup.find_all("a", href=True)
    )
    page_title = title(html) or source.name
    text = visible_text(html)
    if not has_official_status:
        return (
            [],
            [],
            [
                _alert(
                    source,
                    url,
                    page_title,
                    "curated_campaign_official_status_missing",
                    "補完記事から設定済み店舗の公式投稿リンクが消えました",
                    game_id,
                )
            ],
        )

    section_match = re.search(
        re.escape(str(options["section_start_marker"]))
        + r"(?P<section>.{0,2000}?)"
        + re.escape(str(options["section_end_marker"])),
        text,
        re.S,
    )
    section = section_match.group("section") if section_match else ""
    period_label = str(options.get("application_period_label") or "応募期間")
    period_match = re.search(
        re.escape(period_label) + r"[：:]?\s*(?P<start>20\d{2}年\d{1,2}月\d{1,2}日"
        r"(?:\([^)]*\))?)(?:\s*)[～〜~](?:\s*)"
        r"(?P<end>(?:20\d{2}年)?\d{1,2}月\d{1,2}日(?:\([^)]*\))?)",
        section,
    )
    product_evidence = f"{page_title} {text}"
    if not period_match or any(
        marker.casefold() not in product_evidence.casefold() for marker in required_markers
    ):
        return (
            [],
            [],
            [
                _alert(
                    source,
                    url,
                    page_title,
                    "curated_campaign_fields_missing",
                    "設定済み店舗の対象BOXまたは応募期間を解析できません",
                    game_id,
                )
            ],
        )

    start_at = parse_first_datetime(period_match.group("start")).value
    start_date = start_at.date() if isinstance(start_at, datetime) else start_at
    end_at = parse_first_datetime(period_match.group("end"), start_date).value
    if start_at is None or end_at is None:
        return (
            [],
            [],
            [
                _alert(
                    source,
                    url,
                    page_title,
                    "curated_campaign_application_period_invalid",
                    "設定済み店舗の応募期間を日付へ変換できません",
                    game_id,
                )
            ],
        )

    case = LotteryCase(
        game_id=game_id,
        retailer_id=str(options["retailer_id"]),
        retailer_name=str(options["retailer_name"]),
        product_name=str(options["product_name"]),
        product_category=str(options["product_category"]),
        canonical_product_key=str(options["canonical_product_key"]),
        start_at=start_at,
        end_at=end_at,
        official_url=official_status_url,
        source_url=url,
        source_tier=source.source_tier,
        extraction_method="secondary_roundup_store_scoped_period",
        confidence="medium",
        result_at=(published_result_date(section, start_at, end_at)
                   if options["retailer_id"] == "kojima" else None),
    ).with_id()
    return [case], [], []


def parse_hobby_station_news(
    html: str, url: str, source: SourceConfig, config: Config
) -> tuple[list[LotteryCase], list[Release], list[Alert]]:
    """Parse each official Hobby Station lottery block without relying on LivePocket search."""
    soup = BeautifulSoup(html, "lxml")
    cases: list[LotteryCase] = []
    alerts: list[Alert] = []
    seen_urls: set[str] = set()
    for anchor in soup.find_all("a", href=True):
        if not isinstance(anchor, Tag):
            continue
        event_url = urljoin(url, str(anchor.get("href")))
        if not re.fullmatch(r"https://(?:t\.)?livepocket\.jp/e/[A-Za-z0-9_-]+", event_url):
            continue
        if event_url in seen_urls:
            continue
        seen_urls.add(event_url)
        block = anchor.find_parent("p")
        if not isinstance(block, Tag):
            continue
        block_text = block.get_text(" ", strip=True)
        if "抽選" not in block_text or "応募期間" not in block_text:
            continue
        game_id = _game_id(block_text)
        if not game_id or not source.supports(game_id):
            continue
        products = _box_products(block_text, game_id, config)
        if not products:
            continue
        start_at = _application_start(block_text)
        page_title = block_text[:120] or source.name
        if not start_at:
            alerts.append(
                _alert(
                    source,
                    event_url,
                    page_title,
                    "hobby_station_application_period_missing",
                    "ホビステ公式ニュースのBOX抽選だが応募期間を解析できません",
                    game_id,
                )
            )
            continue
        profile = _livepocket_profile(source)
        if profile is None:
            raise ValueError(f"livepocket parser profile is missing: {source.id}")
        retailer_id, retailer_name = profile
        cases.extend(
            LotteryCase(
                game_id,
                retailer_id,
                retailer_name,
                product_name,
                product_category,
                product_key,
                start_at,
                event_url,
                url,
                SourceTier.OFFICIAL,
                "hobby_station_official_application_period",
                "high",
            ).with_id()
            for product_name, product_category, product_key in products
        )
    return cases, [], alerts


def parse_hobby_station_source(
    html: str, url: str, source: SourceConfig, config: Config
) -> tuple[list[LotteryCase], list[Release], list[Alert]]:
    if is_hobby_station_news_page(source.id, url):
        return parse_hobby_station_news(html, url, source, config)
    return parse_livepocket_event(html, url, source, config)


def _inside_quoted_tweet(node: Tag) -> bool:
    # 引用先は別の投稿。本文、添付画像、応募リンクを外側の募集へ混ぜない。
    # Yahooのクラス末尾は変動するので、安定した部品名だけを判定する。
    return any(
        isinstance(parent, Tag)
        and "QuotedTweet_" in str(parent.get("class") or "")
        for parent in (node, *node.parents)
    )


def _tweet_container(status_anchor: Tag) -> Tag | None:
    if _inside_quoted_tweet(status_anchor):
        return None
    fallback: Tag | None = None
    for parent in status_anchor.parents:
        if not isinstance(parent, Tag):
            continue
        # X's official oEmbed endpoint returns a blockquote rather than the
        # div-based Yahoo/Twstalker markup used by the ordinary discovery path.
        if parent.name == "item":
            return parent
        if parent.name in {"blockquote", "article"} and parent.find("p"):
            return parent
        if parent.name != "div":
            continue
        class_attr = parent.get("class")
        classes = (
            " ".join(str(value) for value in class_attr)
            if isinstance(class_attr, list)
            else str(class_attr or "")
        )
        if "Tweet_TweetContainer" in classes:
            return parent
        if "activity-posts" in classes.split():
            return parent
        if fallback is None and parent.find("p") and parent.find("time"):
            fallback = parent
    return fallback


def _tweet_body(container: Tag) -> str:
    def is_body_class(value: str | list[str] | None) -> bool:
        classes = value if isinstance(value, list) else [value or ""]
        return "Tweet_body" in " ".join(classes)

    if container.name == "item":
        parts = [
            node.get_text(" ", strip=True)
            for node in container.find_all(["title", "description"], recursive=False)
        ]
        return " ".join(part for part in parts if part)

    mirror_body = container.select_one(".activity-descp > p")
    body = mirror_body or container.find(
        "p",
        class_=is_body_class,
    )
    if body is not None:
        return body.get_text(" ", strip=True)
    # 本文のクラス名が変わった場合も、引用先の店舗名や商品を本文に足さない。
    # 元のDOMは画像・リンク取得でも使うので、削除はコピー内だけで行う。
    own = BeautifulSoup(str(container), "lxml")
    for quoted in own.select('[class*="QuotedTweet_QuotedTweet"]'):
        quoted.decompose()
    return own.get_text(" ", strip=True)


def _status_parts(href: str, expected_account: str) -> tuple[str, str] | None:
    """Accept only the configured official account on X or its profile mirror."""
    match = _X_STATUS_URL.match(href) or _MIRROR_STATUS_URL.match(href)
    if not match or match.group(1).casefold() != expected_account.casefold():
        return None
    return match.group(1), match.group(2)


def _official_status_url(account: str, status_id: str) -> str:
    return f"https://x.com/{account}/status/{status_id}"


def _social_status_containers(
    html: str,
    url: str,
    account: str,
) -> list[tuple[str, Tag]]:
    """Return official status containers from Yahoo, mirrors, or Bing RSS."""

    parts = urlsplit(url)
    is_rss = (
        parts.netloc.casefold().removeprefix("www.") == "bing.com"
        and "format=rss" in parts.query.casefold()
    )
    soup = BeautifulSoup(html, "xml" if is_rss else "lxml")
    records: list[tuple[str, Tag]] = []
    for anchor in soup.find_all("a", href=True):
        href = str(anchor.get("href") or "")
        if _status_parts(href, account) and (container := _tweet_container(anchor)):
            records.append((href, container))
    if is_rss:
        for item in soup.find_all("item"):
            link = item.find("link")
            href = link.get_text(strip=True) if link else ""
            if _status_parts(href, account):
                records.append((href, item))
    return records


def _known_release_for_text(
    text: str,
    source: SourceConfig,
    known_releases: list[Release] | None,
) -> Release | None:
    """Infer an image-only post's game from the already fetched official catalog."""
    if not known_releases:
        return None
    folded = re.sub(
        r"[^0-9A-Za-zぁ-んァ-ヶ一-龠ー]+",
        "",
        unicodedata.normalize("NFKC", text),
    ).casefold()
    def matching_token(value: str, game_id: str) -> str:
        token = release_title_token(value)
        if game_id == "one_piece_card":
            # 公式カタログの「ONE PIECE Heroines Edition vol.2」に対し、
            # 店舗は作品名を省く。照合時だけ補正し、保存済みの商品IDは変えない。
            token = token.removeprefix("onepiece")
        if game_id == "lorcana":
            # 公式投稿の「ハイぺリア」と商品ページの「ハイペリア」は同じ商品。
            token = "".join(chr(ord(c) + 0x60) if "ぁ" <= c <= "ゖ" else c for c in token)
        return token

    lorcana_folded = "".join(
        chr(ord(c) + 0x60) if "ぁ" <= c <= "ゖ" else c for c in folded
    )
    matches = [
        release
        for release in known_releases
        if source.supports(release.game_id)
        and len(matching_token(release.product_name, release.game_id)) >= 3
        and matching_token(release.product_name, release.game_id) in (
            lorcana_folded if release.game_id == "lorcana" else folded
        )
    ]
    return max(matches, key=lambda item: len(release_title_token(item.product_name)), default=None)


def _product_from_tweet(
    container: Tag, text: str, game_id: str,
    exclude_keywords: list[str] | None = None,
) -> tuple[str, str] | None:
    category_map = {
        "pokemon_card": (
            "強化拡張パック",
            "ハイクラスパック",
            "再拡張パック",
            "拡張パック",
        ),
        "one_piece_card": (
            "エクストラブースター",
            "プレミアムブースター",
            "ブースターパック",
        ),
        "dragon_ball_fusion_world": (
            "MANGA BOOSTER",
            "STORY BOOSTER",
            "ブースターパック",
        ),
        "yu_gi_oh": (
            "ORIGINAL ARTWORK COLLECTION",
            "RARITY COLLECTION",
            "TACTICAL-TRY PACK",
            "REVOLUTION BOOSTER",
            "LIMITED PACK",
            "PREMIUM PACK",
            "スペシャルパック",
            "コンセプトパック",
            "基本パック",
            "ブースターパック",
        ),
        "lorcana": ("ブースターパック",),
        "gundam_card": (
            "エクストラブースターパック",
            "エクストラブースター",
            "ブースターパック",
        ),
    }
    categories = category_map[game_id]
    # Yahooの強調タグ境界では「抽選 販売」のように語中へ表示用空白が
    # 入る。すべての日本語を結合するとOCRの改行まで消えるため、解析の
    # 区切りに使う語だけを限定して正規化する。
    matching_text = re.sub(r"抽選[ \t\u3000]+販売", "抽選販売", text)
    matching_text = re.sub(r"抽選[ \t\u3000]+受付", "抽選受付", matching_text)
    matching_text = matching_text.replace("拡張バック", "拡張パック")
    matching_text = re.sub(r"(?i)\b30th\s+CEREBRATION\b", "30th CELEBRATION", matching_text)
    category = next((value for value in categories if value in matching_text), "")
    code_patterns = {
        "one_piece_card": r"\b(?:OP|EB|PRB)-\d{2}\b",
        "dragon_ball_fusion_world": r"\b(?:FB|SB|ST)\d{2}\b",
        "gundam_card": r"\b(?:GD|EB)\d{2}\b",
    }
    product_code = (
        re.search(code_pattern, matching_text, re.I)
        if (code_pattern := code_patterns.get(game_id))
        else None
    )
    product_name = ""
    # 商品名の外側の「」に含まれる商品コード【EB-05】も最後まで読む。
    quote_pattern = r"[「『【《](?:#)?((?:【[^】]{1,40}】|[^「『【《」』】》]){2,100})[」』】》]"
    category_pattern = "|".join(map(re.escape, categories))
    # 商品カテゴリーに直接続く名前を優先。先にデッキ商品が並ぶ混在投稿でも
    # 無関係な先頭の括弧を拡張パック名にしない。
    qualified = re.findall(rf"(?:{category_pattern})\s*{quote_pattern}", matching_text)
    for candidate in [*qualified, *re.findall(quote_pattern, matching_text)]:
        cleaned = candidate.strip(" #　")
        compact_candidate = re.sub(r"\s+", "", cleaned).casefold()
        if (
            cleaned
            and compact_candidate not in _NON_PRODUCT_LABELS
            and not is_provisional_product_name(cleaned)
            and not any(word in cleaned for word in (exclude_keywords or []))
        ):
            product_name = cleaned
            break
    if not product_name and category:
        trailing_matches = re.finditer(
            rf"{re.escape(category)}\s*[「『【]?\s*(?:#)?(.{{2,60}}?)"
            r"(?=(?:の|を)?\s*(?:抽選販売|抽選受付|抽選応募|受付期間|申し込み|申込み)"
            r"|詳細は|[。\n])",
            matching_text,
        )
        for trailing in trailing_matches:
            candidate = trailing.group(1).strip(" 「『【」』】#　")
            if (
                not is_provisional_product_name(candidate)
                and not any(word in candidate for word in (exclude_keywords or []))
            ):
                product_name = candidate
                break
    if not product_name:
        for anchor in container.find_all("a"):
            if _inside_quoted_tweet(anchor):
                continue
            href = str(anchor.get("href") or "")
            if not href.startswith("/realtime/search?p=%23"):
                continue
            hashtag = anchor.get_text(" ", strip=True).lstrip("#").strip()
            if (
                hashtag and hashtag not in _NON_PRODUCT_HASHTAGS and len(hashtag) >= 3
                and not is_provisional_product_name(hashtag)
                and not any(word in hashtag for word in (exclude_keywords or []))
            ):
                product_name = hashtag
                break
    if not product_name and product_code:
        product_name = product_code.group(0).upper()
    if not product_name:
        if category:
            product_name = f"{category}（商品名は画像参照）"
        elif re.search(r"(?i)\b1?BOX\b", text):
            product_name = "BOX（商品名は画像参照）"
        else:
            return None
    if category and category not in product_name:
        product_name = f"{category}「{product_name}」"
    if product_code and product_code.group(0).upper() not in product_name:
        product_name += f" [{product_code.group(0).upper()}]"
    return product_name, category or "BOX（投稿記載から推定）"


def _application_url(container: Tag, status_url: str, ocr_text: str = "") -> str:
    # Yahoo often leaves the real destination in an anchor label/title while
    # keeping t.co in href.  Recover durable official URLs before falling back
    # to the short link so Amazon ASINs and Furuichi articles deduplicate across
    # independent social and official discovery paths.
    for anchor in container.find_all("a", href=True):
        if _inside_quoted_tweet(anchor):
            continue
        values = [
            str(anchor.get("href") or ""),
            anchor.get_text(" ", strip=True),
            str(anchor.get("title") or ""),
            str(anchor.get("data-url") or ""),
            str(anchor.get("data-expanded-url") or ""),
        ]
        candidate_text = " ".join(values)
        if match := re.search(
            r"(?<![A-Za-z0-9_.-])(?:https?://)?edion-cp\.com/[A-Za-z0-9_-]+/?",
            candidate_text,
        ):
            return "https://" + match.group(0).removeprefix("https://").removeprefix("http://")
        if match := _AMAZON_PRODUCT_URL.search(candidate_text):
            return f"https://www.amazon.co.jp/dp/{match.group(1).upper()}"
        if match := _FURUICHI_ARTICLE_URL.search(candidate_text):
            return "https://www.furu1.net/news/news_information/" + match.group(1)
        if match := re.search(
            r"https://takaratomymall\.jp/shop/g/g[A-Za-z0-9_-]+/?", candidate_text,
        ):
            return match.group(0)
        if match := re.search(
            r"(?<![A-Za-z0-9_.-])(?:https?://)?p-bandai\.jp/item/item-\d+/?",
            candidate_text,
        ):
            return "https://" + match.group(0).removeprefix("https://").removeprefix("http://")
        if match := re.search(
            r"(?:https?://)?(?:www\.)?konamistyle\.jp/products/detail\.php\?product_id=\d+",
            candidate_text,
        ):
            return "https://www.konamistyle.jp/" + match.group(0).split("konamistyle.jp/", 1)[1]
        if match := re.search(
            r"(?:https?://)?(?:www\.)?pokemoncenter-online\.com/\d{13}\.html",
            candidate_text,
        ):
            return "https://www.pokemoncenter-online.com/" + match.group(0).rsplit("/", 1)[1]
        if match := re.search(
            r"https://(?:t\.)?livepocket\.jp/e/[A-Za-z0-9_-]+", candidate_text,
        ):
            # 応募先として通知するだけで、LivePocketの取得は行わない。
            return match.group(0)
    # ポスターだけに書かれた公式応募URLも、認識した文字から保存する。
    if match := re.search(r"https://edion-cp\.com/[A-Za-z0-9_-]+/?", ocr_text):
        return match.group(0)
    if match := re.search(r"https://p-bandai\.jp/item/item-\d+/?", ocr_text):
        return match.group(0)
    for anchor in container.find_all("a", href=True):
        if _inside_quoted_tweet(anchor):
            continue
        href = str(anchor.get("href"))
        label = anchor.get_text(" ", strip=True)
        if href.startswith("https://t.co/") and not label.startswith("pic.x.com"):
            return href
    return status_url


def _tweet_image_urls(container: Tag) -> list[str]:
    urls: list[str] = []
    for image in container.find_all("img", src=True):
        src = str(image.get("src") or "")
        if _inside_quoted_tweet(image) or "/profile_images/" in src or any(
            isinstance(parent, Tag)
            and "Tweet_icon" in str(parent.get("class") or "")
            for parent in (image, *image.parents)
        ):
            continue  # 投稿者アイコンも応募案内の画像ではない。
        parts = urlsplit(src)
        if (
            parts.scheme == "https"
            and parts.netloc
            in {
                "rts-pctr.c.yimg.jp",
                "pbs.twimg.com",
            }
            and src not in urls
        ):
            urls.append(src)
    # A direct X media URL is longer-lived than Yahoo's temporary image proxy.
    # Keep both as fallbacks, but try the durable source first when available.
    urls.sort(key=lambda value: urlsplit(value).netloc != "pbs.twimg.com")
    return urls[:4]


def _post_date(status_id: str, timezone: str) -> date:
    timestamp_ms = (int(status_id) >> 22) + _X_EPOCH_MS
    return datetime.fromtimestamp(timestamp_ms / 1000, ZoneInfo(timezone)).date()


def _official_oembed_markup(raw: str, url: str, expected_account: str) -> str:
    """Extract and verify an official X post returned by Twitter oEmbed."""

    if urlsplit(url).netloc.casefold() not in {"publish.twitter.com", "publish.x.com"}:
        return raw
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError("X oEmbed response is not valid JSON") from exc
    if not isinstance(payload, dict):
        raise ValueError("X oEmbed response is not an object")
    status = _status_parts(str(payload.get("url") or ""), expected_account)
    author_url = str(payload.get("author_url") or "")
    author_path = urlsplit(author_url).path.strip("/").casefold()
    embedded_html = payload.get("html")
    if not status or author_path != expected_account.casefold():
        raise ValueError("X oEmbed response belongs to a different account")
    if not isinstance(embedded_html, str) or not embedded_html.strip():
        raise ValueError("X oEmbed response does not contain post markup")
    return embedded_html


def is_yahoo_realtime_source(source: SourceConfig | str) -> bool:
    return _yahoo_profile(source) is not None


def yahoo_realtime_page_loaded(
    html: str,
    source: SourceConfig | str,
    url: str = "",
) -> bool:
    """Confirm that Yahoo returned a parseable result or an explicit empty result."""

    if yahoo_realtime_has_matching_status(html, source, url):
        return True
    if not is_yahoo_realtime_source(source):
        return False
    soup = BeautifulSoup(html, "lxml")
    text = soup.get_text(" ", strip=True)
    return any(
        marker in text
        for marker in (
            "一致する情報は見つかりませんでした",
            "検索結果はありません",
        )
    )


def yahoo_realtime_has_matching_status(
    html: str,
    source: SourceConfig | str,
    url: str = "",
) -> bool:
    """Return whether a Yahoo or mirror page contains the configured account."""

    profile = _yahoo_profile(source)
    if profile is None:
        return False
    account, _, _ = profile
    parse_url = (
        url
        if url
        else "https://www.bing.com/search?format=rss"
        if "<rss" in html[:500].casefold()
        else ""
    )
    return bool(_social_status_containers(html, parse_url, account))


def yahoo_repair_discovery_urls(
    source: SourceConfig | str,
    seen_cases: object,
    *,
    limit: int = 5,
) -> list[str]:
    """Revisit only prior Yahoo cases whose provisional product name needs repair."""
    profile = _yahoo_profile(source)
    if profile is None or not isinstance(seen_cases, dict):
        return []
    account, retailer_id, _ = profile
    status_ids: set[str] = set()
    for raw_record in seen_cases.values():
        if not isinstance(raw_record, dict) or raw_record.get("retailer_id") != retailer_id:
            continue
        product_name = str(raw_record.get("product_name") or "")
        if not is_provisional_product_name(product_name):
            continue
        status = _status_parts(str(raw_record.get("source_url") or ""), account)
        if status:
            status_ids.add(status[1])
    newest = sorted(status_ids, key=int, reverse=True)[:limit]
    return [
        (
            "https://search.yahoo.co.jp/realtime/search/tweet/"
            f"{status_id}?detail=1&ifr=tl_twdtl&rkf=1"
        )
        for status_id in newest
    ]


def _record_ocr_pending(
    pending: dict[str, object] | None,
    status_url: str,
    source: SourceConfig,
    retailer_name: str,
    error: str,
    attempt_token: str | None,
) -> int:
    if pending is None:
        return 1
    previous = pending.get(status_url)
    previous_record = previous if isinstance(previous, dict) else {}
    previous_attempts = int(previous_record.get("attempts", 0))
    attempts = (
        previous_attempts
        if attempt_token and previous_record.get("last_attempt_token") == attempt_token
        else previous_attempts + 1
    )
    now = datetime.now(UTC).isoformat()
    pending[status_url] = {
        "source_id": source.id,
        "retailer_name": retailer_name,
        "status_url": status_url,
        "attempts": attempts,
        "first_seen_at": previous_record.get("first_seen_at") or now,
        "last_seen_at": now,
        "last_error": error,
        "last_attempt_token": attempt_token,
    }
    return attempts


def _lottery_application_signal(text: str, base_date: date) -> bool:
    """本文と画像で同じ受付判定を使い、発売日や結果だけを募集にしない。"""
    compact = re.sub(r"\s+", "", text)
    has_action = any(word in compact for word in _ACTION_WORDS) or bool(
        re.search(r"抽選で.{0,100}(?:購入|買える).{0,30}(?:権利|チャンス)", compact)
    )
    has_action = has_action or bool(
        _application_start(text, base_date, include_sales_period=False)
    )
    return "抽選" in compact and (
        has_action or any(word in compact for word in _POSTPONEMENT_WORDS)
    )


def parse_yahoo_realtime(
    html: str,
    url: str,
    source: SourceConfig,
    config: Config,
    detected_on: date | None = None,
    ocr_reader: OcrReader | None = None,
    ocr_cache: dict[str, str] | None = None,
    known_releases: list[Release] | None = None,
    ocr_pending: dict[str, object] | None = None,
    ocr_cache_meta: dict[str, object] | None = None,
    ocr_attempt_token: str | None = None,
    diagnostics: dict[str, int] | None = None,
    expired_proxy_reader: Callable[[str], str] | None = None,
) -> tuple[list[LotteryCase], list[Release], list[Alert]]:
    def count(reason: str) -> None:
        if diagnostics is not None:
            diagnostics[reason] = diagnostics.get(reason, 0) + 1

    source = source_with_runtime_parser_profile(source)
    if source.parser_options.get("retailer_profiles"):
        return _parse_secondary_social_feed(
            html, url, source, config, detected_on, ocr_reader, ocr_cache,
            known_releases, ocr_pending, ocr_cache_meta, ocr_attempt_token, diagnostics,
            expired_proxy_reader,
        )
    profile = _yahoo_profile(source)
    if profile is None:
        raise ValueError(f"Yahoo parser profile is missing: {source.id}")
    account, retailer_id, retailer_name = profile
    markup = _official_oembed_markup(html, url, account)
    detected = detected_on or datetime.now(ZoneInfo(config.timezone)).date()
    cases: dict[str, LotteryCase] = {}
    alerts: list[Alert] = []
    processed_statuses: set[str] = set()
    for href, container in _social_status_containers(markup, url, account):
        status = _status_parts(href, account)
        if not status:
            continue
        _, status_id = status
        if status_id in _string_list_option(source, "excluded_status_ids"):
            continue
        status_url = _official_status_url(account, status_id)
        if status_url in processed_statuses:
            continue
        processed_statuses.add(status_url)
        count("account_posts")
        post_text = _tweet_body(container)
        compact_text = re.sub(r"\s+", "", post_text)
        if prize_only(post_text):
            count("excluded_product")
            if ocr_pending is not None:
                ocr_pending.pop(status_url, None)
            continue
        if _requires_disallowed_application(post_text):
            count("disallowed_application")
            continue
        required_mentions = _string_list_option(source, "required_retailer_mentions")
        if required_mentions and not retailer_mention_matches(
            retailer_id, post_text, required_mentions,
        ):
            count("retailer_not_matched")
            continue
        excluded_mentions = _string_list_option(source, "excluded_retailer_mentions")
        if any(
            mention.casefold() in compact_text.casefold() for mention in excluded_mentions
        ):
            count("excluded_retailer")
            continue
        postponement = next(
            (word for word in _POSTPONEMENT_WORDS if word in compact_text),
            None,
        )
        # 「抽選！ 応募期間：9/29 23時～10/1まで」のような短い告知も
        # 受付の証拠になる。「販売期間」は当選者向けの購入期間なので
        # ここでは使わず、結果発表だけの投稿を受付と取り違えない。
        body_announced = _lottery_application_signal(post_text, detected)
        amazon_invitation = (
            bool(source.parser_options.get("amazon_invitation"))
            and "招待リクエスト" in compact_text
            and any(
                marker in compact_text
                for marker in (
                    "受付開始",
                    "受付が開始",
                    "受付を開始",
                    "リクエスト開始",
                    "リクエスト受付",
                )
            )
        )
        official_lorcana_sale = (
            bool(source.parser_options.get("official_sale"))
            and bool(
                re.search(
                    r"(?:予約(?:受付)?|販売|再販)(?:を)?(?:開始|スタート)",
                    compact_text,
                )
            )
            and not any(marker in compact_text for marker in ("大会", "イベント", "トーナメント"))
        )
        selected_sale = additional_sale_signal(post_text) and bool(
            additional_game(post_text, source, config)
        )
        # 当選者向け案内や「通常販売なし」は新しい応募ではない。
        # 本文だけで判定できる場合は、添付写真のOCR・再試行も終了する。
        # 同じ投稿に新しい受付が明記された混載告知は従来どおり解析する。
        closed_only = re.search(
            r"(?:ご?当選者(?:の方)?(?:の|への)?(?:発表|お知らせ)|"
            r"当選(?:された|した)方(?:のみ|への))", compact_text,
        ) or (
            re.search(r"抽選販売(?:分)?のみ(?:と)?(?:なります|です)", compact_text)
            and re.search(r"通常(?:の)?(?:店頭)?販売.{0,6}(?:ございません|ありません)",
                          compact_text)
        )
        new_application = (
            any(word in compact_text for word in _OPEN_APPLICATION_WORDS)
            or _LOTTERY_APPLICATION_START.search(compact_text)
            or re.search(r"(?:応募|申込|受付).{0,10}(?:開始|受付|期間|ください|中)", compact_text)
            # 購入抽選の応募手順（フォロー＋RP）は募集の根拠になる。
            # 注意事項に「当選者」「当選DM」があっても結果発表にしない。
            or (
                not closed_only
                and re.search(r"(?:応募|申込)(?:方法|手順)", compact_text)
                and _REPOST_ENTRY.search(compact_text)
                and _PURCHASE_APPLICATION.search(compact_text)
            )
        )
        if closed_only and not new_application and not (
            amazon_invitation or official_lorcana_sale or selected_sale
        ):
            count("closed_or_result_notice")
            if ocr_pending is not None:
                ocr_pending.pop(status_url, None)
            continue
        # A vending-machine oripa restock is explicitly an ordinary sale.  Its
        # prize-card picture cannot make it an unread BOX lottery merely because
        # the attachment expires.  Mixed/possible application notices still OCR.
        if (
            not (body_announced or amazon_invitation or official_lorcana_sale or selected_sale)
            and _VENDING_RESTOCK_NOTICE.search(compact_text)
            and not _POSSIBLE_APPLICATION_NOTICE.search(compact_text)
        ):
            count("non_application_sale")
            if ocr_pending is not None:
                ocr_pending.pop(status_url, None)
            continue
        posted_on = _post_date(status_id, config.timezone)
        images = _tweet_image_urls(container)
        # 本文が「お知らせ」「画像をご確認ください」だけでも、今日・昨日の
        # 公式投稿なら画像を確認する。まとめアカウントや古い写真まで広げない。
        image_only_candidate = (
            not (body_announced or amazon_invitation or official_lorcana_sale or selected_sale)
            and source.source_tier in {SourceTier.OFFICIAL, SourceTier.OFFICIAL_INDIRECT}
            and bool(images)
            and 0 <= (detected - posted_on).days <= 1
        )
        if not (body_announced or amazon_invitation or official_lorcana_sale or selected_sale
                or image_only_candidate):
            count("not_application_announcement")
            continue
        if image_only_candidate:
            count("image_only_candidate")
        if any(word in compact_text for word in ("大会", "参加抽選", "当選発表のみ")):
            count("tournament_or_result")
            continue
        # These posts concern an already closed lottery or the winner's
        # collection deadline, even though they contain "抽選販売".
        # A new application announcement in the same post must still be read.
        if not any(word in compact_text for word in _OPEN_APPLICATION_WORDS) and (
            re.search(
                r"抽選(?:受付|応募|申込(?:み)?|申し込み)?(?:は|が)(?:終了|締切)",
                compact_text,
            )
            or re.search(
                r"抽選(?:販売)?の(?:受け取り|受取り|引き取り|取り置き|引取)"
                r"(?:は|が)?(?:本日|今日|明日)?(?:が|で|は)?(?:締め?切り?|締切|終了)",
                compact_text,
            )
        ):
            count("closed_or_result_notice")
            if ocr_pending is not None:
                ocr_pending.pop(status_url, None)
            continue
        if (detected - posted_on).days > int(config.system.get("implausible_past_days", 45)):
            count("old_post")
            continue
        known_release = _known_release_for_text(post_text, source, known_releases)
        game_id = (
            additional_game(post_text, source, config)
            or _game_id(post_text)
            or (known_release.game_id if known_release else None)
        )
        if postponement:
            if not game_id or not source.supports(game_id):
                continue
            postponed_product = _product_from_tweet(container, post_text, game_id)
            product_label = postponed_product[0] if postponed_product else "対象BOX"
            alerts.append(
                _alert(
                    source,
                    status_url,
                    retailer_name,
                    "lottery_postponed_or_cancelled",
                    (
                        f"{product_label}の抽選販売について「{postponement}」を検出。"
                        "新たな日程は公式サイト・アプリで確認してください"
                    ),
                    game_id,
                )
            )
            continue
        body_end = _status_datetime_option(source, "confirmed_application_ends", status_id) or (
            _application_deadline(post_text, posted_on)
        )
        body_end_date = body_end.date() if isinstance(body_end, datetime) else body_end
        if body_end_date is not None and body_end_date < detected:
            # 共通フィードには過去の告知も並ぶ。締切が明示済みなら画像を
            # 再取得・再認識する前に除外し、初回の統合巡回を無駄に遅らせない。
            count("application_ended")
            if ocr_pending is not None:
                ocr_pending.pop(status_url, None)
            continue
        # 二次情報の店舗一覧は、本文に店舗名が含まれていても各店の新規開始告知
        # ではない。個別店舗の告知だけを候補にし、まとめ投稿から案件を作らない。
        if source.source_tier == SourceTier.SECONDARY and any(
            marker in compact_text for marker in _SECONDARY_ROUNDUP_MARKERS
        ):
            continue
        uses_detection_next_day = (
            source.lottery_start_policy == LotteryStartPolicy.FIRST_DETECTION_NEXT_DAY
        )
        uses_first_detection = source.lottery_start_policy == LotteryStartPolicy.FIRST_DETECTION
        uses_detection_policy = uses_detection_next_day or uses_first_detection
        start_at = (
            None if uses_detection_policy else
            _official_sale_start(post_text, posted_on) if official_lorcana_sale else
            _application_start(post_text, posted_on)
        )
        if start_at is None and not uses_detection_policy:
            # 『本日抽選予約開始』は投稿当日の開始を明記している。
            # 再取得日を仮の開始日にすると、同じ募集の公式と補助記事が分離する。
            # 発売・締切・当落の『本日』は借りず、本文の開始表現だけを使う。
            relative = re.search(
                r"(本日|今日|明日)(?:から|より)?"
                r"(?:抽選(?:申込(?:み)?|申し込み|応募|予約|販売)(?:受付)?|応募受付|受付)"
                r"(?:を|が)?(?:開始|スタート)", compact_text,
            )
            if relative:
                start_at = posted_on + timedelta(days=int(relative[1] == "明日"))
        deadline_without_start = (
            False if uses_detection_policy else _deadline_only_application_period(post_text)
        )
        extraction_method = "yahoo_realtime_body_application_period"
        confidence = "high"
        if source.source_tier == SourceTier.SECONDARY:
            extraction_method = "yahoo_realtime_secondary_body_application_period"
            confidence = "medium"
        if amazon_invitation:
            extraction_method = "yahoo_realtime_amazon_invitation_seen"
            confidence = "medium"
        if official_lorcana_sale:
            extraction_method = "yahoo_realtime_official_sale_period"
            confidence = "high"
        ocr_text = ""
        ocr_error = ""
        product = (
            _lorcana_sale_product(post_text, known_release) if official_lorcana_sale else
            _product_from_tweet(container, post_text, game_id) if game_id else None
        )

        # 店舗Xは本文に商品名だけを書き、ゲーム名・BOX分類・応募期間を
        # 添付画像へ寄せることがある。ゲーム判定より先に必要時OCRを実行し、
        # 本文に「ポケカ」「ワンピ」がないという理由で静かに捨てない。
        if images and (image_only_candidate or not game_id or not product or not start_at
                       or _REPOST_ENTRY.search(compact_text)):
            cached_meta = ocr_cache_meta.get(status_url) if ocr_cache_meta is not None else None
            metadata = cached_meta if isinstance(cached_meta, dict) else {}
            image_changed = bool(
                metadata.get("image_urls") and metadata["image_urls"] != images
            )
            if image_changed:
                if ocr_cache is not None:
                    ocr_cache.pop(status_url, None)
                metadata = {}
            # 写真など、正常に確認できたが文字がない画像も結果を保存する。
            # 通信失敗や読取失敗はこの扱いにせず、従来の再試行へ回す。
            if image_only_candidate and metadata.get("image_only_no_text"):
                count("image_only_ocr_cache_hit")
                count("not_application_announcement")
                if ocr_pending is not None:
                    ocr_pending.pop(status_url, None)
                continue
            if ocr_cache is not None:
                ocr_text = ocr_cache.get(status_url, "")
                if ocr_text and ocr_cache_meta is not None:
                    ocr_cache_meta[status_url] = {
                        "updated_at": datetime.now(UTC).isoformat(), "image_urls": images,
                    }
                if ocr_text and image_only_candidate:
                    count("image_only_ocr_cache_hit")
            if not ocr_text and ocr_reader:
                if image_only_candidate:
                    count("image_only_ocr_read")
                try:
                    ocr_text = ocr_reader(images).strip()[:12_000]
                except Exception as exc:
                    recovered = False
                    if isinstance(exc, ExpiredImageProxyError) and expired_proxy_reader:
                        try:
                            ocr_text = expired_proxy_reader(status_url).strip()[:12_000]
                            recovered = True
                            count("expired_proxy_recovered")
                        except Exception as fallback_error:
                            exc = fallback_error
                    if not recovered:
                        ocr_error = f"添付画像OCRに失敗: {type(exc).__name__}: {str(exc)[:160]}"
                if not ocr_text and not ocr_error:
                    if image_only_candidate:
                        if ocr_cache_meta is not None:
                            ocr_cache_meta[status_url] = {
                                "updated_at": datetime.now(UTC).isoformat(),
                                "image_urls": images, "image_only_no_text": True,
                            }
                        if ocr_pending is not None:
                            ocr_pending.pop(status_url, None)
                        count("not_application_announcement")
                        continue
                    ocr_error = "添付画像OCRから文字を取得できません"
                if ocr_text and ocr_cache is not None:
                    ocr_cache[status_url] = ocr_text
                    if ocr_cache_meta is not None:
                        ocr_cache_meta[status_url] = {
                            "updated_at": datetime.now(UTC).isoformat(), "image_urls": images,
                        }
            # A non-empty cached or newly read OCR result means the OCR step
            # itself recovered. Clear its pending failure before later
            # product filters can intentionally exclude the post.
            if ocr_text and ocr_pending is not None:
                ocr_pending.pop(status_url, None)
        # OCR confuses 月/日 with A/H (e.g. 9A5H). Only normalize the
        # bounded date-shaped token, not arbitrary letters in product names.
        # A four-digit year can lose 年 entirely (20269A6H). Require the
        # complete, bounded year/month/day shape; do not repair extra digits.
        ocr_text = re.sub(
            r"(?<![A-Za-z0-9])(?P<y>20\d{2})(?P<m>1[0-2]|0?[1-9])A"
            r"(?P<d>3[01]|[12]\d|0?[1-9])H(?=\s|[（(]|$)",
            r"\g<y>年\g<m>月\g<d>日", ocr_text,
        )
        ocr_text = re.sub(
            r"(?<![A-Za-z0-9])(?P<m>1[0-2]|0?[1-9])A(?P<d>3[01]|[12]\d|0?[1-9])H"
            r"(?=\s|[（(]|$)",
            r"\g<m>月\g<d>日", ocr_text,
        )
        ocr_text = re.sub(r"(?<=日)\s*\([+@]\)(?=\s*\d{1,2}:)", " ", ocr_text)
        combined_text = f"{post_text}\n{ocr_text}" if ocr_text else post_text
        if outside_store_scope(config, retailer_id, combined_text, source.id, status_url):
            count("store_outside_scope")
            continue
        if ocr_error and _REPOST_ENTRY.search(compact_text):
            # リポスト投稿の画像を読めていない間は、無料企画でないと断定しない。
            # 未送信のまま再読取対象に残し、一時失敗を通知済みにしない。
            count("repost_ocr_pending")
            attempts = _record_ocr_pending(
                ocr_pending, status_url, source, retailer_name, ocr_error, ocr_attempt_token,
            )
            threshold = int(config.system.get("ocr_failure_alert_threshold", 2))
            if attempts >= max(2, threshold):
                alerts.append(_alert(
                    source, status_url, retailer_name, "yahoo_image_ocr_repeated_failure",
                    f"{ocr_error}（リポスト企画の購入条件を確認できず保留・連続{attempts}回）",
                ))
            continue
        if image_only_candidate:
            if ocr_error:
                count("image_only_ocr_pending")
                attempts = _record_ocr_pending(
                    ocr_pending, status_url, source, retailer_name, ocr_error, ocr_attempt_token,
                )
                threshold = int(config.system.get("ocr_failure_alert_threshold", 2))
                if attempts >= max(2, threshold):
                    alerts.append(_alert(
                        source, status_url, retailer_name, "yahoo_image_ocr_repeated_failure",
                        f"{ocr_error}（連続{attempts}回。画像の告知内容を手動確認してください）",
                    ))
                continue
            if not ocr_text:
                count("image_only_unread")
                continue
            if not (_lottery_application_signal(combined_text, posted_on) or (
                additional_sale_signal(combined_text)
                and additional_game(combined_text, source, config)
            )):
                count("not_application_announcement")
                continue
            count("image_only_application_announcement")
        if _requires_disallowed_application(combined_text):
            count("disallowed_application")
            continue
        combined_compact = re.sub(r"\s+", "", combined_text)
        # 画像にしか販売条件がないことがあるため、リポスト企画の購入根拠は
        # OCR後に判定する。「抽選で当たる」だけの曖昧な企画は通知しない。
        if (_REPOST_ENTRY.search(combined_compact)
                and not _PURCHASE_APPLICATION.search(combined_compact)):
            count("repost_without_purchase_evidence")
            continue
        if image_only_candidate and any(
            word in combined_compact for word in ("大会参加", "参加抽選", "当選発表のみ")
        ):
            count("tournament_or_result")
            continue
        if additional_sale_signal(combined_text) and (
            selected_sale or additional_game(combined_text, source, config)
        ):
            sale_url = _application_url(container, status_url, ocr_text)
            required_pattern = source.parser_options.get("required_application_url_pattern")
            if required_pattern and not re.fullmatch(str(required_pattern), sale_url):
                count("application_url_outside_scope")
                continue
            sale_cases = additional_sale_cases(
                combined_text, sale_url, source, config,
                retailer_id, retailer_name, source_url=status_url,
                announced_on=posted_on, detected_on=detected,
            )
            for sale_case in sale_cases:
                cases[sale_case.case_id] = sale_case
            count("additional_sale_accepted" if sale_cases else "additional_sale_excluded")
            if ocr_pending is not None and not ocr_error:
                ocr_pending.pop(status_url, None)
            continue
        application_end = _status_datetime_option(
            source,
            "confirmed_application_ends",
            status_id,
        ) or body_end or _application_deadline(ocr_text, posted_on)
        # 検索の本文は「【応募締切】」の直後で省略されることがある。
        # 本文と画像を連結して日付を探すと、画像冒頭の発売日を締切にしてしまう。
        # 本文と画像それぞれの応募ラベルの範囲で読めた日付だけを採用する。
        if application_end is not None:
            if additional_game(combined_text, source, config) and period_has_ended(
                application_end, config, detected,
            ):
                count("application_ended")
                continue
            application_end_date = (
                application_end.date()
                if isinstance(application_end, datetime)
                else application_end
            )
            # Search and profile mirrors can surface an old post for the first
            # time after its application has already closed.  It is historical
            # evidence, not a newly opened lottery.
            if application_end_date < detected:
                count("application_ended")
                if ocr_pending is not None:
                    ocr_pending.pop(status_url, None)
                continue
        ocr_start = None
        ocr_application_start = None
        if ocr_text and not uses_detection_policy:
            ocr_application_start = _application_start(
                ocr_text, posted_on, include_sales_period=False,
            ) or _notice_range_start(ocr_text, posted_on)
            ocr_start = ocr_application_start or _application_start(
                ocr_text, posted_on,
            )
            if official_lorcana_sale:
                # 画像の商品発売日を、予約開始日の代わりに使わない。
                ocr_start = _official_sale_start(ocr_text, posted_on)
        ocr_has_current_or_future_open_period = False
        if ocr_application_start:
            ocr_start_date = (
                ocr_application_start.date()
                if isinstance(ocr_application_start, datetime)
                else ocr_application_start
            )
            # 応募期間のラベル／開始告知からだけ抽出した日時を使う。
            # 別の単語リストで二重判定すると、「抽選期間」「エントリー期間」
            # など解析済みの有効な表記が落ちる。日時の解析結果をそのまま使う。
            # 投稿日より古い受付や、販売・当選発表の日時は救済しない。
            ocr_has_current_or_future_open_period = ocr_start_date >= posted_on

        # 結果専用画像を新規受付にしない一方、公式の開始告知が本文では
        # 「詳細は画像」のみで、画像の注意事項に「当選者」も含む投稿は救う。
        # 画像の受付開始日が投稿日以降なら開始告知として扱い、投稿日より
        # 前なら過去の受付期間を載せた結果投稿として従来どおり除外する。
        if any(word in combined_compact for word in _CLOSED_OR_RESULT_WORDS) and not (
            new_application or amazon_invitation or official_lorcana_sale or selected_sale
            or ocr_has_current_or_future_open_period
        ):
            count("closed_or_result_notice")
            if ocr_pending is not None:
                ocr_pending.pop(status_url, None)
            continue
        game_id = (
            additional_game(combined_text, source, config) or game_id
            or _game_id(combined_text)
        )
        image_postponement = next(
            (word for word in _POSTPONEMENT_WORDS if word in combined_compact), None,
        ) if image_only_candidate else None
        if image_postponement:
            if game_id and source.supports(game_id):
                alerts.append(_alert(
                    source, status_url, retailer_name, "lottery_postponed_or_cancelled",
                    f"画像で「{image_postponement}」を検出。新たな日程は公式で確認してください",
                    game_id,
                ))
            continue
        known_release = known_release or _known_release_for_text(
            combined_text, source, known_releases,
        )
        if not game_id:
            # 本番では公式商品カタログを先に渡している。そこにも本文/OCRにも
            # 一致しない抽選でも、OCRそのものが失敗した投稿は保留する。
            # 同じ投稿で失敗が繰り返された時だけ監視異常へ昇格する。
            if ocr_error:
                attempts = _record_ocr_pending(
                    ocr_pending,
                    status_url,
                    source,
                    retailer_name,
                    ocr_error,
                    ocr_attempt_token,
                )
                threshold = int(config.system.get("ocr_failure_alert_threshold", 2))
                if attempts >= max(2, threshold):
                    alerts.append(
                        _alert(
                            source,
                            status_url,
                            retailer_name,
                            "yahoo_image_ocr_repeated_failure",
                            f"{ocr_error}（連続{attempts}回。保留候補を手動確認してください）",
                        )
                    )
                continue
            # Explicit retailer-specific exclusions are evidence of an
            # out-of-scope product. An unmatched maker catalog alone is not.
            # An unread image above must remain pending even in a toy post.
            if any(
                word.casefold() in combined_text.casefold()
                for word in _string_list_option(source, "non_target_product_keywords")
            ):
                count("excluded_product")
                if ocr_pending is not None:
                    ocr_pending.pop(status_url, None)
                continue
            # OCRが成功した、または画像がない状態で公式商品一覧にも一致しない
            # 投稿は、従来どおり他TCGとして静かに除外する。
            if known_releases is not None:
                count("unclassified_lottery")
                if ocr_pending is not None:
                    ocr_pending.pop(status_url, None)
                continue
            alerts.append(
                _alert(
                    source,
                    status_url,
                    retailer_name,
                    "yahoo_image_ocr_failed" if ocr_error else "yahoo_lottery_post_without_game",
                    ocr_error
                    or (
                        "公式アカウントの抽選受付投稿を検出したが、"
                        "本文・画像からゲームを判定できません"
                    ),
                )
            )
            continue
        if not source.supports(game_id):
            count("unsupported_game")
            continue

        game = config.games[game_id]
        if official_lorcana_sale and any(
            word in combined_compact
            for word in ("スリーブ", "プレイマット", "バインダー", "構築済み", "スタートデッキ")
        ) and not any(
            word in combined_compact for word in ("ブースターパック", "BOX", "ボックス")
        ):
            # 同じ弾名のスリーブもある。カタログとの弾名一致だけでBOXへ置き換えない。
            count("excluded_product")
            continue
        # 福袋内の拡張パックは単独で応募できない。価格・締切・画像の
        # 個々のBOX名より、本文に明示された募集単位を優先する。
        bag = retailer_id == "dmm_myca" and game_id == "pokemon_card" and bool(
            re.search(r"ポケ(?:カ|モンカード(?:ゲーム)?)(?:の)?福袋", compact_text)
        )
        selected_products = [] if bag else additional_tuples(game, combined_text)
        selected_product = selected_products[0][:2] if selected_products else None
        confirmed_product = selected_product or _status_product_option(source, status_id)
        if bag:
            confirmed_product = ("ポケカ福袋", "福袋")
        has_excluded_product = any(word in combined_text for word in game.product_exclude_keywords)
        has_box_signal = any(word in combined_text for word in game.box_product_keywords) or bool(
            re.search(r"(?i)\b1?BOX\b", combined_text)
        )
        strict_product_exclusions = bool(
            source.parser_options.get("strict_product_exclusions", False)
        )
        # 遊戯王は商品名そのものがシリーズ区分を兼ねる。低相場シリーズの
        # 投稿に「1BOX」があっても、BOX証拠で除外を打ち消さない。
        if game_id == "yu_gi_oh" and has_excluded_product and not selected_products:
            count("excluded_product")
            continue
        if (
            has_excluded_product
            and not selected_products
            and (strict_product_exclusions or (not confirmed_product and not has_box_signal))
        ):
            count("excluded_product")
            continue

        product = confirmed_product or (
            _lorcana_sale_product(combined_text, known_release) if official_lorcana_sale else
            _product_from_tweet(
                container, combined_text, game_id, game.product_exclude_keywords,
            )
        )
        if (
            not confirmed_product
            and known_release
            and known_release.game_id == game_id
            and (
                not product
                or is_provisional_product_name(product[0])
                # 店名のハッシュタグが商品名として先に選ばれた場合も、
                # 本文に一致済みの公式商品名を優先する。
                or re.sub(r"\s+", "", product[0]).casefold() in re.sub(
                    r"\s+", "", retailer_name,
                ).casefold()
            )
        ):
            # A social post may spell only the official title (without
            # ``ブースターパック`` or ``BOX``), while image OCR may recover
            # only the generic word ``1BOX``.  Reuse the already fetched maker
            # catalog instead of keeping or silently discarding a provisional
            # product name.
            product = (
                known_release.product_name,
                known_release.product_category,
            )
        if (
            not product
            and source.id == "yahoo_realtime_dmm_onepiece_secondary"
            and game_id == "one_piece_card"
            and "DMM通販" in combined_compact
        ):
            # The DMM roundup account sometimes lists only product titles after a
            # generic ONE PIECE heading. Preserve the campaign alert even when
            # no category or product code survives Yahoo's text extraction.
            product = (
                "ONE PIECEカードゲーム DMM通販 抽選対象BOX",
                "BOX（商品名は公式応募ページ参照）",
            )
        if ocr_text and not uses_detection_next_day:
            deadline_without_start = deadline_without_start or _deadline_only_application_period(
                ocr_text
            )
            if ocr_start:
                start_at = ocr_start
                extraction_method = (
                    "yahoo_realtime_amazon_invitation_seen"
                    if amazon_invitation
                    else "yahoo_realtime_image_ocr_application_period"
                )
                confidence = "medium"
        if not product:
            # 読み取り自体が成功しても、対象作品の商品を解析できなければ
            # その文章は再利用しない。次回の監視で元画像から再取得する。
            if ocr_text:
                if ocr_cache is not None:
                    ocr_cache.pop(status_url, None)
                if ocr_cache_meta is not None:
                    ocr_cache_meta.pop(status_url, None)
            if ocr_error:
                attempts = _record_ocr_pending(
                    ocr_pending,
                    status_url,
                    source,
                    retailer_name,
                    ocr_error,
                    ocr_attempt_token,
                )
                threshold = int(config.system.get("ocr_failure_alert_threshold", 2))
                if attempts >= max(2, threshold):
                    alerts.append(
                        _alert(
                            source,
                            status_url,
                            retailer_name,
                            "yahoo_image_ocr_repeated_failure",
                            f"{ocr_error}（連続{attempts}回。BOX商品名を手動確認してください）",
                            game_id,
                        )
                    )
            elif source.id == "yahoo_realtime_hobbylink_japan":
                # HLJ deliberately keeps product names on its official support
                # article and posts only a short "受付開始／詳細はこちら" notice
                # to X. The direct official article source parses the products,
                # so this is expected—not a broken social parser.
                if ocr_pending is not None:
                    ocr_pending.pop(status_url, None)
            elif source.source_tier == SourceTier.SECONDARY:
                # 二次情報アカウントの曖昧な投稿は監視異常ではない。商品名と
                # 開始日時を確定できる個別投稿だけを案件化する。
                if ocr_pending is not None:
                    ocr_pending.pop(status_url, None)
            else:
                alerts.append(
                    _alert(
                        source,
                        status_url,
                        retailer_name,
                        "yahoo_lottery_post_without_product",
                        "公式アカウントの抽選受付投稿を検出したがBOX商品名を解析できません",
                        game_id,
                    )
                )
            continue
        product_name, product_category = product
        if (
            not selected_products
            and any(word in product_name for word in game.product_exclude_keywords)
        ):
            count("excluded_product")
            continue
        opportunity_kind = OpportunityKind.LOTTERY
        if official_lorcana_sale and start_at:
            opportunity_kind = OpportunityKind.DIRECT_SALE
            extraction_method = (
                "yahoo_realtime_official_sale_image_ocr_period"
                if ocr_start
                else "yahoo_realtime_official_sale_period"
            )
            confidence = "medium" if ocr_start else "high"
        if uses_detection_next_day:
            # This opt-in policy is for sources whose images mix deadlines,
            # winner announcements, release dates, and purchase windows.
            # Ignore candidate start dates and use a stable first-detection
            # fallback, while an exact application deadline still blocks an
            # already-closed campaign above.
            if not _detection_fallback_is_fresh(source, config, posted_on, detected):
                if posted_on < detected:
                    count("old_post")
                continue
            start_at = detected + timedelta(days=1)
            extraction_method = "yahoo_realtime_detected_next_day"
            confidence = "low"
        elif uses_first_detection:
            if not _detection_fallback_is_fresh(source, config, posted_on, detected):
                if posted_on < detected:
                    count("old_post")
                continue
            start_at = detected
            extraction_method = "yahoo_realtime_detected_open"
            confidence = "low"
        if not start_at:
            if official_lorcana_sale:
                # An announcement without a machine-readable date is useful as
                # a timely official signal, but must not create a guessed
                # Calendar entry.  The post date is stable and prevents an old
                # search result from appearing newly open on every run.
                start_at = posted_on
                opportunity_kind = OpportunityKind.DIRECT_SALE_SEEN
                extraction_method = "yahoo_realtime_official_sale_seen"
                confidence = "medium"
            elif amazon_invitation:
                start_at = posted_on
                extraction_method = "yahoo_realtime_amazon_invitation_seen"
                confidence = "medium"
            may_use_announcement_date = bool(
                source.parser_options.get("use_announcement_date")
            ) and any(word in compact_text for word in ("受付開始", "受付を開始"))
            if not start_at and deadline_without_start and not may_use_announcement_date:
                # A secondary search intentionally sees older roundup posts too.
                # Deadline-only items are incomplete candidates, not monitor faults.
                if source.source_tier == SourceTier.SECONDARY:
                    continue
                if not _detection_fallback_is_fresh(source, config, posted_on, detected):
                    if posted_on < detected:
                        count("old_post")
                    continue
                # 締切は開始日に転用しない。公式投稿の開始日が読めなければ、
                # 初回検知の翌日を便宜上の予定日とする。実際の開始日は不明。
                # 保存済み案件の日付は _reuse_first_detection_start が固定する。
                start_at = detected + timedelta(days=1)
                extraction_method = "yahoo_realtime_detected_next_day"
                confidence = "low"
                count("application_deadline_without_start")
            # Usually secondary reports must publish an exact start. These two
            # retailer-specific announcement feeds consistently post at opening
            # time, so their post date is a bounded medium-confidence fallback.
            if not start_at and source.source_tier == SourceTier.SECONDARY:
                if not may_use_announcement_date:
                    continue
                start_at = posted_on
                extraction_method = "yahoo_realtime_secondary_announcement_date"
                confidence = "medium"
            elif not start_at:
                if not _detection_fallback_is_fresh(source, config, posted_on, detected):
                    if posted_on < detected:
                        count("old_post")
                    continue
                start_at = detected
                extraction_method = "yahoo_realtime_detected_open"
                confidence = "low"
        configured_confirmation_url = source.parser_options.get("official_confirmation_url")
        application_url = (
            str(configured_confirmation_url)
            if configured_confirmation_url
            else _application_url(container, status_url, ocr_text)
        )
        original_post_url = status_url
        if bag:
            # Yahooの短縮リンクしかない再告知も、照合済みの募集へ結びつける。
            # 年だけで決めず、別シーズンや同日の異なる福袋を巻き込まない。
            campaign = re.search(
                r"https://myca\.dmm\.com/campaign/fukubukuro-[a-zA-Z0-9_-]+",
                " ".join([post_text, application_url, *[
                    str(a.get("href", "")) for a in container.find_all("a")
                    if not _inside_quoted_tweet(a)
                ]]),
            )
            if campaign:
                application_url = campaign.group()
            if status_id in {
                "2133842201151209719", "2134219691518534036", "2134967115698278869",
            } or application_url == "https://myca.dmm.com/campaign/fukubukuro-pokemon2026":
                application_url = "https://myca.dmm.com/campaign/fukubukuro-pokemon2026"
                # 旧版で価格が商品名になった最初の告知を履歴移行の照合先にする。
                original_post_url = "https://x.com/DMM_Myca/status/2134219691518534036"
                product_name = "2027新春 ポケカ福袋"
                start_at = datetime(2026, 12, 18, 17, tzinfo=ZoneInfo(config.timezone))
                application_end = datetime(2026, 12, 24, 23, 59, tzinfo=ZoneInfo(config.timezone))
                if period_has_ended(application_end, config, detected):
                    count("application_ended")
                    continue
                extraction_method = "verified_campaign_period"
                confidence = "high"
        required_application_pattern = source.parser_options.get("required_application_url_pattern")
        if required_application_pattern and not re.fullmatch(
            str(required_application_pattern), application_url,
        ):
            # 全国共通の応募URLがない、その店限定の抽選は全国枠に入れない。
            count("application_url_outside_scope")
            continue
        # メーカー全体の予約告知を「モールの在庫確認済み」と偽らない。
        # モール名・商品URLが投稿に明記された時だけ、モールの案件にする。
        case_retailer_id, case_retailer_name = retailer_id, retailer_name
        if source.parser_options.get("official_sale") and game_id == "lorcana":
            if "タカラトミーモール" in combined_compact or (
                urlsplit(application_url).netloc.casefold() == "takaratomymall.jp"
            ):
                case_retailer_id, case_retailer_name = "takaratomy_mall", "タカラトミーモール"
            elif known_release and official_lorcana_sale:
                application_url = known_release.official_url
        if official_lorcana_sale and not re.search(r"予約", combined_compact):
            # 新商品の予約予告と、後日の販売・再販開始は別の購入機会。
            # 新商品予約の重複抑制で、後の再販まで通知済みにしない。
            extraction_method = (
                "yahoo_realtime_official_restock_seen"
                if opportunity_kind == OpportunityKind.DIRECT_SALE_SEEN
                else "yahoo_realtime_official_restock_period"
            )
        case = LotteryCase(
            game_id,
            case_retailer_id,
            case_retailer_name,
            product_name,
            product_category,
            canonical_product_key(game, product_name),
            start_at,
            application_url,
            original_post_url,
            source.source_tier,
            extraction_method,
            confidence,
            opportunity_kind=opportunity_kind,
            end_at=application_end,
            result_at=(published_result_date(combined_text, start_at, application_end)
                       if retailer_id in RESULT_REMINDER_RETAILERS
                       and retailer_id != "tsutaya_ichinoseki_store"
                       and (retailer_id != "kojima" or "アプリ" in combined_text)
                       else None),
        ).with_id()
        # 同じ応募期間で複数の種類が明記された場合は全てを記録する。
        if selected_products:
            # シーガルなどのBOX＋例外商品の合同告知では、例外商品を
            # 優先しただけで元のBOX抽選を落とさない。セット内パックは
            # _box_productsで除去し、通常の除外条件も商品ごとに維持する。
            products = {p[2]: p for p in selected_products}
            for name, category, key in _box_products(combined_text, game_id, config):
                if classify_product(game, name, name).is_target:
                    products.setdefault(key, (name, category, key))
            # 引用符のない商品名や既存の画像読み取り補正も維持する。
            box_product = _product_from_tweet(
                container, without_additional_contents(game, combined_text),
                game_id, game.product_exclude_keywords,
            )
            if box_product:
                name, category = box_product
                if (classify_product(game, name, name).is_box
                        and not is_provisional_product_name(name)):
                    key = canonical_product_key(game, name)
                    products.setdefault(key, (name, category, key))
            for name, category, key in products.values():
                selected_case = replace(case, product_name=name, product_category=category,
                                        canonical_product_key=key, case_id="").with_id()
                cases[selected_case.case_id] = selected_case
        else:
            previous = cases.get(case.case_id)
            # 日付なしの再告知で、同じ商品の確定予約日を上書きしない。
            if not (
                official_lorcana_sale and previous
                and previous.opportunity_kind == OpportunityKind.DIRECT_SALE
                and case.opportunity_kind == OpportunityKind.DIRECT_SALE_SEEN
            ):
                cases[case.case_id] = case
        # 1投稿に複数商品があるため、案件数ではなく解析済み投稿数を記録する。
        count("accepted_post")
        if ocr_pending is not None:
            ocr_pending.pop(status_url, None)
    return list(cases.values()), [], alerts


def _parse_secondary_social_feed(
    html: str,
    url: str,
    source: SourceConfig,
    config: Config,
    detected_on: date | None,
    ocr_reader: OcrReader | None,
    ocr_cache: dict[str, str] | None,
    known_releases: list[Release] | None,
    ocr_pending: dict[str, object] | None,
    ocr_cache_meta: dict[str, object] | None,
    ocr_attempt_token: str | None,
    diagnostics: dict[str, int] | None,
    expired_proxy_reader: Callable[[str], str] | None,
) -> tuple[list[LotteryCase], list[Release], list[Alert]]:
    """共通フィードを一度分解し、店舗名が明記された単店の投稿だけを解析する。"""
    profiles = source.parser_options["retailer_profiles"]
    account = str(source.parser_options["account"])
    if source.source_tier != SourceTier.SECONDARY or not isinstance(profiles, list):
        raise ValueError(f"bad secondary retailer profiles: {source.id}")
    for item in profiles:
        if not isinstance(item, dict) or not all(
            isinstance(item.get(key), str) and item[key]
            for key in ("retailer_id", "retailer_name")
        ) or not isinstance(item.get("required_retailer_mentions"), list) or not all(
            isinstance(value, str) and value for value in item["required_retailer_mentions"]
        ) or not item["required_retailer_mentions"]:
            raise ValueError(f"bad secondary retailer profile: {source.id}")

    grouped: dict[str, list[str]] = {}
    processed: set[str] = set()
    for href, container in _social_status_containers(html, url, account):
        if href in processed:
            continue
        processed.add(href)
        body = _tweet_body(container)
        matched = [item for item in profiles if retailer_mention_matches(
            item["retailer_id"], body, item["required_retailer_mentions"],
        )]
        # 店舗一覧や合同まとめの日付を、列挙された全店舗へ流用しない。
        if len(matched) != 1:
            if diagnostics is not None:
                reason = "ambiguous_retailer_post" if matched else "retailer_not_configured"
                diagnostics[reason] = diagnostics.get(reason, 0) + 1
            continue
        grouped.setdefault(matched[0]["retailer_id"], []).append(str(container))

    cases: dict[str, LotteryCase] = {}
    alerts: dict[str, Alert] = {}
    for item in profiles:
        markup = grouped.get(item["retailer_id"])
        if not markup:
            continue
        options = dict(source.parser_options)
        options.pop("retailer_profiles")
        options.update(item)
        scoped = replace(source, parser_options=options)
        parsed, _, found_alerts = parse_yahoo_realtime(
            "\n".join(markup), url, scoped, config, detected_on, ocr_reader, ocr_cache,
            known_releases, ocr_pending, ocr_cache_meta, ocr_attempt_token, diagnostics,
            expired_proxy_reader,
        )
        cases.update((case.case_id, case) for case in parsed)
        alerts.update((alert.fingerprint, alert) for alert in found_alerts)
    return list(cases.values()), [], list(alerts.values())


def preserve_first_detection_start(
    case: LotteryCase, previous: dict[str, object] | None
) -> LotteryCase:
    """Keep a first-detection date that must not follow later page updates."""
    if case.extraction_method not in OBSERVED_START_METHODS or not previous:
        return case
    raw_start = previous.get("start_at")
    if isinstance(raw_start, (date, datetime)):
        return replace(case, start_at=raw_start)
    if not raw_start:
        return case
    try:
        saved_start = (
            datetime.fromisoformat(str(raw_start))
            if "T" in str(raw_start) or " " in str(raw_start)
            else date.fromisoformat(str(raw_start))
        )
    except ValueError:
        return case
    return replace(case, start_at=saved_start)


__all__ = [
    "discover_livepocket_event_urls",
    "is_livepocket_search_page",
    "is_livepocket_source",
    "is_yahoo_realtime_source",
    "parse_livepocket_event",
    "parse_yahoo_realtime",
    "preserve_first_detection_start",
    "yahoo_realtime_has_matching_status",
    "yahoo_realtime_page_loaded",
    "yahoo_repair_discovery_urls",
]
