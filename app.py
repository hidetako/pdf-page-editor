"""PDF Page Editor - PDF ビューア + ページ編集（並べ替え/回転/削除/挿入/抽出）+ 保存。

PySide6 + PyMuPDF。Windows では build_windows.bat で単一 exe にできる。
"""
from __future__ import annotations

import contextlib
import datetime
import errno
import html
import os
import re
import subprocess
import sys
import textwrap
import threading
import time
import webbrowser

import numpy as np
import pymupdf as fitz
from PySide6.QtCore import QEvent, QItemSelectionModel, QLibraryInfo, QObject, QPoint, QPointF, QRectF, QSettings, QSize, Qt, QThread, QTimer, QTranslator, QUrl, Signal
from PySide6.QtGui import (QAction, QActionGroup, QColor, QDesktopServices, QDragEnterEvent, QDropEvent, QIcon, QImage,
                           QKeySequence, QShortcut, QPainter, QPainterPath, QPen, QPixmap, QPolygonF)
from PySide6.QtPrintSupport import QPrintDialog, QPrinter
from PySide6.QtWidgets import (QAbstractSpinBox, QApplication, QCheckBox, QColorDialog, QComboBox, QDialog, QDockWidget, QFileDialog, QHBoxLayout, QInputDialog, QLabel,
                               QLineEdit, QListWidget, QListWidgetItem, QMainWindow, QMenu, QMessageBox, QProgressDialog,
                               QPushButton, QScrollArea, QSplitter, QStatusBar, QToolTip,
                               QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget)

from pdfmodel import IMAGE_EXTS, PasswordRequired, PdfModel, merge_rects
import updater
from write_ui import DRAW_TOOLS, WriteRibbon, tool_icon
from stamp_ui import StampDock, png_to_qpixmap
import secure_store
import security_ui
import signing
from stamps import MM, StampLibrary, config_dir, random_tilt
import fields
import fonts
import links
import ribbon
from field_ui import FillDialog, RulesDialog

APP_NAME = "PDF Page Editor"
__version__ = "1.9.0"


def resource_path(rel: str) -> str:
    """PyInstaller 同梱時は展開先、通常はスクリプトと同じフォルダを基準にする。"""
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, rel)
THUMB_W = 140
PAGE_GAP = 12           # 連続表示でのページ間の余白 (px)
MAX_VIEW_PIXELS = 40_000_000    # 画面用に描く 1 ページの画素数の上限（大きな図面を拡大したときにメモリを使い切らないように）
PRINT_MAX_DPI = 300     # 印刷時の描画解像度の上限（これ以上はプリンター側で拡大。メモリと速度のため）
ZOOM_STEPS = [0.5, 0.67, 0.8, 1.0, 1.25, 1.5, 2.0, 3.0]
PDF_FILTER = "PDF ファイル (*.pdf)"
# 表示モード: 名前 → (メニュー表示, ページ背景色, 説明)
DISPLAY_MODES = {
    "normal": ("ノーマル（白地）", "#ffffff", "紙の色のまま表示"),
    "warm": ("暖色（薄いクリーム色）", "#faf0dc", "白地を薄いクリーム色にして目の負担を減らす"),
    "invert": ("白黒反転", "#000000", "黒地に白文字。暗い場所での閲覧向け"),
}
WARM_TINT = np.array([250, 240, 220], dtype=np.float32) / 255.0   # 白 → #FAF0DC
NOTE_HIT_PAD = 4.0   # 付箋アイコンのクリック判定を広げる量 (pt)
CLICK_SLOP_PX = 3          # 押してから離すまでの動きがこれ以下（画面のピクセル）なら「クリック」。それより動かしたら「ドラッグ」
ANNOT_HIT_PAD = 2.0  # 注釈（マーカー・文字・図形など）のクリック判定を広げる量 (pt)
HANDLE_PX = 9        # 選択した注釈の右下に出す「大きさ変更」のつまみの一辺 (px)
TOOL_HINTS = {
    "select": "選択: 書き込んだものをクリックで選ぶ。ドラッグで移動、右下の四角で大きさ変更、Delete キーで削除",
    "pen": "ペン: ドラッグして線を引きます（Esc で選択に戻る）",
    "line": "直線: ドラッグして線を引きます（Esc で選択に戻る）",
    "arrow": "矢印: ドラッグして矢印を引きます。離した側が矢の先（Esc で選択に戻る）",
    "rect": "四角: ドラッグして囲みます（Esc で選択に戻る）",
    "ellipse": "丸: ドラッグして囲みます（Esc で選択に戻る）",
    "text": "文字: クリックした場所に文字を書き込みます。書いた文字はクリックで直せます（Esc で選択に戻る）",
}
INSERT_FILTER = "PDF / 画像 (*.pdf *.png *.jpg *.jpeg *.bmp *.gif *.tif *.tiff);;PDF (*.pdf);;画像 (*.png *.jpg *.jpeg *.bmp *.gif *.tif *.tiff)"


def literal(text: str) -> str:
    """PDF から来た文字を、ツールチップやメッセージにそのままの文字として出すための形にする。
    そのまま渡すと、Qt が中の HTML を解釈して、画像の読み込み（知らないサーバーへの接続）などが起きることがある。"""
    return "<qt>" + html.escape(text).replace("\n", "<br>") + "</qt>"


def friendly_error(e: Exception) -> str:
    """エラーを、何が起きて何をすればよいかが分かる文にする。"""
    name = os.path.basename(getattr(e, "filename2", None) or getattr(e, "filename", None) or "")
    head = f"{name}: " if name and not name.startswith(".pdfpe_") else ""
    if isinstance(e, PasswordRequired):
        return str(e)
    if isinstance(e, FileNotFoundError):
        return head + "ファイルまたはフォルダーが見つかりません。移動・削除されたか、USB メモリーやネットワークの接続が切れています。"
    if isinstance(e, PermissionError):
        return head + "書き込めません（または読めません）。ほかのソフト（Acrobat など）で開いていれば閉じるか、別の場所・別の名前で保存してください。"
    if isinstance(e, OSError) and e.errno in (errno.ENOSPC, errno.EFBIG, errno.EDQUOT if hasattr(errno, "EDQUOT") else errno.ENOSPC):
        return head + "保存先の空き容量が足りません。"
    if isinstance(e, (fitz.FileDataError, fitz.EmptyFileError, IsADirectoryError)) or re.search("Failed to open stream|unknown image file format", str(e)):
        return "このファイルは壊れているか、PDF・画像ではないため開けません。"
    return f"エラー: {e}" if not re.search("[ぁ-ん]", str(e)) else str(e)


def load_japanese(app: QApplication) -> bool:
    """「保存」「キャンセル」など、Qt が用意しているボタンや画面を日本語にする。"""
    tr = QTranslator(app)
    ok = tr.load("qtbase_ja", QLibraryInfo.path(QLibraryInfo.TranslationsPath))
    return bool(ok and app.installTranslator(tr))


def app_icon() -> QIcon:
    icon_file = resource_path(os.path.join("assets", "icon.ico"))
    return QIcon(icon_file) if os.path.exists(icon_file) else QIcon()


def apply_display_mode(pix: fitz.Pixmap, mode: str) -> QImage:
    """描画済み Pixmap に表示モード（暖色 / 白黒反転）を適用して QImage にする。"""
    if mode == "normal" or pix.n != 3:
        return pix_to_qimage(pix)
    arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, 3)
    if mode == "invert":
        out = 255 - arr
    else:  # warm: 白を薄いクリーム色へ（黒はそのまま）
        out = (arr.astype(np.float32) * WARM_TINT).astype(np.uint8)
    out = np.ascontiguousarray(out)
    return QImage(out.data, pix.width, pix.height, pix.width * 3, QImage.Format_RGB888).copy()


def pix_to_qimage(pix: fitz.Pixmap) -> QImage:
    fmt = QImage.Format_RGB888 if pix.n == 3 else QImage.Format_RGBA8888
    img = QImage(pix.samples, pix.width, pix.height, pix.stride, fmt)
    return img.copy()  # samples バッファ寿命から切り離す


class ThumbList(QListWidget):
    """サムネイル一覧。ドラッグ&ドロップで並べ替え、完了時に order_changed を発火。"""

    order_changed = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._order: list[int] | None = None
        self.setViewMode(QListWidget.IconMode)
        self.setIconSize(QSize(THUMB_W, int(THUMB_W * 1.4)))
        self.setGridSize(QSize(THUMB_W + 24, int(THUMB_W * 1.4) + 36))
        self.setResizeMode(QListWidget.Adjust)
        self.setMovement(QListWidget.Snap)
        self.setFlow(QListWidget.LeftToRight)
        self.setWrapping(True)
        self.setSpacing(6)
        self.setSelectionMode(QListWidget.ExtendedSelection)
        self.setDragDropMode(QListWidget.InternalMove)
        self.setDefaultDropAction(Qt.MoveAction)
        self.setUniformItemSizes(True)
        self.setStyleSheet("QListWidget{background:#8f8f8f;} QListWidget::item{color:#fff;} "
                           "QListWidget::item:selected{background:#2d7fd3;}")

    def dragMoveEvent(self, event):
        # Qt の標準の判定は、この並べ方だとサムネイルの上や間を「落とせない場所」とする。どこに落としてもよいことにして、
        # 入る場所は dropEvent で決める
        super().dragMoveEvent(event)
        if event.source() is self:
            event.accept()
        else:
            event.ignore()

    def dropEvent(self, event: QDropEvent):
        if event.source() is not self:
            event.ignore()
            return
        sel = self.selected_indices()
        at = self._drop_row(event.position().toPoint())
        rest = [i for i in range(self.count()) if i not in sel]
        k = sum(1 for i in rest if i < at)
        self._order = rest[:k] + sel + rest[k:]
        event.setDropAction(Qt.IgnoreAction)        # 項目は動かさない（並べ替えたあとに一覧を作り直す）
        event.accept()
        self.order_changed.emit()

    def _drop_row(self, p: QPoint) -> int:
        """落とした場所が、何番目のページの手前か（読み順で、カーソルより後ろにある最初のページ）。"""
        for i in range(self.count()):
            r = self.visualItemRect(self.item(i))
            if p.y() < r.top() or (p.y() <= r.bottom() and p.x() < r.center().x()):
                return i
        return self.count()

    def current_order(self) -> list[int]:
        """落としたあとのページの順番（今のページ番号を、新しい順に並べたもの）。"""
        order, self._order = self._order, None
        return order if order is not None else [self.item(i).data(Qt.UserRole) for i in range(self.count())]

    def selected_indices(self) -> list[int]:
        return sorted(self.row(it) for it in self.selectedItems())


class PageView(QLabel):
    """1 ページ分の表示。全ページを縦に並べて連続スクロールする。
    押印モード中はマウス位置に印影のゴーストを描き、クリックで位置を通知する。"""

    clicked = Signal(int, QPointF)  # ページ番号, ページ内の相対座標 (0〜1)
    context_requested = Signal(int, QPointF, QPoint)  # 右クリック: ページ番号, 相対座標, 画面座標
    hovered = Signal(int, QPointF, QPoint)  # マウス移動: ページ番号, 相対座標, 画面座標（付箋のツールチップ用）
    drag_started = Signal(int, QPointF)      # 左ドラッグ開始（文字の選択・注釈の移動・描画）
    drag_moved = Signal(int, QPointF)
    drag_finished = Signal(int, QPointF)
    click_released = Signal(int, QPointF, bool)   # 動かさずに離した（= クリック）: ページ番号, 相対座標, ダブルクリックか

    def __init__(self, index: int):
        super().__init__()
        self.index = index
        self.pix_ratio: float | None = None  # 画素数の上限のため粗く描いたときの、画像の画素 ÷ 表示の大きさ（QLabel は 1 未満の比率を返さない）
        self.rendered_key = None            # 描画済みのスケール（None なら未描画のプレースホルダ）
        self.setMouseTracking(True)
        self.setAlignment(Qt.AlignCenter)
        self.setStyleSheet("background:#fff;")
        self.ghost: QPixmap | None = None   # 表示スケールに合わせた印影
        self.ghost_pos: QPointF | None = None
        self.stamp_mode = False
        self.note_mode = False
        self.text_mode = False
        self.draw_mode = False              # ペン・直線・矢印・四角・丸（ドラッグして描く）
        self.selection_rects: list[tuple[float, float, float, float]] = []   # 選択強調（相対座標 0〜1）
        self.move_rect: tuple[float, float, float, float] | None = None       # ドラッグ移動中の注釈の枠（相対座標）
        self.annot_box: tuple[float, float, float, float] | None = None       # 選択中の注釈の枠（相対座標）
        self.annot_handle = False           # 右下に大きさ変更のつまみを出すか
        self.preview: dict | None = None    # 描いている途中の線・図形 {"kind", "pts"(相対座標), "color", "width"(px), "opacity", "fill"}
        self.field_rects: list[tuple[float, float, float, float]] = []       # 差し替え枠の場所（相対座標）。画面にだけ目印を出す
        self._dragging = False
        self._press_pos = QPointF()
        self._press_double = False

    def set_selection(self, rects: list[tuple[float, float, float, float]]):
        self.selection_rects = rects
        self.update()

    def set_background(self, color: str):
        self.setStyleSheet(f"background:{color};")

    @property
    def click_mode(self) -> bool:
        """押した瞬間にその場所へ置くモード（押印・付箋）か。
        文字の道具は含めない: 書いてある文字を押してそのままドラッグで動かせるよう、離したときにクリックかどうかを決める。"""
        return self.stamp_mode or self.note_mode

    def _update_cursor(self):
        self.setCursor(Qt.CrossCursor if (self.click_mode or self.draw_mode or self.text_mode) else Qt.ArrowCursor)

    # モードの設定は、再レイアウトのたびに同じ値で呼ばれる。実際に変わったときだけカーソルを付け直す
    # （毎回付け直すと、注釈の上で出している移動カーソルなどが矢印に戻ってしまう）
    def set_stamp_mode(self, on: bool, ghost: QPixmap | None = None):
        changed = self.stamp_mode != on
        self.stamp_mode = on
        self.ghost = ghost if on else None
        if not on:
            self.ghost_pos = None   # 押印モード継続中（再レイアウトでゴーストを差し替えるだけ）は位置を保つ
        if changed:
            self._update_cursor()
        self.update()

    def set_note_mode(self, on: bool):
        changed = self.note_mode != on
        self.note_mode = on
        if changed:
            self._update_cursor()

    def set_text_mode(self, on: bool):
        changed = self.text_mode != on
        self.text_mode = on
        if changed:
            self._update_cursor()

    def set_draw_mode(self, on: bool):
        changed = self.draw_mode != on
        self.draw_mode = on
        if changed:
            self._update_cursor()

    def set_move_rect(self, rect: tuple[float, float, float, float] | None):
        self.move_rect = rect
        self.update()

    def set_annot_box(self, rect: tuple[float, float, float, float] | None, handle: bool = False):
        self.annot_box = rect
        self.annot_handle = handle and rect is not None
        self.update()

    def set_field_rects(self, rects: list[tuple[float, float, float, float]]):
        if rects != self.field_rects:
            self.field_rects = rects
            self.update()

    def set_preview(self, preview: dict | None):
        self.preview = preview
        self.update()

    def pix_geometry(self) -> tuple[float, float, float, float] | None:
        """ページ画像の (左, 上, 幅, 高さ)。未描画でもウィジェットの大きさ＝ページの大きさとして返す。"""
        if self.width() <= 0 or self.height() <= 0:
            return None
        pm = self.pixmap()
        if pm is None or pm.isNull():
            return 0.0, 0.0, float(self.width()), float(self.height())
        ratio = self.pix_ratio or pm.devicePixelRatio()
        pw = pm.width() / ratio
        ph = pm.height() / ratio
        return (self.width() - pw) / 2, (self.height() - ph) / 2, pw, ph

    def _frac_clamped(self, pos) -> QPointF:
        g = self.pix_geometry() or (0.0, 0.0, float(max(1, self.width())), float(max(1, self.height())))
        ox, oy, pw, ph = g
        return QPointF(min(1.0, max(0.0, (pos.x() - ox) / pw)), min(1.0, max(0.0, (pos.y() - oy) / ph)))

    def mouseMoveEvent(self, e):
        if self.stamp_mode:
            self.ghost_pos = e.position()
            self.update()
        if self._dragging and (e.buttons() & Qt.LeftButton):
            self.drag_moved.emit(self.index, self._frac_clamped(e.position()))
        else:
            f = self._frac(e.position())
            if f is not None:
                self.hovered.emit(self.index, f, e.globalPosition().toPoint())
        super().mouseMoveEvent(e)

    def mouseReleaseEvent(self, e):
        if self._dragging and e.button() == Qt.LeftButton:
            self._dragging = False
            pos = QPointF(e.position())
            self.drag_finished.emit(self.index, self._frac_clamped(pos))
            # ほとんど動かさずに離したら「クリック」。編集画面を開くなどの動作は、押した瞬間ではなくここで行う
            # （押した瞬間に開くと、書いたものを押してそのままドラッグで動かすことができない）
            if abs(pos.x() - self._press_pos.x()) <= CLICK_SLOP_PX and abs(pos.y() - self._press_pos.y()) <= CLICK_SLOP_PX:
                f = self._frac(pos)
                if f is not None:
                    self.click_released.emit(self.index, f, self._press_double)
            return
        super().mouseReleaseEvent(e)

    def leaveEvent(self, e):
        self.ghost_pos = None
        self.update()
        super().leaveEvent(e)

    def _frac(self, pos) -> QPointF | None:
        """ウィジェット座標 → ページ内の相対座標 (0〜1)。ページ外なら None。"""
        g = self.pix_geometry()
        if not g:
            return None
        ox, oy, pw, ph = g
        fx = (pos.x() - ox) / pw
        fy = (pos.y() - oy) / ph
        return QPointF(fx, fy) if 0 <= fx <= 1 and 0 <= fy <= 1 else None

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            f = self._frac(e.position())
            if f is not None:
                if self.click_mode:
                    self.clicked.emit(self.index, f)
                else:
                    self._begin_drag(e, f, double=False)
                return
        super().mousePressEvent(e)

    def _begin_drag(self, e, f: QPointF, double: bool):
        self._dragging = True
        self._press_pos = QPointF(e.position())
        self._press_double = double
        self.drag_started.emit(self.index, f)

    def mouseDoubleClickEvent(self, e):
        # 素早い 2 回目の押下。ここで編集画面を開くと「選んで、すぐドラッグで動かす」ができないので、
        # これもドラッグの始まりとして扱い、動かさずに離したときだけダブルクリックとして知らせる
        if e.button() == Qt.LeftButton and not self.click_mode:
            f = self._frac(e.position())
            if f is not None:
                self._begin_drag(e, f, double=not self.draw_mode and not self.text_mode)
                return
        super().mouseDoubleClickEvent(e)

    def contextMenuEvent(self, e):
        f = self._frac(e.pos())
        if f is not None:
            self.context_requested.emit(self.index, f, e.globalPos())
            e.accept()
            return
        super().contextMenuEvent(e)

    def paintEvent(self, e):
        super().paintEvent(e)
        if self.field_rects:
            # 差し替え枠の目印（緑の破線と、角の小さな印）。画面にだけ出し、印刷や保存には出ない
            g = self.pix_geometry()
            if g:
                ox, oy, pw, ph = g
                p = QPainter(self)
                p.setRenderHint(QPainter.Antialiasing, True)
                for x0, y0, x1, y1 in self.field_rects:
                    r = QRectF(ox + x0 * pw, oy + y0 * ph, (x1 - x0) * pw, (y1 - y0) * ph).adjusted(-2, -2, 2, 2)
                    p.setPen(QPen(QColor(0, 140, 110), 1.2, Qt.DashLine)); p.setBrush(Qt.NoBrush)
                    p.drawRect(r)
                    p.setPen(Qt.NoPen); p.setBrush(QColor(0, 140, 110))
                    p.drawPolygon(QPolygonF([r.topLeft(), r.topLeft() + QPointF(8, 0), r.topLeft() + QPointF(0, 8)]))
                p.end()
        if self.selection_rects:
            g = self.pix_geometry()
            if g:
                ox, oy, pw, ph = g
                p = QPainter(self)
                p.setPen(Qt.NoPen)
                p.setBrush(QColor(30, 120, 255, 90))
                for x0, y0, x1, y1 in self.selection_rects:
                    p.drawRect(int(ox + x0 * pw), int(oy + y0 * ph), max(1, int((x1 - x0) * pw)), max(1, int((y1 - y0) * ph)))
                p.end()
        if self.move_rect:
            g = self.pix_geometry()
            if g:
                ox, oy, pw, ph = g
                x0, y0, x1, y1 = self.move_rect
                p = QPainter(self)
                p.setPen(QPen(QColor(30, 120, 255), 2, Qt.DashLine))
                p.setBrush(QColor(30, 120, 255, 40))
                p.drawRect(int(ox + x0 * pw), int(oy + y0 * ph), max(1, int((x1 - x0) * pw)), max(1, int((y1 - y0) * ph)))
                p.end()
        if self.preview and len(self.preview.get("pts") or []) >= 2:
            g = self.pix_geometry()
            if g:
                ox, oy, pw, ph = g
                pv = self.preview
                pts = [QPointF(ox + x * pw, oy + y * ph) for x, y in pv["pts"]]
                p = QPainter(self)
                p.setRenderHint(QPainter.Antialiasing)
                p.setOpacity(float(pv.get("opacity", 1.0)))
                col = pv["color"]
                p.setPen(QPen(col, max(1.0, float(pv.get("width", 2.0))), Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
                p.setBrush(col if pv.get("fill") else Qt.NoBrush)
                kind = pv["kind"]
                if kind == "pen":
                    path = QPainterPath(pts[0])
                    for q in pts[1:]:
                        path.lineTo(q)
                    p.setBrush(Qt.NoBrush)
                    p.drawPath(path)
                elif kind in ("line", "arrow"):
                    p.drawLine(pts[0], pts[-1])
                    if kind == "arrow":
                        import math
                        a, b = pts[0], pts[-1]
                        ang = math.atan2(b.y() - a.y(), b.x() - a.x())
                        size = max(8.0, float(pv.get("width", 2.0)) * 4)
                        head = [b] + [QPointF(b.x() - size * math.cos(ang + d), b.y() - size * math.sin(ang + d)) for d in (0.45, -0.45)]
                        p.setBrush(col); p.drawPolygon(QPolygonF(head))
                else:
                    r = QRectF(pts[0], pts[-1]).normalized()
                    if kind == "ellipse":
                        p.drawEllipse(r)
                    else:
                        p.drawRect(r)
                p.end()
        if self.annot_box:
            g = self.pix_geometry()
            if g:
                ox, oy, pw, ph = g
                x0, y0, x1, y1 = self.annot_box
                r = QRectF(ox + x0 * pw, oy + y0 * ph, max(1.0, (x1 - x0) * pw), max(1.0, (y1 - y0) * ph))
                p = QPainter(self)
                p.setPen(QPen(QColor(30, 120, 255), 1, Qt.DashLine))
                p.setBrush(Qt.NoBrush)
                p.drawRect(r)
                if self.annot_handle:
                    h = HANDLE_PX
                    p.setPen(QPen(QColor(30, 120, 255), 1.5))
                    p.setBrush(QColor(255, 255, 255))
                    p.drawRect(QRectF(r.right() - h / 2, r.bottom() - h / 2, h, h))
                p.end()
        if self.stamp_mode and self.ghost and self.ghost_pos is not None:
            p = QPainter(self)
            p.setOpacity(0.6)
            gw = self.ghost.width() / self.ghost.devicePixelRatio()
            gh = self.ghost.height() / self.ghost.devicePixelRatio()
            p.drawPixmap(int(self.ghost_pos.x() - gw / 2), int(self.ghost_pos.y() - gh / 2), self.ghost)
            p.end()


def same_path(a: str, b: str) -> bool:
    """同じファイルを指すか（Windows では大文字・小文字を区別しない）。"""
    try:
        if os.path.exists(a) and os.path.exists(b):
            return os.path.samefile(a, b)
    except OSError:
        pass
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


class _UpdateCheckThread(QObject):
    """最新版の確認を裏で行う。QThread は動いている最中に捨てると、アプリごと異常終了する（ネットワークが遅い PC で、
    起動してすぐ閉じたときに起きる）ので、終了を待たせない Python のデーモンスレッドを使う。"""

    done = Signal(object, str)   # UpdateInfo | None, エラー文

    def __init__(self, current: str, fetch, parent=None):
        super().__init__(parent)
        self._current, self._fetch = current, fetch
        self._thread = threading.Thread(target=self.run, daemon=True)

    def start(self):
        self._thread.start()

    def isRunning(self) -> bool:
        return self._thread.is_alive()

    def wait(self):
        self._thread.join()

    def run(self):
        try:
            result = updater.check_for_update(self._current, self._fetch), ""
        except Exception as e:
            result = None, updater.describe_error(e)
        try:
            self.done.emit(*result)
        except RuntimeError:        # 確認の途中でウィンドウが閉じられた
            pass


class _DownloadThread(QThread):
    progress = Signal(int, int)
    done = Signal()

    def __init__(self, info, parent=None, opener=None):
        super().__init__(parent)
        self._info, self._opener = info, opener
        self._cancel = False
        self.path, self.error = "", ""

    def cancel(self):
        self._cancel = True

    def run(self):
        def prog(r, t):
            self.progress.emit(r, t)
            return not self._cancel
        try:
            self.path = updater.download_installer(self._info, prog, self._opener)
        except Exception as e:
            self.error = updater.describe_error(e)
        self.done.emit()


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.model = PdfModel()
        self.zoom = 1.0
        self.fit_width = True
        self.current = -1
        self.stamp_mode = False
        self.note_mode = False
        fonts.set_cache_file(os.path.join(config_dir(), "fonts.json"))    # フォントの確認結果を覚えておく（2 回目以降のリボン表示を速くする）
        self.sel_annot: tuple[int, int] | None = None     # 選択中の注釈 (ページ, xref)
        self._drag: dict | None = None                    # ドラッグ中の操作（描画・移動・大きさ変更）
        self._drag_changed = False                        # 直前のドラッグで何か（移動・大きさ変更・描画・文字の選択）をしたか
        self.rules = fields.RuleBook(os.path.join(config_dir(), "rules.json"))    # 差し替え枠のルール（日付・送付元・住所・独自ルール…）
        self.field_mode = False                           # 差し替え枠を置いている最中か（ページ上をドラッグ / クリックで置く）
        self.display_mode = "normal"
        self.auto_toc_panel = True
        self._annots_cache: dict[int, list[dict]] = {}      # マウスを動かしたときの当たり判定用
        self._wheel_sum = 0
        self._print_canceled = False
        self._words_cache: dict[int, list[dict]] = {}
        self._links_cache: dict[int, list[links.Link]] = {}
        self._link_back: list[tuple[int, float]] = []       # リンクで移動する前の場所 (ページ, ページ内の相対位置)
        self._ok_hosts: set[str] = set()                    # 「次から確認しない」にした接続先（アプリを閉じるまで）
        self.sel_page: int | None = None          # テキスト選択中のページ
        self.sel_anchor: tuple[float, float] | None = None
        self.sel_range: tuple[int, int] | None = None   # 選択した単語の範囲 (start, end) 読み順
        self.selected_text = ""
        # セキュリティ: 署名用の鍵・証明書、PIN の確認状態、この回に押した印影（署名の見た目に使う）、開いている PDF の署名
        self.identity = signing.SigningIdentity(config_dir())
        self.audit: secure_store.AuditLog | None = None
        self._pin_ok_until = 0.0
        self._owner_told = False                    # 管理者用パスワードで開いた PDF の保存について、もう確かめたか
        self._pin_ok_for = None                     # その PIN（別のウィンドウで変えられたら、確認済みの扱いをやめる）
        self._session_stamps: list[dict] = []       # この回（前の保存より後）に押した印影
        self._stamp_records: dict[int, dict] = {}   # この PDF を開いてから押した印影（番号 → 記録）。保存しても消さない
        self.sig_status: list[signing.SignatureStatus] = []
        self.setWindowTitle(APP_NAME)
        self.setWindowIcon(app_icon())
        self.resize(1280, 820)
        self.setAcceptDrops(True)
        self._build_ui()
        self._update_actions()
        self._restore_layout()
        self._update_thread = None
        self._update_manual = False
        if self.auto_update_enabled():
            QTimer.singleShot(1500, lambda: self.check_for_update(manual=False))   # 起動直後は画面を優先
        # 起動時は印鑑パネルを閉じておく（押印モードに入ると自動で開く。メニュー「印鑑 > 印鑑パネルを表示」でも開ける）
        self.stamp_dock.hide()
        if self.stamp_lib.broken_file:
            QTimer.singleShot(0, self._tell_broken_stamps)

    def _tell_broken_stamps(self):
        if self.stamp_lib.unreadable:
            QMessageBox.warning(self, "電子印鑑", "印鑑データのファイルを開けなかったため、仮の印鑑で起動しました（ほかのソフトが使用中の可能性があります）。\n"
                                "元の印鑑は消えていません。少し待ってから、アプリを起動し直してください。\n\n"
                                f"{self.stamp_lib.broken_file}")
            return
        QMessageBox.warning(self, "電子印鑑", "保存してある印鑑データを読めなかったため、最初の印鑑に戻して起動しました。\n"
                            "書き出しておいた印鑑データ（JSON）があれば、「インポート」で戻せます。\n\n"
                            f"読めなかったファイルは消さずに残してあります:\n{self.stamp_lib.broken_file}")

    # ------------------------------------------------------------ UI
    def _build_ui(self):
        self.thumbs = ThumbList()
        self.thumbs.currentRowChanged.connect(self._on_current_changed)
        self.thumbs.clicked.connect(lambda _i: self._select_annot(None))    # ページを選んだあとの Delete は、書き込みではなくページに効かせる
        self.thumbs.order_changed.connect(self._on_reordered)
        self.thumbs.itemSelectionChanged.connect(self._update_actions)
        self.thumbs.setToolTip("ページ一覧。クリックで表示、Ctrl/Shift+クリックで複数選択、ドラッグで並べ替え")

        # 全ページを縦に並べたウィジェットをスクロールする（表示範囲のページだけ描画）
        self.views: list[PageView] = []
        self.pages_widget = QWidget()
        self.pages_widget.setStyleSheet("background:#555;")
        self.pages_layout = QVBoxLayout(self.pages_widget)
        self.pages_layout.setContentsMargins(PAGE_GAP, PAGE_GAP, PAGE_GAP, PAGE_GAP)
        self.pages_layout.setSpacing(PAGE_GAP)
        self.pages_layout.setAlignment(Qt.AlignHCenter | Qt.AlignTop)
        self.empty_label = QLabel("PDF をここにドラッグ&ドロップ、または「開く」")
        self.empty_label.setAlignment(Qt.AlignCenter)
        self.empty_label.setStyleSheet("color:#ddd; font-size:16px; background:transparent;")
        self.pages_layout.addWidget(self.empty_label)
        self.scroll = QScrollArea()
        self.scroll.setWidget(self.pages_widget)
        self.scroll.setWidgetResizable(False)   # 大きさは _resize_pages_widget で同期的に決める（スクロール範囲を即時更新するため）
        self.scroll.setAlignment(Qt.AlignCenter)
        self.scroll.viewport().installEventFilter(self)   # Ctrl+ホイールでズーム
        self._scroll_timer = QTimer(self)
        self._scroll_timer.setSingleShot(True)
        self._scroll_timer.timeout.connect(self._on_scrolled)
        self.scroll.verticalScrollBar().valueChanged.connect(lambda _: self._scroll_timer.start(30))
        self._pin_current: int | None = None    # ページの移動で合わせたスクロール位置（そこから動くまで、現在ページを変えない）

        split = QSplitter()
        split.addWidget(self.thumbs)
        split.addWidget(self.scroll)
        split.setStretchFactor(0, 0)
        split.setStretchFactor(1, 1)
        split.setSizes([360, 900])
        self.setCentralWidget(split)

        self.stamp_lib = StampLibrary()
        self.audit = self.stamp_lib.audit_log()
        self.stamp_dock_widget = StampDock(self.stamp_lib)
        self.stamp_dock_widget.pin_gate = self._pin_gate
        self.stamp_dock_widget.ask_new_pin = self._ask_new_pin
        self.stamp_dock_widget.audit = self.audit
        self.stamp_dock_widget.open_security = self.security_dialog
        self.stamp_dock_widget.stamp_mode_changed.connect(self._set_stamp_mode)
        self.stamp_dock_widget.list.currentRowChanged.connect(lambda _: self._refresh_ghost())
        for w in (self.stamp_dock_widget.sp_size, self.stamp_dock_widget.sl_opacity, self.stamp_dock_widget.sl_kasure):
            w.valueChanged.connect(lambda _: self._refresh_ghost())
        self.stamp_dock_widget.date.dateChanged.connect(lambda _: self._refresh_ghost())
        dock = QDockWidget("電子印鑑", self)
        dock.setObjectName("stampDock")
        dock.setWidget(self.stamp_dock_widget)
        dock.setMinimumWidth(300)
        self.addDockWidget(Qt.RightDockWidgetArea, dock)
        self.stamp_dock = dock

        # 目次・しおりパネル（左）
        toc_widget = QWidget()
        tl = QVBoxLayout(toc_widget)
        tl.setContentsMargins(4, 4, 4, 4)
        self.toc_tree = QTreeWidget()
        self.toc_tree.setHeaderLabels(["項目", "ページ"])
        self.toc_tree.setColumnWidth(0, 200)
        self.toc_tree.setToolTip("PDF の目次（索引）と自分で付けたしおり。クリックでそのページへ移動")
        self.toc_tree.itemClicked.connect(self._on_toc_clicked)
        self.toc_tree.currentItemChanged.connect(lambda *_: self._update_actions())   # キーボード選択でもボタンを有効化
        self.toc_tree.itemDoubleClicked.connect(lambda *_: self.rename_bookmark())
        for w in (self.toc_tree, dock, *dock.findChildren(QWidget)):        # Delete キーがページの削除に化けないように
            w.installEventFilter(self)
        tl.addWidget(self.toc_tree, 1)
        bl = QHBoxLayout()
        self.btn_bm_add = QPushButton("現在ページをしおりに追加")
        self.btn_bm_add.setToolTip("表示中のページへのしおりを目次に追加する（PDF に保存される）  [Ctrl+D]")
        self.btn_bm_add.clicked.connect(self.add_bookmark)
        self.btn_bm_rename = QPushButton("名前変更")
        self.btn_bm_rename.setToolTip("選択した項目の名前を変える（ダブルクリックでも可）")
        self.btn_bm_rename.clicked.connect(self.rename_bookmark)
        self.btn_bm_del = QPushButton("削除")
        self.btn_bm_del.setToolTip("選択した目次項目・しおりを削除する")
        self.btn_bm_del.clicked.connect(self.remove_bookmark)
        bl.addWidget(self.btn_bm_add); bl.addWidget(self.btn_bm_rename); bl.addWidget(self.btn_bm_del)
        tl.addLayout(bl)
        self.toc_dock = QDockWidget("目次・しおり", self)
        self.toc_dock.setObjectName("tocDock")
        self.toc_dock.setWidget(toc_widget)
        self.toc_dock.setMinimumWidth(240)
        self.addDockWidget(Qt.LeftDockWidgetArea, self.toc_dock)
        self.toc_dock.hide()

        self.setStatusBar(QStatusBar())
        self.sig_label = QLabel("")
        self.sig_label.setToolTip("開いている PDF の電子署名の状態（クリックで詳細）")
        self.sig_label.mousePressEvent = lambda _e: self.show_signature_status()
        self.statusBar().addPermanentWidget(self.sig_label)
        self.page_label = QLabel("")
        self.statusBar().addPermanentWidget(self.page_label)

        # ---- アクション。ショートカットをどのタブでも効かせるため、すべてウィンドウに addAction する
        def act(text, slot, key=None, icon=None, tip=None, checkable=False):
            a = QAction(text, self)
            if key:
                a.setShortcut(QKeySequence(key))
            if tip:
                t = f"{tip}  [{key}]" if key else tip
                a.setToolTip(t)
                a.setStatusTip(t)
            if icon is not None:
                a.setIcon(icon if isinstance(icon, QIcon) else ribbon.icon(icon))
            a.setCheckable(checkable)
            a.triggered.connect(slot)
            self.addAction(a)
            return a

        # ファイル
        self.a_open = act("開く", self.open_dialog, "Ctrl+O", "folder_open", "PDF ファイルを開く。ウィンドウへのドラッグ&ドロップでも開けます")
        self.a_save = act("保存", self.save, "Ctrl+S", "save", "編集内容を元のファイルに上書き保存")
        self.a_saveas = act("名前を付けて保存", self.save_as, "Ctrl+Shift+S", "save_edit", "別名の PDF として保存（元ファイルは変更しない）")
        self.a_password = act("パスワードを設定・解除...", self.set_password_dialog, None, "lock_closed",
                              "保存時に PDF をパスワードで保護する。空にすると解除。パスワード付きで開いた PDF は同じパスワードで保存される")
        self.a_security = act("セキュリティ設定...", self.security_dialog, None, "shield_checkmark",
                              "保存時の電子署名、押印の PIN、押印の記録。印影ファイルはこの PC のユーザーだけが読める形で保存されます")
        self.a_verify = act("署名を確認...", self.show_signature_status, None, "certificate",
                            "開いている PDF の電子署名を調べる（署名後に変更されていないか、誰の証明書か）")
        self.a_stamp_log = act("押印の記録...", self.show_audit_log, None, "history",
                               "いつ・誰が・どの印鑑を・どのファイルに押したかの記録と、保存・PIN の記録")
        self.a_print = act("印刷...", self.print_dialog, "Ctrl+P", "print", "プリンターで印刷。すべて / 現在のページ / 選択ページ / 範囲指定、部数、用紙に合わせて拡大縮小")
        self.a_extract = act("選択ページを抽出...", self.extract_selected, None, "document_arrow_right", "選択中のページだけを新しい PDF として書き出す")
        self.a_quit = act("終了", self.close, "Ctrl+Q", "arrow_exit", "アプリを終了する")
        # 編集
        self.a_copy = act("コピー", self.copy_selection, "Ctrl+C", "copy", "ページ上でドラッグして選択した文字をクリップボードにコピー")
        self.a_copy.setEnabled(False)
        self.a_undo = act("元に戻す", self.undo, "Ctrl+Z", "arrow_undo", "直前の操作（並べ替え・回転・削除・挿入・押印）を取り消す")
        self.a_redo = act("やり直し", self.redo, "Ctrl+Y", "arrow_redo", "取り消した操作をもう一度実行する")
        self.a_select_all = act("全選択", self.thumbs.selectAll, "Ctrl+A", "select_all_on", "すべてのページを選択")
        # ページ
        self.a_insert = act("ページ挿入", self.insert_dialog, "Ctrl+I", "document_add", "他の PDF や画像(PNG/JPG など)を、選択ページの後ろにページとして挿入")
        self.a_delete = act("削除", self.delete_selected, "Delete", "delete", "選択中のページを削除（複数選択可）")
        self.a_rotl = act("左回転", lambda: self.rotate(-90), "Ctrl+L", "arrow_rotate_counterclockwise", "選択ページを反時計回りに 90° 回転")
        self.a_rotr = act("右回転", lambda: self.rotate(90), "Ctrl+R", "arrow_rotate_clockwise", "選択ページを時計回りに 90° 回転")
        self.a_up = act("前へ移動", lambda: self.move(-1), "Ctrl+Up", "arrow_up", "選択ページを 1 つ前へ移動。サムネイルのドラッグでも並べ替えできます")
        self.a_down = act("後へ移動", lambda: self.move(1), "Ctrl+Down", "arrow_down", "選択ページを 1 つ後ろへ移動")
        # 印鑑
        self.a_stamp = act("押印モード", self._toggle_stamp_mode, "F2", ribbon.stamp_icon(),
                           "ON にしてページ上をクリックすると、右パネルで選んだ印鑑を押します。Esc で終了。押した印影は右クリックで取り消せます", checkable=True)
        self.a_stamp_dock = act("印鑑パネルを表示", lambda on: self._show_dock(self.stamp_dock, on), None, "panel_right",
                                "右側の電子印鑑パネルの表示/非表示", checkable=True)
        self.a_stamp_dock.setChecked(True)
        self.stamp_dock.visibilityChanged.connect(self.a_stamp_dock.setChecked)
        act("キャンセル（押印・付箋・書き込みの終了）", self._cancel_modes, "Esc")
        # しおり・付箋
        self.a_note = act("付箋", self._toggle_note_mode, "F3", "note",
                          "ON にしてページ上をクリックすると、その位置にメモ（付箋）を貼ります。Esc で終了。付箋は右クリックで編集・削除", checkable=True)
        self.a_bookmark = act("現在ページをしおりに追加", self.add_bookmark, "Ctrl+D", "bookmark_add", "表示中のページへのしおりを目次に追加（PDF に保存される）")
        self.a_toc_dock = act("目次・しおりパネルを表示", lambda on: self._show_dock(self.toc_dock, on), "F9", "panel_left_text",
                              "左側の目次・しおりパネルの表示/非表示", checkable=True)
        self.toc_dock.visibilityChanged.connect(self.a_toc_dock.setChecked)
        self.a_auto_toc = act("目次のある PDF を開いたら自動でパネルを開く", self._set_auto_toc, None, None,
                              "索引・目次付きの PDF を開いたとき、目次パネルを自動で表示する", checkable=True)
        self.a_auto_toc.setChecked(True)
        # 書き込み（「書き込み」タブ）。ペン・図形・文字・マーカーを使う。書いたものはクリックで選び、移動・大きさ変更・削除ができる
        self.a_write = act("書き込み", self._toggle_write, "F4", tool_icon("pen"),
                           "「書き込み」タブ（ペン・直線・矢印・四角・丸・文字・蛍光ペン）を開く。もう一度押すか Esc で「ホーム」に戻る", checkable=True)
        self.a_highlight = act("蛍光ペン", lambda: self.apply_markup("highlight"), "Ctrl+Shift+H", tool_icon("highlight"),
                               "ドラッグで選択した文字に蛍光ペンを引く（PDF の注釈として保存。右クリックで色変更・削除）")
        self.a_underline = act("下線", lambda: self.apply_markup("underline"), "Ctrl+Shift+U", tool_icon("underline"), "選択した文字に下線を引く")
        self.a_strikeout = act("取り消し線", lambda: self.apply_markup("strikeout"), "Ctrl+Shift+K", tool_icon("strikeout"), "選択した文字に取り消し線を引く")
        self.a_del_annot = act("選択した書き込みを削除", self.delete_selected_annot, None, "delete",
                               "クリックで選んだ書き込み（線・図形・文字・マーカー）を削除する。Delete キーでも可")
        self.a_del_annot.setEnabled(False)
        for a in (self.a_highlight, self.a_underline, self.a_strikeout):
            a.setEnabled(False)
        # 差し替え（雛形の PDF に枠を置き、印刷のたびに中身を入れ替える）
        self.a_field = act("差し替え枠を置く", self._toggle_field_mode, "F6", "textbox",
                           "ON にしてページ上をドラッグ（またはクリック）すると、選んでいるルールの枠を置きます。日付の枠は自動で今日の日付になります。Esc で終了",
                           checkable=True)
        self.a_rules = act("ルールの管理...", self.edit_rules, None, "settings",
                           "枠に入れる内容のルール（日付・送付元・住所・宛先など）を直す。自分のルールも足せます")
        self.a_fill_print = act("差し替え印刷...", self.fill_print, None, "print_add",
                                "枠に入れる内容を確かめて（入力して）印刷する。開いている PDF は書き換えません。内容を入れた PDF を別名で保存することもできます")
        # 表示
        self.mode_group = QActionGroup(self)
        self.mode_actions: dict[str, QAction] = {}
        mode_icons = {"normal": "document", "warm": "lightbulb", "invert": "dark_theme"}
        for key, (label, _bg, tip) in DISPLAY_MODES.items():
            a = act(label, lambda _=False, k=key: self.set_display_mode(k), None, mode_icons.get(key), tip, checkable=True)
            self.mode_group.addAction(a)
            self.mode_actions[key] = a
        self.mode_actions["normal"].setChecked(True)
        self.a_zoom_out = act("縮小", lambda: self.zoom_step(-1), "Ctrl+-", "zoom_out", "表示を縮小。Ctrl+マウスホイールでも可")
        self.a_zoom_in = act("拡大", lambda: self.zoom_step(1), "Ctrl+=", "zoom_in", "表示を拡大。Ctrl+マウスホイールでも可")
        self.a_zoom_in.setShortcuts(["Ctrl+=", "Ctrl++"])
        self.a_zoom_fit = act("幅に合わせる", self.zoom_fit, "Ctrl+0", "arrow_autofit_width", "ページ幅をウィンドウに合わせて表示")
        self.a_zoom_100 = act("100%", lambda: self.set_zoom(1.0), "Ctrl+1", "page_fit", "原寸(100%)で表示")
        self.a_prev_page = act("前のページ", lambda: self.goto(self.current - 1), "PgUp", "arrow_circle_up", "前のページを表示")
        self.a_next_page = act("次のページ", lambda: self.goto(self.current + 1), "PgDown", "arrow_circle_down", "次のページを表示")
        self.a_link_back = act("リンクの前の場所に戻る", self.link_back, "Alt+Left", "arrow_left",
                               "文書内のリンクで移動する前に見ていた場所へ戻る")
        self.a_link_back.setEnabled(False)
        # ヘルプ
        self.a_check_update = act("更新を確認...", lambda: self.check_for_update(manual=True), None, "arrow_sync",
                                  "GitHub Releases に新しいバージョンがあるか調べ、あればダウンロードして更新します")
        self.a_auto_update = act("起動時に更新を確認", self._toggle_auto_update, None, None,
                                 "起動時に自動で新しいバージョンを調べる（インストール版のみ）", checkable=True)
        self.a_auto_update.setChecked(self._settings().value("update/check_on_start", True, type=bool))
        self.a_about = act("バージョン情報", self.show_about, None, "info", "このアプリのバージョンとライセンス")

        self._build_ribbon()

        self._resize_timer = QTimer(self)
        self._resize_timer.setSingleShot(True)
        self._resize_timer.timeout.connect(lambda: (self._relayout_keep_page(), self._refresh_ghost()))

    def _build_ribbon(self):
        """画面上部を Microsoft 365 風にする: タブの行（ファイル / ホーム / 書き込み / 表示 / ヘルプ）と、タブごとのリボン。"""
        rb = self.rib = ribbon.RibbonBar(self)
        self._last_tab = "home"

        # 「ファイル」はメニューを開く（365 の Backstage 画面の代わり）
        fm = rb.add_file_menu("ファイル")
        for a in (self.a_open, self.a_save, self.a_saveas, None, self.a_print, self.a_fill_print, self.a_extract, self.a_password,
                  self.a_security, self.a_verify, None, self.a_quit):
            fm.addSeparator() if a is None else fm.addAction(a)
        QShortcut(QKeySequence("Alt+F"), self, activated=rb.show_file_menu)

        home = rb.add_tab("home", "ホーム")
        g = home.add_group("ファイル")
        g.add_large(self.a_open); g.add_large(self.a_save); g.add_large(self.a_saveas, "名前を付けて\n保存"); g.add_large(self.a_print, "印刷")
        g = home.add_group("編集")
        g.add_large(self.a_undo); g.add_large(self.a_redo)
        g.add_column([self.a_copy, self.a_select_all])
        g = home.add_group("ページ")
        g.add_large(self.a_insert, "ページ\n挿入"); g.add_large(self.a_delete)
        g.add_column([self.a_rotl, self.a_rotr, (self.a_extract, "抽出")])
        g.add_column([self.a_up, self.a_down])
        g = home.add_group("印鑑")
        g.add_large(self.a_stamp, "押印\nモード"); g.add_large(self.a_stamp_dock, "印鑑\nパネル")
        g.add_column([(self.a_security, "セキュリティ"), (self.a_verify, "署名の確認"), (self.a_stamp_log, "押印の記録")])
        g = home.add_group("しおり・付箋")
        g.add_large(self.a_note); g.add_large(self.a_bookmark, "しおりに\n追加"); g.add_large(self.a_toc_dock, "目次\nパネル")

        # 「書き込み」タブ: 選んでいる間だけ書き込みの道具が使える（F4 でも開く）
        self.ribbon = WriteRibbon()
        self.ribbon.ask_color = lambda initial, title: self._ask_color(initial, title)
        self.ribbon.tool_changed.connect(self._on_tool_changed)
        self.ribbon.style_changed.connect(self._on_style_changed)
        self.ribbon.markup_requested.connect(self.apply_markup)
        self.ribbon.load_settings(self._settings())
        self.ribbon.add_action_group("編集", [(self.a_del_annot, "削除"), (self.a_undo, None), (self.a_redo, None)])
        rb.add_tab("write", "書き込み", self.ribbon)

        # 「差し替え」タブ: FAX の送付状のような雛形に、日付・宛先・送付元などの枠を置いて、中身を入れ替えて印刷する
        fill = rb.add_tab("fill", "差し替え")
        g = fill.add_group("枠")
        box = QWidget(g)
        bl = QVBoxLayout(box)
        bl.setContentsMargins(4, 1, 4, 0); bl.setSpacing(1)
        lb = QLabel("枠のルール", box); lb.setObjectName("ribbonFieldLabel")
        self.cb_rule = QComboBox(box)
        self.cb_rule.setMinimumContentsLength(10)
        self.cb_rule.setToolTip("これから置く枠に入れるもの。日付は自動、送付元・住所などは毎回同じ内容、宛先などは印刷のたびに入力します")
        bl.addWidget(lb); bl.addWidget(self.cb_rule); bl.addStretch(1)
        g.add_widget(box)
        g.add_large(self.a_field, "枠を\n置く"); g.add_large(self.a_rules, "ルールの\n管理")
        g = fill.add_group("印刷")
        g.add_large(self.a_fill_print, "差し替え\n印刷")
        self._fill_rule_combo()

        view = rb.add_tab("view", "表示")
        g = view.add_group("ズーム")
        g.add_large(self.a_zoom_out); g.add_large(self.a_zoom_in); g.add_large(self.a_zoom_fit, "幅に\n合わせる"); g.add_large(self.a_zoom_100)
        g = view.add_group("表示モード")
        for key, short in (("normal", "ノーマル"), ("warm", "暖色"), ("invert", "白黒反転")):
            if key in self.mode_actions:
                g.add_large(self.mode_actions[key], short)
        g = view.add_group("ページ移動")
        g.add_large(self.a_prev_page, "前の\nページ"); g.add_large(self.a_next_page, "次の\nページ"); g.add_large(self.a_link_back, "前の場所\nに戻る")
        g = view.add_group("パネル")
        g.add_large(self.a_toc_dock, "目次\nパネル"); g.add_large(self.a_stamp_dock, "印鑑\nパネル")
        g.add_column([ribbon.RibbonCheck(self.a_auto_toc, "目次のある PDF では\n自動で目次パネルを開く")])

        hp = rb.add_tab("help", "ヘルプ")
        g = hp.add_group("更新")
        g.add_large(self.a_check_update, "更新を\n確認")
        g.add_column([ribbon.RibbonCheck(self.a_auto_update, "起動時に更新を確認")])
        g = hp.add_group("情報")
        g.add_large(self.a_about, "バージョン\n情報")

        rb.tab_changed.connect(self._on_tab_changed)
        self.setMenuWidget(rb)

    def _fill_rule_combo(self, select_id: str | None = None):
        """「枠のルール」の一覧を、ルールの管理の内容に合わせる。"""
        keep = select_id or self.cb_rule.currentData()
        self.cb_rule.blockSignals(True)
        self.cb_rule.clear()
        for r in self.rules.rules:
            self.cb_rule.addItem(r.name, r.id)
        i = self.cb_rule.findData(keep)
        self.cb_rule.setCurrentIndex(i if i >= 0 else 0)
        self.cb_rule.blockSignals(False)

    def _on_tab_changed(self, key: str):
        """タブを切り替えた。「書き込み」タブを選んでいる間だけ、書き込みの道具を使える状態にする。"""
        if key == "write":
            if not self.a_write.isChecked():
                self._toggle_write(True)
        else:
            self._last_tab = key
            if self.a_write.isChecked():
                self._toggle_write(False)

    # ------------------------------------------------------------ 状態
    def _update_actions(self):
        has = self.model.doc is not None and self.model.page_count > 0
        sel = bool(self.thumbs.selectedItems())
        for a in (self.a_save, self.a_saveas, self.a_insert, self.a_print, self.a_note, self.a_write, self.a_password,
                  self.a_bookmark, self.btn_bm_add, self.a_verify):
            a.setEnabled(has)
        if not has and self.a_write.isChecked():
            self._toggle_write(False)
        self.rib.set_tab_enabled("write", has)
        self.rib.set_tab_enabled("fill", has)
        for a in (self.a_field, self.a_fill_print):
            a.setEnabled(has)
        if not has and self.field_mode:
            self._set_field_mode(False)
        self.a_del_annot.setEnabled(has and self.sel_annot is not None)
        has_toc_sel = has and self.toc_tree.currentItem() is not None
        self.btn_bm_rename.setEnabled(has_toc_sel)
        self.btn_bm_del.setEnabled(has_toc_sel)
        for a in (self.a_delete, self.a_rotl, self.a_rotr, self.a_up, self.a_down, self.a_extract):
            a.setEnabled(has and sel)
        self.a_undo.setEnabled(self.model.can_undo())
        self.a_redo.setEnabled(self.model.can_redo())
        self.a_link_back.setEnabled(has and bool(self._link_back))
        title = APP_NAME
        if self.model.path:
            title = f"{os.path.basename(self.model.path)}{' *' if self.model.modified else ''} - {APP_NAME}"
        elif has:
            title = f"無題{' *' if self.model.modified else ''} - {APP_NAME}"
        self.setWindowTitle(title)
        if has and 0 <= self.current < self.model.page_count:
            self.page_label.setText(
                f"ページ {self.current + 1} / {self.model.page_count}   {self.model.page_info(self.current)}   "
                f"ズーム {'幅合わせ' if self.fit_width else f'{self.zoom:.0%}'}   表示 {DISPLAY_MODES[self.display_mode][0].split('（')[0]}"
                + ("   パスワード保護" if self.model.password else ""))
        else:
            self.page_label.setText("")

    @staticmethod
    def _show_dock(dock: QDockWidget, on: bool):
        dock.setVisible(on)
        if on:
            dock.raise_()               # ほかのパネルとタブで重なっているときは、前に出す

    def on_session_end(self, manager):
        """Windows の終了・サインアウト。保存していない変更があれば、終了を止めて確かめる
        （Qt 6 は、このときウィンドウを閉じる手順を通らないので、何もしないと変更が黙って失われる）。"""
        if not self.model.modified:
            return
        if not manager.allowsInteraction():
            manager.cancel()
            return
        if not self._confirm_discard():
            manager.cancel()
        manager.release()

    def _confirm_discard(self) -> bool:
        if not self.model.modified:
            return True
        r = QMessageBox.question(self, APP_NAME, "変更が保存されていません。保存しますか？",
                                 QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel)
        if r == QMessageBox.Save:
            return self.save()
        return r == QMessageBox.Discard

    def closeEvent(self, event):
        if self._confirm_discard():
            self._save_layout()
            event.accept()
        else:
            event.ignore()

    # ------------------------------------------------------------ レイアウトの保存/復元
    def _settings(self) -> QSettings:
        return QSettings("PdfPageEditor", "PdfPageEditor")

    def _save_layout(self):
        s = self._settings()
        s.setValue("geometry", self.saveGeometry())
        s.setValue("state", self.saveState())   # ツールバーの位置・ドックの表示状態
        s.setValue("display_mode", self.display_mode)
        s.setValue("auto_toc_panel", self.auto_toc_panel)

    def _restore_layout(self):
        s = self._settings()
        for key, restore in (("geometry", self.restoreGeometry), ("state", self.restoreState)):
            try:
                value = s.value(key)
                if value is not None:
                    restore(value)
            except Exception:           # 設定が壊れていても、起動はできるようにする
                continue
        mode = s.value("display_mode", "normal")
        if isinstance(mode, str) and mode in DISPLAY_MODES:
            self.set_display_mode(mode)
        auto = s.value("auto_toc_panel", True)
        self.auto_toc_panel = auto in (True, "true", "True", 1, "1")
        self.a_auto_toc.setChecked(self.auto_toc_panel)

    # ------------------------------------------------------------ 自動アップデート
    def auto_update_enabled(self) -> bool:
        """起動時チェックを行うか。インストール版（PyInstaller で exe 化）だけ。開発時は環境変数 PDFPE_UPDATE_CHECK=1 で有効化。"""
        frozen = bool(getattr(sys, "frozen", False)) or os.environ.get("PDFPE_UPDATE_CHECK") == "1"
        return frozen and self._settings().value("update/check_on_start", True, type=bool)

    def _toggle_auto_update(self, on: bool):
        self._settings().setValue("update/check_on_start", bool(on))

    def check_for_update(self, manual: bool = False, fetch=None):
        """バックグラウンドで最新版を調べる。manual=True ならメニューからの実行で、結果を必ず知らせる。"""
        if manual:
            self._update_manual = True
            self.statusBar().showMessage("更新を確認しています…", 5000)
        if self._update_thread is not None and self._update_thread.isRunning():
            return                      # 起動時の確認がまだ続いている。その結果を（manual なら必ず）知らせる
        self._update_thread = _UpdateCheckThread(__version__, fetch, self)
        self._update_thread.done.connect(self._on_update_done)
        self._update_thread.start()

    def _on_update_done(self, info, err: str):
        manual, self._update_manual = self._update_manual, False
        self._on_update_checked(info, err, manual)

    def _on_update_checked(self, info, err: str, manual: bool):
        if err:
            if manual:
                QMessageBox.warning(self, "更新の確認", f"更新を確認できませんでした。\n{err}")
            return
        if info is None:
            if manual:
                QMessageBox.information(self, "更新の確認", f"お使いのバージョン {__version__} は最新です。")
            return
        if not manual and self._settings().value("update/skip_version", "") == info.version:
            return   # スキップ指定済み
        self._offer_update(info)

    def _offer_update(self, info):
        box = QMessageBox(self)
        box.setWindowTitle("新しいバージョン")
        box.setIcon(QMessageBox.Information)
        box.setText(f"<b>{APP_NAME} {info.version}</b> が公開されています（お使いのバージョンは {__version__}）。<br>"
                    "今すぐ更新しますか？ 更新中はアプリをいったん終了し、完了後に自動で起動します。")
        if info.notes:
            box.setDetailedText(info.notes)
        b_now = box.addButton("更新する", QMessageBox.AcceptRole)
        box.addButton("後で", QMessageBox.RejectRole)
        b_skip = box.addButton("このバージョンをスキップ", QMessageBox.DestructiveRole)
        box.setDefaultButton(b_now)
        self._exec_dialog(box)
        clicked = box.clickedButton()
        if clicked is b_skip:
            self._settings().setValue("update/skip_version", info.version)
        elif clicked is b_now:
            self.apply_update(info)

    def _exec_dialog(self, dlg) -> int:
        """モーダルダイアログを表示する（テストではここを差し替える）。"""
        return dlg.exec()

    def apply_update(self, info, opener=None):
        """インストーラーをダウンロードして実行し、アプリを終了する。ソースから実行中ならリリースページを開く。"""
        if not getattr(sys, "frozen", False) and os.environ.get("PDFPE_UPDATE_CHECK") != "1":
            webbrowser.open(info.page_url)
            return
        if not info.installer_url:
            QMessageBox.warning(self, "更新", "このリリースにはインストーラーが含まれていません。リリースページを開きます。")
            webbrowser.open(info.page_url)
            return
        if not self._confirm_discard():
            return
        path = self._download_with_progress(info, opener)
        if not path:
            return
        self._save_layout()
        try:
            self._launch_installer(path)
        except Exception as e:
            self._error(e)
            return
        self.model.modified = False   # 確認済みなので closeEvent で再度聞かない（起動できなかったときは、未保存のまま続ける）
        QTimer.singleShot(0, self.close)

    def _download_with_progress(self, info, opener=None) -> str | None:
        dlg = QProgressDialog(f"{info.installer_name} をダウンロードしています...", "中止", 0, 100, self)
        dlg.setWindowTitle("更新をダウンロード")
        dlg.setWindowModality(Qt.WindowModal)
        dlg.setMinimumDuration(0)
        dlg.setAutoClose(False)
        dlg.setValue(0)
        th = _DownloadThread(info, self, opener)
        th.progress.connect(lambda r, t: dlg.setValue(int(r * 100 / t) if t else 0))
        th.done.connect(dlg.accept)
        dlg.canceled.connect(th.cancel)
        th.start()
        self._exec_dialog(dlg)
        th.wait()
        if th.error:
            if "中止" not in th.error:
                QMessageBox.warning(self, "更新", f"ダウンロードに失敗しました。\n{th.error}")
            return None
        return th.path

    def _launch_installer(self, path: str):
        # 今動いている exe の場所（ユーザー用 / 全ユーザー用）に合わせて上書きさせる
        # 環境変数は PyInstaller 用のものを外して渡す（そのまま渡すと、更新後に起動し直したアプリが
        # 古いアプリの一時フォルダーを使おうとして起動に失敗する）
        subprocess.Popen(updater.installer_args(path, sys.executable), env=updater.installer_env(bundle_dir=getattr(sys, "_MEIPASS", None)), close_fds=True)

    def show_about(self):
        QMessageBox.about(self, f"{APP_NAME} について",
                          f"<b>{APP_NAME}</b> {__version__}<br><br>"
                          "PDF の閲覧・ページ編集・電子印鑑ツール。<br>"
                          "Copyright (c) 2026 <a href='https://www.yorozusolutions.com/'>Yorozu Solutions</a> (MIT License)<br>"
                          "最新版: <a href='https://github.com/hidetako/pdf-page-editor/releases'>GitHub Releases</a><br><br>"
                          "使用ライブラリ: PyMuPDF (AGPL-3.0), PySide6 (LGPL-3.0), pyHanko (MIT), cryptography (Apache-2.0/BSD)")

    def _error(self, e: Exception):
        QMessageBox.critical(self, APP_NAME, literal(friendly_error(e)))

    # ------------------------------------------------------------ ファイル
    def open_dialog(self):
        path, _ = QFileDialog.getOpenFileName(self, "PDF を開く", "", PDF_FILTER)
        if path:
            self.open_file(path)

    def _ask_password(self, path: str, wrong: bool = False) -> str | None:
        """パスワード入力（テストではここを差し替える）。キャンセルなら None。"""
        head = "パスワードが違います。\n" if wrong else ""
        text, ok = QInputDialog.getText(self, "パスワード付き PDF", f"{head}{os.path.basename(path)} を開くパスワード:", QLineEdit.Password)
        return text if ok else None

    def _ask_new_password(self, current: str | None) -> str | None:
        """保存時のパスワードの入力。キャンセルなら None、空文字なら解除。
        伏せ字なので、打ち間違えると誰にも開けないファイルになる。もう一度入れてもらって確かめる。"""
        ask = "保存時に掛けるパスワード（空にすると解除）:"
        while True:
            text = self._ask_hidden("パスワードを設定・解除", ask, current or "")
            if not text or text == current:
                return text
            again = self._ask_hidden("パスワードを設定・解除", "確認のため、同じパスワードをもう一度:")
            if again is None or again == text:
                return None if again is None else text
            ask = "2 回の入力が違います。最初から入れ直してください。\n保存時に掛けるパスワード（空にすると解除）:"

    def _ask_hidden(self, title: str, label: str, default: str = "") -> str | None:
        """伏せ字の 1 行入力（テストではここを差し替える）。キャンセルなら None。"""
        text, ok = QInputDialog.getText(self, title, label, QLineEdit.Password, default)
        return text if ok else None

    def open_file(self, path: str):
        if not self._confirm_discard():
            return
        password = None
        while True:
            try:
                self.model.open(path, password)
                break
            except PasswordRequired as e:
                password = self._ask_password(path, wrong=e.wrong)
                if password is None:
                    return
            except Exception as e:
                self._error(e)
                return
        self.current = -1
        self._drag = None
        self.sel_annot = None               # 前の PDF で選んでいた書き込みを引き継がない（Delete で別のものが消えないように）
        self._session_stamps = []
        self._stamp_records = {}
        self._owner_told = False
        self.rules.reload_if_changed()
        self._fill_rule_combo()
        updated = self._refresh_fields(redraw=False)       # 日付の枠を今日の日付に（開いただけでは「変更あり」にしない）
        self.refresh_thumbs(select=[0])
        if updated:
            self.statusBar().showMessage(f"差し替え枠 {updated} か所を、今日の日付・今のルールの内容に更新しました。", 6000)
        if self.auto_toc_panel and self.model.get_toc():
            self.toc_dock.show()
        limits = self.model.restrictions()
        if self.model.password:
            self.statusBar().showMessage("パスワード付き PDF を開きました。保存時も同じパスワードで保護されます（ファイル > パスワードを設定・解除 で変更）", 8000)
        elif limits:
            self.statusBar().showMessage(f"この PDF には制限（{'・'.join(limits)}の禁止）が設定されています。このアプリでは編集でき、保存すると制限は外れます", 10000)
        self._check_signatures(path, announce=True)

    def set_password_dialog(self):
        if self.model.doc is None:
            return
        pw = self._ask_new_password(self.model.password)
        if pw is None:
            return
        try:
            self.model.set_password(pw or None)
        except ValueError as e:
            self._error(e)
            return
        self._update_actions()
        if pw:
            self.statusBar().showMessage("保存するとパスワードで保護されます（開くときに入力が必要になります）", 6000)
        else:
            self.statusBar().showMessage("パスワード保護を解除しました（保存すると反映されます）", 6000)

    def save(self) -> bool:
        if not self.model.path:
            return self.save_as()
        return self._save_to(self.model.path)

    def save_as(self) -> bool:
        path = self._ask_save_path("名前を付けて保存", self.model.path or "untitled.pdf")
        return self._save_to(path) if path else False

    def _ask_save_path(self, title: str, start: str) -> str | None:
        """PDF の保存先を聞く。拡張子が無ければ .pdf を補い、補った名前のファイルが既にあれば上書きしてよいか確かめる
        （保存の画面が確かめたのは、補う前の名前だけなので）。"""
        path, _ = QFileDialog.getSaveFileName(self, title, start, PDF_FILTER)
        if not path:
            return None
        if not path.lower().endswith(".pdf"):
            path += ".pdf"
            if os.path.exists(path) and QMessageBox.question(
                    self, title, f"{os.path.basename(path)} は既にあります。上書きしますか？") != QMessageBox.Yes:
                return None
        return path

    # ------------------------------------------------------------ セキュリティ（署名・PIN・記録）
    def _sec(self) -> dict:
        st = self._settings()
        return {
            "sign_on_save": st.value("security/sign_on_save", True, type=bool),
            "pin_timeout_min": st.value("security/pin_timeout_min", 5, type=int),
            "signer_name": st.value("security/signer_name", "", type=str),
            "signer_org": st.value("security/signer_org", "", type=str),
        }

    def _log(self, event: str, **data):
        if self.audit is None:
            return
        try:
            self.audit.append(event, **data)
        except OSError:
            pass

    def _ensure_identity(self) -> bool:
        """署名用の鍵・証明書を用意する（初回と、証明書が壊れているときは自動で作る）。作れなければ False。"""
        if self.identity.info():
            return True
        sec = self._sec()
        try:
            self.identity.regenerate(sec["signer_name"] or secure_store.user_name(), sec["signer_org"])
        except Exception as e:
            self._error(e)
            return False
        info = self.identity.info()
        self._log("cert_renew", name=info.get("name", ""), fingerprint=info.get("fingerprint", ""))
        self.statusBar().showMessage(f"署名用の証明書を作りました（{info.get('name', '')}）。名前はセキュリティ設定で変えられます", 6000)
        return True

    def _signer_fn(self, reason: str = "保存", mark_stamp: bool = True):
        """保存に渡す署名関数（署名しない設定なら None）。この回に押した印影が残っていれば、その位置に署名欄を置く。"""
        if not self._sec()["sign_on_save"] or not self._ensure_identity():
            return None
        visible = None
        live = self._live_stamps() if mark_stamp else []
        if live:
            rec, idx, rect = live[-1]
            visible = {"page": idx, "box": signing.display_box_to_pdf(self.model.doc[idx], rect)}
            reason = f"押印: {rec['name']}"
        name = self.identity.info().get("name", "")
        password, permissions = self.model.password, self.model.permissions
        return lambda data: signing.sign_pdf_bytes(data, self.identity, reason=reason, password=password,
                                                   permissions=permissions if password else None, visible=visible, name=name)

    def _write_signed(self, path: str, write, signer_args: dict | None = None, **log) -> bool:
        """write(signer) で path に書き出し、記録に残す。署名できなければ、署名なしで書き出して知らせる。署名したかを返す。
        書き出せなければ例外。"""
        sign_error = None
        try:
            signer = self._signer_fn(**(signer_args or {}))
        except Exception as e:              # 署名の準備でつまずいても、保存そのものは必ずできるようにする
            signer, sign_error = None, e
        signed = signer is not None
        failed: list[Exception] = []

        def sign(data: bytes) -> bytes:
            try:
                return signer(data)
            except Exception as e:
                failed.append(e)
                raise

        try:
            write(sign if signer is not None else None)
        except Exception as e:
            if not failed:                  # 署名ではなく、書き出しの失敗（空き容量・使用中など）
                raise
            # 署名に失敗しても保存は済ませる（作業を失わせない）。署名が無いことは知らせる
            signed = False
            write(None)
            sign_error = e
        if sign_error is not None:
            QMessageBox.warning(self, APP_NAME, literal(f"電子署名を付けられなかったため、署名なしで保存しました。\n{sign_error}\n\n"
                                                        "続くときは「セキュリティ」の「証明書を作り直す」を試してください。"))
        try:
            digest = secure_store.file_sha256(path)
        except OSError:
            digest = ""
        self._log("save", file=path, sha256=digest, signed=signed, **log)
        return signed

    def _live_stamps(self) -> list[tuple[dict, int, fitz.Rect]]:
        """この回に押して、今も残っている印影の (記録, 今のページ, 場所)。押した順。
        取り消したものは入れない。押したあとにページを並べ替えても見つけられるよう、全ページから探す。"""
        if not self._session_stamps:
            return []
        where = {x: (i, r) for i in range(self.model.page_count) for x, r in self.model.stamps_on_page(i)}
        latest: dict[int, dict] = {}            # 取り消して押し直すと、同じ番号が使い回される。新しい記録だけを見る
        for rec in self._session_stamps:
            latest.pop(rec["xref"], None)
            latest[rec["xref"]] = rec
        return [(rec, *where[x]) for x, rec in latest.items() if x in where]

    def _confirm_lose_signature(self, path: str) -> bool:
        """開いている PDF に他の人の署名があり、それを上書きしようとしているなら、失われることを確かめる。
        このアプリが保存のたびに自動で付けた署名（別の PC のものも含む）は、付け直すものなので聞かない。"""
        if not self.model.path or not same_path(path, self.model.path):
            return True
        others = [s for s in self.sig_status if not s.trusted and not s.field_name.startswith(signing.FIELD_PREFIX)]
        if not others:
            return True
        names = "、".join(dict.fromkeys(s.signer or "名前なし" for s in others))
        return QMessageBox.question(
            self, "電子署名", literal(f"この PDF には、ほかの人の電子署名（{names}）があります。\n上書き保存すると、その署名は失われて元に戻せません。\n"
                                  "署名を残すには「名前を付けて保存」で別のファイルにしてください。\n\n上書きしますか？"),
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes

    def _confirm_overwrite(self, path: str) -> bool:
        """上書きで失われるもの（ほかで加えられた変更・閲覧用のパスワード）があれば、確かめる。"""
        if self.model.path and same_path(path, self.model.path) and self.model.changed_on_disk():
            if QMessageBox.question(
                    self, "保存", "このファイルは、開いたあとにほかのウィンドウ・ソフト・PC で書き換えられています。\n"
                    "上書き保存すると、そちらの変更は失われます。両方を残すには「名前を付けて保存」で別のファイルにしてください。\n\n上書きしますか？",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return False
        if self.model.owner_only and not self._owner_told:
            if QMessageBox.question(
                    self, "パスワード", "この PDF は、管理者用のパスワードで開いています。\n保存したファイルは、閲覧用のパスワードでは開けなくなり、"
                    "今回入れた管理者用のパスワードだけで開けるようになります。\n\n保存しますか？",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return False
            self._owner_told = True
        return True

    def _save_to(self, path: str) -> bool:
        if not self._confirm_overwrite(path) or not self._confirm_lose_signature(path):
            return False
        try:
            signed = self._write_signed(path, lambda signer: self.model.save(path, signer=signer), stamps=len(self._live_stamps()))
        except Exception as e:
            self._error(e)
            return False
        self._session_stamps = []
        self.statusBar().showMessage(f"保存しました: {path}" + ("（電子署名付き）" if signed else ""), 4000)
        self._update_actions()
        self._check_signatures(path)
        return True

    def _check_signatures(self, path: str, announce: bool = False):
        """PDF の署名を調べてステータスバーに出す。"""
        try:
            self.sig_status = signing.verify_pdf(path, self.identity, password=self.model.password)
        except Exception as e:
            # 調べられなかったのを「署名なし」と言わない（ほかの人の署名を、確認なしに上書きすることになる）
            has_sig = self.model.doc is not None and self.model.doc.get_sigflags() > 0
            self.sig_status = [signing.SignatureStatus("", "", "", "", "", False, False, False, error=type(e).__name__)] if has_sig else []
        if not self.sig_status:
            self.sig_label.setText("")
            return
        bad = [s for s in self.sig_status if not s.ok]
        if bad and all(s.error for s in bad):
            self.sig_label.setText("署名: 確認できません")
            self.sig_label.setStyleSheet("color:#8a6d00; font-weight:bold;")
        elif bad:
            self.sig_label.setText("署名: 変更あり")
            self.sig_label.setStyleSheet("color:#b00020; font-weight:bold;")
        else:
            trusted = all(s.trusted for s in self.sig_status)
            self.sig_label.setText("署名: 有効" + ("" if trusted else "（別の証明書）"))
            self.sig_label.setStyleSheet("color:#1b7f3b;")
        if announce:
            # 開いたときの他の知らせ（差し替え枠の更新など）を消さないよう、後ろに足す
            cur = self.statusBar().currentMessage()
            self.statusBar().showMessage((cur + "   " if cur else "") + "電子署名: " + self.sig_status[-1].summary()
                                         + "（ステータスバーの「署名」で詳細）", 8000)

    def show_signature_status(self):
        if self.model.doc is None:
            return
        if self.model.path and os.path.exists(self.model.path):
            self._check_signatures(self.model.path)
        name = os.path.basename(self.model.path) if self.model.path else "（未保存）"
        text = security_ui.signature_report(self.sig_status, name)
        if self.model.modified:
            text += "\n\n（未保存の変更があります。保存すると署名を付け直します）"
        QMessageBox.information(self, "電子署名の確認", text)

    def _ask_pin(self, purpose: str, wrong: bool = False) -> str | None:
        """PIN の入力（テストではここを差し替える）。キャンセルなら None。"""
        return security_ui.ask_pin(self, purpose, wrong)

    def _ask_new_pin(self) -> str | None:
        dlg = security_ui.PinSetupDialog(self, self.stamp_lib.has_pin, verify=self.stamp_lib.verify_pin,
                                         on_fail=lambda: self._log("pin_failed", purpose="PIN の変更"))
        return dlg.pin() if self._exec_dialog(dlg) == QDialog.Accepted else None

    def _pin_gate(self, purpose: str) -> bool:
        """PIN が要る操作の前に呼ぶ。有効時間内なら聞かない。3 回間違えるか、キャンセルで False。"""
        lib = self.stamp_lib
        lib.reload_if_changed()
        if not lib.has_pin:
            # PIN を求める印鑑なのに PIN が無い（別 PC から取り込んだなど）→ その場で設定してもらう
            pin = self._ask_new_pin()
            if not pin:
                return False
            lib.set_pin(pin)
            self._log("pin_set")
            self._pin_ok_until, self._pin_ok_for = time.monotonic() + self._sec()["pin_timeout_min"] * 60, lib.pin_record
            return True
        if time.monotonic() < self._pin_ok_until and self._pin_ok_for == lib.pin_record:
            return True
        wrong = False
        for _attempt in range(3):
            pin = self._ask_pin(purpose, wrong)
            if pin is None:
                return False
            if lib.verify_pin(pin):
                self._pin_ok_until, self._pin_ok_for = time.monotonic() + self._sec()["pin_timeout_min"] * 60, lib.pin_record
                return True
            wrong = True
            self._log("pin_failed", purpose=purpose)
        QMessageBox.warning(self, "PIN", "PIN を 3 回間違えました。操作を取りやめます（記録に残ります）。")
        return False

    def security_dialog(self):
        self.stamp_dock_widget.sync_library()
        dlg = security_ui.SecurityDialog(self, self.stamp_lib, self.identity, self._sec(), self.audit, secure_store.method())
        if self._exec_dialog(dlg) != QDialog.Accepted:
            self.stamp_dock_widget.refresh(self.stamp_dock_widget.current_stamp().id if self.stamp_dock_widget.current_stamp() else None)
            return
        v = dlg.result_values()
        st = self._settings()
        st.setValue("security/sign_on_save", bool(v["sign_on_save"]))
        st.setValue("security/pin_timeout_min", int(v["pin_timeout_min"]))
        st.setValue("security/signer_name", v["signer_name"])
        st.setValue("security/signer_org", v["signer_org"])
        info = self.identity.info() if self.identity.exists() else {}
        changed = info and (info.get("name", "") != v["signer_name"] or info.get("organization", "") != v["signer_org"])
        if v["cert_regenerate"] or changed:
            try:
                self.identity.regenerate(v["signer_name"] or secure_store.user_name(), v["signer_org"])
                info = self.identity.info()
                self._log("cert_renew", name=info.get("name", ""), fingerprint=info.get("fingerprint", ""))
                self.statusBar().showMessage("署名用の証明書を作り直しました。以後の保存はこの証明書で署名します", 6000)
            except Exception as e:
                self._error(e)
        self._pin_ok_until = 0.0
        self.stamp_dock_widget.refresh(self.stamp_dock_widget.current_stamp().id if self.stamp_dock_widget.current_stamp() else None)
        if self.model.path and os.path.exists(self.model.path):
            self._check_signatures(self.model.path)

    def show_audit_log(self):
        self._exec_dialog(security_ui.AuditLogDialog(self, self.audit))

    def extract_selected(self):
        sel = self.thumbs.selected_indices()
        if not sel:
            return
        path = self._ask_save_path("選択ページを抽出", "extract.pdf")
        if not path:
            return
        if self.model.path and same_path(path, self.model.path):
            self._error(ValueError("開いている PDF と同じ名前には抽出できません（ほかのページが失われます）。別の名前にしてください。"))
            return
        try:
            self._write_signed(path, lambda signer: self.model.extract(sel, path, signer=signer),
                               {"reason": "ページの抽出", "mark_stamp": False}, detail="ページの抽出")
        except Exception as e:
            self._error(e)
            return
        self.statusBar().showMessage(f"{len(sel)} ページを抽出: {path}" + ("（元の PDF と同じパスワード付き）" if self.model.password else ""), 6000)

    # ------------------------------------------------------------ 印刷
    def print_dialog(self, model: PdfModel | None = None):
        """印刷する。model を渡すとその文書（差し替え印刷で中身を入れた複製）を、渡さなければ開いている文書を印刷する。
        開いている文書に差し替え枠があるときは、先に中身を確かめる画面（差し替え印刷）を出す。"""
        if self.model.doc is None or self.model.page_count == 0:
            return
        if not isinstance(model, PdfModel):
            model = None
        if model is None and self.model.fields():
            self.fill_print()
            return
        printer = QPrinter(QPrinter.HighResolution)
        printer.setDocName(os.path.basename(self.model.path) if self.model.path else "無題")
        printer.setFromTo(1, self.model.page_count)
        dlg = QPrintDialog(printer, self)
        dlg.setWindowTitle("印刷")
        opts = QPrintDialog.PrintToFile | QPrintDialog.PrintPageRange | QPrintDialog.PrintCurrentPage | QPrintDialog.PrintCollateCopies
        if len(self.thumbs.selected_indices()) > 0:
            opts |= QPrintDialog.PrintSelection
        dlg.setOptions(opts)
        dlg.setMinMax(1, self.model.page_count)
        if self._exec_print_dialog(dlg) != QPrintDialog.Accepted:
            return
        pages = self._print_page_list(printer)
        if not pages:
            self.statusBar().showMessage("印刷するページがありません。", 4000)
            return
        try:
            self.print_pages(printer, pages, model)
        except Exception as e:
            self._error(e)
            return
        if self._print_canceled:
            self.statusBar().showMessage("印刷を中止しました（既に送ったページは印刷されることがあります）。", 6000)
            return
        dest = printer.outputFileName() or printer.printerName() or "プリンター"
        self.statusBar().showMessage(f"{len(pages)} ページを印刷しました: {dest}", 5000)

    def _exec_print_dialog(self, dlg: QPrintDialog) -> int:
        """印刷ダイアログを表示して結果を返す（テストではここを差し替える）。"""
        return dlg.exec()

    def _print_page_list(self, printer: QPrinter) -> list[int]:
        """ダイアログの選択（すべて / 現在のページ / 選択 / 範囲）から印刷するページ番号 (0 始まり) を決める。"""
        n = self.model.page_count
        rng = printer.printRange()
        if rng == QPrinter.CurrentPage:
            return [self.current] if 0 <= self.current < n else []
        if rng == QPrinter.Selection:
            return [i for i in self.thumbs.selected_indices() if 0 <= i < n]
        if rng == QPrinter.PageRange:
            ranges = printer.pageRanges()           # 「1,3-5」のような飛び飛びの指定
            if len(ranges.toRangeList()) > 1:
                return [i for i in range(n) if ranges.contains(i + 1)]
            lo, hi = printer.fromPage(), printer.toPage()
            if lo <= 0 and hi <= 0:
                return list(range(n))
            lo = max(1, lo)
            hi = n if hi <= 0 else min(hi, n)
            return list(range(lo - 1, hi))
        return list(range(n))

    def print_pages(self, printer: QPrinter, pages: list[int], model: PdfModel | None = None):
        """各ページを印刷解像度で描画し、用紙の印刷可能領域に収めて（縦横比維持・中央）出力する。
        横長のページは用紙に合わせて自動で回転する。表示モード（暖色・反転）は印刷には適用しない。"""
        model = model or self.model
        doc = model.doc
        painter = QPainter()
        self._print_canceled = False
        if not painter.begin(printer):
            raise RuntimeError("プリンターを開けませんでした。")
        progress = QProgressDialog("印刷しています…", "中止", 0, len(pages), self)
        progress.setWindowTitle("印刷")
        progress.setWindowModality(Qt.WindowModal)
        progress.setMinimumDuration(800)            # すぐ終わる印刷では出さない
        try:
            dpi = max(72, min(printer.resolution(), PRINT_MAX_DPI))
            for k, idx in enumerate(pages):
                progress.setValue(k)
                if progress.wasCanceled():
                    self._print_canceled = True
                    printer.abort()
                    break
                if k > 0:
                    printer.newPage()
                rect = doc[idx].rect
                landscape = rect.width > rect.height
                # 描画の原点は印刷できる範囲の左上。pageRect は用紙の左上から測った値なので、原点を合わせる
                # （そのまま使うと余白が二重に付き、右と下が印刷できる範囲からはみ出して欠ける）
                area = QRectF(QPointF(0, 0), printer.pageRect(QPrinter.DevicePixel).size())
                area_landscape = area.width() > area.height()
                # 用紙に収めたときの大きさに合わせて描く（小さい原稿は拡大でぼやけず、大きい図面は無駄に巨大な画像にならない）
                pw, ph = area.width() / printer.resolution() * 72, area.height() / printer.resolution() * 72      # 印刷できる範囲 (pt)
                if landscape != area_landscape:
                    pw, ph = ph, pw
                img = pix_to_qimage(model.render(idx, scale=dpi / 72 * min(pw / (rect.width or 1), ph / (rect.height or 1)), for_print=True))
                painter.save()
                painter.setRenderHint(QPainter.SmoothPixmapTransform, True)
                if landscape != area_landscape:
                    # 用紙の向きと合わなければ 90° 回して収める。/Rotate 90 のページ（スキャンの横長原稿に多い）が
                    # 元の向きで出るよう反時計回りにする
                    painter.translate(area.center())
                    painter.rotate(-90)
                    painter.translate(-area.center())
                    aw, ah = area.height(), area.width()
                else:
                    aw, ah = area.width(), area.height()
                s = min(aw / img.width(), ah / img.height())
                w, h = img.width() * s, img.height() * s
                cx, cy = area.center().x(), area.center().y()
                painter.drawImage(QRectF(cx - w / 2, cy - h / 2, w, h), img)
                painter.restore()
        finally:
            shown = progress.isVisible()
            progress.reset()
            progress.deleteLater()
            if shown:
                self.activateWindow()       # 進み具合の小窓を閉じたあと、キー操作が元の画面に戻るように
            painter.end()

    # ------------------------------------------------------------ 編集
    def insert_dialog(self):
        paths, _ = QFileDialog.getOpenFileNames(self, "挿入するファイル（選択ページの後に挿入）", "", INSERT_FILTER)
        if paths:
            self.insert_files(paths)

    def insert_files(self, paths: list[str]):
        if not paths:
            return
        is_new = self.model.doc is None
        if is_new:
            self.model.new()
        sel = self.thumbs.selected_indices()
        at = (sel[-1] + 1) if sel else self.model.page_count
        first = at
        total = 0
        failed: list[str] = []
        with self.model.one_undo():             # 何十個も一度に入れても、1 回の「元に戻す」で全部戻せるように
            for p in paths:
                password, n = None, 0
                while True:
                    try:
                        n = self.model.insert_file(p, at, password)
                    except PasswordRequired as e:
                        password = self._ask_password(p, wrong=e.wrong)
                        if password is not None:
                            continue
                    except Exception as e:      # 1 つが壊れていても、残りは入れる
                        failed.append(f"{os.path.basename(p)}: {friendly_error(e)}")
                    break
                at += n
                total += n
        if failed:
            self._error(ValueError("挿入できなかったファイルがあります。\n" + "\n".join(failed)))
        if total:
            self.refresh_thumbs(select=list(range(first, first + total)))
        elif is_new:
            self.model.close()                  # 何も入らなかった。空の文書を残すと、次の PDF が「開く」ではなく「挿入」になる
            self.refresh_thumbs()
        else:
            self._update_actions()

    def delete_selected(self):
        if self.sel_annot is not None:
            # 書き込みを選んでいるときの Delete は、ページではなく書き込みを消す（ページを誤って消さないため）
            self.delete_selected_annot()
            return
        sel = self.thumbs.selected_indices()
        if not sel:
            return
        try:
            self.model.delete(sel)
        except Exception as e:
            self._error(e)
            return
        nxt = min(sel[0], self.model.page_count - 1)
        self.refresh_thumbs(select=[nxt])
        self.statusBar().showMessage(f"{len(sel)} ページを削除しました。Ctrl+Z で戻せます", 5000)

    def rotate(self, deg: int):
        sel = self.thumbs.selected_indices()
        if not sel:
            return
        self.model.rotate(sel, deg)
        self.refresh_thumbs(select=sel)

    def move(self, delta: int):
        sel = self.thumbs.selected_indices()
        if not sel:
            return
        new_sel = self.model.move_pages(sel, delta)
        self.refresh_thumbs(select=new_sel)

    def _on_reordered(self):
        order = self.thumbs.current_order()
        moved = {it.data(Qt.UserRole) for it in self.thumbs.selectedItems()}
        try:
            self.model.reorder(order)
        except Exception as e:
            self._error(e)
            order = list(range(self.model.page_count))
        self.refresh_thumbs(select=[k for k, page in enumerate(order) if page in moved])     # 動かしたページを選んだままにする

    def undo(self):
        with self._log_stamp_changes():
            self.model.undo()
        self.refresh_thumbs(select=[min(self.current, self.model.page_count - 1)] if self.model.page_count else [])

    def redo(self):
        with self._log_stamp_changes():
            self.model.redo()
        self.refresh_thumbs(select=[min(self.current, self.model.page_count - 1)] if self.model.page_count else [])

    @contextlib.contextmanager
    def _log_stamp_changes(self):
        """「元に戻す」「やり直し」で、このアプリで押した印影が消えた・戻ったときも記録に残す。"""
        def present() -> dict[int, int]:
            if not self._stamp_records:
                return {}
            return {x: i for i in range(self.model.page_count) for x, _r in self.model.stamps_on_page(i) if x in self._stamp_records}
        before = present()
        yield
        after = present()
        for event, xrefs, pages, how in (("unstamp", before.keys() - after.keys(), before, "元に戻す・やり直し"),
                                         ("stamp", after.keys() - before.keys(), after, "元に戻す・やり直しで復元")):
            for x in sorted(xrefs):
                self._log(event, stamp=self._stamp_records[x]["name"], file=self.model.path or "", page=pages[x] + 1, detail=how)

    # ------------------------------------------------------------ 電子印鑑
    def _toggle_stamp_mode(self, on: bool):
        self._set_stamp_mode(on)

    def _cancel_modes(self):
        """Esc: 押印・付箋モードを終える。書き込み中は、まず道具を「選択」に戻し、次の Esc でリボンを閉じる。"""
        if self._drag is not None:
            self._abort_drag()
        self._set_field_mode(False)
        self._set_stamp_mode(False)
        self._set_note_mode(False)
        had_selection = self.sel_annot is not None or bool(self.selected_text)
        self.clear_selection()
        self._select_annot(None)
        if self.ribbon.isVisible():
            if self.ribbon.tool() != "select":
                self.ribbon.set_tool("select")
            elif not had_selection:
                self._toggle_write(False)

    # ------------------------------------------------------------ 書き込みリボン
    @property
    def write_tool(self) -> str:
        """今の道具。リボンを閉じているときは「選択」。"""
        return self.ribbon.tool() if self.ribbon.isVisible() else "select"

    @property
    def text_mode(self) -> bool:
        return self.write_tool == "text"

    @property
    def drag_annot(self):
        """注釈をドラッグで移動している最中なら (ページ, 注釈, 掴んだ点)。"""
        d = self._drag
        return (d["index"], d["annot"], d["start"]) if d and d["kind"] == "move" else None

    def _toggle_write(self, on: bool):
        if on and self.model.doc is None:
            self.statusBar().showMessage("先に PDF を開いてください。", 3000)
            on = False
        if on:
            self._set_field_mode(False)
            self._set_stamp_mode(False)
            self._set_note_mode(False)
            if not self.ribbon._fonts_loaded:
                QApplication.setOverrideCursor(Qt.WaitCursor)     # PC のフォントを調べるので少し時間がかかる
                try:
                    self.ribbon.ensure_fonts()
                finally:
                    QApplication.restoreOverrideCursor()
        self.a_write.setChecked(on)
        if not on and self.ribbon.tool() != "select":
            self.ribbon.blockSignals(True); self.ribbon.set_tool("select"); self.ribbon.blockSignals(False)
        # 「書き込み」タブを開く / 元のタブへ戻す（タブ側からの切り替えで呼ばれたときは、すでにそのタブになっている）
        if on:
            self.rib.set_current("write")
        elif self.rib.current() == "write":
            self.rib.set_current(self._last_tab)
        self._apply_tool()
        if on:
            self.statusBar().showMessage("書き込み: 上のリボンで道具を選びます。終えるには「ホーム」タブか Esc")
        else:
            self.statusBar().clearMessage()
        # リボンの出し入れでページの表示幅は変わらないが、高さが変わるので見えている範囲を描き直す
        QTimer.singleShot(0, self._render_visible)

    def _on_tool_changed(self, tool: str):
        if self._drag is not None:
            self._abort_drag()
        if tool != "select":
            self.clear_selection()
            self._select_annot(None)
        self._apply_tool()
        self.statusBar().showMessage(TOOL_HINTS.get(tool, ""))

    def _apply_tool(self):
        """今の道具をすべてのページ表示に反映する（カーソルと、クリック / ドラッグのどちらで受けるか）。"""
        tool = self.write_tool
        for v in self.views:
            v.set_text_mode(tool == "text")
            v.set_draw_mode(tool in DRAW_TOOLS or self.field_mode)     # 差し替え枠もドラッグで置く
        self._update_ribbon_context()

    def _update_ribbon_context(self):
        info = self._selected_info()
        text = self.write_tool == "text" or (self.write_tool == "select" and info is not None and info["type"] == fitz.PDF_ANNOT_FREE_TEXT)
        self.ribbon.set_context("text" if text else "shape")

    def _on_style_changed(self, what: str):
        """リボンの設定が変わった。次に書くものに使うほか、選択中の書き込みがあればそれにも適用する。"""
        self.ribbon.save_settings(self._settings())
        info = self._selected_info()
        if info is None or self.sel_annot is None:
            return
        index, xref = self.sel_annot
        rb = self.ribbon
        t = info["type"]
        kw: dict = {}
        if t == fitz.PDF_ANNOT_FREE_TEXT:
            if what == "color":
                kw["color"] = rb.color()
            elif what == "fontsize":
                kw["fontsize"] = rb.fontsize()
            elif info["font"] is not None:          # フォント・背景・枠は、このアプリで書いた文字だけ
                if what == "font":
                    kw["font"] = rb.font_key()
                elif what == "textbg":
                    kw["fill"] = rb.text_bg()
                elif what == "border":
                    kw["border"] = rb.text_border()
                    kw["border_style"] = rb.text_border_style()     # 枠を付けた瞬間に、リボンで選んでいる線と太さにする
                    kw["border_width"] = rb.text_border_width()
                elif what == "borderstyle" and info["border"]:
                    kw["border_style"] = rb.text_border_style()
                elif what == "borderwidth" and info["border"]:
                    kw["border_width"] = rb.text_border_width()
        else:
            shape = t in (fitz.PDF_ANNOT_SQUARE, fitz.PDF_ANNOT_CIRCLE)
            if what == "color":
                kw["color"] = rb.color()
                if shape and info["fill"] is not None:
                    kw["fill"] = rb.color()
            elif what == "width" and t not in (fitz.PDF_ANNOT_TEXT, fitz.PDF_ANNOT_HIGHLIGHT, fitz.PDF_ANNOT_UNDERLINE,
                                               fitz.PDF_ANNOT_STRIKE_OUT, fitz.PDF_ANNOT_SQUIGGLY):
                kw["width"] = rb.width()
            elif what == "opacity":
                kw["opacity"] = rb.opacity()
            elif what == "fill" and shape:
                kw["fill"] = rb.color() if rb.fill_enabled() else None
        if not kw:
            return
        try:
            xref = self.model.set_annot_style(index, xref, **kw)
        except Exception as e:
            self._error(e)
            return
        self.sel_annot = (index, xref)
        self._refresh_page(index)

    # ------------------------------------------------------------ 注釈の選択
    def _selected_info(self) -> dict | None:
        if self.sel_annot is None or self.model.doc is None:
            return None
        return self.model.annot_info(*self.sel_annot)

    def _select_annot(self, index: int | None, xref: int | None = None, reflect: bool = True):
        """注釈を選択する（index=None で選択解除）。選択中は枠と、大きさを変えられるものには右下のつまみを出す。"""
        self.sel_annot = (index, xref) if index is not None and xref is not None else None
        self._update_annot_box()
        info = self._selected_info()
        if info is not None and reflect and self.ribbon.isVisible():
            self.ribbon.reflect(info)
        self._update_ribbon_context()
        if hasattr(self, "a_del_annot"):
            self.a_del_annot.setEnabled(self.sel_annot is not None)

    def _update_annot_box(self):
        info = self._selected_info()
        if info is None:
            self.sel_annot = None
        for v in self.views:
            if info is not None and v.index == self.sel_annot[0]:
                v.set_annot_box(self._frac_rect(v.index, info["rect"]), handle=info["resizable"])
            elif v.annot_box is not None:
                v.set_annot_box(None)

    def _on_handle(self, index: int, pt: tuple[float, float]) -> bool:
        """pt が、選択中の注釈の右下のつまみの上か。"""
        info = self._selected_info()
        if info is None or self.sel_annot[0] != index or not info["resizable"]:
            return False
        tol = (HANDLE_PX / 2 + 3) / max(0.01, self._view_scale(index))
        r = info["rect"]
        return abs(pt[0] - r.x1) <= tol and abs(pt[1] - r.y1) <= tol

    def delete_selected_annot(self):
        if self.sel_annot is None:
            return
        info = self._selected_info()
        index, xref = self.sel_annot
        self.remove_annot(index, xref, info["kind"] if info else "書き込み")

    def _refresh_page(self, index: int):
        """1 ページだけ描き直す（書き込みのたびに全ページを作り直すと遅いため）。"""
        if self.model.doc is None or not (0 <= index < self.model.page_count) or index >= len(self.views):
            return
        it = self.thumbs.item(index)
        if it is not None:
            it.setIcon(QIcon(QPixmap.fromImage(pix_to_qimage(self.model.render(index, max_width=THUMB_W)))))
        self._words_cache.pop(index, None)
        self._annots_cache.pop(index, None)
        self.views[index].rendered_key = None
        self._render_visible()
        self._update_annot_box()
        self._update_actions()

    def _toggle_note_mode(self, on: bool):
        self._set_note_mode(on)

    def _set_note_mode(self, on: bool):
        if on and self.model.doc is None:
            self.statusBar().showMessage("先に PDF を開いてください。", 3000)
            on = False
        if on:
            self._set_field_mode(False)
            self._set_stamp_mode(False)
            if self.ribbon.isVisible():
                self._toggle_write(False)
        self.note_mode = on
        self.a_note.setChecked(on)
        for v in self.views:
            v.set_note_mode(on)
        if on:
            self.statusBar().showMessage("付箋モード: ページ上をクリックするとメモを貼ります（Esc で終了）")
        elif self.model.doc is not None:
            self.statusBar().clearMessage()

    def _set_stamp_mode(self, on: bool):
        if on:
            self._set_field_mode(False)
            self._set_note_mode(False)
            if self.ribbon.isVisible():
                self._toggle_write(False)
        refused = ""
        if on and self.model.doc is None:
            refused = "先に PDF を開いてください。"
        elif on and self.stamp_dock_widget.current_stamp() is None:
            refused = "押す印鑑が選ばれていません。右の印鑑パネルの一覧で選ぶか、「新規」で作ってください。"
            self._show_dock(self.stamp_dock, True)
        on = on and not refused
        self.stamp_mode = on
        self.a_stamp.setChecked(on)
        self.stamp_dock_widget.btn_mode.blockSignals(True); self.stamp_dock_widget.set_mode(on); self.stamp_dock_widget.btn_mode.blockSignals(False)
        self._refresh_ghost()
        if on:
            # 印鑑パネルが閉じていると印鑑を選べないので、押印モードに入ったら自動で開いて前面に出す
            self.stamp_dock.show()
            self.stamp_dock.raise_()
            self.statusBar().showMessage("押印モード: ページ上をクリックすると押印します（Esc で終了）")
        elif refused:
            self.statusBar().showMessage(refused, 5000)
        else:
            self.statusBar().clearMessage()

    @property
    def view(self) -> PageView | None:
        """現在ページの PageView（文書なしなら None）。"""
        return self.views[self.current] if 0 <= self.current < len(self.views) else None

    def _refresh_ghost(self):
        if not getattr(self, "stamp_mode", False):
            for v in self.views:
                v.set_stamp_mode(False)
            return
        try:
            png = self.stamp_dock_widget.render_current()
        except Exception:
            for v in self.views:
                v.set_stamp_mode(False)
            return
        st = self.stamp_dock_widget.settings()
        w_pt, h_pt = self._stamp_size_pt(st)
        base = png_to_qpixmap(png)
        cache: dict[int, QPixmap] = {}
        for v in self.views:
            k = self._view_scale(v.index)
            key = int(w_pt * k)
            if key not in cache:
                cache[key] = base.scaled(max(1, key), max(1, int(h_pt * k)), Qt.KeepAspectRatio, Qt.SmoothTransformation)
            v.set_stamp_mode(True, cache[key])

    @staticmethod
    def _stamp_size_pt(st: dict) -> tuple[float, float]:
        s = st["stamp"]
        w0, h0 = s.size_pt()
        w = st["size_mm"] * MM
        return w, w * h0 / (w0 or 1)

    def _page_point(self, index: int, frac: QPointF) -> tuple[float, float]:
        rect = self.model.doc[index].rect
        return frac.x() * rect.width, frac.y() * rect.height

    def _on_page_clicked(self, index: int, frac: QPointF):
        if self.model.doc is None:
            return
        if self.note_mode:
            self._set_current(index)
            self.add_note_at(index, self._page_point(index, frac))
            return
        if self.text_mode:
            self._text_click(index, frac)
            return
        if not getattr(self, "stamp_mode", False):
            return
        st = self.stamp_dock_widget.settings()
        if st["stamp"] is None:
            return
        self._set_current(index)
        stamp = st["stamp"]
        if stamp.require_pin and not self._pin_gate(f"「{stamp.name}」の押印"):
            return
        tilt = random_tilt(st["tilt_max"])
        try:
            png = self.stamp_dock_widget.render_current(tilt=tilt)
            w_pt, h_pt = self._stamp_size_pt(st)
            if tilt:
                # 傾けると外接矩形が広がるので、画像の縦横比に合わせて矩形を拡大
                import math
                a = math.radians(abs(tilt))
                w_pt, h_pt = w_pt * math.cos(a) + h_pt * math.sin(a), w_pt * math.sin(a) + h_pt * math.cos(a)
            rect = self.model.doc[index].rect
            center = (frac.x() * rect.width, frac.y() * rect.height)
            xref = self.model.stamp(index, png, center, w_pt, h_pt)
        except Exception as e:
            self._error(e)
            return
        self._session_stamps.append({"xref": xref, "name": stamp.name})
        self._stamp_records[xref] = self._session_stamps[-1]
        self._log("stamp", stamp=stamp.name, stamp_id=stamp.id, kind=stamp.kind, file=self.model.path or "",
                  page=index + 1, pos=[round(center[0], 1), round(center[1], 1)], size_mm=round(st["size_mm"], 1),
                  pin=bool(stamp.require_pin))
        self._refresh_page(index)
        self.statusBar().showMessage(f"押印しました（ページ {index + 1}）。続けてクリックで押印、Esc で終了", 5000)

    def _on_page_context(self, index: int, frac: QPointF, gpos: QPoint):
        """ページ上の右クリック。押印の上なら「この押印を取り消す」を出す。"""
        if self.model.doc is None or not (0 <= index < self.model.page_count):
            return
        self._set_current(index)
        rect = self.model.doc[index].rect
        pt = (frac.x() * rect.width, frac.y() * rect.height)
        xref = self.model.stamp_at(index, pt)
        note = self._note_hit(index, pt)
        annot = None if note is not None else self._annot_hit(index, pt)
        menu = QMenu(self)
        if self.selected_text and self.sel_page == index:
            menu.addAction("コピー", self.copy_selection)
            menu.addAction("蛍光ペン", lambda: self.apply_markup("highlight"))
            menu.addAction("下線", lambda: self.apply_markup("underline"))
            menu.addAction("取り消し線", lambda: self.apply_markup("strikeout"))
            menu.addSeparator()
        link = links.link_at(self._links(index), pt)
        if link is not None:
            if link.kind == "blocked":
                menu.addAction("このリンクは開けません").setEnabled(False)
            else:
                menu.addAction({"page": f"リンク先（{link.page + 1} ページ）へ移動", "uri": "リンクを開く...",
                                "file": "リンク先の PDF を開く..."}[link.kind], lambda: self.follow_link(link))
            if link.kind != "page":
                menu.addAction("リンク先をコピー", lambda: self._copy_link(link))
            menu.addSeparator()
        if note is not None:
            menu.addAction("付箋を編集...", lambda: self.edit_note(index, note))
            menu.addAction("付箋の色を変更...", lambda: self.recolor_annot(index, note["xref"]))
            menu.addAction("付箋を削除", lambda: self.remove_note(index, note["xref"]))
            menu.addSeparator()
        elif annot is not None:
            kind = annot["kind"]
            self._select_annot(index, annot["xref"])
            if annot.get("field"):
                menu.addAction("この枠のルールを変える...", lambda: self.edit_field(index, annot))
                menu.addAction("文字サイズを変更...", lambda: self.resize_annot_text(index, annot))
            elif annot["type"] == fitz.PDF_ANNOT_FREE_TEXT:
                menu.addAction("文字を編集...", lambda: self.edit_annot_text(index, annot))
                menu.addAction("文字サイズを変更...", lambda: self.resize_annot_text(index, annot))
            menu.addAction(f"{kind}の色を変更...", lambda: self.recolor_annot(index, annot["xref"]))
            menu.addAction(f"この{kind}を削除", lambda: self.remove_annot(index, annot["xref"], kind))
            menu.addSeparator()
        if xref is None:
            none = menu.addAction("ここに取り消せる押印はありません")
            none.setEnabled(False)
        else:
            menu.addAction("この押印を取り消す", lambda: self.remove_stamp(index, xref))
        menu.addSeparator()
        menu.addAction("ここに付箋を追加...", lambda: self.add_note_at(index, pt))
        menu.addAction("このページをしおりに追加...", lambda: self.add_bookmark(index))
        if self.stamp_mode or self.note_mode or self.ribbon.isVisible():
            menu.addSeparator()
            menu.addAction("押印・付箋・書き込みを終了", self._end_all_modes)
        self._popup_menu(menu, gpos)

    def _end_all_modes(self):
        self._set_field_mode(False)
        self._set_stamp_mode(False)
        self._set_note_mode(False)
        if self.ribbon.isVisible():
            self._toggle_write(False)

    def _annot_hit(self, index: int, pt: tuple[float, float], items: list[dict] | None = None) -> dict | None:
        """付箋以外の注釈の当たり判定。items は、そのページの注釈の一覧が手元にあるとき。"""
        a = self.model.annot_at(index, pt, pad=ANNOT_HIT_PAD, items=items)
        return a if a is not None and a["type"] != fitz.PDF_ANNOT_TEXT else None

    def _note_hit(self, index: int, pt: tuple[float, float], items: list[dict] | None = None) -> dict | None:
        """付箋アイコンの当たり判定（少し広めに取る）。"""
        p = fitz.Point(*pt)
        hits = []
        for n in self.model.notes_on_page(index) if items is None else items:
            r = fitz.Rect(n["rect"])
            r.x0 -= NOTE_HIT_PAD; r.y0 -= NOTE_HIT_PAD; r.x1 += NOTE_HIT_PAD; r.y1 += NOTE_HIT_PAD
            if r.contains(p):
                hits.append(n)
        return hits[-1] if hits else None

    def _on_page_hovered(self, index: int, frac: QPointF, gpos: QPoint):
        """付箋の上にマウスが来たら内容をツールチップで出す。"""
        if self.model.doc is None or not (0 <= index < self.model.page_count):
            return
        pt = self._page_point(index, frac)
        v = self.views[index]
        if self._drag is not None:
            return
        # マウスが動くたびに PDF から読み直すと、書き込みの多いページで動きが重くなる
        if index not in self._annots_cache:
            self._annots_cache[index] = self.model.annots_on_page(index)
        items = self._annots_cache[index]
        note = self._note_hit(index, pt, [a for a in items if a["type"] == fitz.PDF_ANNOT_TEXT])
        annot = None if note is not None else self._annot_hit(index, pt, items)
        link = self._link_hit(index, pt)
        if not v.click_mode and not v.draw_mode:
            if self._on_handle(index, pt):
                v.setCursor(Qt.SizeFDiagCursor)
            elif note is not None or (annot is not None and annot["movable"]):
                v.setCursor(Qt.SizeAllCursor)
            elif v.text_mode:
                v.setCursor(Qt.CrossCursor)
            elif link is not None:
                v.setCursor(Qt.ForbiddenCursor if link.kind == "blocked" else Qt.PointingHandCursor)
            else:
                over_text = any(w["rect"].contains(fitz.Point(*pt)) for w in self._words(index))
                v.setCursor(Qt.IBeamCursor if over_text and annot is None else Qt.ArrowCursor)
        if v.draw_mode:
            QToolTip.hideText()
            return
        if link is not None:
            QToolTip.showText(gpos, literal(links.describe(link)), v)
            return
        if note is None and annot is None:
            QToolTip.hideText()
            return
        if note is not None:
            head = f"【{note['title']}】" if note["title"] else ""
            QToolTip.showText(gpos, literal(f"{head}{note['text']}"), v)
        else:
            name = f"（{annot['field'].get('name', '')}）" if annot.get("field") else ""
            tip = annot["kind"] + name + (f": {annot['text']}" if annot["text"] else "") + ("（ドラッグで移動）" if annot["movable"] else "")
            QToolTip.showText(gpos, literal(tip), v)

    # ------------------------------------------------------------ リンク
    def _links(self, index: int) -> list[links.Link]:
        if index not in self._links_cache:
            try:
                self._links_cache[index] = links.page_links(self.model.doc, index)
            except Exception:
                self._links_cache[index] = []
        return self._links_cache[index]

    def _link_hit(self, index: int, pt: tuple[float, float]) -> links.Link | None:
        """クリックで開けるリンク。押印・付箋・書き込み・差し替え枠の最中と、付箋や動かせる書き込みの上では、そちらを優先する。"""
        if self.stamp_mode or self.note_mode or self.field_mode or self.ribbon.isVisible():
            return None
        link = links.link_at(self._links(index), pt)
        if link is None or self._note_hit(index, pt) is not None or self._on_handle(index, pt):
            return None
        annot = self._annot_hit(index, pt)
        return None if annot is not None and annot["movable"] else link

    def follow_link(self, link: links.Link):
        if link.kind == "page":
            self._jump(link.page, link.y)
        elif link.kind == "uri":
            self._open_uri(link.target)
        elif link.kind == "file":
            self._open_linked_pdf(link)
        else:
            self.statusBar().showMessage(f"このリンクは開けません: {link.reason}", 6000)

    def _jump(self, page: int, y: float | None):
        """文書内のリンクの行き先へ。今の場所を覚えておき、Alt+← で戻れるようにする。"""
        here = self._view_position()
        if here is not None:
            self._link_back = (self._link_back + [here])[-50:]
        h = self.model.doc[page].rect.height or 1
        self._scroll_to(page, 0.0 if y is None else y / h)
        self.statusBar().showMessage(f"{page + 1} ページへ移動しました。Alt+← で元の場所に戻れます", 5000)

    def link_back(self):
        if self._link_back:
            self._scroll_to(*self._link_back.pop())
        self._update_actions()

    def _view_position(self) -> tuple[int, float] | None:
        """画面の上端の場所 (ページ, ページの高さに対する割合)。"""
        y = self.scroll.verticalScrollBar().value() + PAGE_GAP
        for v in self.views:
            top = self._page_top(v.index)
            if y < top + v.height() + PAGE_GAP:
                return v.index, (y - top) / max(1, v.height())
        return None

    def _scroll_to(self, page: int, frac: float):
        """ページ page の、上から frac（割合）の位置を画面の上端に出す。"""
        if not (0 <= page < len(self.views)):
            return
        self.goto(page)
        if frac > 0:
            top = self._page_top(page) + min(1.0, frac) * self.views[page].height()
            self.scroll.verticalScrollBar().setValue(max(0, round(top) - PAGE_GAP))
            self._pin_current = self.scroll.verticalScrollBar().value()
            self._scroll_timer.start(30)
            self._render_visible()
        self._update_actions()

    def _open_uri(self, uri: str):
        """Web ページ・メール。PDF に書かれた文字と本当の行き先は違うことがあるので、行き先を見せて確かめてから開く。"""
        url = QUrl(uri)
        mail = uri.lower().startswith("mailto:")
        host = "" if mail else url.host(QUrl.FullyEncoded).lower()
        if not url.isValid() or not (mail or host):
            self.statusBar().showMessage("このリンクは開けません: 行き先の書き方が正しくありません", 6000)
            return
        if mail:
            ok = self._confirm_link("メールソフトを開きますか？", f"宛先: {links.clean_text(url.path())}")
        elif host in self._ok_hosts:
            ok = True
        else:
            ok = self._confirm_link("ブラウザーで次のページを開きますか？",
                                    f"接続先: {host}\n\n{links.clean_text(uri)}\n\n心当たりのない接続先なら、開かないでください。", host)
        if ok and not self._launch_url(url):
            QMessageBox.warning(self, APP_NAME, "リンクを開けませんでした。右クリックの「リンク先をコピー」で行き先をコピーできます。")

    def _confirm_link(self, title: str, detail: str, host: str = "") -> bool:
        """リンクを開く前の確認（テストではここを差し替える）。host があれば「次から確認しない」を選べる。"""
        text = title + "\n\n" + "\n".join("\n".join(textwrap.wrap(line, 60)) for line in detail.split("\n"))
        box = QMessageBox(QMessageBox.Question, APP_NAME, "", QMessageBox.Open | QMessageBox.Cancel, self)
        box.setTextFormat(Qt.PlainText)     # 行き先の文字を HTML として解釈させない
        box.setText(text)
        box.button(QMessageBox.Open).setText("開く")
        box.button(QMessageBox.Cancel).setText("やめる")
        box.setDefaultButton(QMessageBox.Cancel)
        if host:
            box.setCheckBox(QCheckBox(f"アプリを閉じるまで、{host} は確認しない", box))
        ok = self._exec_dialog(box) == QMessageBox.Open
        if ok and host and box.checkBox().isChecked():
            self._ok_hosts.add(host)
        return ok

    def _launch_url(self, url: QUrl) -> bool:
        """既定のブラウザー・メールソフトで開く（テストではここを差し替える）。"""
        return QDesktopServices.openUrl(url)

    def _open_linked_pdf(self, link: links.Link):
        path = links.resolve_file(link.target, self.model.path)
        if path is None:
            self.statusBar().showMessage("このリンクは開けません: PDF を保存してから開いてください（リンク先は、この PDF のある場所が基準です）", 6000)
            return
        if self.model.path and os.path.normcase(os.path.abspath(self.model.path)) == os.path.normcase(path):
            self._jump(min(link.page, self.model.page_count - 1), None)      # 自分自身へのリンク
            return
        if not self._confirm_link("リンク先の PDF を開きますか？（今の PDF は閉じます）", links.clean_text(path)):
            return
        if not os.path.isfile(path):
            QMessageBox.warning(self, APP_NAME, literal(f"リンク先の PDF が見つかりません。\n{links.clean_text(path)}"))
            return
        self.open_file(path)
        if self.model.path == path and link.page > 0:
            self._scroll_to(min(link.page, self.model.page_count - 1), 0.0)

    def _copy_link(self, link: links.Link):
        QApplication.clipboard().setText(link.target)
        self.statusBar().showMessage("リンク先をコピーしました", 4000)

    # ------------------------------------------------------------ テキスト選択・コピー
    def _words(self, index: int) -> list[dict]:
        if index not in self._words_cache:
            try:
                self._words_cache[index] = self.model.page_words(index)
            except Exception:
                self._words_cache[index] = []
        return self._words_cache[index]

    def _nearest_word(self, index: int, pt: tuple[float, float]) -> int | None:
        """表示座標 pt に最も近い単語の番号（読み順）。行のずれを横ずれより重く見る。"""
        words = self._words(index)
        if not words:
            return None
        px, py = pt
        best, best_d = None, None
        for i, w in enumerate(words):
            r = w["rect"]
            dy = 0.0 if r.y0 <= py <= r.y1 else min(abs(py - r.y0), abs(py - r.y1))
            dx = 0.0 if r.x0 <= px <= r.x1 else min(abs(px - r.x0), abs(px - r.x1))
            d = dy * 4 + dx
            if best_d is None or d < best_d:
                best, best_d = i, d
        return best

    def _text_click(self, index: int, frac: QPointF):
        """文字の道具でクリックした: 書いてある文字の上なら直す。それ以外の場所なら、そこに新しく書く。"""
        self._set_current(index)
        pt = self._page_point(index, frac)
        a = self.model.annot_at(index, pt, pad=ANNOT_HIT_PAD)
        if a is not None and a["type"] == fitz.PDF_ANNOT_FREE_TEXT:
            self._select_annot(index, a["xref"])
            self.edit_field(index, a) if a.get("field") else self.edit_annot_text(index, a)
        else:
            self.add_text_at(index, pt)

    def _on_click_released(self, index: int, frac: QPointF, double: bool):
        """ページの上で、動かさずにボタンを離した（= クリック）。ドラッグで何かをした直後は何もしない。"""
        if self.model.doc is None or not (0 <= index < self.model.page_count):
            return
        # リンクを先に見る（文字の上のクリックは、その単語の選択にもなって _drag_changed が立つため）
        link = None if double else self._link_hit(index, self._page_point(index, frac))
        if link is not None:
            self.clear_selection()
            self.follow_link(link)
            return
        if self._drag_changed:
            return
        if self.text_mode:
            self._text_click(index, frac)
        elif double:
            self._on_page_double_clicked(index, frac)

    def _click_slop_pt(self, index: int) -> float:
        """クリックとみなす動きの大きさを、ページ上の長さ (pt) に直したもの。"""
        return CLICK_SLOP_PX / max(self._view_scale(index), 1e-6)

    def _on_drag_started(self, index: int, frac: QPointF):
        self._drag_changed = False
        self.clear_selection()
        self._set_current(index)
        pt = self._page_point(index, frac)
        tool = self.write_tool
        if self.field_mode:
            # 差し替え枠: ドラッグした幅の枠を置く（クリックだけなら、中身に合わせた幅）
            self._select_annot(None)
            self._drag = {"kind": "field", "index": index, "pts": [pt]}
            return
        if tool in DRAW_TOOLS:
            # ペン・直線・矢印・四角・丸: ドラッグで描く
            self._select_annot(None)
            self._drag = {"kind": tool, "index": index, "pts": [pt]}
            return
        if self._on_handle(index, pt):
            # 選択中の注釈の右下のつまみ: 大きさ変更
            info = self._selected_info()
            self._drag = {"kind": "resize", "index": index, "annot": info, "start": pt}
            self.views[index].set_move_rect(self._frac_rect(index, info["rect"]))
            return
        a = self.model.annot_at(index, pt, pad=ANNOT_HIT_PAD)
        if a is not None:
            self._select_annot(index, a["xref"])
            if a["movable"]:
                # 注釈の上から始まるドラッグは移動
                self._drag = {"kind": "move", "index": index, "annot": a, "start": pt}
                self.views[index].set_move_rect(self._frac_rect(index, a["rect"]))
                return
        else:
            self._select_annot(None)
        if tool == "text":
            return      # 文字の道具: 余白や本文の上のドラッグでは何もしない（動かさずに離したら、そこに文字を書く）
        # それ以外（余白・本文・マーカーの上）は文字の選択
        self.sel_page = index
        self.sel_anchor = pt

    def _frac_rect(self, index: int, rect) -> tuple[float, float, float, float]:
        pr = self.model.doc[index].rect
        return rect.x0 / pr.width, rect.y0 / pr.height, rect.x1 / pr.width, rect.y1 / pr.height

    def _resized_rect(self, d: dict, pt: tuple[float, float]) -> fitz.Rect:
        r = fitz.Rect(d["annot"]["rect"])
        dx, dy = pt[0] - d["start"][0], pt[1] - d["start"][1]
        return fitz.Rect(r.x0, r.y0, max(r.x0 + 6, r.x1 + dx), max(r.y0 + 6, r.y1 + dy))

    def _preview_for(self, d: dict) -> dict:
        index = d["index"]
        pr = self.model.doc[index].rect
        rb = self.ribbon
        kind = d["kind"]
        pts = d["pts"] if kind == "pen" else [d["pts"][0], d["pts"][-1]]
        if kind == "field":         # 置こうとしている枠の範囲（緑の四角）
            return {"kind": "rect", "pts": [(x / pr.width, y / pr.height) for x, y in pts], "color": QColor(0, 140, 110),
                    "width": 1.5, "opacity": 1.0, "fill": False}
        return {"kind": kind, "pts": [(x / pr.width, y / pr.height) for x, y in pts],
                "color": QColor.fromRgbF(*rb.color()), "width": rb.width() * self._view_scale(index),
                "opacity": rb.opacity(), "fill": kind in ("rect", "ellipse") and rb.fill_enabled()}

    def _abort_drag(self):
        d, self._drag = self._drag, None
        if d and d["index"] < len(self.views):
            self.views[d["index"]].set_move_rect(None)
            self.views[d["index"]].set_preview(None)

    def _on_drag_moved(self, index: int, frac: QPointF):
        d = self._drag
        if d is not None:
            if index != d["index"]:
                return
            pt = self._page_point(index, frac)
            v = self.views[index]
            if d["kind"] == "move":
                start = d["start"]
                r = fitz.Rect(d["annot"]["rect"]) + (pt[0] - start[0], pt[1] - start[1], pt[0] - start[0], pt[1] - start[1])
                v.set_move_rect(self._frac_rect(index, r))
            elif d["kind"] == "resize":
                v.set_move_rect(self._frac_rect(index, self._resized_rect(d, pt)))
            else:
                last = d["pts"][-1]
                if d["kind"] != "pen" or abs(pt[0] - last[0]) + abs(pt[1] - last[1]) >= 0.8:
                    d["pts"].append(pt)
                v.set_preview(self._preview_for(d))
            return
        if self.sel_page is None or index != self.sel_page or self.sel_anchor is None:
            return
        self._update_selection(self._page_point(index, frac))

    def _on_drag_finished(self, index: int, frac: QPointF):
        d = self._drag
        if d is not None:
            self._abort_drag()
            i = d["index"]
            if index != i:
                return
            pt = self._page_point(index, frac)
            try:
                if d["kind"] == "move":
                    a, start = d["annot"], d["start"]
                    dx, dy = pt[0] - start[0], pt[1] - start[1]
                    slop = self._click_slop_pt(i)
                    if abs(dx) <= slop and abs(dy) <= slop:
                        return                      # クリックだけ（選択のみ）
                    xref = self.model.move_annot(i, a["xref"], dx, dy)
                    self.sel_annot = (i, xref)
                    msg = f"{a['kind']}を移動しました。Ctrl+Z で戻せます"
                elif d["kind"] == "resize":
                    a = d["annot"]
                    new = self._resized_rect(d, pt)
                    slop = self._click_slop_pt(i)
                    if abs(new.x1 - a["rect"].x1) <= slop and abs(new.y1 - a["rect"].y1) <= slop:
                        return
                    xref = self.model.resize_annot(i, a["xref"], new)
                    self.sel_annot = (i, xref)
                    msg = f"{a['kind']}の大きさを変えました。Ctrl+Z で戻せます"
                elif d["kind"] == "field":
                    msg = self._finish_field(d, pt)
                    if msg is None:
                        return
                else:
                    msg = self._finish_drawing(d, pt)
                    if msg is None:
                        return
            except Exception as e:
                self._error(e)
                return
            self._drag_changed = True
            self._refresh_page(i)
            self.statusBar().showMessage(msg, 4000)
            return
        if self.sel_page is None or index != self.sel_page:
            return
        self._update_selection(self._page_point(index, frac))
        if self.selected_text:
            self._drag_changed = True
            n = len(self.selected_text)
            self.statusBar().showMessage(f"{n} 文字を選択中。Ctrl+C でコピー、右クリックでも可", 4000)

    def _finish_drawing(self, d: dict, pt: tuple[float, float]) -> str | None:
        """ドラッグで描いた線・図形を注釈として書き込む。短すぎて何も書かなかったら None。"""
        rb = self.ribbon
        i, kind, pts = d["index"], d["kind"], d["pts"]
        color, width, opacity = rb.color(), rb.width(), rb.opacity()
        a, b = pts[0], pt
        if kind == "pen":
            if pts[-1] != pt:
                pts.append(pt)
            if len(pts) < 2 or max(abs(p[0] - a[0]) + abs(p[1] - a[1]) for p in pts) < 1.5:
                return None
            self.model.add_ink(i, [pts], color, width, opacity)
            return "線を書きました。続けて書けます。Ctrl+Z で取り消し"
        if abs(b[0] - a[0]) + abs(b[1] - a[1]) < 4:
            return None
        if kind in ("line", "arrow"):
            self.model.add_line(i, a, b, color, width, opacity, arrow=kind == "arrow")
            return ("矢印" if kind == "arrow" else "直線") + "を引きました。Ctrl+Z で取り消し"
        if abs(b[0] - a[0]) < 3 or abs(b[1] - a[1]) < 3:
            return None
        self.model.add_shape(i, kind, (a[0], a[1], b[0], b[1]), color, width, opacity, fill=color if rb.fill_enabled() else None)
        return ("四角" if kind == "rect" else "丸") + "を書きました。Ctrl+Z で取り消し"

    def _on_page_double_clicked(self, index: int, frac: QPointF):
        """書いた文字・付箋をダブルクリックしたら内容を直す。"""
        if self.model.doc is None or not (0 <= index < self.model.page_count) or self.write_tool != "select":
            return
        if self._drag is not None:
            self._abort_drag()
        pt = self._page_point(index, frac)
        note = self._note_hit(index, pt)
        if note is not None:
            self.edit_note(index, note)
            return
        a = self._annot_hit(index, pt)
        if a is not None and a["type"] == fitz.PDF_ANNOT_FREE_TEXT:
            self._select_annot(index, a["xref"])
            self.edit_field(index, a) if a.get("field") else self.edit_annot_text(index, a)

    def _update_selection(self, pt: tuple[float, float]):
        index = self.sel_page
        a = self._nearest_word(index, self.sel_anchor)
        b = self._nearest_word(index, pt)
        if a is None or b is None:
            return
        lo, hi = (a, b) if a <= b else (b, a)
        words = self._words(index)
        # 開始点・終了点が同じ単語で、その単語の上にもいない場合（余白クリック）は選択なし
        if lo == hi and not words[lo]["rect"].contains(fitz.Point(*pt)) and not words[lo]["rect"].contains(fitz.Point(*self.sel_anchor)):
            self.views[index].set_selection([])
            self.sel_range = None; self.selected_text = ""
            self._set_selection_actions(False)
            return
        self.sel_range = (lo, hi)
        pr = self.model.doc[index].rect
        rects = [(r.x0 / pr.width, r.y0 / pr.height, r.x1 / pr.width, r.y1 / pr.height) for r in merge_rects(words[lo:hi + 1])]
        self.views[index].set_selection(rects)
        self.selected_text = self._join_words(words[lo:hi + 1])
        self._set_selection_actions(bool(self.selected_text))

    def _set_selection_actions(self, on: bool):
        for a in (self.a_copy, self.a_highlight, self.a_underline, self.a_strikeout):
            a.setEnabled(on)
        self.ribbon.set_markup_enabled(on)

    @staticmethod
    def _join_words(words: list[dict]) -> str:
        """選んだ文字を文章に戻す。行が変われば改行。同じ行では、元の PDF に空白があった所だけ空白を入れる。"""
        out = []
        prev = None
        for w in words:
            if prev is not None:
                out.append("\n" if (w["block"], w["line"]) != (prev["block"], prev["line"]) else "" if w["glue"] else " ")
            out.append(w["text"])
            prev = w
        return "".join(out)

    def clear_selection(self):
        if self.sel_page is not None and 0 <= self.sel_page < len(self.views):
            self.views[self.sel_page].set_selection([])
        self.sel_page = None; self.sel_anchor = None; self.sel_range = None
        self.selected_text = ""
        if hasattr(self, "a_strikeout"):
            self._set_selection_actions(False)

    def copy_selection(self):
        if not self.selected_text:
            return
        QApplication.clipboard().setText(self.selected_text)
        self.statusBar().showMessage(f"{len(self.selected_text)} 文字をコピーしました", 4000)

    # ------------------------------------------------------------ 付箋
    def _ask_text(self, title: str, label: str, default: str = "") -> str | None:
        """複数行テキストの入力（テストではここを差し替える）。"""
        text, ok = QInputDialog.getMultiLineText(self, title, label, default)
        return text if ok else None

    def _ask_line(self, title: str, label: str, default: str = "") -> str | None:
        text, ok = QInputDialog.getText(self, title, label, text=default)
        return text if ok else None

    def add_note_at(self, index: int, pt: tuple[float, float]):
        text = self._ask_text("付箋を追加", f"ページ {index + 1} に貼るメモ:")
        if text is None or not text.strip():
            return
        try:
            self.model.add_note(index, pt, text.strip(), title=os.environ.get("USERNAME") or os.environ.get("USER") or "付箋")
        except Exception as e:
            self._error(e)
            return
        self._refresh_page(index)
        self.statusBar().showMessage(f"付箋を追加しました（ページ {index + 1}）。右クリックで編集・削除、Ctrl+Z で取り消し", 5000)

    def edit_note(self, index: int, note: dict):
        text = self._ask_text("付箋を編集", "メモ:", note["text"])
        if text is None:
            return
        try:
            self.model.update_note(index, note["xref"], text.strip())
        except Exception as e:
            self._error(e)
            return
        self._refresh_page(index)

    def remove_note(self, index: int, xref: int):
        try:
            self.model.remove_note(index, xref)
        except Exception as e:
            self._error(e)
            return
        self._refresh_page(index)
        self.statusBar().showMessage(f"付箋を削除しました（ページ {index + 1}）。Ctrl+Z で戻せます", 5000)

    # ------------------------------------------------------------ 書き込み（マーカー・文字・既存注釈の編集）
    def _ask_color(self, initial: QColor, title: str) -> QColor | None:
        """色の選択（テストではここを差し替える）。キャンセルなら None。"""
        c = QColorDialog.getColor(initial, self, title)
        return c if c.isValid() else None

    def apply_markup(self, kind: str):
        """選択中の文字に蛍光ペン / 下線 / 取り消し線を付ける。"""
        if self.sel_page is None or self.sel_range is None or not self.selected_text:
            self.statusBar().showMessage("先にページ上をドラッグして文字を選択してください。", 4000)
            return
        index = self.sel_page
        lo, hi = self.sel_range
        rects = merge_rects(self._words(index)[lo:hi + 1])
        label = {"highlight": "蛍光ペン", "underline": "下線", "strikeout": "取り消し線"}[kind]
        try:
            self.model.add_markup(index, kind, rects)
        except Exception as e:
            self._error(e)
            return
        self.clear_selection()
        self._refresh_page(index)
        self.statusBar().showMessage(f"{label}を付けました（ページ {index + 1}）。右クリックで色変更・削除、Ctrl+Z で取り消し", 5000)

    def _warn_missing(self, text: str):
        """この PC のフォントに無い字があれば知らせる（〓 で描かれる）。"""
        lost = fonts.missing_chars(text, fallback=True)
        if lost:
            QMessageBox.information(self, APP_NAME, f"「{lost}」は、この PC のフォントに無いため「〓」で表示・印刷されます。")

    def add_text_at(self, index: int, pt: tuple[float, float]):
        """リボンで選んだフォント・大きさ・色で、pt を左上として文字を書き込む。"""
        text = self._ask_text("文字を書き込む", f"ページ {index + 1} に書き込む文字:")
        if text is None or not text.strip():
            return
        rb = self.ribbon
        try:
            xref = self.model.add_text_box(index, pt, text.strip("\n"), font=rb.font_key(), fontsize=rb.fontsize(),
                                           color=rb.color(), fill=rb.text_bg(), border=rb.text_border(),
                                           border_style=rb.text_border_style(), border_width=rb.text_border_width(),
                                           title=os.environ.get("USERNAME") or os.environ.get("USER") or "")
        except Exception as e:
            self._error(e)
            return
        self.sel_annot = (index, xref)
        self._refresh_page(index)
        self._warn_missing(text)
        self.statusBar().showMessage(f"文字を書き込みました（ページ {index + 1}）。クリックで直す、ドラッグで移動、Ctrl+Z で取り消し", 5000)

    # ------------------------------------------------------------ 差し替え枠
    def _toggle_field_mode(self, on: bool):
        self._set_field_mode(on)

    def _set_field_mode(self, on: bool):
        if on and self.model.doc is None:
            self.statusBar().showMessage("先に PDF を開いてください。", 3000)
            on = False
        if on == self.field_mode and self.a_field.isChecked() == on:
            return
        if on:
            self._set_stamp_mode(False)
            self._set_note_mode(False)
            if self.a_write.isChecked():
                self._toggle_write(False)
        self.field_mode = on
        self.a_field.setChecked(on)
        self._apply_tool()
        if on:
            rule = self.current_rule()
            self.statusBar().showMessage(f"差し替え枠（{rule.name}）: ページ上をドラッグして枠を置きます。クリックだけでも置けます（Esc で終了）")
        else:
            self.statusBar().clearMessage()

    def current_rule(self) -> fields.Rule:
        """「枠のルール」で選んでいるルール。"""
        if not self.rules.rules:
            self.rules.set_rules([])        # 念のため: ルールが 1 つも無ければ最初のルールに戻す
            self._fill_rule_combo()
        return self.rules.get(self.cb_rule.currentData()) or self.rules.rules[0]

    def _field_text(self, rule: fields.Rule) -> str:
        """枠に今入れておく文字。決まっていないときは〔名前〕という目印。"""
        return fields.resolve(rule) or fields.placeholder(rule.name)

    def _finish_field(self, d: dict, pt: tuple[float, float]) -> str | None:
        """ドラッグ（またはクリック）した場所に差し替え枠を置く。見た目は「書き込み」タブの文字の設定を使う。"""
        i = d["index"]
        a, b = d["pts"][0], pt
        x, y = min(a[0], b[0]), min(a[1], b[1])
        width = abs(b[0] - a[0])
        rule = self.current_rule()
        rb = self.ribbon
        xref = self.model.add_text_box(i, (x, y) if width >= 24 else a, self._field_text(rule), font=rb.font_key(), fontsize=rb.fontsize(),
                                       color=rb.color(), fill=rb.text_bg(), border=rb.text_border(),
                                       border_style=rb.text_border_style(), border_width=rb.text_border_width(),
                                       wrap_width=width if width >= 24 else None, field=fields.field_spec(rule))
        self.sel_annot = (i, xref)
        self._set_field_mode(False)         # 1 つ置いたら終わる（続けて置くときは、もう一度「枠を置く」）
        return f"差し替え枠（{rule.name}）を置きました。ドラッグで移動、右下の四角で幅を変えられます。「差し替え印刷」で中身を入れて印刷します"

    def edit_field(self, index: int, annot: dict):
        """枠のルールを選び直す。"""
        names: list[str] = []
        for r in self.rules.rules:              # 同じ名前のルールがあっても選び分けられるように、番号を付ける
            label, k = r.name, 2
            while label in names:
                label, k = f"{r.name} ({k})", k + 1
            names.append(label)
        cur = next((i for i, r in enumerate(self.rules.rules) if r.id == str(annot["field"].get("id"))), 0)
        choice = self._ask_choice("差し替え枠", "この枠に入れるもの（ルール）:", names, cur)
        if choice is None:
            return
        rule = self.rules.rules[names.index(choice)]
        try:
            xref = self.model.set_field_rule(index, annot["xref"], fields.field_spec(rule), self._field_text(rule))
        except Exception as e:
            self._error(e)
            return
        self.sel_annot = (index, xref)
        self._refresh_page(index)

    def _ask_choice(self, title: str, label: str, items: list[str], current: int = 0) -> str | None:
        """一覧から 1 つ選ぶ（テストではここを差し替える）。"""
        text, ok = QInputDialog.getItem(self, title, label, items, current, False)
        return text if ok else None

    def _refresh_fields(self, redraw: bool = True) -> int:
        """日付の枠を今日の日付に、決まった文字の枠を今のルールの内容に合わせる。変えた枠の数を返す。
        利用者の操作ではないので、元に戻す対象にも「変更あり」にもしない。"""
        if self.model.doc is None:
            return 0
        texts: dict[str, str] = {}
        try:
            for f in self.model.fields():
                rule = self.rules.for_spec(f["field"])
                if rule.kind == "date" or (rule.kind == "fixed" and rule.value):
                    texts[rule.id] = fields.resolve(rule)
            n = self.model.set_field_texts(texts, undo=False, mark_modified=False) if texts else 0
        except Exception:
            return 0                        # 更新できなくても、開くこと自体は続ける
        if n and redraw:
            self._select_annot(None)
            self.refresh_thumbs(select=[self.current] if self.current >= 0 else None, keep_view=True)
        return n

    def edit_rules(self):
        """ルールの管理。閉じたあと、枠のルールの一覧と、開いている文書の枠の中身を合わせ直す。"""
        if self.rules.reload_if_changed():
            self._fill_rule_combo()
        dlg = RulesDialog(self.rules, self, select_id=self.cb_rule.currentData())
        if self._exec_dialog(dlg) != QDialog.Accepted:
            return
        self._fill_rule_combo()
        self._refresh_fields()

    def fill_print(self):
        """差し替え印刷: 枠に入れる内容を確かめて印刷する（または別名で保存する）。開いている文書は書き換えない。"""
        if self.model.doc is None:
            return
        found = self.model.fields()
        if not found:
            QMessageBox.information(self, "差し替え印刷", "この PDF には差し替え枠がありません。\n"
                                    "「差し替え」タブの「枠を置く」で、日付や宛先などの枠を置いてから使います。")
            return
        if self.rules.reload_if_changed():
            self._fill_rule_combo()
        rows: list[tuple[fields.Rule, str]] = []
        seen: set[str] = set()
        for f in found:
            rule = self.rules.for_spec(f["field"])
            if rule.id in seen:
                continue
            seen.add(rule.id)
            value = fields.resolve(rule)
            if rule.kind == "fixed" and not value and not fields.is_placeholder(f["text"], rule.name):
                value = f["text"]           # この PC にまだ内容が無いときは、枠に見えている文字（別の PC で入れたもの）を使う
            rows.append((rule, value))
        dlg = FillDialog(rows, self)
        action = self._exec_fill_dialog(dlg)
        if action not in ("print", "save"):
            return
        values = dlg.values()
        lost = fonts.missing_chars("".join(values.values()), fallback=True)
        if lost and QMessageBox.question(
                self, "差し替え印刷", f"「{lost}」は、この PC のフォントに無いため「〓」になります。このまま続けますか？",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        if self.rules.remember_values(values):      # 送付元・住所など、決まった文字はここで直した内容を次回も使う
            try:
                self.rules.save()
            except OSError:
                pass
        try:
            filled = self.model.snapshot()
            filled.set_field_texts(values, undo=False, mark_modified=False)
            filled.drop_empty_fields()
        except Exception as e:
            self._error(e)
            return
        try:
            if action == "print":
                self.print_dialog(filled)
            else:
                base = os.path.splitext(os.path.basename(self.model.path))[0] if self.model.path else "無題"
                path = self._ask_save_path("内容を入れた PDF を保存", f"{base}_{datetime.date.today():%Y%m%d}.pdf")
                if path:
                    if self.model.path and same_path(path, self.model.path):
                        raise ValueError("開いている PDF（雛形）と同じ名前には保存できません。別の名前にしてください。")
                    filled.release_fields()         # 控えなので、後日開いても日付などが変わらないようにする
                    self._write_signed(path, lambda signer: filled.save(path, signer=signer),
                                       {"reason": "差し替え印刷の控え", "mark_stamp": False}, detail="差し替え印刷の控え")
                    self.statusBar().showMessage(f"内容を入れた PDF を保存しました: {path}", 6000)
        except Exception as e:
            self._error(e)
        finally:
            filled.close()
        self._refresh_fields()                      # 直した「決まった文字」を、画面の枠にも反映する

    def _exec_fill_dialog(self, dlg: FillDialog) -> str | None:
        """差し替え印刷の画面を出して、押されたボタン（"print" / "save" / None）を返す（テストではここを差し替える）。"""
        return dlg.action if dlg.exec() == QDialog.Accepted else None

    def edit_annot_text(self, index: int, annot: dict):
        text = self._ask_text("文字を編集", "文字:", annot["text"])
        if text is None:
            return
        try:
            if not text.strip():
                self.model.remove_annot(index, annot["xref"])       # 空にしたら消す
                xref = None
            else:
                xref = self.model.set_annot_text(index, annot["xref"], text.strip("\n"))
        except Exception as e:
            self._error(e)
            return
        self.sel_annot = (index, xref) if xref is not None else None
        self._refresh_page(index)
        self._warn_missing(text)

    def resize_annot_text(self, index: int, annot: dict):
        cur = annot.get("fontsize") or 12.0
        val = self._ask_line("文字サイズ", "文字サイズ（pt）:", f"{cur:g}")
        if val is None:
            return
        try:
            size = float(val)
            if not (4 <= size <= 200):
                raise ValueError("文字サイズは 4〜200 の範囲で指定してください。")
            xref = self.model.set_annot_fontsize(index, annot["xref"], size)
        except Exception as e:
            self._error(e)
            return
        self.sel_annot = (index, xref)
        self._refresh_page(index)

    def recolor_annot(self, index: int, xref: int):
        cur = self.model.annot_info(index, xref)
        if cur is None:
            return
        init = QColor.fromRgbF(*cur["stroke"]) if cur["stroke"] else QColor(255, 0, 0)
        c = self._ask_color(init, f"{cur['kind']}の色")
        if c is None:
            return
        try:
            new = self.model.set_annot_color(index, xref, (c.redF(), c.greenF(), c.blueF()))
        except Exception as e:
            self._error(e)
            return
        if self.sel_annot == (index, xref):
            self.sel_annot = (index, new)
        self._refresh_page(index)

    def remove_annot(self, index: int, xref: int, kind: str = "注釈"):
        try:
            self.model.remove_annot(index, xref)
        except Exception as e:
            self._error(e)
            return
        if self.sel_annot == (index, xref):
            self.sel_annot = None
        self._refresh_page(index)
        self.statusBar().showMessage(f"{kind}を削除しました（ページ {index + 1}）。Ctrl+Z で戻せます", 5000)

    # ------------------------------------------------------------ 目次・しおり
    def refresh_toc(self):
        self.toc_tree.clear()
        if self.model.doc is None:
            return
        stack: list[tuple[int, QTreeWidgetItem]] = []
        for pos, (lvl, title, page) in enumerate(self.model.get_toc()):
            it = QTreeWidgetItem([title or "(無題)", str(page) if page > 0 else ""])
            it.setData(0, Qt.UserRole, pos)
            it.setData(0, Qt.UserRole + 1, page - 1)
            it.setToolTip(0, f"{title}  → ページ {page}")
            while stack and stack[-1][0] >= lvl:
                stack.pop()
            if stack:
                stack[-1][1].addChild(it)
            else:
                self.toc_tree.addTopLevelItem(it)
            stack.append((lvl, it))
        self.toc_tree.expandAll()
        self._update_actions()

    def _on_toc_clicked(self, item: QTreeWidgetItem, _col: int):
        page = item.data(0, Qt.UserRole + 1)
        if page is not None and 0 <= page < self.model.page_count:
            self.goto(page)
        else:
            self.statusBar().showMessage("この項目の行き先は、この PDF の中のページではありません（ページが削除されたか、外部へのリンクです）", 6000)
        self._update_actions()

    def add_bookmark(self, index: int | None = None):
        if self.model.doc is None:
            return
        if not isinstance(index, int) or isinstance(index, bool):
            index = self.current
        if not (0 <= index < self.model.page_count):
            return
        title = self._ask_line("しおりを追加", f"ページ {index + 1} のしおり名:", f"ページ {index + 1}")
        if title is None or not title.strip():
            return
        try:
            self.model.add_bookmark(index, title.strip())
        except Exception as e:
            self._error(e)
            return
        self.refresh_toc()
        self.toc_dock.show()
        self._update_actions()
        self.statusBar().showMessage(f"しおり「{title.strip()}」を追加しました（PDF の目次に保存されます）", 5000)

    def _selected_toc_pos(self) -> int | None:
        it = self.toc_tree.currentItem()
        return None if it is None else it.data(0, Qt.UserRole)

    def rename_bookmark(self):
        pos = self._selected_toc_pos()
        if pos is None:
            return
        toc = self.model.get_toc()
        title = self._ask_line("名前の変更", "項目名:", toc[pos][1])
        if title is None or not title.strip():
            return
        try:
            self.model.rename_toc_entry(pos, title.strip())
        except Exception as e:
            self._error(e)
            return
        self.refresh_toc()
        self._update_actions()

    def remove_bookmark(self):
        pos = self._selected_toc_pos()
        if pos is None:
            return
        try:
            self.model.remove_toc_entry(pos)
        except Exception as e:
            self._error(e)
            return
        self.refresh_toc()
        self._update_actions()
        self.statusBar().showMessage("目次項目を削除しました。Ctrl+Z で戻せます", 5000)

    # ------------------------------------------------------------ 表示モード
    def set_display_mode(self, mode: str):
        if mode not in DISPLAY_MODES:
            return
        self.display_mode = mode
        a = self.mode_actions.get(mode)
        if a is not None and not a.isChecked():
            a.setChecked(True)
        bg = DISPLAY_MODES[mode][1]
        for v in self.views:
            v.set_background(bg)
            v.rendered_key = None
        self._render_visible()
        self._update_actions()

    def _set_auto_toc(self, on: bool):
        self.auto_toc_panel = bool(on)

    def _popup_menu(self, menu: QMenu, gpos: QPoint):
        """メニューを表示して選択を待つ（テストではここを差し替える）。"""
        menu.exec(gpos)

    def remove_stamp(self, index: int, xref: int):
        try:
            self.model.remove_stamp(index, xref)
        except Exception as e:
            self._error(e)
            return
        rec = self._stamp_records.get(xref)
        self._log("unstamp", stamp=rec["name"] if rec else "（この PDF を開く前に押された印影）", file=self.model.path or "", page=index + 1)
        self._refresh_page(index)
        self.statusBar().showMessage(f"押印を取り消しました（ページ {index + 1}）。Ctrl+Z で戻せます", 5000)

    # ------------------------------------------------------------ 表示
    def refresh_thumbs(self, select: list[int] | None = None, keep_view: bool = False):
        vbar, hbar = self.scroll.verticalScrollBar().value(), self.scroll.horizontalScrollBar().value()
        tbar = self.thumbs.verticalScrollBar().value()
        self.thumbs.blockSignals(True)
        self.thumbs.clear()
        if self.model.doc is not None:
            for i in range(self.model.page_count):
                pix = self.model.render(i, max_width=THUMB_W)
                it = QListWidgetItem(QIcon(QPixmap.fromImage(pix_to_qimage(pix))), str(i + 1))
                it.setData(Qt.UserRole, i)
                it.setTextAlignment(Qt.AlignHCenter)
                it.setFlags(it.flags() & ~Qt.ItemIsDropEnabled)
                self.thumbs.addItem(it)
        select = [i for i in (select or []) if 0 <= i < self.thumbs.count()]
        if select:
            for i in select:
                self.thumbs.item(i).setSelected(True)
            self.thumbs.setCurrentRow(select[0], QItemSelectionModel.Current)
            self.current = select[0]
        else:
            self.current = -1
        self.thumbs.blockSignals(False)
        self._words_cache.clear()
        self._annots_cache.clear()
        self._links_cache.clear()
        if not keep_view:
            self._link_back.clear()         # ページの並びや数が変わると、覚えた場所がずれるため
        self.sel_page = None; self.sel_range = None; self.selected_text = ""
        self._set_selection_actions(False)
        self._rebuild_views()
        self.refresh_toc()
        self._update_actions()
        if keep_view:
            self.scroll.verticalScrollBar().setValue(vbar)
            self.scroll.horizontalScrollBar().setValue(hbar)
            self.thumbs.verticalScrollBar().setValue(tbar)
        elif self.current >= 0:
            self._scroll_to_page(self.current)
        self._render_visible()
        self._drag = None
        self._update_annot_box()
        self.a_del_annot.setEnabled(self.sel_annot is not None)
        if getattr(self, "stamp_mode", False):
            self._refresh_ghost()

    def _rebuild_views(self):
        """ページ数ぶんの PageView を作り直す（描画はしない）。"""
        for v in self.views:
            self.pages_layout.removeWidget(v)
            v.deleteLater()
        self.views = []
        n = self.model.page_count if self.model.doc is not None else 0
        self.empty_label.setVisible(n == 0)
        for i in range(n):
            v = PageView(i)
            v.set_background(DISPLAY_MODES[self.display_mode][1])
            v.set_note_mode(self.note_mode)
            v.set_text_mode(self.write_tool == "text")
            v.set_draw_mode(self.write_tool in DRAW_TOOLS or self.field_mode)
            v.click_released.connect(self._on_click_released)
            v.clicked.connect(self._on_page_clicked)
            v.context_requested.connect(self._on_page_context)
            v.hovered.connect(self._on_page_hovered)
            v.drag_started.connect(self._on_drag_started)
            v.drag_moved.connect(self._on_drag_moved)
            v.drag_finished.connect(self._on_drag_finished)
            self.pages_layout.addWidget(v)
            self.views.append(v)
        self._layout_pages()

    def _view_scale(self, index: int) -> float:
        """ページ index の 1pt あたりの論理ピクセル数。"""
        if self.model.doc is None:
            return 1.0
        if self.fit_width:
            # スクロールバーが出ていなくても、その幅を空けておく。空けないと、出る → ページが縮む → 消える → 広がる、を繰り返すことがある
            bar = self.scroll.verticalScrollBar()
            avail = max(100, self.scroll.viewport().width() - (0 if bar.isVisible() else bar.sizeHint().width()) - 2 * PAGE_GAP)
            return avail / (self.model.doc[index].rect.width or 1)
        return self.zoom

    def _layout_pages(self):
        """各ページの表示サイズを決めてプレースホルダにする（描画は _render_visible で遅延）。"""
        for v in self.views:
            r = self.model.doc[v.index].rect
            k = self._view_scale(v.index)
            v.setFixedSize(max(1, int(r.width * k)), max(1, int(r.height * k)))
            v.rendered_key = None
            v.setPixmap(QPixmap())
        self._resize_pages_widget()
        self._render_visible()

    def _resize_pages_widget(self):
        """ページ全体を収める大きさ（最低でもビューポートの大きさ）にする。resize は同期なのでスクロール範囲がすぐ更新される。"""
        vp = self.scroll.viewport()
        if self.views:
            cw = max(v.width() for v in self.views) + 2 * PAGE_GAP
            ch = sum(v.height() for v in self.views) + (len(self.views) + 1) * PAGE_GAP
        else:
            cw, ch = 0, 0
        self.pages_widget.resize(max(cw, vp.width()), max(ch, vp.height()))

    def _page_top(self, index: int) -> int:
        """ページ index の上端の y（pages_widget 座標）。"""
        y = PAGE_GAP
        for v in self.views[:index]:
            y += v.height() + PAGE_GAP
        return y

    def _render_visible(self):
        """表示範囲（前後 1 画面ぶんの余裕込み）のページだけ描画し、離れたページの画像は捨てる。"""
        if not self.views:
            return
        vbar = self.scroll.verticalScrollBar()
        y0, vh = vbar.value(), max(1, self.scroll.viewport().height())
        lo, hi = y0 - vh, y0 + 2 * vh
        dpr = self.devicePixelRatioF()
        y = PAGE_GAP
        for v in self.views:
            top, bottom = y, y + v.height()
            y = bottom + PAGE_GAP
            if bottom < lo or top > hi:
                if v.rendered_key is not None:
                    v.rendered_key = None
                    v.setPixmap(QPixmap())
                continue
            k = self._view_scale(v.index)
            key = (round(k, 4), dpr)
            if v.rendered_key == key:
                continue
            area = max(1.0, float(v.width()) * v.height())
            density = min(dpr, (MAX_VIEW_PIXELS / area) ** 0.5)
            pix = self.model.render(v.index, scale=k * density)
            qp = QPixmap.fromImage(apply_display_mode(pix, self.display_mode))
            qp.setDevicePixelRatio(density)
            v.pix_ratio = density if density < dpr else None
            v.setPixmap(qp)
            v.rendered_key = key
            v.set_field_rects([self._frac_rect(v.index, a["rect"]) for a in self.model.annots_on_page(v.index) if a.get("field")])

    def _on_scrolled(self):
        self._render_visible()
        if not self.views:
            return
        pin, self._pin_current = self._pin_current, None
        if pin is not None and self.scroll.verticalScrollBar().value() == pin:
            # 直前の goto のスクロールでは現在ページを変えない（末尾の短いページは上端まで来られないため）。
            # その位置から動いていれば、移動のすぐあとに利用者がスクロールしたので、下の計算で現在ページを決める
            return
        # 一番大きく見えているページを現在ページにする
        vbar = self.scroll.verticalScrollBar()
        y0, vh = vbar.value(), max(1, self.scroll.viewport().height())
        best, best_vis = self.current, -1
        y = PAGE_GAP
        for v in self.views:
            top, bottom = y, y + v.height()
            y = bottom + PAGE_GAP
            vis = min(bottom, y0 + vh) - max(top, y0)
            if vis > best_vis:
                best, best_vis = v.index, vis
        if best != self.current:
            self._set_current(best)

    def _set_current(self, index: int):
        """スクロールやクリックで現在ページが変わったとき、サムネイルの選択を追従させる（スクロールはしない）。"""
        if index == self.current:
            return
        self.current = index
        self.thumbs.blockSignals(True)
        if len(self.thumbs.selectedItems()) > 1:        # 何ページも選んであるときは、確かめるためにスクロールしても選択を残す
            self.thumbs.setCurrentRow(index, QItemSelectionModel.NoUpdate)
        else:
            self.thumbs.clearSelection()
            self.thumbs.setCurrentRow(index, QItemSelectionModel.ClearAndSelect)    # 指定しないと、Ctrl を押している間は選択が変わる
        self.thumbs.blockSignals(False)
        self.thumbs.scrollToItem(self.thumbs.item(index))
        self._update_actions()

    def _scroll_to_page(self, index: int):
        if not (0 <= index < len(self.views)):
            return
        self.scroll.verticalScrollBar().setValue(max(0, self._page_top(index) - PAGE_GAP))
        self._pin_current = self.scroll.verticalScrollBar().value()
        self._scroll_timer.start(30)   # 値が変わらなかった場合もピンを消費させる
        self._render_visible()

    def _on_current_changed(self, row: int):
        """サムネイルのクリック・PgUp/PgDn などで現在ページが選ばれた → そのページへスクロール。"""
        if row < 0:
            return
        self.current = row
        if self.sel_annot is not None and self.sel_annot[0] != row:
            self._select_annot(None)        # 別のページへ移ったら、前のページの書き込みは選んでいないことにする
        self._scroll_to_page(row)
        self._update_actions()

    def goto(self, index: int):
        if self.model.doc is None:
            return
        index = max(0, min(index, self.model.page_count - 1))
        self.thumbs.clearSelection()
        if self.thumbs.currentRow() == index:
            self._on_current_changed(index)   # currentRowChanged が出ないので直接
            self.thumbs.item(index).setSelected(True)
        else:
            self.thumbs.setCurrentRow(index, QItemSelectionModel.ClearAndSelect)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.fit_width:
            self._resize_timer.start(80)
        else:
            self._resize_pages_widget()

    def _relayout_keep_page(self):
        """ページの大きさが変わっても（幅合わせの再計算・ズーム変更）、今見ているページと
        そのページ内の相対位置を保ったまま並べ直す。"""
        vbar = self.scroll.verticalScrollBar()
        idx = self.current if 0 <= self.current < len(self.views) else -1
        frac = 0.0
        if idx >= 0 and self.views[idx].height() > 0:
            frac = (vbar.value() - (self._page_top(idx) - PAGE_GAP)) / self.views[idx].height()
        self._layout_pages()
        if idx >= 0:
            vbar.setValue(max(0, int(self._page_top(idx) - PAGE_GAP + frac * self.views[idx].height())))
            self._pin_current = vbar.value()    # このスクロールでは現在ページを変えない
            self._scroll_timer.start(30)
        self._render_visible()

    def _relayout_keep_position(self):
        self._relayout_keep_page()
        self._update_actions()
        self._refresh_ghost()

    def set_zoom(self, z: float):
        self.fit_width = False
        self.zoom = z
        self._relayout_keep_position()

    def zoom_fit(self):
        self.fit_width = True
        self._relayout_keep_position()

    def zoom_step(self, direction: int):
        if self.fit_width and self.view is not None and self.model.doc is not None:
            w = self.model.doc[self.current].rect.width or 1
            self.zoom = self.view.width() / w
        steps = [z for z in ZOOM_STEPS if (z > self.zoom + 1e-6 if direction > 0 else z < self.zoom - 1e-6)]
        if steps:
            self.set_zoom(steps[0] if direction > 0 else steps[-1])

    def eventFilter(self, obj, event):
        if obj is self.scroll.viewport():
            if event.type() == QEvent.Wheel and event.modifiers() & Qt.ControlModifier:
                self._wheel_zoom(event.angleDelta().y())
                return True
            if event.type() == QEvent.Resize and self.views:
                # 分割バーのドラッグやドックの開閉で表示領域の幅が変わったら、幅合わせを計算し直す
                if self.fit_width:
                    self._resize_timer.start(80)
                else:
                    self._resize_pages_widget()
        elif event.type() in (QEvent.ShortcutOverride, QEvent.KeyPress) and event.modifiers() == Qt.NoModifier:
            # 目次や印鑑パネルにいるときの Delete は、ページの削除にしない（目次ではしおりの削除、Enter はその場所へ移動）
            in_toc = obj is self.toc_tree
            if event.key() == Qt.Key_Delete and (in_toc or not isinstance(obj, (QLineEdit, QAbstractSpinBox))):
                event.accept()
                if event.type() == QEvent.KeyPress:
                    if in_toc:
                        self.remove_bookmark()
                    return True
            elif in_toc and event.type() == QEvent.KeyPress and event.key() in (Qt.Key_Return, Qt.Key_Enter):
                if self.toc_tree.currentItem() is not None:
                    self._on_toc_clicked(self.toc_tree.currentItem(), 0)
                return True
        return super().eventFilter(obj, event)

    def _wheel_zoom(self, delta: int):
        """Ctrl+ホイール。タッチパッドは細かい値を続けて送ってくるので、ホイール 1 目盛り（120）ぶんたまるごとに 1 段階変える。"""
        if delta * self._wheel_sum < 0:
            self._wheel_sum = 0
        self._wheel_sum += delta
        while abs(self._wheel_sum) >= 120:
            step = 1 if self._wheel_sum > 0 else -1
            self._wheel_sum -= 120 * step
            self.zoom_step(step)

    def wheelEvent(self, event):
        if event.modifiers() & Qt.ControlModifier:
            self._wheel_zoom(event.angleDelta().y())
            event.accept()
        else:
            super().wheelEvent(event)

    # ------------------------------------------------------------ D&D（ファイル）
    def dragEnterEvent(self, event: QDragEnterEvent):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent):
        paths = [u.toLocalFile() for u in event.mimeData().urls() if u.isLocalFile()]
        pdfs = [p for p in paths if p.lower().endswith(".pdf")]
        imgs = [p for p in paths if os.path.splitext(p)[1].lower() in IMAGE_EXTS]
        if not paths:
            return
        skipped = [p for p in paths if p not in pdfs and p not in imgs]
        if skipped:
            names = "、".join(os.path.basename(p) for p in skipped[:5]) + (" など" if len(skipped) > 5 else "")
            QMessageBox.information(self, APP_NAME, literal(f"PDF と画像（PNG・JPEG・BMP・GIF・TIFF）以外は開けません:\n{names}"))
        if not self.model.page_count and pdfs:
            self.open_file(pdfs[0])
            rest = pdfs[1:] + imgs
            if rest and self.model.page_count:
                self.thumbs.clearSelection()  # 開いた直後は 1 ページ目が選択されているので、残りは末尾に連結する
                self.insert_files(rest)
        else:
            self.insert_files(pdfs + imgs)
        event.acceptProposedAction()


def install_error_dialog(window):
    """どこでも受け止められなかったエラーを画面に出す。配布用の exe には文字の出力先が無く、そのままだと
    「押しても何も起きない」ように見えるため。マウスを動かすたびに起きるようなエラーで画面が埋まらないよう、
    表示中と、同じエラーを閉じてから 5 秒間は出さない。"""
    state = {"open": False, "last": None, "until": 0.0}

    def hook(kind, value, tb):
        sys.__excepthook__(kind, value, tb)
        key = (kind, str(value))
        if not issubclass(kind, Exception) or state["open"] or (key == state["last"] and time.monotonic() < state["until"]):
            return
        state["open"] = True
        try:
            QMessageBox.critical(window, APP_NAME, literal(f"操作を完了できませんでした。\n{value or kind.__name__}"))
        finally:
            state.update(open=False, last=key, until=time.monotonic() + 5)
    sys.excepthook = hook


def main():
    if "--selftest" in sys.argv:
        # 配布用 exe の自己診断（CI 用）。画面を出さずに書き込み機能を試し、結果をファイルに書いて終了する
        import selftest
        i = sys.argv.index("--selftest")
        sys.exit(selftest.run(sys.argv[i + 1] if len(sys.argv) > i + 1 else None))
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setApplicationVersion(__version__)
    app.setWindowIcon(app_icon())
    load_japanese(app)
    w = MainWindow()
    app.commitDataRequest.connect(w.on_session_end)
    install_error_dialog(w)
    w.show()
    if len(sys.argv) > 1:
        w.open_file(sys.argv[1])        # ファイルが無くなっていれば、その旨が出る
    _write_started_marker()
    sys.exit(app.exec())


def _write_started_marker():
    """PDFPE_STARTED_MARKER にファイル名が入っていれば、画面を出せた印としてバージョンを書く
    （CI で「インストーラーが更新後にアプリを起動し直せるか」を確かめるためのもの。普段は何もしない）。"""
    marker = os.environ.get("PDFPE_STARTED_MARKER")
    if not marker:
        return
    try:
        with open(marker, "w", encoding="utf-8") as f:
            # 配布物にアイコンを入れ忘れると起動はできても絵が出ないので、読めなかった数も書く
            f.write(f"{__version__} missing_icons={len(ribbon.missing_icons)}")
    except OSError:
        pass


if __name__ == "__main__":
    main()
