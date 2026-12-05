"""Passwords are salted, bounded, verified and never treated as reversible ciphertext."""

import pytest

from ticketing.domain.common import DomainError
from ticketing.infrastructure.passwords import hash_password, verify_password


def test_password_salt_round_trip_and_wrong_password() -> None:
    """Equal secrets have different stored hashes; Unicode and symbols survive."""
    password = "仅用于测试@not-a-real-password"
    first, second = hash_password(password), hash_password(password)
    assert first != second and password not in first
    assert verify_password(password, first) and verify_password(password, second)
    assert not verify_password("wrong", first)


@pytest.mark.parametrize(
    "encoded", ["plaintext", "scrypt$999999999$8$3$AA==$AA==", "scrypt$32768$8$3$invalid!$invalid!"]
)
def test_bad_hashes_do_not_control_work_factor(encoded: str) -> None:
    """An invalid or resource-exhausting database hash is rejected safely."""
    assert not verify_password("test-only", encoded)


@pytest.mark.parametrize("password", ["", "x" * 1025])
def test_password_input_storage_boundary(password: str) -> None:
    """No arbitrary password complexity rule is invented, but empty/huge inputs fail."""
    with pytest.raises(DomainError):
        hash_password(password)
