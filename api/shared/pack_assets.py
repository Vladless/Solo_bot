import hashlib
import mimetypes
import os
import re

from collections.abc import Iterator
from email.utils import formatdate
from typing import Annotated, BinaryIO

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import StreamingResponse

from services.web.packs import open_installed_asset


router = APIRouter()
_ASSET_PATH = "/api/web/packs/assets/{pack_id}/{revision}/{path:path}"


def _asset(pack_id: str, revision: str, path: str) -> Iterator[BinaryIO]:
    """Держит открытым файл до завершения или отмены передачи."""
    stream = open_installed_asset(pack_id, revision, path)
    if stream is None:
        raise HTTPException(404, "Файл набора не найден", headers={"Cache-Control": "no-store"})
    with stream:
        yield stream


def _byte_range(header: str, size: int) -> tuple[int, int] | None:
    """Возвращает один диапазон от первого байта до последнего включительно."""
    match = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", header.strip(), flags=re.IGNORECASE)
    if not match:
        return None
    first, last = match.groups()
    if not first and not last:
        return None
    if not first:
        return max(size - int(last), 0), size - 1
    return int(first), min(int(last), size - 1) if last else size - 1


def _chunks(stream: BinaryIO, start: int, length: int) -> Iterator[bytes]:
    """Передаёт выбранную часть файла небольшими блоками."""
    stream.seek(start)
    while length:
        block = stream.read(min(length, 64 * 1024))
        if not block:
            break
        yield block
        length -= len(block)


@router.head(_ASSET_PATH, include_in_schema=False)
@router.get(_ASSET_PATH, response_class=Response)
def pack_asset(request: Request, revision: str, path: str, stream: Annotated[BinaryIO, Depends(_asset)]) -> Response:
    """Отдаёт файл из запрошенной ревизии установленного набора."""
    info = os.fstat(stream.fileno())
    etag = '"' + hashlib.sha256(f"{revision}/{path}".encode()).hexdigest() + '"'
    modified = formatdate(info.st_mtime, usegmt=True)
    headers = {
        "Cache-Control": "public, max-age=31536000, immutable",
        "ETag": etag,
        "Last-Modified": modified,
        "Accept-Ranges": "bytes",
    }
    client_tags = request.headers.get("if-none-match")
    if client_tags is not None:
        fresh = any(tag.strip().removeprefix("W/") in {"*", etag} for tag in client_tags.split(","))
    else:
        fresh = request.headers.get("if-modified-since") == modified
    if fresh:
        return Response(status_code=304, headers=headers)

    media_type = mimetypes.guess_type(path)[0] or "application/octet-stream"
    size = info.st_size
    if request.method == "HEAD":
        return Response(headers={**headers, "Content-Length": str(size)}, media_type=media_type)

    start, end = 0, size - 1
    status = 200
    if request.headers.get("if-range") in {None, etag, modified}:
        requested = _byte_range(request.headers.get("range", ""), size)
        if requested is not None:
            start, end = requested
            if start > end:
                return Response(
                    status_code=416, headers={"Content-Range": f"bytes */{size}", "Cache-Control": "no-store"}
                )
            status = 206
            headers["Content-Encoding"] = "identity"
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    length = end - start + 1
    headers["Content-Length"] = str(length)
    return StreamingResponse(_chunks(stream, start, length), status_code=status, headers=headers, media_type=media_type)
