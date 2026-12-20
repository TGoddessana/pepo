"""What git calls binary: images get their facts, text in another encoding gets a real diff.

A terminal cannot draw the picture (orca's ImageDiffViewer) so the diff view shows format, size
and pixel dimensions of both sides and offers the system viewer. For text git cannot read as
UTF-8 (UTF-16 with a BOM, a legacy code page), pepo decodes both sides itself and builds the
unified diff, and the person can pick the encoding when the guess is wrong.

orca: tmp/orca/src/main/git/source-control/diffs/git-diff-text-encoding.ts:8-57,70-118
(BOM first, then the chosen encoding, then a guess), diff-result.ts:8-30 (image results).
"""

from __future__ import annotations

import asyncio
import codecs
import difflib
import struct
from pathlib import Path

from pepo.contracts.rpc import ErrorCode, RpcError
from pepo.git.runner import git_env

BLOB_LIMIT = 10 * 1024 * 1024
# orca's picker (shared/git/diff/git-diff-encoding) by the names Python's codecs use
ENCODINGS = (
    "utf-8",
    "utf-16le",
    "utf-16be",
    "cp949",
    "euc-kr",
    "shift_jis",
    "euc-jp",
    "gb18030",
    "gbk",
    "big5",
    "cp1250",
    "cp1251",
    "cp1252",
    "cp1253",
    "cp1254",
    "cp1255",
    "cp1256",
    "cp1257",
    "cp1258",
    "cp874",
    "iso8859-2",
    "iso8859-15",
    "mac-roman",
    "cp866",
    "koi8-r",
    "koi8-u",
    "latin-1",
)
# multi-byte tables refuse most random bytes, so a clean strict decode is evidence
GUESS_ORDER = ("cp949", "shift_jis", "gb18030", "big5", "euc-jp")
IMAGE_SUFFIXES = {
    ".png": "PNG",
    ".jpg": "JPEG",
    ".jpeg": "JPEG",
    ".gif": "GIF",
    ".webp": "WebP",
    ".bmp": "BMP",
    ".ico": "ICO",
    ".tif": "TIFF",
    ".tiff": "TIFF",
    ".avif": "AVIF",
    ".heic": "HEIC",
    ".pdf": "PDF",
}


async def read_blob(wt, spec: str) -> bytes | None:
    """`git cat-file blob <spec>` as bytes, None when that side does not exist."""
    proc = await asyncio.create_subprocess_exec(
        "git",
        "cat-file",
        "blob",
        spec,
        cwd=wt.path,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
        env=git_env(),
    )
    assert proc.stdout
    data = bytearray()
    try:
        async with asyncio.timeout(30):
            while chunk := await proc.stdout.read(65536):
                data.extend(chunk[: BLOB_LIMIT + 1 - len(data)])
            await proc.wait()
    except (TimeoutError, asyncio.CancelledError):
        proc.kill()
        await proc.wait()
        raise
    return bytes(data) if proc.returncode == 0 else None


def read_file(root: str, path: str) -> bytes | None:
    target = Path(root) / path
    try:
        if target.is_symlink() or not target.is_file():
            return None
        with open(target, "rb") as f:
            return f.read(BLOB_LIMIT + 1)
    except OSError:
        return None


async def sides(wt, view: dict, f: dict) -> tuple[bytes | None, bytes | None]:
    """(old, new) content of one changed file, by the same rule the patch is cut with."""
    path, old_path = f["path"], f.get("old_path") or f["path"]
    if f["scope"] == "branch":
        return (
            await read_blob(wt, f"{view['fork']}:{old_path}"),
            await read_blob(wt, f"HEAD:{path}"),
        )
    if f["scope"] == "staged":
        return await read_blob(wt, f"HEAD:{old_path}"), await read_blob(wt, f":{path}")
    old = None if f["status"] == "?" else await read_blob(wt, f":{old_path}")
    return old, await asyncio.to_thread(read_file, wt.path, path)


def image_info(data: bytes | None, path: str = "") -> dict | None:
    """Format and pixel size from the header bytes. None when it is not a picture."""
    if data is None:
        return None
    fmt, width, height = "", 0, 0
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        fmt = "PNG"
        width, height = struct.unpack(">II", data[16:24])
    elif data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
        fmt = "GIF"
        width, height = struct.unpack("<HH", data[6:10])
    elif data[:2] == b"\xff\xd8":
        fmt = "JPEG"
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                i += 2
                continue
            size = struct.unpack(">H", data[i + 2 : i + 4])[0]
            if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
                height, width = struct.unpack(">HH", data[i + 5 : i + 9])
                break
            i += 2 + size
    elif data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= 30:
        fmt = "WebP"
        kind = data[12:16]
        if kind == b"VP8X":
            width = 1 + int.from_bytes(data[24:27], "little")
            height = 1 + int.from_bytes(data[27:30], "little")
        elif kind == b"VP8L":
            bits = int.from_bytes(data[21:25], "little")
            width, height = 1 + (bits & 0x3FFF), 1 + ((bits >> 14) & 0x3FFF)
        elif kind == b"VP8 ":
            width, height = (v & 0x3FFF for v in struct.unpack("<HH", data[26:30]))
    elif data[:2] == b"BM" and len(data) >= 26:
        fmt = "BMP"
        width, height = struct.unpack("<ii", data[18:26])
        height = abs(height)
    elif data[:4] == b"\x00\x00\x01\x00" and len(data) >= 8:
        fmt = "ICO"
        width, height = data[6] or 256, data[7] or 256
    elif data[:4] in (b"II*\x00", b"MM\x00*"):
        fmt = "TIFF"
    elif data[4:8] == b"ftyp" and data[8:12] in (b"avif", b"avis", b"heic", b"heix", b"mif1"):
        fmt = "AVIF" if data[8:12] in (b"avif", b"avis") else "HEIC"
    elif data[:5] == b"%PDF-":
        fmt = "PDF"
    if not fmt:
        return None
    return dict(format=fmt, bytes=len(data), width=int(width), height=int(height))


def detect(data: bytes) -> str:
    """ "utf-8", another codec name, or "" for content that is not text."""
    if not data:
        return "utf-8"
    for bom, name in (
        (codecs.BOM_UTF32_LE, "utf-32"),
        (codecs.BOM_UTF32_BE, "utf-32"),
        (codecs.BOM_UTF8, "utf-8-sig"),
        (codecs.BOM_UTF16_LE, "utf-16"),
        (codecs.BOM_UTF16_BE, "utf-16"),
    ):
        if data.startswith(bom):
            return name
    sample = data[: 8 * 1024]
    try:
        data.decode("utf-8")
        return "" if b"\0" in sample else "utf-8"
    except UnicodeDecodeError:
        pass
    if len(sample) >= 4 and len(data) % 2 == 0:
        even, odd = sample[0::2].count(0), sample[1::2].count(0)
        half = len(sample) // 2
        if odd > half * 0.6 and even < half * 0.1:
            return "utf-16le"
        if even > half * 0.6 and odd < half * 0.1:
            return "utf-16be"
    if b"\0" in sample:
        return ""
    for name in GUESS_ORDER:
        try:
            text = sample.rsplit(b"\n", 1)[0].decode(name) if b"\n" in sample else data.decode(name)
        except UnicodeDecodeError:
            continue
        if not any(ord(c) < 9 or 13 < ord(c) < 32 for c in text):
            return name
    control = sum(1 for b in sample if b < 9 or 13 < b < 32)
    return "" if control > len(sample) * 0.02 else "cp1252"


def decode(data: bytes | None, encoding: str) -> str:
    if data is None:
        return ""
    if len(data) > BLOB_LIMIT:
        raise RpcError(ErrorCode.BAD_STATE, "File is too large to decode.")
    try:
        text = data.decode(encoding)
    except (UnicodeDecodeError, LookupError):
        text = data.decode(encoding if _known(encoding) else "utf-8", "replace")
    return text.removeprefix("\ufeff")


def _known(encoding: str) -> bool:
    try:
        codecs.lookup(encoding)
        return True
    except LookupError:
        return False


def text_diff(old: bytes | None, new: bytes | None, f: dict, encoding: str) -> str:
    """A unified diff of both sides decoded with `encoding`, shaped like git's so the same
    viewer, line numbers and line notes work on it."""
    path, old_path = f["path"], f.get("old_path") or f["path"]
    a = decode(old, encoding).splitlines(keepends=True)
    b = decode(new, encoding).splitlines(keepends=True)
    lines = list(
        difflib.unified_diff(
            a,
            b,
            "/dev/null" if old is None else "a/" + old_path,
            "/dev/null" if new is None else "b/" + path,
            n=3,
        )
    )
    out = [f"diff --git a/{old_path} b/{path}\n"]
    for line in lines:
        out.append(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n")
    return "".join(out)


async def inspect(wt, view: dict, f: dict, patch: str, encoding: str) -> dict:
    """Extra fields for workspace.source diff: `binary` facts and, where the content is text in
    another encoding, a decoded `patch`. Empty when git's own patch already reads well."""
    chosen = (encoding or "auto").strip().lower()
    if chosen not in ("auto", *ENCODINGS):
        raise RpcError(ErrorCode.INVALID_PARAMS, "Unknown encoding")
    unreadable = "\nBinary files " in "\n" + patch or "\ufffd" in patch
    if chosen in ("auto", "utf-8") and not unreadable:
        return {}
    old, new = await sides(wt, view, f)
    present = new if new is not None else old
    if present is None:
        return {}
    images = [image_info(old, f["path"]), image_info(new, f["path"])]
    if any(images):
        return dict(binary=dict(kind="image", old=images[0], new=images[1]))
    if chosen == "auto":
        found = detect(present)
        if not found or (old is not None and not detect(old)):
            sizes = [None if side is None else dict(bytes=len(side)) for side in (old, new)]
            return dict(binary=dict(kind="binary", old=sizes[0], new=sizes[1]))
        chosen = found
    if max(len(old or b""), len(new or b"")) > BLOB_LIMIT:
        raise RpcError(ErrorCode.BAD_STATE, "File is too large to decode.")
    text = await asyncio.to_thread(text_diff, old, new, f, chosen)
    return dict(patch=text, encoding=chosen, decoded=True)
