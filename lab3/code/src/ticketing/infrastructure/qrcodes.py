"""Actual PNG QR generation and image decoding; credential tokens never enter application logs."""

from io import BytesIO

from PIL import Image, UnidentifiedImageError
import qrcode
import zxingcpp

from ticketing.application.context import ApplicationError


def encode_png(credential: str) -> bytes:
    """The current holder's explicitly selected credential is the QR payload."""
    if not credential or len(credential) > 512:
        raise ApplicationError("选中票据没有可展示的当前凭证。")
    image = qrcode.make(credential, box_size=7, border=4)
    stream = BytesIO()
    image.save(stream, format="PNG")
    return stream.getvalue()


def decode_image(content: bytes) -> str:
    """Accept one QR image; multiple QR codes need an explicit choice instead of a guess."""
    if not content or len(content) > 8_000_000:
        raise ApplicationError("请选择不超过8MB的二维码图片。")
    try:
        with Image.open(BytesIO(content)) as image:
            if image.width * image.height > 16_000_000:
                raise ValueError
            image.load()
            results = zxingcpp.read_barcodes(image, formats=zxingcpp.BarcodeFormat.QRCode)
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise ApplicationError("无法读取二维码图片。") from exc
    if len(results) != 1 or not results[0].text or len(results[0].text) > 512:
        raise ApplicationError("请提供只包含一个有效票据二维码的图片。")
    return results[0].text
