"""Extraction des archives présentes dans le dossier de données."""

import hashlib
import logging
import os
import stat
from collections import deque
from collections.abc import Callable
from contextlib import closing, contextmanager
from fcntl import LOCK_EX, flock
from io import DEFAULT_BUFFER_SIZE
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from zipfile import ZipFile


MAX_NESTED_DEPTH = 10
logger = logging.getLogger(__name__)


@contextmanager
def document_write_lock(root: Path, filename: str = ".documents.lock"):
    with (root / filename).open("a") as lock:
        flock(lock, LOCK_EX)
        yield


def _member_path(name: str) -> PurePosixPath:
    name = name.replace("\\", "/")
    path = PurePosixPath(name)
    if (
        not path.parts
        or path.is_absolute()
        or ".." in path.parts
        or ":" in path.parts[0]
        or "\0" in name
    ):
        raise ValueError(f"Chemin de pièce invalide ({name!r})")
    return path


def _ensure_directory(root: Path, relative: PurePosixPath) -> Path:
    directory = root
    for part in relative.parts:
        directory = directory / part
        if directory.is_symlink():
            raise ValueError(f"Lien symbolique dans le dossier cible ({directory.name!r})")
        directory.mkdir(exist_ok=True)
    return directory


def _sha256(path: Path) -> str:
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def _publish_file(staged: Path, target: Path, digest: str) -> Path:
    candidate = target
    suffix = 0
    while True:
        try:
            os.link(staged, candidate)
            return candidate
        except FileExistsError:
            if not candidate.is_symlink() and candidate.is_file() and _sha256(candidate) == digest:
                return candidate
            suffix += 1
            candidate = target.with_name(f"{target.stem} ({suffix}){target.suffix}")


def _archive_members(path: Path):
    if path.suffix.lower() == ".7z":
        from libarchive import file_reader

        with file_reader(str(path), format_name="7zip") as archive:
            for entry in archive:
                if entry.islnk or not (entry.isdir or entry.isreg):
                    raise ValueError(f"Type de pièce non pris en charge ({entry.pathname!r})")
                relative = _member_path(os.fsdecode(entry.pathname))
                yield relative, None if entry.isdir else entry.get_blocks(), entry.size
        return

    with ZipFile(path) as archive:
        for member in archive.infolist():
            if stat.S_ISLNK(member.external_attr >> 16):
                raise ValueError(f"Lien symbolique dans l’archive ({member.orig_filename!r})")
            relative = _member_path(member.orig_filename)
            if member.is_dir():
                yield relative, None, None
            else:
                with archive.open(member) as source:
                    yield relative, iter(lambda: source.read(DEFAULT_BUFFER_SIZE), b""), member.file_size


def _extract_archive(path: Path) -> dict[Path, str]:
    with TemporaryDirectory(prefix=".extract-", dir=path.parent) as temp:
        directories = []
        staged = []
        with closing(_archive_members(path)) as archive:
            for index, (relative, blocks, size) in enumerate(archive):
                if blocks is None:
                    directories.append(relative)
                    continue
                piece = Path(temp) / str(index)
                with piece.open("wb") as target:
                    target.writelines(blocks)
                if size is not None and piece.stat().st_size != size:
                    raise ValueError(f"Pièce incomplète ({relative})")
                staged.append((relative, piece, _sha256(piece)))
        if not staged:
            raise ValueError("Archive sans pièces")

        # Reuse the directory when the archive already contains a folder with its name.
        has_root = all(rel.parts[0] == path.stem for rel in directories) and all(
            rel.parts[0] == path.stem and len(rel.parts) > 1 for rel, _, _ in staged
        )
        root_depth = 1 if has_root else 0

        destination = _ensure_directory(path.parent, PurePosixPath(path.stem))
        for relative in directories:
            _ensure_directory(destination, PurePosixPath(*relative.parts[root_depth:]))

        extracted = {}
        for relative, piece, digest in staged:
            target = _ensure_directory(destination, PurePosixPath(*relative.parts[root_depth:-1])) / relative.name
            extracted[_publish_file(piece, target, digest)] = digest
        return extracted


def _is_archive(path: Path) -> bool:
    return (
        path.suffix.lower() in {".zip", ".7z"}
        and path.stem not in {".", ".."}
        and not path.name.startswith(".incoming-")
        and not path.is_symlink()
        and path.is_file()
    )


def extract_archives(root: Path, record_extraction: Callable[[Path, dict[Path, str]], None]) -> dict[str, int]:
    """Extract archives and record their contents before removing the originals."""
    archives = [
        path
        for folder, _, filenames in os.walk(root)
        for filename in filenames
        if _is_archive(path := Path(folder) / filename)
    ]
    # Process a parent archive before any archives already present in its extracted directory.
    pending = deque((path, 0) for path in sorted(archives, key=lambda path: len(path.parts)))
    processed = set()
    extracted_count = failed_count = 0
    while pending:
        path, depth = pending.popleft()
        if path in processed or not _is_archive(path):
            continue
        processed.add(path)
        try:
            if depth >= MAX_NESTED_DEPTH:
                raise ValueError("Archive trop profondément imbriquée")
            extracted = _extract_archive(path)
            record_extraction(path, extracted)
            path.unlink()
        except Exception as error:
            logger.warning("Archive conservée %s (%s)", path, error)
            failed_count += 1
        else:
            extracted_count += 1
            pending.extend((piece, depth + 1) for piece in extracted if _is_archive(piece))
    return {"extracted": extracted_count, "failed": failed_count}
