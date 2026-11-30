"""macOS のウィンドウ検出（window_darwin.py）の変換部分と、OS 共通の照合のテスト。

Quartz は使わない（Windows でも走る）。CGWindowListCopyWindowInfo の戻り値を辞書で模倣する。
"""

from __future__ import annotations

import os

from ptcgl.capture import window as window_mod
from ptcgl.capture import window_darwin as mac
from ptcgl.capture.window import WindowInfo, find_window

DISPLAY = (0, 0, 1728, 1117)  # 14 インチ MacBook Pro（ポイント）


def _entry(**overrides: object) -> dict[str, object]:
    entry: dict[str, object] = {
        "kCGWindowNumber": 1234,
        "kCGWindowLayer": 0,
        "kCGWindowOwnerName": "Pokemon TCG Live",
        "kCGWindowOwnerPID": 4321,
        "kCGWindowName": "Pokémon TCG Live",
        "kCGWindowBounds": {"X": 100, "Y": 50, "Width": 1280, "Height": 748},
        "kCGWindowIsOnscreen": True,
    }
    entry.update(overrides)
    return entry


def test_window_from_entry_strips_title_bar_and_reports_retina_dpi() -> None:
    info = mac.window_from_entry(_entry(), scale=2.0, displays=[DISPLAY])
    assert info is not None
    assert info.hwnd == 1234 and info.pid == 4321
    assert info.title == "Pokémon TCG Live" and info.process_name == "Pokemon TCG Live"
    assert info.rect == (100, 50, 1280, 748)
    # クライアント領域は標準タイトルバー（28 pt）を除いた部分
    assert info.client_rect == (100, 78, 1280, 720)
    assert info.dpi == 192 and info.scale == 2.0


def test_fullscreen_window_keeps_whole_rect() -> None:
    bounds = {"X": 0, "Y": 0, "Width": 1728, "Height": 1117}
    info = mac.window_from_entry(_entry(kCGWindowBounds=bounds), scale=2.0, displays=[DISPLAY])
    assert info is not None
    assert info.client_rect == DISPLAY


def test_title_falls_back_to_owner_name_without_screen_recording_permission() -> None:
    # 画面収録を許可していないと kCGWindowName が無い
    entry = _entry()
    del entry["kCGWindowName"]
    info = mac.window_from_entry(entry, scale=1.0)
    assert info is not None
    assert info.title == "Pokemon TCG Live" and info.dpi == 96


def test_non_normal_layers_and_empty_windows_are_skipped() -> None:
    assert mac.window_from_entry(_entry(kCGWindowLayer=25), scale=1.0) is None  # メニューバー等
    empty = {"X": 0, "Y": 0, "Width": 0, "Height": 0}
    assert mac.window_from_entry(_entry(kCGWindowBounds=empty), scale=1.0) is None
    assert mac.window_from_entry(_entry(kCGWindowName="", kCGWindowOwnerName=""), scale=1.0) is None


def test_find_window_matches_process_name_without_exe_suffix(monkeypatch) -> None:  # noqa: ANN001
    """既定の設定（"Pokemon TCG Live.exe"）のままで macOS のアプリ名にも一致する。"""
    target = WindowInfo(
        hwnd=7,
        title="",  # 画面収録なしでウィンドウ名が取れない状況
        process_name="Pokemon TCG Live",
        rect=(0, 0, 100, 100),
        client_rect=(0, 28, 100, 72),
        dpi=192,
        pid=4321,
    )
    monkeypatch.setattr(window_mod, "list_windows", lambda: [target])
    found = find_window(title_pattern="Pok[eé]mon TCG Live", process_name="Pokemon TCG Live.exe")
    assert found is target


def test_find_window_skips_own_window_by_pid(monkeypatch) -> None:  # noqa: ANN001
    own = WindowInfo(
        hwnd=1,
        title="PTCGL 日本語カードビューア",
        process_name="Python",
        rect=(0, 0, 100, 100),
        client_rect=(0, 0, 100, 100),
        dpi=96,
        pid=os.getpid(),
    )
    monkeypatch.setattr(window_mod, "list_windows", lambda: [own])
    assert find_window(title_pattern="PTCGL") is None
