"""DID Resolver for ADL Lite — did:key, did:web, did:ethr.

``did:key`` resolves locally (Ed25519 multibase). ``did:web`` fetches the DID
document over HTTPS. ``did:ethr`` is address-only by default; an optional
``rpc_url`` triggers a best-effort ERC-1056 registry owner lookup (warnings
only — the document is returned regardless). Heavy Ethereum dependencies
(``web3`` / ``eth-account``) are imported lazily via :func:`_require_eth`, so
``import adl_lite`` works without the ``[did]`` extra.
"""

from __future__ import annotations

import base64
import hashlib
import json
import re
import urllib.error
import urllib.parse
import urllib.request
import warnings
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from cryptography.hazmat.primitives.asymmetric import ed25519

ED25519_MULTICODEC_PREFIX = bytes([0xED, 0x01])
SECP256K1_MULTICODEC_PREFIX = bytes([0xE7, 0x01])
DID_METHODS = ("key", "web", "ethr")

# ERC-1056 Ethereum DID Registry (mainnet); best-effort owner lookup only.
ETHR_REGISTRY_ADDRESS = "0xdCa7EF03e98e0DC2B855bE647C39ABe2C3a4038"
ETHR_REGISTRY_ABI: list[dict[str, Any]] = [
    {
        "constant": True,
        "inputs": [{"name": "identity", "type": "address"}],
        "name": "identityOwner",
        "outputs": [{"name": "owner", "type": "address"}],
        "type": "function",
    }
]

_ETH_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


@dataclass
class VerificationMethod:
    id: str
    type: str
    controller: str
    public_key_bytes: bytes
    format: str
    address: str | None = None


@dataclass
class DIDDocument:
    id: str
    verification_methods: list[VerificationMethod] = field(default_factory=list)
    assertion_method: list[str] = field(default_factory=list)

    def key_for_purpose(self, purpose: str = "assertionMethod") -> VerificationMethod | None:
        ids = self.assertion_method if purpose == "assertionMethod" else []
        if not ids:
            ids = [vm.id for vm in self.verification_methods]
        by_id = {vm.id: vm for vm in self.verification_methods}
        for vm_id in ids:
            vm = by_id.get(vm_id)
            if vm:
                return vm
        return None


def _base58btc_decode(s: str) -> bytes:
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    base = len(alphabet)
    num_leading_zeros = 0
    for ch in s:
        if ch == "1":
            num_leading_zeros += 1
        else:
            break
    num = 0
    for ch in s:
        num = num * base + alphabet.index(ch)
    result = num.to_bytes((num.bit_length() + 7) // 8, "big")
    return b"\x00" * num_leading_zeros + result


def _base58btc_encode(data: bytes) -> str:
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    base = len(alphabet)
    num = int.from_bytes(data, "big")
    if num == 0:
        return "1" * len(data)
    result = ""
    while num > 0:
        num, rem = divmod(num, base)
        result = alphabet[rem] + result
    leading_zeros = len(data) - len(data.lstrip(b"\x00"))
    return "1" * leading_zeros + result


def _b64url_decode(data: str) -> bytes:
    return base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))


def _decode_jwk(jwk: dict[str, Any]) -> bytes:
    """Decode a JWK public key to raw bytes.

    Ed25519 (OKP) → 32 raw bytes. secp256k1 (EC) → 65-byte uncompressed SEC1
    point (``0x04 || x || y``).
    """
    kty = jwk.get("kty")
    crv = jwk.get("crv")
    if kty == "OKP" and crv == "Ed25519" and "x" in jwk:
        return _b64url_decode(jwk["x"])
    if kty == "EC" and crv == "secp256k1" and "x" in jwk and "y" in jwk:
        return b"\x04" + _b64url_decode(jwk["x"]) + _b64url_decode(jwk["y"])
    raise ValueError(f"Unsupported JWK: kty={kty!r} crv={crv!r}")


def _vm_from_did_doc_entry(entry: dict[str, Any], did: str) -> VerificationMethod | None:
    """Build a :class:`VerificationMethod` from one DID document entry.

    Understands ``publicKeyMultibase`` (with multicodec prefix stripped),
    ``publicKeyBase58``, ``publicKeyHex``, and ``publicKeyJwk``. Returns
    ``None`` when the entry carries no recognized key material.
    """
    if not isinstance(entry, dict) or not entry.get("id"):
        return None
    vm_id = entry["id"]
    vm_type = entry.get("type", "")
    controller = entry.get("controller", did)
    if "publicKeyMultibase" in entry:
        raw = entry["publicKeyMultibase"]
        if not isinstance(raw, str) or not raw.startswith("z"):
            return None
        try:
            decoded = _base58btc_decode(raw[1:])
        except ValueError:
            return None
        for prefix in (ED25519_MULTICODEC_PREFIX, SECP256K1_MULTICODEC_PREFIX):
            if decoded.startswith(prefix):
                decoded = decoded[len(prefix) :]
                break
        return VerificationMethod(
            id=vm_id,
            type=vm_type,
            controller=controller,
            public_key_bytes=decoded,
            format="multibase",
        )
    if "publicKeyBase58" in entry:
        try:
            key_bytes = _base58btc_decode(entry["publicKeyBase58"])
        except (ValueError, IndexError):
            return None
        return VerificationMethod(
            id=vm_id,
            type=vm_type,
            controller=controller,
            public_key_bytes=key_bytes,
            format="base58",
        )
    if "publicKeyHex" in entry:
        try:
            key_bytes = bytes.fromhex(entry["publicKeyHex"])
        except (TypeError, ValueError):
            return None
        return VerificationMethod(
            id=vm_id,
            type=vm_type,
            controller=controller,
            public_key_bytes=key_bytes,
            format="hex",
        )
    if "publicKeyJwk" in entry:
        try:
            key_bytes = _decode_jwk(entry["publicKeyJwk"])
        except (ValueError, TypeError, KeyError):
            return None
        return VerificationMethod(
            id=vm_id,
            type=vm_type,
            controller=controller,
            public_key_bytes=key_bytes,
            format="jwk",
        )
    return None


def _parse_did_web(did: str) -> str:
    """Map a did:web identifier to its HTTPS DID document URL."""
    if not did.startswith("did:web:"):
        raise ValueError(f"Not a did:web: {did}")
    segments = [urllib.parse.unquote(seg) for seg in did[len("did:web:") :].split(":")]
    host = segments[0]
    if not host:
        raise ValueError(f"Not a did:web: {did}")
    if len(segments) == 1:
        return f"https://{host}/.well-known/did.json"
    path = "/".join(segments[1:])
    return f"https://{host}/{path}/did.json"


def resolve_did_key(did: str, **_kwargs: Any) -> DIDDocument:
    if not did.startswith("did:key:"):
        raise ValueError(f"Only did:key is supported; got {did}")
    match = re.match(r"did:key:z([a-km-zA-HJ-NP-Z1-9]+)", did)
    if not match:
        raise ValueError(f"Invalid did:key format: {did}")
    raw_bytes = _base58btc_decode(match.group(1))
    if not raw_bytes.startswith(ED25519_MULTICODEC_PREFIX):
        raise ValueError("Unexpected multicodec prefix")
    pub_key_bytes = raw_bytes[len(ED25519_MULTICODEC_PREFIX) :]
    if len(pub_key_bytes) != 32:
        raise ValueError(f"Expected 32-byte Ed25519 public key, got {len(pub_key_bytes)}")
    return DIDDocument(
        id=did,
        verification_methods=[
            VerificationMethod(
                id=f"{did}#{did.split(':')[-1]}",
                type="Ed25519VerificationKey2020",
                controller=did,
                public_key_bytes=pub_key_bytes,
                format="multibase",
            )
        ],
        assertion_method=[f"{did}#{did.split(':')[-1]}"],
    )


def resolve_did_web(did: str, timeout: float = 10) -> DIDDocument:
    """Fetch and normalize a did:web DID document (fresh request each time)."""
    url = _parse_did_web(did)
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            raw = resp.read()
    except Exception as exc:
        raise RuntimeError(f"Failed to fetch DID document for {did}: {exc}") from exc
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError(f"Invalid DID document JSON for {did}: {exc}") from exc
    if not isinstance(data, dict) or data.get("id") != did:
        raise ValueError(f"DID document id does not match {did}")
    vms: list[VerificationMethod] = []
    for entry in data.get("verificationMethod", []) or []:
        vm = _vm_from_did_doc_entry(entry, did)
        if vm is not None:
            vms.append(vm)
    if not vms:
        raise ValueError(f"DID document for {did} has no supported verification methods")
    assertion = data.get("assertionMethod", [])
    if isinstance(assertion, dict):
        assertion_ids = [assertion["id"]] if assertion.get("id") else []
    elif isinstance(assertion, str):
        assertion_ids = [assertion]
    elif isinstance(assertion, list):
        assertion_ids = [item.get("id") if isinstance(item, dict) else item for item in assertion]
    else:
        assertion_ids = []
    assertion_ids = [item for item in assertion_ids if item]
    return DIDDocument(id=did, verification_methods=vms, assertion_method=assertion_ids)


def _require_eth() -> tuple[Any, Any]:
    """Import the optional Ethereum dependencies (``[did]`` extra)."""
    try:
        import eth_account
    except ImportError as exc:
        raise ImportError(
            "eth-account is required for did:ethr support (pip install adl-lite[did])"
        ) from exc
    try:
        import web3
    except ImportError as exc:
        raise ImportError(
            "web3 is required for did:ethr support (pip install adl-lite[did])"
        ) from exc
    return web3, eth_account


def resolve_did_ethr(did: str, rpc_url: str | None = None) -> DIDDocument:
    """Resolve a did:ethr identifier to an address-only DID document.

    With ``rpc_url`` given, a best-effort ERC-1056 registry owner lookup runs
    first; mismatches and RPC failures only warn — the document is still
    returned.
    """
    if not did.startswith("did:ethr:"):
        raise ValueError(f"Not a did:ethr: {did}")
    rest = did[len("did:ethr:") :]
    parts = rest.split(":")
    if len(parts) == 1:
        address = parts[0]
    elif len(parts) == 2:
        chain_id, address = parts
        if not chain_id.isdigit():
            raise ValueError(f"Invalid chain id in did:ethr: {did}")
    else:
        raise ValueError(f"Not a did:ethr: {did}")
    if not _ETH_ADDRESS_RE.match(address):
        raise ValueError(f"Invalid Ethereum address in did:ethr: {did}")

    if rpc_url is not None:
        web3, _eth_account = _require_eth()
        try:
            w3 = web3.Web3(web3.Web3.HTTPProvider(rpc_url))
            if w3 is None:
                raise RuntimeError("Web3 provider unavailable")
            contract = w3.eth.contract(address=ETHR_REGISTRY_ADDRESS, abi=ETHR_REGISTRY_ABI)
            owner = contract.functions.identityOwner(address).call()
            checksum = web3.Web3.to_checksum_address
            if checksum(owner) != checksum(address):
                warnings.warn(
                    f"did:ethr registry owner mismatch for {did}: "
                    f"registry owner {owner} != {address}",
                    stacklevel=2,
                )
        except Exception as exc:
            warnings.warn(f"did:ethr registry lookup failed for {did}: {exc}", stacklevel=2)

    return DIDDocument(
        id=did,
        verification_methods=[
            VerificationMethod(
                id=f"{did}#key-1",
                type="EcdsaSecp256k1RecoveryMethod2020",
                controller=did,
                public_key_bytes=b"",
                format="address",
                address=address,
            )
        ],
        assertion_method=[f"{did}#key-1"],
    )


def _ed25519_public_key_from_doc(doc: DIDDocument) -> ed25519.Ed25519PublicKey:
    vm = doc.key_for_purpose("assertionMethod")
    if vm is None or vm.type not in ("Ed25519VerificationKey2020", "Ed25519VerificationKey2018"):
        raise ValueError("DID document has no usable Ed25519 assertion method")
    return ed25519.Ed25519PublicKey.from_public_bytes(vm.public_key_bytes)


def create_did_key(public_key: ed25519.Ed25519PublicKey) -> str:
    pub_key_bytes = public_key.public_bytes_raw()
    raw_bytes = ED25519_MULTICODEC_PREFIX + pub_key_bytes
    return f"did:key:z{_base58btc_encode(raw_bytes)}"


def _verify_secp256k1_signature(public_key_bytes: bytes, message: bytes, signature: bytes) -> bool:
    """Verify an ECDSA secp256k1 signature (r||s, 64 bytes) over ``message``.

    Prefers ``coincurve``; falls back to ``ecdsa``. Raises ImportError when
    neither is installed.
    """
    try:
        import coincurve
    except ImportError:
        coincurve = None
    if coincurve is not None:
        try:
            pub = coincurve.PublicKey(public_key_bytes)
            return bool(pub.verify(signature, message))
        except Exception:
            return False
    try:
        import ecdsa
    except ImportError as exc:
        raise ImportError(
            "secp256k1 signature verification requires coincurve or ecdsa "
            "(pip install adl-lite[did])"
        ) from exc
    try:
        raw = public_key_bytes[1:] if len(public_key_bytes) == 65 else public_key_bytes
        vk = ecdsa.VerifyingKey.from_string(raw, curve=ecdsa.SECP256k1)
        return bool(vk.verify(signature, message, hashfunc=hashlib.sha256))
    except Exception:
        return False


def _verify_ethr_signature(did: str, message: bytes, signature: bytes) -> bool:
    """Recover the signer of an Ethereum personal-sign signature and compare
    it to the did:ethr address. Requires ``eth-account``."""
    _web3, eth_account = _require_eth()
    if len(signature) != 65:
        return False
    match = re.match(r"^did:ethr:(?:\d+:)?(0x[0-9a-fA-F]{40})$", did)
    if not match:
        return False
    address = match.group(1)
    try:
        from eth_account.messages import encode_defunct

        recovered = eth_account.Account.recover_message(
            encode_defunct(message), signature=signature
        )
    except Exception:
        return False
    return bool(recovered.lower() == address.lower())


class DIDResolver:
    """Multiplexer over did:key / did:web / did:ethr, plus custom methods."""

    def __init__(self) -> None:
        self._resolvers: dict[str, Callable[..., DIDDocument]] = {
            "key": resolve_did_key,
            "web": resolve_did_web,
            "ethr": resolve_did_ethr,
        }

    @staticmethod
    def _method(did: str) -> str:
        if not isinstance(did, str) or not did.startswith("did:"):
            raise ValueError(f"Not a DID: {did!r}")
        parts = did.split(":")
        if len(parts) < 3 or not parts[1]:
            raise ValueError(f"Malformed DID: {did!r}")
        return parts[1]

    def register(self, method: str, resolver: Callable[..., DIDDocument]) -> None:
        self._resolvers[method] = resolver

    def resolve(self, did: str, **kwargs: Any) -> DIDDocument:
        method = self._method(did)
        fn = self._resolvers.get(method)
        if fn is None:
            raise ValueError(f"Unsupported DID method: {method}")
        return fn(did, **kwargs)


def resolve_did(did: str, **kwargs: Any) -> DIDDocument:
    return DIDResolver().resolve(did, **kwargs)


def is_did(actor: str) -> bool:
    if not isinstance(actor, str) or not actor.startswith("did:"):
        return False
    parts = actor.split(":")
    return len(parts) >= 3 and parts[1] in DID_METHODS


def verify_did_signature(did: str, message: bytes, signature: bytes, **kwargs: Any) -> bool:
    try:
        method = DIDResolver._method(did)
    except ValueError:
        return False
    try:
        if method == "key":
            doc = resolve_did_key(did)
            pk = _ed25519_public_key_from_doc(doc)
            pk.verify(signature, message)
            return True
        if method == "web":
            doc = resolve_did_web(did, **kwargs)
            vm = doc.key_for_purpose("assertionMethod")
            if vm is None:
                return False
            if vm.type in ("Ed25519VerificationKey2020", "Ed25519VerificationKey2018"):
                pk = ed25519.Ed25519PublicKey.from_public_bytes(vm.public_key_bytes)
                pk.verify(signature, message)
                return True
            if "secp256k1" in vm.type.lower() or "EcdsaSecp256k1" in vm.type:
                return _verify_secp256k1_signature(vm.public_key_bytes, message, signature)
            return False
        if method == "ethr":
            return _verify_ethr_signature(did, message, signature)
        return False
    except Exception:
        return False
