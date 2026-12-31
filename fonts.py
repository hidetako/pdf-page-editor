"""書き込み用フォント（Qt 非依存）。

文字の書き込み（テキスト注釈）の見た目を、PDF に埋め込んだフォントで描くための部品。
- 「標準ゴシック」は PyMuPDF 内蔵の日本語フォント（どの PC でも使える）
- それ以外は PC に入っている TrueType フォント（メイリオなど）。ファイルを読んで、使った文字だけを PDF に埋め込む
- 埋め込めないフォント（必要な文字だけに絞れず PDF が極端に大きくなるもの）は一覧に出さない
"""
from __future__ import annotations

import functools
import html
import json
import os
import re
import unicodedata

import pymupdf as fitz

BUILTIN = "builtin"
PAD = 3.0            # テキストボックスの内側の余白 (pt)
MAX_SUBSET_BYTES = 600_000   # 1 つのテキストボックスがこれより大きくなるフォントは使わない
BORDER_STYLES = ("solid", "dotted", "double")     # 枠の線: 1 本線 / 点線 / 2 重線


def border_thickness(border, border_width: float = 1.0, border_style: str = "solid") -> float:
    """枠が占める厚み (pt)。2 重線は「線・すき間・線」で太さの 3 倍。枠なしは 0。"""
    if border is None or border_width <= 0:
        return 0.0
    return border_width * (3.0 if border_style == "double" else 1.0)


def box_pad(border=None, border_width: float = 1.0, border_style: str = "solid") -> float:
    """テキストボックスの内側の余白 (pt)。太い枠・2 重線のときは、枠が文字に重ならないよう広げる
    （1 pt までの枠は従来どおり PAD の中に収める）。"""
    return PAD + max(0.0, border_thickness(border, border_width, border_style) - 1.0)

# (キー, 表示名, 候補ファイル名)。Windows の標準フォントのうち TrueType 形式のゴシック系
_CANDIDATES: list[tuple[str, str, tuple[str, ...]]] = [
    ("meiryo", "メイリオ", ("meiryo.ttc",)),
    ("meiryo-bold", "メイリオ 太字", ("meiryob.ttc",)),
    ("yugothic", "游ゴシック", ("YuGothR.ttc", "YuGothM.ttc")),
    ("yugothic-bold", "游ゴシック 太字", ("YuGothB.ttc",)),
    ("bizudgothic", "BIZ UDゴシック", ("BIZ-UDGothicR.ttc",)),
    ("msgothic", "MS ゴシック", ("msgothic.ttc",)),
]
LABELS = {BUILTIN: "標準ゴシック", **{k: label for k, label, _ in _CANDIDATES}}

_paths: dict[str, str] = {}                 # キー → フォントファイルのパス（PC のフォント）
_data: dict[str, bytes] = {}                # キー → フォントの中身
_archives: dict[str, fitz.Archive] = {}     # キー → HTML 描画エンジンに渡す入れ物（中身はメモリ上）
_font_objs: dict[str, fitz.Font] = {}
_available: list[tuple[str, str]] | None = None
_cache_file: str | None = None              # 「埋め込めるか」の確認結果を覚えておくファイル（無ければ毎回確かめる）


def set_cache_file(path: str | None) -> None:
    """フォントの確認結果を保存するファイルを決める。確認は 1 フォントあたり 1 秒近くかかることがあるので、
    アプリでは保存しておき、フォントファイルが変わらない限り 2 回目以降は確かめ直さない。"""
    global _cache_file
    _cache_file = path


def font_dirs() -> list[str]:
    """フォントを探すフォルダー。PDFPE_FONT_DIRS（os.pathsep 区切り）を最優先にする。
    PDFPE_FONT_DIRS_ONLY=1 なら PC のフォントフォルダーは見ない（テストで実機のフォントに左右されないように）。"""
    dirs = [d for d in os.environ.get("PDFPE_FONT_DIRS", "").split(os.pathsep) if d]
    if os.environ.get("PDFPE_FONT_DIRS_ONLY") == "1":
        return [d for d in dirs if os.path.isdir(d)]
    windir = os.environ.get("WINDIR") or os.environ.get("SystemRoot")
    if windir:
        dirs.append(os.path.join(windir, "Fonts"))
    local = os.environ.get("LOCALAPPDATA")
    if local:
        dirs.append(os.path.join(local, "Microsoft", "Windows", "Fonts"))
    return [d for d in dirs if os.path.isdir(d)]


def font_path(key: str) -> str | None:
    """PC のフォントのファイルのパス。内蔵フォント・見つからないフォントは None。"""
    if key in _paths:
        return _paths[key]
    for k, _label, names in _CANDIDATES:
        if k != key:
            continue
        for d in font_dirs():
            for name in names:
                path = os.path.join(d, name)
                if os.path.isfile(path):
                    _paths[key] = path
                    return path
    return None


def _font_data(key: str) -> bytes:
    """フォントの中身。ファイルは Python で読む（フォルダー名に日本語が入っていても確実に読めるように）。"""
    if key not in _data:
        path = font_path(key) if key != BUILTIN else None
        if path is None:
            _data[key] = fitz.Font("japan").buffer
        else:
            with open(path, "rb") as f:
                _data[key] = f.read()
    return _data[key]


def _archive(key: str) -> fitz.Archive:
    if key not in _archives:
        arch = fitz.Archive()
        arch.add(_font_data(key), "font.bin")
        _archives[key] = arch
    return _archives[key]


def _load_cache() -> dict:
    if not _cache_file:
        return {}
    try:
        with open(_cache_file, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_cache(cache: dict) -> None:
    if not _cache_file:
        return
    try:
        os.makedirs(os.path.dirname(_cache_file), exist_ok=True)
        tmp = _cache_file + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=1)
        os.replace(tmp, _cache_file)
    except OSError:
        pass


def _check(key: str) -> bool:
    """実際に 1 回描いてみて、必要な文字だけに絞って埋め込めるフォントか確かめる。"""
    try:
        src, _w, _h = _render("確認 ABC 123", key, 12, (0, 0, 0))
        size = len(src.tobytes(garbage=3, deflate=True))
        text = src[0].get_text()
        src.close()
        return size <= MAX_SUBSET_BYTES and "確認" in text
    except Exception:
        return False


def _usable(key: str, cache: dict) -> bool:
    path = font_path(key)
    if path is None:
        return False
    try:
        st = os.stat(path)
        stamp = [path, st.st_size, int(st.st_mtime), fitz.VersionBind]
    except OSError:
        return False
    hit = cache.get(key)
    if isinstance(hit, dict) and hit.get("file") == stamp and isinstance(hit.get("ok"), bool):
        return hit["ok"]
    ok = _check(key)
    if not ok:                                  # 使わないフォントの中身は持ち続けない
        _data.pop(key, None); _archives.pop(key, None); _font_objs.pop(key, None)
    cache[key] = {"file": stamp, "ok": ok}
    return ok


def available_fonts(refresh: bool = False) -> list[tuple[str, str]]:
    """使えるフォントの (キー, 表示名) 一覧。先頭は必ず標準ゴシック。"""
    global _available
    if _available is None or refresh:
        if refresh:
            _paths.clear(); _data.clear(); _archives.clear(); _font_objs.clear(); font_for.cache_clear()
        cache = _load_cache()
        before = json.dumps(cache, sort_keys=True)
        out = [(BUILTIN, LABELS[BUILTIN])]
        for key, label, _names in _CANDIDATES:
            if _usable(key, cache):
                out.append((key, label))
        if json.dumps(cache, sort_keys=True) != before:
            _save_cache(cache)
        _available = out
    return list(_available)


def resolve(key: str | None) -> str:
    """使えないキー（他の PC で作った注釈のフォントなど）は標準ゴシックに置き換える。"""
    keys = [k for k, _ in available_fonts()]
    return key if key in keys else BUILTIN


def _font(key: str) -> fitz.Font:
    if key not in _font_objs:
        _font_objs[key] = fitz.Font(fontbuffer=_font_data(key))
    return _font_objs[key]


# ---------------------------------------------------------------- フォントに無い字
MISSING = "〓"                      # どのフォントにも無い字の代わり（活字の「ゲタ」）
_MARKED_KANA = re.compile(".[\u3099\u309a]")


def clean(text: str) -> str:
    """描く前の下ごしらえ。制御文字・見えない文字・字形の指定（異体字セレクタ）を除く（混じると、全体が描かれなかったり
    別の字になったりする）。「か」と濁点が別々の文字（Mac のファイル名など）は 1 文字にまとめる。"""
    text = _MARKED_KANA.sub(lambda m: unicodedata.normalize("NFC", m.group()), text.replace("\r\n", "\n").replace("\r", "\n"))
    return "".join(c for c in text if c in "\n\t" or not (
        ord(c) < 32 or 127 <= ord(c) < 160 or 0xFE00 <= ord(c) <= 0xFE0F or 0xE0100 <= ord(c) <= 0xE01EF or unicodedata.category(c) == "Cf"))


@functools.lru_cache(maxsize=8192)
def font_for(ch: str, key: str = BUILTIN, fallback: bool = False) -> str | None:
    """ch を描けるフォントのキー。まず key、無ければ内蔵フォントと PC のほかのフォントから探す。どれにも無ければ None。
    fallback は、絵文字などを MuPDF の予備のフォントで描ける場面（文字の書き込み）で True にする。"""
    if ch.isspace():
        return key
    for k in dict.fromkeys([key, BUILTIN, *(c[0] for c in _CANDIDATES)]):
        try:
            if (k == BUILTIN or font_path(k)) and _font(k).has_glyph(ord(ch), fallback=fallback):
                return k
        except Exception:               # 読めないフォントは飛ばす
            continue
    return None


def missing_chars(text: str, key: str = BUILTIN, fallback: bool = False) -> str:
    """この PC のどのフォントにも無く、〓 になる字。"""
    return "".join(dict.fromkeys(c for c in clean(text) if font_for(c, key, fallback) is None))


def runs(text: str, key: str = BUILTIN, fallback: bool = False) -> list[tuple[str, str]]:
    """文字列を (フォントのキー, 続き文字) に分ける。どのフォントにも無い字は 〓 にする。"""
    out: list[tuple[str, str]] = []
    for ch in clean(text):
        k = font_for(ch, key, fallback)
        if k is None:
            k, ch = font_for(MISSING, key) or BUILTIN, MISSING
        if out and out[-1][0] == k:
            out[-1] = (k, out[-1][1] + ch)
        else:
            out.append((k, ch))
    return out


def _css(key: str, fontsize: float, color: tuple[float, float, float], text: str = "") -> tuple[str, fitz.Archive]:
    rgb = "#%02x%02x%02x" % tuple(max(0, min(255, round(c * 255))) for c in color[:3])
    css = ("@font-face {font-family: ppe; src: url(font.bin);} "
           f"body {{font-family: ppe; font-size: {fontsize:g}pt; color: {rgb}; margin: 0; padding: 0;}} "
           "p {margin: 0; padding: 0; white-space: pre-wrap; overflow-wrap: break-word;}")
    others = sorted({k for k, _ in runs(text, key, True)} - {key})
    if not others:
        return css, _archive(key)
    arch = fitz.Archive()
    arch.add(_font_data(key), "font.bin")
    for k in others:                    # 選んだフォントに無い字のための、別のフォント
        arch.add(_font_data(k), f"{k}.bin")
        css = f"@font-face {{font-family: {k}; src: url({k}.bin);}} " + css
    return css, arch


def _html(text: str, key: str) -> str:
    def line(ln: str) -> str:
        return "".join(html.escape(s) if k == key else f'<span style="font-family: {k}">{html.escape(s)}</span>'
                       for k, s in runs(ln, key, True))
    lines = [line(ln) or "&#160;" for ln in clean(text).split("\n")]
    return "<p>" + "<br/>".join(lines) + "</p>"


def measure(text: str, key: str, fontsize: float, wrap_width: float | None = None,
            max_width: float = 2000.0, pad: float = PAD) -> tuple[float, float]:
    """テキストボックスの (幅, 高さ) pt。wrap_width 指定時はその幅で折り返したときの高さを返す。
    pad は内側の余白（太い枠のときは box_pad() で求めた値を渡す）。"""
    return _measure(text, resolve(key), fontsize, wrap_width, max_width, pad)


def _measure(text: str, key: str, fontsize: float, wrap_width: float | None, max_width: float,
             pad: float = PAD) -> tuple[float, float]:
    parts = [runs(ln, key, True) for ln in clean(text).split("\n")]
    if wrap_width is None:
        natural = max((sum(_font(k).text_length(s, fontsize) for k, s in ln) for ln in parts), default=0.0)
        width = min(max_width, natural + 2 * pad + 2.0)
    else:
        width = wrap_width
    # 一番幅の広い字（絵文字は全角より広い）が入る幅は確保する。足りないと何も描けない
    widest = max((_font(k).text_length(c, fontsize) for ln in parts for k, s in ln for c in set(s)), default=0.0)
    width = max(width, max(fontsize, widest + 0.5) + 2 * pad)
    css, arch = _css(key, fontsize, (0, 0, 0), text)
    story = fitz.Story(html=_html(text, key), user_css=css, archive=arch)
    _more, filled = story.place(fitz.Rect(0, 0, width - 2 * pad, 100000))
    height = max(fitz.Rect(filled).height, fontsize * 1.2) + 2 * pad
    return width, height


def render_text_pdf(text: str, key: str, fontsize: float, color: tuple[float, float, float],
                    wrap_width: float | None = None, fill: tuple[float, float, float] | None = None,
                    border: tuple[float, float, float] | None = None, border_width: float = 1.0,
                    rotation: int = 0, max_width: float = 2000.0, border_style: str = "solid") -> tuple[fitz.Document, float, float]:
    """テキストボックス 1 つぶんの小さな PDF を作る。戻り値は (PDF, 幅, 高さ)。幅・高さは回転前の表示上の大きさ。

    fill は背景の色、border は枠の色（None なら無し）。border_style は "solid"（1 本線）/ "dotted"（点線）/ "double"（2 重線）。
    フォントは使った文字だけに絞って埋め込む。rotation（ページの回転）が 0 以外のときは、
    回転したページの上で正立して見えるよう、あらかじめ逆向きに回した PDF を返す。
    """
    return _render(text, resolve(key), fontsize, color, wrap_width, fill, border, border_width, rotation, max_width, border_style)


def _draw_box(page, fill, border, border_width: float, border_style: str) -> None:
    """背景と枠を描く。枠はボックスの内側に収める。"""
    r = page.rect
    if fill is not None:
        page.draw_rect(r, color=None, fill=fill, width=0)
    if border is None or border_width <= 0:
        return
    w = border_width
    if border_style == "double":
        for inset in (w / 2, w * 2.5):               # 外側の線と内側の線（あいだに線 1 本ぶんのすき間）
            page.draw_rect(r + (inset, inset, -inset, -inset), color=border, width=w)
    elif border_style == "dotted":
        dash, gap = (w, w * 2) if w >= 1 else (1.0, 1.5)      # 細い線は、点が小さくなりすぎないようにする
        page.draw_rect(r + (w / 2, w / 2, -w / 2, -w / 2), color=border, width=w, dashes=f"[{dash:g} {gap:g}] 0")
    else:
        page.draw_rect(r + (w / 2, w / 2, -w / 2, -w / 2), color=border, width=w)


def _render(text: str, key: str, fontsize: float, color, wrap_width=None, fill=None, border=None,
            border_width: float = 1.0, rotation: int = 0, max_width: float = 2000.0,
            border_style: str = "solid") -> tuple[fitz.Document, float, float]:
    if border_style not in BORDER_STYLES:
        border_style = "solid"
    pad = box_pad(border, border_width, border_style)
    w, h = _measure(text, key, fontsize, wrap_width, max_width, pad)
    css, arch = _css(key, fontsize, color, text)
    tmp = fitz.open()
    page = tmp.new_page(width=w, height=h)
    _draw_box(page, fill, border, border_width, border_style)
    # 測った高さちょうどの枠だと、小数の丸めで「収まらない」とされて何も描かれないことがある。下の余白の分だけ余裕を持たせる
    spare, _scale = page.insert_htmlbox(page.rect + (pad, pad, -pad, -pad + min(pad, 2.0)), _html(text, key), css=css, archive=arch, scale_low=1)
    if spare < 0:
        raise ValueError("文字を枠の中に描けませんでした。")
    tmp.subset_fonts()
    if rotation % 360:
        rot = rotation % 360
        turned = fitz.open()
        swap = rot in (90, 270)
        tp = turned.new_page(width=h if swap else w, height=w if swap else h)
        tp.show_pdf_page(tp.rect, tmp, 0, rotate=rot)
        tmp.close()
        return turned, w, h
    return tmp, w, h
