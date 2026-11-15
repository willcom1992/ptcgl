"""HTTP 取得結果のディスクキャッシュ。

外部サイト（Limitless, TCGdex）へのアクセスはすべてこのクライアントを経由し、
同一 URL の再取得を避ける。ネットワーク取得にはホストごとの最小間隔を設け、負荷をかけない。
"""

from __future__ import annotations

import hashlib
import threading
import time
from collections.abc import Callable
from pathlib import Path

import httpx

USER_AGENT = "ptcgl-overlay/0.1 (personal, non-commercial card lookup tool; low request rate)"


class CachedHttpClient:
    """URL をキーにレスポンス本文をディスクへキャッシュする HTTP クライアント。"""

    def __init__(
        self,
        cache_dir: Path,
        timeout: float = 15.0,
        min_interval: float = 1.0,
        max_retries: int = 2,
    ) -> None:
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.min_interval = min_interval
        self.max_retries = max_retries
        self._client = httpx.Client(
            timeout=timeout,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT},
        )
        self._lock = threading.Lock()
        self._file_lock = threading.Lock()
        self._last_request_at: dict[str, float] = {}  # ホスト → 最後にアクセスした時刻

    def _path_for(self, url: str) -> Path:
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
        return self.cache_dir / digest

    def is_cached(self, url: str) -> bool:
        return self._path_for(url).exists()

    def _throttle(self, url: str) -> None:
        """同じホストへのアクセスを `min_interval` 秒あける。

        間隔はホストごとに数える。カードページ（limitlesstcg.com）と画像（CDN）は別のサーバーなので、
        ページの直後に画像を取っても、どちらのサーバーにも 1 秒 1 回を超えない。初めて見るカードは
        英語ページ → 日本語ページ → 画像 の 3 回で、全体で 1 つの間隔だと画像の前にも 1 秒
        待っていた。呼び出し側（`get_bytes` / `get_file`）が `_lock` を取っているので、
        同時には 1 件しか通らない。
        """
        host = httpx.URL(url).host
        last = self._last_request_at.get(host)
        if last is not None:
            wait = self.min_interval - (time.monotonic() - last)
            if wait > 0:
                time.sleep(wait)
        self._last_request_at[host] = time.monotonic()

    def _fetch(
        self, url: str, max_retries: int | None = None, timeout: float | None = None
    ) -> bytes:
        retries = self.max_retries if max_retries is None else max_retries
        last_error: Exception | None = None
        for attempt in range(retries + 1):
            self._throttle(url)
            try:
                if timeout is None:
                    response = self._client.get(url)
                else:
                    response = self._client.get(url, timeout=timeout)
                if response.status_code == 404:
                    response.raise_for_status()
                if response.status_code >= 500 or response.status_code == 429:
                    response.raise_for_status()
                response.raise_for_status()
                return response.content
            except httpx.HTTPStatusError as exc:
                status = exc.response.status_code
                if 400 <= status < 500 and status != 429:
                    raise  # 404/403/400 等はリトライしても変わらない
                last_error = exc
            except httpx.TransportError as exc:
                last_error = exc
            if attempt < retries:
                time.sleep(1.0 * (attempt + 1))
        assert last_error is not None
        raise last_error

    def get_bytes(
        self,
        url: str,
        max_age: float | None = None,
        *,
        stale_if_error: bool = False,
        max_retries: int | None = None,
        timeout: float | None = None,
        validate: Callable[[bytes], object] | None = None,
    ) -> bytes:
        """キャッシュがあればそれを、無ければ取得して保存してから返す。

        `max_age`（秒）を指定すると、それより古いキャッシュは取り直す（HTML ページ向け。
        画像は不変なので None でよい）。`stale_if_error` を指定すると、取り直しに失敗したとき
        期限切れのキャッシュを返す（オフラインでも前回の内容で動かすため）。
        `max_retries` と `timeout` はこの呼び出しに限った値（省略時はクライアントの既定）。
        `validate` は取得した内容を保存する前に呼ばれ、ValueError を投げると取得失敗として扱う
        （不正な応答で正常なキャッシュを上書きしないため）。
        """
        path = self._path_for(url)
        if path.exists() and not self._expired(path, max_age):
            return path.read_bytes()
        with self._lock:
            if path.exists() and not self._expired(path, max_age):
                return path.read_bytes()
            try:
                content = self._fetch(url, max_retries, timeout)
                if validate is not None:
                    validate(content)
            except (httpx.HTTPError, ValueError):
                if stale_if_error and path.exists():
                    return path.read_bytes()
                raise
            tmp = path.with_suffix(".tmp")
            tmp.write_bytes(content)
            tmp.replace(path)
            return content

    @staticmethod
    def _expired(path: Path, max_age: float | None) -> bool:
        if max_age is None:
            return False
        try:
            return (time.time() - path.stat().st_mtime) > max_age
        except OSError:
            return True

    def invalidate(self, url: str) -> None:
        """解析できないページ（メンテナンス画面等）を保存してしまった場合に捨てる。"""
        try:
            self._path_for(url).unlink()
        except FileNotFoundError:
            pass

    def get_text(self, url: str, encoding: str = "utf-8", max_age: float | None = None) -> str:
        return self.get_bytes(url, max_age=max_age).decode(encoding, errors="replace")

    def get_file(self, url: str, dest: Path) -> Path:
        """URL の内容を dest に保存して返す（既存ならそのまま返す）。"""
        if dest.exists():
            return dest
        with self._file_lock:
            if dest.exists():
                return dest
            with self._lock:  # 汎用キャッシュには二重保存せず、dest だけに書く
                content = self._fetch(url)
            dest.parent.mkdir(parents=True, exist_ok=True)
            tmp = dest.with_suffix(dest.suffix + ".tmp")
            tmp.write_bytes(content)
            tmp.replace(dest)
        return dest

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> CachedHttpClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
