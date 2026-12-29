import base64
import hashlib


def heleket_signature(json_data: str, api_key: str) -> str:
    """Вычисляет обязательную для протокола Heleket подпись MD5 от Base64 и ключа."""
    encoded = base64.b64encode(json_data.encode("utf-8"))
    return hashlib.md5(encoded + api_key.encode("utf-8")).hexdigest()
