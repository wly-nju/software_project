"""Wire-independent QR, currency, schema history and export safety verification."""

from decimal import Decimal
from io import BytesIO
from uuid import uuid4

from PIL import Image
import pytest

from ticketing.application.context import ApplicationError
from ticketing.application.context import SessionRegistry
from ticketing.application.reports import csv_bytes
from ticketing.application.workflow import cents
from ticketing.infrastructure.qrcodes import decode_image, encode_png
from ticketing.infrastructure.schema import (
    REVISION_1_SIGNATURE,
    REVISION_2_SIGNATURE,
    REVISION_3_SIGNATURE,
    schema_signature,
)


def test_actual_qr_png_decodes_to_the_original_credential():
    """Verify actual qr png decodes to the original credential."""
    raw = str(uuid4()) + ".synthetic-credential-not-a-real-ticket"
    content = encode_png(raw)
    assert content.startswith(b"\x89PNG") and decode_image(content) == raw
    with pytest.raises(ApplicationError):
        decode_image(b"not-a-picture")


def test_multiple_qr_codes_are_not_silently_assigned_to_a_ticket():
    """Verify multiple qr codes are not silently assigned to a ticket."""
    images = [Image.open(BytesIO(encode_png(str(uuid4())))).convert("RGB") for _ in range(2)]
    combined = Image.new(
        "RGB", (images[0].width + images[1].width, max(image.height for image in images)), "white"
    )
    combined.paste(images[0], (0, 0))
    combined.paste(images[1], (images[0].width, 0))
    output = BytesIO()
    combined.save(output, format="PNG")
    with pytest.raises(ApplicationError):
        decode_image(output.getvalue())


def test_cny_rounding_is_decimal_half_up():
    """Verify cny rounding is decimal half up."""
    assert cents(Decimal("1.005")) == Decimal("1.01")
    assert cents(Decimal("10.05") * Decimal(".10")) == Decimal("1.01")
    assert cents(Decimal("10.05")) - cents(Decimal("10.05") * Decimal(".10")) == Decimal("9.04")


def test_scheduler_session_snapshots_hide_tokens_and_respect_logout():
    """Background ownership lookup must neither leak token repr nor retain a logged-out session."""
    registry = SessionRegistry()
    token = registry.issue(str(uuid4()))
    assert token not in repr(registry.active())
    registry.revoke(token)
    assert not registry.active()


def test_empty_roster_has_bom_header_and_formula_cells_are_escaped():
    """Verify empty roster has bom header and formula cells are escaped."""
    empty = csv_bytes([]).decode("utf-8-sig")
    assert empty.startswith("order_id,ticket_id,") and len(empty.splitlines()) == 1
    content = csv_bytes([{"spectator": "=1+1", "buyer": "@SUM(1,2)"}]).decode("utf-8-sig")
    assert "'=1+1" in content and "'@SUM(1,2)" in content


def test_additive_migrations_preserve_all_old_definition_signatures():
    """Verify additive migrations preserve all old definition signatures."""
    for revision, signature in (
        (1, REVISION_1_SIGNATURE),
        (2, REVISION_2_SIGNATURE),
        (3, REVISION_3_SIGNATURE),
    ):
        assert schema_signature(revision=revision) == signature
