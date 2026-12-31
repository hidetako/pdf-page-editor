"""しおり（目次、PDF のアウトライン）の項目を、1 つだけ足す・消す・名前を変える（Qt 非依存）。

PyMuPDF の set_toc() は目次全体を作り直す。そのとき、既にある項目の行き先（ページの中の位置）・Web へのリンク・色・太字が
失われるので、ここでは変える項目とその前後のつながりだけを書き換える。
"""
from __future__ import annotations

import pymupdf as fitz


def _ref(doc: fitz.Document, xref: int, key: str) -> int:
    """xref の key が指す番号。無ければ 0。"""
    kind, value = doc.xref_get_key(xref, key)
    return int(value.split()[0]) if kind == "xref" else 0


def _set(doc: fitz.Document, xref: int, key: str, target: int) -> None:
    doc.xref_set_key(xref, key, f"{target} 0 R" if target else "null")


def _root(doc: fitz.Document) -> int:
    return _ref(doc, doc.pdf_catalog(), "Outlines")


def _item(doc: fitz.Document, pos: int) -> int:
    """get_toc() の pos 番目の項目の番号。"""
    xrefs = doc.get_outline_xrefs()
    if not (0 <= pos < len(xrefs)):
        raise ValueError("目次の項目が見つかりません。")
    return xrefs[pos]


def _children(doc: fitz.Document, xref: int) -> list[int]:
    out: dict[int, None] = {}               # 順番を保ったまま、同じ番号に戻っていないか（輪になった壊れた目次）を速く調べる
    x = _ref(doc, xref, "First")
    while x and x not in out:
        out[x] = None
        x = _ref(doc, x, "Next")
    return list(out)


def _link(doc: fitz.Document, parent: int, items: list[int]) -> None:
    """items を parent の子として、この順につなぎ直す。"""
    for i, x in enumerate(items):
        _set(doc, x, "Parent", parent)
        _set(doc, x, "Prev", items[i - 1] if i else 0)
        _set(doc, x, "Next", items[i + 1] if i + 1 < len(items) else 0)
    _set(doc, parent, "First", items[0] if items else 0)
    _set(doc, parent, "Last", items[-1] if items else 0)


def _recount(doc: fitz.Document) -> None:
    """各項目の /Count（見えている子孫の数。閉じている項目はマイナス）を数え直す。"""
    root = _root(doc)
    order, stack, seen = [], [root], set()
    while stack:                            # 再帰にしない（階層の深い PDF で止まらないように）
        x = stack.pop()
        if x in seen:
            continue
        seen.add(x)
        order.append(x)
        stack.extend(_children(doc, x))
    visible: dict[int, int] = {}
    for x in reversed(order):
        kids = _children(doc, x)
        n = sum(1 + visible.get(k, 0) for k in kids)
        kind, value = doc.xref_get_key(x, "Count")
        closed = x != root and kind == "int" and int(value) < 0
        doc.xref_set_key(x, "Count", str(-n if closed else n) if kids else "null")
        visible[x] = 0 if closed else n


def mend(doc: fitz.Document) -> None:
    """つながりが壊れている目次を、読める項目だけで作り直す（1 つも読めなければ取り除く）。
    画面に出る項目は変わらないが、壊れたまま残っていると、ページの削除や文字の書き込みが失敗する。"""
    if not _root(doc):
        return
    toc = doc.get_toc(simple=True)
    if len(toc) == len(doc.get_outline_xrefs()):
        return
    doc.xref_set_key(doc.pdf_catalog(), "Outlines", "null")
    if toc:
        doc.set_toc(toc)


def add(doc: fitz.Document, page_index: int, title: str, before: int | None) -> None:
    """ページへの項目をレベル 1 に足す。before は get_toc() の番号（レベル 1 の項目）で、その前に入れる。None なら末尾。"""
    if not _root(doc) or not doc.get_outline_xrefs():
        doc.set_toc([[1, title, page_index + 1]])
        return
    root = _root(doc)
    page = doc[page_index]
    # 行き先は、画面で見たときのページの左上（回転・切り抜きのあるページでも先頭が出るように）
    p = fitz.Point(0, 0) * page.derotation_matrix
    x, y = page.cropbox.x0 + p.x, page.mediabox.y1 - page.cropbox.y0 - p.y
    items = _children(doc, root)
    at = items.index(_item(doc, before)) if before is not None else len(items)
    new = doc.get_new_xref()
    doc.update_object(new, f"<</Title{fitz.get_pdf_str(title)}/Dest[{page.xref} 0 R/XYZ {x:g} {y:g} 0]>>")
    _link(doc, root, items[:at] + [new] + items[at:])
    _recount(doc)


def remove(doc: fitz.Document, pos: int) -> None:
    """項目を 1 つ消す。子の項目は、消した場所に 1 つ上のレベルで残す。"""
    x = _item(doc, pos)
    parent = _ref(doc, x, "Parent") or _root(doc)
    items = _children(doc, parent)
    i = items.index(x)
    _link(doc, parent, items[:i] + _children(doc, x) + items[i + 1:])
    _recount(doc)


def rename(doc: fitz.Document, pos: int, title: str) -> None:
    doc.xref_set_key(_item(doc, pos), "Title", fitz.get_pdf_str(title))
