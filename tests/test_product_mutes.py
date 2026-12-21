from tcg_monitor.product_mutes import muted_product


def test_only_paso_box() -> None:
    for title in (
        "PRIDE AND SOUL", "ＰＲＩＤＥ　ＡＮＤ ＳＯＵＬ（仮）", "prideandsoul",
        "遊戯王OCG デュエルモンスターズ「プライド・アンド・ソウル」1BOX",
        "PRIDE & SOUL (プライド アンド ソウル) [PASO]",
    ):
        assert muted_product("yu_gi_oh", "", title)
        assert not muted_product("pokemon_card", "", title)
    for title in ("SOUL", "PRIDE AND SOUL 2", "PRIDE AND SOUL／新弾", "NEW SOUL"):
        assert not muted_product("yu_gi_oh", "paso2", title)
    assert muted_product("yu_gi_oh", "paso", "仮称")
