"""配布用 exe の自己診断（CI 用、Qt 非依存）。

PyInstaller でまとめた exe の中でも、書き込み機能（手書き・図形・埋め込みフォントの文字）と保存、
自動アップデートの通信の準備（接続先の証明書を Windows のしくみで確かめられるか）が動くかを確かめる。
`PdfPageEditor.exe --selftest 記録ファイル` で実行する。画面は出さず、結果を記録ファイルに書いて終了コードで知らせる
（0 = 成功、1 = 失敗）。配布版は画面付きのアプリで標準出力が無いので、ファイルに書く。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import traceback


def run(log_path: str | None = None) -> int:
    lines: list[str] = []
    code = 1
    tmp = tempfile.mkdtemp(prefix="pdfpe_selftest_")
    try:
        import pymupdf as fitz

        import fonts
        from pdfmodel import PdfModel

        lines.append(f"PyMuPDF {fitz.VersionBind}")
        src = os.path.join(tmp, "in.pdf")
        d = fitz.open()
        page = d.new_page(width=595, height=842)
        page.insert_text((72, 100), "selftest", fontsize=20)
        del page
        d.save(src)
        d.close()

        m = PdfModel()
        m.open(src)
        m.add_ink(0, [[(100, 150), (150, 190), (200, 160)]])
        m.add_line(0, (100, 220), (200, 260), arrow=True)
        m.add_shape(0, "rect", (100, 280, 200, 320))
        m.add_shape(0, "ellipse", (220, 280, 320, 320), fill=(1, 1, 0.6))
        available = fonts.available_fonts(refresh=True)
        lines.append("fonts: " + ", ".join(label for _key, label in available))
        y = 360.0
        for key, label in available:
            # 背景と枠（2 重線）も付けて、まとめた exe の中で描けるか確かめる
            x = m.add_text_box(0, (72, y), f"{label} 自己診断 ABC 123", font=key, fontsize=14,
                               fill=(1.0, 1.0, 0.8), border=(0.1, 0.3, 0.85), border_style="double", border_width=1.0)
            x = m.move_annot(0, x, 10, 0)
            info = m.annot_info(0, x)
            if info is None or info["font"] != key or info["border_style"] != "double":
                raise RuntimeError(f"text box with font {key} was not created")
            y += 40
        # 差し替え枠: 日付の枠を置き、複製に中身を入れられるか
        import datetime
        import fields
        rule = fields.RuleBook().get("date")
        m.add_text_box(0, (300, 100), fields.resolve(rule), fontsize=12, field=fields.field_spec(rule))
        filled = m.snapshot()
        changed = filled.set_field_texts({"date": fields.format_date(datetime.date(2030, 1, 2), "wareki_w")}, undo=False, mark_modified=False)
        got = [f["text"] for f in filled.fields()]
        filled.close()
        if changed != 1 or got != ["令和12年1月2日（水）"] or [f["text"] for f in m.fields()] != [fields.resolve(rule)]:
            raise RuntimeError(f"fill-in field failed: {changed} {got}")
        lines.append(f"fields: {fields.resolve(rule)} -> {got[0]}")
        out = os.path.join(tmp, "out.pdf")
        m.save(out)
        m.close()
        size = os.path.getsize(out)
        d = fitz.open(out)
        page = d[0]
        kinds = sorted(a.type[1] for a in page.annots())
        del page
        d.close()
        lines.append(f"saved {size} bytes, annots: {', '.join(kinds)}")
        if kinds.count("FreeText") != len(available) + 1 or "Ink" not in kinds or "Line" not in kinds:      # +1 は差し替え枠
            raise RuntimeError("annotations missing after save")
        if size > 400_000 * max(1, len(available)):
            raise RuntimeError(f"output too large ({size} bytes): fonts were not subset")
        # 電子署名: まとめた exe の中で、鍵と証明書を作り、署名して、検証できるか（pyHanko・cryptography の同梱を確かめる）
        import secure_store
        import signing
        ident = signing.SigningIdentity(os.path.join(tmp, "identity"))
        ident.ensure("selftest", "PdfPageEditor")
        with open(out, "rb") as f:
            signed = signing.sign_pdf_bytes(f.read(), ident, reason="selftest")
        status = signing.verify_pdf(signed, ident)
        if len(status) != 1 or not status[0].ok or not status[0].trusted:
            raise RuntimeError(f"signature failed: {[s.summary() for s in status]}")
        if secure_store.unprotect(secure_store.protect(b"x")) != b"x":
            raise RuntimeError("secure store failed")
        lines.append(f"signature OK ({secure_store.method()}, {status[0].signer})")
        # 自動アップデートの通信: Windows 自身のしくみ（truststore）で GitHub の証明書を確かめられるか。
        # まとめた exe に truststore が入っていない・証明書を確かめられないなら失敗。ネットワークに出られないだけなら記録だけ
        import updater
        try:
            lines.append(updater.tls_selftest())
        except RuntimeError as e:
            if getattr(sys, "frozen", False):
                raise
            lines.append(f"{e} (ignored: not a packaged exe)")
        # ボタンなどの日本語（「保存」「キャンセル」）のファイルが、まとめた exe に入っているか
        from PySide6.QtCore import QLibraryInfo
        if not os.path.exists(os.path.join(QLibraryInfo.path(QLibraryInfo.TranslationsPath), "qtbase_ja.qm")):
            raise RuntimeError("Japanese translation of Qt is missing")
        lines.append("OK")
        code = 0
    except Exception:
        lines.append("FAILED")
        lines.append(traceback.format_exc())
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    text = "\n".join(lines) + "\n"
    if log_path:
        try:
            with open(log_path, "w", encoding="utf-8") as f:
                f.write(text)
        except OSError:
            pass
    else:
        print(text, end="")
    return code
