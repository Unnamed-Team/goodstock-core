import re
import shutil
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from src.domain.exceptions import InvalidMediaUploadError

WORKSPACE_SEGMENT_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
UPLOAD_FILENAME_PATTERN = re.compile(r"^[a-f0-9]{32}\.(webp|png|jpg)$")
MEDIA_PRODUCT_URL_PREFIX = "/api/media/products/"


def sniff_image_format(data: bytes) -> tuple[str, str] | None:
    if len(data) < 12:
        return None
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return (".png", "image/png")
    if data.startswith(b"\xff\xd8\xff"):
        return (".jpg", "image/jpeg")
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return (".webp", "image/webp")
    return None


def content_type_for_filename(filename: str) -> str:
    if filename.endswith(".webp"):
        return "image/webp"
    if filename.endswith(".png"):
        return "image/png"
    return "image/jpeg"


class MediaStorage(Protocol):
    def save_product_image(
        self,
        workspace_id: str,
        data: bytes,
        content_type: str | None = None,
    ) -> tuple[str, str, int]:
        ...

    def resolve_product_image(
        self,
        workspace_id: str,
        filename: str,
    ) -> tuple[Path, str] | None:
        ...

    def delete_product_image_by_url(
        self,
        workspace_id: str,
        image_url: str,
    ) -> None:
        ...

    def delete_workspace_media(self, workspace_id: str) -> None:
        ...


class LocalVolumeMediaStorage:
    def __init__(self, root_dir: Path | str, max_bytes: int = 2_097_152) -> None:
        self._root_dir: Path = Path(root_dir).resolve()
        self._products_dir: Path = self._root_dir / "products"
        self._max_bytes: int = max(65_536, max_bytes)
        self._products_dir.mkdir(parents=True, exist_ok=True)

    @property
    def root_dir(self) -> Path:
        return self._root_dir

    def _workspace_dir(self, workspace_id: str) -> Path:
        if not WORKSPACE_SEGMENT_PATTERN.fullmatch(workspace_id):
            raise InvalidMediaUploadError("Identificador de sesión inválido.")
        target = (self._products_dir / workspace_id).resolve()
        if target.parent != self._products_dir:
            raise InvalidMediaUploadError("Ruta de sesión inválida.")
        return target

    def save_product_image(
        self,
        workspace_id: str,
        data: bytes,
        content_type: str | None = None,
    ) -> tuple[str, str, int]:
        _ = content_type
        if not data:
            raise InvalidMediaUploadError("El archivo de imagen está vacío.")
        if len(data) > self._max_bytes:
            max_mb = round(self._max_bytes / (1024 * 1024), 1)
            raise InvalidMediaUploadError(
                f"La imagen supera el máximo permitido de {max_mb} MB.",
                status_code=413,
            )
        detected = sniff_image_format(data)
        if detected is None:
            raise InvalidMediaUploadError(
                "Formato no compatible. Sube una imagen WebP, PNG o JPEG."
            )
        ext, verified_mime = detected
        ws_dir = self._workspace_dir(workspace_id)
        ws_dir.mkdir(parents=True, exist_ok=True)

        filename = f"{uuid4().hex}{ext}"
        tmp_path = ws_dir / f".tmp_{filename}"
        final_path = ws_dir / filename
        tmp_path.write_bytes(data)
        tmp_path.replace(final_path)
        image_url = f"{MEDIA_PRODUCT_URL_PREFIX}{workspace_id}/{filename}"
        return (image_url, verified_mime, len(data))

    def resolve_product_image(
        self,
        workspace_id: str,
        filename: str,
    ) -> tuple[Path, str] | None:
        if (
            not WORKSPACE_SEGMENT_PATTERN.fullmatch(workspace_id)
            or not UPLOAD_FILENAME_PATTERN.fullmatch(filename)
        ):
            return None
        ws_dir = (self._products_dir / workspace_id).resolve()
        if ws_dir.parent != self._products_dir:
            return None
        candidate = (ws_dir / filename).resolve()
        if candidate.parent != ws_dir or not candidate.is_file():
            return None
        return (candidate, content_type_for_filename(filename))

    def delete_product_image_by_url(
        self,
        workspace_id: str,
        image_url: str,
    ) -> None:
        cleaned = image_url.strip()
        expected_prefix = f"{MEDIA_PRODUCT_URL_PREFIX}{workspace_id}/"
        if not cleaned.startswith(expected_prefix):
            return
        filename = cleaned[len(expected_prefix) :]
        if not UPLOAD_FILENAME_PATTERN.fullmatch(filename):
            return
        resolved = self.resolve_product_image(workspace_id, filename)
        if resolved is not None:
            resolved[0].unlink(missing_ok=True)

    def delete_workspace_media(self, workspace_id: str) -> None:
        if not WORKSPACE_SEGMENT_PATTERN.fullmatch(workspace_id):
            return
        ws_dir = (self._products_dir / workspace_id).resolve()
        if ws_dir.parent == self._products_dir and ws_dir.exists():
            shutil.rmtree(ws_dir, ignore_errors=True)
