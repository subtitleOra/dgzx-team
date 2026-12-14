"""SHA-256 content-addressed binary asset store under `runtime/assets/<sha[:2]>/<sha>`."""
from __future__ import annotations

import hashlib
import mimetypes
import os
import re
import shutil
import tempfile
from email.message import Message
from pathlib import Path
from typing import Any, AsyncIterator, Optional

from fastapi import Request, UploadFile

from dgzx_hub.db import HubDB
from dgzx_hub.models import AssetRecord

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_CHUNK_SIZE = 256 * 1024


def _parse_header_params(header_val: str) -> tuple[str, dict[str, str]]:
    """Parse a MIME header value such as Content-Type or Content-Disposition."""
    msg = Message()
    msg["header"] = header_val
    params = msg.get_params(header="header") or []
    if not params:
        return header_val.strip().lower(), {}
    main_val = params[0][0].strip().lower()
    out: dict[str, str] = {}
    for k, v in params[1:]:
        out[k.strip().lower()] = v
    return main_val, out


def validate_sha256(sha256: str) -> str:
    value = sha256.strip().lower()
    if not _SHA256_RE.fullmatch(value):
        raise ValueError("Invalid SHA-256 digest; expected 64 lowercase hex characters")
    return value


def _guess_content_type(filename: str, fallback: Optional[str] = None) -> str:
    if fallback and fallback != "application/octet-stream":
        return fallback
    guessed, _ = mimetypes.guess_type(filename)
    return guessed or fallback or "application/octet-stream"


class AssetStore:
    """Content-addressed SHA-256 storage with deduplication and SQLite metadata."""

    def __init__(self, assets_dir: Path, db: HubDB):
        self.assets_dir = Path(assets_dir)
        self.db = db
        self.assets_dir.mkdir(parents=True, exist_ok=True)
        self._tmp_dir = self.assets_dir / ".tmp"
        self._tmp_dir.mkdir(parents=True, exist_ok=True)

    def blob_path(self, sha256: str) -> Path:
        clean = validate_sha256(sha256)
        return self.assets_dir / clean[:2] / clean

    def exists(self, sha256: str) -> bool:
        try:
            path = self.blob_path(sha256)
        except ValueError:
            return False
        return path.is_file()

    async def save_upload(
        self,
        upload: UploadFile,
        *,
        kind: str = "generic",
        metadata: Optional[dict[str, Any]] = None,
    ) -> AssetRecord:
        """Stream-hash an incoming multipart upload and store deduplicated by SHA-256."""
        filename = Path(upload.filename or "upload.bin").name
        content_type = _guess_content_type(filename, upload.content_type)
        hasher = hashlib.sha256()
        size_bytes = 0

        fd, tmp_name = tempfile.mkstemp(prefix="upload_", dir=str(self._tmp_dir))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as out:
                while True:
                    chunk = await upload.read(_CHUNK_SIZE)
                    if not chunk:
                        break
                    hasher.update(chunk)
                    out.write(chunk)
                    size_bytes += len(chunk)

            sha = hasher.hexdigest()
            dest = self.blob_path(sha)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.is_file():
                tmp_path.unlink(missing_ok=True)
            else:
                os.replace(tmp_path, dest)

            record, _ = self.db.upsert_asset(
                sha256=sha,
                size_bytes=size_bytes,
                content_type=content_type,
                filename=filename,
                kind=kind,
                metadata=metadata,
            )
            return record
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

    async def save_request_upload(
        self,
        request: Request,
        *,
        default_kind: str = "generic",
    ) -> AssetRecord:
        """Stream-parse `multipart/form-data` (or raw binary body) without requiring `python-multipart`."""
        ct_header = request.headers.get("content-type", "")
        main_ct, ct_params = _parse_header_params(ct_header)
        if main_ct == "multipart/form-data":
            boundary = ct_params.get("boundary")
            if not boundary:
                raise ValueError("Missing multipart boundary in Content-Type")
            return await self._save_multipart_stream(
                request.stream(), boundary.encode("latin-1"), default_kind=default_kind
            )

        # Fallback: direct raw binary upload
        filename = (
            request.query_params.get("filename")
            or request.headers.get("x-filename")
            or "upload.bin"
        )
        filename = Path(filename).name
        kind = request.query_params.get("kind") or default_kind
        building_code = request.query_params.get("building_code")
        content_type = _guess_content_type(filename, main_ct or None)

        hasher = hashlib.sha256()
        size_bytes = 0
        fd, tmp_name = tempfile.mkstemp(prefix="raw_", dir=str(self._tmp_dir))
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "wb") as out:
                async for chunk in request.stream():
                    if chunk:
                        hasher.update(chunk)
                        out.write(chunk)
                        size_bytes += len(chunk)
            sha = hasher.hexdigest()
            dest = self.blob_path(sha)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.is_file():
                tmp_path.unlink(missing_ok=True)
            else:
                os.replace(tmp_path, dest)
            meta = {"building_code": building_code} if building_code else {}
            record, _ = self.db.upsert_asset(
                sha256=sha,
                size_bytes=size_bytes,
                content_type=content_type,
                filename=filename,
                kind=kind,
                metadata=meta,
            )
            return record
        except Exception:
            tmp_path.unlink(missing_ok=True)
            raise

    async def _save_multipart_stream(
        self,
        stream: AsyncIterator[bytes],
        boundary: bytes,
        *,
        default_kind: str = "generic",
    ) -> AssetRecord:
        """Exact O(1)-memory streaming multipart/form-data parser extracting file + form metadata."""
        first_delim = b"--" + boundary
        body_sep = b"\r\n--" + boundary
        buf = bytearray()
        stream_eof = False

        async def _fill(min_bytes: int = 1) -> bool:
            nonlocal stream_eof
            while not stream_eof and len(buf) < min_bytes:
                try:
                    chunk = await stream.__anext__()
                    if chunk:
                        buf.extend(chunk)
                except StopAsyncIteration:
                    stream_eof = True
                    break
            return len(buf) > 0

        # Locate opening boundary
        while True:
            idx = buf.find(first_delim)
            if idx != -1:
                del buf[: idx + len(first_delim)]
                break
            if stream_eof:
                raise ValueError("Malformed multipart/form-data: opening boundary not found")
            if len(buf) > len(first_delim):
                del buf[: len(buf) - len(first_delim)]
            await _fill(len(buf) + 1)

        fields: dict[str, str] = {}
        file_tmp: Optional[Path] = None
        file_sha: Optional[str] = None
        file_size = 0
        file_name = "upload.bin"
        file_ct = "application/octet-stream"

        try:
            while True:
                await _fill(2)
                if buf.startswith(b"--"):
                    break  # Closing boundary `--boundary--`
                if buf.startswith(b"\r\n"):
                    del buf[:2]
                elif buf.startswith(b"\n"):
                    del buf[:1]

                # Read part headers until \r\n\r\n
                while True:
                    hdr_end = buf.find(b"\r\n\r\n")
                    if hdr_end != -1:
                        raw_headers = bytes(buf[:hdr_end]).decode("utf-8", errors="replace")
                        del buf[: hdr_end + 4]
                        break
                    if stream_eof:
                        raise ValueError("Malformed multipart/form-data: unterminated part headers")
                    await _fill(len(buf) + 1)

                headers: dict[str, str] = {}
                for line in raw_headers.split("\r\n"):
                    if ":" in line:
                        k, v = line.split(":", 1)
                        headers[k.strip().lower()] = v.strip()

                _, disp_params = _parse_header_params(headers.get("content-disposition", ""))
                part_name = disp_params.get("name", "")
                part_filename = disp_params.get("filename")
                is_file_part = part_filename is not None or part_name == "file"

                if is_file_part and file_tmp is None:
                    file_name = Path(part_filename or "upload.bin").name
                    file_ct = _guess_content_type(file_name, headers.get("content-type"))
                    hasher = hashlib.sha256()
                    fd, tmp_name = tempfile.mkstemp(prefix="mp_", dir=str(self._tmp_dir))
                    file_tmp = Path(tmp_name)
                    with os.fdopen(fd, "wb") as out:
                        while True:
                            sep_idx = buf.find(body_sep)
                            if sep_idx != -1:
                                piece = bytes(buf[:sep_idx])
                                if piece:
                                    hasher.update(piece)
                                    out.write(piece)
                                    file_size += len(piece)
                                del buf[: sep_idx + len(body_sep)]
                                break
                            if len(buf) > len(body_sep):
                                safe = len(buf) - len(body_sep)
                                piece = bytes(buf[:safe])
                                hasher.update(piece)
                                out.write(piece)
                                file_size += safe
                                del buf[:safe]
                            if stream_eof:
                                raise ValueError("Malformed multipart/form-data: missing closing boundary")
                            await _fill(len(buf) + 1)
                    file_sha = hasher.hexdigest()
                else:
                    field_bytes = bytearray()
                    while True:
                        sep_idx = buf.find(body_sep)
                        if sep_idx != -1:
                            field_bytes.extend(buf[:sep_idx])
                            del buf[: sep_idx + len(body_sep)]
                            break
                        if len(buf) > len(body_sep):
                            safe = len(buf) - len(body_sep)
                            if len(field_bytes) < 65536:
                                field_bytes.extend(buf[:safe])
                            del buf[:safe]
                        if stream_eof:
                            raise ValueError("Malformed multipart/form-data: missing closing boundary")
                        await _fill(len(buf) + 1)
                    if part_name:
                        fields[part_name] = field_bytes.decode("utf-8", errors="replace").strip()

            if file_tmp is None or file_sha is None:
                raise ValueError("No file part found in multipart/form-data request")

            dest = self.blob_path(file_sha)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.is_file():
                file_tmp.unlink(missing_ok=True)
            else:
                os.replace(file_tmp, dest)
            file_tmp = None

            kind = fields.get("kind") or default_kind
            meta: dict[str, Any] = {}
            if fields.get("building_code"):
                meta["building_code"] = fields["building_code"]
            if fields.get("source"):
                meta["source"] = fields["source"]

            record, _ = self.db.upsert_asset(
                sha256=file_sha,
                size_bytes=file_size,
                content_type=file_ct,
                filename=file_name,
                kind=kind,
                metadata=meta,
            )
            return record
        finally:
            if file_tmp is not None:
                file_tmp.unlink(missing_ok=True)

    def save_bytes(
        self,
        data: bytes,
        *,
        filename: str,
        content_type: Optional[str] = None,
        kind: str = "generic",
        metadata: Optional[dict[str, Any]] = None,
    ) -> AssetRecord:
        sha = hashlib.sha256(data).hexdigest()
        dest = self.blob_path(sha)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.is_file():
            fd, tmp_name = tempfile.mkstemp(prefix="bytes_", dir=str(self._tmp_dir))
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "wb") as out:
                    out.write(data)
                os.replace(tmp_path, dest)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise
        ct = _guess_content_type(filename, content_type)
        record, _ = self.db.upsert_asset(
            sha256=sha,
            size_bytes=len(data),
            content_type=ct,
            filename=Path(filename).name,
            kind=kind,
            metadata=metadata,
        )
        return record

    def register_local_file(
        self,
        src_path: Path,
        *,
        filename: Optional[str] = None,
        content_type: Optional[str] = None,
        kind: str = "local_ref",
        metadata: Optional[dict[str, Any]] = None,
    ) -> AssetRecord:
        """Copy a read-only local file (aerial frame, render, evidence image) into content-addressed store."""
        src = Path(src_path)
        if not src.is_file():
            raise FileNotFoundError(f"Local asset not found: {src}")

        hasher = hashlib.sha256()
        size_bytes = 0
        with src.open("rb") as fh:
            while True:
                chunk = fh.read(_CHUNK_SIZE)
                if not chunk:
                    break
                hasher.update(chunk)
                size_bytes += len(chunk)

        sha = hasher.hexdigest()
        dest = self.blob_path(sha)
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.is_file():
            fd, tmp_name = tempfile.mkstemp(prefix="local_", dir=str(self._tmp_dir))
            os.close(fd)
            tmp_path = Path(tmp_name)
            try:
                shutil.copyfile(src, tmp_path)
                os.replace(tmp_path, dest)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise

        final_name = Path(filename or src.name).name
        ct = _guess_content_type(final_name, content_type)
        meta = dict(metadata or {})
        meta.setdefault("source_local_name", src.name)
        record, _ = self.db.upsert_asset(
            sha256=sha,
            size_bytes=size_bytes,
            content_type=ct,
            filename=final_name,
            kind=kind,
            metadata=meta,
        )
        return record

    def get_asset(self, sha256: str) -> Optional[tuple[AssetRecord, Path]]:
        try:
            clean = validate_sha256(sha256)
        except ValueError:
            return None
        path = self.blob_path(clean)
        if not path.is_file():
            return None
        meta = self.db.get_asset_meta(clean)
        if meta is None:
            meta = AssetRecord(
                sha256=clean,
                size_bytes=path.stat().st_size,
                content_type="application/octet-stream",
                filename=clean,
                url=f"/api/assets/{clean}",
                kind="generic",
                deduplicated=False,
                metadata={},
                created_at="",
            )
        return meta, path
