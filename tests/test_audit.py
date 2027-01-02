"""アプリ全体の監査（1.9.0）で見つけた不具合の再発防止テスト。python tests/test_audit.py で実行可。"""
import datetime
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


def reopen(path: str) -> fitz.Document:
    """中身を読み込んでから開く（ファイルを開いたままにすると、Windows では同じ名前に書き直せない）。"""
    with open(path, "rb") as f:
        return fitz.open(stream=f.read(), filetype="pdf")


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
    d2 = reopen(out); assert [t for _l, t, _p in d2.get_toc()] == ["A", "A1a", "Web", "新しい（しおり）"] and not d2.is_repaired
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
    d = reopen(out); assert d.needs_pass and d.authenticate("pw") and d.page_count == 2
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


def sign_external(pdf: bytes, ident, **kw) -> bytes:
    """ほかのソフトで署名した PDF を作る。"""
    from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
    from pyhanko.sign import signers
    return signers.sign_pdf(IncrementalPdfFileWriter(io.BytesIO(pdf)), signers.PdfSignatureMetadata(field_name="Contract"),
                            signer=ident._signer()).getvalue()


def test_save_keeps_look():
    """押印して署名付きで保存しても、見た目が変わらない（1.8.0 では、縮んだ印影がもう 1 つ重なっていた）。3 mm の印鑑でも署名できる。"""
    me = signing.SigningIdentity(os.path.join(_TMP, "me2")); me.ensure("Me")
    for rot, size in ((0, 34), (90, 34), (180, 8.5), (270, 34)):
        d = doc(); d[0].set_rotation(rot); m = load(d)
        m.stamp(0, render_png(default_stamps()[2], dpi=300), (150, 150), size, size); before = pixels(m)
        box = signing.display_box_to_pdf(m.doc[0], m.stamps_on_page(0)[0][1])
        m.save(signer=lambda b: signing.sign_pdf_bytes(b, me, visible={"page": 0, "box": box}))
        k = PdfModel(); k.open(m.path)
        assert np.abs(before - pixels(k)).max() <= 40 and signing.verify_pdf(m.path, me)[0].ok, (rot, size)


def test_other_signatures():
    """空の署名欄は消さない。制限だけが付いた PDF（開くパスワードなし）の署名も調べられる。"""
    from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
    from pyhanko.pdf_utils.reader import PdfFileReader
    from pyhanko.pdf_utils.writer import copy_into_new_writer
    from pyhanko.sign import fields as sf, signers
    other = signing.SigningIdentity(os.path.join(_TMP, "other2")); other.ensure("Other")
    w = IncrementalPdfFileWriter(io.BytesIO(doc().tobytes()))
    sf.append_signature_field(w, sf.SigFieldSpec("契約者署名欄", box=(50, 50, 200, 100))); buf = io.BytesIO(); w.write(buf)
    d = fitz.open(stream=buf.getvalue(), filetype="pdf")
    assert signing.strip_signatures(d) == 0 and [x.field_name for x in d[0].widgets()] == ["契約者署名欄"]
    d = fitz.open(stream=sign_external(buf.getvalue(), other), filetype="pdf")
    assert signing.strip_signatures(d) == 1
    w = copy_into_new_writer(PdfFileReader(io.BytesIO(doc().tobytes()))); w.encrypt("owner", ""); buf = io.BytesIO(); w.write(buf)
    w = IncrementalPdfFileWriter(io.BytesIO(buf.getvalue())); w.encrypt("")
    data = signers.sign_pdf(w, signers.PdfSignatureMetadata(field_name="C"), signer=other._signer()).getvalue()
    st, = signing.verify_pdf(data); assert st.ok and st.signer == "Other"


def test_seal_text():
    """印影の文字: 𠮷 などはフォントが無ければ 〓、異体字の指定は無視、縦書きの長音は縦向き、令和より前の日付は平成。"""
    import stamps
    assert stamps.missing_chars(["𠮷田", "髙﨑"]) == "𠮷" and stamps.missing_chars(["葛\U000e0100城"]) == ""

    def img(lines, kind="kaku"):
        p = fitz.Pixmap(render_png(Stamp(kind=kind, lines=lines, size_mm=20), dpi=200))
        return np.frombuffer(p.samples, np.uint8).reshape(p.height, p.width, p.n)[:, :, -1] > 128
    assert (img(["𠮷野家"]) == img(["〓野家"])).all() and (img(["葛\U000e0100城"]) == img(["葛城"])).all()
    bar = img(["ー"])[25:-25, 25:-25]; ys, xs = np.nonzero(bar)
    assert np.ptp(ys) > 3 * np.ptp(xs), "縦書きの「ー」は縦長"
    D = datetime.date
    assert stamps.format_date(D(2019, 4, 30), "reiwa_kanji") == "平成31年4月30日" and stamps.format_date(D(2019, 4, 30), "reiwa") == "H31.4.30"
    assert stamps.format_date(D(2019, 5, 1), "reiwa_kanji") == "令和元年5月1日"


def test_pin_two_windows():
    """片方のウィンドウで設定した PIN・印鑑の保護は、もう片方にも効く。古いほうから PIN を書き換えられない。"""
    path = os.path.join(_TMP, "lib3", "stamps.sec"); os.makedirs(os.path.dirname(path))
    a = StampLibrary(path); b = StampLibrary(path)
    a.stamps[0].require_pin = True; a.set_pin("1234")
    assert b.reload_if_changed() and b.has_pin and b.stamps[0].require_pin and not b.reload_if_changed()
    a.set_pin("5678"); b.set_pin("9999")
    assert StampLibrary(path).verify_pin("5678"), "同時に変えたら、先に保存されたほうを残す"


def test_old_plain_library():
    """壊れた旧形式のファイルでも起動できる。移行で消せなかった平文は、次の起動で消す。"""
    for bad in ("", "{", "[]", '{"stamps": 1}'):
        folder = tempfile.mkdtemp(dir=_TMP); old = os.path.join(folder, "stamps.json")
        with open(old, "w") as f:
            f.write(bad)
        lib = StampLibrary(os.path.join(folder, "stamps.sec"))
        assert lib.stamps and lib.broken_file and not os.path.exists(old) and os.path.exists(lib.broken_file)
    with open(old, "w") as f:
        f.write("{}")
    os.utime(old, (1, 1)); StampLibrary(os.path.join(folder, "stamps.sec")); assert not os.path.exists(old)


def test_damaged_rules():
    path = os.path.join(_TMP, "rules2.json"); b = fields.RuleBook(path); b.add("甲"); b.add("乙"); b.save()
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    del data["rules"][-1]["name"]; data["rules"][0] = 5; data["rules"][1]["offset"] = float("inf")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)
    b = fields.RuleBook(path); assert "甲" in [r.name for r in b.rules] and b.rules[-1].name == "名前なし"
    with open(path, "w") as f:
        f.write("{")
    b = fields.RuleBook(path); assert b.broken_file and os.path.exists(b.broken_file); b.save()
    fields.open = lambda *a, **k: (_ for _ in ()).throw(PermissionError(13, "使用中"))
    try:
        b = fields.RuleBook(path)
    finally:
        del fields.open
    assert b.unreadable and raises(OSError, b.save) and b.reload_if_changed() and not b.unreadable


def test_empty_fields():
    """空のままの差し替え枠は、枠の線も背景も残さない。壊れた番号の枠でも、中身を入れられる。"""
    m = load(doc()); m.add_text_box(0, (50, 50), "x", field={"id": ["a"], "name": "n", "kind": "ask", "offset": float("inf")}, border=(1, 0, 0), fill=(1, 1, 0))
    f, = m.fields(); rule = fields.rule_from_spec(f["field"]); assert rule.id == f["field"]["id"]
    assert m.set_field_texts({rule.id: "y"}) == 1 and m.fields()[0]["text"] == "y"
    m.set_field_texts({rule.id: ""}); assert m.drop_empty_fields() == 1 and not m.annots_on_page(0)


def test_log_two_processes():
    """2 つのアプリが同時に書いても、つながりが切れない。途中で切れた行のあとも、新しい記録は読める。"""
    import subprocess
    path = os.path.join(_TMP, "two.jsonl")
    code = f"import sys; sys.path.insert(0, {os.path.dirname(os.path.dirname(os.path.abspath(__file__)))!r}); import secure_store as s; log = s.AuditLog({path!r}); [log.append('x', n=i) for i in range(60)]"
    ps = [subprocess.Popen([sys.executable, "-c", code]) for _ in range(3)]
    assert all(p.wait(60) == 0 for p in ps)
    log = secure_store.AuditLog(path); assert len(log.read()) == 180 and log.verify() == (True, None), log.verify()
    with open(path, "ab") as f:
        f.write(b'{"half')
    log.append("after"); assert log.read()[-1]["event"] == "after" and len(log.read()) == 182


def all_bytes(path: str) -> bytes:
    """PDF の中のすべてのオブジェクトと中身（圧縮を解いたもの）。"""
    d = reopen(path)
    return b"".join(d.xref_object(x).encode() + ((d.xref_stream(x) or b"") if d.xref_is_stream(x) else b"") for x in range(1, d.xref_length()))


def form_doc() -> fitz.Document:
    """入力欄・添付ファイル・ページ番号の表示・非表示の層・読み上げ用の構造が付いた 3 ページの PDF。"""
    d = doc(3); d.embfile_add("att", b"ATTACHED", filename="att.txt"); d.set_page_labels([{"startpage": 0, "style": "r", "prefix": "", "firstpagenum": 1}])
    off = d.add_ocg("hidden", on=False)
    for i in range(3):
        d[i].insert_text((72, 200), f"SECRET{i}", fontsize=30); d[i].insert_text((72, 300), "HIDDEN", fontsize=40, oc=off)
        w = fitz.Widget(); w.field_name, w.field_type, w.rect, w.field_value = f"f{i}", fitz.PDF_WIDGET_TYPE_TEXT, fitz.Rect(72, 400, 200, 420), f"VALUE{i}"; d[i].add_widget(w)
    root = d.get_new_xref(); kids = []
    for i in range(3):
        e = d.get_new_xref(); d.update_object(e, f"<</Type/StructElem/S/P/P {root} 0 R/Pg {d[i].xref} 0 R/K 0/Alt(ALT{i})>>"); kids.append(f"{e} 0 R")
    d.update_object(root, f"<</Type/StructTreeRoot/K[{' '.join(kids)}]>>"); d.xref_set_key(d.pdf_catalog(), "StructTreeRoot", f"{root} 0 R")
    return fitz.open(stream=d.tobytes(), filetype="pdf")


def fields_of(d) -> list:
    return [(p.number, w.field_name, w.field_value) for p in d for w in p.widgets()]


def test_reorder_keeps_form():
    m = load(form_doc()); m.reorder([2, 0, 1]); m.save(); d = reopen(m.path)
    assert [t.split()[-1] for t in ([w[4] for w in p.get_text("words") if w[4].startswith("SECRET")][0] for p in d)] == ["SECRET2", "SECRET0", "SECRET1"]
    assert fields_of(d) == [(0, "f2", "VALUE2"), (1, "f0", "VALUE0"), (2, "f1", "VALUE1")]
    assert d.embfile_names() == ["att"] and d[0].get_label() == "i"
    # 用紙の大きさを上の階層から受け継いでいるページも、動かして変わらない
    d = doc(3); cat = d.pdf_catalog(); pages = int(d.xref_get_key(cat, "Pages")[1].split()[0]); d.xref_set_key(pages, "MediaBox", "[0 0 300 200]")
    d.xref_set_key(d[1].xref, "MediaBox", "null"); m = load(d); sizes = [tuple(p.rect) for p in m.doc]; m.reorder([1, 2, 0]); assert [tuple(p.rect) for p in m.doc] == [sizes[1], sizes[2], sizes[0]]


def test_removed_pages_leave_nothing():
    """消したページ・抽出しなかったページの文字、入力した値、読み上げ用の文字が、保存したファイルに残らない。"""
    m = load(form_doc()); m.delete([1]); m.save(); data = all_bytes(m.path)
    for word in ("SECRET1", "VALUE1", "ALT1"):
        assert word.encode() not in data and word.encode().hex().encode() not in data.lower(), word
    assert fields_of(reopen(m.path)) == [(0, "f0", "VALUE0"), (1, "f2", "VALUE2")]
    m = load(form_doc()); out = os.path.join(_TMP, "ex1.pdf"); m.extract([2], out); data = all_bytes(out); d = reopen(out)
    for word in ("SECRET0", "SECRET1", "VALUE0", "ALT0", "ATTACHED"):
        assert word.encode() not in data and word.encode().hex().encode() not in data.lower(), word
    assert fields_of(d) == [(0, "f2", "VALUE2")] and d.page_count == 1 and m.page_count == 3
    me = signing.SigningIdentity(os.path.join(_TMP, "me3")); me.ensure("Me")        # 入力欄のある PDF にも署名できる
    m.extract([0], out, signer=lambda b: signing.sign_pdf_bytes(b, me)); assert signing.verify_pdf(out, me)[0].ok


def test_hidden_layers_stay_hidden():
    def ink(d, i):
        return (np.frombuffer(d[i].get_pixmap(clip=fitz.Rect(60, 260, 300, 310)).samples, np.uint8) < 128).sum()
    m = load(form_doc()); assert ink(m.doc, 0) == 0
    out = os.path.join(_TMP, "ex2.pdf"); m.extract([1], out); assert ink(reopen(out), 0) == 0
    src = os.path.join(_TMP, "layers.pdf"); form_doc().save(src)
    m2 = load(doc(1)); m2.insert_file(src); assert ink(m2.doc, 1) == 0; m2.insert_file(src, 0); m2.save()
    assert ink(reopen(m2.path), 0) == 0 and ink(reopen(m2.path), 4) == 0


def test_shared_images_not_multiplied():
    pm = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 300, 300)); pm = fitz.Pixmap(fitz.csRGB, 300, 300, os.urandom(270000), False)
    d = fitz.open(); x = 0
    for _ in range(10):
        x = d.new_page().insert_image((0, 0, 300, 300), pixmap=pm, xref=x)
    m = load(d); out = os.path.join(_TMP, "ex3.pdf"); m.extract(range(8), out); assert os.path.getsize(out) < 500_000


def test_failed_edit_changes_nothing():
    """編集の途中でエラーになっても、文書・元に戻す履歴は元のまま。"""
    import fonts
    m = load(doc()); x = m.add_text_box(0, (50, 50), "了解😀", fontsize=24); m.undo(); m.redo(); n = len(m._undo); m.undo(); m.redo()
    real = fonts.render_text_pdf; fonts.render_text_pdf = lambda *a, **k: (_ for _ in ()).throw(ValueError("x"))
    try:
        assert raises(ValueError, lambda: m.set_annot_text(0, x, "別の文字"))
    finally:
        fonts.render_text_pdf = real
    assert [a["text"] for a in m.annots_on_page(0)] == ["了解😀"] and len(m._undo) == n and m.page_count == doc().page_count
    x = m.resize_annot(0, m.annots_on_page(0)[0]["xref"], (50, 50, 60, 60)); assert m.annot_info(0, x)["text"] == "了解😀"


def test_move_text_keeps_shape():
    for rot in (0, 90, 180, 270):
        d = doc(); d[0].set_rotation(rot); m = load(d); x = m.add_text_box(0, (100, 100), "医療法人よろず会 御中 担当者様", fontsize=14); r = m.annot_info(0, x)["rect"]
        x = m.move_annot(0, x, 2000, 30); e = m.annot_info(0, x)["rect"]
        assert abs(e.width - r.width) < 0.1 and abs(e.height - r.height) < 0.1 and abs(e.x1 - m.doc[0].rect.width) < 0.1 and abs(e.y0 - r.y0 - 30) < 0.1, (rot, r, e)


def test_undone_stamps_forgotten():
    m = load(doc()); png = render_png(default_stamps()[2], dpi=100)
    for _ in range(5):
        m.stamp(0, png, (100, 100), 30, 30)
    for _ in range(5):
        m.undo()
    s = fitz.open(); s.new_page().insert_image((0, 0, 595, 842), stream=png); path = os.path.join(_TMP, "scan.pdf"); s.save(path)
    m.insert_file(path); assert not any(m.stamps_on_page(i) for i in range(m.page_count))


def test_missing_glyphs():
    """どのフォントにも無い字は、空白ではなく 〓 で描く。絵文字は今までどおり描く。見えない文字・分かれた濁点も扱える。"""
    import fonts
    assert fonts.missing_chars("𠮷田㍿ 様😀", fallback=True) == "𠮷㍿" and fonts.clean("か\u3099\u200bA\ufeff") == "がA"

    def ink(text):
        p = fonts.render_text_pdf(text, "builtin", 30, (0, 0, 0))[0][0].get_pixmap(); return (np.frombuffer(p.samples, np.uint8) < 128).sum()
    assert ink("𠮷") == ink("〓") > 0 and ink("😀") > 0
    m = load(doc()); x = m.add_text_box(0, (50, 50), "𠮷田\U000e0100"); assert m.annot_info(0, x)["text"] == "𠮷田\U000e0100", "元の文字はそのまま覚える"


def test_passwords():
    me = signing.SigningIdentity(os.path.join(_TMP, "me4")); me.ensure("Me")
    for pw in ("ＡＢＣ１２３", "ﾊﾟｽ①", "あいう"):
        for signer in (None, True):
            m = load(doc()); m.set_password(pw); m.save(signer=(lambda b: signing.sign_pdf_bytes(b, me, password=m.password)) if signer else None)
            k = PdfModel(); k.open(m.path, pw); assert k.page_count and not k.owner_only
    m = load(doc()); assert raises(ValueError, lambda: m.set_password("a" * 41)) and raises(ValueError, lambda: m.set_password("鍵😀")) and m.password is None
    path = os.path.join(_TMP, "own.pdf"); doc().save(path, encryption=fitz.PDF_ENCRYPT_AES_256, user_pw="u", owner_pw="o")
    k = PdfModel(); k.open(path, "o"); assert k.owner_only; k.open(path, "u"); assert not k.owner_only


def test_changed_on_disk():
    m = load(doc()); assert not m.changed_on_disk(); m.rotate([0], 90); m.save(); assert not m.changed_on_disk()
    doc(2).save(m.path); assert m.changed_on_disk()


def test_one_undo_for_many_files():
    m = load(doc(1)); src = os.path.join(_TMP, "one.pdf"); doc(1).save(src); m.rotate([0], 90); bad = os.path.join(_TMP, "bad.pdf")
    with open(bad, "w") as f:
        f.write("x")
    with m.one_undo():
        for i in range(25):
            m.insert_file(src)
        assert raises(Exception, lambda: m.insert_file(bad))
    assert m.page_count == 26; m.undo(); assert m.page_count == 1 and m.doc[0].rotation == 90; m.undo(); assert m.doc[0].rotation == 0
    m.redo(); m.redo(); assert m.page_count == 26


def test_text_units():
    """日本語は 1 文字ずつ選べ、つなげると元の文になる。英数字は単語ごと。合字は普通の文字に戻す。"""
    from pdfmodel import merge_rects
    d = fitz.open(); d.new_page().insert_text((60, 100), "甲は金1,000,000円を 支払う", fontname="japan", fontsize=14); ws = load(d).page_words(0)
    assert [w["text"] for w in ws[:5]] == ["甲", "は", "金", "1,000,000", "円"] and [w["glue"] for w in ws].count(False) == 2
    assert len(merge_rects(ws)) == 2


def test_big_photo():
    pm = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 3000, 2000)); pm.clear_with(90); path = os.path.join(_TMP, "photo.png"); pm.set_dpi(72, 72); pm.save(path)
    m = load(doc()); m.insert_file(path, 0); r = m.doc[0].rect; assert r.width <= 842 and abs(r.width / r.height - 1.5) < 0.01
    pm.set_dpi(300, 300); pm.save(path); m.insert_file(path, 0); assert abs(m.doc[0].rect.width - 720) < 1


def test_broken_outline():
    """つながりが輪になった目次があっても、ページの削除・文字の書き込みができる。大きな目次でも遅くならない。"""
    d = doc(4); root, a, b = (d.get_new_xref() for _ in range(3))
    d.update_object(a, f"<</Title(A)/Parent {root} 0 R/Next {b} 0 R>>"); d.update_object(b, f"<</Title(B)/Parent {root} 0 R/Prev {a} 0 R/Next {a} 0 R>>")
    d.update_object(root, f"<</Type/Outlines/First {a} 0 R/Last {b} 0 R/Count 2>>"); d.xref_set_key(d.pdf_catalog(), "Outlines", f"{root} 0 R")
    m = load(d); m.add_text_box(0, (50, 50), "x"); m.delete([1]); m.add_bookmark(0, "新"); assert m.page_count == 3 and m.get_toc() == [[1, "新", 1]]


def test_user_unit():
    """1 目盛りの大きさが違う図面でも、回転したページで押した場所に印影が出る。保存しても図面の大きさは変わらない。"""
    d = doc(); d.xref_set_key(d[0].xref, "UserUnit", "2"); d.xref_set_key(d[0].xref, "Rotate", "90"); m = load(d); png = render_png(default_stamps()[2], dpi=100)
    m.stamp(0, png, (200, 300), 60, 60); r = m.stamps_on_page(0)[0][1]; assert abs(r.x0 - 170) < 1 and abs(r.y0 - 270) < 1, r
    m.save(); d = reopen(m.path); assert d.xref_get_key(d[0].xref, "UserUnit")[1] == "2"


def test_print_flag():
    m = load(doc()); m.add_shape(0, "rect", (50, 300, 150, 400), width=10); page = m.doc[0]; a = next(page.annots())

    def ink(**k):
        return (np.frombuffer(m.render(0, **k).samples, np.uint8) < 200).sum()
    full = ink(); assert ink(for_print=True) == full; a.set_flags(0); assert ink(for_print=True) < full and ink() == full and a.flags == 0


def test_notes_not_printed():
    """付箋は紙に出さない。画面には出し、印刷しても付箋そのものは変わらない。回したページ・ほかの書き込みがあるページでも同じ。"""
    for rot in (0, 90):
        d = doc(); d[0].set_rotation(rot); m = load(d); blank = m.render(0).samples
        x = m.add_note(0, (200, 300), "院内メモ"); flags = [(a.xref, a.flags) for a in m.doc[0].annots()]
        assert m.render(0).samples != blank and m.render(0, for_print=True).samples == blank, rot
        assert m.render(0).samples != blank and [(a.xref, a.flags) for a in m.doc[0].annots()] == flags and m.notes_on_page(0)[0]["xref"] == x
        m.undo(); m.add_shape(0, "rect", (50, 300, 150, 400), width=10); shape = m.render(0).samples; m.add_note(0, (200, 300), "メモ")
        assert m.render(0, for_print=True).samples == shape, "ほかの書き込みは印刷する"


if __name__ == "__main__":
    for name, f in list(globals().items()):
        if name.startswith("test_"):
            f(); print("  ok", name)
    print("audit tests passed")
