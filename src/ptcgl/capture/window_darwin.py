"""PTCGL ウィンドウの検出（macOS, Quartz Window Services）。

`window.py` から `sys.platform == "darwin"` のときだけ呼ばれる。Quartz（pyobjc）の import は
関数の中で行い、このモジュール自体は Windows でも import できる（純粋な変換関数をテストするため）。

座標の単位は mss に渡すポイント（論理ピクセル）。Retina ではキャプチャしたフレームが
`scale` 倍の物理ピクセルになるが、矩形はポイントのまま渡せばよい。
`dpi` は Windows と意味を揃えて 96 × backing scale（2x Retina なら 192）とする。

ウィンドウ名（kCGWindowName）は「画面収録」を許可していないと取れない。その場合は
所有プロセス名（"Pokemon TCG Live"）をタイトルの代わりに使う。
"""

from __future__ import annotations

import ctypes
import logging
import os
from collections.abc import Mapping, Sequence
from typing import Any

from ptcgl.capture.window import WindowInfo

log = logging.getLogger(__name__)

Rect = tuple[int, int, int, int]

TITLE_BAR_POINTS = 28  # macOS 11 以降の標準タイトルバーの高さ（ポイント）

# CGWindowListOption（Quartz の定数と同じ値。pyobjc に無くても動くよう数値で持つ）
_OPTION_ALL = 0
_OPTION_ON_SCREEN_ONLY = 1 << 0
_OPTION_INCLUDING_WINDOW = 1 << 3
_OPTION_EXCLUDE_DESKTOP = 1 << 4
_NULL_WINDOW_ID = 0


def _quartz() -> Any:
    import Quartz

    return Quartz


# --- 純粋な変換（Quartz 非依存） ----------------------------------------------


def _bounds(entry: Mapping[str, Any]) -> Rect:
    b = entry.get("kCGWindowBounds") or {}
    return (
        int(b.get("X", 0)),
        int(b.get("Y", 0)),
        int(b.get("Width", 0)),
        int(b.get("Height", 0)),
    )


def client_rect_of(rect: Rect, displays: Sequence[Rect]) -> Rect:
    """ウィンドウ枠からタイトルバーを除いた領域。

    Quartz からはクライアント領域を直接取れないため、標準タイトルバーの高さを引く。
    ディスプレイと同じ大きさ（フルスクリーン・枠なし）ならそのまま返す。
    """
    left, top, width, height = rect
    for d in displays:
        if (left, top, width, height) == tuple(d):
            return rect
    if height <= TITLE_BAR_POINTS:
        return rect
    return (left, top + TITLE_BAR_POINTS, width, height - TITLE_BAR_POINTS)


def window_from_entry(
    entry: Mapping[str, Any], scale: float, displays: Sequence[Rect] = ()
) -> WindowInfo | None:
    """CGWindowListCopyWindowInfo の 1 要素を WindowInfo にする。

    通常のウィンドウ（layer 0）で大きさのあるものだけを返す。メニューバー・Dock・
    デスクトップアイコンなどは layer が 0 でないので除かれる。
    """
    if int(entry.get("kCGWindowLayer", 0) or 0) != 0:
        return None
    rect = _bounds(entry)
    if rect[2] <= 0 or rect[3] <= 0:
        return None
    owner = str(entry.get("kCGWindowOwnerName") or "")
    title = str(entry.get("kCGWindowName") or "") or owner
    if not title:
        return None
    return WindowInfo(
        hwnd=int(entry.get("kCGWindowNumber", 0) or 0),
        title=title,
        process_name=owner,
        rect=rect,
        client_rect=client_rect_of(rect, displays),
        dpi=int(round(96 * scale)) or 96,
        pid=int(entry.get("kCGWindowOwnerPID", 0) or 0),
    )


# --- Quartz 呼び出し ---------------------------------------------------------


def _entries(option: int, window_id: int = _NULL_WINDOW_ID) -> list[dict[str, Any]]:
    info = _quartz().CGWindowListCopyWindowInfo(option, window_id)
    return [dict(e) for e in (info or [])]


def _display_ids() -> list[int]:
    q = _quartz()
    err, ids, count = q.CGGetActiveDisplayList(16, None, None)
    if err or not ids:
        return [int(q.CGMainDisplayID())]
    return [int(d) for d in ids[:count]]


def _display_rect(display: int) -> Rect:
    b = _quartz().CGDisplayBounds(display)
    return (
        int(b.origin.x),
        int(b.origin.y),
        int(b.size.width),
        int(b.size.height),
    )


def _display_scale(display: int) -> float:
    """ディスプレイの backing scale（物理ピクセル / ポイント）。"""
    q = _quartz()
    width_pt = _display_rect(display)[2]
    width_px = int(q.CGDisplayPixelsWide(display))
    if width_pt <= 0 or width_px <= 0:
        return 1.0
    return width_px / width_pt


def _displays() -> list[tuple[Rect, float]]:
    try:
        return [(_display_rect(d), _display_scale(d)) for d in _display_ids()]
    except Exception as exc:  # 取れなくても矩形はポイントのまま使えるので致命的ではない
        log.debug("ディスプレイ情報を取得できません: %s", exc)
        return []


def _overlap(a: Rect, b: Rect) -> int:
    w = min(a[0] + a[2], b[0] + b[2]) - max(a[0], b[0])
    h = min(a[1] + a[3], b[1] + b[3]) - max(a[1], b[1])
    return w * h if w > 0 and h > 0 else 0


def _scale_for(rect: Rect, displays: Sequence[tuple[Rect, float]]) -> float:
    """矩形が最も重なるディスプレイの backing scale。"""
    best = max(displays, key=lambda d: _overlap(rect, d[0]), default=None)
    return best[1] if best is not None else 1.0


def _convert(entries: Sequence[Mapping[str, Any]]) -> list[WindowInfo]:
    displays = _displays()
    display_rects = [d[0] for d in displays]
    result: list[WindowInfo] = []
    for entry in entries:
        rect = _bounds(entry)
        info = window_from_entry(entry, _scale_for(rect, displays), display_rects)
        if info is not None:
            result.append(info)
    return result


def list_windows() -> list[WindowInfo]:
    """画面に出ているウィンドウを手前から順に列挙する（最小化・別デスクトップのものは含まない）。"""
    return _convert(_entries(_OPTION_ON_SCREEN_ONLY | _OPTION_EXCLUDE_DESKTOP))


def get_window_info(window_id: int) -> WindowInfo:
    infos = _convert(_entries(_OPTION_INCLUDING_WINDOW, window_id))
    if not infos:
        raise LookupError(f"ウィンドウがありません: {window_id}")
    return infos[0]


def _entry(window_id: int) -> dict[str, Any] | None:
    entries = _entries(_OPTION_INCLUDING_WINDOW, window_id)
    return entries[0] if entries else None


def is_window_alive(window_id: int) -> bool:
    try:
        return _entry(window_id) is not None
    except Exception:
        return False


def is_window_minimized(window_id: int) -> bool:
    """最小化（Dock にしまわれた）か、別のデスクトップにあって画面に出ていないか。"""
    try:
        entry = _entry(window_id)
    except Exception:
        return False
    if entry is None:
        return False
    return not bool(entry.get("kCGWindowIsOnscreen", False))


def is_own_window(window_id: int) -> bool:
    try:
        entry = _entry(window_id)
    except Exception:
        return False
    return entry is not None and int(entry.get("kCGWindowOwnerPID", -1)) == os.getpid()


def set_exclude_from_capture(view_id: int, enabled: bool = True) -> bool:
    """自分のウィンドウを画面キャプチャ（CGWindowListCreateImage・スクリーンショット）から除外する。

    `view_id` は Qt の `winId()`（NSView のポインタ）。UI スレッドから呼ぶこと。
    """
    try:
        import objc
        from AppKit import NSWindowSharingNone, NSWindowSharingReadOnly

        view = objc.objc_object(c_void_p=int(view_id))
        window = view.window()
        if window is None:
            return False
        window.setSharingType_(NSWindowSharingNone if enabled else NSWindowSharingReadOnly)
        return True
    except Exception as exc:
        log.warning("キャプチャ除外を設定できません: %s", exc)
        return False


# --- 画面収録の許可 --------------------------------------------------------------


def _core_graphics() -> Any:
    return ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")


def has_screen_capture_access() -> bool | None:
    """「画面収録」が許可されているか。判定できない（macOS 10.14 以前）なら None。"""
    try:
        fn = _core_graphics().CGPreflightScreenCaptureAccess
    except (OSError, AttributeError):
        return None
    fn.restype = ctypes.c_bool
    return bool(fn())


def request_screen_capture_access() -> bool:
    """許可を求めるダイアログを出し、システム設定の一覧にこのアプリを載せる。

    許可されても、すでに起動しているプロセスには反映されない（起動し直しが必要）。
    """
    try:
        fn = _core_graphics().CGRequestScreenCaptureAccess
    except (OSError, AttributeError):
        return False
    fn.restype = ctypes.c_bool
    return bool(fn())
