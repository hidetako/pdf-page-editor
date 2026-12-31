"""PDF の中のリンクの読み取りと、行き先の判定のテスト。python tests/test_links.py"""
import os
import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import pymupdf as fitz

import links


def raw_link(doc, page, rect, action):
    """リンク注釈を PDF の書式のまま足す（ほかのソフトが作る PDF と同じ形を確かめるため）。"""
    x = doc.get_new_xref()
    doc.update_object(x, f"<</Type/Annot/Subtype/Link/Rect[{rect}]/Border[0 0 0]{action}>>")
    kind, val = doc.xref_get_key(doc[page].xref, "Annots")
    old = val.strip("[]") if kind == "array" else ""
    doc.xref_set_key(doc[page].xref, "Annots", f"[{old} {x} 0 R]")


def make_doc(actions, pages=5, rotate=None):
    d = fitz.open()
    for i in range(pages):
        d.new_page(width=595, height=842).insert_text((72, 100), f"P{i + 1}")
    ids = [d[i].xref for i in range(pages)]
    for k, a in enumerate(actions):
        raw_link(d, 0, f"72 {600 - k * 30} 200 {620 - k * 30}", a.format(*[f"{x} 0 R" for x in ids]))
    for i, deg in (rotate or {}).items():
        d[i].set_rotation(deg)
    return d


def reopen(d):
    return fitz.open(stream=d.tobytes(garbage=3), filetype="pdf")


def test_internal():
    d = reopen(make_doc(["/Dest[{2}/XYZ 0 442 0]", "/Dest[{2}/Fit]", "/A<</S/GoTo/D[{3}/XYZ 0 442 0]>>",
                         "/Dest[{4}/FitH 300]", "/A<</S/Named/N/NextPage>>", "/Dest[{2}/XYZ null null null]"], rotate={3: 90}))
    got = [(k.kind, k.page, None if k.y is None else round(k.y)) for k in links.page_links(d, 0)]
    # 90° 回転したページでは、PDF の左端が画面の上端になる → 高さ 0
    assert got == [("page", 2, 400), ("page", 2, None), ("page", 3, 0), ("page", 4, 542), ("page", 1, None), ("page", 2, None)], got
    # 名前付きの行き先（新しい形式・古い形式・両方・見つからない名前）
    for rot in (0, 90, 180, 270):
        d = make_doc(["/A<</S/GoTo/D(sec1)>>", "/Dest/oldname", "/A<</S/GoTo/D(nothere)>>", "/A<</S/GoTo/D(top)>>"], rotate={3: rot})
        cat, x = d.pdf_catalog(), [d[i].xref for i in range(5)]
        d.xref_set_key(cat, "Names", f"<</Dests<</Names[(sec1)[{x[3]} 0 R/XYZ 100 242 0](top)[{x[3]} 0 R/Fit]]>>>>")
        d.xref_set_key(cat, "Dests", f"<</oldname[{x[1]} 0 R/XYZ 0 642 0]>>")
        got = [(k.kind, k.page, None if k.y is None else round(k.y)) for k in links.page_links(reopen(d), 0)]
        y = {0: 600, 90: 100, 180: 242, 270: 495}[rot]
        assert got == [("page", 3, y), ("page", 1, 200), ("blocked", -1, None), ("page", 3, None)], (rot, got)
    # 並べ替え・削除のあとも、行き先のページを追いかける
    d = make_doc(["/Dest[{2}/Fit]", "/Dest[{4}/Fit]"])
    d.select([0, 4, 3, 2, 1])
    assert [k.page for k in links.page_links(d, 0)] == [3, 1] == [k.page for k in links.page_links(reopen(d), 0)]
    d.delete_page(3)
    assert [k.page for k in links.page_links(d, 0) if k.kind == "page"] == [1], "行き先が消えたリンクは移動しない"
    # 名前付きの行き先も、ページの追加・削除のあとに追いかける
    d = make_doc(["/A<</S/GoTo/D(s)>>", "/Dest[{3}/XYZ 0 242 0]"])
    d.xref_set_key(d.pdf_catalog(), "Names", f"<</Dests<</Names[(s)[{d[3].xref} 0 R/XYZ 0 242 0]]>>>>")
    d.xref_set_key(d.pdf_catalog(), "Dests", "<</zz[0/Fit]>>")
    d = reopen(d)
    for change, want in ((lambda: None, 3), (lambda: d.delete_page(1), 2), (lambda: d.new_page(1), 3), (lambda: d.new_page(1), 4)):
        change()
        assert [k.page for k in links.page_links(d, 0)] == [want, want], want
    print("  internal links OK")


def test_hit_and_rotation():
    d = make_doc(["/Dest[{2}/Fit]"], rotate={0: 90})
    r = links.page_links(d, 0)[0].rect
    # 左下原点 (72..200, 600..620) は、90° 回転後の表示座標で x = 600..620, y = 72..200
    assert [round(v) for v in r] == [600, 72, 620, 200], r
    items = links.page_links(d, 0)
    assert links.link_at(items, (610, 100)) is items[0] and links.link_at(items, (10, 10)) is None
    big, small = links.Link(fitz.Rect(0, 0, 100, 100), "page", 1), links.Link(fitz.Rect(40, 40, 60, 60), "page", 2)
    assert links.link_at([big, small], (50, 50)) is small and links.link_at([small, big], (50, 50)) is small
    print("  hit test OK")


def test_external():
    c = links.classify_external
    for ok in ("https://example.com/a?b=1&c=2", "HTTP://example.com", "mailto:a@example.com"):
        assert c(ok) == ("uri", ok, -1, ""), ok
    assert c("mailto:a@b.c?subject=x&attach=C:/secret&Attachment=y&cc=d@e")[1] == "mailto:a@b.c?subject=x&cc=d@e", "添付の指定は渡さない"
    assert c("file://www.example.com/x#s")[:2] == ("uri", "http://www.example.com/x#s"), "http:// の無い www."
    assert c("file:../b/%E8%B3%87%E6%96%99.pdf#page=3&zoom=nan,0,0") == ("file", "../b/資料.pdf", 2, "")
    assert c("file:///C:/docs/a.PDF")[:3] == ("file", "C:/docs/a.PDF", 0)
    assert c("file://#page=4")[::2] == ("page", 3), "ページ番号だけ"
    for bad in ("javascript:alert(1)", "vbscript:x", "ms-msdt:/id", "data:text/html,x", "ftp://h/x", "search-ms:q", "tel:119",
                "file:///C:/Windows/System32/calc.exe", "file:calc.exe#page=1", "file:a.pdf.lnk", "file:a.pdf%00.exe", "file:a.bat",
                "file://server/share/", "https://", "https:///x", "mailto:", "https://evil.test\\@bank.example/", "mailto:%0d%0aBcc:x@y", "java\nscript:alert(1)", " \tjavascript:x", "C:\\x.exe"):
        assert c(bad)[0] == "blocked", (bad, c(bad))
    print("  external links OK")


def test_text_and_paths():
    assert links.clean_text("a\u202egpj.exe\u200b\x07") == "agpj.exe", "見た目をごまかす文字を取り除く"
    t = links.clean_text("https://h/" + "a" * 1000 + "END")
    assert len(t) < 320 and t.startswith("https://h/") and t.endswith("END")
    base = os.path.join(os.path.abspath(os.sep), "docs", "in", "a.pdf")
    want = os.path.join(os.path.abspath(os.sep), "docs", "b.pdf")
    assert links.resolve_file("../b.pdf", base) == want == links.resolve_file("..\\b.pdf", base)
    assert links.resolve_file("b.pdf", None) is None
    # Windows のパス（どの OS でも確かめられるように windows=True を渡す）
    win = "C:\\docs\\in\\a.pdf"
    for target, want in (("../b.pdf", "C:\\docs\\b.pdf"), ("D:\\x\\b.pdf", "D:\\x\\b.pdf"), ("/D/x/b.pdf", "D:\\x\\b.pdf"),
                         ("\\\\srv\\s\\b.pdf", "\\\\srv\\s\\b.pdf"), ("/srv/s/b.pdf", "\\\\srv\\s\\b.pdf")):
        assert links.resolve_file(target, win, windows=True) == want, (target, links.resolve_file(target, win, windows=True))
    assert links.resolve_file("b.pdf", "\\\\srv\\s\\d\\a.pdf", windows=True) == "\\\\srv\\s\\d\\b.pdf"
    for uri in ("file:///%5C%5Csrv%5Cs%5Cb.pdf", "file:////srv/s/b.pdf", "file:%5C%5Csrv%5Cs%5Cb.pdf"):
        assert links.resolve_file(links.classify_external(uri)[1], win, windows=True) == "\\\\srv\\s\\b.pdf", uri
    assert links.resolve_file("/x/b.pdf", None, windows=False) == "/x/b.pdf"
    d = links.describe
    r = fitz.Rect(0, 0, 1, 1)
    assert "3 ページ" in d(links.Link(r, "page", 2)) and "https://h" in d(links.Link(r, "uri", target="https://h"))
    assert "開けません" in d(links.Link(r, "blocked", target="x", reason="理由"))
    print("  text / paths OK")


def test_carry():
    """抽出・挿入しても、文書内のリンクが同じ場所から同じ行き先へ残る。"""
    import tempfile

    from pdfmodel import PdfModel
    tmp = tempfile.mkdtemp()
    src, out = os.path.join(tmp, "s.pdf"), os.path.join(tmp, "o.pdf")

    def show(d, i):
        return [(k.kind, k.page, k.y and round(k.y), [round(v) for v in k.rect]) for k in links.page_links(d, i)]
    for rot, crop in ((0, None), (90, None), (180, "[50 100 500 700]"), (270, "[50 100 500 700]")):
        d = make_doc(["/Dest[{2}/XYZ 100 442 0]", "/A<</S/URI/URI(https://e.test/)>>", "/Dest[{4}/Fit]", "/A<</S/GoTo/D(s)>>", "/Dest[{0}/Fit]"],
                     rotate={0: rot, 2: rot, 3: rot})
        d.xref_set_key(d.pdf_catalog(), "Names", f"<</Dests<</Names[(s)[{d[3].xref} 0 R/XYZ 100 242 0]]>>>>")
        if crop:
            for i in (0, 2, 3):
                d.xref_set_key(d[i].xref, "CropBox", crop)
        d.save(src)
        m = PdfModel()
        m.open(src)
        want = sorted(show(m.doc, 0), key=str)
        assert len(want) == 5
        m.extract([0, 1, 2, 3, 4], out)
        got = sorted(show(fitz.open(out), 0), key=str)
        assert [(k[0], k[1], k[2] or 0, k[3]) for k in got] == [(k[0], k[1], k[2] or 0, k[3]) for k in want], (rot, got, want)
        # 3 ページ目を抜いて抽出: そこへのリンクだけが消え、残りは新しいページ番号へ
        m.extract([0, 3, 4], out)
        assert sorted(k[1] for k in show(fitz.open(out), 0)) == [-1, 0, 1, 2], show(fitz.open(out), 0)
        # 途中・末尾への挿入
        for at, first in ((None, 2), (1, 1)):
            m2 = PdfModel()
            m2.new()
            m2.doc.new_page(); m2.doc.new_page()
            m2.insert_file(src, at)
            got = sorted((k[0], k[1] - first if k[0] == "page" else -1, k[2] or 0, k[3]) for k in show(m2.doc, first))
            assert got == sorted((k[0], k[1], k[2] or 0, k[3]) for k in want), (rot, at, got, want)
            assert not links.page_links(m2.doc, 0)
            m2.undo()
            assert m2.page_count == 2
    print("  extract / insert keep links OK")


if __name__ == "__main__":
    test_carry()
    test_internal()
    test_hit_and_rotation()
    test_external()
    test_text_and_paths()
    print("links tests passed")
