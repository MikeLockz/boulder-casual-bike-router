/**
 * Zero-dependency PMTiles v3 binary reader for Cloudflare Workers + R2.
 *
 * Mirrors backend/pmtiles_reader.py with BigInt-safe Hilbert tile IDs,
 * varint directory decoding, and HTTP Range reads against an R2 bucket.
 */

export const PMTILES_HEADER_SIZE = 127;
export const PMTILES_SPEC_VERSION = 3;

export const COMPRESSION_UNKNOWN = 0;
export const COMPRESSION_NONE = 1;
export const COMPRESSION_GZIP = 2;

export const TILE_TYPE_MVT = 1;
const MAX_DIRECTORY_DEPTH = 4;

function rotateHilbert(n, x, y, rx, ry) {
  if (ry === 0n) {
    if (rx === 1n) {
      x = n - 1n - x;
      y = n - 1n - y;
    }
    return [y, x];
  }
  return [x, y];
}

/**
 * Convert Web Mercator (z, x, y) coordinates to a PMTiles v3 Hilbert TileID (BigInt).
 */
export function zxyToTileId(z, x, y) {
  if (!Number.isInteger(z) || !Number.isInteger(x) || !Number.isInteger(y)) {
    throw new Error("Tile coordinates must be integers");
  }
  if (z < 0 || z > 26) {
    throw new Error(`Zoom out of range: ${z}`);
  }
  const dim = 1n << BigInt(z);
  const bx = BigInt(x);
  const by = BigInt(y);
  if (bx < 0n || by < 0n || bx >= dim || by >= dim) {
    throw new Error(`Tile (${z}, ${x}, ${y}) out of range`);
  }
  if (z === 0) return 0n;

  const acc = ((1n << BigInt(2 * z)) - 1n) / 3n;
  let tx = bx;
  let ty = by;
  let d = 0n;
  let s = dim >> 1n;
  while (s > 0n) {
    const rx = (tx & s) > 0n ? 1n : 0n;
    const ry = (ty & s) > 0n ? 1n : 0n;
    d += s * s * ((3n * rx) ^ ry);
    [tx, ty] = rotateHilbert(dim, tx, ty, rx, ry);
    s >>= 1n;
  }
  return acc + d;
}

function readVarintBigInt(buf, state) {
  let result = 0n;
  let shift = 0n;
  while (state.pos < buf.length) {
    const byte = buf[state.pos++];
    result |= BigInt(byte & 0x7f) << shift;
    if ((byte & 0x80) === 0) {
      return result;
    }
    shift += 7n;
    if (shift > 63n) {
      throw new Error("PMTiles varint overflow");
    }
  }
  throw new Error("Unexpected EOF while reading PMTiles varint");
}

function readVarintNumber(buf, state) {
  return Number(readVarintBigInt(buf, state));
}

export async function gunzipBytes(bytes) {
  const ds = new DecompressionStream("gzip");
  const writer = ds.writable.getWriter();
  writer.write(bytes);
  writer.close();
  const out = await new Response(ds.readable).arrayBuffer();
  return new Uint8Array(out);
}

export async function gzipBytes(bytes) {
  const cs = new CompressionStream("gzip");
  const writer = cs.writable.getWriter();
  writer.write(bytes);
  writer.close();
  const out = await new Response(cs.readable).arrayBuffer();
  return new Uint8Array(out);
}

async function decompressInternal(rawBytes, compression) {
  if (compression === COMPRESSION_NONE || compression === COMPRESSION_UNKNOWN) {
    return rawBytes;
  }
  if (compression === COMPRESSION_GZIP) {
    return gunzipBytes(rawBytes);
  }
  throw new Error(`Unsupported PMTiles internal compression: ${compression}`);
}

export function parseHeader(headerBytes) {
  if (!headerBytes || headerBytes.length < PMTILES_HEADER_SIZE) {
    throw new Error("File too short to be a valid PMTiles v3 archive");
  }
  const magic = String.fromCharCode(...headerBytes.subarray(0, 7));
  if (magic !== "PMTiles") {
    throw new Error("Invalid PMTiles magic bytes");
  }
  const specVersion = headerBytes[7];
  if (specVersion !== PMTILES_SPEC_VERSION) {
    throw new Error(`Unsupported PMTiles spec version: ${specVersion}`);
  }

  const dv = new DataView(headerBytes.buffer, headerBytes.byteOffset, headerBytes.byteLength);
  const u64 = (off) => Number(dv.getBigUint64(off, true));
  const u8 = (off) => dv.getUint8(off);
  const i32 = (off) => dv.getInt32(off, true);

  return {
    specVersion,
    rootDirOffset: u64(8),
    rootDirBytes: u64(16),
    jsonMetadataOffset: u64(24),
    jsonMetadataBytes: u64(32),
    leafDirsOffset: u64(40),
    leafDirsBytes: u64(48),
    tileDataOffset: u64(56),
    tileDataBytes: u64(64),
    addressedTilesCount: u64(72),
    tileEntriesCount: u64(80),
    tileContentsCount: u64(88),
    clustered: u8(96) !== 0,
    internalCompression: u8(97),
    tileCompression: u8(98),
    tileType: u8(99),
    minZoom: u8(100),
    maxZoom: u8(101),
    minLon: i32(102) / 1e7,
    minLat: i32(106) / 1e7,
    maxLon: i32(110) / 1e7,
    maxLat: i32(114) / 1e7,
    centerZoom: u8(118),
    centerLon: i32(119) / 1e7,
    centerLat: i32(123) / 1e7,
  };
}

export function decodeDirectory(dirBytes) {
  if (!dirBytes || dirBytes.length === 0) return [];
  const state = { pos: 0 };
  const numEntries = readVarintNumber(dirBytes, state);
  if (numEntries === 0) return [];

  const tileIds = new Array(numEntries);
  let lastId = 0n;
  for (let i = 0; i < numEntries; i++) {
    lastId += readVarintBigInt(dirBytes, state);
    tileIds[i] = lastId;
  }

  const runLengths = new Array(numEntries);
  for (let i = 0; i < numEntries; i++) {
    runLengths[i] = readVarintNumber(dirBytes, state);
  }

  const lengths = new Array(numEntries);
  for (let i = 0; i < numEntries; i++) {
    lengths[i] = readVarintNumber(dirBytes, state);
  }

  const entries = new Array(numEntries);
  for (let i = 0; i < numEntries; i++) {
    const rawOffset = readVarintNumber(dirBytes, state);
    let offset;
    if (i > 0 && rawOffset === 0) {
      const prev = entries[i - 1];
      offset = prev.offset + prev.length;
    } else {
      offset = rawOffset - 1;
    }
    entries[i] = {
      tileId: tileIds[i],
      offset,
      length: lengths[i],
      runLength: runLengths[i],
    };
  }
  return entries;
}

export function findDirectoryEntry(entries, tileId) {
  if (!entries || entries.length === 0) return null;
  let lo = 0;
  let hi = entries.length - 1;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    const midId = entries[mid].tileId;
    if (tileId < midId) {
      hi = mid - 1;
    } else if (tileId > midId) {
      lo = mid + 1;
    } else {
      return entries[mid];
    }
  }
  if (hi >= 0) {
    const candidate = entries[hi];
    if (candidate.runLength === 0) return candidate;
    if (tileId - candidate.tileId < BigInt(candidate.runLength)) {
      return candidate;
    }
  }
  return null;
}

/**
 * R2-backed PMTiles v3 archive reader with in-isolate header/root/leaf caching.
 */
export class R2PMTilesArchive {
  constructor(bucket, objectKey) {
    this.bucket = bucket;
    this.objectKey = objectKey;
    this._header = null;
    this._rootEntries = null;
    this._metadata = null;
    this._leafCache = new Map();
  }

  async _readRange(offset, length) {
    if (length === 0) return new Uint8Array(0);
    const obj = await this.bucket.get(this.objectKey, {
      range: { offset, length },
    });
    if (!obj) return null;
    const buf = await obj.arrayBuffer();
    return new Uint8Array(buf);
  }

  async init() {
    if (this._header && this._rootEntries) return true;
    // Fetch header + typical root directory in a single 16 KiB range read.
    const initial = await this._readRange(0, 16384);
    if (!initial || initial.length < PMTILES_HEADER_SIZE) {
      return false;
    }
    const header = parseHeader(initial.subarray(0, PMTILES_HEADER_SIZE));
    const rootEnd = header.rootDirOffset + header.rootDirBytes;
    let rootRaw;
    if (rootEnd <= initial.length) {
      rootRaw = initial.subarray(header.rootDirOffset, rootEnd);
    } else {
      rootRaw = await this._readRange(header.rootDirOffset, header.rootDirBytes);
    }
    if (!rootRaw) return false;
    const rootDecompressed = await decompressInternal(rootRaw, header.internalCompression);
    this._header = header;
    this._rootEntries = decodeDirectory(rootDecompressed);
    return true;
  }

  async getHeader() {
    const ok = await this.init();
    return ok ? this._header : null;
  }

  async getMetadata() {
    const ok = await this.init();
    if (!ok) return null;
    if (this._metadata !== null) return this._metadata;
    if (this._header.jsonMetadataBytes === 0) {
      this._metadata = {};
      return this._metadata;
    }
    const raw = await this._readRange(
      this._header.jsonMetadataOffset,
      this._header.jsonMetadataBytes,
    );
    if (!raw) {
      this._metadata = {};
      return this._metadata;
    }
    const decompressed = await decompressInternal(raw, this._header.internalCompression);
    this._metadata = decompressed.length
      ? JSON.parse(new TextDecoder().decode(decompressed))
      : {};
    return this._metadata;
  }

  async getTileUncompressed(z, x, y) {
    const gzipped = await this.getTileGzipped(z, x, y);
    if (!gzipped) return null;
    if (gzipped.length >= 2 && gzipped[0] === 0x1f && gzipped[1] === 0x8b) {
      return gunzipBytes(gzipped);
    }
    return gzipped;
  }

  async getTileGzipped(z, x, y) {
    let tileId;
    try {
      tileId = zxyToTileId(z, x, y);
    } catch {
      return null;
    }
    const ok = await this.init();
    if (!ok) return null;

    let entries = this._rootEntries;
    for (let depth = 0; depth < MAX_DIRECTORY_DEPTH; depth++) {
      const entry = findDirectoryEntry(entries, tileId);
      if (!entry) return null;

      if (entry.runLength > 0) {
        const payload = await this._readRange(
          this._header.tileDataOffset + entry.offset,
          entry.length,
        );
        if (!payload) return null;
        if (this._header.tileCompression === COMPRESSION_GZIP) {
          return payload;
        }
        if (
          this._header.tileCompression === COMPRESSION_NONE ||
          this._header.tileCompression === COMPRESSION_UNKNOWN
        ) {
          return gzipBytes(payload);
        }
        throw new Error(`Unsupported PMTiles tile compression: ${this._header.tileCompression}`);
      }

      const leafKey = `${entry.offset}:${entry.length}`;
      let leaf = this._leafCache.get(leafKey);
      if (!leaf) {
        const leafRaw = await this._readRange(
          this._header.leafDirsOffset + entry.offset,
          entry.length,
        );
        if (!leafRaw) return null;
        const leafDecompressed = await decompressInternal(
          leafRaw,
          this._header.internalCompression,
        );
        leaf = decodeDirectory(leafDecompressed);
        if (this._leafCache.size > 128) {
          this._leafCache.clear();
        }
        this._leafCache.set(leafKey, leaf);
      }
      entries = leaf;
    }
    return null;
  }
}
