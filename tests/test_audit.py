"""アプリ全体の監査（1.9.0）で見つけた不具合の再発防止テスト。python tests/test_audit.py で実行可。"""
import hashlib
import io
import json
import os
import sys
import tempfile

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_TMP = tempfile.mkdtemp(prefix="pdfpe_audit_")
os.environ["APPDATA"] = os.path.join(_TMP, "appdata")
os.environ["PDFPE_FONT_DIRS_ONLY"] = "1"
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import numpy as np
import pymupdf as fitz

import fields
import secure_store
import signing
import updater
from pdfmodel import PdfModel
from security_ui import csv_cell
from stamps import Stamp, StampLibrary, default_stamps, render_png


def doc(n=1):
    d = fitz.open()
    for i in range(n):
        d.new_page().insert_text((72, 72), f"page {i + 1}")
    return d


def load(d, **kw) -> PdfModel:
    path = os.path.join(_TMP, "in.pdf")
    d.save(path, **kw)
    m = PdfModel(); m.open(path, kw.get("user_pw"))
    return m


def pixels(m, index=0):
    p = m.render(index)
    return np.frombuffer(p.samples, np.uint8).reshape(p.height, p.width, 3).astype(int)


def changed(m, action):
    """action の前後で変わった場所 (x0, y0, x1, y1)。何も変わらなければ None。"""
    a = pixels(m); action(); b = pixels(m)
    ys, xs = np.nonzero(np.abs(a - b).sum(2) > 60)
    return (xs.min(), ys.min(), xs.max() + 1, ys.max() + 1) if len(ys) else None


def raises(exc, f):
    try:
        f()
    except exc:
        return True
    return False


def test_stamp_position():
    """押印は、切り抜き・回転のどの組み合わせでも、押した場所に出る。"""
    png = render_png(default_stamps()[2], dpi=150)
    for crop in (None, (100, 150, 500, 700)):
        for rot in (0, 90, 180, 270):
            d = doc(); p = d[0]
            if crop:
                p.set_cropbox(fitz.Rect(crop))
            p.set_rotation(rot); del p
            m = load(d)
            got = changed(m, lambda: m.stamp(0, png, (100, 120), 40, 40))
            assert got is not None and all(abs(g - w) <= 1.5 for g, w in zip(got, (80, 100, 120, 140))), (crop, rot, got)
            (xref, r), = m.stamps_on_page(0)
            assert all(abs(g - w) < 0.1 for g, w in zip(r, (80, 100, 120, 140))) and m.doc[0].rotation == rot
            assert changed(m, lambda: m.remove_stamp(0, xref)) is not None and not m.stamps_on_page(0)
    # 中身が q / Q で閉じていないページでも、返す番号は印影そのもの
    d = doc(); d.update_stream(d[0].get_contents()[0], b"0.5 0 0 0.5 0 0 cm")
    m = load(d)
    assert m.stamp(0, png, (100, 120), 40, 40) == m.stamps_on_page(0)[0][0]


def test_text_is_drawn():
    """書き込んだ文字が、必ず見える（幅に収まらない英数字・制御文字・折り返した長い文）。"""
    for text, width in (("https://example.com/" + "a" * 70, 60), ("b" * 200, None), ("a\x0bb\x00", None), ("あ" * 40, 189), ("あ" * 200, 189)):
        m = load(doc())
        got = changed(m, lambda: m.add_text_box(0, (380, 50), text, wrap_width=width))
        r = m.annots_on_page(0)[0]["rect"]
        assert got is not None and got[2] <= r.x1 + 1 and got[3] <= r.y1 + 1, (text[:20], got, r)


def test_new_document():
    """何も開いていない状態から、画像や PDF を入れて始められる。取り消して、やり直せる。"""
    img = os.path.join(_TMP, "i.png"); fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 20, 10), 0).save(img)
    m = PdfModel(); m.new()
    assert m.insert_file(img) == 1 and m.page_count == 1
    m.undo(); assert m.page_count == 0 and not m.modified
    m.redo(); assert m.page_count == 1 and m.modified


def test_broken_pdf():
    """表示はできても書き出せない PDF は、理由が分かるように断る（文書は変わらない）。"""
    m = load(doc(2))

    class Broken:
        page_count = 2

        def tobytes(self, **_kw):
            raise RuntimeError("code=8: invalid key in dict")

        def close(self):
            pass
    real, m.doc = m.doc, Broken()
    try:
        m.rotate([0], 90); raise AssertionError
    except ValueError as e:
        assert "壊れている" in str(e) and not m.can_undo() and not m.modified
    m.doc = real
    # 挿入が途中で失敗したら、挿入する前に戻る
    import links
    path = os.path.join(_TMP, "ins.pdf"); doc(1).save(path)
    carry, links.carry_links = links.carry_links, lambda *a: 1 / 0
    try:
        assert raises(ZeroDivisionError, lambda: m.insert_file(path)) and m.page_count == 2 and not m.can_undo() and not m.modified
    finally:
        links.carry_links = carry
    assert m.insert_file(path, 0) == 1 and m.page_count == 3


def test_outline():
    """しおりを足す・消す・名前を変えても、ほかの項目の行き先・Web へのリンク・色は変わらない。"""
    d = doc(6)
    d.set_toc([[1, "A", 1, {"kind": fitz.LINK_GOTO, "page": 0, "to": fitz.Point(0, 400), "zoom": 0, "bold": True, "color": (1, 0, 0)}],
               [2, "A1", 2, {"kind": fitz.LINK_GOTO, "page": 1, "to": fitz.Point(0, 300)}], [3, "A1a", 2],
               [1, "Web", -1, {"kind": fitz.LINK_URI, "uri": "https://example.com/"}], [1, "B", 5]], collapse=0)
    m = load(d)

    def items():
        keep = ("page", "uri", "to", "bold", "color")
        return {t: (lv, {k: v for k, v in x.items() if k in keep}) for lv, t, _p, x in m.doc.get_toc(simple=False)}
    base = items()
    m.add_bookmark(2, "新しい（しおり）")
    assert [t for _l, t, _p in m.get_toc()] == ["A", "A1", "A1a", "Web", "新しい（しおり）", "B"] and m.get_toc()[4][2] == 3
    assert {k: v for k, v in items().items() if k in base} == base
    m.rename_toc_entry(1, "変更"); now = items()
    assert now["変更"] == base["A1"] and now["Web"] == base["Web"]
    m.remove_toc_entry(1)                                       # 子は 1 つ上のレベルで残る
    assert [(lv, t) for lv, t, _p in m.get_toc()] == [(1, "A"), (2, "A1a"), (1, "Web"), (1, "新しい（しおり）"), (1, "B")]
    m.remove_toc_entry(4); m.remove_toc_entry(0)
    m.undo(); assert [t for _l, t, _p in m.get_toc()][0] == "A"
    out = os.path.join(_TMP, "toc.pdf"); m.save(out)
    d2 = fitz.open(out); assert [t for _l, t, _p in d2.get_toc()] == ["A", "A1a", "Web", "新しい（しおり）"] and not d2.is_repaired
    # 全部消してから足しても使える。回転・切り抜きのあるページでも行き先は先頭
    while m.get_toc():
        m.remove_toc_entry(0)
    m.doc[1].set_cropbox(fitz.Rect(100, 150, 500, 700)); m.doc[1].set_rotation(90)
    m.add_bookmark(3, "x"); m.add_bookmark(1, "y")
    assert m.get_toc() == [[1, "y", 2], [1, "x", 4]]


def test_foreign_annots():
    """ほかのソフトの点線・矢じりの塗りは、動かしても変わらない。多角形は動かせないものとして扱う。"""
    d = doc(); p = d[0]
    a = p.add_line_annot((100, 100), (250, 150)); a.set_border(width=2, dashes=[6, 3]); a.set_colors(stroke=(0, 0, 1), fill=(1, 1, 0))
    a.set_line_ends(fitz.PDF_ANNOT_LE_CIRCLE, fitz.PDF_ANNOT_LE_CLOSED_ARROW); a.update()
    b = p.add_polygon_annot([(300, 300), (400, 300), (350, 380)]); b.update()
    del a, b, p
    m = load(d); line, poly = m.annots_on_page(0)
    before = pixels(m)[90:170, 90:270]
    m.move_annot(0, line["xref"], 50, 80)
    assert np.abs(before - pixels(m)[170:250, 140:320]).max() <= 60
    assert not poly["movable"] and raises(ValueError, lambda: m.move_annot(0, poly["xref"], 5, 5))


def test_untrusted_text_box():
    """外から来た PDF の中の、書き込みの設定が壊れていても表示・編集できる。"""
    for bad in ({"color": 5}, {"size": "a"}, {"size": 1e12}, {"bw": None}, {"fill": [1]}, {"border": True, "bc": 7}, {"font": 3}, {"field": {"offset": "z"}}):
        m = load(doc()); x = m.add_text_box(0, (50, 50), "abc")
        m.doc.xref_set_key(x, "PPE", fitz.get_pdf_str(json.dumps(bad)))
        m.annots_on_page(0); m.move_annot(0, x, 5, 5); m.render(0)


def test_extract_and_copy():
    """パスワード付き PDF から抜き出したファイルにも同じパスワードが付く。差し替えて保存した控えは、後日も内容が変わらない。"""
    m = load(doc(3), encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="pw", owner_pw="pw")
    out = os.path.join(_TMP, "ex.pdf"); m.extract([0, 2], out)
    d = fitz.open(out); assert d.needs_pass and d.authenticate("pw") and d.page_count == 2
    m = load(doc()); m.add_text_box(0, (50, 50), "2020年1月5日", field=fields.field_spec(fields.default_rules()[0]))
    s = m.snapshot(); assert s.release_fields() == 1 and not s.fields()
    assert s.annots_on_page(0)[0]["text"] == "2020年1月5日" and m.fields()


def test_signatures():
    """作成者の署名（変更禁止）が付いた PDF も、保存し直して署名できる。抜き出したページに壊れた署名を残さない。証明書が壊れても作り直せる。"""
    from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
    from pyhanko.sign import fields as sf, signers
    other, me = (signing.SigningIdentity(os.path.join(_TMP, k)) for k in ("other", "me"))
    other.ensure("Other"); me.ensure("Me")
    data = signers.sign_pdf(IncrementalPdfFileWriter(io.BytesIO(doc(2).tobytes())), signers.PdfSignatureMetadata(
        field_name="S1", certify=True, docmdp_permissions=sf.MDPPerm.NO_CHANGES), signer=other._signer()).getvalue()
    path = os.path.join(_TMP, "cert.pdf")
    with open(path, "wb") as f:
        f.write(data)
    m = PdfModel(); m.open(path)
    out = os.path.join(_TMP, "ex2.pdf"); m.extract([0], out); assert signing.verify_pdf(out) == []
    m.save(signer=lambda b: signing.sign_pdf_bytes(b, me))
    st, = signing.verify_pdf(path, me); assert st.ok and st.trusted and st.signer == "Me"
    with open(me.cert_path, "w") as f:
        f.write("broken")
    assert me.exists() and me.info() == {}


def test_stamp_library():
    """壊れた印鑑データで起動できなくならない。2 つのウィンドウで足した印鑑が、どちらも残る。"""
    path = os.path.join(_TMP, "lib", "stamps.sec"); os.makedirs(os.path.dirname(path))
    lib = StampLibrary(path); n = len(lib.stamps)
    for bad in ({"lines": "abc", "size_mm": "x"}, {"kind": "?"}, {"color": [9]}, {"size_mm": -5}, {"border": "a", "lines": [1, 2]}, {"size_mm": float("nan")}):
        s = Stamp.from_dict(bad); s.size_pt(); assert render_png(s, dpi=72) and f"{s.size_mm:g}"
    s = default_stamps()[4]; assert Stamp.from_dict(s.to_dict()) == s
    for bad in ({"stamps": [{"kind": "image", "image_b64": "AAAA"}]}, {"stamps": 5}, 7, {"stamps": [{"name": "x"}, 5]}, {}):
        j = os.path.join(_TMP, "b.json")
        with open(j, "w") as f:
            json.dump(bad, f)
        assert raises(ValueError, lambda: lib.import_file(j)) and len(lib.stamps) == n, bad
    other = StampLibrary(path)
    lib.stamps.append(Stamp(name="A")); gone = lib.stamps.pop(0); lib.save()
    other.stamps.append(Stamp(name="B")); other.stamps[1].name = "変更"; other.set_pin("1234")
    names = [s.name for s in StampLibrary(path).stamps]
    assert {"A", "B", "変更"} <= set(names) and gone.name not in names and len(names) == n + 1
    lib.stamps[0].name = "変更2"; lib.save(); assert StampLibrary(path).has_pin, "別のウィンドウで設定した PIN を消さない"
    with open(path, "wb") as f:
        f.write(secure_store.MAGIC + b"local\n" + b"x" * 50)
    lib = StampLibrary(path)
    assert lib.broken_file and os.path.exists(lib.broken_file) and len(lib.stamps) == n and StampLibrary(path).broken_file is None


def test_stamp_file_in_use():
    """ほかのソフトが掴んでいて開けないだけなら、壊れたものとして片付けず、上書きもしない。"""
    import stamps
    path = os.path.join(_TMP, "lib2", "stamps.sec"); os.makedirs(os.path.dirname(path))
    lib = StampLibrary(path); lib.stamps.append(Stamp(name="大事")); lib.save()
    before = open(path, "rb").read()

    def locked(p, *a, **k):
        if p == path:
            raise PermissionError(13, "使用中")
        return open(p, *a, **k)
    stamps.open = locked
    try:
        lib = StampLibrary(path)
    finally:
        del stamps.open
    assert lib.unreadable and lib.stamps and raises(OSError, lib.save) and open(path, "rb").read() == before
    assert "大事" in [s.name for s in StampLibrary(path).stamps]


def test_rules_two_windows():
    path = os.path.join(_TMP, "rules.json")
    a, b = fields.RuleBook(path), fields.RuleBook(path)
    a.add("甲"); a.save()
    assert b.reload_if_changed() and b.rules[-1].name == "甲" and not b.reload_if_changed() and not a.reload_if_changed()


def test_audit_log():
    log = secure_store.AuditLog(os.path.join(_TMP, "log.jsonl")); log.append("x")
    with open(log.path, "ab") as f:
        f.write(b"\xff\xfe\x00\n5\n")
    assert len(log.read()) == 3 and all(isinstance(r, dict) for r in log.read()) and log.verify() == (False, 2)
    with open(log.path, "w") as f:
        f.write("5\n")
    assert log.verify() == (False, 1)
    assert csv_cell("=1+1.pdf") == "'=1+1.pdf" and csv_cell("a=1.pdf") == "a=1.pdf" and csv_cell("") == ""


def test_updater_digest():
    body = b"installer"
    good = hashlib.sha256(body).hexdigest()
    asset = {"name": "PdfPageEditor-Setup-9.0.0.exe", "browser_download_url": updater.DOWNLOAD_PREFIX + "v9.0.0/PdfPageEditor-Setup-9.0.0.exe", "size": len(body)}

    def info(**kw):
        return updater.check_for_update("1.0.0", lambda _u: json.dumps({"tag_name": "v9.0.0", "assets": [dict(asset, **kw)]}).encode())
    assert updater.download_installer(info(digest="sha256:" + good), opener=lambda _u: io.BytesIO(body))
    assert updater.download_installer(info(), opener=lambda _u: io.BytesIO(body)), "ハッシュが公開されていなければ、従来どおり大きさで確かめる"
    bad = info(digest="sha256:" + "0" * 64)
    assert raises(OSError, lambda: updater.download_installer(bad, opener=lambda _u: io.BytesIO(body)))
    assert info(name="PdfPageEditor-Setup-/../../x.exe").installer_url == ""


if __name__ == "__main__":
    for name, f in list(globals().items()):
        if name.startswith("test_"):
            f(); print("  ok", name)
    print("audit tests passed")
