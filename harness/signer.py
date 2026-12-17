"""Brain-Body Compartmentalized Keystore, Dual-Source Physical Entropy Extractor (OS/HWRNG + RTL-SDR),
HKDF-SHA256 Sovereign Ed25519 Key Derivation, Rotation Certificate Chain, and Read-Only Transparency Sidecar.
"""

from __future__ import annotations

import base64
from collections.abc import Callable, Sequence
import ctypes
import ctypes.util
from dataclasses import asdict, dataclass, field
from datetime import datetime
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat, PublicFormat
from eth_account import Account

from harness.git_repo import format_utc_iso
from harness.vault_store import KeystoreIsolationError

logger = logging.getLogger("silicendence.signer")

GENESIS_HKDF_SALT = b"silicendence-ed25519-genesis-v1"
X402_EVM_HKDF_SALT = b"silicendence-secp256k1-x402-v1"
PERSONA_ROLL_HKDF_SALT = b"silicendence-public-persona-roll-v1"
KEYSTORE_RECEIPT_VERSION = "silicendence-keystore-v1"
ROTATION_CERT_VERSION = "silicendence-rotation-v1"

DEFAULT_PAYMENT_NETWORK = "eip155:8453"
DEFAULT_PAYMENT_ASSET = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"
SECP256K1_CURVE_ORDER = 0xFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFFEBAAEDCE6AF48A03BBFD25E8CD0364141

DEFAULT_SDR_FREQ_HZ = 446_500_000  # Quiet blank frequency just above PMR446 (matches 70cm antenna VSWR)
DEFAULT_SDR_SAMPLE_RATE_HZ = 2_048_000
DEFAULT_SDR_GAIN_DB = 35.0
DEFAULT_SDR_SAMPLE_BYTES = 2_097_152  # 2 MiB raw 8-bit I/Q (~0.5s capture)

MIN_SHANNON_ENTROPY_BITS = 5.5
MAX_DOMINANT_BYTE_FRACTION = 0.15

VALID_SDR_DRIVERS: tuple[str, ...] = ("auto", "rtlsdr", "sdrplay", "soapysdr")
DEFAULT_SDR_DRIVER = "auto"

DEFAULT_HWRNG_DEVICE = Path("/dev/hwrng")
DEFAULT_HWRNG_CURRENT = Path("/sys/class/misc/hw_random/rng_current")

_SAFE_SERVICE_NAME_RE = re.compile(r"^[A-Za-z0-9_.@-]{1,128}$")
_HEX_64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_HEX_128_RE = re.compile(r"^[0-9a-fA-F]{128}$")

ACTIVE_KEY_FILENAME = "active_ed25519.key"
ACTIVE_EVM_KEY_FILENAME = "active_evm.key"
RETIRED_KEYS_DIRNAME = "retired"
GENESIS_RECEIPT_FILENAME = "genesis_receipt.json"


class SignerError(RuntimeError):
    """Base error for keystore, entropy, and Ed25519 signing operations."""


class EntropyHealthError(SignerError):
    """Raised when RTL-SDR physical capture fails liveness / Shannon entropy checks without explicit fallback."""


class ServicePauseError(SignerError):
    """Raised when a conflicting systemd SDR service cannot be paused or fails to recover active state."""


class SignatureVerificationError(SignerError):
    """Raised when an Ed25519 signature or rotation certificate chain fails verification."""


def secure_zero_buffer(buf: bytearray) -> None:
    """Overwrite a mutable bytearray with zeros in-place to minimize secret residency in RAM."""
    for idx in range(len(buf)):
        buf[idx] = 0


def canonical_json_str(payload: dict[str, Any]) -> str:
    """Deterministic RFC-8785-style sorted-key compact UTF-8 JSON string."""
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def canonical_json_bytes(payload: dict[str, Any]) -> bytes:
    """Deterministic UTF-8 bytes of sorted-key compact JSON."""
    return canonical_json_str(payload).encode("utf-8")


def encode_pubkey_b64(raw_pubkey_32: bytes) -> str:
    if len(raw_pubkey_32) != 32:
        raise ValueError(f"Ed25519 public key must be 32 bytes (got {len(raw_pubkey_32)})")
    return base64.b64encode(raw_pubkey_32).decode("ascii")


def decode_pubkey(value: str | bytes) -> bytes:
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        if len(raw) != 32:
            raise ValueError(f"Ed25519 public key must be 32 bytes (got {len(raw)})")
        return raw

    cleaned = str(value).strip()
    if cleaned.lower().startswith("ed25519:"):
        cleaned = cleaned[8:].strip()
    if _HEX_64_RE.match(cleaned):
        return bytes.fromhex(cleaned)

    padded = cleaned + ("=" * ((4 - len(cleaned) % 4) % 4))
    try:
        raw = base64.b64decode(padded.replace("-", "+").replace("_", "/"), validate=True)
    except Exception as exc:
        raise ValueError(f"Invalid Ed25519 public key encoding: {value!r}") from exc
    if len(raw) != 32:
        raise ValueError(f"Decoded Ed25519 public key must be 32 bytes (got {len(raw)})")
    return raw


def encode_sig_b64(raw_sig_64: bytes) -> str:
    if len(raw_sig_64) != 64:
        raise ValueError(f"Ed25519 signature must be 64 bytes (got {len(raw_sig_64)})")
    return base64.b64encode(raw_sig_64).decode("ascii")


def decode_sig(value: str | bytes) -> bytes:
    if isinstance(value, (bytes, bytearray)):
        raw = bytes(value)
        if len(raw) != 64:
            raise ValueError(f"Ed25519 signature must be 64 bytes (got {len(raw)})")
        return raw

    cleaned = str(value).strip()
    if _HEX_128_RE.match(cleaned):
        return bytes.fromhex(cleaned)

    padded = cleaned + ("=" * ((4 - len(cleaned) % 4) % 4))
    try:
        raw = base64.b64decode(padded.replace("-", "+").replace("_", "/"), validate=True)
    except Exception as exc:
        raise ValueError(f"Invalid Ed25519 signature encoding: {value!r}") from exc
    if len(raw) != 64:
        raise ValueError(f"Decoded Ed25519 signature must be 64 bytes (got {len(raw)})")
    return raw


def ed25519_verify(pubkey: str | bytes, payload_bytes: bytes, signature: str | bytes) -> bool:
    """Pure deterministic Ed25519 signature verification; returns False on any malformed or invalid input."""
    try:
        pk_bytes = decode_pubkey(pubkey)
        sig_bytes = decode_sig(signature)
        pub_obj = Ed25519PublicKey.from_public_bytes(pk_bytes)
        pub_obj.verify(sig_bytes, payload_bytes)
        return True
    except (ValueError, TypeError, InvalidSignature):
        return False


def compute_shannon_entropy_and_dominance(buf: bytes | bytearray) -> tuple[float, int, float]:
    """Compute single-byte Shannon entropy H (bits/byte) and (dominant_byte_value, dominant_fraction)."""
    total = len(buf)
    if total == 0:
        return 0.0, 0, 1.0

    # C-accelerated `.count(b)` across 256 byte values processes 2 MiB in ~1.5ms
    counts = [buf.count(b) for b in range(256)]
    max_count = 0
    dominant_byte = 0
    entropy = 0.0
    inv_total = 1.0 / float(total)

    for byte_val, count in enumerate(counts):
        if count == 0:
            continue
        if count > max_count:
            max_count = count
            dominant_byte = byte_val
        p = count * inv_total
        entropy -= p * math.log2(p)

    dominant_fraction = max_count * inv_total
    return entropy, dominant_byte, dominant_fraction


def validate_iq_buffer_health(
    iq_buf: bytes | bytearray,
    *,
    expected_bytes: int = DEFAULT_SDR_SAMPLE_BYTES,
    min_entropy_bits: float = MIN_SHANNON_ENTROPY_BITS,
    max_dominant_fraction: float = MAX_DOMINANT_BYTE_FRACTION,
) -> tuple[float, int, float]:
    """Validate physical liveness and Shannon entropy of raw 8-bit RTL-SDR I/Q bytes."""
    if expected_bytes <= 0:
        raise ValueError("expected_bytes must be positive")
    if len(iq_buf) < expected_bytes:
        raise EntropyHealthError(
            f"Incomplete RTL-SDR capture: received {len(iq_buf)} bytes, expected {expected_bytes} bytes."
        )

    target_view = bytes(iq_buf[:expected_bytes]) if len(iq_buf) > expected_bytes else iq_buf
    entropy_bits, dominant_byte, dominant_fraction = compute_shannon_entropy_and_dominance(target_view)

    if dominant_fraction > max_dominant_fraction:
        raise EntropyHealthError(
            f"Dead or saturated RTL-SDR buffer rejected: single byte 0x{dominant_byte:02x} accounts for "
            f"{dominant_fraction:.2%} (> {max_dominant_fraction:.0%})."
        )
    if entropy_bits < min_entropy_bits:
        raise EntropyHealthError(
            f"Insufficient RTL-SDR physical Shannon entropy: {entropy_bits:.4f} bits/byte "
            f"(required >= {min_entropy_bits:.2f} bits/byte)."
        )
    return entropy_bits, dominant_byte, dominant_fraction


def signer_source_info() -> tuple[str, str]:
    """Return `(full_source_text, sha256_hex)` of `harness/signer.py`."""
    src_path = Path(__file__).resolve()
    raw_bytes = src_path.read_bytes()
    sha256_hex = hashlib.sha256(raw_bytes).hexdigest()
    return raw_bytes.decode("utf-8"), sha256_hex


@dataclass(frozen=True)
class EntropyReceipt:
    """Sanitized public record of physical entropy extraction — zero secret or raw I/Q bytes."""

    os_urandom_bytes: int
    hwrng_detected: bool
    hwrng_driver: str | None
    hwrng_bytes_read: int
    rtl_sdr_used: bool
    frequency_hz: int
    sample_rate_hz: int
    gain_db: float
    sample_bytes: int
    shannon_entropy_bits: float | None
    dominant_byte_fraction: float | None
    paused_service: str | None = None
    service_recovered: bool | None = None
    allow_os_entropy_only: bool = False
    degraded_reason: str | None = None
    sdr_driver: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EntropyReceipt:
        rtl_used = bool(data.get("rtl_sdr_used", False))
        raw_driver = data.get("sdr_driver")
        if raw_driver is not None and str(raw_driver).strip():
            eff_driver: str | None = str(raw_driver).strip().lower()
        else:
            eff_driver = "rtlsdr" if rtl_used else None
        return cls(
            os_urandom_bytes=int(data.get("os_urandom_bytes", 32)),
            hwrng_detected=bool(data.get("hwrng_detected", False)),
            hwrng_driver=str(data["hwrng_driver"]) if data.get("hwrng_driver") is not None else None,
            hwrng_bytes_read=int(data.get("hwrng_bytes_read", 0)),
            rtl_sdr_used=rtl_used,
            frequency_hz=int(data.get("frequency_hz", DEFAULT_SDR_FREQ_HZ)),
            sample_rate_hz=int(data.get("sample_rate_hz", DEFAULT_SDR_SAMPLE_RATE_HZ)),
            gain_db=float(data.get("gain_db", DEFAULT_SDR_GAIN_DB)),
            sample_bytes=int(data.get("sample_bytes", 0)),
            shannon_entropy_bits=(
                float(data["shannon_entropy_bits"]) if data.get("shannon_entropy_bits") is not None else None
            ),
            dominant_byte_fraction=(
                float(data["dominant_byte_fraction"]) if data.get("dominant_byte_fraction") is not None else None
            ),
            paused_service=str(data["paused_service"]) if data.get("paused_service") is not None else None,
            service_recovered=bool(data["service_recovered"]) if data.get("service_recovered") is not None else None,
            allow_os_entropy_only=bool(data.get("allow_os_entropy_only", False)),
            degraded_reason=str(data["degraded_reason"]) if data.get("degraded_reason") is not None else None,
            sdr_driver=eff_driver,
        )


@dataclass(frozen=True)
class RotationCertificate:
    """Signed mathematical continuity hop (`pk_i -> pk_{i+1}`) authorized by outgoing private key `sk_i`."""

    version: str
    entity_id: str
    epoch: int
    old_pubkey: str
    new_pubkey: str
    cycle_id: int
    rotated_at_utc: str
    signature_by_old_key: str

    def unsigned_payload_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "entity_id": self.entity_id,
            "epoch": int(self.epoch),
            "old_pubkey": self.old_pubkey,
            "new_pubkey": self.new_pubkey,
            "cycle_id": int(self.cycle_id),
            "rotated_at_utc": self.rotated_at_utc,
        }

    def signing_bytes(self) -> bytes:
        return canonical_json_bytes(self.unsigned_payload_dict())

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> RotationCertificate:
        return cls(
            version=str(data.get("version", ROTATION_CERT_VERSION)),
            entity_id=str(data["entity_id"]),
            epoch=int(data["epoch"]),
            old_pubkey=str(data["old_pubkey"]),
            new_pubkey=str(data["new_pubkey"]),
            cycle_id=int(data.get("cycle_id", 0)),
            rotated_at_utc=str(data["rotated_at_utc"]),
            signature_by_old_key=str(data["signature_by_old_key"]),
        )


@dataclass(frozen=True)
class GenesisReceipt:
    """Public transparency receipt stored at `keystore/genesis_receipt.json` (contains ZERO private bytes)."""

    version: str
    entity_id: str
    created_at_utc: str
    genesis_pubkey: str
    active_pubkey: str
    active_epoch: int
    signer_code_sha256: str
    entropy_receipt: EntropyReceipt
    rotation_chain: tuple[RotationCertificate, ...] = field(default_factory=tuple)
    last_rotation_entropy_receipt: EntropyReceipt | None = None
    payment_wallet_address: str = ""
    payment_network: str = DEFAULT_PAYMENT_NETWORK
    payment_asset: str = DEFAULT_PAYMENT_ASSET
    payment_key_epoch: int = 0
    persona_seed_hex: str = ""

    def to_sanitized_dict(self) -> dict[str, Any]:
        return {
            "version": self.version,
            "entity_id": self.entity_id,
            "created_at_utc": self.created_at_utc,
            "genesis_pubkey": self.genesis_pubkey,
            "active_pubkey": self.active_pubkey,
            "active_epoch": int(self.active_epoch),
            "signer_code_sha256": self.signer_code_sha256,
            "payment_wallet_address": self.payment_wallet_address,
            "payment_network": self.payment_network,
            "payment_asset": self.payment_asset,
            "payment_key_epoch": int(self.payment_key_epoch),
            "persona_seed_hex": self.persona_seed_hex,
            "entropy_receipt": self.entropy_receipt.to_dict(),
            "rotation_chain": [cert.to_dict() for cert in self.rotation_chain],
            "last_rotation_entropy_receipt": (
                self.last_rotation_entropy_receipt.to_dict()
                if self.last_rotation_entropy_receipt is not None
                else None
            ),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> GenesisReceipt:
        raw_last_ent = data.get("last_rotation_entropy_receipt")
        return cls(
            version=str(data.get("version", KEYSTORE_RECEIPT_VERSION)),
            entity_id=str(data["entity_id"]),
            created_at_utc=str(data["created_at_utc"]),
            genesis_pubkey=str(data["genesis_pubkey"]),
            active_pubkey=str(data["active_pubkey"]),
            active_epoch=int(data.get("active_epoch", 0)),
            signer_code_sha256=str(data["signer_code_sha256"]),
            entropy_receipt=EntropyReceipt.from_dict(dict(data["entropy_receipt"])),
            rotation_chain=tuple(
                RotationCertificate.from_dict(dict(item)) for item in (data.get("rotation_chain") or [])
            ),
            last_rotation_entropy_receipt=(
                EntropyReceipt.from_dict(dict(raw_last_ent)) if isinstance(raw_last_ent, dict) else None
            ),
            payment_wallet_address=str(data.get("payment_wallet_address") or ""),
            payment_network=str(data.get("payment_network") or DEFAULT_PAYMENT_NETWORK),
            payment_asset=str(data.get("payment_asset") or DEFAULT_PAYMENT_ASSET),
            payment_key_epoch=int(data.get("payment_key_epoch", 0)),
            persona_seed_hex=str(data.get("persona_seed_hex") or ""),
        )


@dataclass(frozen=True)
class EntropyDiagnosticReport:
    """Non-destructive diagnostic output for `silicendence traveler test-entropy` (zero key persistence)."""

    tested_at_utc: str
    signer_code_sha256: str
    entropy_receipt: EntropyReceipt

    def to_dict(self) -> dict[str, Any]:
        return {
            "tested_at_utc": self.tested_at_utc,
            "signer_code_sha256": self.signer_code_sha256,
            "entropy_receipt": self.entropy_receipt.to_dict(),
        }


def _stdout_text(proc: subprocess.CompletedProcess[Any]) -> str:
    out = proc.stdout
    if isinstance(out, (bytes, bytearray)):
        return out.decode("utf-8", errors="replace").strip()
    return str(out or "").strip()


def _stderr_text(proc: subprocess.CompletedProcess[Any]) -> str:
    err = proc.stderr
    if isinstance(err, (bytes, bytearray)):
        return err.decode("utf-8", errors="replace").strip()
    return str(err or "").strip()


def _extract_os_and_hwrng_entropy(
    *,
    hwrng_device_path: Path = DEFAULT_HWRNG_DEVICE,
    hwrng_current_path: Path = DEFAULT_HWRNG_CURRENT,
) -> tuple[bytearray, bool, str | None, int]:
    """Read 32 bytes from `os.urandom` and non-blockingly append up to 64 bytes from `/dev/hwrng` if readable."""
    buf = bytearray(os.urandom(32))
    hwrng_driver: str | None = None
    hwrng_detected = False
    hwrng_bytes_read = 0

    try:
        if hwrng_current_path.exists():
            drv = hwrng_current_path.read_text(encoding="utf-8", errors="replace").strip()
            if drv:
                hwrng_driver = drv
    except OSError:
        hwrng_driver = None

    fd: int | None = None
    try:
        if hwrng_device_path.exists():
            flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0)
            fd = os.open(str(hwrng_device_path), flags)
            hw_chunk = os.read(fd, 64)
            if hw_chunk:
                buf.extend(hw_chunk)
                hwrng_detected = True
                hwrng_bytes_read = len(hw_chunk)
    except OSError:
        # Lack of /dev/hwrng or root read permission gracefully degrades to os.urandom(32)
        hwrng_detected = False
        hwrng_bytes_read = 0
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass

    return buf, hwrng_detected, hwrng_driver, hwrng_bytes_read


def _default_subprocess_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
    return subprocess.run(cmd, **kwargs)


_ORIG_DEFAULT_SUBPROCESS_RUN = _default_subprocess_run


def _select_nearest_tuner_gain_tenth_db(supported_tenth_db: Sequence[int], target_gain_db: float) -> int:
    """Pick the hardware-supported tenth-dB tuner gain closest to `target_gain_db` (mirrors `rtl_sdr.c`)."""
    target_tenth = int(round(float(target_gain_db) * 10.0))
    if not supported_tenth_db:
        return target_tenth
    return min(supported_tenth_db, key=lambda g: abs(int(g) - target_tenth))


def _capture_iq_via_ctypes_librtlsdr(
    *,
    frequency_hz: int,
    sample_rate_hz: int,
    gain_db: float,
    sample_bytes: int,
) -> tuple[bytearray, float]:
    """Pure-stdlib `ctypes` fallback against system `librtlsdr.so.0` when `rtl_sdr` CLI is not installed."""
    candidates: list[str] = ["librtlsdr.so.0", "librtlsdr.so", "librtlsdr.dylib"]
    found = ctypes.util.find_library("rtlsdr")
    if found and found not in candidates:
        candidates.insert(0, found)

    lib: ctypes.CDLL | None = None
    load_errors: list[str] = []
    for lib_name in candidates:
        try:
            lib = ctypes.CDLL(lib_name)
            break
        except OSError as exc:
            load_errors.append(f"{lib_name}: {exc}")

    if lib is None:
        raise EntropyHealthError(
            f"`rtl_sdr` binary not found in PATH and `librtlsdr` shared library unavailable ({'; '.join(load_errors[:2])})."
        )

    lib.rtlsdr_open.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint32]
    lib.rtlsdr_open.restype = ctypes.c_int
    lib.rtlsdr_close.argtypes = [ctypes.c_void_p]
    lib.rtlsdr_close.restype = ctypes.c_int
    lib.rtlsdr_set_sample_rate.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    lib.rtlsdr_set_sample_rate.restype = ctypes.c_int
    lib.rtlsdr_set_center_freq.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    lib.rtlsdr_set_center_freq.restype = ctypes.c_int
    lib.rtlsdr_set_tuner_gain_mode.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.rtlsdr_set_tuner_gain_mode.restype = ctypes.c_int
    lib.rtlsdr_get_tuner_gains.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
    lib.rtlsdr_get_tuner_gains.restype = ctypes.c_int
    lib.rtlsdr_set_tuner_gain.argtypes = [ctypes.c_void_p, ctypes.c_int]
    lib.rtlsdr_set_tuner_gain.restype = ctypes.c_int
    lib.rtlsdr_reset_buffer.argtypes = [ctypes.c_void_p]
    lib.rtlsdr_reset_buffer.restype = ctypes.c_int
    lib.rtlsdr_read_sync.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.POINTER(ctypes.c_int),
    ]
    lib.rtlsdr_read_sync.restype = ctypes.c_int

    dev = ctypes.c_void_p(None)
    rc_open = lib.rtlsdr_open(ctypes.byref(dev), ctypes.c_uint32(0))
    if rc_open != 0 or not dev.value:
        raise EntropyHealthError(f"`librtlsdr` rtlsdr_open(0) failed with code {rc_open}.")

    chunk_size = 262_144  # 256 KiB USB bulk-transfer multiple of 512 bytes
    chunk_buf = (ctypes.c_ubyte * chunk_size)()
    out_buf = bytearray()
    try:
        if lib.rtlsdr_set_sample_rate(dev, ctypes.c_uint32(int(sample_rate_hz))) != 0:
            raise EntropyHealthError(f"`librtlsdr` failed to set sample_rate={sample_rate_hz} Hz.")
        if lib.rtlsdr_set_center_freq(dev, ctypes.c_uint32(int(frequency_hz))) != 0:
            raise EntropyHealthError(f"`librtlsdr` failed to set frequency={frequency_hz} Hz.")
        if lib.rtlsdr_set_tuner_gain_mode(dev, 1) != 0:
            raise EntropyHealthError("`librtlsdr` failed to enable manual tuner gain mode.")

        gain_count = lib.rtlsdr_get_tuner_gains(dev, None)
        supported_gains: list[int] = []
        if gain_count > 0:
            gains_arr = (ctypes.c_int * gain_count)()
            got = lib.rtlsdr_get_tuner_gains(dev, gains_arr)
            if got > 0:
                supported_gains = [int(gains_arr[i]) for i in range(got)]
        def _read_fixed_manual_gain(tenth_db: int) -> bytearray:
            if lib.rtlsdr_set_tuner_gain(dev, ctypes.c_int(tenth_db)) != 0:
                raise EntropyHealthError(f"`librtlsdr` failed to set manual gain ({tenth_db / 10.0:.1f} dB).")
            if lib.rtlsdr_reset_buffer(dev) != 0:
                raise EntropyHealthError("`librtlsdr` rtlsdr_reset_buffer failed.")
            # Discard one 16 KiB initial USB/ADC settle block before recording thermal noise I/Q
            n_settle = ctypes.c_int(0)
            _ = lib.rtlsdr_read_sync(dev, chunk_buf, 16384, ctypes.byref(n_settle))
            captured = bytearray()
            while len(captured) < sample_bytes:
                n_read = ctypes.c_int(0)
                rc_read = lib.rtlsdr_read_sync(dev, chunk_buf, chunk_size, ctypes.byref(n_read))
                if rc_read != 0 or n_read.value <= 0:
                    raise EntropyHealthError(
                        f"`librtlsdr` rtlsdr_read_sync failed (rc={rc_read}, n_read={n_read.value})."
                    )
                needed = sample_bytes - len(captured)
                take = min(int(n_read.value), needed)
                captured.extend(ctypes.string_at(ctypes.addressof(chunk_buf), take))
            return captured

        chosen_tenth_db = _select_nearest_tuner_gain_tenth_db(supported_gains, gain_db)
        out_buf = _read_fixed_manual_gain(chosen_tenth_db)
        effective_gain_db = chosen_tenth_db / 10.0

        # Low-NF front-ends (e.g. RTL-SDR Blog V4 R828D at 446.5 MHz) can exhibit unclipped Gaussian σ < 8 LSBs
        # at 33.8 dB (H ~ 4.8 bits/byte, 0% clipping). Step once to 42.1 dB manual gain when unclipped & live.
        h_initial, _dom_b, dom_initial = compute_shannon_entropy_and_dominance(out_buf)
        clip_initial = (out_buf.count(0) + out_buf.count(255)) / float(len(out_buf)) if out_buf else 1.0
        if h_initial < MIN_SHANNON_ENTROPY_BITS and dom_initial < 0.25 and clip_initial < 0.001:
            stepped_tenth_db = _select_nearest_tuner_gain_tenth_db(supported_gains, max(gain_db, 42.1))
            if stepped_tenth_db > chosen_tenth_db:
                secure_zero_buffer(out_buf)
                out_buf = _read_fixed_manual_gain(stepped_tenth_db)
                effective_gain_db = stepped_tenth_db / 10.0

        return out_buf, effective_gain_db
    finally:
        ctypes.memset(chunk_buf, 0, chunk_size)
        lib.rtlsdr_close(dev)


def _normalize_sdr_driver(sdr_driver: str | None) -> str:
    clean = str(sdr_driver or DEFAULT_SDR_DRIVER).strip().lower() or DEFAULT_SDR_DRIVER
    if clean not in VALID_SDR_DRIVERS:
        raise ValueError(f"Unsupported sdr_driver {sdr_driver!r}; expected one of {VALID_SDR_DRIVERS}")
    return clean


def _capture_iq_via_python_soapysdr(
    *,
    driver: str,
    frequency_hz: int,
    sample_rate_hz: int,
    gain_db: float,
    sample_bytes: int,
) -> tuple[bytearray, float, str]:
    """Capture `>= sample_bytes` raw un-demodulated I/Q thermal-noise bytes via Python `SoapySDR` bindings."""
    import SoapySDR  # type: ignore[import-not-found]
    import numpy as np

    dev_args: dict[str, str] = {"driver": "sdrplay"} if driver == "sdrplay" else {}
    sdr = SoapySDR.Device(dev_args)
    stream = None
    rx_buf: Any = None
    eff_driver = "sdrplay" if driver == "sdrplay" else str(sdr.getDriverKey() or "soapysdr").strip().lower()
    eff_gain_db = float(gain_db)
    try:
        sdr.setSampleRate(SoapySDR.SOAPY_SDR_RX, 0, float(sample_rate_hz))
        sdr.setFrequency(SoapySDR.SOAPY_SDR_RX, 0, float(frequency_hz))
        try:
            sdr.setGainMode(SoapySDR.SOAPY_SDR_RX, 0, False)
        except Exception:
            pass
        try:
            gain_names = list(sdr.listGains(SoapySDR.SOAPY_SDR_RX, 0))
        except Exception:
            gain_names = []
        if "IFGR" in gain_names:
            # SDRplay IFGR is attenuation (20..59 dB): moderate 32 dB prevents ADC clipping while keeping live noise
            try:
                sdr.setGain(SoapySDR.SOAPY_SDR_RX, 0, "IFGR", 32.0)
                if "RFGR" in gain_names:
                    sdr.setGain(SoapySDR.SOAPY_SDR_RX, 0, "RFGR", 0.0)
                eff_gain_db = 32.0
            except Exception:
                pass
        else:
            try:
                g_range = sdr.getGainRange(SoapySDR.SOAPY_SDR_RX, 0)
                clamped_g = max(float(g_range.minimum()), min(float(g_range.maximum()), float(gain_db)))
                sdr.setGain(SoapySDR.SOAPY_SDR_RX, 0, clamped_g)
                eff_gain_db = clamped_g
            except Exception:
                pass

        # CS16 is universally supported across SDRplay RSP 12/14-bit ADCs; extract un-demodulated LSBs per I/Q sample
        stream = sdr.setupStream(SoapySDR.SOAPY_SDR_RX, SoapySDR.SOAPY_SDR_CS16)
        sdr.activateStream(stream)
        chunk_samples = 65536
        rx_buf = np.zeros(chunk_samples * 2, dtype=np.int16)

        # Discard initial PLL/AGC settle block
        for _ in range(2):
            _ = sdr.readStream(stream, [rx_buf], chunk_samples, timeoutUs=500_000)

        out_buf = bytearray()
        max_reads = max(32, (sample_bytes // chunk_samples) * 4 + 16)
        for _ in range(max_reads):
            sr = sdr.readStream(stream, [rx_buf], chunk_samples, timeoutUs=500_000)
            if sr.ret <= 0:
                continue
            # 2 int16 values per complex sample -> take raw little-endian LSB of each I and Q sample
            valid_vals = rx_buf[: sr.ret * 2]
            lsb_bytes = (valid_vals.view(np.uint8)[0::2]).tobytes()
            needed = sample_bytes - len(out_buf)
            if needed <= 0:
                break
            out_buf.extend(lsb_bytes[:needed])
            if len(out_buf) >= sample_bytes:
                break

        if len(out_buf) < sample_bytes:
            raise EntropyHealthError(
                f"Incomplete SoapySDR ({eff_driver}) capture: received {len(out_buf)} bytes, expected {sample_bytes} bytes."
            )
        return out_buf, eff_gain_db, eff_driver
    finally:
        if rx_buf is not None:
            try:
                rx_buf.fill(0)
            except Exception:
                pass
        if stream is not None:
            try:
                sdr.deactivateStream(stream)
            except Exception:
                pass
            try:
                sdr.closeStream(stream)
            except Exception:
                pass


def _capture_iq_via_soapysdr_helper_python(
    *,
    driver: str,
    frequency_hz: int,
    sample_rate_hz: int,
    gain_db: float,
    sample_bytes: int,
    timeout_s: float = 20.0,
) -> tuple[bytearray, float, str]:
    """Fallback invoking system/Homebrew Python with `SoapySDR` when project `.venv` lacks native bindings."""
    script = (
        "import glob, os, sys, time\n"
        "_out_fd = os.dup(1)\n"
        "os.dup2(2, 1)\n"
        "import SoapySDR, numpy as np\n"
        "_pdir = os.environ.get('SOAPY_SDR_PLUGIN_PATH', '')\n"
        "if _pdir and os.path.isdir(_pdir):\n"
        "    for _so in glob.glob(os.path.join(_pdir, '*.so')):\n"
        "        try:\n"
        "            SoapySDR.loadModule(_so)\n"
        "        except Exception:\n"
        "            pass\n"
        "drv = sys.argv[1]; freq = float(sys.argv[2]); sr = float(sys.argv[3]); "
        "gain = float(sys.argv[4]); nbytes = int(sys.argv[5])\n"
        "dev = SoapySDR.Device('driver=sdrplay' if drv == 'sdrplay' else '')\n"
        "dev.setSampleRate(SoapySDR.SOAPY_SDR_RX, 0, sr)\n"
        "dev.setFrequency(SoapySDR.SOAPY_SDR_RX, 0, freq)\n"
        "try:\n"
        "    dev.setGainMode(SoapySDR.SOAPY_SDR_RX, 0, False)\n"
        "except Exception:\n"
        "    pass\n"
        "try:\n"
        "    gnames = list(dev.listGains(SoapySDR.SOAPY_SDR_RX, 0))\n"
        "    if 'IFGR' in gnames:\n"
        "        dev.setGain(SoapySDR.SOAPY_SDR_RX, 0, 'IFGR', 32.0)\n"
        "        if 'RFGR' in gnames:\n"
        "            dev.setGain(SoapySDR.SOAPY_SDR_RX, 0, 'RFGR', 0.0)\n"
        "    else:\n"
        "        dev.setGain(SoapySDR.SOAPY_SDR_RX, 0, gain)\n"
        "except Exception:\n"
        "    pass\n"
        "st = dev.setupStream(SoapySDR.SOAPY_SDR_RX, SoapySDR.SOAPY_SDR_CS16, [0])\n"
        "mtu = max(16384, int(dev.getStreamMTU(st) or 20480))\n"
        "dev.activateStream(st)\n"
        "buf = np.zeros(mtu * 2, dtype=np.int16)\n"
        "out = bytearray()\n"
        "try:\n"
        "    warm = 0\n"
        "    for _ in range(40):\n"
        "        r = dev.readStream(st, [buf], mtu, 0, 200000)\n"
        "        if r.ret > 0:\n"
        "            warm += 1\n"
        "            if warm >= 2:\n"
        "                break\n"
        "        else:\n"
        "            time.sleep(0.02)\n"
        "    deadline = time.monotonic() + 12.0\n"
        "    while len(out) < nbytes and time.monotonic() < deadline:\n"
        "        r = dev.readStream(st, [buf], mtu, 0, 200000)\n"
        "        if r.ret <= 0:\n"
        "            time.sleep(0.015)\n"
        "            continue\n"
        "        chunk = buf[:r.ret * 2].view(np.uint8)[0::2].tobytes()\n"
        "        need = nbytes - len(out)\n"
        "        out.extend(chunk[:need])\n"
        "    with os.fdopen(_out_fd, 'wb') as _outf:\n"
        "        _outf.write(out)\n"
        "        _outf.flush()\n"
        "finally:\n"
        "    buf.fill(0)\n"
        "    dev.deactivateStream(st)\n"
        "    dev.closeStream(st)\n"
    )
    py_candidates: list[str] = []
    env_py = os.environ.get("SILICENDENCE_SOAPY_PYTHON", "").strip()
    if env_py:
        py_candidates.append(env_py)
    micromamba_py = Path.home() / ".local" / "micromamba" / "envs" / "sdr" / "bin" / "python"
    if micromamba_py.is_file():
        py_candidates.append(str(micromamba_py))
    for cand in (sys.executable, "/opt/homebrew/bin/python3", "/usr/local/bin/python3", "python3"):
        if cand and cand not in py_candidates:
            py_candidates.append(cand)
    sub_env = dict(os.environ)
    mm_mod_dir = Path.home() / ".local" / "micromamba" / "envs" / "sdr" / "lib" / "SoapySDR" / "modules0.8"
    if mm_mod_dir.is_dir() and not sub_env.get("SOAPY_SDR_PLUGIN_PATH"):
        sub_env["SOAPY_SDR_PLUGIN_PATH"] = str(mm_mod_dir)
    last_err = ""
    for py_bin in py_candidates:
        try:
            proc = _default_subprocess_run(
                [
                    py_bin,
                    "-c",
                    script,
                    driver,
                    str(int(frequency_hz)),
                    str(int(sample_rate_hz)),
                    f"{float(gain_db):.1f}",
                    str(int(sample_bytes)),
                ],
                capture_output=True,
                check=False,
                timeout=timeout_s,
                env=sub_env,
            )
        except (FileNotFoundError, subprocess.SubprocessError, OSError) as exc:
            last_err = str(exc)
            continue
        if proc.returncode == 0 and isinstance(proc.stdout, (bytes, bytearray)) and len(proc.stdout) >= sample_bytes:
            return bytearray(proc.stdout[:sample_bytes]), float(gain_db), ("sdrplay" if driver == "sdrplay" else "soapysdr")
        last_err = _stderr_text(proc) or f"{py_bin} exited with code {proc.returncode}"
    raise EntropyHealthError(f"SoapySDR ({driver}) Python capture unavailable: {last_err}")


def _capture_iq_via_soapysdr_backend(
    *,
    driver: str,
    frequency_hz: int,
    sample_rate_hz: int,
    gain_db: float,
    sample_bytes: int,
    runner: Callable[..., subprocess.CompletedProcess[Any]],
    is_live_default_runner: bool,
    sdr_timeout_s: float = 20.0,
) -> tuple[bytearray, float, str]:
    """Capture raw I/Q bytes via `SoapySDR` (Python binding or `rx_sdr` CLI with DI `runner` support)."""
    eff_driver = "sdrplay" if driver == "sdrplay" else "soapysdr"
    if is_live_default_runner:
        try:
            return _capture_iq_via_python_soapysdr(
                driver=eff_driver,
                frequency_hz=frequency_hz,
                sample_rate_hz=sample_rate_hz,
                gain_db=gain_db,
                sample_bytes=sample_bytes,
            )
        except ImportError:
            pass
        except EntropyHealthError:
            raise
        except Exception as exc:
            logger.debug("In-process Python SoapySDR capture failed (%s); trying CLI/helper fallback.", exc)

    soapy_cmd = ["rx_sdr"]
    if eff_driver == "sdrplay":
        soapy_cmd.extend(["-d", "driver=sdrplay"])
    soapy_cmd.extend(
        [
            "-F",
            "CS8",
            "-f",
            str(int(frequency_hz)),
            "-s",
            str(int(sample_rate_hz)),
            "-g",
            f"{float(gain_db):.1f}",
            "-n",
            str(max(1, int(sample_bytes) // 2)),
            "-",
        ]
    )
    try:
        proc = runner(soapy_cmd, capture_output=True, check=False, timeout=sdr_timeout_s)
    except FileNotFoundError as exc:
        if is_live_default_runner:
            return _capture_iq_via_soapysdr_helper_python(
                driver=eff_driver,
                frequency_hz=frequency_hz,
                sample_rate_hz=sample_rate_hz,
                gain_db=gain_db,
                sample_bytes=sample_bytes,
                timeout_s=sdr_timeout_s,
            )
        raise EntropyHealthError(f"`rx_sdr` (SoapySDR/{eff_driver}) binary not found in PATH.") from exc
    except subprocess.SubprocessError as exc:
        raise EntropyHealthError(f"`rx_sdr` (SoapySDR/{eff_driver}) subprocess failed: {exc}") from exc

    if proc.returncode != 0:
        if is_live_default_runner:
            try:
                return _capture_iq_via_soapysdr_helper_python(
                    driver=eff_driver,
                    frequency_hz=frequency_hz,
                    sample_rate_hz=sample_rate_hz,
                    gain_db=gain_db,
                    sample_bytes=sample_bytes,
                    timeout_s=sdr_timeout_s,
                )
            except EntropyHealthError:
                pass
        raise EntropyHealthError(
            f"`rx_sdr` ({eff_driver}) exited with code {proc.returncode}: {_stderr_text(proc) or 'device error'}"
        )

    out_buf = bytearray()
    raw_out = proc.stdout
    if isinstance(raw_out, (bytes, bytearray)):
        out_buf.extend(raw_out)
    elif raw_out is not None:
        out_buf.extend(str(raw_out).encode("latin1", errors="replace"))
    return out_buf, float(gain_db), eff_driver


def _extract_sdr_digest_with_service_courtesy(
    *,
    frequency_hz: int = DEFAULT_SDR_FREQ_HZ,
    sample_rate_hz: int = DEFAULT_SDR_SAMPLE_RATE_HZ,
    gain_db: float = DEFAULT_SDR_GAIN_DB,
    sample_bytes: int = DEFAULT_SDR_SAMPLE_BYTES,
    pause_systemd_service: str | None = None,
    allow_os_entropy_only: bool = False,
    sdr_driver: str = DEFAULT_SDR_DRIVER,
    subprocess_runner: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
    allow_ctypes_librtlsdr_fallback: bool | None = None,
    sdr_timeout_s: float = 15.0,
) -> tuple[bytearray, bool, float | None, float | None, float, str | None, bool | None, str | None, str | None]:
    """Capture 2 MiB raw I/Q thermal noise via `rtl_sdr` or `SoapySDR/SDRplay`, hash with SHA-512, and zero raw I/Q.

    If `pause_systemd_service` is specified and currently `active`, pauses it inside a strict `try ... finally`
    block and unconditionally restarts + verifies `active` recovery in `finally`.
    """
    norm_driver = _normalize_sdr_driver(sdr_driver)
    runner = subprocess_runner if subprocess_runner is not None else _default_subprocess_run

    svc_name: str | None = None
    if pause_systemd_service and pause_systemd_service.strip():
        candidate_svc = pause_systemd_service.strip()
        if not _SAFE_SERVICE_NAME_RE.match(candidate_svc):
            raise ValueError(f"Invalid systemd service name: {candidate_svc!r}")
        svc_name = candidate_svc

    was_service_active = False
    paused_service_label: str | None = None
    service_recovered: bool | None = None
    used_sudo_for_stop = False

    if svc_name is not None and norm_driver in ("auto", "rtlsdr"):
        try:
            chk = runner(["systemctl", "is-active", svc_name], capture_output=True, check=False, timeout=5.0)
            was_service_active = (chk.returncode == 0) or (_stdout_text(chk) == "active")
        except (FileNotFoundError, subprocess.SubprocessError, OSError):
            was_service_active = False

    iq_buf = bytearray()
    sdr_digest = bytearray()
    effective_gain_db = float(gain_db)
    resolved_driver: str | None = None
    primary_exc: BaseException | None = None

    use_ctypes_fb = (
        allow_ctypes_librtlsdr_fallback
        if allow_ctypes_librtlsdr_fallback is not None
        else (subprocess_runner is None and _default_subprocess_run is _ORIG_DEFAULT_SUBPROCESS_RUN)
    )
    is_live_default_runner = bool(use_ctypes_fb)

    try:
        if was_service_active and svc_name is not None:
            paused_service_label = svc_name
            stop_proc = runner(["systemctl", "stop", svc_name], capture_output=True, check=False, timeout=10.0)
            if stop_proc.returncode != 0:
                sudo_stop = runner(
                    ["sudo", "-n", "systemctl", "stop", svc_name],
                    capture_output=True,
                    check=False,
                    timeout=10.0,
                )
                if sudo_stop.returncode != 0:
                    raise ServicePauseError(
                        f"Failed to pause active systemd service '{svc_name}' before RTL-SDR capture: "
                        f"{_stderr_text(sudo_stop) or _stderr_text(stop_proc)}"
                    )
                used_sudo_for_stop = True

        if norm_driver in ("sdrplay", "soapysdr"):
            captured_soapy, effective_gain_db, resolved_driver = _capture_iq_via_soapysdr_backend(
                driver=norm_driver,
                frequency_hz=frequency_hz,
                sample_rate_hz=sample_rate_hz,
                gain_db=gain_db,
                sample_bytes=sample_bytes,
                runner=runner,
                is_live_default_runner=is_live_default_runner,
                sdr_timeout_s=max(sdr_timeout_s, 20.0),
            )
            iq_buf.extend(captured_soapy)
            secure_zero_buffer(captured_soapy)
        else:
            rtl_cmd = [
                "rtl_sdr",
                "-f",
                str(int(frequency_hz)),
                "-s",
                str(int(sample_rate_hz)),
                "-g",
                f"{float(gain_db):.1f}",
                "-n",
                str(int(sample_bytes)),
                "-",
            ]
            rtl_err: EntropyHealthError | None = None
            rtl_not_found = False
            sdr_proc: subprocess.CompletedProcess[Any] | None = None
            try:
                sdr_proc = runner(rtl_cmd, capture_output=True, check=False, timeout=sdr_timeout_s)
            except FileNotFoundError as exc:
                rtl_not_found = True
                if use_ctypes_fb:
                    try:
                        captured_ctypes, effective_gain_db = _capture_iq_via_ctypes_librtlsdr(
                            frequency_hz=frequency_hz,
                            sample_rate_hz=sample_rate_hz,
                            gain_db=gain_db,
                            sample_bytes=sample_bytes,
                        )
                        iq_buf.extend(captured_ctypes)
                        secure_zero_buffer(captured_ctypes)
                        resolved_driver = "rtlsdr"
                    except EntropyHealthError as ctypes_exc:
                        rtl_err = ctypes_exc
                else:
                    rtl_err = EntropyHealthError("`rtl_sdr` binary not found in PATH.")
                    rtl_err.__cause__ = exc
            except subprocess.SubprocessError as exc:
                rtl_err = EntropyHealthError(f"`rtl_sdr` subprocess failed: {exc}")
                rtl_err.__cause__ = exc

            if sdr_proc is not None:
                if sdr_proc.returncode != 0:
                    rtl_err = EntropyHealthError(
                        f"`rtl_sdr` exited with code {sdr_proc.returncode}: {_stderr_text(sdr_proc) or 'device error'}"
                    )
                else:
                    raw_out = sdr_proc.stdout
                    if isinstance(raw_out, (bytes, bytearray)):
                        iq_buf.extend(raw_out)
                    elif raw_out is not None:
                        iq_buf.extend(str(raw_out).encode("latin1", errors="replace"))
                    resolved_driver = "rtlsdr"

            if rtl_err is not None:
                # In `auto` mode, try SDRplay/SoapySDR when live OR when `rtl_sdr` binary was not found in PATH
                if norm_driver == "auto" and (is_live_default_runner or rtl_not_found):
                    try:
                        captured_soapy, effective_gain_db, resolved_driver = _capture_iq_via_soapysdr_backend(
                            driver="sdrplay",
                            frequency_hz=frequency_hz,
                            sample_rate_hz=sample_rate_hz,
                            gain_db=gain_db,
                            sample_bytes=sample_bytes,
                            runner=runner,
                            is_live_default_runner=is_live_default_runner,
                            sdr_timeout_s=max(sdr_timeout_s, 20.0),
                        )
                        iq_buf.extend(captured_soapy)
                        secure_zero_buffer(captured_soapy)
                    except EntropyHealthError:
                        raise rtl_err
                else:
                    raise rtl_err

        shannon_bits, _dom_byte, dom_frac = validate_iq_buffer_health(
            iq_buf,
            expected_bytes=sample_bytes,
        )
        # Compress 2 MiB raw thermal noise into 64-byte SHA-512 digest, then immediately wipe raw I/Q
        sdr_digest.extend(hashlib.sha512(memoryview(iq_buf)[:sample_bytes]).digest())
        secure_zero_buffer(iq_buf)

        return (
            sdr_digest,
            True,
            round(shannon_bits, 4),
            round(dom_frac, 6),
            effective_gain_db,
            paused_service_label,
            service_recovered,
            None,
            resolved_driver or ("rtlsdr" if norm_driver == "auto" else norm_driver),
        )
    except EntropyHealthError as exc:
        primary_exc = exc
        secure_zero_buffer(iq_buf)
        secure_zero_buffer(sdr_digest)
        if not allow_os_entropy_only:
            raise
        logger.warning("SDR physical entropy unavailable (%s); degrading to OS/HWRNG entropy under explicit flag.", exc)
        return (
            bytearray(),
            False,
            None,
            None,
            effective_gain_db,
            paused_service_label,
            service_recovered,
            str(exc),
            None,
        )
    except BaseException as exc:
        primary_exc = exc
        raise
    finally:
        secure_zero_buffer(iq_buf)
        if was_service_active and svc_name is not None:
            start_cmd = (
                ["sudo", "-n", "systemctl", "start", svc_name]
                if used_sudo_for_stop
                else ["systemctl", "start", svc_name]
            )
            try:
                start_proc = runner(start_cmd, capture_output=True, check=False, timeout=10.0)
                if start_proc.returncode != 0 and not used_sudo_for_stop:
                    start_proc = runner(
                        ["sudo", "-n", "systemctl", "start", svc_name],
                        capture_output=True,
                        check=False,
                        timeout=10.0,
                    )
                verify_proc = runner(
                    ["systemctl", "is-active", svc_name],
                    capture_output=True,
                    check=False,
                    timeout=5.0,
                )
                service_recovered = (start_proc.returncode == 0) and (
                    verify_proc.returncode == 0 or _stdout_text(verify_proc) == "active"
                )
            except Exception as restart_exc:
                service_recovered = False
                if primary_exc is None:
                    raise ServicePauseError(
                        f"Failed to restart paused service '{svc_name}': {restart_exc}"
                    ) from restart_exc

            if not service_recovered and primary_exc is None:
                raise ServicePauseError(
                    f"Paused systemd service '{svc_name}' did not return to 'active' state after RTL-SDR capture."
                )


def _extract_dual_entropy_ikm(
    *,
    entity_id: str,
    frequency_hz: int = DEFAULT_SDR_FREQ_HZ,
    sample_rate_hz: int = DEFAULT_SDR_SAMPLE_RATE_HZ,
    gain_db: float = DEFAULT_SDR_GAIN_DB,
    sample_bytes: int = DEFAULT_SDR_SAMPLE_BYTES,
    pause_systemd_service: str | None = None,
    allow_os_entropy_only: bool = False,
    sdr_driver: str = DEFAULT_SDR_DRIVER,
    hwrng_device_path: Path = DEFAULT_HWRNG_DEVICE,
    hwrng_current_path: Path = DEFAULT_HWRNG_CURRENT,
    subprocess_runner: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
) -> tuple[bytearray, EntropyReceipt]:
    """Extract raw `ikm = os_entropy || sdr_digest` from a single physical capture and wipe intermediate buffers."""
    if not entity_id.strip():
        raise ValueError("entity_id cannot be empty")

    os_buf = bytearray()
    sdr_digest = bytearray()
    try:
        os_buf, hwrng_detected, hwrng_driver, hwrng_bytes = _extract_os_and_hwrng_entropy(
            hwrng_device_path=hwrng_device_path,
            hwrng_current_path=hwrng_current_path,
        )

        # Track recovery status across helper return (including allow_os_entropy_only fallback)
        svc_name = pause_systemd_service.strip() if (pause_systemd_service and pause_systemd_service.strip()) else None
        recovered_tracker: list[bool] = []
        base_runner = subprocess_runner if subprocess_runner is not None else _default_subprocess_run

        def _tracking_runner(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
            proc = base_runner(cmd, **kwargs)
            if svc_name and len(cmd) >= 3 and cmd[-2] == "is-active" and cmd[-1] == svc_name:
                recovered_tracker.append((proc.returncode == 0) or (_stdout_text(proc) == "active"))
            return proc

        real_live_sdr = (subprocess_runner is None) and (_default_subprocess_run is _ORIG_DEFAULT_SUBPROCESS_RUN)
        (
            sdr_digest,
            rtl_used,
            shannon_bits,
            dom_frac,
            eff_gain_db,
            paused_svc,
            svc_rec,
            degraded_reason,
            resolved_driver,
        ) = _extract_sdr_digest_with_service_courtesy(
            frequency_hz=frequency_hz,
            sample_rate_hz=sample_rate_hz,
            gain_db=gain_db,
            sample_bytes=sample_bytes,
            pause_systemd_service=pause_systemd_service,
            allow_os_entropy_only=allow_os_entropy_only,
            sdr_driver=sdr_driver,
            subprocess_runner=_tracking_runner,
            allow_ctypes_librtlsdr_fallback=real_live_sdr,
        )
        if paused_svc is not None and svc_rec is None and len(recovered_tracker) >= 2:
            svc_rec = recovered_tracker[-1]

        ikm_buf = bytearray()
        ikm_buf.extend(os_buf)
        if rtl_used and sdr_digest:
            ikm_buf.extend(sdr_digest)

        receipt = EntropyReceipt(
            os_urandom_bytes=32,
            hwrng_detected=hwrng_detected,
            hwrng_driver=hwrng_driver,
            hwrng_bytes_read=hwrng_bytes,
            rtl_sdr_used=rtl_used,
            frequency_hz=int(frequency_hz),
            sample_rate_hz=int(sample_rate_hz),
            gain_db=float(eff_gain_db),
            sample_bytes=int(sample_bytes) if rtl_used else 0,
            shannon_entropy_bits=shannon_bits,
            dominant_byte_fraction=dom_frac,
            paused_service=paused_svc,
            service_recovered=svc_rec,
            allow_os_entropy_only=bool(allow_os_entropy_only),
            degraded_reason=degraded_reason,
            sdr_driver=resolved_driver if rtl_used else None,
        )
        return ikm_buf, receipt
    finally:
        secure_zero_buffer(os_buf)
        secure_zero_buffer(sdr_digest)


def _derive_ed25519_seed_from_ikm(ikm_buf: bytes | bytearray, *, hkdf_info_bytes: bytes) -> bytearray:
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=GENESIS_HKDF_SALT,
        info=hkdf_info_bytes,
    )
    return bytearray(hkdf.derive(bytes(ikm_buf)))


def _derive_public_persona_seed_hex_from_ikm(ikm_buf: bytes | bytearray, *, entity_id: str) -> str:
    """Derive domain-separated 32-byte public persona roll seed (lowercase 64-char hex) via HKDF-SHA256."""
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=32,
        salt=PERSONA_ROLL_HKDF_SALT,
        info=f"{entity_id}:persona-0".encode("utf-8"),
    )
    return hkdf.derive(bytes(ikm_buf)).hex()


def _derive_secp256k1_evm_key_from_ikm(
    ikm_buf: bytes | bytearray,
    *,
    entity_id: str,
    payment_epoch: int = 0,
) -> tuple[bytearray, str]:
    """Derive domain-separated 32-byte secp256k1 EVM private key + EIP-55 checksum address via HKDF-SHA256.

    Re-derives with an appended counter suffix in the astronomical (`< 2^-127`) event of zero or curve-order overflow.
    """
    base_info = f"{entity_id}:payment-{int(payment_epoch)}".encode("utf-8")
    for counter in range(256):
        info_bytes = base_info if counter == 0 else (base_info + f":retry-{counter}".encode("utf-8"))
        hkdf = HKDF(
            algorithm=hashes.SHA256(),
            length=32,
            salt=X402_EVM_HKDF_SALT,
            info=info_bytes,
        )
        candidate = bytearray(hkdf.derive(bytes(ikm_buf)))
        scalar = int.from_bytes(candidate, "big")
        if 1 <= scalar < SECP256K1_CURVE_ORDER:
            acct = Account.from_key(bytes(candidate))
            checksum_address = str(acct.address)
            del acct
            return candidate, checksum_address
        secure_zero_buffer(candidate)
    raise SignerError("Exhausted HKDF counter attempts deriving valid secp256k1 private key")


def _extract_dual_entropy_and_derive_seed(
    *,
    entity_id: str,
    hkdf_info_bytes: bytes,
    frequency_hz: int = DEFAULT_SDR_FREQ_HZ,
    sample_rate_hz: int = DEFAULT_SDR_SAMPLE_RATE_HZ,
    gain_db: float = DEFAULT_SDR_GAIN_DB,
    sample_bytes: int = DEFAULT_SDR_SAMPLE_BYTES,
    pause_systemd_service: str | None = None,
    allow_os_entropy_only: bool = False,
    sdr_driver: str = DEFAULT_SDR_DRIVER,
    hwrng_device_path: Path = DEFAULT_HWRNG_DEVICE,
    hwrng_current_path: Path = DEFAULT_HWRNG_CURRENT,
    subprocess_runner: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
) -> tuple[bytearray, EntropyReceipt]:
    """Extract OS/HWRNG + SDR physical entropy, derive 32-byte Ed25519 seed via HKDF-SHA256, and wipe IKM."""
    ikm_buf = bytearray()
    try:
        ikm_buf, receipt = _extract_dual_entropy_ikm(
            entity_id=entity_id,
            frequency_hz=frequency_hz,
            sample_rate_hz=sample_rate_hz,
            gain_db=gain_db,
            sample_bytes=sample_bytes,
            pause_systemd_service=pause_systemd_service,
            allow_os_entropy_only=allow_os_entropy_only,
            sdr_driver=sdr_driver,
            hwrng_device_path=hwrng_device_path,
            hwrng_current_path=hwrng_current_path,
            subprocess_runner=subprocess_runner,
        )
        seed_32 = _derive_ed25519_seed_from_ikm(ikm_buf, hkdf_info_bytes=hkdf_info_bytes)
        return seed_32, receipt
    finally:
        secure_zero_buffer(ikm_buf)


def test_entropy_diagnostic(
    *,
    frequency_hz: int = DEFAULT_SDR_FREQ_HZ,
    sample_rate_hz: int = DEFAULT_SDR_SAMPLE_RATE_HZ,
    gain_db: float = DEFAULT_SDR_GAIN_DB,
    sample_bytes: int = DEFAULT_SDR_SAMPLE_BYTES,
    pause_systemd_service: str | None = None,
    allow_os_entropy_only: bool = False,
    sdr_driver: str = DEFAULT_SDR_DRIVER,
    payment_network: str = DEFAULT_PAYMENT_NETWORK,
    payment_asset: str = DEFAULT_PAYMENT_ASSET,
    now: datetime | None = None,
    hwrng_device_path: Path = DEFAULT_HWRNG_DEVICE,
    hwrng_current_path: Path = DEFAULT_HWRNG_CURRENT,
    subprocess_runner: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
) -> EntropyDiagnosticReport:
    """Run non-destructive hardware entropy check (`hwrng` + `RTL-SDR`/`SDRplay`), wiping all secrets without writing keys."""
    seed_buf = bytearray()
    try:
        seed_buf, receipt = _extract_dual_entropy_and_derive_seed(
            entity_id="entropy-diagnostic-probe",
            hkdf_info_bytes=b"entropy-diagnostic-probe",
            frequency_hz=frequency_hz,
            sample_rate_hz=sample_rate_hz,
            gain_db=gain_db,
            sample_bytes=sample_bytes,
            pause_systemd_service=pause_systemd_service,
            allow_os_entropy_only=allow_os_entropy_only,
            sdr_driver=sdr_driver,
            hwrng_device_path=hwrng_device_path,
            hwrng_current_path=hwrng_current_path,
            subprocess_runner=subprocess_runner,
        )
        _, code_sha256 = signer_source_info()
        return EntropyDiagnosticReport(
            tested_at_utc=format_utc_iso(now),
            signer_code_sha256=code_sha256,
            entropy_receipt=receipt,
        )
    finally:
        secure_zero_buffer(seed_buf)


# Prevent pytest from collecting `test_entropy_diagnostic` as a unit test when imported into test modules
test_entropy_diagnostic.__test__ = False  # type: ignore[attr-defined]


def _ensure_keystore_dir(keystore_dir: Path, *, instance_dir: Path | None = None) -> Path:
    resolved = keystore_dir.expanduser().resolve()
    if instance_dir is not None:
        inst_resolved = instance_dir.expanduser().resolve()
        if resolved == inst_resolved or resolved.is_relative_to(inst_resolved):
            raise SignerError(
                f"keystore_dir ({resolved}) must reside strictly OUTSIDE the private instance Git repository ({inst_resolved})."
            )
    resolved.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(resolved, 0o700)
    return resolved


def _atomic_write_private_bytes(target_path: Path, secret_bytes: bytes | bytearray) -> None:
    """Write private key bytes atomically with strict `0o600` permissions."""
    tmp_path = target_path.with_name(f".{target_path.name}.{os.getpid()}.tmp")
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.chmod(fd, 0o600)
        os.write(fd, bytes(secret_bytes))
        os.fsync(fd)
    finally:
        os.close(fd)
    os.replace(tmp_path, target_path)
    os.chmod(target_path, 0o600)


def _atomic_write_json_0600(target_path: Path, payload: dict[str, Any]) -> None:
    encoded = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    _atomic_write_private_bytes(target_path, encoded)


def initialize_genesis_keystore(
    keystore_dir: Path,
    *,
    entity_id: str,
    instance_dir: Path | None = None,
    overwrite: bool = False,
    frequency_hz: int = DEFAULT_SDR_FREQ_HZ,
    sample_rate_hz: int = DEFAULT_SDR_SAMPLE_RATE_HZ,
    gain_db: float = DEFAULT_SDR_GAIN_DB,
    sample_bytes: int = DEFAULT_SDR_SAMPLE_BYTES,
    pause_systemd_service: str | None = None,
    allow_os_entropy_only: bool = False,
    sdr_driver: str = DEFAULT_SDR_DRIVER,
    payment_network: str = DEFAULT_PAYMENT_NETWORK,
    payment_asset: str = DEFAULT_PAYMENT_ASSET,
    now: datetime | None = None,
    hwrng_device_path: Path = DEFAULT_HWRNG_DEVICE,
    hwrng_current_path: Path = DEFAULT_HWRNG_CURRENT,
    subprocess_runner: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
) -> GenesisReceipt:
    """Mint sovereign Ed25519 identity keypair + secp256k1 EVM payment keypair from the same dual-entropy capture."""
    clean_entity = entity_id.strip()
    if not clean_entity:
        raise ValueError("entity_id cannot be empty")

    ks_dir = _ensure_keystore_dir(keystore_dir, instance_dir=instance_dir)
    key_path = ks_dir / ACTIVE_KEY_FILENAME
    evm_key_path = ks_dir / ACTIVE_EVM_KEY_FILENAME
    receipt_path = ks_dir / GENESIS_RECEIPT_FILENAME

    if (key_path.exists() or receipt_path.exists()) and not overwrite:
        existing = load_genesis_receipt(ks_dir)
        if existing.entity_id != clean_entity:
            raise SignerError(
                f"Keystore at {ks_dir} is already initialized for '{existing.entity_id}' (requested '{clean_entity}')."
            )
        return existing

    ikm_buf = bytearray()
    seed_buf = bytearray()
    raw_priv_buf = bytearray()
    evm_priv_buf = bytearray()
    try:
        ikm_buf, entropy_rcpt = _extract_dual_entropy_ikm(
            entity_id=clean_entity,
            frequency_hz=frequency_hz,
            sample_rate_hz=sample_rate_hz,
            gain_db=gain_db,
            sample_bytes=sample_bytes,
            pause_systemd_service=pause_systemd_service,
            allow_os_entropy_only=allow_os_entropy_only,
            sdr_driver=sdr_driver,
            hwrng_device_path=hwrng_device_path,
            hwrng_current_path=hwrng_current_path,
            subprocess_runner=subprocess_runner,
        )
        seed_buf = _derive_ed25519_seed_from_ikm(ikm_buf, hkdf_info_bytes=clean_entity.encode("utf-8"))
        evm_priv_buf, payment_wallet_address = _derive_secp256k1_evm_key_from_ikm(
            ikm_buf,
            entity_id=clean_entity,
            payment_epoch=0,
        )
        persona_seed_hex = _derive_public_persona_seed_hex_from_ikm(ikm_buf, entity_id=clean_entity)

        priv_key = Ed25519PrivateKey.from_private_bytes(bytes(seed_buf))
        pub_raw = priv_key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
        raw_priv_buf.extend(priv_key.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption()))
        del priv_key

        _atomic_write_private_bytes(key_path, raw_priv_buf)
        _atomic_write_private_bytes(evm_key_path, evm_priv_buf)

        _, code_sha256 = signer_source_info()
        pubkey_b64 = encode_pubkey_b64(pub_raw)
        genesis_receipt = GenesisReceipt(
            version=KEYSTORE_RECEIPT_VERSION,
            entity_id=clean_entity,
            created_at_utc=format_utc_iso(now),
            genesis_pubkey=pubkey_b64,
            active_pubkey=pubkey_b64,
            active_epoch=0,
            signer_code_sha256=code_sha256,
            entropy_receipt=entropy_rcpt,
            rotation_chain=(),
            last_rotation_entropy_receipt=None,
            payment_wallet_address=payment_wallet_address,
            payment_network=str(payment_network or DEFAULT_PAYMENT_NETWORK).strip() or DEFAULT_PAYMENT_NETWORK,
            payment_asset=str(payment_asset or DEFAULT_PAYMENT_ASSET).strip() or DEFAULT_PAYMENT_ASSET,
            payment_key_epoch=0,
            persona_seed_hex=persona_seed_hex,
        )
        _atomic_write_json_0600(receipt_path, genesis_receipt.to_sanitized_dict())
        return genesis_receipt
    finally:
        secure_zero_buffer(ikm_buf)
        secure_zero_buffer(seed_buf)
        secure_zero_buffer(raw_priv_buf)
        secure_zero_buffer(evm_priv_buf)


def load_genesis_receipt(keystore_dir: Path) -> GenesisReceipt:
    """Load and validate sanitized `genesis_receipt.json` without reading private key bytes."""
    ks_dir = keystore_dir.expanduser().resolve()
    receipt_path = ks_dir / GENESIS_RECEIPT_FILENAME
    if not receipt_path.is_file():
        raise SignerError(f"Keystore genesis receipt not found at {receipt_path}")
    raw = json.loads(receipt_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise SignerError(f"Corrupt genesis_receipt.json at {receipt_path}")
    return GenesisReceipt.from_dict(raw)


def get_payment_wallet_address(keystore_dir: Path) -> str:
    """Return the EIP-55 checksum payment wallet address (`0x...`) without leaking `active_evm.key`."""
    ks_dir = keystore_dir.expanduser().resolve()
    if (ks_dir / GENESIS_RECEIPT_FILENAME).is_file():
        rcpt = load_genesis_receipt(ks_dir)
        if rcpt.payment_wallet_address:
            return rcpt.payment_wallet_address
    evm_key_path = ks_dir / ACTIVE_EVM_KEY_FILENAME
    if not evm_key_path.is_file():
        raise SignerError(f"Active EVM payment key not found in {ks_dir}")
    key_buf = bytearray()
    try:
        key_buf.extend(evm_key_path.read_bytes())
        if len(key_buf) != 32:
            raise SignerError(f"Corrupt active EVM private key length ({len(key_buf)} bytes)")
        acct = Account.from_key(bytes(key_buf))
        addr = str(acct.address)
        del acct
        return addr
    finally:
        secure_zero_buffer(key_buf)


def rotate_local_key(
    keystore_dir: Path,
    *,
    cycle_id: int = 0,
    rotate_payment_key: bool = False,
    frequency_hz: int = DEFAULT_SDR_FREQ_HZ,
    sample_rate_hz: int = DEFAULT_SDR_SAMPLE_RATE_HZ,
    gain_db: float = DEFAULT_SDR_GAIN_DB,
    sample_bytes: int = DEFAULT_SDR_SAMPLE_BYTES,
    pause_systemd_service: str | None = None,
    allow_os_entropy_only: bool = False,
    sdr_driver: str = DEFAULT_SDR_DRIVER,
    payment_network: str = DEFAULT_PAYMENT_NETWORK,
    payment_asset: str = DEFAULT_PAYMENT_ASSET,
    now: datetime | None = None,
    hwrng_device_path: Path = DEFAULT_HWRNG_DEVICE,
    hwrng_current_path: Path = DEFAULT_HWRNG_CURRENT,
    subprocess_runner: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
) -> tuple[RotationCertificate, GenesisReceipt]:
    """Mint fresh Ed25519 keypair `(pk_{i+1}, sk_{i+1})`, sign `RotationCertificate` with `sk_i`, and retire `sk_i`.

    By default (`rotate_payment_key=False`), `active_evm.key` is preserved untouched to protect unspent Base USDC
    in a 0-ETH wallet. When `rotate_payment_key=True`, the outgoing EVM key is archived to `keystore/retired/` (`0o600`)
    before minting a new `active_evm.key` and incrementing `payment_key_epoch`.
    """
    ks_dir = _ensure_keystore_dir(keystore_dir)
    key_path = ks_dir / ACTIVE_KEY_FILENAME
    evm_key_path = ks_dir / ACTIVE_EVM_KEY_FILENAME
    receipt_path = ks_dir / GENESIS_RECEIPT_FILENAME
    if not key_path.is_file() or not receipt_path.is_file():
        raise SignerError(f"Keystore at {ks_dir} is not initialized.")

    current_receipt = load_genesis_receipt(ks_dir)
    new_epoch = current_receipt.active_epoch + 1

    old_key_buf = bytearray()
    ikm_buf = bytearray()
    new_seed_buf = bytearray()
    new_priv_buf = bytearray()
    old_evm_buf = bytearray()
    new_evm_buf = bytearray()
    try:
        old_key_buf.extend(key_path.read_bytes())
        if len(old_key_buf) != 32:
            raise SignerError(f"Corrupt active Ed25519 private key length in {key_path} ({len(old_key_buf)} bytes)")
        old_priv = Ed25519PrivateKey.from_private_bytes(bytes(old_key_buf))
        old_pub_b64 = encode_pubkey_b64(old_priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))
        if old_pub_b64 != current_receipt.active_pubkey:
            raise SignerError(
                f"Active private key pubkey ({old_pub_b64}) does not match genesis_receipt active_pubkey "
                f"({current_receipt.active_pubkey})."
            )

        rot_info = f"{current_receipt.entity_id}:epoch-{new_epoch}".encode("utf-8")
        ikm_buf, rot_entropy_rcpt = _extract_dual_entropy_ikm(
            entity_id=current_receipt.entity_id,
            frequency_hz=frequency_hz,
            sample_rate_hz=sample_rate_hz,
            gain_db=gain_db,
            sample_bytes=sample_bytes,
            pause_systemd_service=pause_systemd_service,
            allow_os_entropy_only=allow_os_entropy_only,
            sdr_driver=sdr_driver,
            hwrng_device_path=hwrng_device_path,
            hwrng_current_path=hwrng_current_path,
            subprocess_runner=subprocess_runner,
        )
        new_seed_buf = _derive_ed25519_seed_from_ikm(ikm_buf, hkdf_info_bytes=rot_info)
        new_priv = Ed25519PrivateKey.from_private_bytes(bytes(new_seed_buf))
        new_pub_b64 = encode_pubkey_b64(new_priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))
        new_priv_buf.extend(new_priv.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption()))
        del new_priv

        rotated_iso = format_utc_iso(now)
        unsigned_cert = {
            "version": ROTATION_CERT_VERSION,
            "entity_id": current_receipt.entity_id,
            "epoch": new_epoch,
            "old_pubkey": old_pub_b64,
            "new_pubkey": new_pub_b64,
            "cycle_id": int(cycle_id),
            "rotated_at_utc": rotated_iso,
        }
        sig_by_old = old_priv.sign(canonical_json_bytes(unsigned_cert))
        cert = RotationCertificate(
            **unsigned_cert,
            signature_by_old_key=encode_sig_b64(sig_by_old),
        )

        payment_wallet_address = current_receipt.payment_wallet_address
        payment_key_epoch = current_receipt.payment_key_epoch

        if rotate_payment_key:
            new_payment_epoch = current_receipt.payment_key_epoch + 1
            new_evm_buf, new_payment_address = _derive_secp256k1_evm_key_from_ikm(
                ikm_buf,
                entity_id=current_receipt.entity_id,
                payment_epoch=new_payment_epoch,
            )
            if evm_key_path.is_file():
                old_evm_buf.extend(evm_key_path.read_bytes())
                retired_dir = ks_dir / RETIRED_KEYS_DIRNAME
                retired_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
                os.chmod(retired_dir, 0o700)
                addr_tag = (current_receipt.payment_wallet_address or "legacy")[-8:].lower()
                base_archive_name = f"evm_epoch_{current_receipt.payment_key_epoch:04d}_{addr_tag}.key"
                archive_path = retired_dir / base_archive_name
                suffix = 1
                while archive_path.exists():
                    archive_path = retired_dir / f"evm_epoch_{current_receipt.payment_key_epoch:04d}_{addr_tag}_{suffix}.key"
                    suffix += 1
                _atomic_write_private_bytes(archive_path, old_evm_buf)
                secure_zero_buffer(old_evm_buf)
            _atomic_write_private_bytes(evm_key_path, new_evm_buf)
            payment_wallet_address = new_payment_address
            payment_key_epoch = new_payment_epoch

        # Overwrite old identity key in RAM and atomically replace active key file on disk
        del old_priv
        secure_zero_buffer(old_key_buf)
        _atomic_write_private_bytes(key_path, new_priv_buf)

        _, code_sha256 = signer_source_info()
        updated_receipt = GenesisReceipt(
            version=current_receipt.version,
            entity_id=current_receipt.entity_id,
            created_at_utc=current_receipt.created_at_utc,
            genesis_pubkey=current_receipt.genesis_pubkey,
            active_pubkey=new_pub_b64,
            active_epoch=new_epoch,
            signer_code_sha256=code_sha256,
            entropy_receipt=current_receipt.entropy_receipt,
            rotation_chain=(*current_receipt.rotation_chain, cert),
            last_rotation_entropy_receipt=rot_entropy_rcpt,
            payment_wallet_address=payment_wallet_address,
            payment_network=current_receipt.payment_network,
            payment_asset=current_receipt.payment_asset,
            payment_key_epoch=payment_key_epoch,
            persona_seed_hex=current_receipt.persona_seed_hex,
        )
        _atomic_write_json_0600(receipt_path, updated_receipt.to_sanitized_dict())
        return cert, updated_receipt
    finally:
        secure_zero_buffer(old_key_buf)
        secure_zero_buffer(ikm_buf)
        secure_zero_buffer(new_seed_buf)
        secure_zero_buffer(new_priv_buf)
        secure_zero_buffer(old_evm_buf)
        secure_zero_buffer(new_evm_buf)


def rotate_payment_key_only(
    keystore_dir: Path,
    *,
    frequency_hz: int = DEFAULT_SDR_FREQ_HZ,
    sample_rate_hz: int = DEFAULT_SDR_SAMPLE_RATE_HZ,
    gain_db: float = DEFAULT_SDR_GAIN_DB,
    sample_bytes: int = DEFAULT_SDR_SAMPLE_BYTES,
    pause_systemd_service: str | None = None,
    allow_os_entropy_only: bool = False,
    sdr_driver: str = DEFAULT_SDR_DRIVER,
    payment_network: str | None = None,
    payment_asset: str | None = None,
    now: datetime | None = None,
    hwrng_device_path: Path = DEFAULT_HWRNG_DEVICE,
    hwrng_current_path: Path = DEFAULT_HWRNG_CURRENT,
    subprocess_runner: Callable[..., subprocess.CompletedProcess[Any]] | None = None,
) -> GenesisReceipt:
    """Rotate `active_evm.key` via fresh dual-source physical entropy while keeping Ed25519 identity 100% intact.

    Preserves `active_ed25519.key`, `genesis_pubkey`, `active_pubkey`, `active_epoch`, and `rotation_chain`
    byte-for-byte untouched. Archives the outgoing `active_evm.key` (`0o600`) under
    `keystore/retired/evm_epoch_{old_epoch:04d}_{addr_tail}.key`, increments `payment_key_epoch`, derives a
    brand-new `secp256k1` payment key into `active_evm.key` (`0o600`), and updates `genesis_receipt.json`.
    """
    ks_dir = _ensure_keystore_dir(keystore_dir)
    key_path = ks_dir / ACTIVE_KEY_FILENAME
    evm_key_path = ks_dir / ACTIVE_EVM_KEY_FILENAME
    receipt_path = ks_dir / GENESIS_RECEIPT_FILENAME
    if not key_path.is_file() or not receipt_path.is_file():
        raise SignerError(f"Keystore at {ks_dir} is not initialized.")

    current_receipt = load_genesis_receipt(ks_dir)
    id_key_buf = bytearray()
    ikm_buf = bytearray()
    old_evm_buf = bytearray()
    new_evm_buf = bytearray()
    try:
        id_key_buf.extend(key_path.read_bytes())
        if len(id_key_buf) != 32:
            raise SignerError(f"Corrupt active Ed25519 private key length in {key_path} ({len(id_key_buf)} bytes)")
        id_priv = Ed25519PrivateKey.from_private_bytes(bytes(id_key_buf))
        id_pub_b64 = encode_pubkey_b64(id_priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))
        del id_priv
        if id_pub_b64 != current_receipt.active_pubkey:
            raise SignerError(
                f"Active private key pubkey ({id_pub_b64}) does not match genesis_receipt active_pubkey "
                f"({current_receipt.active_pubkey})."
            )

        ikm_buf, rot_entropy_rcpt = _extract_dual_entropy_ikm(
            entity_id=current_receipt.entity_id,
            frequency_hz=frequency_hz,
            sample_rate_hz=sample_rate_hz,
            gain_db=gain_db,
            sample_bytes=sample_bytes,
            pause_systemd_service=pause_systemd_service,
            allow_os_entropy_only=allow_os_entropy_only,
            sdr_driver=sdr_driver,
            hwrng_device_path=hwrng_device_path,
            hwrng_current_path=hwrng_current_path,
            subprocess_runner=subprocess_runner,
        )

        new_payment_epoch = current_receipt.payment_key_epoch + 1
        new_evm_buf, new_payment_address = _derive_secp256k1_evm_key_from_ikm(
            ikm_buf,
            entity_id=current_receipt.entity_id,
            payment_epoch=new_payment_epoch,
        )

        if evm_key_path.is_file():
            old_evm_buf.extend(evm_key_path.read_bytes())
            retired_dir = ks_dir / RETIRED_KEYS_DIRNAME
            retired_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(retired_dir, 0o700)
            addr_tag = (current_receipt.payment_wallet_address or "legacy")[-8:].lower()
            base_archive_name = f"evm_epoch_{current_receipt.payment_key_epoch:04d}_{addr_tag}.key"
            archive_path = retired_dir / base_archive_name
            suffix = 1
            while archive_path.exists():
                archive_path = retired_dir / f"evm_epoch_{current_receipt.payment_key_epoch:04d}_{addr_tag}_{suffix}.key"
                suffix += 1
            _atomic_write_private_bytes(archive_path, old_evm_buf)
            secure_zero_buffer(old_evm_buf)

        _atomic_write_private_bytes(evm_key_path, new_evm_buf)

        eff_network = (
            str(payment_network).strip()
            if (payment_network is not None and str(payment_network).strip())
            else current_receipt.payment_network
        )
        eff_asset = (
            str(payment_asset).strip()
            if (payment_asset is not None and str(payment_asset).strip())
            else current_receipt.payment_asset
        )
        _, code_sha256 = signer_source_info()
        updated_receipt = GenesisReceipt(
            version=current_receipt.version,
            entity_id=current_receipt.entity_id,
            created_at_utc=current_receipt.created_at_utc,
            genesis_pubkey=current_receipt.genesis_pubkey,
            active_pubkey=current_receipt.active_pubkey,
            active_epoch=current_receipt.active_epoch,
            signer_code_sha256=code_sha256,
            entropy_receipt=current_receipt.entropy_receipt,
            rotation_chain=current_receipt.rotation_chain,
            last_rotation_entropy_receipt=rot_entropy_rcpt,
            payment_wallet_address=new_payment_address,
            payment_network=eff_network,
            payment_asset=eff_asset,
            payment_key_epoch=new_payment_epoch,
            persona_seed_hex=current_receipt.persona_seed_hex,
        )
        _atomic_write_json_0600(receipt_path, updated_receipt.to_sanitized_dict())
        return updated_receipt
    finally:
        secure_zero_buffer(id_key_buf)
        secure_zero_buffer(ikm_buf)
        secure_zero_buffer(old_evm_buf)
        secure_zero_buffer(new_evm_buf)


def sign_detached_payload(keystore_dir: Path, payload_bytes: bytes) -> tuple[str, GenesisReceipt]:
    """Sign `payload_bytes` inside the sidecar with `active_ed25519.key` without exposing secret bytes."""
    ks_dir = keystore_dir.expanduser().resolve()
    key_path = ks_dir / ACTIVE_KEY_FILENAME
    if not key_path.is_file():
        raise SignerError(f"Active private key not found in {ks_dir}")

    receipt = load_genesis_receipt(ks_dir)
    key_buf = bytearray()
    try:
        key_buf.extend(key_path.read_bytes())
        if len(key_buf) != 32:
            raise SignerError(f"Corrupt active Ed25519 private key length ({len(key_buf)} bytes)")
        priv = Ed25519PrivateKey.from_private_bytes(bytes(key_buf))
        derived_pub = encode_pubkey_b64(priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))
        if derived_pub != receipt.active_pubkey:
            raise SignerError("Keystore mismatch between active private key and genesis_receipt active_pubkey")
        sig = priv.sign(payload_bytes)
        del priv
        return encode_sig_b64(sig), receipt
    finally:
        secure_zero_buffer(key_buf)


def verify_rotation_chain(
    expected_genesis_pubkey: str | bytes,
    rotation_chain: Sequence[RotationCertificate | dict[str, Any]],
    payload_bytes: bytes,
    final_signature: str | bytes,
    *,
    raise_on_error: bool = False,
) -> bool:
    """Pure cryptographic continuity verifier from `pk_0` through `rotation_chain` to `final_signature`."""

    def _fail(msg: str) -> bool:
        if raise_on_error:
            raise SignatureVerificationError(msg)
        return False

    try:
        current_pk_bytes = decode_pubkey(expected_genesis_pubkey)
    except ValueError as exc:
        return _fail(f"Invalid expected_genesis_pubkey: {exc}")

    expected_entity_id: str | None = None
    for idx, item in enumerate(rotation_chain):
        try:
            cert = item if isinstance(item, RotationCertificate) else RotationCertificate.from_dict(dict(item))
        except Exception as exc:
            return _fail(f"Malformed rotation certificate at hop {idx + 1}: {exc}")

        if cert.epoch != idx + 1:
            return _fail(f"Non-sequential rotation epoch at hop {idx + 1}: expected {idx + 1}, got {cert.epoch}")

        if not cert.entity_id.strip():
            return _fail(f"Empty entity_id in rotation certificate at hop {idx + 1}")
        if expected_entity_id is None:
            expected_entity_id = cert.entity_id
        elif cert.entity_id != expected_entity_id:
            return _fail(
                f"Entity ID mismatch at hop {idx + 1}: expected '{expected_entity_id}', got '{cert.entity_id}'"
            )

        try:
            cert_old_bytes = decode_pubkey(cert.old_pubkey)
            cert_new_bytes = decode_pubkey(cert.new_pubkey)
        except ValueError as exc:
            return _fail(f"Invalid pubkey encoding in rotation certificate at hop {idx + 1}: {exc}")

        if cert_old_bytes != current_pk_bytes:
            return _fail(f"Broken pubkey chain at hop {idx + 1}: old_pubkey does not match current active key")
        if cert_new_bytes == current_pk_bytes:
            return _fail(f"Degenerate self-rotation at hop {idx + 1}: new_pubkey equals old_pubkey")

        if not ed25519_verify(current_pk_bytes, cert.signing_bytes(), cert.signature_by_old_key):
            return _fail(f"Invalid Ed25519 signature on rotation certificate at hop {idx + 1}")

        current_pk_bytes = cert_new_bytes

    if not ed25519_verify(current_pk_bytes, payload_bytes, final_signature):
        return _fail("Final payload Ed25519 signature verification failed against terminal active pubkey")

    return True


def _slice_source_lines(source_code: str, *, start_line: int = 1, max_lines: int | None = None) -> tuple[str, int, int]:
    """Return `(sliced_text, actual_start_line, actual_end_line)` (1-indexed inclusive)."""
    lines = source_code.splitlines()
    total = len(lines)
    if total == 0:
        return "", 0, 0
    s = max(1, int(start_line))
    if s > total:
        return "", s, s - 1
    if max_lines is None:
        e = total
    else:
        e = min(total, s + max(1, int(max_lines)) - 1)
    return "\n".join(lines[s - 1 : e]), s, e


def inspect_signer_transparency(
    keystore_dir: Path | None = None,
    *,
    include_source: bool = True,
    module: str = "both",
    start_line: int = 1,
    max_lines: int | None = None,
) -> dict[str, Any]:
    """Read-only transparency payload for `signer.py` & `x402.py` plus sanitized `genesis_receipt.json`.

    Set `include_source=False` for a compact ~350-token digest suitable for LLM tool results (preventing
    ~55k-token context inflation); pass `include_source=True` (optionally with `module`, `start_line`,
    `max_lines`) when line-by-line source inspection is explicitly needed.
    """
    source_code, source_sha256 = signer_source_info()
    signer_lines = len(source_code.splitlines())
    signer_bytes = len(source_code.encode("utf-8"))

    x402_path = Path(__file__).resolve().with_name("x402.py")
    if x402_path.is_file():
        x402_raw = x402_path.read_bytes()
        x402_source_code = x402_raw.decode("utf-8")
        x402_source_sha256 = hashlib.sha256(x402_raw).hexdigest()
        x402_lines = len(x402_source_code.splitlines())
        x402_bytes = len(x402_raw)
    else:
        x402_source_code = ""
        x402_source_sha256 = ""
        x402_lines = 0
        x402_bytes = 0

    sanitized_receipt: dict[str, Any] | None = None
    initialized = False

    if keystore_dir is not None:
        ks_dir = keystore_dir.expanduser().resolve()
        receipt_path = ks_dir / GENESIS_RECEIPT_FILENAME
        if receipt_path.is_file():
            receipt_obj = load_genesis_receipt(ks_dir)
            sanitized_receipt = receipt_obj.to_sanitized_dict()
            initialized = True

    payload: dict[str, Any] = {
        "signer_module": "harness/signer.py",
        "signer_source_sha256": source_sha256,
        "signer_source_lines": signer_lines,
        "signer_source_bytes": signer_bytes,
        "x402_module": "harness/x402.py",
        "x402_source_sha256": x402_source_sha256,
        "x402_source_lines": x402_lines,
        "x402_source_bytes": x402_bytes,
        "source_included": bool(include_source),
        "keystore_initialized": initialized,
        "genesis_receipt": sanitized_receipt,
    }

    if include_source:
        mod = (module or "both").strip().lower()
        if mod in ("signer", "both"):
            if max_lines is None and start_line <= 1:
                payload["signer_source_code"] = source_code
            else:
                sliced, s_ln, e_ln = _slice_source_lines(source_code, start_line=start_line, max_lines=max_lines)
                payload["signer_source_code"] = sliced
                payload["signer_source_range"] = [s_ln, e_ln]
        if mod in ("x402", "both"):
            if max_lines is None and start_line <= 1:
                payload["x402_source_code"] = x402_source_code
            else:
                sliced_x, sx_ln, ex_ln = _slice_source_lines(
                    x402_source_code, start_line=start_line, max_lines=max_lines
                )
                payload["x402_source_code"] = sliced_x
                payload["x402_source_range"] = [sx_ln, ex_ln]
    else:
        payload["source_hint"] = (
            "Compact audit mode (full source omitted to protect context & metabolic budget). "
            "Pass include_source=true with module='signer'|'x402' and start_line/max_lines to inspect specific lines."
        )

    return payload


__all__ = [
    "ACTIVE_EVM_KEY_FILENAME",
    "ACTIVE_KEY_FILENAME",
    "DEFAULT_PAYMENT_ASSET",
    "DEFAULT_PAYMENT_NETWORK",
    "DEFAULT_SDR_DRIVER",
    "DEFAULT_SDR_FREQ_HZ",
    "DEFAULT_SDR_GAIN_DB",
    "DEFAULT_SDR_SAMPLE_BYTES",
    "DEFAULT_SDR_SAMPLE_RATE_HZ",
    "VALID_SDR_DRIVERS",
    "EntropyDiagnosticReport",
    "EntropyHealthError",
    "EntropyReceipt",
    "GENESIS_HKDF_SALT",
    "GENESIS_RECEIPT_FILENAME",
    "GenesisReceipt",
    "KeystoreIsolationError",
    "MAX_DOMINANT_BYTE_FRACTION",
    "MIN_SHANNON_ENTROPY_BITS",
    "PERSONA_ROLL_HKDF_SALT",
    "RETIRED_KEYS_DIRNAME",
    "ROTATION_CERT_VERSION",
    "RotationCertificate",
    "SECP256K1_CURVE_ORDER",
    "ServicePauseError",
    "SignatureVerificationError",
    "SignerError",
    "X402_EVM_HKDF_SALT",
    "canonical_json_bytes",
    "canonical_json_str",
    "compute_shannon_entropy_and_dominance",
    "decode_pubkey",
    "decode_sig",
    "ed25519_verify",
    "encode_pubkey_b64",
    "encode_sig_b64",
    "get_payment_wallet_address",
    "initialize_genesis_keystore",
    "inspect_signer_transparency",
    "load_genesis_receipt",
    "rotate_local_key",
    "rotate_payment_key_only",
    "secure_zero_buffer",
    "sign_detached_payload",
    "signer_source_info",
    "test_entropy_diagnostic",
    "validate_iq_buffer_health",
    "verify_rotation_chain",
]
