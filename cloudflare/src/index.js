/**
 * Colorado Bike Map — Cloudflare Free-Tier Edge Worker.
 *
 * Serves:
 *   - Static web frontend via Workers Static Assets ([assets] in wrangler.toml)
 *   - Canonical MapLibre styles: GET /map-styles/{dark,daylight}.json
 *   - Immutable PMTiles v3 vector tiles & TileJSON from R2:
 *       GET /tiles/<version>/bike-routes/tilejson.json
 *       GET /tiles/<version>/bike-routes/<z>/<x>/<y>.pbf
 *   - Edge health/version probe: GET /edge-health
 *
 * Origin bypass (defense-in-depth):
 *   - Cloudflare zone routes bypass this Worker for /api/*, /pb/*, /a/*, /internal/*
 *   - If invoked directly, /internal/* and /pb/_* fail closed with 404;
 *     /api/*, /pb/*, /a/* forward transparently to the origin.
 */

import { R2PMTilesArchive } from "./pmtiles.js";
import { STYLE_TEMPLATES } from "./styles.generated.js";

const DEFAULT_BASEMAP_TILEJSON_URL = "https://tiles.openfreemap.org/planet";
const IMMUTABLE_TILE_CACHE_CONTROL = "public, max-age=31536000, immutable";
const STYLE_CACHE_CONTROL = "public, max-age=300, stale-while-revalidate=86400";
const MVT_CONTENT_TYPE = "application/vnd.mapbox-vector-tile";
const BIKE_ROUTES_ATTRIBUTION =
  "Official bike network data &copy; City of Boulder, City &amp; County of Broomfield, " +
  "Boulder County, DRCOG";

const SECURITY_HEADERS = {
  "X-Content-Type-Options": "nosniff",
  "Referrer-Policy": "same-origin",
};

const VERSION_PATTERN = /^br-[a-f0-9]{10}$/;
const STYLE_PATH_RE = /^\/map-styles\/([a-z0-9_-]+)\.json$/;
const TILEJSON_PATH_RE = /^\/tiles\/([^/]+)\/bike-routes\/tilejson\.json$/;
const TILE_PBF_PATH_RE = /^\/tiles\/([^/]+)\/bike-routes\/(\d+)\/(\d+)\/(\d+)\.pbf$/;

// In-isolate caches (bounded, per-version archive readers + short TTL active pointer).
const archiveCache = new Map();
let activePointerCache = { version: null, expiresAt: 0 };

export function resetIsolateCaches() {
  archiveCache.clear();
  activePointerCache = { version: null, expiresAt: 0 };
}

function getDefaultCache() {
  try {
    return globalThis.caches?.default ?? null;
  } catch {
    return null;
  }
}

function normalizeEtagToken(token) {
  const cleaned = (token || "").trim();
  if (cleaned.startsWith("W/") || cleaned.startsWith("w/")) {
    return cleaned.slice(2).trim();
  }
  return cleaned;
}

export function etagMatches(headerValue, etag) {
  if (!headerValue || !etag) return false;
  const target = normalizeEtagToken(etag);
  for (const part of headerValue.split(",")) {
    const candidate = part.trim();
    if (candidate === "*" || normalizeEtagToken(candidate) === target) {
      return true;
    }
  }
  return false;
}

async function shortSha256Hex(text) {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return Array.from(new Uint8Array(digest))
    .map((b) => b.toString(16).padStart(2, "0"))
    .join("")
    .slice(0, 24);
}

export function resolvePublicOrigin(request, env) {
  const reqUrl = new URL(request.url);
  if (reqUrl.hostname === "bike.lockdev.com") {
    return "https://bike.lockdev.com";
  }
  const configured = (env?.PUBLIC_ORIGIN || "").trim().replace(/\/+$/, "");
  if (configured && reqUrl.hostname.endsWith(".workers.dev")) {
    return `${reqUrl.protocol}//${reqUrl.host}`;
  }
  return `${reqUrl.protocol}//${reqUrl.host}`;
}

export async function resolveActiveTileVersion(env) {
  const now = Date.now();
  if (activePointerCache.version && now < activePointerCache.expiresAt) {
    return activePointerCache.version;
  }

  let version = (env?.ACTIVE_TILE_VERSION || "").trim() || null;
  if (env?.BIKE_TILES) {
    try {
      const pointerObj = await env.BIKE_TILES.get("bike-routes/active.json");
      if (pointerObj) {
        const parsed = await pointerObj.json();
        const candidate = (parsed?.version || "").trim();
        if (VERSION_PATTERN.test(candidate)) {
          version = candidate;
        }
      }
    } catch {
      // Fall back to env.ACTIVE_TILE_VERSION if active.json is unreadable.
    }
  }

  activePointerCache = {
    version,
    expiresAt: now + 30_000,
  };
  return version;
}

function getArchiveForVersion(env, version) {
  if (!env?.BIKE_TILES || !VERSION_PATTERN.test(version)) return null;
  const key = `bike-routes/${version}.pmtiles`;
  let archive = archiveCache.get(key);
  if (!archive) {
    if (archiveCache.size > 6) archiveCache.clear();
    archive = new R2PMTilesArchive(env.BIKE_TILES, key);
    archiveCache.set(key, archive);
  }
  return archive;
}

function jsonResponse(payload, status = 200, extraHeaders = {}) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: {
      "Content-Type": "application/json; charset=utf-8",
      ...SECURITY_HEADERS,
      ...extraHeaders,
    },
  });
}

async function handleMapStyle(request, env, ctx, theme) {
  const template = STYLE_TEMPLATES[theme];
  if (!template) {
    return jsonResponse({ error: "unknown_map_style", theme }, 404, {
      "X-Bike-Edge": "cloudflare-worker",
    });
  }

  const origin = resolvePublicOrigin(request, env);
  const activeVersion = (await resolveActiveTileVersion(env)) || "unavailable";
  const basemapUrl = (env?.BASEMAP_TILEJSON_URL || "").trim() || DEFAULT_BASEMAP_TILEJSON_URL;
  const bikeRoutesTileJsonUrl = `${origin}/tiles/${activeVersion}/bike-routes/tilejson.json?fmt=mvt`;

  const style = structuredClone(template);
  if (style.sources?.openmaptiles) {
    style.sources.openmaptiles.url = basemapUrl;
  }
  if (style.sources?.["bike-routes"]) {
    style.sources["bike-routes"].url = bikeRoutesTileJsonUrl;
  }

  const payload = JSON.stringify(style);
  const etag = `"${await shortSha256Hex(payload)}"`;
  const headers = {
    "Content-Type": "application/json; charset=utf-8",
    ETag: etag,
    "Cache-Control": STYLE_CACHE_CONTROL,
    Vary: "Host, Accept-Encoding",
    "X-Bike-Edge": "cloudflare-worker",
    "X-Bike-Tile-Version": activeVersion,
    ...SECURITY_HEADERS,
  };

  if (etagMatches(request.headers.get("If-None-Match"), etag)) {
    return new Response(null, { status: 304, headers });
  }
  if (request.method === "HEAD") {
    return new Response(null, { status: 200, headers });
  }
  return new Response(payload, { status: 200, headers });
}

async function handleTileJson(request, env, ctx, version) {
  const archive = getArchiveForVersion(env, version);
  if (!archive) {
    return jsonResponse({ error: "tile_version_not_found", requested: version }, 404, {
      "X-Bike-Edge": "cloudflare-r2",
    });
  }

  const header = await archive.getHeader();
  if (!header) {
    return jsonResponse({ error: "tile_version_not_found", requested: version }, 404, {
      "X-Bike-Edge": "cloudflare-r2",
    });
  }

  const metadata = (await archive.getMetadata()) || {};
  const origin = resolvePublicOrigin(request, env);
  const vectorLayers = metadata.vector_layers || [
    {
      id: "bike_routes",
      description: "Official Front Range bike network",
      minzoom: header.minZoom,
      maxzoom: header.maxZoom,
      fields: {
        route_category: "String",
        FACILITYTYPE: "String",
        name: "String",
      },
    },
  ];

  const tilejson = {
    tilejson: "3.0.0",
    name: "Colorado Bike Map Official Bike Routes",
    description:
      "Official Front Range multi-use paths, protected bike lanes, bike lanes, and designated bike routes",
    version,
    scheme: "xyz",
    tiles: [`${origin}/tiles/${version}/bike-routes/{z}/{x}/{y}.pbf?fmt=mvt`],
    minzoom: header.minZoom,
    maxzoom: header.maxZoom,
    bounds: [header.minLon, header.minLat, header.maxLon, header.maxLat],
    center: [header.centerLon, header.centerLat, Math.min(12, header.maxZoom)],
    attribution: BIKE_ROUTES_ATTRIBUTION,
    vector_layers: vectorLayers,
  };

  const payload = JSON.stringify(tilejson);
  const etag = `"${await shortSha256Hex(payload)}"`;
  const headers = {
    "Content-Type": "application/json; charset=utf-8",
    ETag: etag,
    "Cache-Control": IMMUTABLE_TILE_CACHE_CONTROL,
    Vary: "Host, Accept-Encoding",
    "X-Bike-Edge": "cloudflare-r2",
    ...SECURITY_HEADERS,
  };

  if (etagMatches(request.headers.get("If-None-Match"), etag)) {
    return new Response(null, { status: 304, headers });
  }
  if (request.method === "HEAD") {
    return new Response(null, { status: 200, headers });
  }
  return new Response(payload, { status: 200, headers });
}

async function handleVectorTile(request, env, ctx, version, zStr, xStr, yStr) {
  const z = Number.parseInt(zStr, 10);
  const x = Number.parseInt(xStr, 10);
  const y = Number.parseInt(yStr, 10);

  if (z < 0 || z > 22) {
    return jsonResponse({ error: "invalid_tile_coordinates" }, 404, {
      "X-Bike-Edge": "cloudflare-r2",
    });
  }
  const dim = 1 << z;
  if (x < 0 || y < 0 || x >= dim || y >= dim) {
    return jsonResponse({ error: "invalid_tile_coordinates" }, 404, {
      "X-Bike-Edge": "cloudflare-r2",
    });
  }

  const archive = getArchiveForVersion(env, version);
  if (!archive) {
    return jsonResponse({ error: "tile_version_not_found", requested: version }, 404, {
      "X-Bike-Edge": "cloudflare-r2",
    });
  }

  const etag = `"${version}-${z}-${x}-${y}"`;
  const baseHeaders = {
    ETag: etag,
    "Cache-Control": IMMUTABLE_TILE_CACHE_CONTROL,
    "X-Bike-Edge": "cloudflare-r2",
    ...SECURITY_HEADERS,
  };

  if (etagMatches(request.headers.get("If-None-Match"), etag)) {
    return new Response(null, { status: 304, headers: baseHeaders });
  }

  const cache = getDefaultCache();
  const cacheKey = request.method === "GET" ? new Request(request.url, { method: "GET" }) : null;
  if (cache && cacheKey) {
    const cached = await cache.match(cacheKey);
    if (cached) {
      return cached;
    }
  }

  const header = await archive.getHeader();
  if (!header) {
    return jsonResponse({ error: "tile_version_not_found", requested: version }, 404, {
      "X-Bike-Edge": "cloudflare-r2",
    });
  }

  // Serve uncompressed MVT bytes and let Cloudflare Edge negotiate wire compression
  // (gzip/br) automatically. Returning pre-gzipped bytes with manual Content-Encoding
  // in Workers without encodeBody:"manual" causes workerd/CDN to strip Content-Encoding
  // while leaving gzip bytes in the body, breaking MapLibre protobuf decoding.
  const tileBytes = await archive.getTileUncompressed(z, x, y);
  let resp;
  if (!tileBytes) {
    resp = new Response(null, { status: 204, headers: baseHeaders });
  } else if (request.method === "HEAD") {
    resp = new Response(null, {
      status: 200,
      headers: {
        ...baseHeaders,
        "Content-Type": MVT_CONTENT_TYPE,
        "Content-Length": String(tileBytes.byteLength),
      },
    });
  } else {
    resp = new Response(tileBytes, {
      status: 200,
      headers: {
        ...baseHeaders,
        "Content-Type": MVT_CONTENT_TYPE,
      },
    });
  }

  if (cache && cacheKey && (resp.status === 200 || resp.status === 204)) {
    const putPromise = cache.put(cacheKey, resp.clone());
    if (ctx?.waitUntil) {
      ctx.waitUntil(putPromise);
    } else {
      await putPromise;
    }
  }
  return resp;
}

async function handleEdgeHealth(request, env) {
  const activeVersion = await resolveActiveTileVersion(env);
  let r2Available = false;
  let minZoom = null;
  let maxZoom = null;

  if (activeVersion && env?.BIKE_TILES) {
    const archive = getArchiveForVersion(env, activeVersion);
    const header = archive ? await archive.getHeader() : null;
    if (header) {
      r2Available = true;
      minZoom = header.minZoom;
      maxZoom = header.maxZoom;
    }
  }

  const status = r2Available ? 200 : 503;
  return jsonResponse(
    {
      status: r2Available ? "ok" : "degraded",
      edge: "cloudflare-worker",
      active_version: activeVersion,
      r2_available: r2Available,
      min_zoom: minZoom,
      max_zoom: maxZoom,
      styles: Object.keys(STYLE_TEMPLATES),
    },
    status,
    {
      "Cache-Control": "no-store",
      "X-Bike-Edge": "cloudflare-worker",
    },
  );
}

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);
    const path = url.pathname;

    // Defense-in-depth: never expose internal metrics/analytics or PocketBase admin.
    if (path.startsWith("/internal/") || path === "/internal" || path.startsWith("/pb/_")) {
      return new Response("Not Found", {
        status: 404,
        headers: { ...SECURITY_HEADERS, "X-Bike-Edge": "cloudflare-worker" },
      });
    }

    // Dynamic API, PocketBase auth/settings, and first-party Umami proxy stay on origin.
    // Normally bypassed completely via Cloudflare disabled Worker routes.
    if (path.startsWith("/api/") || path.startsWith("/pb/") || path.startsWith("/a/")) {
      return fetch(request);
    }

    if (request.method !== "GET" && request.method !== "HEAD") {
      return jsonResponse({ error: "method_not_allowed" }, 405, {
        Allow: "GET, HEAD",
        "X-Bike-Edge": "cloudflare-worker",
      });
    }

    if (path === "/edge-health") {
      return handleEdgeHealth(request, env);
    }

    const styleMatch = path.match(STYLE_PATH_RE);
    if (styleMatch) {
      return handleMapStyle(request, env, ctx, styleMatch[1]);
    }

    const tileJsonMatch = path.match(TILEJSON_PATH_RE);
    if (tileJsonMatch) {
      return handleTileJson(request, env, ctx, tileJsonMatch[1]);
    }

    const tilePbfMatch = path.match(TILE_PBF_PATH_RE);
    if (tilePbfMatch) {
      return handleVectorTile(
        request,
        env,
        ctx,
        tilePbfMatch[1],
        tilePbfMatch[2],
        tilePbfMatch[3],
        tilePbfMatch[4],
      );
    }

    if (env?.ASSETS) {
      const assetResp = await env.ASSETS.fetch(request);
      const out = new Response(assetResp.body, assetResp);
      for (const [k, v] of Object.entries(SECURITY_HEADERS)) {
        out.headers.set(k, v);
      }
      out.headers.set("X-Bike-Edge", "cloudflare-assets");
      return out;
    }

    return new Response("Not Found", { status: 404, headers: SECURITY_HEADERS });
  },
};
