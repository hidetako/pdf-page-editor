"""PDF への電子署名と検証（pyHanko。Qt 非依存）。

- SigningIdentity: この PC・このユーザーの署名用の鍵と自己署名証明書。鍵は secure_store で保護して保存する。
- sign_pdf_bytes: 保存するバイト列に署名を付ける（PAdES / PKCS#7 detached）。署名後に 1 バイトでも変わると、
  Acrobat などのビューアとこのアプリの両方で「署名後に変更あり」と分かる。
- verify_pdf: 署名の有無・無傷か・署名後の変更・自分の証明書によるものか、を調べる。

自己署名の証明書なので、第三者（院外）に対して「誰が署名したか」を証明する力はない。
院内で「このファイルは署名後に書き換えられていない」ことを確かめる用途に向く。
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import io
import logging
import os
import tempfile
from dataclasses import dataclass

import pymupdf as fitz

import secure_store

for _name in ("pyhanko", "pyhanko_certvalidator", "pyhanko.sign", "pyhanko.sign.diff_analysis"):
    logging.getLogger(_name).setLevel(logging.CRITICAL)   # 自己署名の検証では警告が大量に出るので抑える

FIELD_PREFIX = "PdfPageEditor"
KEY_FILE = "signing_key.sec"
CERT_FILE = "signing_cert.pem"
VALID_DAYS = 365 * 10


@dataclass
class SignatureStatus:
    field_name: str
    signer: str                 # 証明書の表示名（CN）
    organization: str
    signed_at: str              # 署名者が申告した時刻（ISO 8601）
    reason: str
    intact: bool                # 署名で覆われた範囲が無傷か
    modified: bool              # 署名後に（増分更新で）内容が変えられたか
    trusted: bool               # この PC の証明書による署名か
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.intact and not self.modified and not self.error

    def summary(self) -> str:
        if self.error:
            return f"署名を確認できません（{self.error}）"
        if not self.intact:
            return "署名が壊れています（署名後にファイルが書き換えられました）"
        if self.modified:
            return "署名後に変更があります"
        who = "この PC の証明書" if self.trusted else "別の PC（または別人）の証明書"
        return f"署名は有効です（{who}）"


class SigningIdentity:
    """署名に使う鍵と証明書。無ければ ensure() で作る。"""

    def __init__(self, directory: str):
        self.directory = directory
        self.key_path = os.path.join(directory, KEY_FILE)
        self.cert_path = os.path.join(directory, CERT_FILE)

    def exists(self) -> bool:
        return os.path.exists(self.key_path) and os.path.exists(self.cert_path)

    def ensure(self, name: str, organization: str = "") -> None:
        if not self.exists():
            self.regenerate(name, organization)

    def regenerate(self, name: str, organization: str = "") -> None:
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID

        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        attrs = [x509.NameAttribute(NameOID.COMMON_NAME, (name or secure_store.user_name())[:64])]
        if organization:
            attrs.append(x509.NameAttribute(NameOID.ORGANIZATION_NAME, organization[:64]))
        attrs.append(x509.NameAttribute(NameOID.COUNTRY_NAME, "JP"))
        subject = x509.Name(attrs)
        now = _dt.datetime.now(_dt.timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
                .public_key(key.public_key()).serial_number(x509.random_serial_number())
                .not_valid_before(now - _dt.timedelta(days=1)).not_valid_after(now + _dt.timedelta(days=VALID_DAYS))
                .add_extension(x509.KeyUsage(digital_signature=True, content_commitment=True, key_encipherment=False,
                                             data_encipherment=False, key_agreement=False, key_cert_sign=False,
                                             crl_sign=False, encipher_only=False, decipher_only=False), critical=True)
                .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                .sign(key, hashes.SHA256()))
        key_pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                    serialization.NoEncryption())
        os.makedirs(self.directory, exist_ok=True)
        secure_store.write_protected(self.key_path, key_pem)
        tmp = self.cert_path + ".tmp"
        with open(tmp, "wb") as f:
            f.write(cert.public_bytes(serialization.Encoding.PEM))
        os.replace(tmp, self.cert_path)

    def cert_pem(self) -> bytes:
        with open(self.cert_path, "rb") as f:
            return f.read()

    def info(self) -> dict:
        """表示名・組織・有効期限・指紋。無ければ空の dict。"""
        if not self.exists():
            return {}
        from cryptography import x509
        from cryptography.x509.oid import NameOID
        try:
            cert = x509.load_pem_x509_certificate(self.cert_pem())
        except (OSError, ValueError):       # 証明書のファイルが壊れている（無いものとして扱い、作り直せるようにする）
            return {}

        def attr(oid):
            vals = cert.subject.get_attributes_for_oid(oid)
            return vals[0].value if vals else ""
        der = cert.public_bytes(__import__("cryptography.hazmat.primitives.serialization", fromlist=["Encoding"]).Encoding.DER)
        return {
            "name": attr(NameOID.COMMON_NAME),
            "organization": attr(NameOID.ORGANIZATION_NAME),
            "not_after": cert.not_valid_after_utc.astimezone().strftime("%Y-%m-%d"),
            "fingerprint": hashlib.sha256(der).hexdigest(),
        }

    def _signer(self):
        from pyhanko.keys import load_certs_from_pemder_data, load_private_key_from_pemder_data
        from pyhanko.sign import signers
        from pyhanko_certvalidator.registry import SimpleCertificateStore
        key_pem = secure_store.read_protected(self.key_path)
        key = load_private_key_from_pemder_data(key_pem, passphrase=None)
        certs = list(load_certs_from_pemder_data(self.cert_pem()))
        if key is None or not certs:
            raise RuntimeError("署名用の鍵か証明書を読めませんでした。")
        return signers.SimpleSigner(signing_cert=certs[0], signing_key=key, cert_registry=SimpleCertificateStore())


# ---------------------------------------------------------------- 署名
def _has_value(doc: fitz.Document, xref: int) -> bool:
    """署名フィールドに署名（/V）が入っているか。値が親のフィールドにあることもある。"""
    for _ in range(32):
        if doc.xref_get_key(xref, "V")[0] != "null":
            return True
        kind, parent = doc.xref_get_key(xref, "Parent")
        if kind != "xref":
            return False
        xref = int(parent.split()[0])
    return False


def strip_signatures(doc: fitz.Document) -> int:
    """署名済みの署名フィールド（ウィジェット）を取り除く。まだ誰も署名していない空の署名欄は、これから署名する人の
    ためのものなので残す。書き直した PDF では古い署名は必ず壊れるので、付け直す前に消す。
    作成者の署名（変更を禁止する印。カタログの /Perms）も外す。残っていると、新しい署名を付けられない。"""
    n = 0
    for page in doc:
        for w in list(page.widgets()):
            if w.field_type == fitz.PDF_WIDGET_TYPE_SIGNATURE and _has_value(doc, w.xref):
                page.delete_widget(w)
                n += 1
    catalog = doc.pdf_catalog()
    if doc.xref_get_key(catalog, "Perms")[0] != "null":
        doc.xref_set_key(catalog, "Perms", "null")
    return n


def _blank_pdf(width: float, height: float) -> str:
    """何も描いていない 1 ページの PDF（一時ファイル）。見える署名の外観に使う。
    印影はページの中身として既に押してある。ここにも印影を描くと、少し縮んだ印影がもう 1 つ重なって見える。"""
    fd, path = tempfile.mkstemp(prefix="pdfpe_sig_", suffix=".pdf")
    os.close(fd)
    d = fitz.open()
    page = d.new_page(width=max(width, 1), height=max(height, 1))
    page.insert_text((0, 0), " ")               # 中身のストリームが無いと、pyHanko が外観として読めない
    d.save(path)
    d.close()
    return path


def sign_pdf_bytes(pdf: bytes, identity: SigningIdentity, reason: str = "", password: str | None = None,
                   permissions: int | None = None, visible: dict | None = None, name: str = "") -> bytes:
    """pdf に署名を付けて返す。

    password があれば pyHanko 側で AES-256 で暗号化してから署名する（PyMuPDF の暗号化は pyHanko が読めないため、
    渡す pdf は平文であること）。visible = {"page": ページ番号, "box": PDF 座標 (x0, y0, x1, y1)} なら、
    その位置（押してある印影の上）に署名欄を置く。印影をクリックすると署名を確かめられる。見た目は変えない。
    """
    from pyhanko import stamp
    from pyhanko.pdf_utils import layout
    from pyhanko.pdf_utils.incremental_writer import IncrementalPdfFileWriter
    from pyhanko.pdf_utils.reader import PdfFileReader
    from pyhanko.pdf_utils.writer import copy_into_new_writer
    from pyhanko.sign import fields, signers

    signer = identity._signer()
    data = pdf
    if password:
        w = copy_into_new_writer(PdfFileReader(io.BytesIO(pdf)))
        perms = _permissions_flag(permissions)
        if perms is not None:
            w.encrypt(password, password, perms=perms)
        else:
            w.encrypt(password, password)
        buf = io.BytesIO()
        w.write(buf)
        data = buf.getvalue()
    writer = IncrementalPdfFileWriter(io.BytesIO(data))
    if password:
        writer.encrypt(password)
    stamp_style = None
    tmp_path = None
    field_name = f"{FIELD_PREFIX}-{_dt.datetime.now().strftime('%Y%m%d%H%M%S')}"
    try:
        if visible:
            x0, y0, x1, y1 = visible["box"]
            tmp_path = _blank_pdf(x1 - x0, y1 - y0)
            # 余白の既定値（5pt）のままだと、小さい印鑑では「余白が大きすぎる」となって署名できない
            fit = layout.SimpleBoxLayoutRule(x_align=layout.AxisAlignment.ALIGN_MID, y_align=layout.AxisAlignment.ALIGN_MID,
                                             margins=layout.Margins(0, 0, 0, 0))
            stamp_style = stamp.StaticStampStyle.from_pdf_file(tmp_path, border_width=0, background_layout=fit)
            fields.append_signature_field(writer, fields.SigFieldSpec(sig_field_name=field_name, on_page=int(visible["page"]),
                                                                      box=(x0, y0, x1, y1)))
        meta = signers.PdfSignatureMetadata(field_name=field_name, reason=reason or None, name=name or None,
                                            md_algorithm="sha256")
        out = signers.PdfSigner(meta, signer=signer, stamp_style=stamp_style).sign_pdf(writer)
        return out.getvalue()
    finally:
        if tmp_path:
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def _permissions_flag(permissions: int | None):
    """PyMuPDF の permissions（PDF の /P の整数）を pyHanko の StandardPermissions にする。変換できなければ None（既定＝すべて許可）。"""
    if permissions is None:
        return None
    try:
        from pyhanko.pdf_utils.crypt.permissions import StandardPermissions
        mask = 0
        for member in StandardPermissions:
            mask |= int(member.value)
        return StandardPermissions(int(permissions) & mask)
    except Exception:
        return None


# ---------------------------------------------------------------- 検証
def verify_pdf(path_or_bytes, identity: SigningIdentity | None = None, password: str | None = None) -> list[SignatureStatus]:
    """PDF の署名をすべて調べる。署名が無ければ空リスト。"""
    from pyhanko.pdf_utils.reader import PdfFileReader
    from pyhanko.sign.validation import validate_pdf_signature
    from pyhanko.sign.validation.status import ModificationLevel
    from pyhanko_certvalidator import ValidationContext

    roots = []
    if identity is not None and identity.exists():
        from asn1crypto import pem, x509 as asn1_x509
        _type, _hdr, der = pem.unarmor(identity.cert_pem())
        roots.append(asn1_x509.Certificate.load(der))
    vc = ValidationContext(trust_roots=roots, allow_fetching=False, revocation_mode="soft-fail")
    stream = open(path_or_bytes, "rb") if isinstance(path_or_bytes, str) else io.BytesIO(path_or_bytes)
    out: list[SignatureStatus] = []
    try:
        reader = PdfFileReader(stream, strict=False)
        if reader.encrypted:                    # 開くパスワードが無く、印刷などの制限だけが付いた PDF も暗号化されている
            reader.decrypt(password or "")
        regular = list(reader.embedded_regular_signatures)
        if not regular and reader.embedded_timestamp_signatures:
            out.append(SignatureStatus("", "タイムスタンプ", "", "", "", True, False, False, error="タイムスタンプだけの PDF です"))
        for emb in regular:
            sig = emb.sig_object
            name = org = ""
            signed_at = str(sig.get("/M", "") or "")
            reason = str(sig.get("/Reason", "") or "")
            try:
                st = validate_pdf_signature(emb, vc)
                subj = st.signing_cert.subject.native if st.signing_cert is not None else {}
                name = str(subj.get("common_name", ""))
                org = str(subj.get("organization_name", ""))
                if st.signer_reported_dt:
                    signed_at = st.signer_reported_dt.astimezone().isoformat(timespec="seconds")
                # LTA_UPDATES は、長期保存のための検証情報やタイムスタンプの追加（内容は変わらない）
                modified = (st.modification_level not in (ModificationLevel.NONE, ModificationLevel.LTA_UPDATES, ModificationLevel.FORM_FILLING)
                            or not st.docmdp_ok)
                out.append(SignatureStatus(emb.field_name, name, org, signed_at, reason, bool(st.intact), bool(modified),
                                           bool(st.trusted)))
            except Exception as e:   # 壊れた署名など
                out.append(SignatureStatus(emb.field_name, name, org, signed_at, reason, False, True, False,
                                           error=type(e).__name__))
    finally:
        stream.close()
    return out


def display_box_to_pdf(page: fitz.Page, rect: fitz.Rect) -> tuple[float, float, float, float]:
    """表示座標（回転後・左上原点）の矩形を、pyHanko が使う PDF 座標（回転前・左下原点）の箱にする。"""
    r = (rect * page.derotation_matrix).normalize()
    # 表示座標の原点は、切り抜き（CropBox）の左上。切り抜きが無ければページの左上と同じ
    left, top = page.cropbox.x0, page.mediabox.y1 - page.cropbox.y0
    return (left + r.x0, top - r.y1, left + r.x1, top - r.y0)
