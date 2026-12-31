"""印影や署名鍵を守るための小さな道具（Qt 非依存）。

- protect / unprotect: バイト列を、この PC のこのユーザーだけが戻せる形にする。
  Windows では DPAPI（ログインユーザーの資格情報に紐づく暗号化。鍵は OS が持つ）。
  それ以外の OS では、設定フォルダに置いた鍵ファイルで AES-GCM 暗号化する（開発・CI 用。DPAPI ほど強くはない）。
- PIN: 押印時の本人確認。PBKDF2-HMAC-SHA256 でハッシュだけを保存する。
- AuditLog: 押印・保存・PIN の失敗などの記録。1 行 1 件の JSON で、各行が直前の行のハッシュを持つ
  （途中の行を消す・書き換えると、それ以降の行の prev が合わなくなり、verify() で分かる）。
"""
from __future__ import annotations

import base64
import contextlib
import ctypes
import datetime as _dt
import getpass
import hashlib
import hmac
import json
import os
import secrets
import sys

MAGIC = b"PDFPE-SEC1\n"
_ENTROPY = b"PdfPageEditor stamps v1"
PIN_ITERATIONS = 200_000
PIN_MIN_LEN = 4


def user_name() -> str:
    for key in ("USERNAME", "USER"):
        if os.environ.get(key):
            return os.environ[key]
    try:
        return getpass.getuser()
    except Exception:
        return "unknown"


# ---------------------------------------------------------------- 暗号化（DPAPI / ローカル鍵）
class _DataBlob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.c_uint32), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _dpapi(data: bytes, encrypt: bool) -> bytes:
    """Windows の CryptProtectData / CryptUnprotectData。"""
    crypt32 = ctypes.windll.crypt32      # type: ignore[attr-defined]
    kernel32 = ctypes.windll.kernel32    # type: ignore[attr-defined]
    inp = _DataBlob(len(data), ctypes.cast(ctypes.create_string_buffer(data, len(data)), ctypes.POINTER(ctypes.c_char)))
    ent = _DataBlob(len(_ENTROPY), ctypes.cast(ctypes.create_string_buffer(_ENTROPY, len(_ENTROPY)), ctypes.POINTER(ctypes.c_char)))
    out = _DataBlob()
    flags = 0x01   # CRYPTPROTECT_UI_FORBIDDEN
    fn = crypt32.CryptProtectData if encrypt else crypt32.CryptUnprotectData
    ok = fn(ctypes.byref(inp), None, ctypes.byref(ent), None, None, flags, ctypes.byref(out))
    if not ok:
        raise OSError(ctypes.get_last_error() or "DPAPI failed")
    try:
        return ctypes.string_at(out.pbData, out.cbData)
    finally:
        kernel32.LocalFree(out.pbData)


def _local_key_path() -> str:
    from stamps import config_dir   # 循環を避けるため関数内で
    return os.path.join(config_dir(), "local.key")


def _local_key() -> bytes:
    path = _local_key_path()
    if os.path.exists(path):
        with open(path, "rb") as f:
            key = f.read()
        if len(key) == 32:
            return key
    key = secrets.token_bytes(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(key)
    return key


def _aes(data: bytes, encrypt: bool) -> bytes:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    key = _local_key()
    if encrypt:
        nonce = secrets.token_bytes(12)
        return nonce + AESGCM(key).encrypt(nonce, data, _ENTROPY)
    return AESGCM(key).decrypt(data[:12], data[12:], _ENTROPY)


def method() -> str:
    """この環境で使う保護方式。"dpapi"（Windows）か "local"（鍵ファイル）。環境変数 PDFPE_FORCE_LOCAL_KEY=1 で local を強制。"""
    if sys.platform == "win32" and os.environ.get("PDFPE_FORCE_LOCAL_KEY") != "1":
        return "dpapi"
    return "local"


def protect(data: bytes) -> bytes:
    m = method()
    payload = _dpapi(data, True) if m == "dpapi" else _aes(data, True)
    return MAGIC + m.encode("ascii") + b"\n" + payload


def is_protected(blob: bytes) -> bool:
    return blob.startswith(MAGIC)


def unprotect(blob: bytes) -> bytes:
    if not is_protected(blob):
        raise ValueError("保護された形式ではありません。")
    rest = blob[len(MAGIC):]
    m, _, payload = rest.partition(b"\n")
    m = m.decode("ascii")
    if m == "dpapi":
        if sys.platform != "win32":
            raise OSError("この印影ファイルは Windows の DPAPI で保護されています。作成した PC のユーザーでしか開けません。")
        return _dpapi(payload, False)
    if m == "local":
        return _aes(payload, False)
    raise ValueError(f"未知の保護方式: {m}")


def write_protected(path: str, data: bytes) -> None:
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(protect(data))
    os.replace(tmp, path)


def read_protected(path: str) -> bytes:
    """保護されたファイルを読む。保護されていない（以前の平文）ファイルはそのまま返す。"""
    with open(path, "rb") as f:
        blob = f.read()
    return unprotect(blob) if is_protected(blob) else blob


# ---------------------------------------------------------------- PIN
def hash_pin(pin: str, salt: bytes | None = None) -> dict:
    salt = salt or secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt, PIN_ITERATIONS)
    return {"salt": base64.b64encode(salt).decode("ascii"), "hash": base64.b64encode(digest).decode("ascii"),
            "iterations": PIN_ITERATIONS}


def verify_pin(pin: str, record: dict | None) -> bool:
    if not record or not pin:
        return False
    try:
        salt = base64.b64decode(record["salt"])
        digest = hashlib.pbkdf2_hmac("sha256", pin.encode("utf-8"), salt, int(record.get("iterations", PIN_ITERATIONS)))
        return hmac.compare_digest(digest, base64.b64decode(record["hash"]))
    except (KeyError, ValueError, TypeError):
        return False


def check_pin_format(pin: str) -> str | None:
    """PIN として使えなければ理由を返す。"""
    if len(pin) < PIN_MIN_LEN:
        return f"PIN は {PIN_MIN_LEN} 文字以上にしてください。"
    if any(ch.isspace() for ch in pin):
        return "PIN に空白は使えません。"
    return None


# ---------------------------------------------------------------- 押印などの記録
def file_sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


@contextlib.contextmanager
def _locked(path: str):
    """ほかのプロセスと同時に書かないための鍵。鍵を取れなくても、書き込みそのものは続ける。"""
    f = None
    try:
        f = open(path, "a+b")
        if sys.platform == "win32":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl
            fcntl.flock(f, fcntl.LOCK_EX)
    except OSError:
        pass
    try:
        yield
    finally:
        if f is not None:
            try:
                if sys.platform == "win32":
                    f.seek(0)
                    msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            except OSError:
                pass
            f.close()


class AuditLog:
    """追記専用の記録。各行は {"ts", "user", "event", ..., "prev"}。prev は直前の行（改行を除く）の SHA-256。"""

    GENESIS = "0" * 64

    def __init__(self, path: str):
        self.path = path

    def _last_hash(self) -> str:
        if not os.path.exists(self.path):
            return self.GENESIS
        last = b""
        with open(self.path, "rb") as f:
            for line in f:
                if line.strip():
                    last = line.rstrip(b"\r\n")
        return hashlib.sha256(last).hexdigest() if last else self.GENESIS

    def append(self, event: str, **data) -> dict:
        rec = {"ts": _dt.datetime.now().astimezone().isoformat(timespec="seconds"), "user": user_name(), "event": event}
        rec.update(data)
        with _locked(self.path + ".lock"):      # 2 つのウィンドウが同時に書くと、つながりが切れて「書き換え」に見える
            rec["prev"] = self._last_hash()
            line = json.dumps(rec, ensure_ascii=False)
            with open(self.path, "ab") as f:
                f.write((b"" if self._ends_with_newline() else b"\n") + line.encode("utf-8", "replace") + b"\n")
        return rec

    def _ends_with_newline(self) -> bool:
        """停電などで最後の行が途中で切れていると改行が無い。そのまま続けて書くと、新しい記録まで読めなくなる。"""
        try:
            with open(self.path, "rb") as f:
                if f.seek(0, os.SEEK_END) == 0:
                    return True
                f.seek(-1, os.SEEK_END)
                return f.read(1) == b"\n"
        except FileNotFoundError:
            return True

    def read(self) -> list[dict]:
        if not os.path.exists(self.path):
            return []
        out = []
        with open(self.path, encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except ValueError:
                    rec = None
                out.append(rec if isinstance(rec, dict) else {"event": "(壊れた行)", "raw": line})
        return out

    def verify(self) -> tuple[bool, int | None]:
        """(無傷か, 最初に合わなくなった行番号(1 始まり))。"""
        if not os.path.exists(self.path):
            return True, None
        prev = self.GENESIS
        with open(self.path, "rb") as f:
            for no, raw in enumerate(f, start=1):
                raw = raw.rstrip(b"\r\n")
                if not raw.strip():
                    continue
                try:
                    rec = json.loads(raw.decode("utf-8"))
                except ValueError:
                    return False, no
                if not isinstance(rec, dict) or rec.get("prev") != prev:
                    return False, no
                prev = hashlib.sha256(raw).hexdigest()
        return True, None
