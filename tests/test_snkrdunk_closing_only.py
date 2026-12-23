"""Regression: article 33855 presented the same closing time in two layouts."""
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from tcg_monitor.config import load_config
from tcg_monitor.parsers.snkrdunk import parse_snkrdunk

CONFIG = load_config("sites.yaml")
SOURCE = next(s for s in CONFIG.sources if s.id == "snkrdunk_onepiece")
URL = "https://snkrdunk.com/articles/33855/"
ARTICLE = """
<h1>【ワンピースカード】EAST BLUEの予約・抽選情報まとめ</h1>
<p>エクストラブースター「EAST BLUE」</p>
<table><tr><th>発売日</th><td>2027年1月30日</td></tr></table>
"""
SUMMARY = """
<table>
<tr><th>店舗</th><th>予約・抽選期間</th><th>状況</th></tr>
<tr><td>ヤマダデンキ</td><td>{period}</td><td>受付中</td></tr>
</table>
"""
DETAIL = """
<h4>ヤマダデンキ</h4>
<table>
<tr><th>抽選期間</th><td>{period}</td></tr>
<tr><th>当選発表</th><td>1/28　12:00</td></tr>
<tr><th>抽選詳細</th><td>アプリから応募</td></tr>
</table>
"""


@pytest.mark.parametrize("layout", [SUMMARY, DETAIL, SUMMARY + DETAIL])
@pytest.mark.parametrize("period", ["〜12/16　23:59", "～１２／１６ ２３：５９", "~12月16日"])
def test_readable_deadline_is_not_a_start_or_a_parser_incident(layout: str, period: str) -> None:
    cases, releases, alerts = parse_snkrdunk(
        ARTICLE + layout.format(period=period), URL, SOURCE, CONFIG,
    )
    assert len(releases) == 1
    assert not cases
    assert not alerts


def test_only_explicit_start_survives_even_when_summary_has_only_deadline() -> None:
    html = ARTICLE + SUMMARY.format(period="〜12/16　23:59")
    html += DETAIL.format(period="12/14 23:00〜12/16　23:59")
    cases, _, alerts = parse_snkrdunk(html, URL, SOURCE, CONFIG)
    assert not alerts
    assert len(cases) == 1
    assert cases[0].retailer_id == "yamada_denki"
    assert cases[0].start_at == datetime(2026, 12, 14, 23, tzinfo=ZoneInfo("Asia/Tokyo"))


@pytest.mark.parametrize("period", ["〜12/99　23:59", "〜日付不明", "受付中", "開始時刻は別紙"])
def test_unknown_period_still_alerts_and_never_borrows_winner_date(period: str) -> None:
    cases, _, alerts = parse_snkrdunk(
        ARTICLE + DETAIL.format(period=period), URL, SOURCE, CONFIG,
    )
    assert not cases
    assert [alert.reason_code for alert in alerts] == ["retailer_lottery_block_without_start"]


def test_independent_second_round_keeps_its_own_start() -> None:
    html = ARTICLE + """<h4>ヤマダデンキ</h4>
        <h5>抽選期間（第1回）</h5><p>〜12/16　23:59</p>
        <h5>抽選期間（第2回）</h5><p>12/20 11:00〜12/22　23:59</p>"""
    cases, _, alerts = parse_snkrdunk(html, URL, SOURCE, CONFIG)
    assert not alerts
    assert [c.start_at for c in cases] == [
        datetime(2026, 12, 20, 11, tzinfo=ZoneInfo("Asia/Tokyo")),
    ]


@pytest.mark.parametrize("period", ["〜12/16 23:59", "12/14 23:00〜12/16 23:59"])
def test_only_application_dates_count_not_purchase_windows(period: str) -> None:
    html = ARTICLE + f"""<h4>ヤマダデンキ</h4>
        <p>抽選販売期間 {period}</p>
        <p>購入期間 1/30 10:00〜2/1 23:59</p>"""
    cases, _, alerts = parse_snkrdunk(html, URL, SOURCE, CONFIG)
    assert not alerts
    expected = [] if period.startswith("〜") else [
        datetime(2026, 12, 14, 23, tzinfo=ZoneInfo("Asia/Tokyo")),
    ]
    assert [c.start_at for c in cases] == expected


@pytest.mark.parametrize("period, year", [
    ("12/24 11:00〜12/25 23:59", 2026),
    ("2026年12月24日 11:00〜12月25日 23:59", 2026),
    ("2025年12月24日 11:00〜12月25日 23:59", 2025),
])
def test_restock_after_ninety_days_keeps_correct_year(period: str, year: int) -> None:
    # 32892: 7月発売のBOXを12月に再販。明記した年も補正しない。
    article = ARTICLE.replace("2027年1月30日", "2026年7月31日")
    article += "<p>2026年12月23日 更新</p>" + DETAIL.format(period=period)
    cases, releases, alerts = parse_snkrdunk(article, URL, SOURCE, CONFIG)
    assert not alerts and len(cases) == 1
    assert str(releases[0].release_date) == "2026-07-31"
    assert cases[0].start_at == datetime(year, 12, 24, 11, tzinfo=ZoneInfo("Asia/Tokyo"))
