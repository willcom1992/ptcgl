"""常駐モードの監視ロジック（Qt に依存しない）。

一定間隔で PTCGL ウィンドウをキャプチャし、画面が変化したら即座に認識を走らせる。
毎フレーム OCR すると CPU を占有するため、縮小グレースケールの差分で変化を判定する。

遅延を抑えるための方針:
- 変化を検知したら静止を待たずに認識する（カードの拡大表示は 1 フレームで出終わることが多い）
- 認識は常に全画面の高速パスで行う。変化した領域だけを先に読む経路は廃止した（対戦ログ
  2026-11-12: 110 回中、領域で直接読めたのは 13 回。外れると 1 回 0.3〜0.6 秒を失い、当たっても
  全画面の番号行の経路より遅かった）。変化領域の外接矩形はログ用に求めるだけ
- 認識の段階の切れ目で画面を撮り直し、認識中のフレームから画面が変わっていれば残りを打ち切る
  （演出中の古いフレームに時間を使わず、次のティックで新しい画面を読む）。ただし読んでいる文字の
  箱の中の差分が CANCEL_TEXT_DIFF_RATIO 倍のしきい値に満たなければ続ける（詳細表示の背後で
  盤面の演出が続いても、またカードのホロ加工が光っても、カードは出たまま）。
  打ち切りでは基準フレームを据え置き、動いている最中の失敗と同じく試行間隔だけ延ばす
  （演出が続く間に OCR が毎ティック走らないようにする）
- 静止していないフレームで失敗したときは基準フレームを更新しない（静止後に再度変化として拾う）。
  失敗が続いたら試行間隔を 1, 2, 4 … 回（上限 MAX_BACKOFF_TICKS）と倍々に延ばし、
  演出が続く盤面で OCR が走り続けないようにする
- 静止したフレームで認識したら成否にかかわらず基準にし、画面が変わるまで再試行しない。
  静止画面で失敗した直後（演出の合間に止まる盤面）は、次に画面が変化してから
  STABLE_FAILURE_WAIT_TICKS（既定 0.5 秒）だけ待って試す。倍々に延ばさない（対戦ログでは
  表示切替の 2 割が最大 2 秒の待ちに当たり、認識そのものより長かった）
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass

import cv2
import numpy as np

from ptcgl.capture.window import WindowInfo
from ptcgl.pipeline import IdentifyResult
from ptcgl.recognition.detector import CardBox

log = logging.getLogger(__name__)

_THUMB_WIDTH = 320
_REGION_PIXEL_THRESHOLD = 24  # 変化した画素とみなす輝度差（0-255）
_REGION_PAD_RATIO = 0.04  # 変化領域の外側に足す余白（フレーム比）
MAX_REGION_AREA = 0.6  # これより広く変化していれば「全画面の変化」として記録する（ログ用）
MAX_BACKOFF_TICKS = 40
# 静止画面での失敗後、次の変化から認識までに待つティック数（既定 0.5 秒）
STABLE_FAILURE_WAIT_TICKS = 2
WINDOW_SEARCH_EVERY_TICKS = 8  # PTCGL が見つからない間は 8 ティック（既定 2 秒）に 1 回だけ探す
CANCEL_CHECK_INTERVAL_S = 0.15  # 中断判定のための撮り直しは最短でもこの間隔を空ける
# 待ちの途中で撮り直して、画面が止まっているか確かめるまでの時間（`FrameWatcher.recheck()`）。
# この間に変わらなければ次のティック（既定 250 ms 後）を待たずに読む
SETTLE_RECHECK_S = 0.1
# 文字の箱の中の差分は change_threshold のこの倍率以上で「カードが消えた」とみなす。
# ホロ加工の光や浮遊の演出は箱の中でも 4〜15 程度の差分を出す（対戦ログ）。カードが消えれば 30 以上
CANCEL_TEXT_DIFF_RATIO = 4.0


def _thumbnail(frame_bgr: np.ndarray) -> np.ndarray:
    h, w = frame_bgr.shape[:2]
    scale = _THUMB_WIDTH / max(w, 1)
    small = cv2.resize(
        frame_bgr, (max(int(w * scale), 1), max(int(h * scale), 1)), interpolation=cv2.INTER_AREA
    )
    return cv2.cvtColor(small, cv2.COLOR_BGR2GRAY).astype(np.float32)


def frame_difference(a: np.ndarray, b: np.ndarray) -> float:
    """2 枚の縮小グレースケールの平均絶対差分（0-255）。サイズが違えば最大値を返す。"""
    if a.shape != b.shape:
        return 255.0
    return float(np.mean(np.abs(a - b)))


def masked_difference(a: np.ndarray, b: np.ndarray, boxes: Sequence[CardBox]) -> float | None:
    """`boxes`（比率座標）の内側だけで平均絶対差分を取る。箱が画素を持たなければ None。"""
    if a.shape != b.shape:
        return 255.0
    h, w = a.shape[:2]
    mask = np.zeros((h, w), dtype=bool)
    for box in boxes:
        x0 = min(max(int(box.rx * w), 0), w - 1)
        y0 = min(max(int(box.ry * h), 0), h - 1)
        x1 = min(max(int(np.ceil((box.rx + box.rw) * w)), x0 + 1), w)
        y1 = min(max(int(np.ceil((box.ry + box.rh) * h)), y0 + 1), h)
        mask[y0:y1, x0:x1] = True
    if not mask.any():
        return None
    return float(np.mean(np.abs(a - b)[mask]))


def changed_region(reference: np.ndarray, current: np.ndarray) -> CardBox | None:
    """基準と現在の縮小画像の差分から、変化した領域の外接矩形を比率で返す。

    変化が無ければ None。領域は少し膨らませ、余白を足す。
    """
    if reference.shape != current.shape:
        return None
    mask = (np.abs(reference - current) > _REGION_PIXEL_THRESHOLD).astype(np.uint8)
    if not mask.any():
        return None
    mask = cv2.dilate(mask, np.ones((3, 3), np.uint8))
    rows = np.flatnonzero(mask.any(axis=1))
    cols = np.flatnonzero(mask.any(axis=0))
    h, w = mask.shape
    x0, x1 = int(cols[0]) / w, (int(cols[-1]) + 1) / w
    y0, y1 = int(rows[0]) / h, (int(rows[-1]) + 1) / h
    pad = _REGION_PAD_RATIO
    x0, y0 = max(x0 - pad, 0.0), max(y0 - pad, 0.0)
    x1, y1 = min(x1 + pad, 1.0), min(y1 + pad, 1.0)
    return CardBox(x0, y0, x1 - x0, y1 - y0)


@dataclass(frozen=True)
class Decision:
    recognize: bool
    stable: bool = True
    # 変化した領域（ログ用。認識は常に全画面で行う）。None は画面の大半が変わった
    region: CardBox | None = None
    # 以下は計測用（ログに残すだけで、判定には使わない）
    changed_for_s: float = 0.0  # 基準フレームとの違いを最初に検知してからの秒数
    # 直近の「静止して認識に失敗した画面」（カードの無い盤面）との差分。記憶が無ければ None
    empty_diff: float | None = None
    # 画面は基準から変わっているが、待ちの途中なので見送った（`recheck()` で切り上げられる）
    pending: bool = False
    early: bool = False  # `recheck()` で待ちを切り上げて認識する


class FrameWatcher:
    """フレーム列から「認識すべき瞬間」を判定する。変化した領域もログ用に求める。"""

    def __init__(
        self,
        change_threshold: float = 4.0,
        stable_threshold: float = 1.5,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.change_threshold = change_threshold
        self.stable_threshold = stable_threshold
        self._clock = clock
        self._reference: np.ndarray | None = None  # 最後に認識した（または基準にした）フレーム
        self._previous: np.ndarray | None = None
        self._ticks_since_attempt = 0
        self._ticks_since_change = 0  # 基準フレームと違う画面が続いているティック数
        self._unstable_failures = 0  # 静止しないまま認識して失敗した連続回数
        self._stable_failures = 0  # 静止した画面で認識して失敗した連続回数
        self._last_decision_stable = True
        # 計測用。カードを閉じて元の盤面に戻っただけの画面を認識し直しているか（失敗 1 回 0.7 秒）、
        # 画面が変わり始めてから表示までどれだけかかっているかを、ログから調べるために持つ
        self._changed_at: float | None = None  # 基準フレームとの違いを最初に検知した時刻
        self._empty: np.ndarray | None = None  # 直近の、静止して認識に失敗した画面

    def reset(self) -> None:
        self._reference = None
        self._previous = None
        self._ticks_since_attempt = 0
        self._ticks_since_change = 0
        self._unstable_failures = 0
        self._stable_failures = 0
        self._last_decision_stable = True
        self._changed_at = None
        self._empty = None

    @property
    def unstable_limit(self) -> int:
        """静止しない画面で次の認識を試みるまでの待ち回数（失敗が続くほど長くなる）。"""
        return min(2**self._unstable_failures, MAX_BACKOFF_TICKS)

    @property
    def stable_limit(self) -> int:
        """静止した画面で失敗した後、次の変化から認識までに待つ回数。失敗していなければ待たない。

        倍々に延ばさない。対戦ログ（2026-11-12）で表示切替 121 回のうち 2 割が上限 8 ティック
        （2 秒）の待ちに当たり、認識そのもの（0.6〜1 秒）より長かった。
        """
        return STABLE_FAILURE_WAIT_TICKS if self._stable_failures else 0

    def decide(self, frame_bgr: np.ndarray) -> Decision:
        thumb = _thumbnail(frame_bgr)
        previous, self._previous = self._previous, thumb
        self._ticks_since_attempt += 1
        if self._reference is None:
            # 最初のフレームは基準にするだけ（起動時に出ている画面は次の変化で拾う）
            self._reference = thumb
            return Decision(recognize=False)
        if frame_difference(self._reference, thumb) < self.change_threshold:
            self._ticks_since_change = 0
            self._changed_at = None
            return Decision(recognize=False)
        self._ticks_since_change += 1
        now = self._clock()
        if self._changed_at is None:
            self._changed_at = now
        stable = previous is not None and (
            frame_difference(previous, thumb) < self.stable_threshold
        )
        # 静止画面での失敗が続いていれば、画面が変わってから少し待つ（動いていても静止していても）。
        # 動いている最中の失敗は前回の試行から動いている間だけ待ち、静止した瞬間は待たずに読む
        if self._ticks_since_change < self.stable_limit:
            return Decision(recognize=False, stable=stable, pending=True)
        if not stable and self._ticks_since_attempt < self.unstable_limit:
            return Decision(recognize=False, stable=False, pending=True)
        return self._attempt(thumb, stable)

    def recheck(self, frame_bgr: np.ndarray) -> Decision:
        """待っているティックの途中で撮り直したフレームを見て、画面が止まっていれば待ちを切り上げる。

        `decide()` が `pending` を返した直後（SETTLE_RECHECK_S 後）に呼ぶ。直前のティックの
        フレームから変わっていなければ、次のティックを待たずに認識する。動いていれば何も変えない
        （次のティックが従来どおり判定する）。

        対戦ログ（2026-11-17、試行 1974 回）: 静止画面での失敗の後は 1 ティック待ってから読むが、
        そこで読めた 120 回のうち 73 回は待つ前と同じ画面だった（カードは変化を検知した時点で
        出終わっていた）。また認識の間はティックが進まないので、中断・失敗の直後のティックは必ず
        「動いている」扱いになり、止まった画面でも次のティックまで待っていた。
        """
        previous = self._previous
        if self._reference is None or previous is None or self._changed_at is None:
            return Decision(recognize=False)
        thumb = _thumbnail(frame_bgr)
        if frame_difference(self._reference, thumb) < self.change_threshold:
            return Decision(recognize=False)  # 基準の画面に戻った。次のティックが扱う
        if frame_difference(previous, thumb) >= self.stable_threshold:
            return Decision(recognize=False, stable=False)
        return self._attempt(thumb, stable=True, early=True)

    def _attempt(self, thumb: np.ndarray, stable: bool, early: bool = False) -> Decision:
        """認識すると決めたときの状態更新と、ログ用の計測値。"""
        assert self._reference is not None and self._changed_at is not None
        region = changed_region(self._reference, thumb)
        if region is not None and region.rw * region.rh > MAX_REGION_AREA:
            region = None
        self._ticks_since_attempt = 0
        self._last_decision_stable = stable
        return Decision(
            recognize=True,
            stable=stable,
            region=region,
            changed_for_s=self._clock() - self._changed_at,
            empty_diff=None if self._empty is None else frame_difference(self._empty, thumb),
            early=early,
        )

    def should_recognize(self, frame_bgr: np.ndarray) -> bool:
        return self.decide(frame_bgr).recognize

    def mark_recognized(self, frame_bgr: np.ndarray, found: bool = True) -> None:
        """認識を実行した結果を反映する。`found` はカードを特定できたか。"""
        if found:
            self._reference = _thumbnail(frame_bgr)
            self._ticks_since_change = 0
            self._changed_at = None
            self._unstable_failures = 0
            self._stable_failures = 0
        elif self._last_decision_stable:
            # 静止画面での失敗。基準にして画面が変わるまで再試行しない。続けば次の変化で少し待つ
            self._reference = _thumbnail(frame_bgr)
            self._empty = self._reference
            self._ticks_since_change = 0
            self._changed_at = None
            self._unstable_failures = 0
            self._stable_failures += 1
        else:
            # 動いている最中の失敗。基準は据え置き、静止したら再度変化として拾う
            self._unstable_failures += 1

    def mark_aborted(self) -> None:
        """画面が変わったため認識を打ち切った。基準は据え置き、動いている最中の失敗と同じく間隔を延ばす。

        静止したフレームは間隔に関係なく読むので、演出が終わった瞬間やカードが出て止まった画面は
        待たせない。
        """
        self._unstable_failures += 1

    def set_reference(self, frame_bgr: np.ndarray) -> None:
        """現在の画面を「認識済み」として基準にする（起動直後など）。"""
        self._reference = _thumbnail(frame_bgr)
        self._ticks_since_change = 0
        self._changed_at = None
        self._unstable_failures = 0
        self._stable_failures = 0


@dataclass(frozen=True)
class WatchEvent:
    """1 回の監視ステップの結果。

    `message` は no_window / minimized / error では画面向けの短い文言、result では失敗理由
    （ログ用。画面には出さない）。aborted は画面が変わったため認識を途中で打ち切ったことを表す。
    """

    kind: str  # "no_window" | "minimized" | "idle" | "result" | "aborted" | "error"
    message: str = ""
    result: IdentifyResult | None = None
    elapsed_ms: float = 0.0
    region: CardBox | None = None  # 変化した領域（ログ用）
    stable: bool = True  # 認識したフレームが静止していたか（ログ用）
    background_changes: int = 0  # 認識中に文字の箱の外だけが変わった回数（ログ用）
    # 基準フレームとの違いを最初に検知してから、この認識が終わるまで（ログ用）
    since_change_ms: float = 0.0
    # 認識したフレームと、直近の「静止して認識に失敗した画面」との差分（ログ用。無ければ None）
    empty_diff: float | None = None
    early: bool = False  # 待ちを切り上げて認識した（ログ用）


class ChangeCanceller:
    """認識中のフレームから画面が変わったかを、撮り直して判定する（高速パスの `cancel`）。

    撮り直しは CANCEL_CHECK_INTERVAL_S に 1 回まで。撮れなければ変わっていない扱いにする。
    `boxes`（読んでいる文字の箱。フレーム比率）が渡されたときは、画面全体が変わっていても
    箱の中の差分が `threshold * CANCEL_TEXT_DIFF_RATIO` 未満なら続ける。詳細表示の背後で盤面の
    演出が続く間や、ホロ加工のカードが光る間に、出たままのカードの認識を何度も打ち切らないため
    （対戦ログで 6〜8 回連続の打ち切りが数件あり、表示まで 10〜16 秒かかっていた）。
    """

    def __init__(
        self,
        grab: Callable[[tuple[int, int, int, int]], np.ndarray],
        frame: np.ndarray,
        rect: tuple[int, int, int, int],
        threshold: float,
    ) -> None:
        self._grab = grab
        self._rect = rect
        self._reference = _thumbnail(frame)
        self._threshold = threshold
        self._text_threshold = threshold * CANCEL_TEXT_DIFF_RATIO
        self._last_check = time.monotonic()
        self.last_diff = 0.0  # 最後の撮り直しでの画面全体の差分
        # 同じく文字の箱の中だけの差分（箱が無ければ None）
        self.last_text_diff: float | None = None
        self.background_changes = 0  # 画面全体は変わったが箱の中は変わらず、続行した回数

    def __call__(self, boxes: Sequence[CardBox] | None = None) -> bool:
        now = time.monotonic()
        if now - self._last_check < CANCEL_CHECK_INTERVAL_S:
            return False
        self._last_check = now
        try:
            current = _thumbnail(self._grab(self._rect))
        except Exception:
            return False
        self.last_diff = frame_difference(self._reference, current)
        self.last_text_diff = None
        if self.last_diff < self._threshold:
            return False
        if boxes:
            self.last_text_diff = masked_difference(self._reference, current, boxes)
            if self.last_text_diff is not None and self.last_text_diff < self._text_threshold:
                self.background_changes += 1
                log.debug(
                    "画面は変化したが文字の箱の中は不変なので続行: diff=%.1f text_diff=%.1f",
                    self.last_diff,
                    self.last_text_diff,
                )
                return False
        return True


class WatchSession:
    """ウィンドウ探索・キャプチャ・変化判定・認識を 1 ステップずつ進める。

    依存はすべて呼び出し可能オブジェクトで受け取り、Qt や Win32 無しでテストできるようにする。
    `identify_fast` が主経路。`identify`（通常パイプライン）は高速パスが無いときの経路、または
    高速パスの後の最終手段で、None なら省く（高速パスは全行認識と同じ範囲を読むので通常は不要）。
    """

    def __init__(
        self,
        find_window: Callable[[], WindowInfo | None],
        refresh_window: Callable[[WindowInfo], WindowInfo | None],
        grab: Callable[[tuple[int, int, int, int]], np.ndarray],
        identify: Callable[[np.ndarray], IdentifyResult] | None,
        watcher: FrameWatcher | None = None,
        on_status: Callable[[str], None] | None = None,
        identify_fast: Callable[..., IdentifyResult] | None = None,
        settle_recheck_s: float = 0.0,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        if identify is None and identify_fast is None:
            raise ValueError("identify か identify_fast のどちらかは必要です")
        # 待ちの途中で撮り直すまでの秒数。0 なら撮り直さない（常に次のティックで判定する）
        self._settle_recheck_s = settle_recheck_s
        self._sleep = sleep
        self._find_window = find_window
        self._refresh_window = refresh_window
        self._grab = grab
        self._identify = identify
        self._identify_fast = identify_fast
        self.watcher = watcher or FrameWatcher()
        self._on_status = on_status
        self.window: WindowInfo | None = None
        self._ticks_until_search = 0

    def _status(self, text: str) -> None:
        if self._on_status is not None:
            self._on_status(text)

    def _locate_window(self) -> WindowInfo | None:
        if self.window is not None:
            refreshed = self._refresh_window(self.window)
            if refreshed is not None:
                return refreshed
            self.window = None
            self.watcher.reset()
        # ウィンドウ列挙は全トップレベルウィンドウの矩形・プロセス名取得を伴い軽くないため、
        # 見つからない間は間隔を空ける
        if self._ticks_until_search > 0:
            self._ticks_until_search -= 1
            return None
        found = self._find_window()
        if found is not None:
            self.window = found
            self.watcher.reset()
        else:
            self._ticks_until_search = WINDOW_SEARCH_EVERY_TICKS - 1
        return found

    def _make_cancel(self, frame: np.ndarray, rect: tuple[int, int, int, int]) -> ChangeCanceller:
        """認識中のフレームから画面が変わったかを、撮り直して判定する関数を返す。"""
        return ChangeCanceller(self._grab, frame, rect, self.watcher.change_threshold)

    def _recognize(self, frame: np.ndarray, cancel: ChangeCanceller) -> IdentifyResult:
        """全画面の高速パス → （あれば）通常パイプラインの順に試す。

        段階の切れ目で `cancel` を確認し、画面が変わっていれば `cancelled` 付きの結果を返す。
        変化した領域だけを先に読むことはしない（モジュールの説明を参照）。
        """
        if self._identify_fast is not None:
            result = self._identify_fast(frame, full_frame=True, cancel=cancel)
            if result.ok or result.cancelled or self._identify is None:
                return result
            log.info(
                "高速パスで見つからず通常パイプラインへ: %s hp_rois=%s timings=%s",
                result.error,
                result.hp_badge_rois,
                {k: round(v) for k, v in result.timings_ms.items()},
            )
            if cancel():
                return IdentifyResult.aborted()
        assert self._identify is not None
        return self._identify(frame)

    def step(self) -> WatchEvent:
        window = self._locate_window()
        if window is None:
            return WatchEvent("no_window", "PTCGL のウィンドウが見つかりません")
        _, _, w, h = window.client_rect
        if w <= 0 or h <= 0:
            return WatchEvent("minimized", "PTCGL が最小化されています")
        try:
            frame = self._grab(window.client_rect)
        except Exception as exc:  # 画面ロック・解像度変更中など
            log.warning("キャプチャに失敗: %s", exc)
            return WatchEvent("error", "キャプチャに失敗しました")
        decision = self.watcher.decide(frame)
        if decision.pending and self._settle_recheck_s > 0:
            # 待ちの途中。少し後に撮り直し、画面が止まっていれば次のティックを待たずに読む
            self._sleep(self._settle_recheck_s)
            try:
                frame = self._grab(window.client_rect)
            except Exception as exc:
                log.warning("キャプチャに失敗: %s", exc)
                return WatchEvent("error", "キャプチャに失敗しました")
            decision = self.watcher.recheck(frame)
        if not decision.recognize:
            return WatchEvent("idle")

        self._status("認識中...")
        t0 = time.perf_counter()
        try:
            cancel = self._make_cancel(frame, window.client_rect)
            result = self._recognize(frame, cancel)
        except Exception:
            log.exception("認識中にエラー")
            self.watcher.mark_recognized(frame, found=False)
            return WatchEvent("error", "認識に失敗しました")
        elapsed = (time.perf_counter() - t0) * 1000
        message = result.error or ""
        if result.cancelled:
            # 基準フレームは据え置く（次のティックで新しい画面を変化として読む）。試行間隔は延ばす
            self.watcher.mark_aborted()
            kind = "aborted"
            text_diff = "-" if cancel.last_text_diff is None else f"{cancel.last_text_diff:.1f}"
            message = f"{message} diff={cancel.last_diff:.1f} text_diff={text_diff}"
        else:
            self.watcher.mark_recognized(frame, found=result.ok)
            kind = "result"
        return WatchEvent(
            kind,
            message,
            result=result,
            elapsed_ms=elapsed,
            region=decision.region,
            stable=decision.stable,
            background_changes=cancel.background_changes,
            since_change_ms=decision.changed_for_s * 1000 + elapsed,
            empty_diff=decision.empty_diff,
            early=decision.early,
        )
