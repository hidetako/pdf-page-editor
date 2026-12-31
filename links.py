"""PDF の中のリンクの読み取りと、行き先の判定（Qt 非依存）。

PDF は外から届くものなので、リンクの行き先は信用しない。開けるのは次の 3 種類だけにする。
- page: 同じ文書の中のページ（高さが分かればその位置）
- uri : http / https / mailto
- file: 別の PDF ファイル
それ以外（プログラムの起動・JavaScript・PDF 以外のファイルなど）は blocked として、開かずに理由を知らせる。
"""
from __future__ import annotations

import math
import ntpath
import os
import posixpath
import re
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

import pymupdf as fitz

SAFE_SCHEMES = ("http", "https", "mailto")
# 見た目をごまかせる文字（制御文字・書字方向の指定・幅の無い文字）。画面に出す前に取り除く
_INVISIBLE_RE = re.compile("[\x00-\x1f\x7f-\x9f\u061c\u200b-\u200f\u2028-\u202e\u2060-\u2069\ufeff]")


@dataclass
class Link:
    rect: fitz.Rect             # 表示座標（回転後）
    kind: str                   # "page" / "uri" / "file" / "blocked"
    page: int = -1              # 0 始まり（kind が page / file のとき）
    y: float | None = None      # 行き先ページの表示座標での高さ。None ならページの先頭
    target: str = ""            # uri: URL、file: PDF に書かれたパス、blocked: 元の文字列
    reason: str = ""            # blocked の理由


def clean_text(text: str, limit: int = 300) -> str:
    """画面に出すための文字列。見えない文字を取り除き、長すぎるものは途中を省く。"""
    text = _INVISIBLE_RE.sub("", text)
    if len(text) > limit:
        head = limit * 2 // 3
        text = text[:head] + " … " + text[-(limit - head):]
    return text


def _finite(v) -> float | None:
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _fragment_page(fragment: str) -> int:
    """"page=3&zoom=..." の 3 を 0 始まりで返す。無ければ 0。"""
    m = re.search(r"(?:^|&)page=(\d{1,7})", fragment)
    return max(0, int(m.group(1)) - 1) if m else 0


def _clean_mailto(uri: str) -> str:
    """mailto: から、宛先・件名・本文・CC・BCC だけを残す（ファイルを添付させる指定などを渡さない）。おかしければ空文字。"""
    address, _, query = uri[len("mailto:"):].partition("?")
    if _INVISIBLE_RE.search(unquote(address)):      # 改行を混ぜて、見えない宛先を足す手口
        return ""
    keep = [q for q in query.split("&") if q.split("=")[0].lower() in ("to", "cc", "bcc", "subject", "body")]
    if not address and not any(q.lower().startswith("to=") for q in keep):
        return ""
    return "mailto:" + address + ("?" + "&".join(keep) if keep else "")


def classify_external(uri: str) -> tuple[str, str, int, str]:
    """文書の外へのリンクを (kind, target, page, reason) にする。"""
    uri = _INVISIBLE_RE.sub("", uri).strip()
    m = re.match(r"([A-Za-z][A-Za-z0-9+.\-]*):", uri)
    scheme = m.group(1).lower() if m else ""
    if scheme in SAFE_SCHEMES:
        if scheme == "mailto":
            uri = _clean_mailto(uri)
            ok = bool(uri)
        else:
            # 「\\」は、ソフトによって「/」と読まれたり読まれなかったりして、接続先を偽るのに使えるので受け付けない
            try:
                ok = bool(urlsplit(uri).hostname) and "\\" not in urlsplit(uri).netloc
            except ValueError:
                ok = False
        return ("uri", uri, -1, "") if ok else ("blocked", uri, -1, "行き先の書き方が正しくありません")
    if scheme and scheme != "file":
        return "blocked", uri, -1, f"「{scheme}:」のリンクは、安全のため開きません"
    path, _, fragment = (uri[len("file:"):] if scheme else uri).partition("#")
    # MuPDF は、種類の書かれていない行き先（www.example.com や other.pdf）に file:// を付けて返す
    if path.startswith("//"):
        path = path[2:]
        if path.lower().startswith("www."):
            return "uri", "http://" + path + (f"#{fragment}" if fragment else ""), -1, ""
    path = unquote(path)
    if re.match(r"/([A-Za-z]:|[\\/]{2})", path):       # file:///C:/... → C:/... 、file:///\\server\... → \\server\...
        path = path[1:]
    path = _INVISIBLE_RE.sub("", path)
    if not path:
        return "page", "", _fragment_page(fragment), ""      # "#page=3" だけのリンク
    if os.path.splitext(path)[1].lower() != ".pdf":
        return "blocked", path, -1, "PDF 以外のファイルやプログラムへのリンクは、安全のため開きません"
    return "file", path, _fragment_page(fragment), ""


def _names(doc: fitz.Document) -> dict:
    """名前付きの行き先の一覧。PyMuPDF は最初の結果を覚えたままにするので、ページを足し引きした後も正しいよう、毎回取り直す。"""
    if hasattr(doc, "_resolved_names"):
        del doc._resolved_names
    try:
        return doc.resolve_names()
    except Exception:
        return {}


def _resolve_internal(doc: fitz.Document, uri: str, names: dict | None = None) -> tuple[int, float | None]:
    """"#..." の行き先を (ページ番号, 高さ) にする。見つからなければ (-1, None)。names は _names の結果（使い回し用）。"""
    try:
        page, _x, y = doc.resolve_link(uri)
    except Exception:
        page, y = -1, None
    if isinstance(page, int) and 0 <= page < doc.page_count:
        return page, _finite(y)
    m = re.match(r"#nameddest=([^&]*)", uri)
    if not m:
        return -1, None
    # 古い形式と新しい形式の名前の一覧が両方ある PDF では、MuPDF が片方しか調べない。もう一方も調べる
    dest = (_names(doc) if names is None else names).get(unquote(m.group(1)))
    if not dest or not 0 <= dest.get("page", -1) < doc.page_count:
        return -1, None
    if "dest" in dest or not any(dest.get("to") or ()):     # /Fit など、位置の指定が無いもの（(0, 0) で返る）
        return dest["page"], None
    # こちらの座標は PDF の座標（左下が原点・回転前・切り抜き前）なので、表示座標の高さに直す
    p = doc[dest["page"]]
    x, y = dest["to"]
    box, media = p.cropbox, p.mediabox
    top = media.y1 - box.y0
    return dest["page"], _finite({0: top - y, 90: x - box.x0, 180: y - (top - box.height), 270: box.x1 - x}[p.rotation % 360])


def page_links(doc: fitz.Document, index: int) -> list[Link]:
    """ページにあるリンクの一覧。"""
    page = doc[index]
    out: list[Link] = []
    names = None
    item = page.load_links()
    while item:
        rect, uri = fitz.Rect(item.rect).normalize(), item.uri or ""
        if not rect.is_empty and uri:
            if uri.startswith("#"):
                kind, target, dest, reason = "page", "", None, ""
            else:
                kind, target, dest, reason = classify_external(uri)
            if kind == "page":
                if names is None and uri.startswith("#nameddest="):
                    names = _names(doc)
                n, y = _resolve_internal(doc, uri, names) if dest is None else (dest, None)
                if 0 <= n < doc.page_count:
                    out.append(Link(rect, "page", n, y))
                else:
                    out.append(Link(rect, "blocked", target=uri, reason="行き先のページが、この文書にありません"))
            else:
                out.append(Link(rect, kind, dest, None, target, reason))
        item = item.next
    return out


def carry_links(src: fitz.Document, dst: fitz.Document, pages: dict[int, int]) -> int:
    """ページを別の文書へ写したときに消える、文書内のリンクを付け直す。付け直した数を返す。
    pages は {src のページ番号: dst のページ番号}。行き先のページを写していないリンクは付けない。"""
    from signing import display_box_to_pdf
    n = 0
    for i, j in pages.items():
        page = dst[j]
        for old_link in page.get_links():       # 写ったものも高さが狂うことがあるので、いったん外してすべて付け直す
            if old_link["kind"] in (fitz.LINK_GOTO, fitz.LINK_NAMED):
                page.delete_link(old_link)
        added = []
        for k in page_links(src, i):
            if k.kind != "page" or k.page not in pages:
                continue
            target = dst[pages[k.page]]
            where = "null null null"
            if k.y is not None:
                x, y, _x, _y = display_box_to_pdf(target, fitz.Rect(0, k.y, 0, k.y))
                where = f"{x:.2f} {y:.2f} 0"
            box = " ".join(f"{v:.2f}" for v in display_box_to_pdf(page, k.rect))
            xref = dst.get_new_xref()
            dst.update_object(xref, f"<</Type/Annot/Subtype/Link/Rect[{box}]/Border[0 0 0]/Dest[{target.xref} 0 R/XYZ {where}]>>")
            added.append(xref)
        if added:
            kind, val = dst.xref_get_key(page.xref, "Annots")
            if kind == "xref":          # 注釈の一覧が別のオブジェクトにある形
                val = dst.xref_object(int(val.split()[0]), compressed=True)
            old = val.strip()[1:-1] if val.strip().startswith("[") else ""
            dst.xref_set_key(page.xref, "Annots", "[" + old + " " + " ".join(f"{x} 0 R" for x in added) + "]")
            n += len(added)
    return n


def link_at(items: list[Link], point: tuple[float, float]) -> Link | None:
    """表示座標 point にあるリンク。重なっていれば、小さいほう（目次の行全体と、その中の番号など）。"""
    p = fitz.Point(*point)
    hits = [k for k in items if k.rect.contains(p)]
    return min(hits, key=lambda k: k.rect.width * k.rect.height) if hits else None


def resolve_file(target: str, base_path: str | None, windows: bool = os.name == "nt") -> str | None:
    """リンク先の PDF の絶対パス。相対パスは、開いている PDF のフォルダを基準にする。基準が無ければ None。
    ここではファイルの有無を調べない（確認の前に、知らないサーバーへ接続しに行かないため）。"""
    mod = ntpath if windows else posixpath
    path = target.replace("\\", "/")
    if windows:
        # PDF の決まった書き方: /C/docs/a.pdf は C:\docs\a.pdf、/server/share/a.pdf は \\server\share\a.pdf
        if re.match(r"/[A-Za-z]/", path):
            path = path[1] + ":" + path[2:]
        elif re.match(r"/[^/]", path):
            path = "/" + path
    if re.match(r"[A-Za-z]:/", path) or path.startswith("/"):
        return mod.normpath(path)
    if not base_path:
        return None
    return mod.normpath(mod.join(mod.dirname(base_path if mod.isabs(base_path) else os.path.abspath(base_path)), path))


def describe(link: Link) -> str:
    """マウスを乗せたときの説明。"""
    if link.kind == "page":
        return f"クリックで {link.page + 1} ページへ移動"
    if link.kind == "uri":
        return f"クリックで開く: {clean_text(link.target)}"
    if link.kind == "file":
        return f"クリックで別の PDF を開く: {clean_text(link.target)}"
    return f"このリンクは開けません（{link.reason}）"
