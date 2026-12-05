"""Salted password hashing; no default passwords or plaintext persistence."""

import base64
from hashlib import scrypt
from hmac import compare_digest
import secrets

from ticketing.domain.common import DomainError

_PARAMETERS = (32768, 8, 3)


def hash_password(password: str) -> str:
    """Use the OWASP scrypt N=2^15, r=8, p=3 option with a random 128-bit salt."""
    if not password or len(password.encode("utf-8")) > 1024:
        raise DomainError("密码不可为空，且UTF-8编码后不可超过1024字节。")
    salt = secrets.token_bytes(16)
    digest = scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_PARAMETERS[0],
        r=_PARAMETERS[1],
        p=_PARAMETERS[2],
        dklen=32,
        maxmem=128 * 1024 * 1024,
    )
    return (
        "scrypt$32768$8$3$"
        + base64.b64encode(salt).decode("ascii")
        + "$"
        + base64.b64encode(digest).decode("ascii")
    )


def verify_password(password: str, encoded: str) -> bool:
    """Reject unsupported hash parameters instead of accepting arbitrary work factors."""
    try:
        algorithm, cost, block, parallel, salt_text, expected_text = encoded.split("$")
        if algorithm != "scrypt" or (int(cost), int(block), int(parallel)) != _PARAMETERS:
            return False
        if not password or len(password.encode("utf-8")) > 1024:
            return False
        salt = base64.b64decode(salt_text, validate=True)
        expected = base64.b64decode(expected_text, validate=True)
        if len(salt) != 16 or len(expected) != 32:
            return False
        actual = scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=_PARAMETERS[0],
            r=_PARAMETERS[1],
            p=_PARAMETERS[2],
            dklen=32,
            maxmem=128 * 1024 * 1024,
        )
        return compare_digest(actual, expected)
    except (ValueError, TypeError):
        return False
