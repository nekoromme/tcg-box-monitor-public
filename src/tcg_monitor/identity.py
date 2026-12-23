from __future__ import annotations

import re
import unicodedata
from datetime import UTC, date, datetime
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from tcg_monitor.models import (
    LotteryCase,
    OpportunityKind,
    Release,
    is_shared_retailer_application_url,
    stable_url_identity,
)

_ONE_PIECE_CODE = re.compile(r"\b(?:OP|EB|PRB)-\d{2}\b", re.I)
_DRAGONBALL_CODE = re.compile(r"\b(?:FB|SB|ST)\d{2}\b", re.I)
_QUOTED_TITLE = re.compile(r"[「『\"“]([^」』\"”]{2,80})[」』\"”]")
_DATE_NOISE = re.compile(
    r"(?:20\d{2}[年/.])?\d{1,2}[月/.]\d{1,2}日?"
    r"(?:\([月火水木金土日]\))?(?:\s*\d{1,2}[:時]\d{0,2}分?)?"
)
_CALENDAR_PREFIX = re.compile(r"^[\[【][^\]】]*(?:発売|新弾)[^\]】]*[\]】]")
_NOISE_WORDS = (
    "ポケモンカードゲーム",
    "ポケモンカード",
    "ポケカ",
    "ONE PIECEカードゲーム",
    "ONE PIECEカード",
    "ワンピースカードゲーム",
    "ワンピースカード",
    "ワンピカード",
    "ドラゴンボールスーパーカードゲーム",
    "フュージョンワールド",
    "DBFW",
    "遊戯王OCG デュエルモンスターズ",
    "遊戯王OCG",
    "遊戯王",
    "デュエルモンスターズ",
    "ディズニー・ロルカナ・トレーディングカードゲーム",
    "ディズニー・ロルカナ・TCG",
    "ディズニー・ロルカナ",
    "ディズニーロルカナ",
    "ロルカナ",
    "日本語版",
    "ガンダムカードゲーム",
    "GUNDAM CARD GAME",
    "強化拡張パック",
    "ハイクラスパック",
    "再拡張パック",
    "拡張パック",
    "エクストラブースター",
    "プレミアムブースター",
    "ブースターパック",
    "基本パック",
    "コンセプトパック",
    "スペシャルパック",
    "MANGA BOOSTER",
    "STORY BOOSTER",
    "ブースター",
    "1BOX",
    "BOX",
    "ボックス",
    "新弾",
    "発売予定",
    "発売日",
    "発売",
)
_PROVISIONAL_PRODUCT_MARKERS = (
    "商品名は画像参照",
    "対象商品",
    "抽選",
    "受付",
    "応募",
    "当選",
    "連絡日",
    "お渡し期間",
    "購入期限",
    "販売期間",
    "販売について",
    "本日以降",
    "本日",
    "今日",
    "明日",
    "今後",
    "開催予定",
    "店舗一覧",
    "抽選リスト",
)


def is_provisional_product_name(value: str) -> bool:
    compact = re.sub(r"\s+", "", unicodedata.normalize("NFKC", value))
    # 括弧の中の価格・日付だけでは商品を特定できない。商品コードや
    # 「ポケモンカード151」「PREMIUM PACK 2027」はそのまま残す。
    if re.fullmatch(
        r"(?:[¥￥]?[0-9,]+円(?:[(]?税込[)]?)?|[¥￥][0-9,]+|"
        r"(?:(?:20\d{2}[/年.-])?\d{1,2}[/月.-]\d{1,2}日?(?:\([月火水木金土日]\))?"
        r"(?:\d{1,2}:\d{2})?|\d{1,2}:\d{2})(?:まで)?)", compact,
    ):
        return True
    # Known historical store-hashtag misparse, not a physical product.
    if compact in {"モリロコ", "拡張パック「モリロコ」"}:
        return True
    return any(marker in compact for marker in _PROVISIONAL_PRODUCT_MARKERS)


def release_title_token(value: str) -> str:
    """Return a source-independent product title token for legacy event matching."""
    text = unicodedata.normalize("NFKC", value).strip()
    text = _CALENDAR_PREFIX.sub("", text).strip()
    quoted = _QUOTED_TITLE.findall(text)
    if quoted:
        # Product articles sometimes contain several quotes.  The longest quoted
        # value is normally the product's proper name and is stable across sources.
        text = max(quoted, key=len)
    else:
        # MEGA等はポケカのシリーズ名。無引用の公式Xと引用付きの商品名を
        # 同じ商品へ結び付ける。商品名自体の「MEGA DREAM ex」は残す。
        text = re.sub(
            r"^(?:(?:ポケモンカードゲーム|ポケモンカード|ポケカ)\s*)?"
            r"(?:MEGA|スカーレット\s*[&＆]\s*バイオレット)\s*"
            r"(?=(?:強化拡張パック|ハイクラスパック|再拡張パック|拡張パック))",
            "", text, flags=re.I,
        )
        text = _DATE_NOISE.sub("", text)
        text = _ONE_PIECE_CODE.sub("", text)
        text = _DRAGONBALL_CODE.sub("", text)
        for word in _NOISE_WORDS:
            text = re.sub(re.escape(word), "", text, flags=re.I)
    return re.sub(r"[^0-9A-Za-zぁ-んァ-ヶ一-龠ー]+", "", text).lower()


def release_dedupe_key_values(
    game_id: str,
    product_name: str,
    canonical_product_key: str,
    fallback_id: str = "",
) -> str:
    """Identify one physical BOX from source-independent product fields."""
    haystack = f"{canonical_product_key} {product_name}"
    if game_id == "dragon_ball_fusion_world" and (
        match := _DRAGONBALL_CODE.search(haystack)
    ):
        return f"{game_id}:code:{match.group(0).upper()}"
    token = release_title_token(product_name)
    if token:
        return f"{game_id}:title:{token}"
    if game_id == "one_piece_card" and (match := _ONE_PIECE_CODE.search(haystack)):
        return f"{game_id}:code:{match.group(0).upper()}"
    token = release_title_token(canonical_product_key)
    return f"{game_id}:title:{token or fallback_id}"


def release_dedupe_key(release: Release) -> str:
    """Identify one physical BOX even when official and secondary URLs differ."""
    return release_dedupe_key_values(
        release.game_id,
        release.product_name,
        release.canonical_product_key,
        release.release_id,
    )


def is_pokemon_30th_cardset(game_id: str, product_key: str) -> bool:
    """今回のカードセットだけを種類共通で扱い、同名BOXには適用しない。"""
    return game_id == "pokemon_card" and product_key.split(":", 1)[0] == "pokemon_30th_cardset"


# 仮の開始日を使う取得方法はここだけで管理する。Xだけを特別扱いすると、
# 公式ページ・LINEフォーム等の再取得日が新しい抽選として通知されてしまう。
# 値は初回検知日に対する日数。実際の応募開始日が読める方法は含めない。
FIRST_DETECTION_START_OFFSETS = {
    "yahoo_realtime_detected_open": 0,
    "yahoo_realtime_detected_next_day": 1,
    "yahoo_realtime_amazon_invitation_seen": 0,
    "yahoo_realtime_official_sale_seen": 0,
    "tsutaya_line_official_form_first_seen": 0,
    "snkrdunk_open_invitation_seen": 0,
    "takaratomy_mall_first_seen_available": 0,
    "furuichi_official_open_detected": 0,
    "hobby_search_active_lottery_detected": 0,
}
OBSERVED_START_METHODS = frozenset(FIRST_DETECTION_START_OFFSETS)

# 既存の外部参照との互換性だけ残す。重複判定は取得元共通の集合を使う。
OBSERVED_SOCIAL_START_METHODS = frozenset({
    "yahoo_realtime_detected_open",
    "yahoo_realtime_detected_next_day",
})


def lottery_dedupe_key(case: LotteryCase) -> str:
    if (is_pokemon_30th_cardset(case.game_id, case.canonical_product_key)
            and case.extraction_method in OBSERVED_START_METHODS):
        # 開始日不明の仮日付は取得日か翌日であり、抽選回の識別には使えない。
        # 同じ締切の再告知も一回。締切がなければ個別の応募先か投稿で区別する。
        end_day = (case.end_at.date() if isinstance(case.end_at, datetime) else case.end_at)
        reference = case.source_url or case.official_url
        official_host = (urlsplit(case.official_url).hostname or "").removeprefix("www.")
        if (official_host not in {"x.com", "twitter.com"}
                and not is_shared_retailer_application_url(case.retailer_id, case.official_url)
                and case.official_url):
            # 同じ応募先への再告知は、投稿IDが変わっても一つの募集。
            # 個別の応募リンクがないX投稿や共通案内ページは、従来の投稿IDを使う。
            reference = case.official_url
        anchor = ("deadline:" + end_day.isoformat() if end_day is not None
                  else "notice:" + stable_url_identity(reference))
        if case.extraction_method == "tsutaya_line_official_form_first_seen":
            # 店舗別のLINEフォームは締切が同じでも別の応募機会。
            # 同じフォームの次回募集は、分かっている締切で区別する。
            anchor = "form:" + stable_url_identity(case.official_url)
            if end_day is not None:
                anchor += "|deadline:" + end_day.isoformat()
        return "|".join((
            case.game_id, case.retailer_id, "pokemon_30th_cardset", anchor,
            case.opportunity_kind.value, case.application_round,
        ))
    if (case.game_id == "lorcana" and case.retailer_id == "lorcana_official"
            and case.opportunity_kind != OpportunityKind.LOTTERY
            and not case.extraction_method.startswith("yahoo_realtime_official_restock_")):
        # メーカーの同じ新商品について、開始日の有無や再投稿で通知を増やさない。
        return f"lorcana|lorcana_official|{case.canonical_product_key}|manufacturer_reservation"
    return lottery_dedupe_key_values(
        case.game_id, case.retailer_id, case.product_name,
        case.canonical_product_key, case.start_at,
        OpportunityKind.DIRECT_SALE if case.extraction_method.startswith("additional_product_")
        else case.opportunity_kind,
        application_round=case.application_round,
    )


def lottery_product_matches(first: LotteryCase, second: LotteryCase) -> bool:
    """コードの省略・空白・括弧の違いだけで同じ商品を別扱いしない。"""
    if first.game_id != second.game_id:
        return False
    if is_pokemon_30th_cardset(first.game_id, first.canonical_product_key):
        return is_pokemon_30th_cardset(second.game_id, second.canonical_product_key)
    pattern = {"one_piece_card": _ONE_PIECE_CODE,
               "dragon_ball_fusion_world": _DRAGONBALL_CODE}.get(first.game_id)

    def parts(case: LotteryCase) -> tuple[str, str]:
        name = unicodedata.normalize("NFKC", case.product_name)
        code = pattern.search(f"{case.canonical_product_key} {name}") if pattern else None
        # 引用内にあるコードも先に除く。コードだけの名前はタイトル一致に使わない。
        if pattern:
            name = pattern.sub("", name)
        token = release_title_token(name)
        if case.game_id == "one_piece_card":
            # ONEPIECE/ONE PIECEやブランド名の繰り返し、告知の「など」を除く。
            token = re.sub(r"onepiece|カードゲーム|カード", "", token)
            token = re.sub(r"(?:など|他)$", "", token)
        return code.group(0).upper() if code else "", token

    first_code, first_title = parts(first)
    second_code, second_title = parts(second)
    if first_code and second_code:
        return first_code == second_code
    return bool(first_title and first_title == second_title
                and not is_provisional_product_name(first.product_name)
                and not is_provisional_product_name(second.product_name))


def same_lottery_campaign(first: LotteryCase, second: LotteryCase) -> bool:
    """取得元に依存せず同じ応募機会か照合する。次回・別店舗・別回次は残す。"""
    if ((first.game_id, first.retailer_id, first.opportunity_kind)
            != (second.game_id, second.retailer_id, second.opportunity_kind)
            or first.application_round != second.application_round
            or not lottery_product_matches(first, second)):
        return False
    # カードセット固有のフォーム・締切規則は既存のキーに任せる。
    if is_pokemon_30th_cardset(first.game_id, first.canonical_product_key):
        return lottery_dedupe_key(first) == lottery_dedupe_key(second)

    def day(value: date | datetime) -> date:
        if isinstance(value, datetime):
            return (value.astimezone(ZoneInfo("Asia/Tokyo")).date() if value.tzinfo
                    else value.date())
        return value

    if day(first.start_at) == day(second.start_at):
        return True
    # 推定開始日を実日程へ結び付けるのは、明記された受付期間内の同商品告知だけ。
    # 取得した日が期間内でも、古いX投稿なら別回の履歴を借りない。
    for observed, dated in ((first, second), (second, first)):
        if (observed.opportunity_kind != OpportunityKind.LOTTERY
                or observed.extraction_method not in OBSERVED_START_METHODS
                or dated.extraction_method in OBSERVED_START_METHODS
                or (observed.end_at is not None
                    and dated.end_at is not None
                    and day(observed.end_at) != day(dated.end_at))):
            continue
        # ふるいちの個別ニュースIDは募集単位。開始日を読めなかった経路も
        # 同じ記事の商品なら照合する。商品ページや共通一覧には適用しない。
        article = urlsplit(observed.official_url)
        if (observed.retailer_id == "furuichi"
                and article.hostname in {"furu1.net", "www.furu1.net"}
                and re.fullmatch(r"/news/news_information/[A-Za-z0-9_-]+/?", article.path)
                and stable_url_identity(observed.official_url)
                == stable_url_identity(dated.official_url)):
            return True
        if dated.end_at is None:
            continue
        if not day(dated.start_at) <= day(observed.start_at) <= day(dated.end_at):
            continue
        post = urlsplit(observed.source_url)
        match = re.fullmatch(r"/[^/]+/status/(\d+)/?", post.path)
        if post.hostname not in {"x.com", "twitter.com", "www.x.com", "www.twitter.com"}:
            continue
        if match:
            posted = datetime.fromtimestamp(
                ((int(match[1]) >> 22) + 1288834974657) / 1000, UTC,
            )
            if day(dated.start_at) <= day(posted) <= day(dated.end_at):
                return True
    return False


def lottery_dedupe_key_values(
    game_id: str,
    retailer_id: str,
    product_name: str,
    canonical_product_key: str,
    start_at: date | datetime,
    opportunity_kind: OpportunityKind = OpportunityKind.LOTTERY,
    *,
    application_round: str = "",
) -> str:
    """Identify a campaign across official posts, ticket links and summaries."""
    token = release_title_token(product_name)
    product_haystack = f"{canonical_product_key} {product_name}"
    product_code_pattern = {
        "one_piece_card": _ONE_PIECE_CODE,
        "dragon_ball_fusion_world": _DRAGONBALL_CODE,
    }.get(game_id)
    product_code = (
        product_code_pattern.search(product_haystack)
        if product_code_pattern is not None
        else None
    )
    product_identity = (
        product_code.group(0).upper()
        if product_code is not None
        else token or canonical_product_key
    )
    if is_pokemon_30th_cardset(game_id, canonical_product_key):
        product_identity = "pokemon_30th_cardset"
    if retailer_id == "onepiece_official_shop" or retailer_id.startswith(
        "onepiece_official_shop_"
    ):
        # The national Bandai Namco article and the existing Parks ticket pages
        # describe the same application.  Normalize only for same-run merging;
        # stored case IDs remain untouched.
        retailer_id = "onepiece_official_shop"
    # 同じ抽選をLivePocketでは時刻付き、Xでは日付だけで取得する場合がある。
    # 通知単位では同日開始の同一店舗・同一商品を1件として扱う。
    start_day = start_at.date() if isinstance(start_at, datetime) else start_at
    parts = [
        game_id,
        retailer_id,
        product_identity,
        start_day.isoformat(),
    ]
    if opportunity_kind != OpportunityKind.LOTTERY:
        parts.append(opportunity_kind.value)
    if application_round:
        parts.append("round:" + application_round)
    return "|".join(parts)


__all__ = [
    "is_provisional_product_name",
    "lottery_dedupe_key",
    "lottery_dedupe_key_values",
    "release_dedupe_key",
    "release_dedupe_key_values",
    "release_title_token",
]
