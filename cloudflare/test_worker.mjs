import test from "node:test";
import assert from "node:assert/strict";
import { gzipSync } from "node:zlib";

import worker, { resetIsolateCaches, etagMatches } from "./src/index.js";
import {
  PMTILES_HEADER_SIZE,
  COMPRESSION_GZIP,
  TILE_TYPE_MVT,
  zxyToTileId,
  parseHeader,
  decodeDirectory,
} from "./src/pmtiles.js";

function encodeVarint(val) {
  let n = BigInt(val);
  const out = [];
  while (true) {
    let byte = Number(n & 0x7fn);
    n >>= 7n;
    if (n > 0n) {
      out.push(byte | 0x80);
    } else {
      out.push(byte);
      break;
    }
  }
  return out;
}

/**
 * Build a minimal valid PMTiles v3 binary archive with a single gzipped MVT tile at (12, 850, 1551).
 */
function buildSyntheticPMTiles() {
  const tileId = zxyToTileId(12, 850, 1551);
  const tilePayload = gzipSync(Buffer.from("synthetic-mvt-boulder-tile"));

  const dirBytes = Uint8Array.from([
    ...encodeVarint(1), // numEntries = 1
    ...encodeVarint(tileId), // delta tileId
    ...encodeVarint(1), // runLength = 1
    ...encodeVarint(tilePayload.length), // length
    ...encodeVarint(1), // rawOffset = offset + 1 (offset = 0)
  ]);
  const rootDirGz = gzipSync(dirBytes);

  const metadata = {
    vector_layers: [
      {
        id: "bike_routes",
        minzoom: 8,
        maxzoom: 14,
        fields: { route_category: "String", FACILITYTYPE: "String", name: "String" },
      },
    ],
  };
  const metaGz = gzipSync(Buffer.from(JSON.stringify(metadata)));

  const rootDirOffset = PMTILES_HEADER_SIZE;
  const jsonMetadataOffset = rootDirOffset + rootDirGz.length;
  const leafDirsOffset = jsonMetadataOffset + metaGz.length;
  const tileDataOffset = leafDirsOffset;

  const header = Buffer.alloc(PMTILES_HEADER_SIZE);
  header.write("PMTiles", 0, "ascii");
  header[7] = 3;
  header.writeBigUInt64LE(BigInt(rootDirOffset), 8);
  header.writeBigUInt64LE(BigInt(rootDirGz.length), 16);
  header.writeBigUInt64LE(BigInt(jsonMetadataOffset), 24);
  header.writeBigUInt64LE(BigInt(metaGz.length), 32);
  header.writeBigUInt64LE(BigInt(leafDirsOffset), 40);
  header.writeBigUInt64LE(0n, 48);
  header.writeBigUInt64LE(BigInt(tileDataOffset), 56);
  header.writeBigUInt64LE(BigInt(tilePayload.length), 64);
  header.writeBigUInt64LE(1n, 72);
  header.writeBigUInt64LE(1n, 80);
  header.writeBigUInt64LE(1n, 88);
  header[96] = 1; // clustered
  header[97] = COMPRESSION_GZIP;
  header[98] = COMPRESSION_GZIP;
  header[99] = TILE_TYPE_MVT;
  header[100] = 8; // minZoom
  header[101] = 14; // maxZoom
  header.writeInt32LE(Math.round(-105.3 * 1e7), 102);
  header.writeInt32LE(Math.round(39.85 * 1e7), 106);
  header.writeInt32LE(Math.round(-104.98 * 1e7), 110);
  header.writeInt32LE(Math.round(40.105 * 1e7), 114);
  header[118] = 11;
  header.writeInt32LE(Math.round(-105.14 * 1e7), 119);
  header.writeInt32LE(Math.round(39.98 * 1e7), 123);

  return {
    bytes: new Uint8Array(Buffer.concat([header, rootDirGz, metaGz, tilePayload])),
    tilePayload: new Uint8Array(tilePayload),
  };
}

function createMockR2(initialObjects = {}) {
  const store = new Map(Object.entries(initialObjects));
  let rangeReads = 0;
  return {
    get rangeReads() {
      return rangeReads;
    },
    async get(key, options) {
      const data = store.get(key);
      if (!data) return null;
      let slice = data;
      if (options?.range) {
        rangeReads += 1;
        const start = options.range.offset ?? 0;
        const end =
          options.range.length !== undefined ? start + options.range.length : data.byteLength;
        slice = data.subarray(start, Math.min(end, data.byteLength));
      }
      return {
        async arrayBuffer() {
          return slice.buffer.slice(slice.byteOffset, slice.byteOffset + slice.byteLength);
        },
        async json() {
          return JSON.parse(new TextDecoder().decode(slice));
        },
      };
    },
  };
}

test("zxyToTileId matches PMTiles v3 Hilbert curve values", () => {
  assert.equal(zxyToTileId(0, 0, 0), 0n);
  assert.equal(zxyToTileId(1, 0, 0), 1n);
  assert.equal(zxyToTileId(1, 0, 1), 2n);
  assert.equal(zxyToTileId(1, 1, 1), 3n);
  assert.equal(zxyToTileId(1, 1, 0), 4n);
  // High zoom > 15 verifies BigInt avoids 32-bit shift overflow
  assert.ok(zxyToTileId(18, 54400, 99264) > 0n);
  assert.throws(() => zxyToTileId(1, 2, 0));
});

test("synthetic PMTiles v3 header and directory decode cleanly", () => {
  const { bytes } = buildSyntheticPMTiles();
  const header = parseHeader(bytes.subarray(0, PMTILES_HEADER_SIZE));
  assert.equal(header.specVersion, 3);
  assert.equal(header.minZoom, 8);
  assert.equal(header.maxZoom, 14);
  assert.equal(header.tileType, TILE_TYPE_MVT);
  assert.equal(decodeDirectory(new Uint8Array(0)).length, 0);
});

test("etagMatches handles weak ETags and wildcards", () => {
  assert.equal(etagMatches('W/"abc"', '"abc"'), true);
  assert.equal(etagMatches("*", '"abc"'), true);
  assert.equal(etagMatches('"other"', '"abc"'), false);
});

test("map styles, tilejson, vector tiles, health, and fail-closed paths", async () => {
  resetIsolateCaches();
  const version = "br-9a4756e9e3";
  const { bytes, tilePayload } = buildSyntheticPMTiles();
  const r2 = createMockR2({
    [`bike-routes/${version}.pmtiles`]: bytes,
    "bike-routes/active.json": new TextEncoder().encode(JSON.stringify({ version })),
  });
  const env = {
    BIKE_TILES: r2,
    ACTIVE_TILE_VERSION: version,
    BASEMAP_TILEJSON_URL: "https://tiles.openfreemap.org/planet",
    PUBLIC_ORIGIN: "https://bike.lockdev.com",
    ASSETS: {
      async fetch(req) {
        return new Response("<html>ok</html>", {
          status: 200,
          headers: { "Content-Type": "text/html" },
        });
      },
    },
  };

  // 1. Canonical dark & daylight styles
  for (const theme of ["dark", "daylight"]) {
    const resp = await worker.fetch(new Request(`https://bike.lockdev.com/map-styles/${theme}.json`), env);
    assert.equal(resp.status, 200);
    assert.equal(resp.headers.get("X-Bike-Edge"), "cloudflare-worker");
    assert.ok((resp.headers.get("Cache-Control") || "").includes("stale-while-revalidate"));
    const style = await resp.json();
    assert.equal(style.version, 8);
    assert.equal(
      style.sources["bike-routes"].url,
      `https://bike.lockdev.com/tiles/${version}/bike-routes/tilejson.json?fmt=mvt`,
    );
    assert.equal(style.sources.openmaptiles.url, "https://tiles.openfreemap.org/planet");

    // 304 ETag check
    const etag = resp.headers.get("ETag");
    const resp304 = await worker.fetch(
      new Request(`https://bike.lockdev.com/map-styles/${theme}.json`, {
        headers: { "If-None-Match": etag },
      }),
      env,
    );
    assert.equal(resp304.status, 304);
  }

  // Unknown style -> 404
  const badStyle = await worker.fetch(new Request("https://bike.lockdev.com/map-styles/neon.json"), env);
  assert.equal(badStyle.status, 404);

  // 2. TileJSON
  const tjResp = await worker.fetch(
    new Request(`https://bike.lockdev.com/tiles/${version}/bike-routes/tilejson.json`),
    env,
  );
  assert.equal(tjResp.status, 200);
  assert.ok((tjResp.headers.get("Cache-Control") || "").includes("immutable"));
  const tj = await tjResp.json();
  assert.equal(tj.tilejson, "3.0.0");
  assert.equal(tj.tiles[0], `https://bike.lockdev.com/tiles/${version}/bike-routes/{z}/{x}/{y}.pbf?fmt=mvt`);

  // Unknown tile version -> 404
  const badVer = await worker.fetch(
    new Request("https://bike.lockdev.com/tiles/br-0000000000/bike-routes/tilejson.json"),
    env,
  );
  assert.equal(badVer.status, 404);

  // 3. Vector tile hit (200 uncompressed MVT so Cloudflare Edge handles wire compression cleanly)
  const tileResp = await worker.fetch(
    new Request(`https://bike.lockdev.com/tiles/${version}/bike-routes/12/850/1551.pbf?fmt=mvt`),
    env,
  );
  assert.equal(tileResp.status, 200);
  assert.equal(tileResp.headers.get("Content-Type"), "application/vnd.mapbox-vector-tile");
  assert.equal(tileResp.headers.get("Content-Encoding"), null);
  assert.ok((tileResp.headers.get("Cache-Control") || "").includes("immutable"));
  const decodedTile = new Uint8Array(await tileResp.arrayBuffer());
  assert.notEqual(decodedTile[0], 0x1f);
  assert.equal(new TextDecoder().decode(decodedTile), "synthetic-mvt-boulder-tile");

  // Vector tile 304 ETag match
  const tile304 = await worker.fetch(
    new Request(`https://bike.lockdev.com/tiles/${version}/bike-routes/12/850/1551.pbf`, {
      headers: { "If-None-Match": tileResp.headers.get("ETag") },
    }),
    env,
  );
  assert.equal(tile304.status, 304);

  // Empty tile -> 204
  const emptyResp = await worker.fetch(
    new Request(`https://bike.lockdev.com/tiles/${version}/bike-routes/12/0/0.pbf`),
    env,
  );
  assert.equal(emptyResp.status, 204);

  // Out-of-bounds tile -> 404
  const oobResp = await worker.fetch(
    new Request(`https://bike.lockdev.com/tiles/${version}/bike-routes/1/99/0.pbf`),
    env,
  );
  assert.equal(oobResp.status, 404);

  // 4. Edge health endpoint
  const healthResp = await worker.fetch(new Request("https://bike.lockdev.com/edge-health"), env);
  assert.equal(healthResp.status, 200);
  const health = await healthResp.json();
  assert.equal(health.status, "ok");
  assert.equal(health.active_version, version);
  assert.equal(health.r2_available, true);

  // 5. Fail-closed internal & PocketBase admin paths
  for (const blocked of ["/internal/metrics", "/internal/analytics-summary", "/pb/_/"]) {
    const r = await worker.fetch(new Request(`https://bike.lockdev.com${blocked}`), env);
    assert.equal(r.status, 404, `Expected 404 for ${blocked}`);
  }

  // 6. Static asset fallback adds security headers
  const rootResp = await worker.fetch(new Request("https://bike.lockdev.com/"), env);
  assert.equal(rootResp.status, 200);
  assert.equal(rootResp.headers.get("X-Content-Type-Options"), "nosniff");
  assert.equal(rootResp.headers.get("X-Bike-Edge"), "cloudflare-assets");
});
