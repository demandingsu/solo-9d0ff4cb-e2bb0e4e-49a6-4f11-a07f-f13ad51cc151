"""清单的构建、签名与离线验号。

清单用 Ed25519 私钥签名，签名覆盖清单正文；公钥通过 GET /api/signing-key 分发展位。
展位用已下载的清单、公钥和本地时间即可离线验号，不需要联网，也无法伪造清单。

签名的规范文本是清单正文（不含 signature）的确定性 JSON。密钥对首次启动写入
SQLite（也可用 MANIFEST_PRIVATE_KEY / MANIFEST_PUBLIC_KEY 环境变量预置），
重启后旧清单仍可验签。
"""

from __future__ import annotations

import base64
import json
from datetime import datetime

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import (
    Encoding,
    NoEncryption,
    PrivateFormat,
    PublicFormat,
)

from .clock import to_iso
from .errors import ApiError
from .models import SignedManifest


def new_keypair() -> tuple[str, str]:
    """返回 (私钥 hex, 公钥 hex)。"""
    private = Ed25519PrivateKey.generate()
    priv_raw = private.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    pub_raw = private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return priv_raw.hex(), pub_raw.hex()


def _canonical(payload: dict) -> bytes:
    return json.dumps(
        payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode()


def sign_payload(private_key_hex: str, payload: dict) -> str:
    private = Ed25519PrivateKey.from_private_bytes(bytes.fromhex(private_key_hex))
    body = {k: v for k, v in payload.items() if k != "signature"}
    return base64.b64encode(private.sign(_canonical(body))).decode()


def verify_signature(public_key_hex: str, manifest: SignedManifest) -> bool:
    public = Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key_hex))
    body = {k: v for k, v in manifest.model_dump(mode="json").items() if k != "signature"}
    try:
        public.verify(base64.b64decode(manifest.signature), _canonical(body))
        return True
    except (InvalidSignature, ValueError):
        return False


def iso_to_epoch(value: str) -> float:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except ValueError as exc:  # pragma: no cover
        raise ApiError(422, "manifest_invalid", "清单时间格式无效") from exc


def build_manifest(
    private_key_hex: str,
    public_key_hex: str,
    manifest_id: str,
    booth_id: str,
    print_no: str,
    valid_seconds: int,
    issued_epoch: float,
    items: list[tuple[str, str]],
) -> SignedManifest:
    payload = {
        "manifest_id": manifest_id,
        "version": 1,
        "booth_id": booth_id,
        "print_no": print_no,
        "issued_at": to_iso(issued_epoch),
        "expires_at": to_iso(issued_epoch + valid_seconds),
        "valid_seconds": valid_seconds,
        "items": [{"print_no": p, "cert_no": c} for p, c in items],
        "signature": "",
        "signer_public_key": public_key_hex,
    }
    payload["signature"] = sign_payload(private_key_hex, payload)
    return SignedManifest(**payload)


def ensure_trusted(public_key_hex: str, manifest: SignedManifest, epoch: float) -> float:
    """服务端复核清单：签名、有效期区间与是否到期，返回到期时刻。"""
    if manifest.signer_public_key != public_key_hex:
        raise ApiError(422, "manifest_signature_invalid", "清单签名无效，可能被篡改")
    if not verify_signature(public_key_hex, manifest):
        raise ApiError(422, "manifest_signature_invalid", "清单签名无效，可能被篡改")
    expires = iso_to_epoch(manifest.expires_at)
    issued = iso_to_epoch(manifest.issued_at)
    if round(expires - issued) != manifest.valid_seconds:
        raise ApiError(422, "manifest_invalid", "清单有效期区间与标称秒数不符")
    if epoch >= expires:
        raise ApiError(410, "manifest_expired", "清单已过期，请重新下载")
    if epoch < issued:
        raise ApiError(422, "manifest_not_yet_valid", "清单签发时间晚于当前时间")
    return expires


def contains(manifest: SignedManifest, print_no: str, cert_no: str) -> bool:
    return any(i.print_no == print_no and i.cert_no == cert_no for i in manifest.items)


__all__ = [
    "build_manifest",
    "contains",
    "ensure_trusted",
    "iso_to_epoch",
    "new_keypair",
    "sign_payload",
    "verify_signature",
]
