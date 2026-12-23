from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from enum import StrEnum
from hashlib import sha256
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from zoneinfo import ZoneInfo


def stable_url_identity(value: str) -> str:
    """Normalize an article URL while retaining query fields that identify it."""

    parts = urlsplit(value)
    # 同じ投稿の共有URLはX/Twitterの別名や共有用クエリが変わっても同一。
    # フォーム等の識別用クエリには、この正規化を適用しない。
    if (parts.hostname in {"x.com", "twitter.com", "www.x.com", "www.twitter.com",
                           "mobile.twitter.com"}
            and re.fullmatch(r"/[^/]+/status/\d+/?", parts.path)):
        parts = parts._replace(
            scheme="https", netloc="x.com",
            query=urlencode([(key, item) for key, item in parse_qsl(parts.query)
                             if key not in {"s", "t"}]),
        )
    stable_query = urlencode(
        sorted(
            (key, item)
            for key, item in parse_qsl(parts.query, keep_blank_values=True)
            if not key.casefold().startswith(
                ("utm_", "ref", "fbclid", "gclid")
            )
        )
    )
    return urlunsplit(
        (
            parts.scheme.casefold(),
            parts.netloc.casefold(),
            parts.path.rstrip("/") or "/",
            stable_query,
            "",
        )
    )


def is_shared_retailer_application_url(retailer_id: str, value: str) -> bool:
    """These guides/indexes have no campaign identifier and serve multiple draws."""
    parts = urlsplit(value)
    host = parts.netloc.casefold().removeprefix("www.")
    path = parts.path.rstrip("/")
    return (retailer_id, host, path) in {
        ("kids_republic", "kidsrepublic.jp", "/campaign"),
        ("hmv", "hmv.co.jp", ""),
        ("ministop_online", "online.ministop.co.jp", ""),
        ("yodobashi", "limited.yodobashi.com", ""),
        ("yodobashi", "limited.yodobashi.com", "/entry/shared"),
        ("hobby_station", "hbst.net", "/category/news"),
        ("premium_bandai", "onepiece-cardgame.com", "/topics"),
    }


class SourceTier(StrEnum):
    OFFICIAL = "official"
    OFFICIAL_INDIRECT = "official_indirect"
    SECONDARY = "secondary"


class GameId(StrEnum):
    POKEMON = "pokemon_card"
    ONE_PIECE = "one_piece_card"
    DRAGON_BALL = "dragon_ball_fusion_world"
    YU_GI_OH = "yu_gi_oh"
    LORCANA = "lorcana"
    GUNDAM = "gundam_card"


class EventKind(StrEnum):
    LOTTERY = "lottery"
    RELEASE = "release"
    ALERT = "alert"


class OpportunityKind(StrEnum):
    """User-facing kind of a BOX purchase opportunity.

    ``LotteryCase`` is the legacy state object used throughout the monitor.  Keeping
    that object avoids changing every existing lottery identifier, while this field
    lets official maker stores report ordinary order windows without calling them a
    lottery.  Existing records have no field and therefore continue to mean
    ``lottery``.
    """

    LOTTERY = "lottery"
    DIRECT_SALE = "direct_sale"
    DIRECT_SALE_SEEN = "direct_sale_seen"


class GameSupport(StrEnum):
    """How confidently a source can be used for one game.

    ``verified`` and ``prospective`` are eligible for normal parsing.  A
    ``discovery_only`` entry may be fetched as an early-warning source, but it
    must not create a lottery/release by itself.  ``unsupported`` is an
    explicit opt-out and is never parsed for that game.
    """

    VERIFIED = "verified"
    PROSPECTIVE = "prospective"
    DISCOVERY_ONLY = "discovery_only"
    UNSUPPORTED = "unsupported"

    @property
    def parse_enabled(self) -> bool:
        return self in {self.VERIFIED, self.PROSPECTIVE}


class LotteryStartPolicy(StrEnum):
    """How a social source chooses a lottery start date."""

    AUTO = "auto"
    FIRST_DETECTION = "first_detection"
    FIRST_DETECTION_NEXT_DAY = "first_detection_next_day"


class RenderMode(StrEnum):
    HTTP = "http"
    PLAYWRIGHT = "playwright"
    HTTP_THEN_PLAYWRIGHT_IF_EMPTY = "http_then_playwright_if_empty"
    HTTP_THEN_BROWSER_IF_SHELL = "http_then_browser_if_shell"
    HTTP_NO_CHALLENGE_BYPASS = "http_no_challenge_bypass"
    HTTP_THEN_BROWSER_ONCE_NO_CHALLENGE_BYPASS = (
        "http_then_browser_once_no_challenge_bypass"
    )

    @property
    def browser_fallback_enabled(self) -> bool:
        return self in {
            self.HTTP_THEN_PLAYWRIGHT_IF_EMPTY,
            self.HTTP_THEN_BROWSER_IF_SHELL,
            self.HTTP_THEN_BROWSER_ONCE_NO_CHALLENGE_BYPASS,
        }


@dataclass(frozen=True)
class SourceConfig:
    id: str
    name: str
    source_tier: SourceTier
    supported_games: dict[str, GameSupport]
    purposes: list[str]
    enabled: bool
    discovery_urls: list[str]
    start_labels: list[str] = field(default_factory=list)
    render_mode: RenderMode = RenderMode.HTTP
    render_wait_selector: str | None = None
    poll_minutes: int = 10
    selectors: dict[str, list[str]] = field(default_factory=dict)
    expected_elements: list[str] = field(default_factory=list)
    robots_url: str | None = None
    fallback_source_ids: list[str] = field(default_factory=list)
    activation_group: str = "always"
    application_method: str | None = None
    required_store_visits: int | None = None
    lottery_start_policy: LotteryStartPolicy = LotteryStartPolicy.AUTO
    fallback_on_empty_result: bool = False
    # Parser-specific data lives in configuration instead of Python source.
    # This keeps the parser generic and allows the runtime configuration to
    # provide location-specific retailer names, account handles, and URLs.
    parser_kind: str | None = None
    parser_options: dict[str, Any] = field(default_factory=dict)

    def supports(self, game_id: str) -> bool:
        status = self.supported_games.get(game_id)
        if status is None:
            return False
        try:
            parsed = status if isinstance(status, GameSupport) else GameSupport(status)
        except ValueError:
            return False
        return parsed.parse_enabled

    @property
    def parse_game_ids(self) -> set[str]:
        return {game_id for game_id in self.supported_games if self.supports(game_id)}


@dataclass(frozen=True)
class AdditionalProduct:
    # 商品群と別表記を設定で管理する。空の選択リストは全種類を意味する。
    id: str
    name: str
    category: str
    aliases: tuple[str, ...]
    variants: tuple[str, ...] = ()
    selected_variants: tuple[str, ...] = ()
    enabled: bool = True
    # 個別商品名だけでなく、限定商品の系列を拾う。nameで商品名を捕捉する。
    name_patterns: tuple[str, ...] = ()
    require_game_identity: bool = False
    required_keywords: tuple[str, ...] = ()
    exclude_keywords: tuple[str, ...] = ()
    monitor_sales: bool = True
    note: str = ""


@dataclass(frozen=True)
class GameConfig:
    id: GameId
    name: str
    short_name: str
    release_notification_prefix: str
    release_calendar_prefix: str
    lottery_schedule_prefix: str
    lottery_start_prefix: str
    include_keywords: list[str]
    box_product_keywords: list[str]
    box_evidence_patterns: list[str]
    product_exclude_keywords: list[str]
    product_code_patterns: list[str] = field(default_factory=list)
    additional_products: tuple[AdditionalProduct, ...] = ()


@dataclass(frozen=True)
class Config:
    schema_version: int
    timezone: str
    system: dict[str, Any]
    games: dict[str, GameConfig]
    common_terms: dict[str, Any]
    sources: list[SourceConfig]
    enabled_game_ids: frozenset[str] | None = None

    @property
    def active_game_ids(self) -> frozenset[str]:
        """Return games enabled for this run.

        ``None`` keeps programmatic/test configurations backwards compatible:
        all games declared in that configuration remain active unless the
        operator-facing switch explicitly narrows them.
        """

        if self.enabled_game_ids is None:
            return frozenset(self.games)
        return self.enabled_game_ids


@dataclass(frozen=True)
class ClassifiedProduct:
    game_id: str
    product_name: str
    product_category: str
    is_box: bool
    canonical_product_key: str
    evidence: list[str]
    exclude_reasons: list[str]
    explicitly_selected: bool = False

    @property
    def is_target(self) -> bool:
        # カードセットをBOXだと偽らず、抽選対象かどうかを別に判定する。
        return self.is_box or self.explicitly_selected


@dataclass(frozen=True)
class LotteryCase:
    game_id: str
    retailer_id: str
    retailer_name: str
    product_name: str
    product_category: str
    canonical_product_key: str
    start_at: datetime | date
    official_url: str
    source_url: str
    source_tier: SourceTier
    extraction_method: str
    confidence: str
    case_id: str = ""
    opportunity_kind: OpportunityKind = OpportunityKind.LOTTERY
    end_at: datetime | date | None = None
    result_at: datetime | date | None = None
    application_round: str = ""

    def with_id(self) -> LotteryCase:
        if (self.game_id == "lorcana" and self.retailer_id == "lorcana_official"
                and self.opportunity_kind != OpportunityKind.LOTTERY
                and not self.extraction_method.startswith("yahoo_realtime_official_restock_")):
            # メーカーの新商品予約は、予告・開始・再告知をまとめて1回通知。
            # 店舗の再入荷や抽選には適用せず、別商品は商品キーで区別する。
            raw = "|".join((
                self.game_id, self.retailer_id, self.canonical_product_key,
                "manufacturer_reservation",
            ))
            return self.__class__(**{**self.__dict__, "case_id": sha256(raw.encode()).hexdigest()})
        durable_retailer_url = ""
        official_parts = urlsplit(self.official_url)
        official_host = official_parts.netloc.casefold().removeprefix("www.")
        if self.retailer_id == "amazon_jp" and official_host == "amazon.co.jp":
            amazon_match = re.search(
                r"/(?:dp|gp/product)/([A-Z0-9]{10})(?:[/?]|$)",
                official_parts.path + ("?" if official_parts.query else ""),
                re.I,
            )
            if amazon_match:
                durable_retailer_url = (
                    "https://www.amazon.co.jp/dp/"
                    + amazon_match.group(1).upper()
                )
        elif (
            self.retailer_id == "furuichi"
            and official_host == "furu1.net"
            and re.fullmatch(
                r"/news/news_information/[A-Za-z0-9_-]+/?",
                official_parts.path,
            )
        ):
            durable_retailer_url = (
                "https://www.furu1.net" + official_parts.path.rstrip("/")
            )

        # キャンペーン固有の応募先は、告知ごとに変わる投稿IDより安定する。
        if (self.retailer_id == "dmm_myca" and self.product_category == "福袋"
                and official_host == "myca.dmm.com"
                and re.fullmatch(r"/campaign/fukubukuro-[a-zA-Z0-9_-]+", official_parts.path)):
            durable_retailer_url = self.official_url

        source_parts = urlsplit(self.source_url)
        source_segments = [part for part in source_parts.path.split("/") if part]
        has_article_status_id = any(
            part == "status"
            and index + 1 < len(source_segments)
            and source_segments[index + 1].isdigit()
            for index, part in enumerate(source_segments)
        )
        if self.retailer_id == "amazon_jp" and not durable_retailer_url:
            # Xの短縮URLをAmazon商品URLへ展開できない場合でも、同じBOXの
            # 再投稿を別案件にしない。商品コードはidentity_partsへ別途入る。
            article_identity = "amazon-product-key"
        else:
            identity_url = durable_retailer_url or (
                self.source_url
                if has_article_status_id
                else self.official_url or self.source_url
            )
            article_identity = stable_url_identity(identity_url)
        identity_parts = [
            self.game_id,
            self.retailer_id,
            self.canonical_product_key,
            article_identity,
        ]
        if self.retailer_id == "rakuten_books" and self.opportunity_kind == OpportunityKind.LOTTERY:
            # 楽天は商品ページを次回抽選にも再利用する。日付を識別子へ含めて、
            # 前回の通知済み履歴や集約予定で次回の抽選を抑制しない。
            start_day = (
                self.start_at.astimezone(ZoneInfo("Asia/Tokyo")).date()
                if isinstance(self.start_at, datetime) and self.start_at.tzinfo
                else self.start_at.date() if isinstance(self.start_at, datetime)
                else self.start_at
            )
            identity_parts.append("rakuten_draw:" + start_day.isoformat())
        if self.application_round:
            # 同じ通販URLで行われる1次・2次の抽選を別の応募機会として保存する。
            identity_parts.append(self.application_round)
        if (self.extraction_method.startswith("additional_product_")
                and not has_article_status_id
                and self.opportunity_kind == OpportunityKind.DIRECT_SALE):
            # Maker stores reuse a product page for later preorder windows.
            start_day = (
                self.start_at.date() if isinstance(self.start_at, datetime) else self.start_at
            )
            identity_parts.append("sale_window:" + start_day.isoformat())
        if not has_article_status_id and is_shared_retailer_application_url(
            self.retailer_id, self.official_url,
        ):
            # 補助まとめに個別の応募URLがない時、同じ案内URLを使う
            # 翌月の同商品抽選まで「通知済み」にしない。
            start_day = (
                self.start_at.date() if isinstance(self.start_at, datetime) else self.start_at
            )
            identity_parts.append(start_day.isoformat())
        # Preserve every historical lottery ID.  Only newly introduced ordinary
        # official-store sales need a kind suffix so a sale and a lottery for the
        # same product page cannot suppress one another.
        if self.opportunity_kind != OpportunityKind.LOTTERY:
            # A later OCR/page recovery may reveal an initially unknown start.
            # Keep the new exception sale's delivery identity through that upgrade.
            identity_parts.append(
                OpportunityKind.DIRECT_SALE.value
                if self.extraction_method.startswith("additional_product_")
                else self.opportunity_kind.value
            )
        raw = "|".join(identity_parts)
        return self.__class__(**{**self.__dict__, "case_id": sha256(raw.encode()).hexdigest()})


@dataclass(frozen=True)
class Release:
    game_id: str
    product_name: str
    product_category: str
    canonical_product_key: str
    release_date: date | None
    release_month: str | None
    official_url: str
    source_url: str
    source_tier: SourceTier
    extraction_method: str
    confidence: str
    release_id: str = ""

    def with_id(self) -> Release:
        raw = f"{self.game_id}|{self.canonical_product_key}"
        return self.__class__(**{**self.__dict__, "release_id": sha256(raw.encode()).hexdigest()})


@dataclass(frozen=True)
class Alert:
    game_id: str | None
    source_id: str
    target_url: str
    title: str
    related_terms: list[str]
    reason_code: str
    change_summary: str
    http_status: int | None
    manual_check_url: str
    fingerprint: str = ""
    # 同じ障害IDのまま、主経路の解析状況によって初回通知を判断する。
    primary_verified: bool = False

    def with_fingerprint(self) -> Alert:
        """Build an incident ID that is stable when user-facing wording changes.

        The source, reason and normalized manual-check URL identify the problem.
        Titles and summaries are display text and may change between otherwise
        identical runs, so including them would bypass notification suppression.
        """

        identity_url = stable_url_identity(self.manual_check_url or self.target_url)
        raw = "|".join([self.source_id, identity_url, self.reason_code])
        return self.__class__(**{**self.__dict__, "fingerprint": sha256(raw.encode()).hexdigest()})
