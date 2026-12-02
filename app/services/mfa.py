import base64
import binascii
import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.config import get_settings

TOTP_PERIOD_SECONDS = 30
TOTP_DIGITS = 6
TOTP_WINDOW_STEPS = 1
MFA_RECOVERY_CODE_COUNT = 10
MFA_CHALLENGE_TTL = timedelta(minutes=5)
MFA_CHALLENGE_SESSION_KEY = "mfa_challenge"


class MfaConfigurationError(RuntimeError):
    pass


def _encryption_key() -> bytes:
    configured_key = get_settings().mfa_encryption_key.strip()
    if not configured_key:
        raise MfaConfigurationError("MFA_ENCRYPTION_KEY_MISSING")
    key_material = configured_key.encode("utf-8")
    if not 32 <= len(key_material) <= 1024:
        raise MfaConfigurationError("MFA_ENCRYPTION_KEY_INVALID")
    return hashlib.sha256(key_material).digest()


def validate_mfa_encryption_key() -> None:
    _encryption_key()


def _totp_key(secret: str) -> bytes:
    padded_secret = secret.upper() + "=" * (-len(secret) % 8)
    try:
        key = base64.b32decode(padded_secret, casefold=True)
    except (binascii.Error, ValueError) as error:
        raise MfaConfigurationError("MFA_SECRET_INVALID") from error
    if not key:
        raise MfaConfigurationError("MFA_SECRET_INVALID")
    return key


def encrypt_totp_secret(secret: str, user_id: int) -> str:
    _totp_key(secret)
    nonce = secrets.token_bytes(12)
    aad = f"akashic-mfa-v1:{user_id}".encode("ascii")
    ciphertext = AESGCM(_encryption_key()).encrypt(
        nonce,
        secret.encode("ascii"),
        aad,
    )
    return base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii")


def decrypt_totp_secret(ciphertext: str, user_id: int) -> str:
    try:
        payload = base64.b64decode(
            ciphertext.encode("ascii"),
            altchars=b"-_",
            validate=True,
        )
        if len(payload) < 12 + 16:
            raise ValueError("Invalid encrypted TOTP secret.")
        aad = f"akashic-mfa-v1:{user_id}".encode("ascii")
        secret = AESGCM(_encryption_key()).decrypt(
            payload[:12],
            payload[12:],
            aad,
        )
        decoded_secret = secret.decode("ascii")
        _totp_key(decoded_secret)
        return decoded_secret
    except (InvalidTag, UnicodeDecodeError, binascii.Error, ValueError) as error:
        raise MfaConfigurationError(
            "MFA_ENCRYPTION_KEY_INVALID_OR_SECRET_CORRUPT"
        ) from error


def generate_totp_secret() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode("ascii").rstrip("=")


def totp_code(secret: str, time_step: int) -> str:
    key = _totp_key(secret)
    message = time_step.to_bytes(8, byteorder="big", signed=False)
    digest = hmac.new(key, message, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    binary_code = (
        int.from_bytes(digest[offset : offset + 4], byteorder="big") & 0x7FFFFFFF
    )
    return str(binary_code % (10**TOTP_DIGITS)).zfill(TOTP_DIGITS)


def matching_totp_step(
    secret: str,
    code: str,
    *,
    last_accepted_step: int | None,
    now: datetime | None = None,
) -> int | None:
    if len(code) != TOTP_DIGITS or not code.isascii() or not code.isdigit():
        return None
    current_time = now or datetime.now(timezone.utc)
    current_step = int(current_time.timestamp()) // TOTP_PERIOD_SECONDS
    lowest_step = max(0, current_step - TOTP_WINDOW_STEPS)
    highest_step = current_step + TOTP_WINDOW_STEPS
    for candidate_step in range(highest_step, lowest_step - 1, -1):
        if last_accepted_step is not None and candidate_step <= last_accepted_step:
            continue
        if hmac.compare_digest(totp_code(secret, candidate_step), code):
            return candidate_step
    return None


def build_totp_uri(secret: str, email: str, issuer: str) -> str:
    label = quote(f"{issuer}:{email}", safe="")
    return (
        f"otpauth://totp/{label}?secret={quote(secret)}"
        f"&issuer={quote(issuer)}&algorithm=SHA1&digits={TOTP_DIGITS}"
        f"&period={TOTP_PERIOD_SECONDS}"
    )


def generate_recovery_codes() -> tuple[str, ...]:
    codes: list[str] = []
    for _ in range(MFA_RECOVERY_CODE_COUNT):
        raw_code = secrets.token_hex(16).upper()
        codes.append(
            "-".join(raw_code[index : index + 8] for index in range(0, 32, 8))
        )
    return tuple(codes)


def recovery_code_hash(code: str) -> str:
    normalized_code = code.replace("-", "").replace(" ", "").upper()
    if len(normalized_code) != 32 or any(
        character not in "0123456789ABCDEF" for character in normalized_code
    ):
        return ""
    return hashlib.sha256(normalized_code.encode("ascii")).hexdigest()


def challenge_binding_hash(client_host: str, user_agent: str) -> str:
    settings = get_settings()
    key = (settings.session_secret_key or "development-mfa-session-key").encode()
    binding = f"{client_host[:128]}\0{user_agent[:512]}".encode("utf-8")
    return hmac.new(key, binding, hashlib.sha256).hexdigest()


def new_challenge_token() -> tuple[str, str]:
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode("ascii")).hexdigest()
    return token, token_hash


def mfa_attempt_bucket_hashes(user_id: int, binding_hash: str) -> tuple[str, str]:
    settings = get_settings()
    key = (settings.session_secret_key or "development-mfa-session-key").encode()
    account_hash = hmac.new(
        key,
        f"mfa-user:{user_id}".encode("ascii"),
        hashlib.sha256,
    ).hexdigest()
    source_hash = hmac.new(
        key,
        f"mfa-source:{binding_hash}".encode("ascii"),
        hashlib.sha256,
    ).hexdigest()
    return account_hash, source_hash
