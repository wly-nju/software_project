"""Private local keys, authenticated encryption and domain-separated HMAC identifiers."""

import base64
from dataclasses import dataclass, field
from hashlib import sha256
import hmac
from pathlib import Path
import secrets
import tomllib

from cryptography.fernet import Fernet, InvalidToken
from sqlalchemy import func, select

from ticketing.application.context import ApplicationError, Database
from ticketing.infrastructure.schema import SCHEMA_REVISIONS, SCHEMA_VERSION
from ticketing.infrastructure.tables import CREDENTIALS, IDENTITIES, SECURITY_BINDINGS


@dataclass(frozen=True)
class PrivacyKeys:
    """Each purpose has a separate random key; repr never displays their contents."""

    encryption_key: bytes = field(repr=False)
    identity_hmac_key: bytes = field(repr=False)
    credential_hmac_key: bytes = field(repr=False)

    @classmethod
    def generate(cls) -> "PrivacyKeys":
        """Generate once for a database; automatic rotation is intentionally not supported."""
        return cls(Fernet.generate_key(), secrets.token_bytes(32), secrets.token_bytes(32))

    def fingerprints(self) -> dict[str, str]:
        """Public fingerprints bind the database to keys held outside it."""
        return {
            name: sha256(name.encode() + b":" + getattr(self, name)).hexdigest()
            for name in ("encryption_key", "identity_hmac_key", "credential_hmac_key")
        }


def load_keys(path: Path) -> PrivacyKeys:
    """Read only the explicit file, never unrelated credentials or environment variables."""
    try:
        with path.open("rb") as stream:
            section = tomllib.load(stream)["security"]
        encryption = section["encryption_key"].encode("ascii")
        Fernet(encryption)
        identity = base64.b64decode(section["identity_hmac_key"], validate=True)
        credential = base64.b64decode(section["credential_hmac_key"], validate=True)
        if len(identity) != 32 or len(credential) != 32:
            raise ValueError("invalid key size")
        return PrivacyKeys(encryption, identity, credential)
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ApplicationError("本地密钥文件缺失或格式错误，请检查security.local.toml。") from exc


def initialize_keys(database: Database, path: Path) -> PrivacyKeys:
    """Create a private file once, and atomically bind only fingerprints to the database."""
    with database.transaction() as connection:
        marker = connection.execute(
            select(SCHEMA_REVISIONS.c.revision)
            .where(SCHEMA_REVISIONS.c.revision == SCHEMA_VERSION)
            .with_for_update()
        ).first()
        if marker is None:
            raise ApplicationError("请先完成schema-init或schema-upgrade。")
        rows = connection.execute(select(SECURITY_BINDINGS)).all()
        if not rows:
            data_exists = any(
                connection.execute(select(func.count()).select_from(table)).scalar_one()
                for table in (IDENTITIES, CREDENTIALS)
            )
            if data_exists:
                raise ApplicationError("库内已有身份或凭证数据，不能用未绑定密钥建立新指纹。")
        if not path.exists():
            if rows:
                raise ApplicationError("数据库已绑定密钥，请恢复原密钥文件；禁止重新生成覆盖。")
            keys = PrivacyKeys.generate()
            text = (
                "[security]\n"
                f'encryption_key = "{keys.encryption_key.decode("ascii")}"\n'
                f'identity_hmac_key = "{base64.b64encode(keys.identity_hmac_key).decode()}"\n'
                'credential_hmac_key = "'
                f'{base64.b64encode(keys.credential_hmac_key).decode()}"\n'
            )
            try:
                with path.open("x", encoding="utf-8", newline="\n") as stream:
                    stream.write(text)
            except FileExistsError:
                pass  # Another initializer won; validate its file instead of replacing it.
            except OSError as exc:
                raise ApplicationError("无法保存本地密钥文件，请检查项目目录写入权限。") from exc
        keys = load_keys(path)
        expected = keys.fingerprints()
        actual = {row.name: row.fingerprint for row in rows}
        if actual and actual != expected:
            raise ApplicationError("本地密钥与数据库绑定不匹配，禁止更换身份键或重建检票凭证。")
        if not actual:
            # A failed first binding may leave the private file; retry reuses that exact file.
            connection.execute(
                SECURITY_BINDINGS.insert(),
                [{"name": name, "fingerprint": value} for name, value in expected.items()],
            )
        return keys


class Privacy:
    """An immutable key set can be shared by UI workers and background services."""

    def __init__(self, keys: PrivacyKeys) -> None:
        """Init."""
        self.keys = keys
        self._cipher = Fernet(keys.encryption_key)

    def identity_key(self, normalized_document: str) -> str:
        """The same normalized identity matches globally, across accounts and ticket types."""
        return hmac.new(
            self.keys.identity_hmac_key, b"identity-v1:" + normalized_document.encode(), "sha256"
        ).hexdigest()

    def encrypt(self, text: str) -> bytes:
        """Persist authenticated ciphertext, not a reversible ad-hoc encoding."""
        return self._cipher.encrypt(text.encode("utf-8"))

    def decrypt(self, value: bytes) -> str:
        """Wrong keys or altered data fail closed with no plaintext in the message."""
        try:
            return self._cipher.decrypt(value).decode("utf-8")
        except (InvalidToken, ValueError, UnicodeError) as exc:
            raise ApplicationError("身份资料解密校验失败，请检查原密钥和数据。") from exc

    def credential(self, ticket_id: str, credential_id: str) -> str:
        """Regenerate only the current credential for an authorized holder, without storing it."""
        payload = f"credential-v1:{ticket_id}:{credential_id}".encode()
        signature = hmac.new(self.keys.credential_hmac_key, payload, "sha256").digest()
        return credential_id + "." + base64.urlsafe_b64encode(signature).decode().rstrip("=")


def credential_digest(token: str) -> str:
    """Only this digest goes into the credential table."""
    return sha256(token.encode("utf-8")).hexdigest()
