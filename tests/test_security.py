"""印鑑のセキュリティ（保護した保存・PIN・押印の記録・電子署名）のテスト。python tests/test_security.py

Windows では DPAPI、それ以外では鍵ファイルで保護する。どちらの経路もここで通す（CI の Windows ジョブで DPAPI が検証される）。
"""
import json
import os
import sys
import tempfile

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
_TMP = tempfile.mkdtemp(prefix="pdfpe_sec_")
os.environ["APPDATA"] = os.path.join(_TMP, "appdata")        # 設定フォルダ（鍵ファイル・印影）を隔離
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import numpy as np
import pymupdf as fitz

import secure_store
import signing
from pdfmodel import PdfModel
from stamps import LIBRARY_FILE, LEGACY_FILE, Stamp, StampLibrary, config_dir, default_stamps, render_png


def make_pdf(path, n=2):
    d = fitz.open()
    for i in range(n):
        p = d.new_page(width=595, height=842)
        p.insert_text((72, 100), f"稟議書 {i + 1}", fontsize=30, fontname="japan")
    d.save(path)
    d.close()


def red_center(data: bytes, page=0):
    d = fitz.open(stream=data, filetype="pdf")
    pix = d[page].get_pixmap(dpi=72)
    a = np.frombuffer(pix.samples, dtype=np.uint8).reshape(pix.height, pix.width, pix.n)
    m = (a[:, :, 0] > 150) & (a[:, :, 1] < 110) & (a[:, :, 2] < 110)
    ys, xs = np.where(m)
    assert len(xs), "朱色が見つからない"
    return xs.mean(), ys.mean()


def test_secure_store():
    print(f"  protect method: {secure_store.method()}")
    blob = secure_store.protect(b'{"a": 1}')
    assert secure_store.is_protected(blob) and b'"a"' not in blob and secure_store.unprotect(blob) == b'{"a": 1}'
    path = os.path.join(_TMP, "x.sec")
    secure_store.write_protected(path, "日本語".encode("utf-8"))
    assert secure_store.read_protected(path).decode("utf-8") == "日本語"
    plain = os.path.join(_TMP, "plain.json")
    with open(plain, "wb") as f:
        f.write(b"{}")
    assert secure_store.read_protected(plain) == b"{}", "平文はそのまま読める（移行用）"
    try:
        secure_store.unprotect(secure_store.MAGIC + b"zzz\nxxx")
        raise AssertionError("未知の方式は拒否")
    except ValueError:
        pass
    # PIN
    rec = secure_store.hash_pin("2468")
    assert secure_store.verify_pin("2468", rec) and not secure_store.verify_pin("2469", rec)
    assert not secure_store.verify_pin("", rec) and not secure_store.verify_pin("2468", None) and not secure_store.verify_pin("2468", {"bad": 1})
    assert secure_store.check_pin_format("12") and secure_store.check_pin_format("12 34") and secure_store.check_pin_format("abcd") is None
    assert secure_store.hash_pin("2468")["hash"] != rec["hash"], "塩が毎回違う"
    print("  secure_store OK")


def test_audit_log():
    log = secure_store.AuditLog(os.path.join(_TMP, "log.jsonl"))
    assert log.read() == [] and log.verify() == (True, None)
    log.append("stamp", stamp="角印", page=1)
    log.append("save", file="a.pdf", sha256="x", signed=True)
    log.append("pin_failed", purpose="押印")
    recs = log.read()
    assert [r["event"] for r in recs] == ["stamp", "save", "pin_failed"] and recs[0]["user"] and recs[0]["ts"]
    assert recs[0]["prev"] == secure_store.AuditLog.GENESIS and recs[1]["prev"] != recs[0]["prev"]
    assert log.verify() == (True, None)
    lines = open(log.path, encoding="utf-8").read().splitlines()
    # 2 行目を書き換える → 3 行目から合わない
    with open(log.path, "w", encoding="utf-8") as f:
        f.write("\n".join([lines[0], lines[1].replace("a.pdf", "b.pdf"), lines[2]]) + "\n")
    assert log.verify() == (False, 3), log.verify()
    # 2 行目を消す → 2 行目（元 3 行目）で合わない
    with open(log.path, "w", encoding="utf-8") as f:
        f.write("\n".join([lines[0], lines[2]]) + "\n")
    assert log.verify() == (False, 2)
    print("  audit log OK")


def test_library():
    cfg = config_dir()
    path = os.path.join(cfg, LIBRARY_FILE)
    lib = StampLibrary(path)
    assert os.path.exists(path) and secure_store.is_protected(open(path, "rb").read())
    assert not lib.has_pin and lib.pin_stamps() == []
    lib.stamps[2].require_pin = True
    lib.set_pin("2468")
    assert lib.has_pin and lib.verify_pin("2468") and not lib.verify_pin("1111") and len(lib.pin_stamps()) == 1
    lib2 = StampLibrary(path)
    assert lib2.has_pin and lib2.verify_pin("2468") and lib2.stamps[2].require_pin, "PIN と印鑑ごとの設定が保存される"
    raw = open(path, "rb").read()
    assert b"2468" not in raw and lib2.stamps[0].name.encode("utf-8") not in raw, "平文では何も読めない"
    # エクスポートは平文 JSON だが PIN のハッシュは含めない
    exp = os.path.join(_TMP, "exp.json")
    lib2.export(exp)
    data = json.load(open(exp, encoding="utf-8"))
    assert "pin" not in data and data["stamps"][2]["require_pin"] is True
    lib2.set_pin(None)
    assert not StampLibrary(path).has_pin
    # 以前の平文 stamps.json からの移行: 読めて、保護した形で保存され、平文は消える
    legacy_dir = os.path.join(_TMP, "legacy", "PdfPageEditor")
    os.makedirs(legacy_dir)
    legacy = os.path.join(legacy_dir, LEGACY_FILE)
    with open(legacy, "w", encoding="utf-8") as f:
        json.dump({"version": 1, "stamps": [Stamp(name="旧印", lines=["旧"]).to_dict()]}, f, ensure_ascii=False)
    lib3 = StampLibrary(os.path.join(legacy_dir, LIBRARY_FILE))
    assert lib3.stamps[0].name == "旧印" and lib3.migrated_from == legacy
    assert not os.path.exists(legacy) and secure_store.is_protected(open(lib3.path, "rb").read())
    assert StampLibrary(os.path.join(legacy_dir, LIBRARY_FILE)).stamps[0].name == "旧印"
    print("  library OK")


def test_signing():
    cfg = config_dir()
    ident = signing.SigningIdentity(cfg)
    assert not ident.exists() and ident.info() == {}
    ident.ensure("安藤 秀隆", "安藤病院")
    assert ident.exists() and secure_store.is_protected(open(ident.key_path, "rb").read()), "鍵は保護して保存"
    info = ident.info()
    assert info["name"] == "安藤 秀隆" and info["organization"] == "安藤病院" and len(info["fingerprint"]) == 64
    ident.ensure("別名")
    assert ident.info()["name"] == "安藤 秀隆", "ensure は既にあれば作り直さない"

    src = os.path.join(_TMP, "src.pdf")
    make_pdf(src)
    pdf = open(src, "rb").read()
    assert signing.verify_pdf(pdf, ident) == [] and signing.verify_pdf(src, ident) == []

    # 見える署名（回転したページ、表示座標で指定）
    d = fitz.open(src)
    d[0].set_rotation(90)
    page = d[0]
    png = render_png(default_stamps()[2], dpi=300)
    box = signing.display_box_to_pdf(page, fitz.Rect(500, 100, 560, 160))
    rotated = d.tobytes(garbage=3)
    signed = signing.sign_pdf_bytes(rotated, ident, reason="押印: 角印", visible={"page": 0, "box": box}, name="安藤 秀隆")
    st = signing.verify_pdf(signed, ident)
    assert len(st) == 1 and st[0].ok and st[0].trusted and st[0].signer == "安藤 秀隆" and st[0].organization == "安藤病院"
    assert st[0].reason == "押印: 角印" and st[0].signed_at and "有効" in st[0].summary()
    # 署名欄は押した場所に置く。見た目は変えない（印影はページに押してあるので、ここで描くと二重に見える）
    def field_box(data):
        d_ = fitz.open(stream=data, filetype="pdf"); p_ = d_[0]
        return (next(iter(p_.widgets())).rect * p_.rotation_matrix).normalize()

    def pixels(data):
        px = fitz.open(stream=data, filetype="pdf")[0].get_pixmap(dpi=100)
        return px.samples
    assert all(abs(a - b) < 0.5 for a, b in zip(field_box(signed), (500, 100, 560, 160))), field_box(signed)
    assert pixels(signed) == pixels(rotated)

    # 切り抜き（CropBox）のあるページでも、見える署名は押した場所に出る
    for rot in (0, 90, 180, 270):
        d = fitz.open(src)
        d.xref_set_key(d[0].xref, "CropBox", "[50 100 500 700]")
        d.xref_set_key(d[0].xref, "Rotate", str(rot))
        d = fitz.open(stream=d.tobytes(), filetype="pdf")
        box = signing.display_box_to_pdf(d[0], fitz.Rect(300, 300, 360, 360))
        cropped = signing.sign_pdf_bytes(d.tobytes(garbage=3), ident, visible={"page": 0, "box": box})
        assert all(abs(a - b) < 0.5 for a, b in zip(field_box(cropped), (300, 300, 360, 360))), (rot, field_box(cropped))
        assert pixels(cropped) == pixels(d.tobytes(garbage=3))

    # 別の証明書: 無傷だが「別の証明書」
    other = signing.SigningIdentity(os.path.join(_TMP, "other"))
    other.ensure("他人")
    st = signing.verify_pdf(signed, other)
    assert st[0].ok and not st[0].trusted and "別の PC" in st[0].summary()

    # 署名後の増分更新（Acrobat 等での書き換え）→ 変更あり
    tampered = os.path.join(_TMP, "tampered.pdf")
    with open(tampered, "wb") as f:
        f.write(signed)
    td = fitz.open(tampered)
    td[0].insert_text((72, 300), "改ざん", fontname="japan")
    td.save(tampered, incremental=True, encryption=fitz.PDF_ENCRYPT_KEEP)
    td.close()
    st = signing.verify_pdf(tampered, ident)
    assert st[0].intact and st[0].modified and not st[0].ok and "変更" in st[0].summary()

    # 書き直し（PyMuPDF で保存し直す）→ 署名が壊れる → strip で消える
    d2 = fitz.open(stream=signed, filetype="pdf")
    d2[0].insert_text((72, 400), "x")
    rew = d2.tobytes(garbage=3)
    st = signing.verify_pdf(rew, ident)
    assert not st[0].intact and "壊れ" in st[0].summary()
    d3 = fitz.open(stream=rew, filetype="pdf")
    assert signing.strip_signatures(d3) == 1 and signing.verify_pdf(d3.tobytes(garbage=3), ident) == []

    # パスワード付き（pyHanko 側で暗号化）
    enc = signing.sign_pdf_bytes(pdf, ident, password="pw", permissions=-3904)
    st = signing.verify_pdf(enc, ident, password="pw")
    assert st[0].ok
    ed = fitz.open(stream=enc, filetype="pdf")
    assert ed.needs_pass and ed.authenticate("pw") and ed[0].get_text().strip().startswith("稟議書")
    assert signing._permissions_flag(None) is None and signing._permissions_flag(-3904) is not None
    print("  signing OK")


def test_model_save_with_signer():
    cfg = config_dir()
    ident = signing.SigningIdentity(cfg)
    ident.ensure("安藤 秀隆", "安藤病院")
    src = os.path.join(_TMP, "m.pdf")
    make_pdf(src)
    m = PdfModel()
    m.open(src)
    png = render_png(default_stamps()[2], dpi=300)
    xref = m.stamp(0, png, (300, 200), 60, 60)
    assert xref is not None and xref in dict(m.stamps_on_page(0)), "押印は内容ストリームの xref を返す"
    out = os.path.join(_TMP, "m_out.pdf")
    m.save(out, signer=lambda b: signing.sign_pdf_bytes(b, ident, reason="保存"))
    assert not m.modified and m.path == out
    st = signing.verify_pdf(out, ident)
    assert len(st) == 1 and st[0].ok and st[0].reason == "保存"
    # 署名済みを開いて編集し、署名付きで保存し直す → 古い署名は消え、新しい 1 つだけ
    m2 = PdfModel()
    m2.open(out)
    m2.rotate([1], 90)
    m2.save(out, signer=lambda b: signing.sign_pdf_bytes(b, ident, reason="再保存"))
    st = signing.verify_pdf(out, ident)
    assert len(st) == 1 and st[0].ok and st[0].reason == "再保存"
    # 署名なしで保存し直すと、古い署名（書き直しで無効になる）は取り除かれ、署名なしの PDF になる
    m3 = PdfModel()
    m3.open(out)
    m3.save(out)
    assert signing.verify_pdf(out, ident) == []
    # パスワード付きでも署名して保存できる
    m4 = PdfModel()
    m4.open(src)
    m4.set_password("pw")
    m4.save(out, signer=lambda b: signing.sign_pdf_bytes(b, ident, reason="pw", password=m4.password, permissions=m4.permissions))
    assert signing.verify_pdf(out, ident, password="pw")[0].ok and fitz.open(out).needs_pass
    m5 = PdfModel()
    try:
        m5.open(out)
        raise AssertionError("パスワードなしでは開けない")
    except Exception:
        pass
    m5.open(out, "pw")
    assert m5.page_count == 2 and m5.password == "pw"
    print("  model save with signer OK")


def main():
    test_secure_store()
    test_audit_log()
    test_library()
    test_signing()
    test_model_save_with_signer()
    print("security tests passed")


if __name__ == "__main__":
    main()
