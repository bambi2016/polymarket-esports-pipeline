#!/usr/bin/env python3
"""Release physical blocks for SQLite freelist leaf pages on macOS/APFS."""

import argparse
import fcntl
import os
import sqlite3
import struct
import sys
from pathlib import Path
from typing import Iterator, Tuple


PROJECT_ROOT = Path(__file__).resolve().parents[1]
F_PUNCHHOLE = 99


def _bit_is_set(bits: bytearray, page_number: int) -> bool:
    index = page_number - 1
    return bool(bits[index >> 3] & (1 << (index & 7)))


def _set_bit(bits: bytearray, page_number: int) -> None:
    index = page_number - 1
    bits[index >> 3] |= 1 << (index & 7)


def _read_page(file_obj, page_number: int, page_size: int) -> bytes:
    file_obj.seek((page_number - 1) * page_size)
    data = file_obj.read(page_size)
    if len(data) != page_size:
        raise RuntimeError(f"SQLite page {page_number} is incomplete")
    return data


def _freelist_leaf_bits(file_obj) -> Tuple[int, int, int, bytearray, int]:
    header = _read_page(file_obj, 1, 4096)[:100]
    if header[:16] != b"SQLite format 3\x00":
        raise RuntimeError("Not a SQLite 3 database")
    encoded_page_size = struct.unpack(">H", header[16:18])[0]
    page_size = 65536 if encoded_page_size == 1 else encoded_page_size
    if page_size != 4096:
        header = _read_page(file_obj, 1, page_size)[:100]
    reserved_bytes = header[20]
    page_count = struct.unpack(">I", header[28:32])[0]
    first_trunk = struct.unpack(">I", header[32:36])[0]
    freelist_count = struct.unpack(">I", header[36:40])[0]
    file_size = os.fstat(file_obj.fileno()).st_size
    if file_size != page_count * page_size:
        raise RuntimeError(
            f"File size/header mismatch: {file_size} != {page_count} * {page_size}"
        )

    trunk_pages = []
    trunk = first_trunk
    while trunk:
        if trunk < 2 or trunk > page_count or trunk in trunk_pages:
            raise RuntimeError(f"Invalid freelist trunk page: {trunk}")
        trunk_pages.append(trunk)
        page = _read_page(file_obj, trunk, page_size)
        trunk = struct.unpack(">I", page[:4])[0]

    trunk_set = set(trunk_pages)
    free_leaf_bits = bytearray((page_count + 7) // 8)
    leaf_count = 0
    max_leaf_pointers = (page_size - reserved_bytes - 8) // 4
    for trunk in trunk_pages:
        page = _read_page(file_obj, trunk, page_size)
        pointer_count = struct.unpack(">I", page[4:8])[0]
        if pointer_count > max_leaf_pointers:
            raise RuntimeError(
                f"Freelist trunk {trunk} has {pointer_count} leaf pointers; "
                f"maximum is {max_leaf_pointers}"
            )
        for index in range(pointer_count):
            start = 8 + index * 4
            leaf = struct.unpack(">I", page[start:start + 4])[0]
            if leaf < 2 or leaf > page_count or leaf in trunk_set:
                raise RuntimeError(f"Invalid freelist leaf page: {leaf}")
            if _bit_is_set(free_leaf_bits, leaf):
                raise RuntimeError(f"Duplicate freelist leaf page: {leaf}")
            _set_bit(free_leaf_bits, leaf)
            leaf_count += 1

    parsed_count = len(trunk_pages) + leaf_count
    if parsed_count != freelist_count:
        raise RuntimeError(
            f"Freelist count mismatch: parsed {parsed_count}, header {freelist_count}"
        )
    return page_size, page_count, freelist_count, free_leaf_bits, len(trunk_pages)


def _leaf_ranges(bits: bytearray, page_count: int) -> Iterator[Tuple[int, int]]:
    page = 1
    while page <= page_count:
        if not _bit_is_set(bits, page):
            page += 1
            continue
        start = page
        page += 1
        while page <= page_count and _bit_is_set(bits, page):
            page += 1
        yield start, page - start


def main() -> int:
    parser = argparse.ArgumentParser(
        description="在 macOS/APFS 上释放 SQLite 空闲叶子页的物理磁盘块。",
    )
    parser.add_argument(
        "--db",
        default=str(PROJECT_ROOT / "data" / "polymarket_esports.db"),
        help="SQLite 数据库路径",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="实际释放物理块；默认只读分析",
    )
    args = parser.parse_args()

    if sys.platform != "darwin":
        raise RuntimeError("F_PUNCHHOLE cleanup is only supported on macOS")

    db_path = str(Path(args.db).resolve())
    connection = sqlite3.connect(db_path, timeout=60.0, isolation_level=None)
    connection.execute("PRAGMA busy_timeout = 60000")
    connection.execute("PRAGMA locking_mode = EXCLUSIVE")
    connection.execute("BEGIN EXCLUSIVE")
    file_obj = None
    try:
        file_obj = open(db_path, "r+b", buffering=0)
        before = os.fstat(file_obj.fileno())
        page_size, page_count, freelist_count, leaf_bits, trunk_count = (
            _freelist_leaf_bits(file_obj)
        )
        if page_size % before.st_blksize:
            raise RuntimeError(
                f"SQLite page size {page_size} is not aligned to filesystem block "
                f"size {before.st_blksize}"
            )
        range_count = sum(1 for _ in _leaf_ranges(leaf_bits, page_count))
        leaf_pages = freelist_count - trunk_count
        releasable_bytes = leaf_pages * page_size
        print(
            f"page_size={page_size} page_count={page_count} "
            f"freelist_pages={freelist_count} trunk_pages={trunk_count} "
            f"leaf_pages={leaf_pages} ranges={range_count} "
            f"releasable_bytes={releasable_bytes}",
            flush=True,
        )
        if not args.execute:
            connection.rollback()
            return 0

        for index, (start_page, page_length) in enumerate(
            _leaf_ranges(leaf_bits, page_count),
            start=1,
        ):
            offset = (start_page - 1) * page_size
            length = page_length * page_size
            request = struct.pack("@IIqq", 0, 0, offset, length)
            fcntl.fcntl(file_obj.fileno(), F_PUNCHHOLE, request)
            if index % 10000 == 0:
                print(f"released_ranges={index}/{range_count}", flush=True)
        os.fsync(file_obj.fileno())
        connection.commit()
        after = os.fstat(file_obj.fileno())
        print(
            f"allocated_bytes_before={before.st_blocks * 512} "
            f"allocated_bytes_after={after.st_blocks * 512} "
            f"released_bytes={(before.st_blocks - after.st_blocks) * 512}",
            flush=True,
        )
    except Exception:
        connection.rollback()
        raise
    finally:
        connection.close()
        if file_obj is not None:
            file_obj.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
