"""印鑑のセキュリティに関する画面: セキュリティ設定、PIN の入力・設定、押印の記録、署名の状態。"""
from __future__ import annotations

import csv
import os

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (QCheckBox, QDialog, QDialogButtonBox, QFileDialog, QFormLayout, QGroupBox, QHBoxLayout,
                               QHeaderView, QInputDialog, QLabel, QLineEdit, QMessageBox, QPushButton, QSpinBox,
                               QTableWidget, QTableWidgetItem, QVBoxLayout)

import secure_store

EVENT_LABELS = {
    "stamp": "押印", "unstamp": "押印の取り消し", "save": "保存", "export": "印鑑データの書き出し",
    "export_png": "印影の画像保存", "pin_failed": "PIN の誤り", "pin_set": "PIN の設定", "pin_cleared": "PIN の解除",
    "cert_renew": "署名用証明書の作成", "stamp_edit": "印鑑の変更", "stamp_delete": "印鑑の削除",
}


def ask_pin(parent, purpose: str, wrong: bool = False) -> str | None:
    """PIN の入力。キャンセルなら None。"""
    head = "PIN が違います。\n" if wrong else ""
    text, ok = QInputDialog.getText(parent, "PIN の確認", f"{head}{purpose}には PIN が必要です。\nPIN:", QLineEdit.Password)
    return text if ok else None


class PinSetupDialog(QDialog):
    """PIN の新規設定・変更。設定済みなら今の PIN も求める。"""

    def __init__(self, parent, has_pin: bool, verify=None, on_fail=None):
        super().__init__(parent)
        self.on_fail = on_fail          # 今の PIN を間違えたときに呼ぶ（記録用）
        self._fails = 0
        self.setWindowTitle("PIN の設定" if not has_pin else "PIN の変更")
        self.verify = verify
        self.has_pin = has_pin
        form = QFormLayout(self)
        note = QLabel("PIN は「押す前に PIN を求める」印鑑を押すとき、印鑑データを書き出すとき、その印鑑を編集・削除するときに必要です。\n"
                      f"{secure_store.PIN_MIN_LEN} 文字以上。忘れると PIN 付きの印鑑は使えなくなります。")
        note.setWordWrap(True)
        form.addRow(note)
        self.ed_cur = QLineEdit(); self.ed_cur.setEchoMode(QLineEdit.Password)
        if has_pin:
            form.addRow("今の PIN", self.ed_cur)
        self.ed_new = QLineEdit(); self.ed_new.setEchoMode(QLineEdit.Password)
        self.ed_new2 = QLineEdit(); self.ed_new2.setEchoMode(QLineEdit.Password)
        form.addRow("新しい PIN", self.ed_new)
        form.addRow("新しい PIN（確認）", self.ed_new2)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._accept); buttons.rejected.connect(self.reject)
        form.addRow(buttons)

    def _accept(self):
        if self.has_pin and self.verify is not None and not self.verify(self.ed_cur.text()):
            self._fails += 1
            if self.on_fail is not None:
                self.on_fail()
            if self._fails >= 3:
                QMessageBox.warning(self, "PIN", "PIN を 3 回間違えました。操作を取りやめます（記録に残ります）。")
                self.reject()
                return
            QMessageBox.warning(self, "PIN", "今の PIN が違います。")
            return
        new = self.ed_new.text()
        err = secure_store.check_pin_format(new)
        if err:
            QMessageBox.warning(self, "PIN", err)
            return
        if new != self.ed_new2.text():
            QMessageBox.warning(self, "PIN", "新しい PIN が確認と一致しません。")
            return
        self.accept()

    def pin(self) -> str:
        return self.ed_new.text()


class SecurityDialog(QDialog):
    """セキュリティ設定。値は result() で返し、保存は呼び出し側が行う。"""

    def __init__(self, parent, lib, identity, settings: dict, audit, protect_method: str):
        super().__init__(parent)
        self.setWindowTitle("印鑑と署名のセキュリティ")
        self.lib = lib
        self.identity = identity
        self.audit = audit
        self.pin_changed: str | None = None      # "set" / "cleared" / None
        self.cert_regenerate = False
        root = QVBoxLayout(self)

        box = QGroupBox("保存時の電子署名")
        form = QFormLayout(box)
        self.cb_sign = QCheckBox("保存するとき PDF に電子署名を付ける（署名後に変更されると分かる）")
        self.cb_sign.setChecked(bool(settings.get("sign_on_save", True)))
        self.cb_sign.setToolTip("保存のたびに、この PC の証明書で PDF に署名します。Acrobat などで開くと署名パネルに表示され、"
                                "署名後に内容が変えられていれば警告が出ます。古い署名は保存のたびに付け直します")
        form.addRow(self.cb_sign)
        info = identity.info() if identity.exists() else {}
        self.ed_name = QLineEdit(info.get("name") or settings.get("signer_name") or secure_store.user_name())
        self.ed_name.setToolTip("署名に記録される名前（証明書の名前）。変えると証明書を作り直します")
        form.addRow("署名者名", self.ed_name)
        self.ed_org = QLineEdit(info.get("organization") or settings.get("signer_org") or "")
        self.ed_org.setToolTip("病院名・法人名など（証明書の組織名）")
        form.addRow("組織", self.ed_org)
        if info:
            cert_text = f"自己署名証明書  有効期限 {info['not_after']}  指紋 {info['fingerprint'][:16]}…"
        else:
            cert_text = "証明書はまだありません（最初の署名時に自動で作ります）"
        self.lbl_cert = QLabel(cert_text)
        self.lbl_cert.setWordWrap(True)
        form.addRow("証明書", self.lbl_cert)
        self.btn_cert = QPushButton("証明書を作り直す")
        self.btn_cert.setToolTip("新しい鍵と証明書を作る。以前の署名は「別の証明書」として表示されるようになります")
        self.btn_cert.clicked.connect(self._regenerate)
        form.addRow("", self.btn_cert)
        note = QLabel("自己署名のため、院内で「署名後に書き換えられていない」ことを確かめる用途向けです。"
                      "院外の相手への証明力（電子署名法の推定）はありません。")
        note.setWordWrap(True)
        note.setStyleSheet("color:#666;")
        form.addRow(note)
        root.addWidget(box)

        box = QGroupBox("押印の PIN")
        form = QFormLayout(box)
        self.lbl_pin = QLabel()
        form.addRow("状態", self.lbl_pin)
        hl = QHBoxLayout()
        self.btn_pin_set = QPushButton("PIN を設定・変更...")
        self.btn_pin_set.clicked.connect(self._set_pin)
        self.btn_pin_clear = QPushButton("PIN を解除...")
        self.btn_pin_clear.clicked.connect(self._clear_pin)
        hl.addWidget(self.btn_pin_set); hl.addWidget(self.btn_pin_clear); hl.addStretch()
        form.addRow("", hl)
        self.sp_timeout = QSpinBox(); self.sp_timeout.setRange(0, 120); self.sp_timeout.setSuffix(" 分")
        self.sp_timeout.setSpecialValueText("毎回")
        self.sp_timeout.setValue(int(settings.get("pin_timeout_min", 5)))
        self.sp_timeout.setToolTip("一度 PIN を入れたあと、この時間は続けて押せる。0 なら毎回求める")
        form.addRow("PIN の有効時間", self.sp_timeout)
        note = QLabel("印鑑ごとの「押す前に PIN を求める」（印鑑の編集画面）を ON にした印鑑に効きます。角印・代表者印など、"
                      "勝手に押されては困る印鑑に設定してください。")
        note.setWordWrap(True)
        note.setStyleSheet("color:#666;")
        form.addRow(note)
        root.addWidget(box)

        box = QGroupBox("記録と保管")
        form = QFormLayout(box)
        ok, bad = audit.verify() if audit is not None else (True, None)
        n = len(audit.read()) if audit is not None else 0
        state = f"{n} 件。" + ("つながりに矛盾はありません" if ok else f"{bad} 行目から整合しません（書き換えか削除の跡）")
        self.lbl_log = QLabel(state)
        form.addRow("押印の記録", self.lbl_log)
        self.btn_log = QPushButton("記録を見る...")
        self.btn_log.clicked.connect(lambda: AuditLogDialog(self, audit).exec())
        form.addRow("", self.btn_log)
        how = ("Windows のログインユーザーに紐づく暗号化（DPAPI）" if protect_method == "dpapi"
               else "設定フォルダの鍵ファイルによる暗号化（この OS では DPAPI は使えません）")
        lbl = QLabel(f"印影と署名鍵は {how} で保存しています。別の PC に印鑑を移すには「エクスポート」を使ってください。")
        lbl.setWordWrap(True)
        form.addRow(lbl)
        root.addWidget(box)

        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept); buttons.rejected.connect(self.reject)
        root.addWidget(buttons)
        self._refresh_pin_state()

    def _refresh_pin_state(self):
        n = len(self.lib.pin_stamps())
        if self.lib.has_pin:
            self.lbl_pin.setText(f"設定済み（PIN を求める印鑑: {n} 個）")
        else:
            self.lbl_pin.setText("未設定" + ("（PIN を求める印鑑があります。設定してください）" if n else ""))
        self.btn_pin_clear.setEnabled(self.lib.has_pin)

    def _failed(self, purpose: str):
        if self.audit is not None:
            self.audit.append("pin_failed", purpose=purpose)

    def _set_pin(self):
        self.lib.reload_if_changed()            # 別のウィンドウで PIN が設定・変更されているかもしれない
        had = self.lib.has_pin
        dlg = PinSetupDialog(self, had, verify=self.lib.verify_pin, on_fail=lambda: self._failed("PIN の変更"))
        if dlg.exec() == QDialog.Accepted:
            if self.lib.reload_if_changed() and self.lib.has_pin and (not had or not self.lib.verify_pin(dlg.ed_cur.text())):
                QMessageBox.warning(self, "PIN", "別のウィンドウで PIN が変えられました。もう一度やり直してください。")
                self._refresh_pin_state()
                return
            self.lib.set_pin(dlg.pin())
            self.pin_changed = "set"
            if self.audit is not None:
                self.audit.append("pin_set")
            self._refresh_pin_state()

    def _clear_pin(self):
        self.lib.reload_if_changed()
        for attempt in range(3):
            pin = ask_pin(self, "PIN の解除", wrong=attempt > 0)
            if pin is None:
                return
            if self.lib.verify_pin(pin):
                break
            self._failed("PIN の解除")
        else:
            QMessageBox.warning(self, "PIN", "PIN を 3 回間違えました。操作を取りやめます（記録に残ります）。")
            return
        if self.lib.pin_stamps():
            if QMessageBox.question(self, "PIN の解除", "PIN を求める印鑑がありますが、解除しますか？（その印鑑は PIN なしで押せるようになります）") != QMessageBox.Yes:
                return
            for s in self.lib.pin_stamps():
                s.require_pin = False
        self.lib.set_pin(None)
        self.pin_changed = "cleared"
        if self.audit is not None:
            self.audit.append("pin_cleared")
        self._refresh_pin_state()

    def _regenerate(self):
        if QMessageBox.question(self, "証明書を作り直す", "新しい鍵と証明書を作ります。以前に署名した PDF は「別の証明書による署名」として表示されるようになります。よろしいですか？") == QMessageBox.Yes:
            self.cert_regenerate = True
            self.lbl_cert.setText("OK を押すと作り直します")

    def result_values(self) -> dict:
        return {
            "sign_on_save": self.cb_sign.isChecked(),
            "signer_name": self.ed_name.text().strip(),
            "signer_org": self.ed_org.text().strip(),
            "pin_timeout_min": self.sp_timeout.value(),
            "cert_regenerate": self.cert_regenerate,
        }


class AuditLogDialog(QDialog):
    """押印・保存・PIN の記録を一覧にする。"""

    COLS = ("日時", "操作", "内容", "ファイル", "ページ", "ユーザー")

    def __init__(self, parent, audit):
        super().__init__(parent)
        self.setWindowTitle("押印の記録")
        self.resize(900, 480)
        self.audit = audit
        root = QVBoxLayout(self)
        records = audit.read() if audit is not None else []
        ok, bad = audit.verify() if audit is not None else (True, None)
        head = QLabel(f"{len(records)} 件。" + ("記録のつながりに矛盾はありません（途中の行の書き換え・削除があれば分かります。末尾の行やファイルごと消された場合は分かりません）"
                                              if ok else f"{bad} 行目から整合しません。記録が書き換えられたか、一部が削除されています"))
        head.setWordWrap(True)
        root.addWidget(head)
        self.table = QTableWidget(len(records), len(self.COLS))
        self.table.setHorizontalHeaderLabels(self.COLS)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        for row, rec in enumerate(reversed(records)):
            vals = self.row_values(rec)
            for col, v in enumerate(vals):
                self.table.setItem(row, col, QTableWidgetItem(v))
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.Stretch)
        self.table.resizeColumnsToContents()
        root.addWidget(self.table, 1)
        hl = QHBoxLayout()
        btn_csv = QPushButton("CSV に書き出す...")
        btn_csv.clicked.connect(self._export_csv)
        hl.addWidget(btn_csv)
        if audit is not None:
            lbl = QLabel(audit.path)
            lbl.setStyleSheet("color:#666;")
            hl.addWidget(lbl, 1)
        close = QPushButton("閉じる")
        close.clicked.connect(self.accept)
        hl.addWidget(close)
        root.addLayout(hl)

    @staticmethod
    def row_values(rec: dict) -> list[str]:
        ev = rec.get("event", "")
        detail = ""
        if ev in ("stamp", "unstamp"):
            detail = rec.get("stamp", "")
            if rec.get("pin"):
                detail += "（PIN 確認済み）"
            if rec.get("detail"):
                detail += f"（{rec['detail']}）"
        elif ev == "save":
            detail = (f"{rec['detail']}: " if rec.get("detail") else "") + ("電子署名あり" if rec.get("signed") else "署名なし")
            if rec.get("stamps"):
                detail += f"、この回の押印 {rec['stamps']} 件"
            if rec.get("sha256"):
                detail += f"、SHA-256 {rec['sha256'][:12]}…"
        elif ev == "pin_failed":
            detail = rec.get("purpose", "")
        elif ev in ("export", "export_png", "stamp_edit", "stamp_delete"):
            detail = rec.get("stamp", "") or rec.get("detail", "")
        elif ev == "cert_renew":
            detail = rec.get("name", "")
        elif ev == "(壊れた行)":
            detail = rec.get("raw", "")[:80]
        page = rec.get("page")
        return [str(rec.get("ts", ""))[:19].replace("T", " "), EVENT_LABELS.get(ev, ev), detail,
                os.path.basename(str(rec.get("file", ""))) if rec.get("file") else "", str(page) if page else "",
                str(rec.get("user", ""))]

    def _export_csv(self):
        path, _ = QFileDialog.getSaveFileName(self, "記録を CSV に書き出す", "stamp_log.csv", "CSV (*.csv)")
        if not path:
            return
        try:
            with open(path, "w", encoding="utf-8-sig", newline="") as f:
                w = csv.writer(f)
                w.writerow(self.COLS)
                for rec in self.audit.read():
                    w.writerow([csv_cell(v) for v in self.row_values(rec)])
        except OSError as e:
            QMessageBox.warning(self, "CSV に書き出す", f"書き出せませんでした（Excel で開いているときは閉じてください）。\n{e}")


def csv_cell(text: str) -> str:
    """Excel が数式として実行しないようにする（ファイル名は外から届いた PDF のもので、= などで始まることがある）。"""
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def signature_report(statuses: list, file_name: str) -> str:
    if not statuses:
        return f"{file_name}\n\n電子署名はありません。"
    lines = [file_name, ""]
    for i, s in enumerate(statuses, 1):
        who = s.signer + (f"（{s.organization}）" if s.organization else "")
        lines.append(f"署名 {i}: {s.summary()}")
        lines.append(f"  署名者: {who or '不明'}")
        lines.append(f"  日時: {s.signed_at or '不明'}")
        if s.reason:
            lines.append(f"  理由: {s.reason}")
        lines.append("")
    return "\n".join(lines).rstrip()
