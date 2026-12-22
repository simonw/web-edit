"""Resumable uploads: numbered pieces are recorded on disk, then joined into one file."""

import hashlib
import json
import os
import re
import shutil
import tempfile
import time
import zlib
from pathlib import Path

from .files import FileError

PIECES = 100
# Smaller files use fewer pieces, as tiny requests cost more than they save.
MIN_PIECE_SIZE = 16 * 1024
FOLDER = ".web-edit-uploads"
EXPIRE_SECONDS = 7 * 24 * 60 * 60
UPLOAD_ID = re.compile(r"[0-9a-f]{32}")


def expired():
    return FileError("This upload is no longer on the server.", 404, restart=True)


class PieceWriter:
    """Write one piece, decompressing it if needed, and record it only once complete."""

    def __init__(self, folder, index, size, compressed):
        self.target = folder / f"{index}.piece"
        self.remaining = size
        self.inflate = zlib.decompressobj(wbits=31) if compressed else None
        try:
            descriptor, name = tempfile.mkstemp(prefix="incoming-", dir=folder)
        except FileNotFoundError:
            raise expired()
        self.temporary = Path(name)
        self.output = os.fdopen(descriptor, "wb")

    def _write(self, data):
        self.remaining -= len(data)
        if self.remaining < 0:
            raise FileError("This piece is larger than expected.", 422)
        self.output.write(data)

    def feed(self, data):
        if self.inflate is None:
            self._write(data)
            return
        while data:
            if self.inflate.eof:
                raise FileError("This piece has unexpected trailing data.", 422)
            try:
                # Limiting output stops a small request expanding without bound.
                self._write(self.inflate.decompress(data, self.remaining + 1))
            except zlib.error:
                raise FileError("This piece could not be decompressed.", 422)
            data = self.inflate.unconsumed_tail or self.inflate.unused_data

    def finish(self):
        if self.remaining or (self.inflate is not None and not self.inflate.eof):
            raise FileError("This piece is incomplete.", 422)
        self.output.close()
        try:
            os.replace(self.temporary, self.target)
        except FileNotFoundError:
            raise expired()

    def close(self):
        self.output.close()
        self.temporary.unlink(missing_ok=True)


class PieceReader:
    """Read a series of files as though they were one."""

    def __init__(self, paths):
        self.paths = iter(paths)
        self.source = None

    def read(self, size):
        while True:
            if self.source is None:
                path = next(self.paths, None)
                if path is None:
                    return b""
                self.source = path.open("rb")
            if data := self.source.read(size):
                return data
            self.close()

    def close(self):
        if self.source is not None:
            self.source.close()
            self.source = None


class UploadStore:
    def __init__(self, store):
        self.store = store

    def folder(self, upload_id):
        if not UPLOAD_ID.fullmatch(upload_id):
            raise expired()
        # path() refuses to follow symbolic links.
        return self.store.path(f"{FOLDER}/{upload_id}")

    def details(self, folder):
        try:
            return json.loads((folder / "upload.json").read_text("utf-8"))
        except (FileNotFoundError, ValueError):
            raise expired()

    @staticmethod
    def expected_size(details, index):
        start = index * details["piece_size"]
        return min(details["piece_size"], details["size"] - start)

    def received(self, folder, details):
        found = []
        for index in range(details["pieces"]):
            try:
                size = (folder / f"{index}.piece").stat().st_size
            except FileNotFoundError:
                continue
            if size == self.expected_size(details, index):
                found.append(index)
        return found

    def remove_expired(self, parent):
        cutoff = time.time() - EXPIRE_SECONDS
        for child in parent.iterdir():
            try:
                if UPLOAD_ID.fullmatch(child.name) and child.stat().st_mtime < cutoff:
                    shutil.rmtree(child, ignore_errors=True)
            except FileNotFoundError:
                continue

    def start(self, relative, name, size, modified, version=None):
        """Create an upload, or find the pieces of an earlier attempt at the same one."""
        if (
            not isinstance(name, str)
            or type(size) is not int
            or type(modified) is not int
            or size < 0
        ):
            raise FileError("Provide the name, size and modified time of the file.")
        if version is not None and not isinstance(version, str):
            raise FileError("Invalid version.")
        with self.store.lock:
            # Report conflicts now, not after sending the whole file.
            self.store.check_destination(relative, version)
            identity = json.dumps([relative, name, size, modified])
            upload_id = hashlib.sha256(identity.encode()).hexdigest()[:32]
            parent = self.store.path(FOLDER)
            parent.mkdir(mode=0o700, exist_ok=True)
            (parent / ".gitignore").write_text("*\n")
            self.remove_expired(parent)
            folder = self.folder(upload_id)
            if (folder / "result.json").exists():
                # The earlier upload finished, so this is a new one.
                shutil.rmtree(folder)
            piece_size = max(MIN_PIECE_SIZE, -(-size // PIECES))
            details = {
                "path": relative,
                "size": size,
                "piece_size": piece_size,
                "pieces": -(-size // piece_size),
            }
            folder.mkdir(mode=0o700, exist_ok=True)
            (folder / "upload.json").write_text(json.dumps(details), "utf-8")
            return {
                "id": upload_id,
                "piece_size": piece_size,
                "pieces": details["pieces"],
                "received": self.received(folder, details),
            }

    def piece(self, upload_id, index, compressed):
        folder = self.folder(upload_id)
        details = self.details(folder)
        if not 0 <= index < details["pieces"]:
            raise FileError("There is no such piece in this upload.")
        return PieceWriter(
            folder, index, self.expected_size(details, index), compressed
        )

    def finish(self, upload_id, version=None):
        if version is not None and not isinstance(version, str):
            raise FileError("Invalid version.")
        with self.store.lock:
            folder = self.folder(upload_id)
            details = self.details(folder)
            result_path = folder / "result.json"
            if result_path.exists():
                # The response to an earlier request was lost; repeat it.
                return json.loads(result_path.read_text("utf-8"))
            if len(self.received(folder, details)) != details["pieces"]:
                raise FileError("Some pieces are missing.", 409, restart=True)
            pieces = [folder / f"{index}.piece" for index in range(details["pieces"])]
            reader = PieceReader(pieces)
            try:
                result = self.store.write(details["path"], reader, version)
            finally:
                reader.close()
            result_path.write_text(json.dumps(result), "utf-8")
            for piece in pieces:
                piece.unlink(missing_ok=True)
            return result

    def discard(self, upload_id):
        with self.store.lock:
            shutil.rmtree(self.folder(upload_id), ignore_errors=True)
