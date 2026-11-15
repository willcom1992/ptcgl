"""Pipeline の英語カード特定（セット衝突の解決）。OCR と画像は使わない。"""

import os
import time
from pathlib import Path

import httpx
import pytest

from ptcgl.data.cache import CachedHttpClient
from ptcgl.data.cards import CardRepository
from ptcgl.data.limitless import CardRef
from ptcgl.pipeline import Pipeline
from ptcgl.recognition.card import RecognizedCard

FIXTURES = Path(__file__).parent / "fixtures" / "html"


REQUESTED: list[str] = []


def _handler(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    REQUESTED.append(url)
    if url == "https://limitlesstcg.com/cards/DRI/81":
        return httpx.Response(200, content=(FIXTURES / "en_DRI_81.html").read_bytes())
    if url == "https://limitlesstcg.com/cards/PAR/81":
        # 同じ分母 182 の別セット。名前が違うページとして SVI/1 を流用
        return httpx.Response(200, content=(FIXTURES / "en_SVI_1.html").read_bytes())
    return httpx.Response(404)


@pytest.fixture
def pipeline(tmp_path: Path) -> Pipeline:
    REQUESTED.clear()
    http = CachedHttpClient(tmp_path / "cache", min_interval=0)
    http._client = httpx.Client(transport=httpx.MockTransport(_handler))
    repo = CardRepository(http, tmp_path / "images")
    return Pipeline(repo, ocr=object(), detector=None)  # type: ignore[arg-type]


def test_resolve_with_explicit_set_code(pipeline: Pipeline) -> None:
    ref, _ = pipeline.resolve_en_ref(RecognizedCard("Pineco", "SVI", "1", 198))
    assert ref == CardRef("en", "SVI", "1")


def test_resolve_unique_total(pipeline: Pipeline) -> None:
    # 分母 193 は PAL（Paldea Evolved）だけ。ページ取得なしで決まる
    ref, reason = pipeline.resolve_en_ref(RecognizedCard("Sprigatito", None, "1", 193))
    assert ref == CardRef("en", "PAL", "1")
    assert "一意" in reason


def test_resolve_colliding_total_by_name(pipeline: Pipeline) -> None:
    ref, reason = pipeline.resolve_en_ref(RecognizedCard("Team Rockets Mewtwo ex", None, "81", 182))
    assert ref == CardRef("en", "DRI", "81")
    assert "DRI" in reason


def test_resolve_colliding_total_stops_at_a_strong_name_match(pipeline: Pipeline) -> None:
    # 候補は新しい順（DRI → PAR）。DRI の名前がほぼ一致したら PAR のページは引かない
    ref, _ = pipeline.resolve_en_ref(RecognizedCard("Team Rockets Mewtwo ex", None, "81", 182))
    assert ref == CardRef("en", "DRI", "81")
    assert REQUESTED == ["https://limitlesstcg.com/cards/DRI/81"]


def test_resolve_colliding_total_compares_cached_pages_after_a_strong_match(
    pipeline: Pipeline,
) -> None:
    # 名前は DRI にほぼ一致（先に試す）、別の行は PAR のページ名と完全一致する読み
    rec = RecognizedCard("Team Rockets Mewtwo ex", None, "81", 182)
    texts = ["Pineco"]
    # PAR のページが手元に無ければ、取りに行かず DRI に決める
    assert pipeline.resolve_en_ref(rec, texts)[0] == CardRef("en", "DRI", "81")
    assert REQUESTED == ["https://limitlesstcg.com/cards/DRI/81"]
    # 手元にあれば一致の後でも比べ、試す順に関係なく最も似た候補に決まる（アクセスは増えない）
    pipeline.repo.get_card_page(CardRef("en", "PAR", "81"))
    before = len(REQUESTED)
    assert pipeline.resolve_en_ref(rec, texts)[0] == CardRef("en", "PAR", "81")
    assert len(REQUESTED) == before


def test_resolve_colliding_total_uses_expired_pages_without_refetching(pipeline: Pipeline) -> None:
    rec = RecognizedCard("Pineco", None, "81", 182)
    assert pipeline.resolve_en_ref(rec)[0] == CardRef("en", "PAR", "81")
    old = time.time() - 8 * 24 * 3600
    for path in pipeline.repo._http.cache_dir.iterdir():
        os.utime(path, (old, old))
    before = len(REQUESTED)
    # カード名は変わらないので、期限（7 日）切れのページも取り直さない（オフラインでも決まる）
    assert pipeline.resolve_en_ref(rec)[0] == CardRef("en", "PAR", "81")
    assert len(REQUESTED) == before


def test_resolve_colliding_total_tries_recently_identified_set_first(pipeline: Pipeline) -> None:
    pipeline._remember_set("DRI")
    pipeline._remember_set("PAR")  # 直近に PAR のカードを特定した
    ref, _ = pipeline.resolve_en_ref(RecognizedCard("Team Rockets Mewtwo ex", None, "81", 182))
    # PAR を先に試すが名前が合わないので、DRI まで調べて決める
    assert ref == CardRef("en", "DRI", "81")
    assert REQUESTED == [
        "https://limitlesstcg.com/cards/PAR/81",
        "https://limitlesstcg.com/cards/DRI/81",
    ]


def test_resolve_colliding_total_does_not_refetch_missing_pages(pipeline: Pipeline) -> None:
    # 番号 999 はどちらのセットにも無い（404）。2 回目は取りに行かない
    rec = RecognizedCard("Team Rockets Mewtwo ex", None, "999", 182)
    assert pipeline.resolve_en_ref(rec)[0] is None
    assert len(REQUESTED) == 2
    assert pipeline.resolve_en_ref(rec)[0] is None
    assert len(REQUESTED) == 2


def test_resolve_colliding_total_without_name_fails(pipeline: Pipeline) -> None:
    ref, reason = pipeline.resolve_en_ref(RecognizedCard(None, None, "81", 182))
    assert ref is None
    assert "複数" in reason


def test_resolve_without_number_fails(pipeline: Pipeline) -> None:
    ref, _ = pipeline.resolve_en_ref(RecognizedCard("Pineco", None, None))
    assert ref is None
