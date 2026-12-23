from __future__ import annotations

import json
from dataclasses import asdict, replace
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlencode

import httpx
import pytest
from freezegun import freeze_time

from tcg_monitor.cli import _prepare_cases
from tcg_monitor.config import load_config
from tcg_monitor.fetching import FetchProblem, PageFetcher
from tcg_monitor.fxembed import X_EPOCH_MS, FxEmbedReader, post_markup, timeline_url
from tcg_monitor.http_client import FetchResult, HttpFetcher
from tcg_monitor.parsers.local_lottery import parse_yahoo_realtime
from tcg_monitor.pipeline import run_pipeline
from tcg_monitor.state import MonitorState

CONFIG = load_config("sites.yaml")
SOURCE = next(s for s in CONFIG.sources if s.id == "secondary_pokeget_news")
ROOT = timeline_url(SOURCE)
assert ROOT is not None
FIXTURE = Path("tests/fixtures/fxembed_pokeget_20261004.json").read_text()


class Responses(HttpFetcher):
    def __init__(self, pages: dict[str, str | tuple[int, str]]) -> None:
        super().__init__(minimum_host_interval=0)
        self.pages = pages
        self.calls: list[str] = []

    def fetch(self, url: str, etag: str | None = None,
              last_modified: str | None = None) -> FetchResult:
        self.calls.append(url)
        assert etag is None and last_modified is None
        page = self.pages[url]
        status, body = page if isinstance(page, tuple) else (200, page)
        return FetchResult(url, status, body, {})


def post(day: int, text: str = "告知") -> dict[str, object]:
    sid = (int(datetime(2026, 10, day, tzinfo=UTC).timestamp()) * 1000 - X_EPOCH_MS) << 22
    return {"id": str(sid), "text": text, "author": {"screen_name": "PokeGetInfoMain"}}


def page(rows: list[dict[str, object]], cursor: str | None = None) -> str:
    return json.dumps({"code": 200, "results": rows, "cursor": {"bottom": cursor}})


@freeze_time("2026-10-04T12:00:00Z")
def test_public_snapshot_does_not_include_quote_or_repost_and_keeps_images() -> None:
    payload = json.loads(FIXTURE)
    p = payload["results"][1]
    p["quote"] = post(3, "無関係なFUTURISTIC BOX抽選")
    markup = post_markup(p, "pokegetinfomain")
    assert markup is not None
    assert "FUTURISTIC" not in markup
    assert 'src="https://pbs.twimg.com/media/' in markup
    assert "profile_images" not in markup
    p["author"]["screen_name"] = "some_other_shop"
    assert post_markup(p, "pokegetinfomain") is None


@freeze_time("2026-10-04T12:00:00Z")
def test_api_is_read_even_when_yahoo_returned_a_different_valid_post(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("tcg_monitor.pipeline.read_image_text", lambda urls: "")
    yahoo = '<article><p>平常営業中</p><a href="https://x.com/PokeGetInfoMain/status/'
    yahoo += str(post(4)["id"]) + '">投稿</a></article>'
    fetcher = Responses({**dict.fromkeys(SOURCE.discovery_urls, yahoo), ROOT: FIXTURE})
    config = replace(CONFIG, sources=[SOURCE], system={**CONFIG.system, "max_parallel_hosts": 1})
    state = MonitorState.load(tmp_path / "state.json")
    cases, _, alerts = run_pipeline(config, monitor_state=state, http_fetcher=fetcher)
    assert ROOT in fetcher.calls
    assert any(c.retailer_id == "yodobashi" and c.canonical_product_key == "pokemon_30th_cardset"
               for c in cases)
    assert not alerts
    assert state.data["monitors"][SOURCE.id]["routes"][ROOT]["provider"] == "fxembed"


@freeze_time("2026-10-04T12:00:00Z")
def test_existing_delivery_and_calendar_identity_are_reused(tmp_path: Path) -> None:
    raw = json.loads(FIXTURE)
    markup = "".join(post_markup(p, "pokegetinfomain") or "" for p in raw["results"])
    current = parse_yahoo_realtime(markup, ROOT, SOURCE, CONFIG)[0]
    assert current
    state = MonitorState.load(tmp_path / "state.json")
    for case in current:
        # 本番と同じ元投稿URL・抽選回を、旧経路の通知済みとして保存する。
        state.data["seen_cases"][case.case_id] = asdict(case)
        state.mark_delivered(f"lottery:started:{case.case_id}")
        state.data["calendar_sync"][case.case_id] = {"event_id": "existing-event"}
    for _ in range(2):
        prepared, count = _prepare_cases(state, current)
        assert count == 0
        assert all(state.delivered(f"lottery:started:{c.case_id}") for c in prepared)
    assert len(state.data["calendar_sync"]) == len(current)


@freeze_time("2026-10-04T12:00:00Z")
def test_pagination_does_not_stop_at_old_pinned_post_and_caches_account() -> None:
    first = page([post(1), post(4), post(3)], "next +/=")
    second_url = ROOT + "&" + urlencode({"cursor": "next +/="})
    fetcher = Responses({ROOT: first, second_url: page([post(2)])})
    marks = {"pokegetinfomain": str(post(2)["id"])}
    reader = FxEmbedReader(
        PageFetcher(fetcher, lambda *args: pytest.fail("browser must not run")), marks,
    )
    result = reader.fetch(ROOT, SOURCE)
    assert len(fetcher.calls) == 2
    assert str(post(2)["id"]) in result.html
    assert reader.reports[ROOT]["complete"] is True
    assert marks["pokegetinfomain"] == post(4)["id"]
    assert reader.fetch(ROOT, replace(SOURCE, id="same_account_other_game")) == result
    assert len(fetcher.calls) == 2


@freeze_time("2026-10-04T12:00:00Z")
@pytest.mark.parametrize("failure", [(404, "not found"), (200, '{"code":404}'),
                                   (200, '{"code":200,"results":[],"error":"upstream"}')])
def test_partial_page_is_reported_and_watermark_does_not_advance(
    failure: tuple[int, str],
) -> None:
    fetcher = Responses({ROOT: page([post(4)], "next"), ROOT + "&cursor=next": failure})
    marks = {"pokegetinfomain": str(post(2)["id"])}
    reader = FxEmbedReader(
        PageFetcher(fetcher, lambda *args: pytest.fail("browser must not run")), marks,
    )
    result = reader.fetch(ROOT, SOURCE)
    assert str(post(4)["id"]) in result.html
    assert reader.reports[ROOT]["complete"] is False
    assert reader.reports[ROOT]["incomplete_reason"]
    assert marks["pokegetinfomain"] == post(2)["id"]
    assert fetcher.calls == [ROOT, ROOT + "&cursor=next"]


@freeze_time("2026-10-04T12:00:00Z")
@pytest.mark.parametrize("cursor", [False, True])
@pytest.mark.parametrize("failure", [500, 503, "timeout", 429])
def test_http_retry_budget_is_not_multiplied_by_provider_attempts(
    cursor: bool, failure: int | str,
) -> None:
    calls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if cursor and str(request.url) == ROOT:
            return httpx.Response(200, text=page([post(4)], "next"))
        if failure == "timeout":
            raise httpx.ReadTimeout("upstream", request=request)
        return httpx.Response(int(failure), text="upstream unavailable")

    marks = {"pokegetinfomain": str(post(2)["id"])}
    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        http = HttpFetcher(client=client, minimum_host_interval=0, max_retries=2)
        reader = FxEmbedReader(PageFetcher(http, lambda *args: pytest.fail("browser")), marks)
        if cursor:
            partial = reader.fetch(ROOT, SOURCE)
            assert str(post(4)["id"]) in partial.html
            assert reader.reports[ROOT]["incomplete_reason"]
            assert reader.fetch(ROOT, SOURCE) == partial
        else:
            with pytest.raises(FetchProblem):
                reader.fetch(ROOT, SOURCE)
        assert reader.reports[ROOT]["complete"] is False
        assert marks["pokegetinfomain"] == post(2)["id"]
        failed_url = ROOT + "&cursor=next" if cursor else ROOT
        attempts = 1 if failure == 429 else 3
        assert calls == ([ROOT] if cursor else []) + [failed_url] * attempts


@freeze_time("2026-10-04T12:00:00Z")
@pytest.mark.parametrize("failure", [(404, "not found"), (200, '{"code":404}'),
                                     (200, '{"code":200,"results":null}')])
def test_transient_first_page_provider_errors_still_recover(
    failure: tuple[int, str],
) -> None:
    calls: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        if len(calls) == 1:
            return httpx.Response(failure[0], text=failure[1])
        return httpx.Response(200, text=page([post(4)]))

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        http = HttpFetcher(client=client, minimum_host_interval=0)
        reader = FxEmbedReader(PageFetcher(http, lambda *args: pytest.fail("browser")), {})
        assert str(post(4)["id"]) in reader.fetch(ROOT, SOURCE).html
        assert calls == [ROOT, ROOT]
        assert reader.reports[ROOT]["complete"] is True
        assert reader.watermarks["pokegetinfomain"] == post(4)["id"]


@freeze_time("2026-10-04T12:00:00Z")
def test_page_limit_is_not_claimed_as_complete() -> None:
    reader = FxEmbedReader(
        PageFetcher(Responses({ROOT: page([post(4)], "next")}), lambda *args: ""),
        {}, max_pages=1,
    )
    reader.fetch(ROOT, SOURCE)
    assert reader.reports[ROOT]["incomplete_reason"] == "page_limit"
    assert not reader.watermarks


@freeze_time("2026-10-04T12:00:00Z")
def test_provider_image_caches_do_not_invalidate_each_other(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads: list[list[str]] = []

    def ocr(urls: list[str]) -> str:
        reads.append(urls)
        return "応募受付期間：10月2日〜10月9日"

    monkeypatch.setattr("tcg_monitor.pipeline.read_image_text", ocr)
    payload = json.loads(FIXTURE)
    # Same actual post, different provider image URLs: both results stay cached.
    markup = "".join(post_markup(p, "pokegetinfomain") or "" for p in payload["results"])
    yahoo = markup.replace("https://pbs.twimg.com/media/", "https://rts-pctr.c.yimg.jp/")
    fetcher = Responses({**dict.fromkeys(SOURCE.discovery_urls, yahoo), ROOT: FIXTURE})
    config = replace(CONFIG, sources=[SOURCE], system={**CONFIG.system, "max_parallel_hosts": 1})
    state = MonitorState.load(tmp_path / "state.json")
    run_pipeline(config, monitor_state=state, http_fetcher=fetcher,
                 ocr_cache=state.data["ocr_cache"])
    first_count = len(reads)
    assert first_count > 0
    assert state.data["ocr_cache"] and state.data["fxembed_ocr_cache"]
    run_pipeline(config, monitor_state=state, http_fetcher=fetcher,
                 ocr_cache=state.data["ocr_cache"])
    assert len(reads) == first_count


@freeze_time("2026-10-04T12:00:00Z")
@pytest.mark.parametrize("game_id,item", [
    (game_id, item)
    for game_id, game in CONFIG.games.items()
    for item in game.additional_products
    if item.enabled and not item.name_patterns
], ids=lambda item: getattr(item, "id", item))
def test_every_selected_nonbox_product_survives_public_x_parser(game_id, item) -> None:
    source = next(s for s in CONFIG.sources if s.id == "yahoo_realtime_tsutaya_ichinoseki_store")
    body = (f"{CONFIG.games[game_id].name} {item.name} 抽選販売のお知らせ。"
            "応募受付期間：2026年10月4日10時〜10月6日23時59分。WEBでお申し込みください。")
    raw = post(4, body)
    raw["author"] = {"screen_name": source.parser_options["account"]}
    html = post_markup(raw, str(source.parser_options["account"]).lower())
    assert html is not None
    found = parse_yahoo_realtime(html, timeline_url(source), source, CONFIG)[0]
    assert any(c.canonical_product_key.split(":")[0] == item.id for c in found)


@freeze_time("2026-10-04T12:00:00Z")
def test_first_image_failure_keeps_range_for_retry_then_recovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    original = next(s for s in CONFIG.sources
                    if s.id == "yahoo_realtime_torecano_mizusawa")
    source = replace(original, discovery_urls=original.discovery_urls[:1],
                     fallback_on_empty_result=False)
    root = timeline_url(source)
    assert root is not None
    raw = post(4, "お知らせ。画像をご確認ください。")
    raw["author"] = {"screen_name": source.parser_options["account"]}
    raw["media"] = {"photos": [{"url": "https://pbs.twimg.com/media/notice.jpg"}]}
    quiet = "<main>一致する情報は見つかりませんでした</main>"
    fetcher = Responses({source.discovery_urls[0]: quiet, root: page([raw])})
    config = replace(CONFIG, sources=[source], system={
        **CONFIG.system, "max_parallel_hosts": 1, "social_account_fallback": False,
    })
    state = MonitorState.load(tmp_path / "state.json")

    def failed_ocr(_urls):
        raise RuntimeError("temporary image failure")

    monkeypatch.setattr("tcg_monitor.pipeline.read_image_text", failed_ocr)
    run_pipeline(config, monitor_state=state, http_fetcher=fetcher)
    assert state.data["ocr_pending"]  # first failure does not yet emit a repeated-failure alert
    assert not state.data["fxembed_watermarks"]
    monkeypatch.setattr("tcg_monitor.pipeline.read_image_text", lambda urls:
                        "ポケモンカード 30th CELEBRATION カードセット 抽選販売 "
                        "応募受付期間：10月4日10時〜10月6日23時59分")
    cases, _, _ = run_pipeline(config, monitor_state=state, http_fetcher=fetcher)
    assert any(c.canonical_product_key == "pokemon_30th_cardset" for c in cases)
    assert not state.data["ocr_pending"]
    assert state.data["fxembed_watermarks"]


@freeze_time("2026-10-04T12:00:00Z")
def test_link_to_an_earlier_post_does_not_assign_current_body_to_its_id() -> None:
    raw = json.loads(FIXTURE)["results"][1]
    old_url = "https://x.com/PokeGetInfoMain/status/2104000000000000000"
    raw.setdefault("raw_text", {}).setdefault("facets", []).append(
        {"type": "url", "replacement": old_url},
    )
    html = post_markup(raw, "pokegetinfomain")
    assert html is not None and f'href="{old_url}"' not in html
    found = parse_yahoo_realtime(html, ROOT, SOURCE, CONFIG)[0]
    assert found and all(str(raw["id"]) in c.source_url for c in found)


@freeze_time("2026-10-04T12:00:00Z")
def test_rp_giveaway_is_not_a_product_lottery_or_parser_failure() -> None:
    source = next(s for s in CONFIG.sources if s.id == "yahoo_realtime_dragonstar_online")
    raw = post(4, "シングル販売スタート記念 RPキャンペーン 応募受付中 "
               "イジンデン 千怪戦戯 それぞれ2名様に抽選でプレゼント")
    raw["author"] = {"screen_name": source.parser_options["account"]}
    html = post_markup(raw, str(source.parser_options["account"]).lower())
    assert html is not None
    diagnostics = {}
    cases, _, alerts = parse_yahoo_realtime(
        html, timeline_url(source), source, CONFIG, diagnostics=diagnostics,
    )
    assert not cases and not alerts
    assert diagnostics["disallowed_application"] == 1


@freeze_time("2026-10-04T12:00:00Z")
@pytest.mark.parametrize("period,closing_day", [
    ("10月5日（月）12時〜 一人1点まで申し込み可能。", None),
    ("10月5日（月）12時〜 お一人様2点まで。", None),
    ("10月5日（月）12時〜10月9日（金）23時59分まで。一人1点まで。", 9),
])
def test_quantity_limit_is_not_the_closing_date_of_a_nonbox_lottery(period, closing_day):
    source = next(s for s in CONFIG.sources if s.id == "secondary_onepiece_news")
    raw = post(4, "プレミアムバンダイ ONE PIECEカードゲーム "
               "プレミアムカードコレクション -ONE PIECE DAY'26- 抽選販売が決定。"
               f"受付期間 {period} 2027年8月発送予定。 "
               "https://p-bandai.jp/item/item-1000259109/")
    raw["author"] = {"screen_name": source.parser_options["account"]}
    html = post_markup(raw, str(source.parser_options["account"]).lower())
    assert html is not None
    cases, _, alerts = parse_yahoo_realtime(html, timeline_url(source), source, CONFIG)
    assert len(cases) == 1 and not alerts
    assert cases[0].start_at.day == 5
    assert (cases[0].end_at.day if cases[0].end_at else None) == closing_day


@freeze_time("2026-10-04T12:00:00Z")
def test_one_unmarked_pinned_post_among_reposts_is_not_a_confirmed_boundary() -> None:
    repost = post(4)
    repost["author"] = {"screen_name": "another_shop"}
    fetcher = Responses({ROOT: page([post(1), repost], "next"),
                         ROOT + "&cursor=next": page([post(4), post(3), post(2)])})
    reader = FxEmbedReader(PageFetcher(fetcher, lambda *args: ""),
                           {"pokegetinfomain": str(post(2)["id"])})
    result = reader.fetch(ROOT, SOURCE)
    assert len(fetcher.calls) == 2
    assert str(post(3)["id"]) in result.html
    assert reader.reports[ROOT]["complete"] is True


def test_only_current_run_matching_attachment_cache_can_be_shared():
    from tcg_monitor.fxembed import reuse_current_ocr

    raw = post(4, "お知らせ")
    raw["media"] = {"photos": [{"url": "https://pbs.twimg.com/media/own.jpg"}]}
    html = post_markup(raw, "pokegetinfomain")
    assert html is not None
    key = f'https://x.com/PokeGetInfoMain/status/{raw["id"]}'
    cache = {key: "読み取り済みの本人の告知"}
    run = "2026-10-04T12:00:00+00:00"
    for checked, images, reuse in [
        ("2026-10-04T11:59:00+00:00", ["https://rts-pctr.c.yimg.jp/own"], False),
        (run, [], False),
        (run, ["https://rts-pctr.c.yimg.jp/own", "https://rts-pctr.c.yimg.jp/quote"], False),
        (run, ["https://rts-pctr.c.yimg.jp/own"], True),
    ]:
        target, meta = {}, {}
        reuse_current_ocr(html, "PokeGetInfoMain", run, cache,
                          {key: {"updated_at": checked, "image_urls": images}}, target, meta)
        assert bool(target) is reuse
        if reuse:
            assert meta[key]["image_urls"] == ["https://pbs.twimg.com/media/own.jpg"]


def test_full_application_link_enriches_the_same_post_without_changing_identity():
    from datetime import date

    from tcg_monitor.models import LotteryCase, SourceTier
    from tcg_monitor.source_priority import merge_lotteries

    case = LotteryCase(
        "one_piece_card", "premium_bandai", "プレミアムバンダイ", "DAY'26", "カード集",
        "nonbox:pcc:day26", date(2026, 10, 5), "https://p-bandai.jp/item/item-1000",
        "https://x.com/onepiecenyuka/status/2106716953377440040", SourceTier.SECONDARY,
        "yahoo_realtime_secondary_body_application_period", "medium",
    ).with_id()
    full = replace(case, official_url="https://p-bandai.jp/item/item-1000259109/")
    merged, _ = merge_lotteries([case, full])
    assert len(merged) == 1 and merged[0].case_id == case.case_id
    assert merged[0].official_url == full.official_url
    # A different post does not qualify as evidence to rewrite this link.
    other = replace(full, source_url="https://x.com/another/status/2106716953377440040")
    assert merge_lotteries([case, other])[0][0].official_url == case.official_url


@freeze_time("2026-12-22T07:00:00Z")
def test_bag_reminders_and_prizes(tmp_path: Path) -> None:
    source = next(s for s in CONFIG.sources if s.id == "yahoo_realtime_dmm_myca")
    rows = [
        ("2134219691518534036", "2027新春ポケカ福袋、抽選受付中です。"
         "30th CELEBRATION BOXなどが入って【13,000円（税込）】"),
        ("2134967115698278869", "30名限定のポケカ福袋、ただいま抽選受付中です。"
         "締切は【12/24(木) 23:59】まで！"),
        ("2133842201151209719", "2027 新春 ポケカ福袋 抽選販売 30名限定・13,000円（税込）"
         " 受付：12/18(金)17:00 〜 12/24(木)23:59"),
    ]
    state = MonitorState(tmp_path / "state.json")
    for i, (sid, body) in enumerate(rows):
        html = post_markup({"id": sid, "author": {"screen_name": "DMM_Myca"},
                            "text": body + " https://t.co/abc"}, "dmm_myca")
        cases, _, alerts = parse_yahoo_realtime(
            html or "", source.discovery_urls[0], source, CONFIG,
        )
        assert not alerts and len(cases) == 1, (sid, alerts)
        case = cases[0]
        assert case.product_name == "2027新春 ポケカ福袋"
        assert str(case.end_at).startswith("2026-12-24 23:59")
        if i == 0:
            legacy = replace(case, product_name="13,000円（税込）", product_category="BOX",
                             canonical_product_key="13,000円（税込）",
                             official_url="https://t.co/abc",
                             extraction_method="yahoo_realtime_detected_open").with_id()
            state.data["seen_cases"][legacy.case_id] = asdict(legacy)
            state.mark_delivered(f"lottery:started:{legacy.case_id}")
        prepared, added = _prepare_cases(state, cases)
        assert added == 0 and state.delivered(f"lottery:started:{prepared[0].case_id}")

    store = next(s for s in CONFIG.sources if s.id == "yahoo_realtime_pokedou_morioka")
    for prize in (True, False):
        text = ("オリパ情報 一口15,000円 ラストワン " if prize else "")
        text += "ポケカ 30th CELEBRATION FUTURISTIC BOX 本日の開店より販売開始"
        html = post_markup({"id": "2135237019844682055", "text": text,
                            "author": {"screen_name": "Pokedou_Morioka"}}, "pokedou_morioka")
        cases, _, alerts = parse_yahoo_realtime(html or "", store.discovery_urls[0], store, CONFIG)
        assert not alerts and bool(cases) != prize


@freeze_time("2026-10-04T12:00:00Z")
def test_partial_feed_needs_verified_primary_to_defer(tmp_path: Path) -> None:
    source = next(s for s in CONFIG.sources if s.id == "yahoo_realtime_fullcomp_sendai")
    root = timeline_url(source)
    assert root
    config = replace(CONFIG, sources=[source], system={**CONFIG.system, "max_parallel_hosts": 1})
    row = {**post(4, "本日も営業中"), "author": {"screen_name": "fc_sendaieki"}}
    for healthy in (True, False):
        yahoo = post_markup(row, "fc_sendaieki") if healthy else "unreadable"
        fetcher = Responses({**dict.fromkeys(source.discovery_urls, yahoo),
                             root: page([row], "next"), root + "&cursor=next": (500, "down")})
        state = MonitorState(tmp_path / "state.json")
        _, _, alerts = run_pipeline(config, monitor_state=state, http_fetcher=fetcher)
        assert [a.primary_verified for a in alerts if a.reason_code == "fxembed_incomplete"] == [
            healthy,
        ]
        assert not state.data["fxembed_watermarks"]


def test_partial_diagnostics_exclude_response_and_cursor() -> None:
    import runpy

    diagnostics = runpy.run_path("scripts/write_monitor_diagnostics.py")["diagnostics"]
    fields = {"pages": 1, "posts": 15, "incomplete_reason": "http_status_500"}
    route = {**fields, "provider": "fxembed", "cursor": "private", "html": "ignored"}
    result = diagnostics({
        "last_run_summary": {"monitored_source_ids": ["shop"]},
        "monitors": {"shop": {"outcome": "success", "routes": {"feed": route}}},
    })
    assert result["partial_x_feeds"] == {"shop": fields}
    assert "routes" not in result["monitors"]["shop"]


def test_metadata_is_not_a_product_title() -> None:
    from tcg_monitor.identity import is_provisional_product_name

    assert all(map(is_provisional_product_name, ["13,000円（税込）", "12/24(木) 23:59"]))
    assert not any(map(is_provisional_product_name, ["151", "OP-17", "PREMIUM PACK 2027"]))
