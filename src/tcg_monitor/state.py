from __future__ import annotations

import base64
import gzip
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from tcg_monitor.game_modes import LEGACY_ENABLED_GAME_IDS
from tcg_monitor.identity import (
    OBSERVED_START_METHODS,
    is_pokemon_30th_cardset,
    is_provisional_product_name,
    lottery_dedupe_key,
    lottery_dedupe_key_values,
    lottery_product_matches,
    release_dedupe_key,
    release_dedupe_key_values,
    release_title_token,
    same_lottery_campaign,
)
from tcg_monitor.models import (
    LotteryCase,
    OpportunityKind,
    Release,
    is_shared_retailer_application_url,
    stable_url_identity,
)

SCHEMA_VERSION = 3
ALERT_RETENTION_DAYS = 30
OCR_RETENTION_DAYS = 90
DELIVERY_RETENTION_DAYS = 730
HTTP_CACHE_RETENTION_DAYS = 90
OCR_COMPRESSION_MIN_BYTES = 100_000
# The two OCR caches are rebuildable. Bound each together with its metadata,
# independent of the Git limit and without touching delivery/calendar history.
OCR_CACHE_BUDGET_BYTES = 16 * 1024 * 1024



def _pack_ocr_caches(data: dict[str, Any]) -> dict[str, Any]:
    """通知台帳は普通のJSONのまま、大きい文字読取り結果だけ可逆圧縮する。"""
    packed = dict(data)
    compressed: dict[str, str] = {}
    for name in ("ocr_cache", "fxembed_ocr_cache"):
        raw = json.dumps(data.get(name, {}), ensure_ascii=False,
                         separators=(",", ":"), allow_nan=False).encode("utf-8")
        if len(raw) < OCR_COMPRESSION_MIN_BYTES:
            continue
        compressed[name] = base64.b64encode(gzip.compress(raw, compresslevel=1, mtime=0)).decode()
        packed[name] = {}
    if compressed:
        packed["compressed_ocr_caches"] = {"encoding": "gzip-base64-v1", "fields": compressed}
    return packed


def _unpack_ocr_caches(data: dict[str, Any]) -> None:
    compressed = data.pop("compressed_ocr_caches", None)
    if compressed is None:
        return  # 以前の非圧縮JSONも、そのまま読み込める。
    if (not isinstance(compressed, dict)
            or compressed.get("encoding") != "gzip-base64-v1"
            or not isinstance(compressed.get("fields"), dict)):
        raise ValueError("monitor_stateのOCR圧縮形式が不正です")
    for name, value in compressed["fields"].items():
        if name not in {"ocr_cache", "fxembed_ocr_cache"} or not isinstance(value, str):
            raise ValueError("monitor_stateのOCR圧縮フィールドが不正です")
        # 壊れた圧縮データを空キャッシュとして扱わず、保存前の検査でも止める。
        restored = json.loads(gzip.decompress(base64.b64decode(value, validate=True)))
        if (not isinstance(restored, dict)
                or not all(isinstance(k, str) and isinstance(v, str) for k, v in restored.items())
                or data.get(name)):
            raise ValueError("monitor_stateのOCR圧縮内容が不正です")
        data[name] = restored


def _trim_ocr_cache(
    cache: dict[str, Any], metadata: dict[str, Any], budget: int,
) -> None:
    def size(key: str) -> int:
        # Count both on-disk entries before compression, including key duplication.
        return sum(
            len(json.dumps({key: table[key]}, ensure_ascii=False,
                           separators=(",", ":")).encode("utf-8"))
            for table in (cache, metadata) if key in table
        )

    def updated_at(key: str) -> datetime:
        record = metadata.get(key)
        stamp = _timestamp(record.get("updated_at")) if isinstance(record, dict) else None
        return stamp or datetime.min.replace(tzinfo=UTC)

    keys = cache.keys() | metadata.keys()
    sizes = {key: size(key) for key in keys}
    remaining = sum(sizes.values())
    if remaining <= budget:
        return
    # Evict oldest first; malformed/missing timestamps are the least useful.
    for key in sorted(keys, key=lambda key: (updated_at(key), key)):
        cache.pop(key, None)
        metadata.pop(key, None)
        remaining -= sizes[key]
        if remaining <= budget:
            break


def _default_data() -> dict[str, Any]:
    return {
        "schema_version": SCHEMA_VERSION,
        "baseline_complete": False,
        "armed": False,
        "seen_cases": {},
        "seen_releases": {},
        "purchase_reviews": {},
        "ocr_cache": {},
        "ocr_cache_meta": {},
        "fxembed_ocr_cache": {},
        "fxembed_ocr_cache_meta": {},
        "fxembed_watermarks": {},
        "ocr_pending": {},
        "delivery_journal": {},
        "alerts": {},
        "monitors": {},
        "http_cache": {},
        "calendar_sync": {},
        "case_id_migrations": {},
        "last_run_summary": {},
        # Existing installations predate the per-game switch. Treat only the
        # original three titles as previously enabled so newly added games can
        # baseline visible lotteries once instead of sending a backlog burst.
        "enabled_game_ids": sorted(LEGACY_ENABLED_GAME_IDS),
    }


def _timestamp(value: object) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _mapping(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


@dataclass
class MonitorState:
    path: Path
    data: dict[str, Any] = field(default_factory=_default_data)

    @classmethod
    def load(cls, path: str | Path = "monitor_state.json") -> MonitorState:
        state_path = Path(path)
        if not state_path.exists():
            return cls(state_path)
        loaded = json.loads(state_path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            raise ValueError("monitor_state.jsonのルートはJSONオブジェクトである必要があります")
        _unpack_ocr_caches(loaded)
        version = int(loaded.get("schema_version", 1))
        if version > SCHEMA_VERSION:
            raise ValueError(
                f"未対応のmonitor_state schema_versionです: {version} > {SCHEMA_VERSION}"
            )
        defaults = _default_data()
        for key, value in defaults.items():
            loaded.setdefault(key, value)
        for key in (
            "seen_cases",
            "seen_releases",
            "purchase_reviews",
            "ocr_cache",
            "ocr_cache_meta",
            "fxembed_ocr_cache",
            "fxembed_ocr_cache_meta",
            "fxembed_watermarks",
            "ocr_pending",
            "delivery_journal",
            "alerts",
            "monitors",
            "http_cache",
            "calendar_sync",
            "case_id_migrations",
            "last_run_summary",
        ):
            if not isinstance(loaded.get(key), dict):
                raise ValueError(f"monitor_stateの{key}はJSONオブジェクトである必要があります")
        if not isinstance(loaded.get("enabled_game_ids"), list) or not all(
            isinstance(value, str) for value in loaded["enabled_game_ids"]
        ):
            raise ValueError("monitor_stateのenabled_game_idsは文字列配列である必要があります")
        loaded["schema_version"] = SCHEMA_VERSION
        migrated_at = datetime.fromtimestamp(state_path.stat().st_mtime, UTC).isoformat()
        ocr_cache = _mapping(loaded.get("ocr_cache"))
        ocr_metadata = _mapping(loaded.get("ocr_cache_meta"))
        for cache_key in ocr_cache:
            ocr_metadata.setdefault(cache_key, {"updated_at": migrated_at})
        journal = _mapping(loaded.get("delivery_journal"))
        for record in journal.values():
            if isinstance(record, dict):
                record.setdefault("updated_at", migrated_at)
        return cls(state_path, loaded)

    def _validate_serialized(self, serialized: str) -> None:
        decoded = json.loads(serialized)
        if not isinstance(decoded, dict):
            raise ValueError("monitor_stateの直列化結果がJSONオブジェクトではありません")
        if decoded.get("schema_version") != SCHEMA_VERSION:
            raise ValueError("monitor_state schema_versionが不正です")
        _unpack_ocr_caches(decoded)

    def save(self, now: datetime | None = None) -> None:
        """Atomically replace the state only after a complete JSON round-trip."""

        self.prune(now)
        serialized = json.dumps(
            _pack_ocr_caches(self.data),
            ensure_ascii=False,
            # 台帳・予定IDは平文JSONを保ち、連動する診断・在庫処理も従来通り読む。
            separators=(",", ":"),
            sort_keys=True,
            default=str,
            allow_nan=False,
        )
        self._validate_serialized(serialized)
        temporary = self.path.with_name(f"{self.path.name}.tmp")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with temporary.open("w", encoding="utf-8") as handle:
                handle.write(serialized)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            # os.replace is atomic when the temporary file is in the same directory.
            os.replace(temporary, self.path)
        except Exception:
            temporary.unlink(missing_ok=True)
            raise

    def prune(self, now: datetime | None = None) -> None:
        current = now or datetime.now(UTC)

        alerts = _mapping(self.data.setdefault("alerts", {}))
        alert_cutoff = current - timedelta(days=ALERT_RETENTION_DAYS)
        for fingerprint, record in list(alerts.items()):
            if not isinstance(record, dict) or record.get("status") != "resolved":
                continue
            resolved_at = _timestamp(
                record.get("resolved_at") or record.get("last_seen_at")
            )
            if resolved_at and resolved_at < alert_cutoff:
                del alerts[fingerprint]

        ocr_cache = _mapping(self.data.setdefault("ocr_cache", {}))
        ocr_pending = _mapping(self.data.setdefault("ocr_pending", {}))
        ocr_cutoff = current - timedelta(days=OCR_RETENTION_DAYS)
        # A cached OCR result and a pending OCR failure are contradictory.
        # Heal old state even when the original social post has left the
        # provider's current search results and is no longer parsed again.
        for cache_key in list(ocr_pending):
            if str(ocr_cache.get(cache_key) or "").strip():
                del ocr_pending[cache_key]
        for cache_name, meta_name in (("ocr_cache", "ocr_cache_meta"),
                                      ("fxembed_ocr_cache", "fxembed_ocr_cache_meta")):
            provider_cache = _mapping(self.data.setdefault(cache_name, {}))
            provider_meta = _mapping(self.data.setdefault(meta_name, {}))
            for cache_key, record in list(provider_meta.items()):
                updated_at = (
                    _timestamp(record.get("updated_at")) if isinstance(record, dict) else None
                )
                if updated_at and updated_at < ocr_cutoff:
                    provider_cache.pop(cache_key, None)
                    del provider_meta[cache_key]
            _trim_ocr_cache(provider_cache, provider_meta, OCR_CACHE_BUDGET_BYTES)
        for cache_key, record in list(ocr_pending.items()):
            updated_at = (
                _timestamp(record.get("last_seen_at"))
                if isinstance(record, dict)
                else None
            )
            if updated_at and updated_at < ocr_cutoff:
                del ocr_pending[cache_key]

        http_cache = _mapping(self.data.setdefault("http_cache", {}))
        http_cutoff = current - timedelta(days=HTTP_CACHE_RETENTION_DAYS)
        for url, record in list(http_cache.items()):
            checked_at = (
                _timestamp(record.get("checked_at"))
                if isinstance(record, dict)
                else None
            )
            if checked_at and checked_at < http_cutoff:
                del http_cache[url]

        journal = _mapping(self.data.setdefault("delivery_journal", {}))
        delivery_cutoff = current - timedelta(days=DELIVERY_RETENTION_DAYS)
        for key, record in list(journal.items()):
            updated_at = _timestamp(record.get("updated_at")) if isinstance(record, dict) else None
            if (
                updated_at
                and updated_at < delivery_cutoff
                and isinstance(record, dict)
                and record.get("status") == "complete"
            ):
                del journal[key]

    def mark_baseline(self) -> None:
        self.data["baseline_complete"] = True
        self.save()

    def arm(self) -> None:
        if not self.data.get("baseline_complete"):
            raise RuntimeError("baseline is required before arm")
        self.data["armed"] = True
        self.save()

    def delivered(self, key: str) -> bool:
        return key in _mapping(self.data.setdefault("delivery_journal", {}))

    def mark_delivered(self, key: str, status: str = "complete") -> None:
        journal = _mapping(self.data.setdefault("delivery_journal", {}))
        journal[key] = {
            "status": status,
            "updated_at": datetime.now(UTC).isoformat(),
        }
        self.save()

    def record_monitor(
        self,
        source_id: str,
        values: Mapping[str, object],
        *,
        success: bool,
        recorded_at: datetime | None = None,
    ) -> None:
        now = recorded_at or datetime.now(UTC)
        monitors = _mapping(self.data.setdefault("monitors", {}))
        previous = _mapping(monitors.get(source_id))
        current_http_status = values.get("http_status")
        last_http_status = (
            current_http_status
            if current_http_status is not None
            else previous.get("last_http_status", previous.get("http_status"))
        )
        record = {
            "last_success_at": now.isoformat()
            if success
            else previous.get("last_success_at"),
            "last_fetch_at": values.get("last_fetch_at")
            or previous.get("last_fetch_at"),
            "consecutive_failures": 0
            if success
            else int(previous.get("consecutive_failures", 0)) + 1,
            # ``http_status`` is strictly the current run.  Keeping an old 200
            # beside a new connection timeout made outages look contradictory.
            # ``last_http_status`` retains the historical diagnostic value.
            "http_status": current_http_status,
            "last_http_status": last_http_status,
            "fetch_method": values.get("fetch_method"),
            "duration_ms": values.get("duration_ms", 0),
            "fetch_duration_ms": values.get("fetch_duration_ms", 0),
            "fetched_pages": values.get("fetched_pages", 0),
            "parsed_count": values.get("parsed_count", 0),
            "candidate_runs": int(previous.get("candidate_runs", 0))
            + (1 if int(str(values.get("parsed_count") or 0)) > 0 else 0),
            "last_candidate_at": now.isoformat()
            if int(str(values.get("parsed_count") or 0)) > 0
            else previous.get("last_candidate_at"),
            "evidence_since": previous.get("evidence_since") or now.isoformat(),
            "routes": values.get("routes", {}),
            "retailer_ids": values.get("retailer_ids", []),
            "release_game_ids": values.get("release_game_ids", []),
            "excluded_count": values.get("excluded_count", 0),
            "outcome": "success" if success else "failed",
            "last_error": values.get("last_error"),
            "failure_cause": values.get("failure_cause"),
            "failure_attempts": values.get("failure_attempts"),
            "prior_failure_cause": values.get("prior_failure_cause"),
            "prior_failure_attempts": values.get("prior_failure_attempts"),
        }
        # 過去に実際に候補を生成したURLのみ、実証済み履歴として引き継ぐ。
        evidence = dict(_mapping(previous.get("route_evidence")))
        for url, raw in _mapping(values.get("routes")).items():
            route = _mapping(raw)
            if int(route.get("parsed_count") or 0) > 0:
                evidence[url] = {"last_candidate_at": now.isoformat()}
        record["route_evidence"] = evidence
        monitors[source_id] = record
        self.save()

    def record_monitor_coverage(
        self,
        covered_sources: Mapping[str, list[str]],
    ) -> None:
        """Mark raw source failures whose verified coverage used alternatives."""

        if not covered_sources:
            return
        monitors = _mapping(self.data.setdefault("monitors", {}))
        changed = False
        for source_id, fallback_ids in covered_sources.items():
            record = _mapping(monitors.get(source_id))
            if not record:
                continue
            record["outcome"] = "degraded"
            record["coverage_status"] = "covered_by_fallback"
            record["healthy_fallbacks"] = list(fallback_ids)
            monitors[source_id] = record
            changed = True
        if changed:
            self.save()

    def record_run_summary(self, summary: Mapping[str, object]) -> None:
        self.data["last_run_summary"] = {
            **summary,
            "recorded_at": datetime.now(UTC).isoformat(),
        }
        self.save()

    def migrate_case_identity(self, case: LotteryCase) -> str | None:
        """Move one legacy start-based case to the stable article-based ID.

        The old ID is retained as the Calendar identity so an already-created
        Google event is updated instead of inserting a second event.
        """

        seen_cases = _mapping(self.data.setdefault("seen_cases", {}))
        current_record = seen_cases.get(case.case_id)
        if current_record is not None:
            self._drop_same_event_provisional_duplicates(case, seen_cases)

        # 店舗ニュース一覧の共通URLは同一募集の根拠にならない。
        # 個別の応募URL、または店舗・商品・開始日の組み合わせで履歴を照合する。
        current_urls = {
            stable_url_identity(value)
            for value in (case.official_url, case.source_url)
            if value
            and not is_shared_retailer_application_url(case.retailer_id, value)
        }
        same_family: list[tuple[str, dict[str, Any]]] = []
        same_article: list[tuple[str, dict[str, Any]]] = []
        same_product_without_article: list[tuple[str, dict[str, Any]]] = []
        same_campaign: list[tuple[str, dict[str, Any]]] = []
        campaign_alias_ids: set[str] = set()
        campaign_key = lottery_dedupe_key(case)
        for old_id, raw_record in seen_cases.items():
            if old_id == case.case_id or not isinstance(raw_record, dict):
                continue
            if current_record is not None and is_provisional_product_name(
                str(raw_record.get("product_name") or "")
            ):
                # 既知案件の仮商品名は上の専用処理で、予定の履歴を確認済み。
                continue
            additional_sale = (
                case.extraction_method.startswith("additional_product_")
                and str(raw_record.get("extraction_method") or "").startswith("additional_product_")
            )
            old_kind = str(raw_record.get("opportunity_kind") or "lottery")
            compatible_sale_kind = additional_sale and old_kind in {
                OpportunityKind.DIRECT_SALE.value, OpportunityKind.DIRECT_SALE_SEEN.value,
            } and case.opportunity_kind != OpportunityKind.LOTTERY
            if (
                raw_record.get("game_id") != case.game_id
                or raw_record.get("retailer_id") != case.retailer_id
                or (old_kind != case.opportunity_kind.value and not compatible_sale_kind)
            ):
                continue
            if (case.application_round and raw_record.get("application_round")
                    and raw_record["application_round"] != case.application_round):
                continue
            if case.retailer_id == "rakuten_books":
                # 商品URLが共通でも、確定した開始日が違えば別の抽選。
                # 同日分の旧IDは引き継ぎ、開始日不明からの補完は従来どおり。
                old_start_at = _timestamp(raw_record.get("start_at"))
                start_day = (case.start_at.astimezone(ZoneInfo("Asia/Tokyo")).date()
                             if isinstance(case.start_at, datetime) and case.start_at.tzinfo
                             else case.start_at.date() if isinstance(case.start_at, datetime)
                             else case.start_at)
                unknown_start = OBSERVED_START_METHODS & {
                    case.extraction_method, str(raw_record.get("extraction_method") or ""),
                }
                if (old_start_at is not None and not unknown_start
                        and old_start_at.astimezone(ZoneInfo("Asia/Tokyo")).date() != start_day):
                    continue
            same_sale_end = case.end_at is not None and (
                str(raw_record.get("end_at") or "")[:10] == case.end_at.isoformat()[:10]
            )
            old_urls = {
                stable_url_identity(str(value))
                for value in (raw_record.get("official_url"), raw_record.get("source_url"))
                if value
                and not is_shared_retailer_application_url(case.retailer_id, str(value))
            }
            cardset_pair = (
                is_pokemon_30th_cardset(case.game_id, case.canonical_product_key)
                and is_pokemon_30th_cardset(
                    case.game_id, str(raw_record.get("canonical_product_key") or "")
                )
            )
            observed_cardset_pair = cardset_pair and bool(OBSERVED_START_METHODS & {
                case.extraction_method, str(raw_record.get("extraction_method") or ""),
            })
            if (observed_cardset_pair
                    and case.application_round != str(raw_record.get("application_round") or "")):
                # 仮日付の一致だけで回次省略を補完すると、次の募集まで通知済みになる。
                continue
            if (case.extraction_method == "tsutaya_line_official_form_first_seen"
                    and raw_record.get("extraction_method") == case.extraction_method
                    and stable_url_identity(case.official_url)
                    != stable_url_identity(str(raw_record.get("official_url") or ""))):
                # 同じ締切でも、別の店舗用フォームへ配信済み履歴を移さない。
                continue
            # 明示された締切が変われば、同じURL・開始日でも次回の募集として残す。
            if (cardset_pair and case.end_at is not None and raw_record.get("end_at")
                    and not same_sale_end):
                continue
            same_cardset_observation = observed_cardset_pair and (
                same_sale_end or bool(current_urls & old_urls)
            )
            if observed_cardset_pair and not same_cardset_observation:
                # 仮日付が偶然同じでも、別の締切や別の告知へ履歴を移さない。
                continue
            if (additional_sale and old_kind == OpportunityKind.DIRECT_SALE.value
                    and case.opportunity_kind == OpportunityKind.DIRECT_SALE
                    and str(raw_record.get("start_at") or "")[:10]
                    != case.start_at.isoformat()[:10] and not same_sale_end):
                # A new dated order window on a reused item URL is a new opportunity.
                continue
            # 本文/画像で明記された受付期間と商品名を、別経路の同じ告知へ照合する。
            # 商品コード省略や仮開始日の違いを救済するが、別回次・古い投稿は通さない。
            def saved_day(name: str, record: dict[str, Any] = raw_record) -> date | None:
                try:
                    return date.fromisoformat(str(record.get(name) or "")[:10])
                except ValueError:
                    return None

            saved_start = saved_day("start_at")
            matched_campaign = saved_start is not None and same_lottery_campaign(case, replace(
                case, product_name=str(raw_record.get("product_name") or ""),
                canonical_product_key=str(raw_record.get("canonical_product_key") or ""),
                start_at=saved_start, end_at=saved_day("end_at"),
                source_url=str(raw_record.get("source_url") or ""),
                official_url=str(raw_record.get("official_url") or ""),
                extraction_method=str(raw_record.get("extraction_method") or ""),
                application_round=str(raw_record.get("application_round") or ""),
            ))
            if matched_campaign:
                same_campaign.append((old_id, raw_record))
            if (
                is_shared_retailer_application_url(case.retailer_id, case.official_url)
                and str(raw_record.get("start_at") or "")[:10]
                != case.start_at.isoformat()[:10]
                and not same_cardset_observation
                and not matched_campaign
            ):
                continue
            # 公式投稿と補助記事のURLが異なっても、同じ店舗・商品・開始日
            # の回なら、前の巡回の配信済み履歴を引き継ぐ。
            try:
                old_start = date.fromisoformat(str(raw_record.get("start_at") or "")[:10])
            except ValueError:
                old_start = None
            if old_start is not None and not is_provisional_product_name(
                str(raw_record.get("product_name") or "")
            ):
                old_campaign_key = lottery_dedupe_key_values(
                    case.game_id, case.retailer_id,
                    str(raw_record.get("product_name") or ""),
                    str(raw_record.get("canonical_product_key") or ""),
                    old_start,
                    OpportunityKind.DIRECT_SALE if additional_sale else case.opportunity_kind,
                    application_round=case.application_round,
                )
                if old_campaign_key == campaign_key:
                    same_campaign.append((old_id, raw_record))
                elif matched_campaign:
                    campaign_alias_ids.add(old_id)
            if (
                is_pokemon_30th_cardset(case.game_id, case.canonical_product_key)
                and str(raw_record.get("start_at") or "")[:10]
                != case.start_at.isoformat()[:10]
                and not same_cardset_observation
                and not (
                    case.extraction_method == "tsutaya_line_official_form_first_seen"
                    and raw_record.get("extraction_method")
                    == "tsutaya_line_official_form_first_seen"
                    and stable_url_identity(str(raw_record.get("official_url") or ""))
                    == stable_url_identity(case.official_url)
                )
            ):
                continue
            # 旧版で9種を個別通知していても、その配信履歴を共通商品へ引き継ぐ。
            # URLが種類別でも同じ店舗・開始日の回だけをまとめ、次回の抽選は残す。
            if (
                is_pokemon_30th_cardset(case.game_id, case.canonical_product_key)
                and is_pokemon_30th_cardset(
                    case.game_id, str(raw_record.get("canonical_product_key") or "")
                )
                and (str(raw_record.get("start_at") or "")[:10]
                     == case.start_at.isoformat()[:10] or same_cardset_observation)
            ):
                same_family.append((old_id, raw_record))
            if (case.retailer_id == "yamada_denki"
                    and stable_url_identity(str(raw_record.get("source_url") or ""))
                    != stable_url_identity(case.source_url)
                    and str(raw_record.get("start_at") or "")[:10]
                    != case.start_at.isoformat()[:10]):
                # アプリ紹介URLは毎回同じ。情報源の交代では同じ開始日の
                # 配信履歴を引き継ぐが、次回の同商品抽選まで通知済みにしない。
                continue
            if current_urls & old_urls:
                same_article.append((old_id, raw_record))
            same_amazon_product = (
                case.retailer_id == "amazon_jp"
                and raw_record.get("canonical_product_key")
                == case.canonical_product_key
            )
            if (
                raw_record.get("canonical_product_key")
                == case.canonical_product_key
                and (
                    not current_urls
                    or not old_urls
                    or same_amazon_product
                )
            ):
                # Amazon招待は短縮URLや記事URLが投稿ごとに変わる。同じ商品
                # コードなら既存の配信履歴を引き継ぎ、再通知を防ぐ。
                same_product_without_article.append((old_id, raw_record))

        product_ids = {
            old_id
            for old_id, raw_record in same_article
            if raw_record.get("canonical_product_key") == case.canonical_product_key
        }
        exact_candidates = [
            candidate for candidate in same_article if candidate[0] in product_ids
        ]
        current_product_token = release_title_token(case.product_name)
        title_candidates = [
            candidate
            for candidate in same_article
            if current_product_token
            and lottery_product_matches(case, replace(
                case, product_name=str(candidate[1].get("product_name") or ""),
                canonical_product_key=str(candidate[1].get("canonical_product_key") or ""),
            ))
        ]
        if same_family:
            candidates = same_family
        elif exact_candidates:
            candidates = exact_candidates
        elif title_candidates:
            candidates = title_candidates
        elif same_campaign:
            candidates = same_campaign
        elif len(same_article) == 1 and is_provisional_product_name(
            str(same_article[0][1].get("product_name") or "")
        ):
            candidates = same_article
        elif (
            case.retailer_id == "amazon_jp"
            and same_product_without_article
        ) or len(same_product_without_article) == 1:
            candidates = same_product_without_article
        else:
            return None
        candidates = list({old_id: (old_id, record)
                           for old_id, record in [*candidates, *same_campaign]}.values())
        if not case.application_round and len({
            record["application_round"] for _, record in candidates
            if record.get("application_round")
        }) > 1:
            # 回次省略の告知を根拠に、明記された複数の回次の履歴を吸収しない。
            return None
        if isinstance(current_record, dict):
            candidates.append((case.case_id, current_record))

        journal = _mapping(self.data.setdefault("delivery_journal", {}))

        def candidate_score(candidate: tuple[str, dict[str, Any]]) -> tuple[int, str, str]:
            old_id, previous = candidate
            delivery_records = [
                _mapping(journal.get(f"lottery:{kind}:{old_id}"))
                for kind in ("started", "scheduled")
            ]
            delivered = any(record.get("status") == "complete" for record in delivery_records)
            updated_at = max(
                (str(record.get("updated_at") or "") for record in delivery_records),
                default="",
            )
            return (int(delivered), updated_at, str(previous.get("start_at") or ""))

        observed_cardset = (
            is_pokemon_30th_cardset(case.game_id, case.canonical_product_key)
            and any(record.get("extraction_method") in OBSERVED_START_METHODS
                    for _, record in candidates)
        )
        preserve_first_delivery = observed_cardset or any(
            candidate_id in campaign_alias_ids for candidate_id, _ in candidates
        )
        if preserve_first_delivery:
            # 旧版で重複送信した場合は最初の成功履歴を採用し、仮日付も固定する。
            old_id, previous = min(candidates, key=lambda candidate: (
                -candidate_score(candidate)[0],
                candidate_score(candidate)[1] or "9999",
                candidate_score(candidate)[2],
            ))
        else:
            old_id, previous = max(candidates, key=candidate_score)
        equivalent_ids = [candidate_id for candidate_id, _ in candidates]
        migrated = {**previous, "case_id": case.case_id}
        seen_cases[case.case_id] = migrated
        for candidate_id in equivalent_ids:
            if candidate_id != case.case_id:
                seen_cases.pop(candidate_id, None)

        migrations = _mapping(self.data.setdefault("case_id_migrations", {}))
        prior_migration = _mapping(migrations.get(old_id))
        existing_sync = _mapping(self.data.setdefault("calendar_sync", {}))
        # 重複IDごとに作られた予定は、履歴だけ捨てるとカレンダーに残り続ける。
        # 最初の成功予定を残し、ほかの監視所有予定を安全な削除の待ち行列へ引き継ぐ。
        duplicate_events: dict[str, Any] = {}
        legacy_deliveries: dict[str, Any] = {}
        for candidate_id in equivalent_ids:
            migration = _mapping(migrations.get(candidate_id))
            duplicate_events.update(_mapping(migration.get("duplicate_calendar_events")))
            legacy_deliveries.update(_mapping(migration.get("legacy_deliveries")))
            if preserve_first_delivery:
                for kind in ("started", "scheduled"):
                    key = f"lottery:{kind}:{candidate_id}"
                    if key in journal:
                        legacy_deliveries[key] = dict(_mapping(journal[key]))
        kept_sync = _mapping(existing_sync.get(f"lottery:{old_id}"))
        if not kept_sync:
            kept_sync = _mapping(existing_sync.get(f"lottery:{case.case_id}"))
        kept_event_id = str(kept_sync.get("event_id") or "")
        result_history = self.migrate_result_history(case.case_id, equivalent_ids)
        duplicate_events.update(result_history.get("duplicate_calendar_events", {}))
        if preserve_first_delivery and kept_event_id:
            for candidate_id in equivalent_ids:
                sync = _mapping(existing_sync.get(f"lottery:{candidate_id}"))
                event_id = str(sync.get("event_id") or "")
                if event_id and event_id != kept_event_id:
                    duplicate_events.setdefault(event_id, {
                        "event_id": event_id,
                        "internal_id": self.calendar_case_identity(candidate_id),
                        "status": "pending",
                        "original_sync": dict(sync),
                    })
        has_calendar_history = any(
            f"lottery:{kind}:{candidate_id}" in journal
            for kind in ("started", "scheduled")
            for candidate_id in equivalent_ids
        ) or any(
            f"lottery:{candidate_id}" in existing_sync
            for candidate_id in equivalent_ids
        )
        calendar_identity = str(
            prior_migration.get("calendar_identity")
            or (old_id if has_calendar_history else case.case_id)
        )
        migrations[case.case_id] = {
            "legacy_id": old_id,
            "legacy_ids": equivalent_ids,
            "calendar_identity": calendar_identity,
            **result_history,
            "migrated_at": datetime.now(UTC).isoformat(),
            **({"duplicate_calendar_events": duplicate_events} if duplicate_events else {}),
            **({"legacy_deliveries": legacy_deliveries} if legacy_deliveries else {}),
        }

        for notification_kind in ("started", "scheduled"):
            new_key = f"lottery:{notification_kind}:{case.case_id}"
            old_keys = [
                f"lottery:{notification_kind}:{candidate_id}"
                for candidate_id in equivalent_ids
            ]
            delivered_records = [
                journal[old_key] for old_key in old_keys if old_key in journal
            ]
            if delivered_records:
                if preserve_first_delivery:
                    journal[new_key] = min(delivered_records, key=lambda record: (
                        not (isinstance(record, dict) and record.get("status") == "complete"),
                        str(record.get("updated_at") or "9999")
                        if isinstance(record, dict) else "9999",
                    ))
                else:
                    journal[new_key] = max(
                        delivered_records,
                        key=lambda record: (
                            isinstance(record, dict) and record.get("status") == "complete",
                            str(record.get("updated_at") if isinstance(record, dict) else ""),
                        ),
                    )
            for old_key in old_keys:
                if old_key != new_key:
                    journal.pop(old_key, None)

        calendar_sync = existing_sync
        old_sync_keys = [
            f"lottery:{candidate_id}" for candidate_id in equivalent_ids
        ]
        new_sync_key = f"lottery:{case.case_id}"
        if kept_sync:
            calendar_sync[new_sync_key] = kept_sync
        elif new_sync_key not in calendar_sync:
            for old_sync_key in old_sync_keys:
                if old_sync_key in calendar_sync:
                    calendar_sync[new_sync_key] = calendar_sync[old_sync_key]
                    break
        for old_sync_key in old_sync_keys:
            if old_sync_key != new_sync_key:
                calendar_sync.pop(old_sync_key, None)
        return old_id if old_id != case.case_id else None

    def migrate_result_history(self, case_id: str, legacy_ids: list[str]) -> dict[str, Any]:
        """同一募集と照合済みのIDだけから、結果通知・予定の履歴を引き継ぐ。"""
        ids = list(dict.fromkeys([case_id, *legacy_ids]))
        journal = self.data.setdefault("delivery_journal", {})
        sync = self.data.setdefault("calendar_sync", {})
        migrations = self.data.setdefault("case_id_migrations", {})
        records = [journal[f"lottery:result:{item}"] for item in ids
                   if f"lottery:result:{item}" in journal]
        if records:
            first_delivery = min(records, key=lambda record: (
                record.get("status") != "complete", str(record.get("updated_at") or "9999"),
            ))
            for item in ids:
                journal.pop(f"lottery:result:{item}", None)
            journal[f"lottery:result:{case_id}"] = first_delivery
        owners = [item for item in ids if f"lottery_result:{item}" in sync]
        updates: dict[str, Any] = {}
        if owners:
            owner = owners[0]
            kept = sync[f"lottery_result:{owner}"]
            updates["calendar_result_identity"] = self.calendar_case_identity(
                owner, kind="lottery_result",
            )
            duplicates = dict(migrations.get(case_id, {}).get("duplicate_calendar_events", {}))
            for item in owners:
                previous = sync[f"lottery_result:{item}"]
                event_id = str(previous.get("event_id") or "")
                if kept.get("event_id") and event_id and event_id != kept["event_id"]:
                    duplicates.setdefault(event_id, {
                        "event_id": event_id, "kind": "lottery_result",
                        "internal_id": self.calendar_case_identity(item, kind="lottery_result"),
                        "status": "pending", "original_sync": dict(previous),
                    })
            for item in owners:
                sync.pop(f"lottery_result:{item}", None)
            sync[f"lottery_result:{case_id}"] = kept
            if duplicates:
                updates["duplicate_calendar_events"] = duplicates
            migrations.setdefault(case_id, {}).update(updates)
        return updates

    def _drop_same_event_provisional_duplicates(
        self,
        case: LotteryCase,
        seen_cases: dict[str, Any],
    ) -> None:
        """Remove stale provisional records only when no Calendar orphan can result."""
        current_urls = {
            stable_url_identity(value)
            for value in (case.official_url, case.source_url)
            if value
            and not is_shared_retailer_application_url(case.retailer_id, value)
        }
        journal = _mapping(self.data.setdefault("delivery_journal", {}))
        calendar_sync = _mapping(self.data.setdefault("calendar_sync", {}))
        current_sync = _mapping(calendar_sync.get(f"lottery:{case.case_id}"))
        current_event_id = current_sync.get("event_id")
        for old_id, raw_record in list(seen_cases.items()):
            if old_id == case.case_id or not isinstance(raw_record, dict):
                continue
            if (
                raw_record.get("game_id") != case.game_id
                or raw_record.get("retailer_id") != case.retailer_id
                or str(raw_record.get("opportunity_kind") or "lottery")
                != case.opportunity_kind.value
                or not is_provisional_product_name(
                    str(raw_record.get("product_name") or "")
                )
            ):
                continue
            old_urls = {
                stable_url_identity(str(value))
                for value in (
                    raw_record.get("official_url"),
                    raw_record.get("source_url"),
                )
                if value
                and not is_shared_retailer_application_url(case.retailer_id, str(value))
            }
            if not current_urls.intersection(old_urls):
                continue
            old_sync_key = f"lottery:{old_id}"
            old_sync = _mapping(calendar_sync.get(old_sync_key))
            old_event_id = old_sync.get("event_id")
            old_journal_keys = [
                f"lottery:{kind}:{old_id}" for kind in ("started", "scheduled")
            ]
            has_old_history = bool(old_sync) or any(
                key in journal for key in old_journal_keys
            )
            same_calendar_event = bool(
                current_event_id
                and old_event_id
                and current_event_id == old_event_id
            )
            if has_old_history and not same_calendar_event:
                continue
            self.migrate_result_history(case.case_id, [old_id])
            seen_cases.pop(old_id, None)
            calendar_sync.pop(old_sync_key, None)
            for key in old_journal_keys:
                journal.pop(key, None)

    def calendar_case_identity(self, case_id: str, *, kind: str = "lottery") -> str:
        migration = _mapping(
            _mapping(self.data.setdefault("case_id_migrations", {})).get(case_id)
        )
        if kind == "lottery_result" and migration.get("calendar_result_identity"):
            return str(migration["calendar_result_identity"])
        return str(migration.get("calendar_identity") or case_id)

    def canonical_release_identity(self, release: Release) -> str:
        """Reuse the oldest delivered identity for one physical BOX across runs.

        merge_releases removes duplicates that appear in the same pipeline run.
        This state-backed lookup also covers alternating official and secondary
        URLs that appear on different runs.
        """

        target_key = release_dedupe_key(release)
        seen_releases = _mapping(self.data.setdefault("seen_releases", {}))
        candidates: list[tuple[str, dict[str, Any]]] = []
        for release_id, raw_record in seen_releases.items():
            if not isinstance(raw_record, dict):
                continue
            game_id = str(raw_record.get("game_id") or "")
            if not game_id:
                continue
            saved_key = release_dedupe_key_values(
                game_id,
                str(raw_record.get("product_name") or ""),
                str(raw_record.get("canonical_product_key") or ""),
                release_id,
            )
            if saved_key == target_key:
                candidates.append((release_id, raw_record))

        if not candidates:
            return release.release_id

        journal = _mapping(self.data.setdefault("delivery_journal", {}))
        calendar_sync = _mapping(self.data.setdefault("calendar_sync", {}))
        source_order = {"official": 0, "official_indirect": 1, "secondary": 2}

        def candidate_rank(
            candidate: tuple[str, dict[str, Any]],
        ) -> tuple[int, int, str, int, str]:
            release_id, raw_record = candidate
            delivery = _mapping(journal.get(f"release:{release_id}"))
            calendar_record = _mapping(calendar_sync.get(f"release:{release_id}"))
            first_recorded = min(
                (
                    str(record.get("updated_at") or "9999")
                    for record in (delivery, calendar_record)
                    if record
                ),
                default="9999",
            )
            tier = source_order.get(str(raw_record.get("source_tier") or ""), 9)
            return (
                0 if delivery else 1,
                0 if calendar_record else 1,
                first_recorded,
                tier,
                release_id,
            )

        return min(candidates, key=candidate_rank)[0]

    def calendar_payload_changed(self, key: str, payload_hash: str) -> bool:
        previous = _mapping(
            _mapping(self.data.setdefault("calendar_sync", {})).get(key)
        )
        return previous.get("payload_hash") != payload_hash

    def mark_calendar_synced(
        self,
        key: str,
        payload_hash: str,
        result: Mapping[str, str],
    ) -> None:
        sync = _mapping(self.data.setdefault("calendar_sync", {}))
        sync[key] = {
            "payload_hash": payload_hash,
            "event_id": result.get("event_id"),
            "status": result.get("status"),
            "updated_at": datetime.now(UTC).isoformat(),
        }
        self.save()
