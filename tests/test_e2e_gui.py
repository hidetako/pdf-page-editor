"""GUI の E2E テスト（オフスクリーン）。python tests/test_e2e_gui.py で実行可。

実際の MainWindow を起動し、QAction・マウス・キー操作で一連の業務フロー
（開く → 閲覧 → ページ編集 → 押印 → 保存/抽出 → 終了確認）を通す。
ファイル選択・確認ダイアログだけ差し替え、それ以外は本番コードを通す。
環境変数 E2E_SHOTS にディレクトリを指定すると各段階のスクリーンショットを保存する。
"""
import os
import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")  # Windows の cp1252 コンソール対策
import tempfile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
_TMP = tempfile.mkdtemp(prefix="pdfpe_e2e_")
os.environ["APPDATA"] = os.path.join(_TMP, "appdata")  # 印鑑ライブラリを隔離
os.environ["XDG_CONFIG_HOME"] = os.path.join(_TMP, "xdg")  # QSettings (Linux) を隔離
_FONTS = os.path.join(_TMP, "fonts")                     # 書き込み用フォントを隔離（偽の「メイリオ」を置く）
os.makedirs(_FONTS)
os.environ["PDFPE_FONT_DIRS"] = _FONTS
os.environ["PDFPE_FONT_DIRS_ONLY"] = "1"                 # 実機のフォントは使わない
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import numpy as np
import pymupdf as fitz
from PySide6.QtCore import QEvent, QMimeData, QPoint, QPointF, QUrl, Qt
from PySide6.QtGui import QColor, QDropEvent, QFont, QMouseEvent, QWheelEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QFileDialog, QMessageBox

import app as appmod
import stamp_ui
from app import MainWindow
from pdfmodel import PdfModel

SHOTS = os.environ.get("E2E_SHOTS")
_step = [0]


def step(name):
    _step[0] += 1
    print(f"  [{_step[0]:02d}] {name}")


def shot(win, name):
    if SHOTS:
        QApplication.processEvents()
        win.grab().save(os.path.join(SHOTS, f"{_step[0]:02d}_{name}.png"))


def make_pdf(path, n, label):
    d = fitz.open()
    for i in range(n):
        p = d.new_page(width=595, height=842)
        p.insert_text((72, 100), f"{label}-{i + 1}", fontsize=40)
    d.save(path)
    d.close()


def texts(path):
    d = fitz.open(path)
    out = [p.get_text().strip() for p in d]
    rots = [p.rotation for p in d]
    d.close()
    return out, rots


def red_center(path, page=0, dpi=288):
    """ページ上の朱色領域の中心と幅を pt で返す（細い枠線を拾うため高解像度で描画）。"""
    pix = fitz.open(path)[page].get_pixmap(dpi=dpi)
    arr = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
    m = (arr[:, :, 0] > 150) & (arr[:, :, 1] < 110) & (arr[:, :, 2] < 110)
    ys, xs = np.where(m)
    assert len(xs), "朱色が見つからない"
    k = 72 / dpi
    return (xs.min() + xs.max()) / 2 * k, (ys.min() + ys.max()) / 2 * k, (xs.max() - xs.min()) * k


def wait(ms=50):
    QTest.qWait(ms)


def mouse_move(widget, pos, button=Qt.NoButton):
    """マウス移動イベントをウィジェットへ直接送る。
    QTest.mouseMove はプラットフォーム経由（カーソル位置→下のウィジェット）で、Windows のオフスクリーンでは届かないことがある。"""
    from PySide6.QtGui import QMouseEvent
    ev = QMouseEvent(QEvent.MouseMove, QPointF(pos), QPointF(widget.mapToGlobal(pos)), Qt.NoButton, button, Qt.NoModifier)
    QApplication.sendEvent(widget, ev)


def thumb_center(win, row):
    r = win.thumbs.visualItemRect(win.thumbs.item(row))
    return r.center()


def near(a, b, tol=0.02):
    """色などの数値の組が、ほぼ等しいか。"""
    return a is not None and b is not None and len(a) == len(b) and all(abs(x - y) <= tol for x, y in zip(a, b))


def main():
    app = QApplication.instance() or QApplication(sys.argv)
    with open(os.path.join(_FONTS, "meiryo.ttc"), "wb") as f:      # 中身は内蔵の TrueType フォント
        f.write(fitz.Font("japan").buffer)
    a = os.path.join(_TMP, "a.pdf"); make_pdf(a, 5, "A")
    b = os.path.join(_TMP, "b.pdf"); make_pdf(b, 2, "B")
    img = os.path.join(_TMP, "img.png")
    fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 200, 100), 0).save(img)
    broken = os.path.join(_TMP, "broken.pdf")
    with open(broken, "wb") as f:
        f.write(b"not a pdf at all")
    locked = os.path.join(_TMP, "locked.pdf")
    d = fitz.open(); d.new_page(); d.save(locked, encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="x", owner_pw="x"); d.close()

    errors = []
    QMessageBox.critical = staticmethod(lambda *args, **kw: errors.append(args[2]) or QMessageBox.Ok)
    infos = []
    QMessageBox.information = staticmethod(lambda *args, **kw: infos.append(args[2]) or QMessageBox.Ok)

    win = MainWindow()
    win.show()
    wait(100)

    # ---------------------------------------------------------------- 起動直後
    step("起動: 文書なしでは編集系アクションが無効")
    assert win.windowTitle() == appmod.APP_NAME
    assert win.thumbs.count() == 0
    for act in (win.a_save, win.a_saveas, win.a_insert, win.a_print, win.a_delete, win.a_rotl, win.a_rotr,
                win.a_up, win.a_down, win.a_extract, win.a_undo, win.a_redo):
        assert not act.isEnabled(), act.text()
    assert win.a_open.isEnabled()
    assert win.view is None and win.empty_label.isVisible() and "ドラッグ" in win.empty_label.text()
    assert win.stamp_dock_widget.list.count() == 5, "既定の印鑑 5 種"
    assert not win.stamp_dock.isVisible(), "起動時は印鑑パネルは非表示"
    win.a_stamp.trigger()
    assert not win.stamp_mode and not win.a_stamp.isChecked(), "文書なしでは押印モードに入れない"
    shot(win, "empty")

    # ---------------------------------------------------------------- 開く（エラー系）
    step("開く: 壊れた PDF はエラー表示で継続。パスワード付き PDF は入力を求め、キャンセル / 間違い→再入力 / 正解で開く")
    QFileDialog.getOpenFileName = staticmethod(lambda *a_, **k: (broken, ""))
    win.a_open.trigger(); wait()
    assert len(errors) == 1 and win.model.doc is None
    QFileDialog.getOpenFileName = staticmethod(lambda *a_, **k: (locked, ""))
    asked = []
    win._ask_password = lambda path, wrong=False: asked.append(wrong) or None     # キャンセル
    win.a_open.trigger(); wait()
    assert asked == [False] and win.model.doc is None and len(errors) == 1, "キャンセルは何も開かずエラーも出ない"
    answers = iter(["bad", "x"])
    win._ask_password = lambda path, wrong=False: asked.append(wrong) or next(answers)
    win.a_open.trigger(); wait(100)
    assert asked == [False, False, True], asked
    assert win.model.page_count == 1 and win.model.password == "x" and "パスワード保護" in win.page_label.text()
    assert "パスワード付き" in win.statusBar().currentMessage()
    # 編集して保存してもパスワード付きのまま。解除すると平文になる
    enc_out = os.path.join(_TMP, "locked_out.pdf")
    QFileDialog.getSaveFileName = staticmethod(lambda *a_, **k: (enc_out, ""))
    win.a_rotr.trigger(); wait()
    win.a_saveas.trigger(); wait(100)
    _d = fitz.open(enc_out); assert _d.needs_pass and _d.authenticate("x") and _d[0].rotation == 90; _d.close()
    win._ask_new_password = lambda current: ""     # 空 = 解除
    win.a_password.trigger(); wait()
    assert win.model.password is None and win.model.modified and "解除" in win.statusBar().currentMessage()
    win.a_save.trigger(); wait(100)
    _d = fitz.open(enc_out); assert not _d.needs_pass; _d.close()
    win._ask_new_password = lambda current: "newpw"
    win.a_password.trigger(); win.a_save.trigger(); wait(100)
    _d = fitz.open(enc_out); assert _d.needs_pass and _d.authenticate("newpw") == 6; _d.close()
    assert "パスワード保護" in win.page_label.text()
    win.model.close(); win.refresh_thumbs(); wait()
    QFileDialog.getOpenFileName = staticmethod(lambda *a_, **k: ("", ""))
    win.a_open.trigger(); wait()
    assert len(errors) == 1 and win.model.doc is None, "キャンセルは何も起きない"

    # ---------------------------------------------------------------- 開く（正常）
    step("開く: Ctrl+O 相当で 5 ページを開き、サムネイル・タイトル・ステータスが更新")
    QFileDialog.getOpenFileName = staticmethod(lambda *a_, **k: (a, ""))
    win.a_open.trigger(); wait(100)
    assert win.model.page_count == 5 and win.thumbs.count() == 5
    assert win.windowTitle() == f"a.pdf - {appmod.APP_NAME}"
    assert win.current == 0 and win.thumbs.selected_indices() == [0]
    assert win.page_label.text().startswith("ページ 1 / 5") and "幅合わせ" in win.page_label.text()
    assert "210 x 297 mm" in win.page_label.text()
    assert len(win.views) == 5 and not win.view.pixmap().isNull() and not win.empty_label.isVisible()
    for act in (win.a_save, win.a_saveas, win.a_insert, win.a_delete, win.a_rotl, win.a_rotr, win.a_up, win.a_down, win.a_extract):
        assert act.isEnabled(), act.text()
    assert not win.a_undo.isEnabled()
    shot(win, "opened")

    # ---------------------------------------------------------------- 閲覧
    step("閲覧: PgDown/PgUp、サムネイルクリック、Ctrl+クリック複数選択")
    QTest.keyClick(win, Qt.Key_PageDown); wait()
    assert win.current == 1 and win.page_label.text().startswith("ページ 2 / 5")
    QTest.keyClick(win, Qt.Key_PageUp); wait()
    assert win.current == 0
    win.goto(99); assert win.current == 4, "範囲外はクランプ"
    win.goto(-5); assert win.current == 0
    QTest.mouseClick(win.thumbs.viewport(), Qt.LeftButton, Qt.NoModifier, thumb_center(win, 2)); wait()
    assert win.current == 2 and win.thumbs.selected_indices() == [2]
    QTest.mouseClick(win.thumbs.viewport(), Qt.LeftButton, Qt.ControlModifier, thumb_center(win, 4)); wait()
    assert win.thumbs.selected_indices() == [2, 4]
    assert win.a_delete.isEnabled()

    step("連続スクロール: 全ページが縦に並び、スクロールで現在ページとサムネイル選択が追従、遠いページは未描画")
    win.set_zoom(1.0); wait()   # ページの高さを表示幅やフォントに依存させない（A4 = 842px）
    win.goto(0); wait()
    vbar = win.scroll.verticalScrollBar()
    assert vbar.maximum() > 0 and win.pages_widget.height() > win.scroll.viewport().height() * 3, (
        win.pages_widget.height(), win.scroll.viewport().height(), [v.height() for v in win.views])
    assert win._page_top(1) == appmod.PAGE_GAP + win.views[0].height() + appmod.PAGE_GAP
    assert win.views[0].rendered_key is not None and win.views[4].rendered_key is None, "表示範囲外は遅延描画"
    vbar.setValue(vbar.maximum()); wait(100)
    assert win.current == 4 and win.thumbs.currentRow() == 4 and win.thumbs.selected_indices() == [4]
    assert win.views[4].rendered_key is not None and win.views[0].rendered_key is None, "離れたページの画像は捨てる"
    assert win.page_label.text().startswith("ページ 5 / 5")
    vbar.setValue(0); wait(100)
    assert win.current == 0 and win.thumbs.selected_indices() == [0]
    QTest.keyClick(win, Qt.Key_PageDown); wait(100)
    assert win.current == 1 and vbar.value() == win._page_top(1) - appmod.PAGE_GAP, "PgDn は次ページの上端へ"
    # ページの途中では、大きく見えている方が現在ページ（ページ 3 がほぼ全面なら 3、ページ 3 が 10px だけなら 2）
    vbar.setValue(win._page_top(3) - appmod.PAGE_GAP - 10); wait(100)
    assert win.current == 3, (win.current, vbar.value(), win._page_top(3), win.scroll.viewport().height())
    vh = win.scroll.viewport().height()
    vbar.setValue(win._page_top(3) - vh + 10); wait(100)
    assert win.current == 2, (win.current, vbar.value(), win._page_top(3), vh)
    win.zoom_fit(); win.goto(0); wait()

    step("ズーム: 拡大/縮小/幅合わせ/100%/Ctrl+ホイール")
    win.goto(0); wait()
    fit_w = win.view.pixmap().width()
    QTest.keyClick(win, Qt.Key_Equal, Qt.ControlModifier); wait()
    assert not win.fit_width and "ズーム" in win.page_label.text() and "幅合わせ" not in win.page_label.text()
    assert win.zoom in appmod.ZOOM_STEPS, "幅合わせから拡大すると段階のどれかになる"
    # 幅合わせの倍率は表示幅次第（狭い環境では最小段階を下回る）ので、段階の比較は 100% を起点に行う
    QTest.keyClick(win, Qt.Key_1, Qt.ControlModifier); wait()
    assert win.zoom == 1.0 and "100%" in win.page_label.text()
    QTest.keyClick(win, Qt.Key_Equal, Qt.ControlModifier); wait()
    assert win.zoom == 1.25, win.zoom
    QTest.keyClick(win, Qt.Key_Minus, Qt.ControlModifier); wait()
    assert win.zoom == 1.0, win.zoom
    assert abs(win.view.pixmap().width() / win.view.pixmap().devicePixelRatio() - 595) <= 1
    ev = QWheelEvent(QPointF(10, 10), QPointF(10, 10), QPoint(0, 0), QPoint(0, 120), Qt.NoButton,
                     Qt.ControlModifier, Qt.NoScrollPhase, False)
    QApplication.sendEvent(win, ev); wait()
    assert win.zoom == 1.25, win.zoom
    ev = QWheelEvent(QPointF(10, 10), QPointF(10, 10), QPoint(0, 0), QPoint(0, -120), Qt.NoButton,
                     Qt.ControlModifier, Qt.NoScrollPhase, False)
    QApplication.sendEvent(win, ev); wait()
    assert win.zoom == 1.0
    QTest.keyClick(win, Qt.Key_0, Qt.ControlModifier); wait()
    assert win.fit_width and win.view.pixmap().width() == fit_w
    shot(win, "zoom_fit")

    # ---------------------------------------------------------------- ページ編集
    step("回転: 右回転 → 90°、タイトルに * 、ステータスに回転表示、サムネ横長")
    win.goto(0); wait()
    win.a_rotr.trigger(); wait()
    assert win.model.doc[0].rotation == 90 and win.model.modified
    assert win.windowTitle() == f"a.pdf * - {appmod.APP_NAME}"
    assert "回転 90°" in win.page_label.text()
    ic = win.thumbs.item(0).icon().pixmap(appmod.THUMB_W, appmod.THUMB_W * 2)
    assert ic.width() > ic.height(), "回転後サムネイルは横長"
    assert win.a_undo.isEnabled() and not win.a_redo.isEnabled()
    win.a_rotl.trigger(); wait()
    assert win.model.doc[0].rotation == 0
    shot(win, "rotated")

    step("削除: Delete キーで選択ページ削除、選択が次ページへ")
    win.goto(1); wait()                     # A-2
    QTest.keyClick(win, Qt.Key_Delete); wait()
    assert win.model.page_count == 4 and win.thumbs.count() == 4
    assert [p.get_text().strip() for p in win.model.doc] == ["A-1", "A-3", "A-4", "A-5"]
    assert win.current == 1 and win.page_label.text().startswith("ページ 2 / 4")

    step("削除: 全選択して削除はエラーで拒否")
    win.thumbs.selectAll(); wait()
    assert win.thumbs.selected_indices() == [0, 1, 2, 3]
    win.a_delete.trigger(); wait()
    assert "全ページ" in errors[-1] and win.model.page_count == 4

    step("移動: Ctrl+Down / Ctrl+Up で前後移動、選択が追従")
    win.goto(0); wait()                     # A-1
    QTest.keyClick(win, Qt.Key_Down, Qt.ControlModifier); wait()
    assert [p.get_text().strip() for p in win.model.doc] == ["A-3", "A-1", "A-4", "A-5"]
    assert win.thumbs.selected_indices() == [1] and win.current == 1
    QTest.keyClick(win, Qt.Key_Up, Qt.ControlModifier); wait()
    assert [p.get_text().strip() for p in win.model.doc] == ["A-1", "A-3", "A-4", "A-5"]
    assert win.current == 0
    QTest.keyClick(win, Qt.Key_Up, Qt.ControlModifier); wait()
    assert win.current == 0 and win.model.page_count == 4, "先頭ページの前移動は無視"

    step("並べ替え: サムネイル内移動（ドロップ完了シグナル）→ モデルに反映")
    # 内部 D&D のドロップ後状態（行の移動）を再現し、dropEvent が発火する order_changed を通す
    m = win.thumbs.model()
    win.thumbs.blockSignals(True)
    assert m.moveRow(m.index(3, 0).parent(), 3, m.index(0, 0).parent(), 0)  # 末尾 A-5 を先頭へ
    win.thumbs.blockSignals(False)
    assert win.thumbs.current_order() == [3, 0, 1, 2]
    win.thumbs.order_changed.emit(); wait()
    assert [p.get_text().strip() for p in win.model.doc] == ["A-5", "A-1", "A-3", "A-4"]
    assert win.thumbs.current_order() == [0, 1, 2, 3], "リフレッシュ後は連番に戻る"
    shot(win, "reordered")

    step("元に戻す / やり直し: Ctrl+Z / Ctrl+Y、ボタン活性が追従")
    QTest.keyClick(win, Qt.Key_Z, Qt.ControlModifier); wait()
    assert [p.get_text().strip() for p in win.model.doc] == ["A-1", "A-3", "A-4", "A-5"]
    assert win.a_redo.isEnabled()
    QTest.keyClick(win, Qt.Key_Y, Qt.ControlModifier); wait()
    assert [p.get_text().strip() for p in win.model.doc] == ["A-5", "A-1", "A-3", "A-4"]
    assert not win.a_redo.isEnabled()
    for _ in range(10):
        win.a_undo.trigger(); wait(10)
    assert [p.get_text().strip() for p in win.model.doc] == ["A-1", "A-2", "A-3", "A-4", "A-5"]
    assert not win.a_undo.isEnabled() and win.a_redo.isEnabled()
    for _ in range(10):
        win.a_redo.trigger(); wait(10)
    assert [p.get_text().strip() for p in win.model.doc] == ["A-5", "A-1", "A-3", "A-4"]
    assert not win.a_redo.isEnabled()

    step("挿入: Ctrl+I で PDF と画像を選択ページの後ろへ、挿入ページが選択される")
    win.goto(0); wait()
    QFileDialog.getOpenFileNames = staticmethod(lambda *a_, **k: ([b, img], ""))
    QTest.keyClick(win, Qt.Key_I, Qt.ControlModifier); wait(100)
    assert win.model.page_count == 7
    assert [p.get_text().strip() for p in win.model.doc] == ["A-5", "B-1", "B-2", "", "A-1", "A-3", "A-4"]
    assert win.thumbs.selected_indices() == [1, 2, 3] and win.current == 1
    assert win.model.doc[3].rect.width > win.model.doc[3].rect.height, "画像ページは画像の縦横比"
    QFileDialog.getOpenFileNames = staticmethod(lambda *a_, **k: ([locked], ""))
    asked_ins = []
    win._ask_password = lambda path, wrong=False: asked_ins.append(wrong) or None    # パスワード付きはキャンセル → 挿入しない
    win.a_insert.trigger(); wait()
    assert asked_ins == [False] and win.model.page_count == 7
    win._ask_password = lambda path, wrong=False: "x"
    win.a_insert.trigger(); wait(100)
    assert win.model.page_count == 8 and win.thumbs.selected_indices() == [4], "正しいパスワードで挿入される"
    QTest.keyClick(win, Qt.Key_Z, Qt.ControlModifier); wait()
    assert win.model.page_count == 7
    QFileDialog.getOpenFileNames = staticmethod(lambda *a_, **k: ([], ""))
    win.a_insert.trigger(); wait()
    assert win.model.page_count == 7
    shot(win, "inserted")

    # ---------------------------------------------------------------- 電子印鑑
    step("押印: F2 でモード ON、ゴースト表示、クリック位置に朱印、Esc で OFF")
    win.goto(4); wait()                     # A-1
    dock = win.stamp_dock_widget
    dock.list.setCurrentRow(3)              # 「済」
    assert dock.current_stamp().name == "済"
    QTest.keyClick(win, Qt.Key_F2); wait(250)   # パネルが自動で開いて表示領域が変わり、幅合わせの再計算が落ち着くまで待つ
    assert win.stamp_mode and win.a_stamp.isChecked() and dock.btn_mode.isChecked()
    assert win.stamp_dock.isVisible(), "押印モードに入ると印鑑パネルが開く"
    assert win.view.stamp_mode and win.view.ghost is not None
    assert "押印モード" in win.statusBar().currentMessage()
    g = win.view.pix_geometry(); ox, oy, pw, ph = g
    target = QPoint(int(ox + pw * 0.75), int(oy + ph * 0.25))
    mouse_move(win.view, target); wait()
    assert win.view.ghost_pos is not None, "マウス追従ゴースト"
    shot(win, "stamp_ghost")
    before_undo = len(win.model._undo)
    QTest.mouseClick(win.view, Qt.LeftButton, Qt.NoModifier, target); wait(100)
    assert len(win.model._undo) == before_undo + 1 and win.model.modified
    assert "押印しました（ページ 5）" in win.statusBar().currentMessage(), (win.statusBar().currentMessage(), win.current)
    assert win.stamp_mode, "連続押印のためモードは継続"
    assert win.current == 4 and win.model.page_count == 7
    # ページ外（ページ間の余白）のクリックは押印しない
    QTest.mouseClick(win.pages_widget, Qt.LeftButton, Qt.NoModifier, QPoint(1, 1)); wait()
    assert len(win.model._undo) == before_undo + 1
    shot(win, "stamped")
    QTest.keyClick(win, Qt.Key_Escape); wait()
    assert not win.stamp_mode and not win.a_stamp.isChecked() and not dock.btn_mode.isChecked()
    assert win.view.ghost is None and win.view.cursor().shape() == Qt.ArrowCursor

    step("押印の取り消し: 印影を右クリック → 「この押印を取り消す」、余白では無効項目、Ctrl+Z で戻る")
    from PySide6.QtGui import QContextMenuEvent
    picked = []
    def fake_popup(menu, gpos):  # QMenu.exec はオフスクリーンでも実際にブロックするので差し替える
        acts = [x for x in menu.actions() if not x.isSeparator()]
        picked.append([(x.text(), x.isEnabled()) for x in acts])
        for x in acts:  # 押印に関する項目だけを対象にする（付箋・しおりの項目はダイアログを開くため）
            if x.isEnabled() and "押印" in x.text():
                x.trigger(); break
    win._popup_menu = fake_popup
    QApplication.sendEvent(win.pages_widget, QContextMenuEvent(QContextMenuEvent.Mouse, QPoint(1, 1), win.pages_widget.mapToGlobal(QPoint(1, 1)))); wait()
    assert not picked, "ページ外の右クリックは押印メニューを出さない"
    # ページ外の右クリックは Qt 標準のツールバー/パネル表示メニューになる（開いたままだとショートカットが効かないので閉じる）
    pop = QApplication.activePopupWidget()
    assert pop is not None and any(x.text() == "電子印鑑" for x in pop.actions())
    pop.close(); wait()
    g = win.view.pix_geometry(); ox, oy, pw, ph = g
    blank = QPoint(int(ox + pw * 0.2), int(oy + ph * 0.8))
    QApplication.sendEvent(win.view, QContextMenuEvent(QContextMenuEvent.Mouse, blank, win.view.mapToGlobal(blank))); wait()
    assert picked[-1][0] == ("ここに取り消せる押印はありません", False), picked[-1]
    assert len(win.model.stamps_on_page(4)) == 1
    QApplication.sendEvent(win.view, QContextMenuEvent(QContextMenuEvent.Mouse, target, win.view.mapToGlobal(target))); wait(100)
    assert picked[-1][0] == ("この押印を取り消す", True), picked[-1]
    assert win.model.stamps_on_page(4) == [] and "取り消しました" in win.statusBar().currentMessage()
    QTest.keyClick(win, Qt.Key_Z, Qt.ControlModifier); wait()
    assert len(win.model.stamps_on_page(4)) == 1, "Undo で押印が戻る"
    QTest.keyClick(win, Qt.Key_Y, Qt.ControlModifier); wait()
    assert win.model.stamps_on_page(4) == [], "Redo で再び消える"
    QTest.keyClick(win, Qt.Key_Z, Qt.ControlModifier); wait()
    shot(win, "stamp_removed_undone")

    step("押印: 印鑑パネルのボタンから ON/OFF、回転ページでも表示位置どおり")
    win.goto(0); wait()
    win.a_rotr.trigger(); wait()            # A-5 を 90° 回転
    dock.btn_mode.click(); wait()
    assert win.stamp_mode and win.a_stamp.isChecked()
    g = win.view.pix_geometry(); ox, oy, pw, ph = g
    QTest.mouseClick(win.view, Qt.LeftButton, Qt.NoModifier, QPoint(int(ox + pw * 0.25), int(oy + ph * 0.5))); wait(100)
    dock.btn_mode.click(); wait()
    assert not win.stamp_mode

    step("押印設定: サイズ変更でゴーストが変わる、日付・不透明度・かすれ・傾きで描画可")
    QTest.keyClick(win, Qt.Key_F2); wait()
    g0 = win.view.ghost.width()
    dock.sp_size.setValue(30); wait()
    assert win.view.ghost.width() > g0 * 2
    dock.sp_size.setValue(0); wait()
    assert win.view.ghost.width() == g0
    dock.sl_opacity.setValue(50); dock.sl_kasure.setValue(60); dock.sp_tilt.setValue(10); wait()
    dock.list.setCurrentRow(1); wait()      # データネーム印（日付入り）
    assert win.view.ghost is not None
    win.goto(5); wait()                     # A-3
    g = win.view.pix_geometry(); ox, oy, pw, ph = g
    n0 = len(win.model._undo)
    QTest.mouseClick(win.view, Qt.LeftButton, Qt.NoModifier, QPoint(int(ox + pw * 0.5), int(oy + ph * 0.5))); wait(100)
    assert len(win.model._undo) == n0 + 1
    dock.sl_opacity.setValue(100); dock.sl_kasure.setValue(0); dock.sp_tilt.setValue(0)
    QTest.keyClick(win, Qt.Key_Escape); wait()

    step("印鑑パネル: 新規 / 編集 / 複製 / 削除 / エクスポート / インポート / PNG 保存")
    lib_path = dock.lib.path
    assert lib_path.startswith(os.environ["APPDATA"]) and os.path.exists(lib_path)

    def accept_dialog(self):  # 編集ダイアログ: 文字を変えて OK
        self.ed_name.setText("E2E印"); self.ed_lines.setPlainText("検査"); self.sp_size.setValue(14)
        return QDialog.Accepted
    stamp_ui.StampEditDialog.exec = accept_dialog
    n = dock.list.count()
    dock.new_stamp(); wait()
    assert dock.list.count() == n + 1 and dock.current_stamp().name == "E2E印" and dock.current_stamp().lines == ["検査"]
    dock.edit_stamp(); wait()
    assert dock.list.count() == n + 1 and dock.current_stamp().size_mm == 14
    dock.dup_stamp(); wait()
    assert dock.list.count() == n + 2 and dock.current_stamp().name == "E2E印 のコピー"
    QMessageBox.question = staticmethod(lambda *a_, **k: QMessageBox.Yes)
    dock.del_stamp(); wait()
    assert dock.list.count() == n + 1
    import json
    import secure_store
    raw = open(lib_path, "rb").read()
    assert secure_store.is_protected(raw) and b"E2E" not in raw, "印影ファイルは保護されていて、平文では読めない"
    assert any(s["name"] == "E2E印" for s in json.loads(secure_store.read_protected(lib_path))["stamps"]), "ライブラリが保存されている"
    exp = os.path.join(_TMP, "exp.json")
    QFileDialog.getSaveFileName = staticmethod(lambda *a_, **k: (exp, ""))
    dock.export_json(); wait()
    assert os.path.exists(exp)
    QFileDialog.getOpenFileNames = staticmethod(lambda *a_, **k: ([exp], ""))
    dock.import_json(); wait()
    assert dock.list.count() == 2 * (n + 1) and infos and "件" in infos[-1]
    # おまかせ電子印鑑 (.entstmp) と壊れたファイルをまとめてインポート → 1 件取り込み + 失敗一覧
    ent = os.path.join(_TMP, "印影A.entstmp")
    with open(ent, "w", encoding="utf-8-sig") as f:
        f.write('<?xml version="1.0" encoding="utf-8"?><ENTSTMP product="EntrustStampForBusiness" version="1.0.2"><stampEntities>'
                f'<stampEntity class="ScannerStamp" image="{__import__("base64").b64encode(open(img, "rb").read()).decode()}" />'
                '</stampEntities></ENTSTMP>')
    QFileDialog.getOpenFileNames = staticmethod(lambda *a_, **k: ([ent, broken], ""))
    n_before = dock.list.count()
    dock.import_json(); wait()
    assert dock.list.count() == n_before + 1 and dock.lib.stamps[-1].name == "印影A" and dock.lib.stamps[-1].kind == "image"
    assert "1 件" in infos[-1] and "15 mm" in infos[-1] and "broken.pdf" in infos[-1], infos[-1]
    png_out = os.path.join(_TMP, "stamp.png")
    QFileDialog.getSaveFileName = staticmethod(lambda *a_, **k: (png_out, ""))
    dock.list.setCurrentRow(0)
    dock.export_png(); wait()
    pm = fitz.Pixmap(png_out)
    assert pm.alpha and pm.width > 100, "透過 PNG が書き出される"
    # 画像から印鑑（白地透過）
    QFileDialog.getOpenFileName = staticmethod(lambda *a_, **k: (img, ""))
    QMessageBox.question = staticmethod(lambda *a_, **k: QMessageBox.Yes)
    stamp_ui.StampEditDialog.exec = lambda self: QDialog.Accepted
    n2 = dock.list.count()
    dock.from_image(); wait()
    assert dock.list.count() == n2 + 1 and dock.current_stamp().kind == "image"
    QTest.keyClick(win, Qt.Key_F2); wait()
    assert win.stamp_mode and win.view.ghost is not None, "画像印でもゴーストが出る"
    QTest.keyClick(win, Qt.Key_Escape); wait()
    # 画像印の編集ダイアログ: 色を選ぶと「印色で塗り直す」が自動 ON になり、保存される
    from PySide6.QtGui import QColor
    from PySide6.QtWidgets import QColorDialog
    QColorDialog.getColor = staticmethod(lambda *a_, **k: QColor(20, 40, 220))
    def recolor_dialog(self):
        assert not self.cb_recolor.isChecked()
        self.pick_color()
        assert self.cb_recolor.isChecked()
        return QDialog.Accepted
    stamp_ui.StampEditDialog.exec = recolor_dialog
    dock.edit_stamp(); wait()
    st_img = dock.current_stamp()
    assert st_img.kind == "image" and st_img.recolor and st_img.color[2] > 0.8
    pm_img = fitz.Pixmap(dock.render_current())
    arr_img = np.frombuffer(pm_img.samples, dtype=np.uint8).reshape(pm_img.height, pm_img.width, 4)
    ink_px = arr_img[arr_img[:, :, 3] > 120]
    assert len(ink_px) and (ink_px[:, 2] / ink_px[:, 3].astype(float) > 0.8).all(), "塗り直した画像印は青で描かれる"
    shot(win, "stamp_panel")

    # ---------------------------------------------------------------- 保存・抽出
    step("抽出: 選択 2 ページだけ別 PDF へ、元文書は不変")
    win.goto(0); wait()
    QTest.mouseClick(win.thumbs.viewport(), Qt.LeftButton, Qt.ControlModifier, thumb_center(win, 4)); wait()
    assert win.thumbs.selected_indices() == [0, 4]
    ex = os.path.join(_TMP, "ex")       # 拡張子なし → .pdf が補われる
    QFileDialog.getSaveFileName = staticmethod(lambda *a_, **k: (ex, ""))
    win.a_extract.trigger(); wait()
    assert os.path.exists(ex + ".pdf")
    t, r = texts(ex + ".pdf")
    assert t == ["A-5", "A-1"] and r == [90, 0], (t, r)
    assert win.model.page_count == 7 and "2 ページを抽出" in win.statusBar().currentMessage()
    assert red_center(ex + ".pdf", 1)[2] > 10, "抽出ページに押印が残る"

    step("印刷: Ctrl+P → ダイアログ（差し替え）→ 範囲指定 / 現在のページ / 選択ページを PDF プリンターへ、キャンセル")
    from PySide6.QtPrintSupport import QPrintDialog, QPrinter
    assert win.a_print.isEnabled()
    def accept_with(path, setup):
        def _accept(dlg):
            p = dlg.printer()
            p.setOutputFormat(QPrinter.PdfFormat); p.setOutputFileName(path)
            setup(p)
            return QPrintDialog.Accepted
        return _accept
    def printed(path):
        pd = fitz.open(path)
        n = pd.page_count
        px = pd[0].get_pixmap(dpi=36)
        dark = int(np.frombuffer(px.samples, dtype=np.uint8).min())
        pd.close()
        return n, dark
    # 範囲指定 1〜2 ページ（1 ページ目は 90° 回転した横長ページ → 用紙に合わせて回転して印刷）
    p1 = os.path.join(_TMP, "print_range.pdf")
    win._exec_print_dialog = accept_with(p1, lambda p: (p.setPrintRange(QPrinter.PageRange), p.setFromTo(1, 2)))
    QTest.keyClick(win, Qt.Key_P, Qt.ControlModifier); wait(300)
    assert os.path.exists(p1) and "2 ページを印刷しました" in win.statusBar().currentMessage(), win.statusBar().currentMessage()
    n, dark = printed(p1); assert n == 2 and dark < 200, (n, dark)
    pd = fitz.open(p1); r0 = pd[0].rect; pd.close()
    assert r0.width < r0.height, "出力用紙は縦（横長ページは回転して収める）"
    # 現在のページ
    p2 = os.path.join(_TMP, "print_current.pdf")
    win._exec_print_dialog = accept_with(p2, lambda p: p.setPrintRange(QPrinter.CurrentPage))
    win.a_print.trigger(); wait(300)
    assert printed(p2)[0] == 1
    # 選択ページ（2 ページ選択中）
    assert len(win.thumbs.selected_indices()) == 2
    p3 = os.path.join(_TMP, "print_sel.pdf")
    win._exec_print_dialog = accept_with(p3, lambda p: p.setPrintRange(QPrinter.Selection))
    win.a_print.trigger(); wait(300)
    assert printed(p3)[0] == 2
    # すべて
    p4 = os.path.join(_TMP, "print_all.pdf")
    win._exec_print_dialog = accept_with(p4, lambda p: p.setPrintRange(QPrinter.AllPages))
    win.a_print.trigger(); wait(400)
    assert printed(p4)[0] == win.model.page_count
    # キャンセルは何もしない
    win._exec_print_dialog = lambda dlg: QPrintDialog.Rejected
    win.statusBar().clearMessage(); win.a_print.trigger(); wait()
    assert "印刷しました" not in win.statusBar().currentMessage()

    step("名前を付けて保存: Ctrl+Shift+S、タイトル更新、押印位置・順序・回転が保存される")
    out = os.path.join(_TMP, "out.pdf")
    QFileDialog.getSaveFileName = staticmethod(lambda *a_, **k: (out, ""))
    QTest.keyClick(win, Qt.Key_S, Qt.ControlModifier | Qt.ShiftModifier); wait(100)
    assert os.path.exists(out) and not win.model.modified
    assert win.windowTitle() == f"out.pdf - {appmod.APP_NAME}"
    assert "保存しました" in win.statusBar().currentMessage()
    t, r = texts(out)
    assert t == ["A-5", "B-1", "B-2", "", "A-1", "A-3", "A-4"], t
    assert r == [90, 0, 0, 0, 0, 0, 0], r
    cx, cy, w = red_center(out, 4)        # A-1 の押印: 幅 75% / 高さ 25% の位置
    assert abs(cx - 595 * 0.75) < 6 and abs(cy - 842 * 0.25) < 6, (cx, cy)
    assert 20 < w < 40, w                 # 済 10mm ≒ 28pt
    cx, cy, w = red_center(out, 0)        # 回転ページ A-5: 表示上 (25%, 50%)
    assert abs(cx - 842 * 0.25) < 6 and abs(cy - 595 * 0.5) < 6, (cx, cy)
    t0, _ = texts(a)
    assert t0 == ["A-1", "A-2", "A-3", "A-4", "A-5"], "元ファイルは未変更"
    shot(win, "saved")

    step("上書き保存: Ctrl+S で現在のパスへ、* が消える。未保存の新規文書は名前を付けて保存へ")
    win.goto(1); win.a_rotr.trigger(); wait()
    assert win.model.modified and " * " in win.windowTitle()
    QTest.keyClick(win, Qt.Key_S, Qt.ControlModifier); wait(100)
    assert not win.model.modified and win.windowTitle() == f"out.pdf - {appmod.APP_NAME}"
    assert texts(out)[1][1] == 90
    assert fitz.open(out).page_count == 7

    # ---------------------------------------------------------------- ファイル D&D
    step("ファイルの D&D: 文書ありなら挿入、文書なしなら 1 つ目を開き残りを挿入")
    def drop(paths):
        md = QMimeData(); md.setUrls([QUrl.fromLocalFile(p) for p in paths])
        ev = QDropEvent(QPointF(100, 100), Qt.CopyAction, md, Qt.LeftButton, Qt.NoModifier, QEvent.Drop)
        win.dropEvent(ev)
    win.goto(6); wait()
    drop([img]); wait(100)
    assert win.model.page_count == 8 and win.thumbs.selected_indices() == [7]
    # 文書を閉じた状態での D&D（破棄確認は Discard）
    QMessageBox.question = staticmethod(lambda *a_, **k: QMessageBox.Discard)
    win.model.close(); win.refresh_thumbs(); wait()
    assert win.thumbs.count() == 0 and win.view is None and win.empty_label.isVisible()
    drop([a, b, img]); wait(150)
    # Windows では QUrl 経由のパスが C:/... 表記になるので、文字列ではなく同一ファイルかで比較する
    assert os.path.samefile(win.model.path, a) and win.model.page_count == 8
    assert [p.get_text().strip() for p in win.model.doc] == ["A-1", "A-2", "A-3", "A-4", "A-5", "B-1", "B-2", ""]
    assert win.model.modified, "挿入したので未保存状態"
    shot(win, "dropped")

    # ---------------------------------------------------------------- 終了確認
    step("終了確認: 変更ありで Cancel → 開いたまま、Save → 保存して終了、Discard → 終了")
    QMessageBox.question = staticmethod(lambda *a_, **k: QMessageBox.Cancel)
    assert not win.close() and win.isVisible()
    QMessageBox.question = staticmethod(lambda *a_, **k: QMessageBox.Save)
    assert win.close() and not win.isVisible()
    assert texts(a)[0] == ["A-1", "A-2", "A-3", "A-4", "A-5", "B-1", "B-2", ""], "Save で元ファイルに保存"
    win2 = MainWindow(); win2.show(); wait(50)
    win2.open_file(b); win2.a_rotr.trigger(); wait()
    QMessageBox.question = staticmethod(lambda *a_, **k: QMessageBox.Discard)
    assert win2.close()
    assert texts(b)[1] == [0, 0], "Discard では保存されない"

    step("リボン: タブ（ファイル / ホーム / 書き込み / 表示 / ヘルプ）でリボンが替わる。ボタンは操作に連動し、ショートカットはどのタブでも効く")
    from PySide6.QtCore import QSettings
    QSettings.setDefaultFormat(QSettings.IniFormat)
    QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, os.path.join(_TMP, "qsettings"))
    import ribbon as ribbon_mod
    w4 = MainWindow(); w4.resize(1280, 800); w4.show(); wait(50)
    rib = w4.rib
    assert w4.menuWidget() is rib and list(rib.tabs) == ["home", "write", "fill", "view", "help"] and rib.current() == "home"
    assert not ribbon_mod.missing_icons, ribbon_mod.missing_icons
    assert rib.geometry().top() == 0 and rib.width() == w4.width(), "リボンは窓のいちばん上に、横幅いっぱいで出る"
    # 文書なし: 「書き込み」タブは選べない。開く は押せるが 保存 は押せない
    assert not rib.tabs["write"].isEnabled()
    QTest.mouseClick(rib.tabs["write"], Qt.LeftButton); wait()
    assert rib.current() == "home" and not w4.a_write.isChecked()
    b_open, b_save = rib.button(w4.a_open), rib.button(w4.a_save)
    assert b_open.isVisible() and b_open.isEnabled() and b_save.isVisible() and not b_save.isEnabled()
    assert not b_open.icon().isNull() and b_open.text() == "開く" and "Ctrl+O" in b_open.toolTip()
    # 「ファイル」はメニュー: 開く・保存・印刷・終了 などが並ぶ
    file_items = [x.text() for x in rib.file_menu.actions() if not x.isSeparator()]
    assert file_items == ["開く", "保存", "名前を付けて保存", "印刷...", "差し替え印刷...", "選択ページを抽出...", "パスワードを設定・解除...",
                          "セキュリティ設定...", "署名を確認...", "終了"], file_items
    # ボタンを押すと操作が実行される（開く → ファイルを選ぶ画面）
    asked_open = []
    _real_open_name = QFileDialog.getOpenFileName
    QFileDialog.getOpenFileName = staticmethod(lambda *args, **kw: (asked_open.append(1) or "", ""))
    try:
        QTest.mouseClick(b_open, Qt.LeftButton); wait()
    finally:
        QFileDialog.getOpenFileName = _real_open_name
    assert asked_open, "「開く」ボタンでファイルを選ぶ画面が出る"
    w4.open_file(a); wait(100)
    assert rib.tabs["write"].isEnabled() and b_save.isEnabled()
    top0 = w4.centralWidget().geometry().top()
    # 表示タブ: リボンの中身が替わる。ホームのボタンは隠れ、拡大・縮小が出る。リボンの高さは変わらない（ページが上下に動かない）
    QTest.mouseClick(rib.tabs["view"], Qt.LeftButton); wait()
    assert rib.current() == "view" and not b_open.isVisible() and rib.button(w4.a_zoom_in).isVisible()
    assert w4.centralWidget().geometry().top() == top0
    z0 = w4.zoom if not w4.fit_width else None
    QTest.mouseClick(rib.button(w4.a_zoom_in), Qt.LeftButton); wait(100)
    assert not w4.fit_width and (z0 is None or w4.zoom > z0), "拡大ボタンで拡大する"
    # 排他のボタン（表示モード）: 押したものだけが選ばれた見た目になる
    b_warm, b_normal = rib.button(w4.mode_actions["warm"]), rib.button(w4.mode_actions["normal"])
    QTest.mouseClick(b_warm, Qt.LeftButton); wait(100)
    assert w4.display_mode == "warm" and b_warm.isChecked() and not b_normal.isChecked()
    QTest.mouseClick(b_warm, Qt.LeftButton); wait(100)
    assert w4.display_mode == "warm" and b_warm.isChecked(), "選択中をもう一度押しても選ばれたまま"
    QTest.mouseClick(b_normal, Qt.LeftButton); wait(100)
    assert w4.display_mode == "normal" and b_normal.isChecked() and not b_warm.isChecked()
    # ショートカットは、ボタンが見えていないタブでも効く（F2 = 押印モード、Ctrl+D = しおり）
    QTest.mouseClick(rib.tabs["help"], Qt.LeftButton); wait()
    assert rib.current() == "help" and rib.button(w4.a_about).isVisible()
    QTest.keyClick(w4, Qt.Key_F2); wait(100)
    assert w4.stamp_mode and w4.a_stamp.isChecked() and rib.button(w4.a_stamp, "home").isChecked()
    QTest.keyClick(w4, Qt.Key_Escape); wait(100)
    assert not w4.stamp_mode and not w4.a_stamp.isChecked()
    assert not rib.button(w4.a_stamp, "home").isChecked(), "Esc で終えたら、ボタンも押されていない見た目に戻る"
    QTest.keyClick(w4, Qt.Key_F3); wait(100)
    assert w4.note_mode and rib.button(w4.a_note, "home").isChecked()
    QTest.keyClick(w4, Qt.Key_Escape); wait(100)
    assert not w4.note_mode and not rib.button(w4.a_note, "home").isChecked()
    # 書き込みタブ: 選ぶと書き込みが始まり、F4 でも出入りできる。出るときは直前のタブへ戻る
    QTest.mouseClick(rib.tabs["write"], Qt.LeftButton); wait(200)
    assert rib.current() == "write" and w4.a_write.isChecked() and w4.ribbon.isVisible()
    assert w4.centralWidget().geometry().top() == top0
    QTest.keyClick(w4, Qt.Key_F4); wait(100)
    assert rib.current() == "help" and not w4.a_write.isChecked() and not w4.ribbon.isVisible()
    QTest.keyClick(w4, Qt.Key_F4); wait(200)
    assert rib.current() == "write" and w4.a_write.isChecked()
    QTest.mouseClick(rib.tabs["home"], Qt.LeftButton); wait(100)
    assert rib.current() == "home" and not w4.a_write.isChecked() and w4.write_tool == "select"
    # 押印モードに入ると、書き込みタブから抜ける
    w4.a_write.trigger(); wait(200)
    assert rib.current() == "write"
    w4.a_stamp.trigger(); wait(100)
    assert w4.stamp_mode and not w4.a_write.isChecked() and rib.current() == "home"
    w4.a_stamp.trigger(); wait(100)
    # 窓を狭くすると、リボンの右端に続きを見るボタンが出て、送ると隠れていたボタンが見える
    w4.resize(700, 600); wait(100)
    strip = rib._strips["home"]
    assert strip._right.isVisible() and not strip._left.isVisible()
    for _ in range(12):
        QTest.mouseClick(strip._right, Qt.LeftButton); wait(10)
    assert strip._left.isVisible() and not strip._right.isVisible()
    w4.resize(1280, 800); wait(100)
    assert not strip._right.isVisible() and not strip._left.isVisible()
    # 文書を閉じる代わりに、設定のチェック（ヘルプ > 起動時に更新を確認）がアクションと連動することを見る
    chk = [c for c in rib.pages["help"].findChildren(ribbon_mod.RibbonCheck)][0]
    before = w4.a_auto_update.isChecked()
    assert chk.isChecked() == before
    w4.a_auto_update.trigger(); wait()
    assert chk.isChecked() == (not before)
    w4.a_auto_update.trigger(); wait()
    w4.stamp_dock.hide()
    w4.model.modified = False
    assert w4.close()
    # 文字が大きい PC でも、グループ名やボタンの文字が切れない（高さを決め打ちにしていない）
    def ribbon_fits(w):
        problems = []
        body = w.rib.body
        for key, page in w.rib.pages.items():
            if not w.rib.tabs[key].isEnabled():
                continue
            w.rib.set_current(key); wait(30)
            for g in page.groups:
                if not g.isVisible():
                    continue
                bottom = g.title.mapTo(body, QPoint(0, g.title.height())).y()
                if bottom > body.height() or g.title.height() < g.title.fontMetrics().height() - 1:
                    problems.append((key, g.title.text(), "グループ名が切れている", bottom, body.height()))
                for btn in g.buttons.values():
                    if btn.isVisible() and (btn.height() < btn.sizeHint().height() or btn.width() < btn.sizeHint().width()):
                        problems.append((key, btn.text(), "ボタンの文字が切れている", btn.size(), btn.sizeHint()))
        w.rib.set_current("home"); wait(30)
        return problems
    _font0 = QApplication.font()
    try:
        for _pt in (_font0.pointSizeF(), 13.0, 8.0):
            _f = QFont(_font0); _f.setPointSizeF(_pt); QApplication.setFont(_f)
            wf = MainWindow(); wf.resize(1600, 800); wf.show(); wait(50)
            wf.open_file(a); wait(100)
            assert not ribbon_fits(wf), (_pt, ribbon_fits(wf))
            tops = set()
            for key in ("home", "view", "help", "write"):
                wf.rib.set_current(key); wait(50); tops.add(wf.centralWidget().geometry().top())
            assert len(tops) == 1, ("タブを替えてもリボンの高さは同じ", _pt, tops)
            wf.model.modified = False; assert wf.close()
    finally:
        QApplication.setFont(_font0)
    w5 = MainWindow(); w5.show(); wait(50)
    assert w5.rib.current() == "home", "起動時はホーム"
    assert not w5.stamp_dock.isVisible(), "印鑑パネルは起動時は常に非表示"
    w5.stamp_dock.show(); assert w5.close()
    w5b = MainWindow(); w5b.show(); wait(50)
    assert not w5b.stamp_dock.isVisible(), "前回表示したまま終了しても、起動時は非表示"
    assert w5b.close()

    step("目次付き PDF: 開くと目次パネルが自動で開き、項目クリックでそのページへ移動")
    toc_pdf = os.path.join(_TMP, "toc.pdf")
    make_pdf(toc_pdf, 4, "T")
    _d = fitz.open(toc_pdf); _d.set_toc([[1, "第1章", 1], [2, "1-1", 2], [1, "第2章", 4]]); _d.saveIncr(); _d.close()
    w6 = MainWindow(); w6.resize(1400, 900); w6.show(); wait(50)
    assert not w6.toc_dock.isVisible()
    w6.open_file(toc_pdf); wait(100)
    assert w6.toc_dock.isVisible() and w6.a_toc_dock.isChecked()
    assert w6.toc_tree.topLevelItemCount() == 2 and w6.toc_tree.topLevelItem(0).childCount() == 1
    it2 = w6.toc_tree.topLevelItem(1)
    rect = w6.toc_tree.visualItemRect(it2)
    QTest.mouseClick(w6.toc_tree.viewport(), Qt.LeftButton, Qt.NoModifier, rect.center()); wait(150)
    assert w6.current == 3, f"目次クリックで 4 ページ目へ: {w6.current}"
    shot(w6, "toc_panel")

    step("しおり: Ctrl+D で現在ページをしおりに追加 → 目次に並ぶ、名前変更、削除、Undo で戻る")
    w6.goto(1); wait(100)
    w6._ask_line = lambda title, label, default="": "重要ページ"
    QTest.keyClick(w6, Qt.Key_D, Qt.ControlModifier); wait(100)
    assert [t[1] for t in w6.model.get_toc()] == ["第1章", "1-1", "重要ページ", "第2章"], w6.model.get_toc()
    assert w6.toc_tree.topLevelItemCount() == 3 and w6.model.modified
    tgt = next(w6.toc_tree.topLevelItem(i) for i in range(3) if w6.toc_tree.topLevelItem(i).text(0) == "重要ページ")
    w6.toc_tree.setCurrentItem(tgt); wait()
    assert w6.btn_bm_rename.isEnabled() and w6.btn_bm_del.isEnabled()
    w6._ask_line = lambda title, label, default="": default + "（改）"
    QTest.mouseClick(w6.btn_bm_rename, Qt.LeftButton); wait()
    assert "重要ページ（改）" in [t[1] for t in w6.model.get_toc()]
    tgt = next(w6.toc_tree.topLevelItem(i) for i in range(3) if w6.toc_tree.topLevelItem(i).text(0) == "重要ページ（改）")
    w6.toc_tree.setCurrentItem(tgt); wait()
    QTest.mouseClick(w6.btn_bm_del, Qt.LeftButton); wait()
    assert len(w6.model.get_toc()) == 3 and w6.toc_tree.topLevelItemCount() == 2
    QTest.keyClick(w6, Qt.Key_Z, Qt.ControlModifier); wait()
    assert len(w6.model.get_toc()) == 4, "Undo でしおりが戻る"

    step("付箋: F3 でモード ON → クリックでメモ、ホバーで内容、右クリックで編集/削除、Undo、押印モードと排他")
    w6.goto(0); wait(100)
    w6._ask_text = lambda title, label, default="": "要確認です"
    QTest.keyClick(w6, Qt.Key_F3); wait()
    assert w6.note_mode and w6.a_note.isChecked() and w6.view.note_mode and w6.view.cursor().shape() == Qt.CrossCursor
    g = w6.view.pix_geometry(); ox, oy, pw, ph = g
    at = QPoint(int(ox + pw * 0.6), int(oy + ph * 0.3))
    QTest.mouseClick(w6.view, Qt.LeftButton, Qt.NoModifier, at); wait(150)
    notes = w6.model.notes_on_page(0)
    assert len(notes) == 1 and notes[0]["text"] == "要確認です", notes
    r = notes[0]["rect"]; pr = w6.model.doc[0].rect
    assert abs(r.x0 - pr.width * 0.6) < 3 and abs(r.y0 - pr.height * 0.3) < 3, "クリック位置に付箋"
    assert w6.note_mode, "連続して貼れるようモードは継続"
    # ホバー: 付箋の上でツールチップ、余白では出ない
    from PySide6.QtWidgets import QToolTip
    on_note = QPoint(int(ox + (r.x0 + 6) * pw / pr.width), int(oy + (r.y0 + 6) * ph / pr.height))
    mouse_move(w6.view, on_note); wait(100)
    assert "要確認です" in QToolTip.text(), QToolTip.text()
    mouse_move(w6.view, QPoint(int(ox + pw * 0.1), int(oy + ph * 0.9))); wait(700)   # hideText はフェード後に消える
    assert not QToolTip.isVisible() and QToolTip.text() == "", QToolTip.text()
    # 右クリック → 編集 / 削除（メニューを差し替えて項目を選ぶ）
    from PySide6.QtGui import QContextMenuEvent as _CME
    chosen = []
    def pick_note(menu, gpos):
        acts = {x.text(): x for x in menu.actions() if not x.isSeparator()}
        chosen.append(sorted(acts))
        for key in ("付箋を編集...", ):
            if key in acts:
                acts[key].trigger(); return
    w6._popup_menu = pick_note
    w6._ask_text = lambda title, label, default="": default + "（済）"
    QApplication.sendEvent(w6.view, _CME(_CME.Mouse, on_note, w6.view.mapToGlobal(on_note))); wait(100)
    assert "付箋を編集..." in chosen[-1] and "付箋を削除" in chosen[-1], chosen[-1]
    assert w6.model.notes_on_page(0)[0]["text"] == "要確認です（済）"
    def pick_delete(menu, gpos):
        for x in menu.actions():
            if x.text() == "付箋を削除":
                x.trigger(); return
    w6._popup_menu = pick_delete
    QApplication.sendEvent(w6.view, _CME(_CME.Mouse, on_note, w6.view.mapToGlobal(on_note))); wait(100)
    assert w6.model.notes_on_page(0) == [] and "削除" in w6.statusBar().currentMessage()
    QTest.keyClick(w6, Qt.Key_Z, Qt.ControlModifier); wait()
    assert len(w6.model.notes_on_page(0)) == 1, "Undo で付箋が戻る"
    # 余白の右クリックには「ここに付箋を追加」「このページをしおりに追加」
    w6._popup_menu = lambda menu, gpos: chosen.append(sorted(x.text() for x in menu.actions() if not x.isSeparator()))
    blank = QPoint(int(ox + pw * 0.1), int(oy + ph * 0.9))
    QApplication.sendEvent(w6.view, _CME(_CME.Mouse, blank, w6.view.mapToGlobal(blank))); wait()
    assert "ここに付箋を追加..." in chosen[-1] and "このページをしおりに追加..." in chosen[-1] and "付箋を編集..." not in chosen[-1]
    # Esc で終了、押印モードに入ると付箋モードは解除され、印鑑パネルが自動で開く
    QTest.keyClick(w6, Qt.Key_Escape); wait()
    assert not w6.note_mode and not w6.a_note.isChecked() and w6.view.cursor().shape() == Qt.ArrowCursor
    QTest.keyClick(w6, Qt.Key_F3); wait(); assert w6.note_mode
    w6.stamp_dock.hide(); wait()
    QTest.keyClick(w6, Qt.Key_F2); wait()
    assert w6.stamp_mode and not w6.note_mode, "押印モードに入ると付箋モードは解除"
    assert w6.stamp_dock.isVisible(), "押印モードに入ると印鑑パネルが自動で開く"
    QTest.keyClick(w6, Qt.Key_Escape); wait(); assert not w6.stamp_mode
    shot(w6, "note_added")

    step("表示モード: メニューで暖色/白黒反転に切替、ページ色が変わる、保存・再起動で復元、ノーマルに戻る")
    w6.mode_actions["warm"].trigger(); wait(150)
    assert w6.display_mode == "warm" and "#faf0dc" in w6.view.styleSheet()
    c = w6.view.pixmap().toImage().pixelColor(5, 5)
    assert (c.red(), c.green(), c.blue()) == (250, 240, 220), (c.red(), c.green(), c.blue())
    assert "暖色" in w6.page_label.text()
    shot(w6, "display_warm")
    w6.mode_actions["invert"].trigger(); wait(150)
    c = w6.view.pixmap().toImage().pixelColor(5, 5); assert (c.red(), c.green(), c.blue()) == (0, 0, 0)
    assert "#000000" in w6.view.styleSheet()
    shot(w6, "display_invert")
    # 保存 → 別名で保存した PDF に付箋としおりが残っている（表示モードは PDF には影響しない）
    saved = os.path.join(_TMP, "toc_saved.pdf")
    QFileDialog.getSaveFileName = staticmethod(lambda *a_, **k: (saved, ""))
    QTest.keyClick(w6, Qt.Key_S, Qt.ControlModifier | Qt.ShiftModifier); wait(100)
    _d = fitz.open(saved)
    assert [t[1] for t in _d.get_toc()] == ["第1章", "1-1", "重要ページ（改）", "第2章"] or len(_d.get_toc()) == 4
    assert [x.type[1] for x in _d[0].annots()] == ["Text"] and _d[0].annots().__next__().info["content"] == "要確認です（済）"
    px = _d[0].get_pixmap(dpi=36); assert px.pixel(1, 1) == (255, 255, 255), "保存した PDF の地色は白のまま"
    _d.close()
    assert w6.close()
    w7 = MainWindow(); w7.show(); wait(50)
    assert w7.display_mode == "invert" and w7.mode_actions["invert"].isChecked(), "表示モードが復元される"
    w7.mode_actions["normal"].trigger(); wait()
    assert w7.display_mode == "normal"
    assert w7.close()

    step("テキスト選択: ドラッグで文字を選択 → 強調表示、Ctrl+C でコピー、右クリックに「コピー」、Esc で解除")
    sel_pdf = os.path.join(_TMP, "sel.pdf")
    _d = fitz.open(); _pg = _d.new_page(width=595, height=842)
    _pg.insert_text((72, 100), "Hello World from PDF", fontsize=24)
    _pg.insert_text((72, 160), "稟議書 承認済み", fontsize=24, fontname="japan")
    _pg.insert_text((72, 220), "second line here", fontsize=24)
    _d.save(sel_pdf); _d.close()
    w8 = MainWindow(); w8.resize(1400, 900); w8.show(); wait(50)
    w8.open_file(sel_pdf); wait(150)
    words = w8.model.page_words(0)
    assert [w["text"] for w in words][:4] == ["Hello", "World", "from", "PDF"], [w["text"] for w in words]
    v = w8.view; ox, oy, pw, ph = v.pix_geometry(); pr = w8.model.doc[0].rect
    def to_widget(r, fx=0.5, fy=0.5):
        return QPoint(int(ox + (r.x0 + (r.x1 - r.x0) * fx) * pw / pr.width), int(oy + (r.y0 + (r.y1 - r.y0) * fy) * ph / pr.height))
    # "World" から "second" までドラッグ（2 行またぎ、日本語行を含む）
    start = to_widget(words[1]["rect"]); end = to_widget(words[-3]["rect"])
    QTest.mousePress(v, Qt.LeftButton, Qt.NoModifier, start); wait()
    mouse_move(v, QPoint(start.x() + 40, start.y() + 30), Qt.LeftButton); wait()
    mouse_move(v, end, Qt.LeftButton); wait()
    QTest.mouseRelease(v, Qt.LeftButton, Qt.NoModifier, end); wait(100)
    assert w8.sel_range is not None and len(v.selection_rects) >= 5, (w8.sel_range, len(v.selection_rects))
    assert w8.selected_text == "World from PDF\n稟議書 承認済み\nsecond", repr(w8.selected_text)
    assert w8.a_copy.isEnabled() and "選択中" in w8.statusBar().currentMessage()
    shot(w8, "text_selected")
    QApplication.clipboard().setText("")
    QTest.keyClick(w8, Qt.Key_C, Qt.ControlModifier); wait(100)
    assert QApplication.clipboard().text() == w8.selected_text, repr(QApplication.clipboard().text())
    assert "コピーしました" in w8.statusBar().currentMessage()
    # 右クリックメニューの先頭に「コピー」
    menu_items = []
    w8._popup_menu = lambda menu, gpos: menu_items.append([x.text() for x in menu.actions() if not x.isSeparator()])
    from PySide6.QtGui import QContextMenuEvent as _CME2
    QApplication.sendEvent(v, _CME2(_CME2.Mouse, end, v.mapToGlobal(end))); wait()
    assert menu_items[-1][0] == "コピー", menu_items[-1]
    # 余白をクリックすると選択解除、文字の上では I ビーム
    blank = QPoint(int(ox + pw * 0.5), int(oy + ph * 0.8))
    QTest.mouseClick(v, Qt.LeftButton, Qt.NoModifier, blank); wait(100)
    assert w8.selected_text == "" and not v.selection_rects and not w8.a_copy.isEnabled()
    mouse_move(v, to_widget(words[0]["rect"])); wait(100)
    assert v.cursor().shape() == Qt.IBeamCursor
    mouse_move(v, blank); wait(100)
    assert v.cursor().shape() == Qt.ArrowCursor
    # 1 単語だけの選択 → Esc で解除。押印モード中はドラッグしても選択されない
    QTest.mousePress(v, Qt.LeftButton, Qt.NoModifier, to_widget(words[0]["rect"], 0.2)); wait()
    mouse_move(v, to_widget(words[0]["rect"], 0.9), Qt.LeftButton); wait()
    QTest.mouseRelease(v, Qt.LeftButton, Qt.NoModifier, to_widget(words[0]["rect"], 0.9)); wait(100)
    assert w8.selected_text == "Hello", repr(w8.selected_text)
    QTest.keyClick(w8, Qt.Key_Escape); wait()
    assert w8.selected_text == "" and not v.selection_rects
    w8.stamp_dock_widget.list.setCurrentRow(0); w8.a_stamp.trigger(); wait()
    QTest.mousePress(v, Qt.LeftButton, Qt.NoModifier, start); mouse_move(v, end, Qt.LeftButton); QTest.mouseRelease(v, Qt.LeftButton, Qt.NoModifier, end); wait(150)
    assert w8.selected_text == "" and len(w8.model.stamps_on_page(0)) == 1, "押印モードのドラッグは押印になる"
    QTest.keyClick(w8, Qt.Key_Escape); wait()
    w8.model.modified = False; assert w8.close()

    step("注釈: 選択文字に蛍光ペン / 下線 / 取り消し線、F4 → 文字の書き込み、ドラッグ移動、右クリックで編集・色・サイズ・削除、Undo、保存")
    w9 = MainWindow(); w9.resize(1400, 900); w9.show(); wait(50)
    w9.open_file(sel_pdf); wait(150)
    words = w9.model.page_words(0)
    # 注釈を付けるたびにページビューは作り直されるので、毎回 w9.view を引き直す
    ox, oy, pw, ph = w9.view.pix_geometry(); pr = w9.model.doc[0].rect
    def to_widget9(r, fx=0.5, fy=0.5):
        ox, oy, pw, ph = w9.view.pix_geometry()
        return QPoint(int(ox + (r.x0 + (r.x1 - r.x0) * fx) * pw / pr.width), int(oy + (r.y0 + (r.y1 - r.y0) * fy) * ph / pr.height))
    assert not w9.a_highlight.isEnabled() and not w9.a_underline.isEnabled() and not w9.a_strikeout.isEnabled(), "選択なしではマーカー不可"
    w9.apply_markup("highlight"); wait()
    assert "選択" in w9.statusBar().currentMessage() and w9.model.annots_on_page(0) == []
    # "Hello World" を選んで Ctrl+Shift+H
    start = to_widget9(words[0]["rect"]); end = to_widget9(words[1]["rect"])
    QTest.mousePress(w9.view, Qt.LeftButton, Qt.NoModifier, start); mouse_move(w9.view, end, Qt.LeftButton); QTest.mouseRelease(w9.view, Qt.LeftButton, Qt.NoModifier, end); wait(100)
    assert w9.selected_text == "Hello World" and w9.a_highlight.isEnabled()
    QTest.keyClick(w9, Qt.Key_H, Qt.ControlModifier | Qt.ShiftModifier); wait(150)
    ann = w9.model.annots_on_page(0)
    assert [a["kind"] for a in ann] == ["蛍光ペン"] and ann[0]["stroke"] == (1.0, 1.0, 0.0), ann
    assert ann[0]["rect"].contains(fitz.Rect(words[0]["rect"])) and not ann[0]["movable"]
    assert w9.selected_text == "" and not w9.a_highlight.isEnabled(), "マーカー後は選択解除"
    assert "蛍光ペン" in w9.statusBar().currentMessage()
    # 右クリックメニューから下線・取り消し線（2 行目の日本語）
    picks = []
    def pick9(label):
        def f(menu, gpos):
            acts = {x.text(): x for x in menu.actions() if not x.isSeparator()}
            picks.append(sorted(acts))
            if label in acts:
                acts[label].trigger()
        return f
    from pdfmodel import merge_rects
    parts9 = merge_rects(words)             # 日本語は 1 文字ずつ選べるので、続いている文字を 1 つにまとめた枠
    jp, jp2 = parts9[4], parts9[5]
    QTest.mousePress(w9.view, Qt.LeftButton, Qt.NoModifier, to_widget9(jp, 0.1)); mouse_move(w9.view, to_widget9(jp, 0.9), Qt.LeftButton); QTest.mouseRelease(w9.view, Qt.LeftButton, Qt.NoModifier, to_widget9(jp, 0.9)); wait(100)
    assert w9.selected_text == "稟議書"
    w9._popup_menu = pick9("下線")
    QApplication.sendEvent(w9.view, _CME2(_CME2.Mouse, to_widget9(jp), w9.view.mapToGlobal(to_widget9(jp)))); wait(100)
    assert picks[-1][:4] == ["コピー", "下線", "取り消し線", "蛍光ペン"] or set(["コピー", "蛍光ペン", "下線", "取り消し線"]) <= set(picks[-1]), picks[-1]
    assert [a["kind"] for a in w9.model.annots_on_page(0)] == ["蛍光ペン", "下線"]
    QTest.mousePress(w9.view, Qt.LeftButton, Qt.NoModifier, to_widget9(jp2, 0.1)); mouse_move(w9.view, to_widget9(jp2, 0.9), Qt.LeftButton); QTest.mouseRelease(w9.view, Qt.LeftButton, Qt.NoModifier, to_widget9(jp2, 0.9)); wait(100)
    QTest.keyClick(w9, Qt.Key_K, Qt.ControlModifier | Qt.ShiftModifier); wait(150)
    assert [a["kind"] for a in w9.model.annots_on_page(0)] == ["蛍光ペン", "下線", "取り消し線"]
    # 蛍光ペンの上で右クリック: 色変更・削除。色を緑に
    hl = w9.model.annots_on_page(0)[0]
    on_hl = to_widget9(hl["rect"])
    w9._ask_color = lambda initial, title: QColor(0, 255, 0)
    w9._popup_menu = pick9("蛍光ペンの色を変更...")
    QApplication.sendEvent(w9.view, _CME2(_CME2.Mouse, on_hl, w9.view.mapToGlobal(on_hl))); wait(100)
    assert "この蛍光ペンを削除" in picks[-1] and "文字を編集..." not in picks[-1], picks[-1]
    assert w9.model.annots_on_page(0)[0]["stroke"] == (0.0, 1.0, 0.0)
    mouse_move(w9.view, on_hl); wait(100)
    assert QToolTip.text().startswith("<qt>蛍光ペン") and w9.view.cursor().shape() != Qt.SizeAllCursor, QToolTip.text()
    # 蛍光ペンはドラッグしても動かない（文字選択にもならない）
    QTest.mousePress(w9.view, Qt.LeftButton, Qt.NoModifier, on_hl); mouse_move(w9.view, QPoint(on_hl.x() + 60, on_hl.y() + 60), Qt.LeftButton); QTest.mouseRelease(w9.view, Qt.LeftButton, Qt.NoModifier, QPoint(on_hl.x() + 60, on_hl.y() + 60)); wait(100)
    assert w9.model.annots_on_page(0)[0]["rect"] == hl["rect"]
    QTest.keyClick(w9, Qt.Key_Escape); wait()
    # F4 → 書き込みリボン → 「文字」の道具 → クリックで文字を書き込む（日本語）
    w9._ask_text = lambda title, label, default="": "確認済み\n田中"
    QTest.keyClick(w9, Qt.Key_F4); wait(200)
    assert w9.ribbon.isVisible() and w9.a_write.isChecked() and w9.write_tool == "select" and not w9.text_mode
    w9.ribbon.tool_actions["text"].trigger(); wait()
    assert w9.text_mode and w9.view.text_mode and w9.view.cursor().shape() == Qt.CrossCursor
    at = QPoint(int(ox + pw * 0.55), int(oy + ph * 0.5))
    QTest.mouseClick(w9.view, Qt.LeftButton, Qt.NoModifier, at); wait(150)
    ft = [a for a in w9.model.annots_on_page(0) if a["kind"] == "文字"]
    assert len(ft) == 1 and ft[0]["text"] == "確認済み\n田中" and ft[0]["movable"] and ft[0]["fontsize"] == 12.0, ft
    assert abs(ft[0]["rect"].x0 - pr.width * 0.55) < 3 and abs(ft[0]["rect"].y0 - pr.height * 0.5) < 3
    assert w9.text_mode and w9.view.text_mode, "連続して置けるよう道具は継続"
    QTest.keyClick(w9, Qt.Key_Escape); wait()
    assert not w9.text_mode and w9.ribbon.isVisible() and w9.view.cursor().shape() == Qt.ArrowCursor, "1 回目の Esc は道具を選択に戻す"
    QTest.keyClick(w9, Qt.Key_Escape); wait()
    assert not w9.ribbon.isVisible() and not w9.a_write.isChecked(), "2 回目の Esc でリボンを閉じる"
    # 描画されている（注釈の位置に赤っぽい画素）
    pix = w9.model.render(0, 1.0); r = ft[0]["rect"]
    reds = 0
    for yy in range(int(r.y0), int(r.y1)):
        for xx in range(int(r.x0), int(r.x1)):
            cr, cg, cb = pix.pixel(xx, yy)
            if cr > 150 and cg < 100 and cb < 100:
                reds += 1
    assert reds > 20, reds
    # ホバー: ツールチップと移動カーソル。ドラッグで移動
    on_ft = to_widget9(ft[0]["rect"], 0.3, 0.5)
    mouse_move(w9.view, on_ft); wait(100)
    assert "文字: 確認済み" in QToolTip.text() and "移動" in QToolTip.text() and w9.view.cursor().shape() == Qt.SizeAllCursor, (QToolTip.text(), w9.view.cursor().shape(), w9.sel_annot, w9.view.click_mode, w9.view.draw_mode)
    dest = QPoint(on_ft.x() - 150, on_ft.y() + 80)
    QTest.mousePress(w9.view, Qt.LeftButton, Qt.NoModifier, on_ft); wait()
    mouse_move(w9.view, QPoint(on_ft.x() - 50, on_ft.y() + 20), Qt.LeftButton); wait()
    assert w9.view.move_rect is not None and w9.drag_annot is not None, "移動中は枠を表示"
    mouse_move(w9.view, dest, Qt.LeftButton); wait()
    QTest.mouseRelease(w9.view, Qt.LeftButton, Qt.NoModifier, dest); wait(150)
    ft2 = [a for a in w9.model.annots_on_page(0) if a["kind"] == "文字"][0]
    assert w9.view.move_rect is None and w9.drag_annot is None and w9.selected_text == ""
    assert abs((ft2["rect"].x0 - ft[0]["rect"].x0) - (-150) * pr.width / pw) < 3 and abs((ft2["rect"].y0 - ft[0]["rect"].y0) - 80 * pr.height / ph) < 3, (ft[0]["rect"], ft2["rect"])
    assert "移動しました" in w9.statusBar().currentMessage()
    shot(w9, "annots")
    # 右クリック: 編集 / 文字サイズ / 色 / 削除
    on_ft2 = to_widget9(ft2["rect"], 0.3, 0.5)
    w9._ask_text = lambda title, label, default="": default.replace("田中", "佐藤")
    w9._popup_menu = pick9("文字を編集...")
    QApplication.sendEvent(w9.view, _CME2(_CME2.Mouse, on_ft2, w9.view.mapToGlobal(on_ft2))); wait(100)
    assert {"文字を編集...", "文字サイズを変更...", "文字の色を変更...", "この文字を削除"} <= set(picks[-1]), picks[-1]
    assert [a for a in w9.model.annots_on_page(0) if a["kind"] == "文字"][0]["text"] == "確認済み\n佐藤"
    w9._ask_line = lambda title, label, default="": "18"
    w9._popup_menu = pick9("文字サイズを変更...")
    QApplication.sendEvent(w9.view, _CME2(_CME2.Mouse, on_ft2, w9.view.mapToGlobal(on_ft2))); wait(100)
    ft3 = [a for a in w9.model.annots_on_page(0) if a["kind"] == "文字"][0]
    assert ft3["fontsize"] == 18.0 and ft3["rect"].width > ft2["rect"].width and abs(ft3["rect"].x0 - ft2["rect"].x0) < 0.5, (ft2["rect"], ft3["rect"])
    w9._ask_color = lambda initial, title: QColor(0, 0, 255)
    w9._popup_menu = pick9("文字の色を変更...")
    QApplication.sendEvent(w9.view, _CME2(_CME2.Mouse, on_ft2, w9.view.mapToGlobal(on_ft2))); wait(100)
    assert [a for a in w9.model.annots_on_page(0) if a["kind"] == "文字"][0]["stroke"] == (0.0, 0.0, 1.0)
    w9._popup_menu = pick9("この文字を削除")
    QApplication.sendEvent(w9.view, _CME2(_CME2.Mouse, on_ft2, w9.view.mapToGlobal(on_ft2))); wait(100)
    assert [a["kind"] for a in w9.model.annots_on_page(0)] == ["蛍光ペン", "下線", "取り消し線"] and "削除" in w9.statusBar().currentMessage()
    QTest.keyClick(w9, Qt.Key_Z, Qt.ControlModifier); wait()
    assert [a["kind"] for a in w9.model.annots_on_page(0)] == ["蛍光ペン", "下線", "取り消し線", "文字"], "Undo で戻る"
    w9._popup_menu = pick9("この下線を削除")
    ul = w9.model.annots_on_page(0)[1]; on_ul = to_widget9(ul["rect"])
    QApplication.sendEvent(w9.view, _CME2(_CME2.Mouse, on_ul, w9.view.mapToGlobal(on_ul))); wait(100)
    assert [a["kind"] for a in w9.model.annots_on_page(0)] == ["蛍光ペン", "取り消し線", "文字"]
    # 保存して他のビューアで読める形（標準の注釈）になっている
    annot_out = os.path.join(_TMP, "annots.pdf")
    QFileDialog.getSaveFileName = staticmethod(lambda *a_, **k: (annot_out, ""))
    w9.a_saveas.trigger(); wait(100)
    _d = fitz.open(annot_out)
    assert [a.type[1] for a in _d[0].annots()] == ["Highlight", "StrikeOut", "FreeText"], [a.type[1] for a in _d[0].annots()]
    assert [a.info["content"] for a in _d[0].annots()][-1] == "確認済み\n佐藤"
    _d.close()
    # 開き直しても既存の注釈として編集できる（色変更）
    w9.open_file(annot_out); wait(150)
    ann = w9.model.annots_on_page(0)
    assert [a["kind"] for a in ann] == ["蛍光ペン", "取り消し線", "文字"] and ann[0]["stroke"] == (0.0, 1.0, 0.0) and ann[2]["fontsize"] == 18.0
    w9.recolor_annot(0, ann[1]["xref"]); wait()
    assert w9.model.annots_on_page(0)[1]["stroke"] == (0.0, 0.0, 1.0)
    w9.model.modified = False; assert w9.close()

    step("書き込みリボン: ペン・直線・矢印・四角・丸をドラッグで描く、色・太さ・濃さ・塗り、選択して移動・大きさ変更・Delete、文字はフォント・大きさ・背景・枠、Esc")
    w10 = MainWindow(); w10.resize(1400, 900); w10.show(); wait(50)
    assert not w10.ribbon.isVisible() and not w10.a_write.isEnabled(), "文書なしでは書き込みを開けない"
    w10.open_file(sel_pdf); wait(150)
    rb = w10.ribbon
    pr = w10.model.doc[0].rect
    def P10(fx, fy):
        ox, oy, pw, ph = w10.view.pix_geometry()
        return QPoint(int(ox + pw * fx), int(oy + ph * fy))
    def PP10(x, y):
        ox, oy, pw, ph = w10.view.pix_geometry()
        return QPoint(int(ox + x * pw / pr.width), int(oy + y * ph / pr.height))
    def dclick10(pos):
        """ダブルクリック（2 回目の押下 → その場で離す）。編集画面は、動かさずに離したときに開く。"""
        QTest.mouseDClick(w10.view, Qt.LeftButton, Qt.NoModifier, pos); wait(20)
        QTest.mouseRelease(w10.view, Qt.LeftButton, Qt.NoModifier, pos)

    def drag10(an, bn, mid=()):
        v = w10.view
        QTest.mousePress(v, Qt.LeftButton, Qt.NoModifier, an); wait(20)
        for q in mid:
            mouse_move(v, q, Qt.LeftButton); wait(10)
        mouse_move(v, bn, Qt.LeftButton); wait(20)
        QTest.mouseRelease(v, Qt.LeftButton, Qt.NoModifier, bn); wait(120)
    def annots10():
        return w10.model.annots_on_page(0)
    def kinds10():
        return [an["kind"] for an in annots10()]
    scale = w10.view.pix_geometry()[2] / pr.width
    w10.a_write.trigger(); wait(200)
    assert rb.isVisible() and w10.a_write.isChecked() and w10.write_tool == "select" and rb.context() == "shape"
    assert [rb.cb_font.itemText(i) for i in range(rb.cb_font.count())] == ["標準ゴシック", "メイリオ"], "使えるフォントだけが並ぶ"
    assert not rb.markup_actions["highlight"].isEnabled() and "書き込み" in w10.statusBar().currentMessage()
    # ペン: ドラッグ中は線の下書きが出て、離すと手書きの注釈になる。道具はそのまま
    rb.tool_actions["pen"].trigger(); wait()
    assert w10.write_tool == "pen" and w10.view.draw_mode and w10.view.cursor().shape() == Qt.CrossCursor and "ペン" in w10.statusBar().currentMessage()
    QTest.mousePress(w10.view, Qt.LeftButton, Qt.NoModifier, P10(0.2, 0.35)); wait(20)
    for q in (P10(0.25, 0.42), P10(0.3, 0.33), P10(0.35, 0.43)):
        mouse_move(w10.view, q, Qt.LeftButton); wait(10)
    assert w10.view.preview is not None and w10.view.preview["kind"] == "pen" and len(w10.view.preview["pts"]) == 4
    QTest.mouseRelease(w10.view, Qt.LeftButton, Qt.NoModifier, P10(0.4, 0.36)); wait(120)
    assert kinds10() == ["手書き"] and w10.view.preview is None and w10.write_tool == "pen" and w10.view.draw_mode
    an = annots10()[0]
    assert near(an["stroke"], (0.85, 0.10, 0.10)) and an["width"] == 2.0 and an["opacity"] == 1.0, an
    # 外枠は線の太さぶんの余白を含むので、線そのものより少し広い
    assert 0 <= pr.width * 0.2 - an["rect"].x0 < 12 and 0 <= an["rect"].x1 - pr.width * 0.4 < 12, an["rect"]
    assert w10.model.modified and "線を書きました" in w10.statusBar().currentMessage()
    QTest.mouseClick(w10.view, Qt.LeftButton, Qt.NoModifier, P10(0.8, 0.8)); wait(80)
    assert kinds10() == ["手書き"], "クリックだけでは何も書かない"
    # 色=青・太さ=太い → 矢印、直線
    rb.color_buttons[1].click(); rb.cb_width.setCurrentIndex(2); wait()
    rb.tool_actions["arrow"].trigger(); wait(); drag10(P10(0.5, 0.35), P10(0.7, 0.42))
    an = annots10()[-1]
    assert an["kind"] == "線" and an["arrow"] and near(an["stroke"], (0.10, 0.30, 0.85)) and an["width"] == 4.0, an
    rb.tool_actions["line"].trigger(); wait(); drag10(P10(0.2, 0.47), P10(0.7, 0.47))
    assert annots10()[-1]["kind"] == "線" and not annots10()[-1]["arrow"]
    # 四角（塗りなし）、丸（塗りつぶし・濃さ 50%）
    rb.tool_actions["rect"].trigger(); wait()
    QTest.mousePress(w10.view, Qt.LeftButton, Qt.NoModifier, P10(0.2, 0.52)); mouse_move(w10.view, P10(0.3, 0.56), Qt.LeftButton); wait(20)
    assert w10.view.preview["kind"] == "rect" and not w10.view.preview["fill"]
    mouse_move(w10.view, P10(0.4, 0.6), Qt.LeftButton); QTest.mouseRelease(w10.view, Qt.LeftButton, Qt.NoModifier, P10(0.4, 0.6)); wait(120)
    sq = annots10()[-1]
    assert sq["kind"] == "四角" and sq["fill"] is None and sq["resizable"], sq
    assert abs(sq["rect"].x0 - pr.width * 0.2) < 4 and abs(sq["rect"].y0 - pr.height * 0.52) < 4 and abs(sq["rect"].x1 - pr.width * 0.4) < 4 and abs(sq["rect"].y1 - pr.height * 0.6) < 4, sq["rect"]
    rb.chk_fill.setChecked(True); rb.cb_opacity.setCurrentIndex(2); wait()
    rb.tool_actions["ellipse"].trigger(); wait(); drag10(P10(0.5, 0.52), P10(0.7, 0.6))
    el = annots10()[-1]
    assert el["kind"] == "円" and near(el["fill"], (0.10, 0.30, 0.85)) and el["opacity"] == 0.5, el
    assert kinds10() == ["手書き", "線", "線", "四角", "円"]
    shot(w10, "write_ribbon")
    # Esc: 道具を「選択」に戻す（リボンは開いたまま）
    QTest.keyClick(w10, Qt.Key_Escape); wait()
    assert rb.isVisible() and w10.write_tool == "select" and not w10.view.draw_mode and w10.view.cursor().shape() != Qt.CrossCursor
    # 選択: 四角をクリック → 枠とつまみが出て、リボンは四角の見た目（塗りなし・濃さ 100%）を映す
    QTest.mouseClick(w10.view, Qt.LeftButton, Qt.NoModifier, PP10(sq["rect"].x0 + 2, sq["rect"].y0 + 10)); wait(100)
    assert w10.sel_annot == (0, sq["xref"]) and w10.view.annot_box is not None and w10.view.annot_handle and w10.a_del_annot.isEnabled()
    assert not rb.chk_fill.isChecked() and rb.cb_opacity.currentData() == 1.0 and rb.cb_width.currentData() == 4.0 and rb.context() == "shape"
    assert kinds10() == ["手書き", "線", "線", "四角", "円"] and annots10()[3]["rect"] == sq["rect"], "クリックだけでは動かない"
    # つまみ（右下の四角）をドラッグして大きさ変更
    handle = PP10(sq["rect"].x1, sq["rect"].y1)
    mouse_move(w10.view, handle); wait(60)
    assert w10.view.cursor().shape() == Qt.SizeFDiagCursor
    QTest.mousePress(w10.view, Qt.LeftButton, Qt.NoModifier, handle); mouse_move(w10.view, QPoint(handle.x() + 30, handle.y() + 20), Qt.LeftButton); wait(20)
    assert w10.view.move_rect is not None and w10._drag["kind"] == "resize"
    mouse_move(w10.view, QPoint(handle.x() + 60, handle.y() + 40), Qt.LeftButton)
    QTest.mouseRelease(w10.view, Qt.LeftButton, Qt.NoModifier, QPoint(handle.x() + 60, handle.y() + 40)); wait(120)
    sq2 = w10.model.annot_info(*w10.sel_annot)
    assert abs(sq2["rect"].width - (sq["rect"].width + 60 / scale)) < 2 and abs(sq2["rect"].height - (sq["rect"].height + 40 / scale)) < 2, (sq["rect"], sq2["rect"])
    assert abs(sq2["rect"].x0 - sq["rect"].x0) < 0.5 and "大きさ" in w10.statusBar().currentMessage() and w10.view.move_rect is None
    # 本体をドラッグして移動（選択は続く）
    grab = PP10(sq2["rect"].x0 + 3, sq2["rect"].y0 + 12)
    drag10(grab, QPoint(grab.x() - 40, grab.y() + 50))
    sq3 = w10.model.annot_info(*w10.sel_annot)
    assert abs(sq3["rect"].x0 - (sq2["rect"].x0 - 40 / scale)) < 2 and abs(sq3["rect"].y0 - (sq2["rect"].y0 + 50 / scale)) < 2 and abs(sq3["rect"].width - sq2["rect"].width) < 0.6
    assert w10.view.annot_box is not None and abs(w10.view.annot_box[0] - sq3["rect"].x0 / pr.width) < 0.001, "選択の枠は移動先に付く"
    # 選択中にリボンを変えると、その書き込みに反映される
    rb.color_buttons[3].click(); wait(100)
    assert near(w10.model.annot_info(*w10.sel_annot)["stroke"], (0.0, 0.55, 0.20))
    rb.chk_fill.setChecked(True); wait(100)
    assert near(w10.model.annot_info(*w10.sel_annot)["fill"], (0.0, 0.55, 0.20))
    rb.cb_width.setCurrentIndex(3); rb.cb_opacity.setCurrentIndex(1); wait(100)
    an = w10.model.annot_info(*w10.sel_annot); assert an["width"] == 8.0 and an["opacity"] == 0.75, an
    # 手書きも選んで移動・拡大できる
    ink = annots10()[0]
    QTest.mouseClick(w10.view, Qt.LeftButton, Qt.NoModifier, PP10(ink["rect"].x0 + ink["rect"].width / 2, ink["rect"].y0 + ink["rect"].height / 2)); wait(100)
    assert w10.sel_annot is not None and w10.model.annot_info(*w10.sel_annot)["kind"] == "手書き" and w10.view.annot_handle
    h2 = PP10(ink["rect"].x1, ink["rect"].y1)
    drag10(h2, QPoint(h2.x() + 50, h2.y() + 50))
    ink2 = w10.model.annot_info(*w10.sel_annot)
    assert ink2["kind"] == "手書き" and abs(ink2["rect"].width - (ink["rect"].width + 50 / scale)) < 2.5 and ink2["width"] == 2.0, (ink["rect"], ink2["rect"])
    # Delete キー: 書き込みを選んでいるときは、ページではなく書き込みだけを消す
    n_pages = w10.model.page_count
    QTest.keyClick(w10, Qt.Key_Delete); wait(100)
    assert "手書き" not in kinds10() and w10.model.page_count == n_pages and w10.sel_annot is None and w10.view.annot_box is None and not w10.a_del_annot.isEnabled()
    QTest.keyClick(w10, Qt.Key_Z, Qt.ControlModifier); wait(100)
    assert "手書き" in kinds10(), "Undo で戻る"
    # 文字: メイリオ・16pt・背景=黄・枠あり。文字用の設定に切り替わる
    rb.tool_actions["text"].trigger(); wait()
    assert rb.context() == "text" and w10.view.text_mode and not w10.view.draw_mode
    # 背景と枠は、最初はどちらも「なし」。枠が「なし」のあいだは、線の種類と太さは選べない
    assert rb.text_bg() is None and rb.text_border() is None and rb.btn_bg.text() == "なし" and rb.btn_border.text() == "なし"
    assert not rb.cb_border_style.isEnabled() and not rb.cb_border_width.isEnabled()
    assert rb.box_group.isVisible() and [rb.cb_border_style.itemText(i) for i in range(3)] == ["1本線", "点線", "2重線"]
    rb.cb_font.setCurrentIndex(rb.cb_font.findData("meiryo")); rb.sp_size.setValue(16)
    rb.btn_bg.choice_actions["薄い黄"].trigger(); rb.btn_border.choice_actions["赤"].trigger()
    assert rb.btn_bg.text() == "薄い黄" and near(rb.text_bg(), (1.0, 1.0, 0.8)) and rb.cb_border_style.isEnabled()
    rb.color_buttons[0].click(); wait()
    w10._ask_text = lambda title, label, default="": "確認済み 山田\n2026/11/13"
    QTest.mouseClick(w10.view, Qt.LeftButton, Qt.NoModifier, P10(0.2, 0.72)); wait(150)
    ft = [an for an in annots10() if an["kind"] == "文字"]
    assert len(ft) == 1 and ft[0]["font"] == "meiryo" and ft[0]["fontsize"] == 16.0 and near(ft[0]["fill"], (1.0, 1.0, 0.8)) and ft[0]["border"], ft
    assert near(ft[0]["stroke"], (0.85, 0.10, 0.10)) and ft[0]["text"] == "確認済み 山田\n2026/11/13" and w10.sel_annot == (0, ft[0]["xref"])
    assert abs(ft[0]["rect"].x0 - pr.width * 0.2) < 3 and abs(ft[0]["rect"].y0 - pr.height * 0.72) < 3
    pix = w10.model.render(0, 1.0); r = ft[0]["rect"]
    reds = sum(1 for yy in range(int(r.y0), int(r.y1)) for xx in range(int(r.x0), int(r.x1)) if pix.pixel(xx, yy)[0] > 150 and pix.pixel(xx, yy)[1] < 100)
    assert reds > 30, reds
    # 文字の道具のまま、書いてある文字をクリックすると、新しく増やさずに直す
    w10._ask_text = lambda title, label, default="": default + " 済"
    on_ft = PP10(r.x0 + r.width / 2, r.y0 + r.height / 2)
    QTest.mouseClick(w10.view, Qt.LeftButton, Qt.NoModifier, on_ft); wait(150)
    ft = [an for an in annots10() if an["kind"] == "文字"]
    assert len(ft) == 1 and ft[0]["text"].endswith(" 済") and ft[0]["font"] == "meiryo"
    # 文字の道具のまま、書いてある文字を押してそのままドラッグすると動かせる（押した瞬間に編集画面を開かない）
    opened = []
    w10._ask_text = lambda title, label, default="": opened.append(default) or default
    before = ft[0]["rect"]
    drag10(on_ft, QPoint(on_ft.x() + 60, on_ft.y() - 40)); wait(100)
    ft = [an for an in annots10() if an["kind"] == "文字"]
    assert not opened, "ドラッグでは編集画面を開かない"
    assert len(ft) == 1 and abs((ft[0]["rect"].x0 - before.x0) - 60 / scale) < 2 and abs((ft[0]["rect"].y0 - before.y0) + 40 / scale) < 2, (before, ft[0]["rect"])
    assert ft[0]["text"].endswith(" 済") and w10.view.text_mode, "中身はそのまま。道具も文字のまま"
    # 余白をドラッグしただけでは、文字を書く画面は開かない（クリックのときだけ開く）
    drag10(P10(0.75, 0.9), P10(0.85, 0.93)); wait(100)
    assert not opened and len([an for an in annots10() if an["kind"] == "文字"]) == 1
    QTest.keyClick(w10, Qt.Key_Z, Qt.ControlModifier); wait(100)      # 移動を戻す
    ft = [an for an in annots10() if an["kind"] == "文字"]
    assert abs(ft[0]["rect"].x0 - before.x0) < 0.5 and abs(ft[0]["rect"].y0 - before.y0) < 0.5
    # 選択の道具: 素早く 2 回押して、そのままドラッグしても動かせる（2 回目の押下で編集画面を開かない）
    rb.tool_actions["select"].trigger(); wait()
    QTest.mouseClick(w10.view, Qt.LeftButton, Qt.NoModifier, on_ft); wait(20)
    QApplication.sendEvent(w10.view, QMouseEvent(QEvent.MouseButtonDblClick, QPointF(on_ft), QPointF(w10.view.mapToGlobal(on_ft)),
                                                 Qt.LeftButton, Qt.LeftButton, Qt.NoModifier))
    to = QPoint(on_ft.x() + 50, on_ft.y() + 30)
    QApplication.sendEvent(w10.view, QMouseEvent(QEvent.MouseMove, QPointF(to), QPointF(w10.view.mapToGlobal(to)), Qt.NoButton, Qt.LeftButton, Qt.NoModifier))
    QApplication.sendEvent(w10.view, QMouseEvent(QEvent.MouseButtonRelease, QPointF(to), QPointF(w10.view.mapToGlobal(to)), Qt.LeftButton, Qt.NoButton, Qt.NoModifier))
    wait(100)
    ft = [an for an in annots10() if an["kind"] == "文字"]
    assert not opened, "2 回目の押下からのドラッグでは編集画面を開かない"
    assert abs((ft[0]["rect"].x0 - before.x0) - 50 / scale) < 2 and abs((ft[0]["rect"].y0 - before.y0) - 30 / scale) < 2, (before, ft[0]["rect"])
    QTest.keyClick(w10, Qt.Key_Z, Qt.ControlModifier); wait(100)
    # 選択の道具ではダブルクリックで直せる
    w10._ask_text = lambda title, label, default="": default.replace(" 済", " 確認")
    dclick10(on_ft); wait(150)
    ft = [an for an in annots10() if an["kind"] == "文字"]
    assert len(ft) == 1 and ft[0]["text"].endswith(" 確認"), ft
    assert w10.sel_annot == (0, ft[0]["xref"]) and rb.context() == "text", "文字を選ぶと文字用の設定が出る"
    assert rb.font_key() == "meiryo" and rb.fontsize() == 16.0 and rb.text_border()
    # 選択中の文字に、フォント・大きさ・背景・枠を適用
    rb.cb_font.setCurrentIndex(0); wait(100)
    assert w10.model.annot_info(*w10.sel_annot)["font"] == "builtin"
    rb.sp_size.setValue(20); wait(100)
    # 枠: 色・線の種類（点線 / 2 重線）・太さを、選択中の文字に適用できる
    an = w10.model.annot_info(*w10.sel_annot)
    assert an["border"] and near(an["border_color"], (0.85, 0.10, 0.10)) and an["border_style"] == "solid" and an["border_width"] == 1.0, an
    rb.btn_border.choice_actions["青"].trigger(); wait(100)
    an1 = w10.model.annot_info(*w10.sel_annot)
    assert near(an1["border_color"], (0.10, 0.30, 0.85)) and near(an1["stroke"], (0.85, 0.10, 0.10)), "枠の色は文字の色と別に選べる"
    rb.cb_border_style.setCurrentIndex(1); wait(100)
    assert w10.model.annot_info(*w10.sel_annot)["border_style"] == "dotted"
    rb.cb_border_style.setCurrentIndex(2); wait(100)
    an2 = w10.model.annot_info(*w10.sel_annot)
    assert an2["border_style"] == "double" and an2["rect"].height > an1["rect"].height, "2 重線は枠が厚くなるぶん、箱が大きくなる"
    rb.cb_border_width.setCurrentIndex(2); wait(100)
    an3 = w10.model.annot_info(*w10.sel_annot)
    assert an3["border_width"] == 2.0 and an3["rect"].height > an2["rect"].height and an3["text"] == an["text"]
    _r = an3["rect"]; _pix = w10.model.render(0, 2.0)
    blue = sum(1 for xx in range(int(_r.x0 * 2), int(_r.x1 * 2)) if _pix.pixel(xx, int(_r.y0 * 2) + 2)[2] > 150 and _pix.pixel(xx, int(_r.y0 * 2) + 2)[0] < 90)
    assert blue > _r.width, ("青い枠が描かれている", blue)
    # 背景: 一覧から選ぶ / 他の色
    rb.btn_bg.choice_actions["薄い青"].trigger(); wait(100)
    assert near(w10.model.annot_info(*w10.sel_annot)["fill"], (0.86, 0.93, 1.0))
    w10._ask_color = lambda initial, title: QColor(200, 255, 200)
    rb.btn_bg.a_other.trigger(); wait(100)
    assert near(w10.model.annot_info(*w10.sel_annot)["fill"], (200 / 255, 1.0, 200 / 255)) and rb.btn_bg.text() == "他の色"
    # 選び直すと、リボンの表示がその文字の背景・枠に合う
    w10._select_annot(None); wait(50)
    rb.btn_bg.set_color(None); rb.btn_border.set_color(None); rb.cb_border_style.setCurrentIndex(0)
    w10._select_annot(0, an3["xref"] if w10.model.annot_info(0, an3["xref"]) else w10.model.annots_on_page(0)[-1]["xref"]); wait(100)
    _ft = [x for x in annots10() if x["kind"] == "文字"][0]
    w10._select_annot(0, _ft["xref"]); wait(100)
    assert rb.text_border_style() == "double" and rb.text_border_width() == 2.0 and near(rb.text_border(), (0.10, 0.30, 0.85)) and rb.btn_bg.text() == "他の色"
    # 枠と背景を「なし」に戻す
    rb.btn_bg.choice_actions["なし"].trigger(); wait(100); rb.btn_border.choice_actions["なし"].trigger(); wait(100)
    assert not rb.cb_border_style.isEnabled()
    an = w10.model.annot_info(*w10.sel_annot)
    assert an["fontsize"] == 20.0 and an["fill"] is None and not an["border"] and an["text"].endswith(" 確認"), an
    # つまみで幅を狭めると折り返して高くなる
    h3 = PP10(an["rect"].x1, an["rect"].y1)
    drag10(h3, QPoint(h3.x() - int(an["rect"].width * scale * 0.5), h3.y()))
    bn = w10.model.annot_info(*w10.sel_annot)
    assert bn["rect"].width < an["rect"].width * 0.7 and bn["rect"].height > an["rect"].height, (an["rect"], bn["rect"])
    # 文字を空にすると消える
    w10._ask_text = lambda title, label, default="": ""
    dclick10(PP10(bn["rect"].x0 + 8, bn["rect"].y0 + 8)); wait(150)
    assert "文字" not in kinds10() and w10.sel_annot is None
    QTest.keyClick(w10, Qt.Key_Z, Qt.ControlModifier); wait(100)
    assert "文字" in kinds10()
    # マーカー: 文字を選ぶとリボンの蛍光ペンが押せる
    words = w10.model.page_words(0)
    wr = words[0]["rect"]
    drag10(PP10(wr.x0 + 2, wr.y0 + wr.height / 2), PP10(wr.x1 - 2, wr.y0 + wr.height / 2))
    assert w10.selected_text == "Hello" and rb.markup_actions["highlight"].isEnabled() and rb.markup_actions["strikeout"].isEnabled()
    rb.markup_actions["highlight"].trigger(); wait(120)
    assert "蛍光ペン" in kinds10() and w10.selected_text == "" and not rb.markup_actions["highlight"].isEnabled()
    # 押印・付箋モードとは排他
    w10.stamp_dock_widget.list.setCurrentRow(0)
    QTest.keyClick(w10, Qt.Key_F2); wait(250)
    assert w10.stamp_mode and not rb.isVisible() and not w10.a_write.isChecked(), "押印モードに入るとリボンを閉じる"
    QTest.keyClick(w10, Qt.Key_F4); wait(250)
    assert rb.isVisible() and not w10.stamp_mode and not w10.a_stamp.isChecked(), "リボンを開くと押印モードを終える"
    QTest.keyClick(w10, Qt.Key_F3); wait(100)
    assert w10.note_mode and not rb.isVisible()
    QTest.keyClick(w10, Qt.Key_F4); wait(100)
    assert rb.isVisible() and not w10.note_mode and w10.write_tool == "select"
    # 「ホーム」タブを選ぶと書き込みを終える。Esc は 2 回（道具 → タブ）
    QTest.mouseClick(w10.rib.tabs["home"], Qt.LeftButton); wait()
    assert not rb.isVisible() and not w10.a_write.isChecked() and w10.rib.current() == "home"
    w10.a_write.trigger(); wait(); rb.tool_actions["pen"].trigger(); wait()
    QTest.keyClick(w10, Qt.Key_Escape); wait()
    assert rb.isVisible() and w10.write_tool == "select"
    QTest.keyClick(w10, Qt.Key_Escape); wait()
    assert not rb.isVisible() and not w10.view.draw_mode and not w10.view.text_mode
    # リボンを閉じていても、選んで動かす・Delete で消すことはできる
    el = [an for an in annots10() if an["kind"] == "円"][0]
    c = PP10(el["rect"].x0 + el["rect"].width / 2, el["rect"].y0 + el["rect"].height / 2)
    drag10(c, QPoint(c.x() + 30, c.y()))
    scale = w10.view.pix_geometry()[2] / pr.width       # 押印モードで印鑑パネルが開いたので、表示の倍率が変わっている
    assert abs(w10.model.annot_info(*w10.sel_annot)["rect"].x0 - (el["rect"].x0 + 30 / scale)) < 2
    # 保存しても選択中の書き込みを指し続ける。開き直すと種類・フォントが残っている
    write_out = os.path.join(_TMP, "write.pdf")
    QFileDialog.getSaveFileName = staticmethod(lambda *a_, **k: (write_out, ""))
    w10.a_saveas.trigger(); wait(150)
    assert w10.model.annot_info(*w10.sel_annot)["kind"] == "円", "保存で選択が別のものに変わらない"
    _d = fitz.open(write_out); _pg = _d[0]
    assert sorted(an.type[1] for an in _pg.annots()) == ["Circle", "FreeText", "Highlight", "Ink", "Line", "Line", "Square"], sorted(an.type[1] for an in _pg.annots())
    del _pg; _d.close()
    assert os.path.getsize(write_out) < 200_000, os.path.getsize(write_out)
    w10.model.modified = False; assert w10.close()
    # 色・太さなどの設定は次回に引き継ぐ。リボンは起動時には出ない
    w11 = MainWindow(); w11.show(); wait(50)
    # （選択した書き込みの見た目をリボンに映すので、最後に映した値が引き継がれる）
    assert not w11.ribbon.isVisible() and near(w11.ribbon.color(), (0.85, 0.10, 0.10)) and w11.ribbon.fontsize() == 20.0, (w11.ribbon.color(), w11.ribbon.fontsize())
    assert os.path.isfile(os.path.join(os.environ["APPDATA"], "PdfPageEditor", "fonts.json")), "フォントの確認結果を保存している"
    w11.open_file(write_out); wait(150)
    ft = [an for an in w11.model.annots_on_page(0) if an["kind"] == "文字"][0]
    assert ft["font"] == "builtin" and ft["fontsize"] == 20.0 and ft["text"].endswith(" 確認")
    w11.a_write.trigger(); wait(200)
    assert w11.ribbon.isVisible() and w11.ribbon.font_key() == "builtin"
    w11.model.modified = False; assert w11.close()

    step("以前の版から更新: ツールバーがあった頃に保存したレイアウトが残っていても、リボンは崩れず、書き込みタブが使える")
    from PySide6.QtWidgets import QMainWindow, QToolBar
    _old = QMainWindow()
    for _name in ("mainToolBar", "writeToolBar"):       # 1.5.x までのツールバー
        _t = QToolBar(_name); _t.setObjectName(_name); _old.addToolBar(_t); _old.addToolBarBreak()
    QSettings("PdfPageEditor", "PdfPageEditor").setValue("state", _old.saveState())
    _old.deleteLater()
    for _round in range(2):     # 2 回目は、1 回目の終了時に保存されたレイアウトから
        w12 = MainWindow(); w12.resize(1400, 900); w12.show(); wait(50)
        w12.open_file(write_out); wait(150)
        assert w12.menuWidget() is w12.rib and w12.rib.geometry().top() == 0 and w12.rib.width() == w12.width()
        assert not w12.findChildren(QToolBar), "古いツールバーは作られない"
        top0 = w12.centralWidget().geometry().top()
        assert top0 >= w12.rib.height(), "ページはリボンの下から始まる"
        w12.a_write.trigger(); wait(200)
        assert w12.rib.current() == "write" and w12.ribbon.isVisible() and w12.centralWidget().geometry().top() == top0
        assert w12.ribbon.geometry().width() >= w12.ribbon.sizeHint().width(), "書き込みの道具がすべて見えている"
        w12.a_write.trigger(); wait(100)
        assert w12.rib.current() == "home" and not w12.ribbon.isVisible()
        w12.model.modified = False; assert w12.close()

    step("差し替え枠: ルール（日付・宛先・独自ルール）の枠を置く、日付は開いたとき自動で今日に、差し替え印刷で中身を入れて印刷・保存（元の PDF は変えない）")
    import datetime as _dtm
    import fields as fields_mod
    from field_ui import FillDialog, RulesDialog
    today_text = fields_mod.format_date(_dtm.date.today())
    w13 = MainWindow(); w13.resize(1400, 900); w13.show(); wait(50)
    rib13 = w13.rib
    assert list(rib13.tabs) == ["home", "write", "fill", "view", "help"] and not rib13.tabs["fill"].isEnabled(), "文書なしでは差し替えタブは選べない"
    assert not w13.a_field.isEnabled() and not w13.a_fill_print.isEnabled()
    tpl = os.path.join(_TMP, "fax_template.pdf"); make_pdf(tpl, 2, "F")
    w13.open_file(tpl); wait(150)
    QTest.mouseClick(rib13.tabs["fill"], Qt.LeftButton); wait(50)
    assert rib13.current() == "fill" and [w13.cb_rule.itemText(i) for i in range(4)] == ["日付", "宛先", "送付元", "住所"]
    v13 = w13.view; ox, oy, pw, ph = v13.pix_geometry(); pr13 = w13.model.doc[0].rect; sc13 = pw / pr13.width
    def P13(x, y):
        return QPoint(int(ox + x * sc13), int(oy + y * sc13))
    def drag13(p0, p1):
        QTest.mousePress(v13, Qt.LeftButton, Qt.NoModifier, p0); wait(20)
        mouse_move(v13, QPoint((p0.x() + p1.x()) // 2, (p0.y() + p1.y()) // 2), Qt.LeftButton); wait(10)
        mouse_move(v13, p1, Qt.LeftButton); wait(10)
        QTest.mouseRelease(v13, Qt.LeftButton, Qt.NoModifier, p1); wait(150)
    def fields13():
        return w13.model.fields()
    # 日付の枠: 「枠を置く」を押してページをクリック。今日の日付が入り、1 つ置いたら終わる
    b_field = rib13.button(w13.a_field)
    QTest.mouseClick(b_field, Qt.LeftButton); wait(50)
    assert w13.field_mode and b_field.isChecked() and v13.draw_mode and v13.cursor().shape() == Qt.CrossCursor
    assert "日付" in w13.statusBar().currentMessage()
    QTest.mouseClick(v13, Qt.LeftButton, Qt.NoModifier, P13(320, 90)); wait(150)
    fs = fields13()
    assert len(fs) == 1 and fs[0]["field"]["id"] == "date" and fs[0]["text"] == today_text, fs
    assert abs(fs[0]["rect"].x0 - 320) < 3 and abs(fs[0]["rect"].y0 - 90) < 3
    assert not w13.field_mode and not b_field.isChecked() and not v13.draw_mode and w13.sel_annot == (0, fs[0]["xref"])
    assert len(v13.field_rects) == 1, "画面には枠の目印が出る"
    assert w13.model.annot_info(0, fs[0]["xref"])["kind"] == "差し替え枠"
    # 宛先の枠: ドラッグした幅で置く。中身が決まっていないので、〔宛先〕という目印が入る
    w13.cb_rule.setCurrentIndex(w13.cb_rule.findData("to")); w13.a_field.trigger(); wait(50)
    drag13(P13(80, 200), P13(330, 215))
    to = [f for f in fields13() if f["field"]["id"] == "to"][0]
    assert to["text"] == "〔宛先〕" and abs(to["rect"].width - 250) < 6 and abs(to["rect"].x0 - 80) < 3, to
    assert len(v13.field_rects) == 2 and not w13.field_mode
    # Esc で置くのをやめる。付箋モードとは同時にならない
    w13.a_field.trigger(); wait(30); assert w13.field_mode
    QTest.keyClick(w13, Qt.Key_Escape); wait(50); assert not w13.field_mode and not w13.a_field.isChecked() and len(fields13()) == 2
    w13.a_field.trigger(); wait(30)
    QTest.keyClick(w13, Qt.Key_F3); wait(50); assert w13.note_mode and not w13.field_mode and not w13.a_field.isChecked()
    QTest.keyClick(w13, Qt.Key_F6); wait(50); assert w13.field_mode and not w13.note_mode, "F6 で枠を置く"
    QTest.keyClick(w13, Qt.Key_Escape); wait(50)
    # 置いた枠は、ふつうの書き込みと同じようにドラッグで動かせる
    c_to = P13(to["rect"].x0 + 30, to["rect"].y0 + 8)
    drag13(c_to, QPoint(c_to.x(), c_to.y() + int(40 * sc13)))
    to2 = [f for f in fields13() if f["field"]["id"] == "to"][0]
    assert abs((to2["rect"].y0 - to["rect"].y0) - 40) < 2 and abs(to2["rect"].width - to["rect"].width) < 0.5
    # ダブルクリックで、枠のルールを選び直せる（元に戻せる）
    asked13 = []
    w13._ask_choice = lambda title, label, items, current=0: (asked13.append((items[current], items)), "件名")[1]
    c_to = P13(to2["rect"].x0 + 30, to2["rect"].y0 + 8)
    QTest.mouseDClick(v13, Qt.LeftButton, Qt.NoModifier, c_to); wait(20); QTest.mouseRelease(v13, Qt.LeftButton, Qt.NoModifier, c_to); wait(150)
    assert asked13 and asked13[0][0] == "宛先" and "送付元" in asked13[0][1], asked13
    assert [f["field"]["name"] for f in fields13()] == ["日付", "件名"] and [f["text"] for f in fields13()][1] == "〔件名〕"
    QTest.keyClick(w13, Qt.Key_Z, Qt.ControlModifier); wait(100)
    assert [f["field"]["name"] for f in fields13()] == ["日付", "宛先"]
    v13 = w13.view; ox, oy, pw, ph = v13.pix_geometry()        # 元に戻すとページの表示を作り直すので、取り直す
    # 独自ルール: ルールの管理で「担当者」（決まった文字）を足して、その枠を置く
    def with_rules(change):
        def _exec(dlg):
            assert isinstance(dlg, RulesDialog), dlg
            change(dlg); dlg.accept()
            return QDialog.Accepted
        return _exec
    def add_tanto(dlg):
        n0 = dlg.list.count()
        dlg.add_rule("担当者", "fixed"); dlg.ed_value.setPlainText("外科 山田")
        assert dlg.list.count() == n0 + 1 and dlg.list.currentItem().text() == "担当者"
    _exec0 = w13._exec_dialog
    w13._exec_dialog = with_rules(add_tanto)
    QTest.mouseClick(rib13.button(w13.a_rules), Qt.LeftButton); wait(100)
    tanto = [r for r in w13.rules.rules if r.name == "担当者"][0]
    assert tanto.kind == "fixed" and tanto.value == "外科 山田" and w13.cb_rule.findData(tanto.id) >= 0
    assert os.path.isfile(os.path.join(os.environ["APPDATA"], "PdfPageEditor", "rules.json")), "ルールは設定ファイルに保存する"
    w13.cb_rule.setCurrentIndex(w13.cb_rule.findData(tanto.id)); w13.a_field.trigger(); wait(30)
    QTest.mouseClick(v13, Qt.LeftButton, Qt.NoModifier, P13(80, 330)); wait(150)
    assert [f["text"] for f in fields13() if f["field"]["id"] == tanto.id] == ["外科 山田"]
    # ルールの内容を直すと、開いている文書の枠にも反映される
    def change_tanto(dlg):
        dlg.list.setCurrentRow([r.id for r in dlg.rules].index(tanto.id)); dlg.ed_value.setPlainText("外科 佐藤")
    w13._exec_dialog = with_rules(change_tanto)
    w13.a_rules.trigger(); wait(150)
    assert [f["text"] for f in fields13() if f["field"]["id"] == tanto.id] == ["外科 佐藤"]
    # ルールを全部消そうとしても、最後の 1 つは残る。そのあとも枠を置ける
    def delete_all(dlg):
        for _ in range(dlg.list.count() + 3):
            dlg.list.setCurrentRow(0); dlg.delete_rule()
        assert dlg.list.count() == 1 and not dlg.btn_del.isEnabled()
    saved_rules = list(w13.rules.rules)
    w13._exec_dialog = with_rules(delete_all)
    w13.a_rules.trigger(); wait(150)
    assert len(w13.rules.rules) == 1 and w13.cb_rule.count() == 1 and w13.current_rule() is w13.rules.rules[0]
    w13.rules.rules = []                               # 設定ファイルを直接いじるなどして空になっていても落ちない
    assert w13.current_rule().name == "日付" and w13.cb_rule.count() == len(w13.rules.rules) > 1
    w13.a_field.trigger(); wait(30); assert w13.field_mode
    QTest.keyClick(w13, Qt.Key_Escape); wait(30)
    w13.rules.set_rules(saved_rules); w13.rules.save(); w13._fill_rule_combo()
    w13._exec_dialog = _exec0
    v13 = w13.view; ox, oy, pw, ph = v13.pix_geometry()
    assert len(v13.field_rects) == 3
    # 雛形として保存
    QFileDialog.getSaveFileName = staticmethod(lambda *args, **kw: (tpl, ""))
    w13.save(); wait(100)
    assert not w13.model.modified
    # 差し替え印刷: 入力の画面に、日付（今日）・宛先（空）・担当者（決まった文字）が並ぶ。入れた内容で保存しても、開いている文書は変わらない
    seen13 = []
    history13 = []
    def fill_with(action, to_text, tanto_text=None, pick=None):
        def _exec(dlg):
            assert isinstance(dlg, FillDialog)
            seen13.append(dict(dlg.values()))
            box = dlg.history_boxes.get(tanto.id)
            history13.append([box.itemData(i) for i in range(1, box.count())] if box is not None else None)
            assert "to" not in dlg.history_boxes and "date" not in dlg.history_boxes, "履歴は決まった文字だけ"
            dlg.set_value("to", to_text)
            if tanto_text is not None:
                dlg.set_value(tanto.id, tanto_text)
            if pick is not None:
                dlg.choose_history(tanto.id, pick)
            return action
        return _exec
    filled_path = os.path.join(_TMP, "fax_filled.pdf")
    QFileDialog.getSaveFileName = staticmethod(lambda *args, **kw: (filled_path, ""))
    w13._exec_fill_dialog = fill_with("save", "〇〇クリニック 御中\n山田 先生", "外科 鈴木")
    QTest.mouseClick(rib13.button(w13.a_fill_print), Qt.LeftButton); wait(300)
    assert seen13[-1] == {"date": today_text, "to": "", tanto.id: "外科 佐藤"}, seen13
    assert history13[-1] == ["外科 佐藤", "外科 山田"], ("決まった文字は、これまでの内容を履歴から選べる", history13)
    fm = PdfModel(); fm.open(filled_path)
    assert {a_["text"] for a_ in fm.annots_on_page(0)} >= {today_text, "〇〇クリニック 御中\n山田 先生", "外科 鈴木"}
    assert not fm.fields(), "控えの中身は、後日開いても変わらない（差し替え枠のままにしない）"
    assert fm.page_count == 2
    fm.close()
    assert "保存しました" in w13.statusBar().currentMessage() and w13.model.path == tpl
    now = {f["field"]["name"]: f["text"] for f in fields13()}
    assert now["宛先"] == "〔宛先〕" and now["担当者"] == "外科 鈴木", ("宛先は覚えない。決まった文字は直した内容を次回も使う", now)
    assert w13.rules.get(tanto.id).value == "外科 鈴木" and w13.rules.get("to").value == "" and not w13.model.modified
    # 印刷: Ctrl+P でも、枠があれば先に入力の画面が出る。やめれば印刷しない
    w13._exec_fill_dialog = lambda dlg: None
    printed13 = os.path.join(_TMP, "fax_print.pdf")
    w13._exec_print_dialog = accept_with(printed13, lambda p: None)
    QTest.keyClick(w13, Qt.Key_P, Qt.ControlModifier); wait(200)
    assert not os.path.exists(printed13)
    # 履歴から「外科 山田」（3 番目）を選び直して印刷 → それが次回からの内容になり、履歴の先頭に来る
    w13._exec_fill_dialog = fill_with("print", "△△医院 御中", pick=2)
    QTest.keyClick(w13, Qt.Key_P, Qt.ControlModifier); wait(400)
    assert os.path.exists(printed13) and printed(printed13)[0] == 2 and "2 ページを印刷しました" in w13.statusBar().currentMessage()
    assert history13[-1] == ["外科 鈴木", "外科 佐藤", "外科 山田"], history13
    assert w13.rules.get(tanto.id).value == "外科 山田" and w13.rules.get(tanto.id).history == ["外科 山田", "外科 鈴木", "外科 佐藤"]
    now = {f["field"]["name"]: f["text"] for f in fields13()}
    assert now["宛先"] == "〔宛先〕" and now["担当者"] == "外科 山田" and not w13.model.modified
    # ルールの管理でも履歴から選べる
    def pick_in_rules(dlg):
        dlg.list.setCurrentRow([r.id for r in dlg.rules].index(tanto.id))
        assert [dlg.cb_history.itemData(i) for i in range(1, dlg.cb_history.count())] == ["外科 山田", "外科 鈴木", "外科 佐藤"]
        assert dlg.history_row.isVisibleTo(dlg) or not dlg.isVisible()
        dlg.cb_history.setCurrentIndex(2); dlg._pick_history(2)
        assert dlg.ed_value.toPlainText() == "外科 鈴木"
        # 「履歴を消す」: 履歴の欄ごと消える。別のルール（履歴なし）でも欄は出ない
        other_fixed = fields_mod.Rule("tmp-fixed", "仮", "fixed", "内容あり", history=["内容あり"])
        dlg.rules.append(other_fixed); dlg._fill_list(); dlg.list.setCurrentRow(len(dlg.rules) - 1)
        assert not dlg.form.isRowVisible(dlg.history_row), "今の内容しか無い履歴は出さない"
        dlg.rules.pop(); dlg._fill_list(); dlg.list.setCurrentRow([r.id for r in dlg.rules].index(tanto.id))
        dlg.ed_value.setPlainText("外科 鈴木")
        assert dlg.form.isRowVisible(dlg.history_row)
    w13._exec_dialog = with_rules(pick_in_rules)
    w13.a_rules.trigger(); wait(150)
    w13._exec_dialog = _exec0
    assert w13.rules.get(tanto.id).value == "外科 鈴木" and w13.rules.get(tanto.id).history[0] == "外科 鈴木"
    assert {f["field"]["name"]: f["text"] for f in fields13()}["担当者"] == "外科 鈴木"
    # 枠が無い PDF では、差し替え印刷は案内だけ出す。ふつうの印刷はそのまま
    assert w13.close()
    # 日付の自動更新: 古い日付のまま保存されていた雛形を開くと、今日の日付になる（開いただけでは「変更あり」にならない）
    old = PdfModel(); old.open(tpl)
    assert old.set_field_texts({"date": "2020年1月1日"}) == 1
    old.save(); old.close()
    w14 = MainWindow(); w14.show(); wait(50)
    w14.open_file(tpl); wait(200)
    f14 = {f["field"]["name"]: f["text"] for f in w14.model.fields()}
    assert f14["日付"] == today_text and f14["担当者"] == "外科 鈴木" and f14["宛先"] == "〔宛先〕", f14
    assert not w14.model.modified and not w14.model.can_undo() and "更新しました" in w14.statusBar().currentMessage()
    assert len(w14.view.field_rects) == 3
    assert w14.close()

    step("自動アップデート: 最新なら「最新です」、新版なら更新ダイアログ、スキップは記憶、更新するとダウンロード→インストーラー起動→終了")
    import io, json
    from updater import DOWNLOAD_PREFIX
    QSettings.setDefaultFormat(QSettings.IniFormat)
    QSettings.setPath(QSettings.IniFormat, QSettings.UserScope, os.path.join(_TMP, "qsettings_upd"))
    w7 = MainWindow(); w7.show(); wait(50)
    assert w7.a_auto_update.isChecked(), "既定で起動時チェックは ON"
    assert not w7.auto_update_enabled(), "ソース実行（exe 化していない）では起動時チェックしない"
    def rel(tag):
        return lambda url: json.dumps({"tag_name": tag, "html_url": "https://github.com/hidetako/pdf-page-editor/releases/tag/" + tag, "body": "notes",
                                       "draft": False, "prerelease": False,
                                       "assets": [{"name": f"PdfPageEditor-Setup-{tag[1:]}.exe", "size": 2048,
                                                   "browser_download_url": DOWNLOAD_PREFIX + f"{tag}/PdfPageEditor-Setup-{tag[1:]}.exe"}]}).encode()
    def run_check(w, manual, fetch):
        w.check_for_update(manual=manual, fetch=fetch); w._update_thread.wait(); wait(100)
    # 最新 → 手動なら「最新です」
    run_check(w7, True, rel("v" + appmod.__version__))
    assert infos and "最新です" in infos[-1], infos[-1:]
    # 通信エラー → 自動では黙る、手動では警告
    warns = []
    QMessageBox.warning = staticmethod(lambda *a_, **k: warns.append(a_[2]) or QMessageBox.Ok)
    def offline(url): raise OSError("offline")
    run_check(w7, False, offline); assert not warns
    run_check(w7, True, offline); assert warns and "確認できませんでした" in warns[-1]
    # 新版 → ダイアログ（差し替え）で「スキップ」→ 記憶され、次回の自動チェックでは出ない
    shown = []
    def choose(label):
        def _exec(dlg):
            shown.append(dlg.windowTitle())
            for b in dlg.buttons():
                if b.text() == label:
                    b.click(); return 0
            raise AssertionError(f"ボタンが無い: {label} / {[b.text() for b in dlg.buttons()]}")
        return _exec
    w7._exec_dialog = choose("このバージョンをスキップ")
    run_check(w7, False, rel("v9.9.9"))
    assert shown == ["新しいバージョン"] and w7._settings().value("update/skip_version") == "9.9.9"
    run_check(w7, False, rel("v9.9.9")); assert len(shown) == 1, "スキップ済みの版は自動では出ない"
    run_check(w7, True, rel("v9.9.9")); assert len(shown) == 2, "手動確認ならスキップ済みでも出る"
    # 「更新する」→（exe 版相当の環境変数）ダウンロード → インストーラー起動 → 終了
    os.environ["PDFPE_UPDATE_CHECK"] = "1"
    launched = []
    w7._launch_installer = lambda path: launched.append(path)
    data = os.urandom(2048)
    class FakeResp(io.BytesIO):
        headers = {}
    w7_download = w7._download_with_progress
    w7._download_with_progress = lambda info, opener=None: w7_download(info, lambda url: FakeResp(data))
    def exec_update(dlg):
        if dlg.windowTitle() == "新しいバージョン":
            return choose("更新する")(dlg)
        # 進捗ダイアログ: ダウンロード完了（accept）まで待つ
        for _ in range(300):
            QApplication.processEvents(); QTest.qWait(10)
            if dlg.result() == 1:
                break
        return dlg.result()
    w7._exec_dialog = exec_update
    run_check(w7, False, rel("v9.9.8")); wait(200)
    assert launched and launched[0].endswith("PdfPageEditor-Setup-9.9.8.exe") and open(launched[0], "rb").read() == data
    assert not w7.isVisible(), "インストーラー起動後にアプリは終了する"
    os.remove(launched[0])
    del os.environ["PDFPE_UPDATE_CHECK"]
    # 起動時チェックの ON/OFF は設定に保存される
    w8 = MainWindow(); w8.show(); wait(50)
    w8.a_auto_update.trigger(); wait()
    assert not w8.a_auto_update.isChecked() and w8._settings().value("update/check_on_start", type=bool) is False
    assert w8.close()

    step("セキュリティ: 印影ファイルは保護、PIN 付き印鑑は PIN なしで押せない（3 回で記録）、押印・保存は記録、保存すると電子署名、改ざんは検出、設定・記録の画面")
    import secure_store
    import signing
    import security_ui
    from stamps import StampLibrary
    sec_pdf = os.path.join(_TMP, "sec.pdf")
    make_pdf(sec_pdf, 2, "S")
    w15 = MainWindow(); w15.resize(1400, 900); w15.show(); wait(50)
    lib = w15.stamp_lib
    assert lib.path.endswith("stamps.sec") and secure_store.is_protected(open(lib.path, "rb").read()), "印影は保護された形式で保存"
    w15.open_file(sec_pdf); wait(100)
    assert w15.sig_label.text() == "" and w15.sig_status == [], "署名の無い PDF"
    n_log0 = len(w15.audit.read())            # 記録はこの E2E 全体で共有なので、この段階からの件数で見る
    dock15 = w15.stamp_dock_widget
    # 編集画面で「押す前に PIN を求める」を ON → PIN 未設定なので設定画面（差し替え）→ PIN が設定される
    kaku = next(s_ for s_ in lib.stamps if s_.kind == "kaku")
    dock15.refresh(kaku.id); assert dock15.current_stamp() is kaku
    def accept_pin_on(self):
        self.cb_pin.setChecked(True); return QDialog.Accepted
    stamp_ui.StampEditDialog.exec = accept_pin_on
    dock15.ask_new_pin = lambda: "2468"
    dock15.edit_stamp(); wait()
    kaku = dock15.current_stamp()
    assert kaku.require_pin and lib.has_pin and lib.verify_pin("2468") and "PIN" in dock15.list.currentItem().text()
    assert StampLibrary(lib.path).has_pin, "PIN は保護したファイルに保存される"
    # 押印: PIN を 3 回間違えると押せず、記録に残る。正しい PIN で押せる。有効時間内は聞かれない
    asked = []
    w15._ask_pin = lambda purpose, wrong=False: asked.append((purpose, wrong)) or "0000"
    warned = []
    QMessageBox.warning = staticmethod(lambda *a_, **k: warned.append(a_[2]))
    QTest.keyClick(w15, Qt.Key_F2); wait()
    assert w15.stamp_mode
    g = w15.view.pix_geometry(); ox, oy, pw, ph = g
    QTest.mouseClick(w15.view, Qt.LeftButton, Qt.NoModifier, QPoint(int(ox + pw * 0.7), int(oy + ph * 0.2))); wait(100)
    assert len(asked) == 3 and asked[0] == ("「角印」の押印", False) and asked[2][1] is True
    assert w15.model.stamps_on_page(0) == [] and warned and "3 回" in warned[-1]
    w15._ask_pin = lambda purpose, wrong=False: asked.append("ok") or "2468"
    # 同じ位置を続けて押すとダブルクリック扱いになるので、位置を変える
    QTest.mouseClick(w15.view, Qt.LeftButton, Qt.NoModifier, QPoint(int(ox + pw * 0.6), int(oy + ph * 0.3))); wait(100)
    QTest.mouseClick(w15.view, Qt.LeftButton, Qt.NoModifier, QPoint(int(ox + pw * 0.3), int(oy + ph * 0.6))); wait(100)
    assert len(w15.model.stamps_on_page(0)) == 2 and asked.count("ok") == 1, "有効時間内の 2 回目は PIN を聞かない"
    QTest.keyClick(w15, Qt.Key_Escape); wait()
    events = [r["event"] for r in w15.audit.read()[n_log0:]]
    assert events.count("pin_failed") == 3 and events.count("stamp") == 2 and "pin_set" in events, events
    last = w15.audit.read()[-1]
    assert last["stamp"] == "角印" and last["page"] == 1 and last["pin"] is True and last["user"]
    # PIN 付き印鑑の PNG 保存・印鑑データの書き出しも PIN を求める（有効時間を切らす）
    w15._pin_ok_until = 0.0
    cancelled = []
    w15._ask_pin = lambda purpose, wrong=False: cancelled.append(purpose)
    png_out = os.path.join(_TMP, "kaku.png"); exp_out = os.path.join(_TMP, "exp_sec.json")
    QFileDialog.getSaveFileName = staticmethod(lambda *a_, **k: (png_out, ""))
    dock15.export_png(); dock15.export_json(); wait()
    assert cancelled == ["「角印」の画像保存", "印鑑データの書き出し"] and not os.path.exists(png_out), "キャンセルすると保存されない"
    # 保存: 電子署名が付き、押した印影の位置に見える署名、記録に保存が残る、ステータスに「署名: 有効」
    sec_out = os.path.join(_TMP, "sec_out.pdf")
    QFileDialog.getSaveFileName = staticmethod(lambda *a_, **k: (sec_out, ""))
    QTest.keyClick(w15, Qt.Key_S, Qt.ControlModifier | Qt.ShiftModifier); wait(300)
    assert os.path.exists(sec_out) and not w15.model.modified
    st = signing.verify_pdf(sec_out, w15.identity)
    assert len(st) == 1 and st[0].ok and st[0].trusted and st[0].reason == "押印: 角印", [x.summary() for x in st]
    assert w15.sig_label.text() == "署名: 有効" and "電子署名付き" in w15.statusBar().currentMessage()
    rec = w15.audit.read()[-1]
    assert rec["event"] == "save" and rec["signed"] and rec["stamps"] == 2 and rec["sha256"] == secure_store.file_sha256(sec_out)
    assert w15.identity.exists() and secure_store.is_protected(open(w15.identity.key_path, "rb").read()), "署名鍵は保護して保存"
    shot(w15, "signed_save")
    # 署名の確認ダイアログ
    infos15 = []
    QMessageBox.information = staticmethod(lambda *a_, **k: infos15.append(a_[2]))
    w15.a_verify.trigger(); wait()
    assert "署名は有効です" in infos15[-1] and "押印: 角印" in infos15[-1]
    # 改ざん（増分更新）して開き直す → 「署名: 変更あり」
    td = fitz.open(sec_out); td[0].insert_text((72, 500), "改ざん", fontname="japan"); td.save(sec_out, incremental=True, encryption=fitz.PDF_ENCRYPT_KEEP); td.close()
    w15.open_file(sec_out); wait(150)
    assert w15.sig_label.text() == "署名: 変更あり" and "変更があります" in w15.statusBar().currentMessage()
    w15.a_verify.trigger(); wait()
    assert "署名後に変更があります" in infos15[-1]
    # 保存し直すと、新しい署名 1 つに付け替わる（古い壊れた署名は残らない）
    QTest.keyClick(w15, Qt.Key_S, Qt.ControlModifier); wait(300)
    st = signing.verify_pdf(sec_out, w15.identity)
    assert len(st) == 1 and st[0].ok and st[0].reason == "保存" and w15.sig_label.text() == "署名: 有効"
    # セキュリティ設定: 署名 OFF・有効時間 0・署名者名を変える → 保存すると署名なし、証明書は作り直される
    def accept_security(dlg):
        if isinstance(dlg, security_ui.SecurityDialog):
            dlg.cb_sign.setChecked(False); dlg.sp_timeout.setValue(0); dlg.ed_name.setText("E2E 署名者"); dlg.ed_org.setText("E2E 病院")
            return QDialog.Accepted
        return QDialog.Rejected
    w15._exec_dialog = accept_security
    w15.a_security.trigger(); wait()
    assert w15._sec()["sign_on_save"] is False and w15._sec()["pin_timeout_min"] == 0
    assert w15.identity.info()["name"] == "E2E 署名者" and w15.identity.info()["organization"] == "E2E 病院"
    assert w15.audit.read()[-1]["event"] == "cert_renew"
    w15.model.rotate([1], 90); wait()
    QTest.keyClick(w15, Qt.Key_S, Qt.ControlModifier); wait(300)
    assert signing.verify_pdf(sec_out, w15.identity) == [] and w15.sig_label.text() == "" and not w15.audit.read()[-1]["signed"]
    # 有効時間 0 → 押すたびに PIN（回転で 2 ページ目が選ばれているので 1 ページ目に戻す）
    asked.clear()
    w15._ask_pin = lambda purpose, wrong=False: asked.append(purpose) or "2468"
    w15.goto(0); wait(100)
    g = w15.view.pix_geometry(); ox, oy, pw, ph = g
    QTest.keyClick(w15, Qt.Key_F2); wait()
    QTest.mouseClick(w15.view, Qt.LeftButton, Qt.NoModifier, QPoint(int(ox + pw * 0.5), int(oy + ph * 0.5))); wait(100)
    QTest.mouseClick(w15.view, Qt.LeftButton, Qt.NoModifier, QPoint(int(ox + pw * 0.5), int(oy + ph * 0.8))); wait(100)
    assert len(asked) == 2 and len(w15.model.stamps_on_page(0)) == 2
    QTest.keyClick(w15, Qt.Key_Escape); wait()
    # 押印の記録の画面: 行数と無傷の表示、CSV 書き出し
    dlg = security_ui.AuditLogDialog(w15, w15.audit)
    n_rec = len(w15.audit.read())
    assert dlg.table.rowCount() == n_rec and dlg.table.item(0, 1).text() == "押印" and w15.audit.verify() == (True, None)
    csv_out = os.path.join(_TMP, "log.csv")
    QFileDialog.getSaveFileName = staticmethod(lambda *a_, **k: (csv_out, ""))
    dlg._export_csv(); dlg.close()
    assert sum(1 for _ in open(csv_out, encoding="utf-8-sig")) == n_rec + 1
    # PIN の設定画面: 今の PIN が違う / 確認が一致しない / 短い → 拒否。正しければ新しい PIN
    pd = security_ui.PinSetupDialog(w15, True, verify=lib.verify_pin)
    pd.ed_cur.setText("0000"); pd.ed_new.setText("1357"); pd.ed_new2.setText("1357"); pd._accept(); assert pd.result() != QDialog.Accepted
    pd.ed_cur.setText("2468"); pd.ed_new2.setText("1358"); pd._accept(); assert pd.result() != QDialog.Accepted
    pd.ed_new.setText("13"); pd.ed_new2.setText("13"); pd._accept(); assert pd.result() != QDialog.Accepted
    pd.ed_new.setText("1357"); pd.ed_new2.setText("1357"); pd._accept(); assert pd.result() == QDialog.Accepted and pd.pin() == "1357"
    # 記録の改ざん検出
    lines15 = open(w15.audit.path, encoding="utf-8").read().splitlines()
    with open(w15.audit.path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines15[:3] + lines15[4:]) + "\n")
    assert w15.audit.verify()[0] is False
    w15.model.modified = False; assert w15.close()

    step("リンク: 文書内は行き先の高さへ移動し Alt+← で戻る。Web・メール・別の PDF は確かめてから開く。危ないリンクは開かない。押印中・書き込み中・文字の選択を邪魔しない")
    from test_links import make_doc
    link_dir = os.path.join(_TMP, "links"); os.makedirs(link_dir)
    link_pdf, other_pdf = os.path.join(link_dir, "main.pdf"), os.path.join(link_dir, "other.pdf")
    make_pdf(other_pdf, 3, "O")
    acts = ["/Dest[{2}/XYZ 0 442 0]", "/A<</S/URI/URI(https://example.com/a?b=1&c=2)>>", "/A<</S/URI/URI(mailto:a@example.com)>>",
            "/A<</S/GoToR/F(other.pdf)/D[1/Fit]>>", "/A<</S/Launch/F(calc.exe)>>", "/A<</S/GoToR/F(none.pdf)/D[0/Fit]>>",
            "/A<</S/URI/URI(javascript:alert)>>", "/A<</S/URI/URI(http://x.test/<img src=q>)>>"]
    _d = make_doc(acts)
    for k in range(len(acts)):
        _d[0].insert_text((74, 237 + k * 30), f"link{k}", fontsize=14)      # リンクの上に文字がある、ふつうの形
    _d.save(link_pdf); _d.close()
    w16 = MainWindow(); w16.resize(1400, 900); w16.show(); wait(50)
    w16.set_display_mode("normal"); w16.open_file(link_pdf); wait(150)

    def lpos(k, dx=20, page=0):
        v_ = w16.views[page]; ox_, oy_, pw_, ph_ = v_.pix_geometry(); r_ = w16.model.doc[page].rect
        return QPoint(int(ox_ + (72 + dx) * pw_ / r_.width), int(oy_ + (232 + k * 30) * ph_ / r_.height))

    def click(k):
        QTest.mouseClick(w16.views[0], Qt.LeftButton, Qt.NoModifier, lpos(k)); wait(QApplication.doubleClickInterval() + 50)

    opened, confirms = [], []
    answer = [True]
    w16._launch_url = lambda url: opened.append(url.toString()) or True

    def link_dialog(dlg):
        confirms.append(dlg.text()); shot(w16, "link_confirm")
        return QMessageBox.Open if answer[0] else QMessageBox.Cancel
    w16._exec_dialog = link_dialog
    # 乗せると手の形になり、行き先が出る。開けないリンクは禁止の形
    QTest.mouseMove(w16.views[0], lpos(0)); wait(100)
    assert w16.views[0].cursor().shape() == Qt.PointingHandCursor and "3 ページへ移動" in QToolTip.text(), QToolTip.text()
    QTest.mouseMove(w16.views[0], lpos(1)); wait(100)
    assert "b=1&amp;c=2" in QToolTip.text() and QToolTip.text().startswith("<qt>")
    QTest.mouseMove(w16.views[0], lpos(4)); wait(100)
    assert w16.views[0].cursor().shape() == Qt.ForbiddenCursor and "開けません" in QToolTip.text()
    # 文書内: 3 ページ目の上から 400pt が画面の上端に来る。文字は選択されたまま残らない
    assert not w16.a_link_back.isEnabled()
    bar = w16.scroll.verticalScrollBar(); before = bar.value()
    click(0)
    want = w16._page_top(2) + w16.views[2].height() * 400 / 842 - appmod.PAGE_GAP
    assert w16.current == 2 and abs(bar.value() - want) <= 2, (w16.current, bar.value(), want)
    assert w16.thumbs.currentRow() == 2 and w16.selected_text == "" and not w16.model.modified
    assert w16.a_link_back.isEnabled()
    QTest.keyClick(w16, Qt.Key_Left, Qt.AltModifier); wait(100)
    assert w16.current == 0 and abs(bar.value() - before) <= 2 and not w16.a_link_back.isEnabled(), (w16.current, bar.value(), before)
    # Web: 接続先を見せて確かめる。やめると開かない。「確認しない」にした接続先は次から聞かない
    answer[0] = False; click(1)
    assert len(confirms) == 1 and "接続先: example.com" in confirms[0] and "https://example.com/a?b=1&c=2" in confirms[0] and not opened
    answer[0] = True; click(1)
    assert opened == ["https://example.com/a?b=1&c=2"] and len(confirms) == 2
    def trust(dlg):
        dlg.checkBox().setChecked(True); return QMessageBox.Open
    w16._exec_dialog = trust; click(1)
    w16._exec_dialog = link_dialog; click(1)
    assert len(opened) == 3 and len(confirms) == 2, "2 回目からは確認なし"
    click(2)
    assert opened[-1] == "mailto:a@example.com" and "a@example.com" in confirms[-1]
    # HTML のタグを含む行き先は、文字のまま出す
    n_open = len(opened); answer[0] = False; click(7)
    assert "x.test" in confirms[-1] and len(opened) == n_open
    # 開けないリンクは、確認も出さず開かない
    n_conf = len(confirms); answer[0] = True
    click(4); assert "開けません" in w16.statusBar().currentMessage()
    click(6); assert len(confirms) == n_conf and len(opened) == n_open and w16.model.path == link_pdf
    # 見つからない PDF は知らせるだけ
    warned = []
    QMessageBox.warning = staticmethod(lambda *a_, **k: warned.append(a_[2]))
    click(5); assert warned and "見つかりません" in warned[-1] and w16.model.path == link_pdf
    # ドラッグは今までどおり文字の選択。ダブルクリックで 2 回開かない
    v0 = w16.views[0]
    QTest.mousePress(v0, Qt.LeftButton, Qt.NoModifier, lpos(1, 5)); wait()
    QTest.mouseMove(v0, lpos(2, 25)); wait(); QTest.mouseRelease(v0, Qt.LeftButton, Qt.NoModifier, lpos(2, 25)); wait(100)
    assert "link1" in w16.selected_text and len(opened) == n_open, w16.selected_text
    QTest.keyClick(w16, Qt.Key_Escape); wait(QApplication.doubleClickInterval() + 50)
    QTest.mouseClick(v0, Qt.LeftButton, Qt.NoModifier, lpos(1))
    QTest.mouseDClick(v0, Qt.LeftButton, Qt.NoModifier, lpos(1)); QTest.mouseRelease(v0, Qt.LeftButton, Qt.NoModifier, lpos(1)); wait(100)
    assert len(opened) == n_open + 1, "ダブルクリックしても 1 回だけ"
    n_open = len(opened); wait(QApplication.doubleClickInterval())
    # 右クリック: 開く・コピー
    menus = []
    w16._popup_menu = lambda menu, gpos: menus.append({x.text(): x for x in menu.actions() if not x.isSeparator()}) or menus[-1].get("リンク先をコピー", w16.a_undo).trigger()
    QApplication.sendEvent(v0, QContextMenuEvent(QContextMenuEvent.Mouse, lpos(1), v0.mapToGlobal(lpos(1)))); wait()
    assert "リンクを開く..." in menus[-1] and QApplication.clipboard().text() == "https://example.com/a?b=1&c=2"
    QApplication.sendEvent(v0, QContextMenuEvent(QContextMenuEvent.Mouse, lpos(0), v0.mapToGlobal(lpos(0)))); wait()
    assert "リンク先（3 ページ）へ移動" in menus[-1]
    # 押印モード・書き込みタブでは、リンクは開かず、いつもの操作になる
    w16.stamp_dock_widget.list.setCurrentRow(0); w16.a_stamp.trigger(); wait(100)
    click(1); assert len(w16.model.stamps_on_page(0)) == 1 and len(opened) == n_open
    QTest.keyClick(w16, Qt.Key_Escape); wait(50)
    w16.a_write.trigger(); wait(150); click(0); assert w16.current == 0 and len(opened) == n_open
    w16.a_write.trigger(); wait(150); click(0); assert w16.current == 2, "書き込みを終えれば、またリンクが使える"
    # 別の PDF: 確かめてから開き、指定のページへ
    w16.model.modified = False; w16.goto(0); wait(100); answer[0] = True; click(3)
    assert os.path.samefile(w16.model.path, other_pdf) and w16.current == 1 and other_pdf in confirms[-1].replace("\n", "")
    assert not w16.a_link_back.isEnabled()
    assert w16.close()

    step("監査で見つけた点: 画像から始める・日またぎの日付印・署名の上書き確認・壊れた証明書・飛び飛びの印刷・保存先の上書き確認・確認中に閉じる")
    import time as _time
    import pymupdf
    import signing
    from PySide6.QtCore import QDate
    from PySide6.QtGui import QPageRanges
    from PySide6.QtPrintSupport import QPrinter
    audit_dir = os.path.join(_TMP, "audit"); os.makedirs(audit_dir)
    real_q, real_w, real_c, real_save = QMessageBox.question, QMessageBox.warning, QMessageBox.critical, QFileDialog.getSaveFileName
    says, reply = [], [QMessageBox.No]
    QMessageBox.question = staticmethod(lambda *a_, **k: says.append(a_[2]) or reply[0])
    QMessageBox.warning = staticmethod(lambda *a_, **k: says.append(a_[2]) or QMessageBox.Ok)
    QMessageBox.critical = staticmethod(lambda *a_, **k: says.append(a_[2]) or QMessageBox.Ok)
    w17 = MainWindow(); w17.show(); wait(50)
    w17._settings().setValue("security/sign_on_save", True)
    w17.insert_files([img]); assert w17.model.page_count == 1 and not says, says       # 何も開いていない状態で画像を入れる
    w17.model.modified = False
    # 日またぎ: 自分で選んだ日付は変えず、「今日」のままだったものだけ今日に進める
    dock17 = w17.stamp_dock_widget; today17 = QDate.currentDate()
    dock17._auto_date = today17.addDays(-1); dock17.date.setDate(today17.addDays(-1)); dock17._auto_date = today17.addDays(-1)
    dock17.sync_date(); assert dock17.date.date() == today17
    dock17.date.setDate(today17.addDays(-5)); dock17._auto_date = today17.addDays(-1); dock17.settings()
    assert dock17.date.date() == today17.addDays(-5)
    dock17.date.setDate(today17)
    # ほかの人の署名がある PDF への上書きは確かめる。このアプリが付けた署名（別の PC）なら聞かない
    other17 = signing.SigningIdentity(os.path.join(audit_dir, "other")); other17.ensure("<b>取引先</b>")
    signed17 = os.path.join(audit_dir, "signed.pdf"); make_pdf(signed17, 5, "S")
    prefix17 = signing.FIELD_PREFIX
    signing.FIELD_PREFIX = "Contract"
    with open(signed17, "rb") as f_: data17 = signing.sign_pdf_bytes(f_.read(), other17)
    signing.FIELD_PREFIX = prefix17
    with open(signed17, "wb") as f_: f_.write(data17)
    w17.open_file(signed17); w17.rotate(90)
    assert w17.save() is False and "&lt;b&gt;取引先" in says[-1] and w17.model.modified, says
    with open(signed17, "rb") as f_: assert f_.read() == data17, "やめたら元のファイルは変わらない"
    reply[0] = QMessageBox.Yes; assert w17.save() and w17.sig_status[0].trusted
    n17 = len(says); w17.rotate(90); assert w17.save() and len(says) == n17
    # ほかの人の署名のあとに検証情報や注釈が足されていても（有効でなくても）、上書きの前に聞く
    st17 = w17.sig_status; w17.sig_status = [signing.SignatureStatus("Contract", "甲", "", "", "", True, True, False)]
    reply[0] = QMessageBox.No; assert not w17._confirm_lose_signature(signed17); reply[0] = QMessageBox.Yes; w17.sig_status = st17; n17 = len(says)
    # 証明書が壊れていても保存でき、作り直して署名する
    with open(w17.identity.cert_path, "w") as f_: f_.write("broken")
    w17.rotate(90); assert w17.save() and w17.sig_status[0].ok and len(says) == n17
    # 押した・取り消した・並べ替えたあとの、残っている押印の数え方
    dock17.list.setCurrentRow(0); w17._set_stamp_mode(True); w17._on_page_clicked(0, QPointF(0.5, 0.5)); w17._on_page_clicked(0, QPointF(0.3, 0.3))
    w17.undo(); w17._on_page_clicked(0, QPointF(0.3, 0.3)); assert len(w17._live_stamps()) == 2, "取り消して押し直しても 2 回とは数えない"
    w17._set_stamp_mode(False); w17.undo(); w17.model.reorder([1, 2, 3, 4, 0]); w17.refresh_thumbs(select=[0])
    assert [i_ for _r, i_, _b in w17._live_stamps()] == [4]
    assert w17.save() and w17.audit.read()[-1]["stamps"] == 1 and "押印" in w17.sig_status[0].reason
    # 押した印影は、保存しても見た目が変わらない
    k17 = PdfModel(); k17.open(signed17); px17 = [np.frombuffer(m_.render(4).samples, np.uint8).astype(int) for m_ in (w17.model, k17)]; k17.close()
    assert np.abs(px17[0] - px17[1]).max() <= 40
    # 元に戻す・やり直しで印影が消えた・戻ったことも記録する。保存のあとに取り消しても名前が残る
    w17._set_stamp_mode(True); w17._on_page_clicked(1, QPointF(0.4, 0.4)); w17._set_stamp_mode(False); w17.undo(); w17.redo()
    r17 = w17.audit.read()[-3:]; assert [x["event"] for x in r17] == ["stamp", "unstamp", "stamp"] and len({x["stamp"] for x in r17}) == 1 and r17[0]["stamp"], r17
    assert w17.save(); w17.remove_stamp(1, w17.model.stamps_on_page(1)[-1][0]); assert w17.audit.read()[-1]["stamp"] == r17[0]["stamp"]
    # 抽出したファイルにも署名し、記録に残す
    ex17 = os.path.join(audit_dir, "ex.pdf"); QFileDialog.getSaveFileName = staticmethod(lambda *a_, **k: (ex17, ""))
    w17.refresh_thumbs(select=[0]); w17.extract_selected()
    assert signing.verify_pdf(ex17, w17.identity)[0].trusted and w17.audit.read()[-1]["detail"] == "ページの抽出"
    # 別のウィンドウで PIN 付きにした印鑑は、こちらでもすぐ PIN が要る
    other_lib = appmod.StampLibrary(w17.stamp_lib.path); other_lib.stamps[0].require_pin = True; other_lib.set_pin("1234")
    real_ask = w17._ask_pin; w17._ask_pin = lambda *a_, **k: None; n_st = len(w17.model.stamps_on_page(1))
    dock17.list.setCurrentRow(0); w17._set_stamp_mode(True); w17._on_page_clicked(1, QPointF(0.6, 0.6)); w17._set_stamp_mode(False)
    assert len(w17.model.stamps_on_page(1)) == n_st; w17._ask_pin = real_ask
    other_lib.stamps[0].require_pin = False; other_lib.set_pin(None)
    # この PC に内容が無い「決まった文字」は、枠に見えている文字を使って印刷する
    w17.model.add_text_box(0, (100, 100), "〇〇病院 総務課", field={"id": "unknown", "name": "差出人", "kind": "fixed"})
    got17 = []; w17._exec_fill_dialog = lambda dlg: got17.append(dlg.values()) or None; w17.fill_print()
    assert got17 == [{"unknown": "〇〇病院 総務課"}], got17
    w17.model.modified = False
    # ---- 追加の監査（画面と操作）で見つけた点
    import shutil
    infos17, real_i17 = [], QMessageBox.information
    QMessageBox.information = staticmethod(lambda *a_, **k: infos17.append(a_[2]) or QMessageBox.Ok)
    multi17 = os.path.join(audit_dir, "multi.pdf"); d_ = pymupdf.open()
    for i in range(6): d_.new_page().insert_text((72, 100), f"M{i + 1} 甲は金1,000円を支払う", fontname="japan", fontsize=20)
    d_.set_toc([[1, f"章{i + 1}", i + 1] for i in range(6)]); d_.save(multi17); d_.close()
    w17.open_file(multi17); wait(50); th17 = w17.thumbs
    names17 = lambda: [w17.model.doc[i].get_text().split()[0] for i in range(w17.model.page_count)]
    # サムネイルのドラッグ: どこに落としても、その場所に入る
    class Drop17:
        def __init__(self, p): self.p = p
        def source(self): return th17
        def position(self): return QPointF(self.p)
        def setDropAction(self, a_): pass
        def accept(self): pass
    r17 = [th17.visualItemRect(th17.item(i)) for i in range(6)]
    th17.clearSelection(); th17.item(0).setSelected(True); th17.dropEvent(Drop17(QPoint(r17[3].left() + 4, r17[3].center().y()))); wait(50)
    assert names17() == ["M2", "M3", "M1", "M4", "M5", "M6"], names17()
    th17.clearSelection(); [th17.item(i).setSelected(True) for i in (4, 5)]; th17.dropEvent(Drop17(QPoint(r17[0].left() + 4, r17[0].center().y()))); wait(50)
    assert names17() == ["M5", "M6", "M2", "M3", "M1", "M4"] and th17.selected_indices() == [0, 1], (names17(), th17.selected_indices())
    w17.undo(); w17.undo(); wait(80); assert names17()[0] == "M1"
    # 何ページも選んだままスクロールしても、選択は残る
    th17.clearSelection(); [th17.item(i).setSelected(True) for i in (1, 3)]; w17.scroll.verticalScrollBar().setValue(w17.scroll.verticalScrollBar().maximum()); wait(80)
    assert th17.selected_indices() == [1, 3] and w17.current > 1, (th17.selected_indices(), w17.current)
    # ページを移動したすぐあとのスクロールでも、現在ページが追従する
    w17.goto(0); w17.scroll.verticalScrollBar().setValue(w17.scroll.verticalScrollBar().maximum()); wait(80); assert w17.current > 1, w17.current
    # 書き込みを選んだあとでページを選んだら、「削除」はページに効く
    w17.goto(0); x17 = w17.model.add_shape(0, "rect", (50, 200, 150, 300)); w17._select_annot(0, x17); w17._refresh_page(0)
    QTest.mouseClick(th17.viewport(), Qt.LeftButton, Qt.NoModifier, th17.visualItemRect(th17.item(3)).center()); w17.a_delete.trigger()
    assert w17.model.page_count == 5 and len(w17.model.annots_on_page(0)) == 1 and "削除しました" in w17.statusBar().currentMessage(); w17.undo()
    # 目次にいるときの Delete はしおりの削除、Enter は移動。印鑑の一覧での Delete でページは消えない
    w17.toc_dock.show(); w17.toc_tree.setFocus(); w17.toc_tree.setCurrentItem(w17.toc_tree.topLevelItem(4)); QTest.keyClick(w17.toc_tree, Qt.Key_Return); assert w17.current == 4
    QTest.keyClick(w17.toc_tree, Qt.Key_Delete); assert len(w17.model.get_toc()) == 5 and w17.model.page_count == 6
    w17.stamp_dock.show(); QTest.keyClick(w17.stamp_dock_widget.list, Qt.Key_Delete); assert w17.model.page_count == 6
    # 日本語の文の一部だけを選べる
    ws17 = w17._words(0); a17 = next(i for i, w_ in enumerate(ws17) if w_["text"] == "1,000"); pr17 = w17.model.doc[0].rect
    f17 = lambda w_: QPointF((w_["rect"].x0 + w_["rect"].x1) / 2 / pr17.width, (w_["rect"].y0 + w_["rect"].y1) / 2 / pr17.height)
    w17._on_drag_started(0, f17(ws17[a17])); w17._on_drag_moved(0, f17(ws17[a17 + 1])); w17._on_drag_finished(0, f17(ws17[a17 + 1])); assert w17.selected_text == "1,000円"
    w17.apply_markup("highlight"); assert len(w17.model.annots_on_page(0)) == 2
    # Ctrl+ホイール: 細かい値は 1 目盛りぶんたまってから。横向きのホイールでは変わらない
    w17.set_zoom(1.0); [w17._wheel_zoom(15) for _i in range(7)]; w17._wheel_zoom(0); assert w17.zoom == 1.0; w17._wheel_zoom(15); assert w17.zoom > 1.0
    # 幅に合わせる: スクロールバーの有無で幅が変わらない
    w17.resize(1400, 900); wait(50); w17.zoom_fit(); bar17 = w17.scroll.verticalScrollBar(); assert w17.views[0].width() <= w17.scroll.width() - bar17.sizeHint().width(), (w17.views[0].width(), w17.scroll.width(), w17.width(), w17.zoom, w17.fit_width)
    # ほかで書き換えられたファイルに上書きする前に聞く。開いているファイルへの抽出は断る
    QFileDialog.getSaveFileName = staticmethod(lambda *a_, **k: (multi17, "")); size17 = os.path.getsize(multi17); w17.extract_selected()
    assert "同じ名前" in says[-1] and os.path.getsize(multi17) == size17
    assert w17.save(); shutil.copy(other_pdf, multi17); os.utime(multi17, (1, 1)); w17.rotate(90)
    reply[0] = QMessageBox.No; assert not w17.save() and "書き換えられています" in says[-1]; reply[0] = QMessageBox.Yes; assert w17.save()
    # 書き出しの失敗（空き容量など）は、署名の失敗と取り違えて「署名なしで保存」にしない
    def full17(*a_, **k): raise OSError(28, "No space left on device")
    w17.rotate(90); w17.model.save = full17; n17 = len(says); assert not w17.save() and "空き容量" in says[-1] and len(says) == n17 + 1 and w17.model.modified
    del w17.model.save; assert w17.save()
    # 管理者用のパスワードで開いた PDF: 閲覧用のパスワードが使えなくなることを、保存の前に 1 回だけ確かめる
    own17 = os.path.join(audit_dir, "own.pdf"); d_ = pymupdf.open(); d_.new_page(); d_.save(own17, encryption=pymupdf.PDF_ENCRYPT_AES_256, user_pw="u", owner_pw="o"); d_.close()
    ask17 = w17._ask_password; w17._ask_password = lambda *a_, **k: "o"; w17.open_file(own17); w17.rotate(90)
    reply[0] = QMessageBox.No; assert not w17.save() and "閲覧用のパスワード" in says[-1]; reply[0] = QMessageBox.Yes; assert w17.save()
    n17 = len(says); w17.rotate(90); assert w17.save() and len(says) == n17
    w17.open_file(multi17); w17._ask_password = ask17
    # パスワードは 2 回聞いて、違えば入れ直し
    answers17 = ["abc", "abd", "abc", "abc"]; w17._ask_hidden = lambda *a_: answers17.pop(0); w17.set_password_dialog()
    assert w17.model.password == "abc" and not answers17; w17.model.set_password(None)
    # Windows の終了のとき、保存していない変更があれば確かめる
    class Session17:
        canceled = False
        def allowsInteraction(self): return True
        def cancel(self): self.canceled = True
        def release(self): pass
    w17.model.modified = True; ses17 = Session17(); reply[0] = QMessageBox.Cancel; w17.on_session_end(ses17); assert ses17.canceled
    ses17 = Session17(); reply[0] = QMessageBox.Discard; w17.on_session_end(ses17); assert not ses17.canceled; reply[0] = QMessageBox.Yes
    # 印鑑が無い・PDF が無いときの押印モードは、理由を出す
    row17 = dock17.list.currentRow(); dock17.list.setCurrentRow(-1); w17._set_stamp_mode(True)
    assert not w17.stamp_mode and "印鑑が選ばれていません" in w17.statusBar().currentMessage(); dock17.list.setCurrentRow(max(0, row17))
    # この PC に無い字は、書いたときに知らせる
    w17._ask_text = lambda *a_: "𠮷田"; w17.add_text_at(0, (60, 400)); assert "𠮷" in infos17[-1]
    # 付箋は紙に出ない（画面には出る）
    d_ = pymupdf.open(); d_.new_page(); note17 = os.path.join(audit_dir, "note.pdf"); d_.save(note17); d_.close()
    w17.model.modified = False; w17.open_file(note17); w17.model.add_note(0, (100, 100), "院内メモ"); w17.refresh_thumbs(); out17 = os.path.join(audit_dir, "note_print.pdf")
    pr17 = QPrinter(QPrinter.HighResolution); pr17.setOutputFormat(QPrinter.PdfFormat); pr17.setOutputFileName(out17); w17.print_pages(pr17, [0])
    d_ = pymupdf.open(out17); assert d_[0].get_pixmap().is_unicolor and not w17.model.doc[0].get_pixmap().is_unicolor; d_.close()
    w17.model.modified = False; w17.open_file(multi17)
    # 印刷の中止
    class Prog17:
        def __init__(self, *a_): self.n = 0
        def setValue(self, k): self.n = k
        def wasCanceled(self): return self.n >= 1
        def isVisible(self): return False
        def __getattr__(self, _n): return lambda *a_: None
    real_prog, appmod.QProgressDialog = appmod.QProgressDialog, Prog17
    pr17 = QPrinter(QPrinter.HighResolution); pr17.setOutputFormat(QPrinter.PdfFormat); pr17.setOutputFileName(os.path.join(audit_dir, "stop.pdf"))
    w17.print_pages(pr17, [0, 1, 2]); appmod.QProgressDialog = real_prog; assert w17._print_canceled
    # 開けないものを先に落としても、次の PDF は「挿入」ではなく「開く」。壊れた画像が混じっても残りは入る
    w17.model.close(); w17.refresh_thumbs()
    def drop17(*ps):
        md = QMimeData(); md.setUrls([QUrl.fromLocalFile(p_) for p_ in ps]); w17.dropEvent(QDropEvent(QPointF(5, 5), Qt.CopyAction, md, Qt.LeftButton, Qt.NoModifier)); wait(30)
    junk17 = os.path.join(audit_dir, "j.png"); docx17 = os.path.join(audit_dir, "a.docx")
    for p_ in (junk17, docx17):
        with open(p_, "w") as f_: f_.write("junk")
    drop17(docx17); assert w17.model.doc is None and "a.docx" in infos17[-1]
    drop17(junk17); assert w17.model.doc is None and "j.png" in says[-1] and "開けません" in says[-1]
    drop17(multi17); assert w17.model.path == multi17; drop17(junk17, other_pdf); assert w17.model.page_count > 6; w17.undo(); assert w17.model.page_count == 6
    w17.model.modified = False
    # エラーは、何をすればよいか分かる文で
    assert "Acrobat" in appmod.friendly_error(PermissionError(13, "x", "a.pdf")) and "見つかりません" in appmod.friendly_error(FileNotFoundError(2, "x"))
    assert "空き容量" in appmod.friendly_error(OSError(28, "x")) and appmod.load_japanese(app)
    QMessageBox.information = real_i17
    # 印刷のページ範囲 1,3
    out17 = os.path.join(audit_dir, "print.pdf"); pr17 = QPrinter(QPrinter.HighResolution)
    pr17.setOutputFormat(QPrinter.PdfFormat); pr17.setOutputFileName(out17); w17.print_pages(pr17, [1])
    d_ = pymupdf.open(out17); box17 = d_[0].get_image_info()[0]["bbox"]; paper17 = d_[0].rect; d_.close()
    assert abs(box17[0] - (paper17.width - box17[2])) < 2 and abs(box17[1] - (paper17.height - box17[3])) < 2, ("用紙の中央に収まる", box17, paper17)
    pr17 = QPrinter(); pr17.setPrintRange(QPrinter.PageRange); pr17.setPageRanges(QPageRanges.fromString("1,3"))
    assert w17._print_page_list(pr17) == [0, 2]
    # .pdf を補った名前のファイルが既にあれば、上書きする前に聞く
    QFileDialog.getSaveFileName = staticmethod(lambda *a_, **k: (other_pdf[:-4], ""))
    reply[0] = QMessageBox.No; assert w17.save_as() is False and "既にあります" in says[-1]
    # 大きな図面を拡大しても、描く画像の大きさには上限がある（見た目の大きさは変わらない）
    big17 = os.path.join(audit_dir, "big.pdf"); d_ = pymupdf.open(); d_.new_page(width=2384, height=3370); d_.save(big17); d_.close()
    w17.open_file(big17); w17.set_zoom(3.0); wait(50); pm17 = w17.views[0].pixmap()
    assert pm17.width() * pm17.height() <= appmod.MAX_VIEW_PIXELS * 1.01
    assert abs(w17.views[0].pix_geometry()[2] - w17.views[0].width()) <= 2
    # 差し替え枠の名前（外から来た PDF のもの）を HTML として扱わない
    from PySide6.QtWidgets import QLabel
    import fields as fields17
    dlg17 = appmod.FillDialog([(fields17.rule_from_spec({"id": "z", "name": "<img src=q>", "kind": "ask"}), "")])
    assert not any("<img" in l_.text() for l_ in dlg17.findChildren(QLabel))
    # 受け止められなかったエラーは画面に出す（同じものを続けては出さない）
    hook17 = sys.excepthook; appmod.install_error_dialog(w17); n17 = len(says)
    for _i in range(3): sys.excepthook(ValueError, ValueError("<b>壊れた PDF</b>"), None)
    sys.excepthook = hook17; assert len(says) == n17 + 1 and "&lt;b&gt;壊れた PDF" in says[-1]
    # 更新の確認の途中で閉じても、待たされず、異常終了しない
    w17.check_for_update(fetch=lambda u_: _time.sleep(1.5) or b"{}"); t17 = _time.time()
    assert w17._update_thread.isRunning() and w17.close() and _time.time() - t17 < 1.0
    w17.deleteLater(); wait(1800)
    QMessageBox.question, QMessageBox.warning, QMessageBox.critical, QFileDialog.getSaveFileName = real_q, real_w, real_c, real_save

    step("変更なしで開き直し: 確認ダイアログは出ない")
    asked = []
    QMessageBox.question = staticmethod(lambda *a_, **k: asked.append(1) or QMessageBox.Cancel)
    win3 = MainWindow(); win3.show(); wait(50)
    win3.open_file(a); win3.open_file(b)
    assert not asked and os.path.samefile(win3.model.path, b)
    assert win3.close()

    print(f"GUI E2E: {_step[0]} steps passed  (tmp={_TMP})")


if __name__ == "__main__":
    main()
