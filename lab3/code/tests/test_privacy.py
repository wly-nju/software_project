"""Encryption, stable identity normalization and refusal to replace database-bound keys."""

import base64
from dataclasses import replace

import pytest
from sqlalchemy import create_engine

from ticketing.application.context import ApplicationError, Database
from ticketing.application.identities import normalize_document
from ticketing.infrastructure.privacy import Privacy, PrivacyKeys, initialize_keys, load_keys
from ticketing.infrastructure.schema import SCHEMA_REVISIONS, SCHEMA_VERSION
from ticketing.infrastructure.tables import METADATA


def test_identity_keys_are_stable_and_ciphertext_is_not_plaintext() -> None:
    """Same identity normalizes globally, while randomized encryption stays non-comparable."""
    privacy = Privacy(PrivacyKeys.generate())
    identity = normalize_document("  demo-ABCD1234 ")
    assert privacy.identity_key(identity) == privacy.identity_key(
        normalize_document("DEMO-abcd1234")
    )
    assert normalize_document("１２３４５６７８９０１２３４５") == "123456789012345"
    first, second = privacy.encrypt(identity), privacy.encrypt(identity)
    assert first != second and identity.encode() not in first
    assert privacy.decrypt(first) == identity
    with pytest.raises(ApplicationError):
        Privacy(PrivacyKeys.generate()).decrypt(first)
    assert privacy.credential("ticket-one", "credential-one") != privacy.credential(
        "ticket-one", "credential-two"
    )


def test_bound_keys_are_reused_and_never_silently_rotated(tmp_path) -> None:
    """An isolated store checks missing/wrong local key recovery without touching real keys."""
    engine = create_engine("sqlite://")
    path = tmp_path / "security.local.toml"
    try:
        METADATA.create_all(engine)
        with engine.begin() as connection:
            connection.execute(
                SCHEMA_REVISIONS.insert().values(revision=SCHEMA_VERSION, signature="unit-only")
            )
        original = initialize_keys(Database(engine), path)
        assert initialize_keys(Database(engine), path) == original
        assert load_keys(path) == original and "encryption_key" not in repr(original)
        altered = replace(original, credential_hmac_key=b"x" * 32)
        assert altered.fingerprints() != original.fingerprints()
        saved = path.read_bytes()
        path.write_text(
            "[security]\n"
            + f'encryption_key="{altered.encryption_key.decode()}"\n'
            + f'identity_hmac_key="{base64.b64encode(altered.identity_hmac_key).decode()}"\n'
            + f'credential_hmac_key="{base64.b64encode(altered.credential_hmac_key).decode()}"\n',
            encoding="utf-8",
        )
        with pytest.raises(ApplicationError, match="不匹配"):
            initialize_keys(Database(engine), path)
        path.write_bytes(saved)
        path.write_text('[security]\nencryption_key="broken"\n', encoding="utf-8")
        with pytest.raises(ApplicationError):
            initialize_keys(Database(engine), path)
        path.write_bytes(saved)
        path.unlink()
        with pytest.raises(ApplicationError, match="恢复原密钥"):
            initialize_keys(Database(engine), path)
        assert not path.exists()
    finally:
        engine.dispose()
