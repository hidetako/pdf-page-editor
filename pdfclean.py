"""PDF の内部の片付け（Qt 非依存）。消したページの中身を残さない、重ね合わせ（レイヤー）の表示・非表示を引き継ぐ、など。"""
from __future__ import annotations

import re

import pymupdf as fitz

_REF = re.compile(r"(\d+) \d+ R")


def _refs(doc: fitz.Document, xref: int, key: str) -> list[int]:
    """配列 key に直接並んでいる参照の番号（中に書かれた辞書や配列の中のものは除く）。"""
    kind, value = doc.xref_get_key(xref, key)
    if kind == "xref":
        value = doc.xref_object(int(value.split()[0]), compressed=True)
    elif kind != "array":
        return []
    if not value.lstrip().startswith("["):
        return []
    depth, flat = 0, []
    for part in re.split(r"(<<|>>|\[|\])", value.strip()[1:-1]):
        if part in ("<<", "["):
            depth += 1
        elif part in (">>", "]"):
            depth -= 1
        elif depth == 0:
            flat.append(part)
    return [int(m) for m in _REF.findall(" ".join(flat))]


def _set(doc: fitz.Document, xref: int, path: str, value: str) -> None:
    """path（"AcroForm/Fields" のような道順）の値を書き換える。途中の辞書が別のオブジェクトにあるときは、そちらを書き換える
    （xref_set_key に道順をそのまま渡すと、その場合に値が壊れる）。"""
    keys = path.split("/")
    i = 0
    while i < len(keys) - 1:
        kind, ref = doc.xref_get_key(xref, "/".join(keys[:i + 1]))
        if kind == "xref":
            xref, keys, i = int(ref.split()[0]), keys[i + 1:], 0
        else:
            i += 1
    doc.xref_set_key(xref, "/".join(keys), value)


def _set_refs(doc: fitz.Document, xref: int, path: str, items: list[int]) -> None:
    _set(doc, xref, path, "[" + " ".join(f"{x} 0 R" for x in items) + "]")


# ---------------------------------------------------------------- 消したページ
def scrub_removed_pages(doc: fitz.Document) -> int:
    """ページの一覧から外れたページの中身を空にする。空にしたページの数を返す。
    ページを消しても、入力欄や読み上げ用の構造（Word が付けるタグ）がそのページを指していると、文字も画像もファイルに残り、
    PDF を調べる道具で読めてしまう。"""
    live = {doc.page_xref(i) for i in range(doc.page_count)}
    dead: set[int] = set()
    linked: list[tuple[int, int]] = []          # (構造の要素, それが指すページ)
    for x in range(1, doc.xref_length()):
        try:
            if x not in live and doc.xref_get_key(x, "Type") == ("name", "/Page"):
                dead.add(x)
            kind, value = doc.xref_get_key(x, "Pg")
            if kind == "xref":
                linked.append((x, int(value.split()[0])))
        except Exception:                       # 壊れたオブジェクトは、書き出すときにも捨てられる
            continue
    if not dead:
        return 0
    gone = {a for p in dead for a in _refs(doc, p, "Annots")} - {a for p in live for a in _refs(doc, p, "Annots")}
    for x, page in linked:
        if page in dead:
            for key in ("Alt", "ActualText", "E", "T"):         # 読み上げ用の、文字の控え
                doc.xref_set_key(x, key, "null")
    _prune_fields(doc, gone)
    for x in dead | gone:
        doc.update_object(x, "<<>>")
    return len(dead)


def _prune_fields(doc: fitz.Document, gone: set[int]) -> None:
    """フォームの入力欄の一覧から、消えたページにあったものを外す。"""
    cat = doc.pdf_catalog()
    if doc.xref_get_key(cat, "AcroForm")[0] == "null" or not gone:
        return
    seen: set[int] = set()

    def keep(x: int) -> bool:
        if x in gone or x in seen:
            return False
        seen.add(x)
        kids = _refs(doc, x, "Kids")
        if not kids:
            return True
        left = [k for k in kids if keep(k)]
        if len(left) != len(kids):
            if not left:
                doc.update_object(x, "<<>>")    # ほかに置き場所の無い入力欄は、入っていた値ごと消す
                return False
            _set_refs(doc, x, "Kids", left)
        return True

    fields = _refs(doc, cat, "AcroForm/Fields")
    _set_refs(doc, cat, "AcroForm/Fields", [f for f in fields if keep(f)])
    if doc.xref_get_key(cat, "AcroForm/XFA")[0] != "null":
        _set(doc, cat, "AcroForm/XFA", "null")           # 同じ内容の控え。全ページの入力値が入っている


def drop_document_data(doc: fitz.Document) -> None:
    """ページを抜き出したファイルに、文書全体に付いていた情報（目次・添付ファイル・題名・行き先の名前など）を持ち込まない。
    ほかのページの内容が分かってしまうことがあるため。"""
    cat = doc.pdf_catalog()
    for key in ("Outlines", "Names", "Dests", "PageLabels", "OpenAction", "AA", "StructTreeRoot", "MarkInfo", "Threads", "Metadata",
                "Collection", "AF", "PieceInfo", "SpiderInfo", "DSS", "Perms", "PageMode"):
        if doc.xref_get_key(cat, key)[0] != "null":
            doc.xref_set_key(cat, key, "null")
    if doc.xref_get_key(cat, "AcroForm/XFA")[0] != "null":
        _set(doc, cat, "AcroForm/XFA", "null")
    doc.set_metadata({})


# ---------------------------------------------------------------- ページの並べ替え
def flatten_page_attributes(doc: fitz.Document) -> None:
    """上の階層から受け継いでいる用紙の大きさ・回転などを、各ページに直接書く。ページを別の階層へ動かすと、受け継ぐ値が変わるため。"""
    for i in range(doc.page_count):
        page = doc.page_xref(i)
        for key in ("Resources", "MediaBox", "CropBox", "Rotate"):
            if doc.xref_get_key(page, key)[0] != "null":
                continue
            x, seen = page, set()
            while x not in seen:
                seen.add(x)
                kind, value = doc.xref_get_key(x, "Parent")
                if kind != "xref":
                    break
                x = int(value.split()[0])
                kind, value = doc.xref_get_key(x, key)
                if kind != "null":
                    doc.xref_set_key(page, key, value)
                    break


# ---------------------------------------------------------------- 重ね合わせ（レイヤー）
_MARK = "PPEOff"


def mark_layers(doc: fitz.Document) -> None:
    """挿入する側の文書の層に、非表示かどうかの目印を付ける（ページを写すと、表示・非表示の設定だけが失われるため）。"""
    for x, info in (doc.get_ocgs() or {}).items():
        doc.xref_set_key(x, _MARK, "false" if info.get("on", True) else "true")


def adopt_layers(doc: fitz.Document, first_xref: int) -> bool:
    """first_xref 以降に写ってきた層を、文書の層の一覧に加える。加えたら True。"""
    new: list[tuple[int, bool]] = []
    for x in range(first_xref, doc.xref_length()):
        try:
            kind, value = doc.xref_get_key(x, _MARK)
        except Exception:                       # 挿入の途中で使われて消えた番号
            continue
        if kind == "bool":
            new.append((x, value == "true"))
            doc.xref_set_key(x, _MARK, "null")
    if not new:
        return False
    cat = doc.pdf_catalog()
    if doc.xref_get_key(cat, "OCProperties")[0] == "null":
        doc.xref_set_key(cat, "OCProperties", "<</OCGs[]/D<</Order[]/OFF[]>>>>")
    off = [x for x, hidden in new if hidden]
    _set_refs(doc, cat, "OCProperties/OCGs", _refs(doc, cat, "OCProperties/OCGs") + [x for x, _ in new])
    _set_refs(doc, cat, "OCProperties/D/OFF", _refs(doc, cat, "OCProperties/D/OFF") + off)
    if doc.xref_get_key(cat, "OCProperties/D/BaseState")[1] == "/OFF":
        _set_refs(doc, cat, "OCProperties/D/ON", _refs(doc, cat, "OCProperties/D/ON") + [x for x, hidden in new if not hidden])
    return True


# ---------------------------------------------------------------- 大きな図面の単位（UserUnit）
_UNIT = "PPEUserUnit"


def hide_user_units(doc: fitz.Document) -> None:
    """大きな図面のページにある「1 目盛りの大きさ」（UserUnit）を、開いている間だけ別の名前にしておく。
    PyMuPDF は座標の計算でこれを一部しか考えに入れず、押印や書き込みがずれるため。保存するときに戻す。"""
    for i in range(doc.page_count):
        x = doc.page_xref(i)
        kind, value = doc.xref_get_key(x, "UserUnit")
        if kind in ("int", "float", "real") and float(value) != 1:
            doc.xref_set_key(x, _UNIT, value)
            doc.xref_set_key(x, "UserUnit", "null")


def restore_user_units(doc: fitz.Document) -> None:
    for i in range(doc.page_count):
        x = doc.page_xref(i)
        kind, value = doc.xref_get_key(x, _UNIT)
        if kind != "null":
            doc.xref_set_key(x, "UserUnit", value)
            doc.xref_set_key(x, _UNIT, "null")


def user_unit(page: fitz.Page) -> float:
    kind, value = page.parent.xref_get_key(page.xref, _UNIT)
    try:
        return float(value) if kind != "null" else 1.0
    except ValueError:
        return 1.0
