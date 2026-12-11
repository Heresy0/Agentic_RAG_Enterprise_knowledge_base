import hashlib
import os
import re
import time
from pathlib import Path
from typing import BinaryIO
from uuid import uuid4

from sqlalchemy import select

from .models import ContractVersion


OBJECT_KEY = re.compile(r"[a-f0-9]{32}\.pdf")


class InvalidContractFile(ValueError):
    pass


def store_pdf(root: Path, stream: BinaryIO, max_bytes: int) -> tuple[str, str, int]:
    root.mkdir(parents=True, exist_ok=True)
    key = f"{uuid4().hex}.pdf"
    temporary = root / (key + ".part")
    digest = hashlib.sha256()
    size = 5
    try:
        with temporary.open("xb") as output:
            header = stream.read(5)
            if header != b"%PDF-":
                raise InvalidContractFile("请选择有效的 PDF 文件。")
            digest.update(header)
            output.write(header)
            for block in iter(lambda: stream.read(64 * 1024), b""):
                size += len(block)
                if size > max_bytes:
                    raise InvalidContractFile("文件超过上传限制。")
                digest.update(block)
                output.write(block)
            if size == len(header):
                raise InvalidContractFile("PDF 文件为空。")
            output.flush()
            os.fsync(output.fileno())
        temporary.replace(root / key)
    finally:
        temporary.unlink(missing_ok=True)
    return key, digest.hexdigest(), size


def original_pdf(root: Path, key: str) -> Path:
    if not OBJECT_KEY.fullmatch(key):
        raise FileNotFoundError("合同原件引用无效")
    path = root / key
    if path.is_symlink() or not path.is_file():
        raise FileNotFoundError("合同原件不可用")
    return path


def recover_orphans(session_factory, root: Path) -> int:
    # The grace period protects in-flight uploads and uncertain database commits.
    cutoff = time.time() - 86400
    removed = 0
    with session_factory() as session:
        for path in root.iterdir() if root.is_dir() else ():
            key = path.name.removesuffix(".part")
            if (not OBJECT_KEY.fullmatch(key) or path.is_symlink() or not path.is_file()
                    or path.stat().st_mtime >= cutoff):
                continue
            if path.name == key and session.scalar(
                select(ContractVersion.id).where(ContractVersion.object_key == key)
            ) is not None:
                continue
            path.unlink(missing_ok=True)
            removed += 1
    return removed
