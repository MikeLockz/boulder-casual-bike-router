"""Zero-dependency stdlib-only PMTiles v3 reader (mmap + struct + gzip + zlib).

Implements the Protomaps PMTiles v3 binary archive specification for serving
pre-tiled vector tiles directly from Flask without external PyPI packages.
"""

from dataclasses import dataclass
import gzip
import hashlib
import json
import mmap
import os
import struct
import threading
import zlib

PMTILES_MAGIC = b"PMTiles"
PMTILES_SPEC_VERSION = 3
PMTILES_HEADER_SIZE = 127

COMPRESSION_UNKNOWN = 0
COMPRESSION_NONE = 1
COMPRESSION_GZIP = 2
COMPRESSION_BROTLI = 3
COMPRESSION_ZSTD = 4

TILE_TYPE_UNKNOWN = 0
TILE_TYPE_MVT = 1
TILE_TYPE_PNG = 2
TILE_TYPE_JPEG = 3
TILE_TYPE_WEBP = 4
TILE_TYPE_AVIF = 5

MAX_DIRECTORY_DEPTH = 4


@dataclass(frozen=True)
class PMTilesHeader:
    spec_version: int
    root_dir_offset: int
    root_dir_bytes: int
    json_metadata_offset: int
    json_metadata_bytes: int
    leaf_dirs_offset: int
    leaf_dirs_bytes: int
    tile_data_offset: int
    tile_data_bytes: int
    addressed_tiles_count: int
    tile_entries_count: int
    tile_contents_count: int
    clustered: bool
    internal_compression: int
    tile_compression: int
    tile_type: int
    min_zoom: int
    max_zoom: int
    min_lon: float
    min_lat: float
    max_lon: float
    max_lat: float
    center_zoom: int
    center_lon: float
    center_lat: float


@dataclass(frozen=True)
class DirectoryEntry:
    tile_id: int
    offset: int
    length: int
    run_length: int


def _rotate_hilbert(n, x, y, rx, ry):
    if ry == 0:
        if rx == 1:
            x = n - 1 - x
            y = n - 1 - y
        return y, x
    return x, y


def zxy_to_tileid(z, x, y):
    """Convert Web Mercator (z, x, y) tile coordinates to a PMTiles v3 Hilbert TileID."""
    if not isinstance(z, int) or not isinstance(x, int) or not isinstance(y, int):
        raise ValueError("Tile coordinates must be integers")
    if z < 0 or z > 26:
        raise ValueError(f"Zoom out of range: {z}")
    dim = 1 << z
    if x < 0 or y < 0 or x >= dim or y >= dim:
        raise ValueError(f"Tile ({z}, {x}, {y}) out of range")
    if z == 0:
        return 0

    acc = ((1 << (2 * z)) - 1) // 3
    tx = x
    ty = y
    d = 0
    s = dim >> 1
    while s > 0:
        rx = 1 if (tx & s) > 0 else 0
        ry = 1 if (ty & s) > 0 else 0
        d += s * s * ((3 * rx) ^ ry)
        tx, ty = _rotate_hilbert(dim, tx, ty, rx, ry)
        s >>= 1
    return acc + d


def _read_varint(buf, pos):
    result = 0
    shift = 0
    buf_len = len(buf)
    while pos < buf_len:
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if (byte & 0x80) == 0:
            return result, pos
        shift += 7
        if shift > 63:
            raise ValueError("PMTiles varint overflow")
    raise ValueError("Unexpected EOF while reading PMTiles varint")


def _decompress_internal(raw_bytes, compression):
    if compression in (COMPRESSION_NONE, COMPRESSION_UNKNOWN):
        return raw_bytes
    if compression == COMPRESSION_GZIP:
        return gzip.decompress(raw_bytes)
    raise ValueError(f"Unsupported PMTiles internal compression: {compression}")


def parse_header(header_bytes):
    """Parse a 127-byte PMTiles v3 header."""
    if len(header_bytes) < PMTILES_HEADER_SIZE:
        raise ValueError("File too short to be a valid PMTiles v3 archive")
    if header_bytes[:7] != PMTILES_MAGIC:
        raise ValueError("Invalid PMTiles magic bytes")
    spec_version = header_bytes[7]
    if spec_version != PMTILES_SPEC_VERSION:
        raise ValueError(f"Unsupported PMTiles spec version: {spec_version}")

    (
        root_dir_offset,
        root_dir_bytes,
        json_metadata_offset,
        json_metadata_bytes,
        leaf_dirs_offset,
        leaf_dirs_bytes,
        tile_data_offset,
        tile_data_bytes,
        addressed_tiles_count,
        tile_entries_count,
        tile_contents_count,
        clustered,
        internal_compression,
        tile_compression,
        tile_type,
        min_zoom,
        max_zoom,
        min_lon_e7,
        min_lat_e7,
        max_lon_e7,
        max_lat_e7,
        center_zoom,
        center_lon_e7,
        center_lat_e7,
    ) = struct.unpack("<11Q6B4iB2i", header_bytes[8:PMTILES_HEADER_SIZE])

    return PMTilesHeader(
        spec_version=spec_version,
        root_dir_offset=root_dir_offset,
        root_dir_bytes=root_dir_bytes,
        json_metadata_offset=json_metadata_offset,
        json_metadata_bytes=json_metadata_bytes,
        leaf_dirs_offset=leaf_dirs_offset,
        leaf_dirs_bytes=leaf_dirs_bytes,
        tile_data_offset=tile_data_offset,
        tile_data_bytes=tile_data_bytes,
        addressed_tiles_count=addressed_tiles_count,
        tile_entries_count=tile_entries_count,
        tile_contents_count=tile_contents_count,
        clustered=bool(clustered),
        internal_compression=internal_compression,
        tile_compression=tile_compression,
        tile_type=tile_type,
        min_zoom=min_zoom,
        max_zoom=max_zoom,
        min_lon=min_lon_e7 / 1e7,
        min_lat=min_lat_e7 / 1e7,
        max_lon=max_lon_e7 / 1e7,
        max_lat=max_lat_e7 / 1e7,
        center_zoom=center_zoom,
        center_lon=center_lon_e7 / 1e7,
        center_lat=center_lat_e7 / 1e7,
    )


def decode_directory(dir_bytes):
    """Decode a decompressed PMTiles v3 directory into a list of DirectoryEntry."""
    if not dir_bytes:
        return []
    pos = 0
    num_entries, pos = _read_varint(dir_bytes, pos)
    if num_entries == 0:
        return []

    tile_ids = [0] * num_entries
    last_id = 0
    for i in range(num_entries):
        delta, pos = _read_varint(dir_bytes, pos)
        last_id += delta
        tile_ids[i] = last_id

    run_lengths = [0] * num_entries
    for i in range(num_entries):
        run_lengths[i], pos = _read_varint(dir_bytes, pos)

    lengths = [0] * num_entries
    for i in range(num_entries):
        lengths[i], pos = _read_varint(dir_bytes, pos)

    entries = []
    for i in range(num_entries):
        raw_offset, pos = _read_varint(dir_bytes, pos)
        if i > 0 and raw_offset == 0:
            prev = entries[i - 1]
            offset = prev.offset + prev.length
        else:
            offset = raw_offset - 1
        entries.append(
            DirectoryEntry(
                tile_id=tile_ids[i],
                offset=offset,
                length=lengths[i],
                run_length=run_lengths[i],
            )
        )
    return entries


def find_directory_entry(entries, tile_id):
    """Binary search for the directory entry matching tile_id, or None."""
    if not entries:
        return None
    lo = 0
    hi = len(entries) - 1
    while lo <= hi:
        mid = (lo + hi) >> 1
        mid_id = entries[mid].tile_id
        if tile_id < mid_id:
            hi = mid - 1
        elif tile_id > mid_id:
            lo = mid + 1
        else:
            return entries[mid]

    # hi is the largest index with entries[hi].tile_id < tile_id
    if hi >= 0:
        candidate = entries[hi]
        if candidate.run_length == 0:
            return candidate
        if tile_id - candidate.tile_id < candidate.run_length:
            return candidate
    return None


class PMTilesReader:
    """Thread-safe, read-only memory-mapped PMTiles v3 reader."""

    def __init__(self, path):
        self.path = os.path.abspath(path)
        self._lock = threading.RLock()
        self._file = open(self.path, "rb")
        try:
            self._file_size = os.fstat(self._file.fileno()).st_size
            if self._file_size < PMTILES_HEADER_SIZE:
                raise ValueError(f"PMTiles file too small ({self._file_size} bytes): {self.path}")
            self._mmap = mmap.mmap(self._file.fileno(), 0, access=mmap.ACCESS_READ)
            self.header = parse_header(self._mmap[:PMTILES_HEADER_SIZE])
            self._root_entries = self._load_directory(
                self.header.root_dir_offset, self.header.root_dir_bytes
            )
            self._leaf_cache = {}
            self.metadata = self._load_metadata()
            self.sha256 = self._compute_sha256()
        except Exception:
            self.close()
            raise

    def _compute_sha256(self):
        digest = hashlib.sha256()
        mv = memoryview(self._mmap)
        chunk_size = 1024 * 1024
        for offset in range(0, self._file_size, chunk_size):
            digest.update(mv[offset : offset + chunk_size])
        mv.release()
        return digest.hexdigest()

    def _slice(self, offset, length):
        end = offset + length
        if offset < 0 or length < 0 or end > self._file_size:
            raise ValueError(f"PMTiles slice out of bounds: offset={offset}, length={length}")
        return bytes(self._mmap[offset:end])

    def _load_directory(self, offset, length):
        if length == 0:
            return []
        raw = self._slice(offset, length)
        decompressed = _decompress_internal(raw, self.header.internal_compression)
        return decode_directory(decompressed)

    def _load_metadata(self):
        if self.header.json_metadata_bytes == 0:
            return {}
        raw = self._slice(self.header.json_metadata_offset, self.header.json_metadata_bytes)
        decompressed = _decompress_internal(raw, self.header.internal_compression)
        if not decompressed:
            return {}
        return json.loads(decompressed.decode("utf-8"))

    def get_tile(self, z, x, y):
        """Return raw tile payload bytes for (z, x, y), or None if empty."""
        try:
            tile_id = zxy_to_tileid(z, x, y)
        except ValueError:
            return None

        with self._lock:
            if self._mmap is None:
                return None
            entries = self._root_entries
            for _ in range(MAX_DIRECTORY_DEPTH):
                entry = find_directory_entry(entries, tile_id)
                if entry is None:
                    return None
                if entry.run_length > 0:
                    return self._slice(self.header.tile_data_offset + entry.offset, entry.length)
                # Leaf directory
                cache_key = (entry.offset, entry.length)
                leaf = self._leaf_cache.get(cache_key)
                if leaf is None:
                    leaf = self._load_directory(
                        self.header.leaf_dirs_offset + entry.offset,
                        entry.length,
                    )
                    if len(self._leaf_cache) > 256:
                        self._leaf_cache.clear()
                    self._leaf_cache[cache_key] = leaf
                entries = leaf
        return None

    def get_tile_gzipped(self, z, x, y):
        """Return gzip-compressed tile bytes for (z, x, y), or None if empty."""
        payload = self.get_tile(z, x, y)
        if payload is None:
            return None
        if self.header.tile_compression == COMPRESSION_GZIP:
            return payload
        if self.header.tile_compression in (COMPRESSION_NONE, COMPRESSION_UNKNOWN):
            return gzip.compress(payload, compresslevel=6)
        # Fallback: try raw zlib unwrap if somehow raw deflate, otherwise raise
        raise ValueError(f"Unsupported PMTiles tile compression: {self.header.tile_compression}")

    def close(self):
        with self._lock:
            if getattr(self, "_mmap", None) is not None:
                try:
                    self._mmap.close()
                finally:
                    self._mmap = None
            if getattr(self, "_file", None) is not None:
                try:
                    self._file.close()
                finally:
                    self._file = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()
        return False
