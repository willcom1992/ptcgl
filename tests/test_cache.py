from pathlib import Path

import httpx

from ptcgl.data.cache import CachedHttpClient


def test_get_bytes_uses_cache_on_second_call(tmp_path: Path, monkeypatch) -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, content=b"image-bytes")

    client = CachedHttpClient(tmp_path)
    client._client = httpx.Client(transport=httpx.MockTransport(handler))

    url = "https://example.com/card.png"
    assert client.get_bytes(url) == b"image-bytes"
    assert client.get_bytes(url) == b"image-bytes"
    assert calls == [url]
    client.close()


def test_throttle_spaces_requests_per_host(tmp_path: Path, monkeypatch) -> None:
    from ptcgl.data import cache as cache_mod

    sleeps: list[float] = []
    monkeypatch.setattr(cache_mod.time, "sleep", sleeps.append)
    client = CachedHttpClient(tmp_path, min_interval=1.0)
    client._client = httpx.Client(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, content=b"x"))
    )

    client.get_bytes("https://pages.example/cards/A/1")
    assert sleeps == []  # 最初のアクセスは待たない
    # 別のホスト（画像の配信元）は、ページの直後でも待たない
    client.get_file("https://cdn.example/A_1.png", tmp_path / "images" / "A_1.png")
    assert sleeps == []
    # 同じホストへの 2 回目は間隔をあける
    client.get_bytes("https://pages.example/cards/A/2")
    assert len(sleeps) == 1 and 0.9 < sleeps[0] <= 1.0
    client.get_file("https://cdn.example/A_2.png", tmp_path / "images" / "A_2.png")
    assert len(sleeps) == 2 and 0.9 < sleeps[1] <= 1.0
    client.close()
