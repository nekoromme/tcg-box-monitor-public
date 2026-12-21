"""商品単位の通知停止。収集元の稼働判定や既存の配信履歴は変更しない。"""

import re
import unicodedata

from tcg_monitor.models import LotteryCase, Release


def muted_product(game: str, key: str, name: str) -> bool:
    if game != "yu_gi_oh":
        return False
    # 公式の製品コード・JANは単独一致のみ。PASOを含む別コードは通す。
    if key.strip().casefold() in {"paso", "4988602182507"}:
        return True
    # 店舗表記は商品名全体で比較。続編や他商品との連名は通知に残す。
    title = unicodedata.normalize("NFKC", name).casefold()
    title = re.sub(r"""[\s・「」『』【】()\[\]"“”\-]+""", "", title)
    return bool(re.fullmatch(
        r"(?:遊戯王(?:ocg|オフィシャルカードゲーム)?(?:デュエルモンスターズ)?)?"
        r"(?:paso)?(?:pride(?:and|&)soul(?:プライドアンドソウル)?|プライドアンドソウル)"
        r"(?:仮)?(?:1?box)?(?:paso)?",
        title,
    ))


def muted(item: LotteryCase | Release) -> bool:
    return muted_product(item.game_id, item.canonical_product_key, item.product_name)
