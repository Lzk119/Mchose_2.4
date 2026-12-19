/**
 * MCHOSE 数据网关（Cloudflare Worker，SPEC 9.5）
 *
 * 接口：
 *   GET  /v1/catalog          设备名单（ETag/304、边缘缓存 10 分钟）
 *   GET  /v1/definitions      全部协议定义打包（ETag/304）
 *   GET  /v1/meta             版本元数据（名单/定义版本、officialJsChanged、生成时间）
 *   GET  /v1/health           健康检查
 *   POST /v1/report-unknown   未知设备上报 → repository_dispatch(unknown-device)
 *
 * 安全：
 *   - GitHub token 只存 Worker Secret（GITHUB_TOKEN），绝不回显；
 *   - 只读仓库文件，唯一写操作是 /v1/report-unknown 触发的 repository_dispatch；
 *   - 上报做请求体/字段校验 + 同 IP 每小时限流 + 同 VID:PID 每天只触发一次。
 */

const REPO = 'Lzk119/Mchose_2.4';
const BRANCH = 'main';
const EVENT_TYPE = 'unknown-device';
const MCHOSE_VIDS = new Set([0x3837, 0x291d, 0x0e6a]);
const CACHE_TTL_SECONDS = 600; // 名单/定义边缘缓存 10 分钟（SPEC 要求 5–15 分钟）
const META_CACHE_TTL_SECONDS = 60; // /v1/meta 短缓存：60 秒内可见仓库变化
const REPORT_PER_IP_HOUR = 10;
const MAX_BODY_BYTES = 2048;

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    try {
      if (url.pathname === '/v1/health') return await handleHealth(request, env);
      if (url.pathname === '/v1/meta') return await handleMeta(request, env);
      if (url.pathname === '/v1/catalog') return await handleCatalog(request, env);
      if (url.pathname === '/v1/definitions') return await handleDefinitions(request, env);
      if (url.pathname === '/v1/report-unknown') return await handleReportUnknown(request, env);
      return json({ error: 'not_found' }, 404);
    } catch (error) {
      // 不向客户端泄露仓库细节，只给错误码
      return json({ error: 'internal_error', message: String(error && error.message ? error.message : error) }, 500);
    }
  },
};

function json(body, status = 200, headers = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: {
      'Content-Type': 'application/json; charset=utf-8',
      'Cache-Control': 'no-store',
      ...headers,
    },
  });
}

function requireToken(env) {
  if (!env.GITHUB_TOKEN) {
    return json({ error: 'server_not_configured', hint: '缺少 GITHUB_TOKEN Secret' }, 503);
  }
  return null;
}

function ensureGet(request) {
  if (request.method !== 'GET' && request.method !== 'HEAD') {
    return json({ error: 'method_not_allowed' }, 405, { Allow: 'GET, HEAD' });
  }
  return null;
}

async function sha256Short(text) {
  const digest = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(text));
  return [...new Uint8Array(digest)].slice(0, 6).map((b) => b.toString(16).padStart(2, '0')).join('');
}

/** 读仓库文本文件（带边缘缓存，避免每次打 GitHub API）
 *  ttlSeconds：meta 用 60 秒短缓存，名单/定义用 10 分钟长缓存 */
async function readRepoFile(env, path, ttlSeconds = CACHE_TTL_SECONDS) {
  const cacheKey = new Request(`https://cache.mchose.internal/${ttlSeconds}/${path}`);
  const cached = await caches.default.match(cacheKey);
  if (cached) return await cached.text();

  const response = await fetch(`https://api.github.com/repos/${REPO}/contents/${encodePath(path)}?ref=${BRANCH}`, {
    headers: {
      Authorization: `Bearer ${env.GITHUB_TOKEN}`,
      Accept: 'application/vnd.github.raw',
      'User-Agent': 'mchose-gateway',
      'X-GitHub-Api-Version': '2022-11-28',
    },
  });
  if (!response.ok) {
    const error = new Error(`github ${response.status}`);
    error.status = response.status;
    throw error;
  }
  const text = await response.text();
  await caches.default.put(
    cacheKey,
    new Response(text, { headers: { 'Cache-Control': `max-age=${ttlSeconds}` } }),
  );
  return text;
}

function encodePath(path) {
  return path.split('/').map(encodeURIComponent).join('/');
}

async function readCatalog(env, ttlSeconds = CACHE_TTL_SECONDS) {
  const catalog = JSON.parse(await readRepoFile(env, 'catalog/devices.json', ttlSeconds));
  if (!catalog || !Array.isArray(catalog.devices)) throw new Error('catalog 格式非法');
  return catalog;
}

async function readDefinitionsManifest(env, ttlSeconds = CACHE_TTL_SECONDS) {
  try {
    return JSON.parse(await readRepoFile(env, 'definitions/manifest.json', ttlSeconds));
  } catch {
    return { definitionsVersion: 0 };
  }
}

// GitHub 目录列表拿不到时的兜底定义名（与仓库 definitions/ 保持一致，保证 12 家族仍能下发）
const FALLBACK_DEFINITION_NAMES = [
  'blk',
  'v9_turbo',
  'mc',
  'mc_g9v2',
  'mc_k20gt',
  'mouse_ry',
  'mouse_ndk',
  'keyboard_cz_glw',
  'keyboard_cz_qhw',
  'keyboard_by',
  'pedestal',
  'oy',
];

/** 动态列出 definitions/ 下的定义名（GitHub API + 边缘缓存；失败降级到兜底列表） */
async function listDefinitionNames(env, ttlSeconds = CACHE_TTL_SECONDS) {
  const cacheKey = new Request(`https://cache.mchose.internal/definition-list/${ttlSeconds}`);
  const cached = await caches.default.match(cacheKey);
  if (cached) {
    try {
      const names = await cached.json();
      if (Array.isArray(names) && names.length > 0) return names;
    } catch {
      // 缓存损坏时继续走 API
    }
  }
  try {
    const response = await fetch(`https://api.github.com/repos/${REPO}/contents/definitions?ref=${BRANCH}`, {
      headers: {
        Authorization: `Bearer ${env.GITHUB_TOKEN}`,
        Accept: 'application/vnd.github+json',
        'User-Agent': 'mchose-gateway',
        'X-GitHub-Api-Version': '2022-11-28',
      },
    });
    if (!response.ok) throw new Error(`github ${response.status}`);
    const items = await response.json();
    const names = (Array.isArray(items) ? items : [])
      .filter((item) => item.type === 'file' && item.name.endsWith('.json') && item.name !== 'manifest.json')
      .map((item) => item.name.replace(/\.json$/, ''))
      .sort();
    if (names.length === 0) throw new Error('definitions 目录为空');
    await caches.default.put(
      cacheKey,
      new Response(JSON.stringify(names), { headers: { 'Cache-Control': `max-age=${ttlSeconds}` } }),
    );
    return names;
  } catch (error) {
    // GitHub 不可达：不整体失败，退回内置兜底列表（单份定义读取失败仍会被跳过）
    console.log('definition-list-fallback', String(error));
    return FALLBACK_DEFINITION_NAMES;
  }
}

async function readDefinitions(env, ttlSeconds = CACHE_TTL_SECONDS) {
  // 文件名列表从仓库动态生成，新增定义无需改代码；失败时有兜底列表
  const names = await listDefinitionNames(env, ttlSeconds);
  const definitions = [];
  let version = 0;
  for (const name of names) {
    try {
      const definition = JSON.parse(await readRepoFile(env, `definitions/${name}.json`, ttlSeconds));
      definitions.push(definition);
      version = Math.max(version, Number(definition.definitionVersion) || 0);
    } catch {
      // 缺某份定义不影响其余下发
    }
  }
  if (definitions.length === 0) throw new Error('definitions 为空');
  return { definitions, version };
}

async function handleMeta(request, env) {
  const methodError = ensureGet(request);
  if (methodError) return methodError;
  const tokenError = requireToken(env);
  if (tokenError) return tokenError;

  // /v1/meta 用 60 秒短缓存：官方数据一变，下游最多 1 分钟就能看到新版本号
  const [catalog, manifest] = await Promise.all([
    readCatalog(env, META_CACHE_TTL_SECONDS),
    readDefinitionsManifest(env, META_CACHE_TTL_SECONDS),
  ]);
  const body = {
    catalogVersion: Number(catalog.catalogVersion) || 0,
    definitionsVersion: Number(manifest.definitionsVersion) || 0,
    officialJsChanged: Boolean(catalog.officialJsChanged),
    generatedAt: catalog.generatedAt || null,
    source: catalog.source || 'unknown',
  };
  return json(body, 200, { 'Cache-Control': `public, max-age=${META_CACHE_TTL_SECONDS}` });
}

async function handleCatalog(request, env) {
  const methodError = ensureGet(request);
  if (methodError) return methodError;
  const tokenError = requireToken(env);
  if (tokenError) return tokenError;

  const text = await readRepoFile(env, 'catalog/devices.json');
  const catalog = JSON.parse(text);
  const etag = `"catalog-${catalog.catalogVersion || 0}-${await sha256Short(text)}"`;
  if (request.headers.get('If-None-Match') === etag) {
    return new Response(null, { status: 304, headers: { ETag: etag, 'Cache-Control': `public, max-age=${CACHE_TTL_SECONDS}` } });
  }
  return new Response(request.method === 'HEAD' ? null : text, {
    status: 200,
    headers: {
      'Content-Type': 'application/json; charset=utf-8',
      'Cache-Control': `public, max-age=${CACHE_TTL_SECONDS}`,
      ETag: etag,
    },
  });
}

async function handleDefinitions(request, env) {
  const methodError = ensureGet(request);
  if (methodError) return methodError;
  const tokenError = requireToken(env);
  if (tokenError) return tokenError;

  const [{ definitions, version }, manifest] = await Promise.all([
    readDefinitions(env, META_CACHE_TTL_SECONDS),
    readDefinitionsManifest(env, META_CACHE_TTL_SECONDS),
  ]);
  const definitionsVersion = Math.max(version, Number(manifest.definitionsVersion) || 0);
  const body = JSON.stringify({
    schemaVersion: 1,
    definitionsVersion,
    definitions,
  });
  const etag = `"defs-${definitionsVersion}-${await sha256Short(body)}"`;
  if (request.headers.get('If-None-Match') === etag) {
    return new Response(null, { status: 304, headers: { ETag: etag, 'Cache-Control': `public, max-age=${CACHE_TTL_SECONDS}` } });
  }
  return new Response(request.method === 'HEAD' ? null : body, {
    status: 200,
    headers: {
      'Content-Type': 'application/json; charset=utf-8',
      'Cache-Control': `public, max-age=${CACHE_TTL_SECONDS}`,
      ETag: etag,
    },
  });
}

async function handleHealth(request, env) {
  const methodError = ensureGet(request);
  if (methodError) return methodError;
  const tokenError = requireToken(env);
  if (tokenError) return tokenError;

  const [catalog, manifest] = await Promise.all([
    readCatalog(env, META_CACHE_TTL_SECONDS),
    readDefinitionsManifest(env, META_CACHE_TTL_SECONDS),
  ]);
  return json({
    ok: true,
    catalogVersion: Number(catalog.catalogVersion) || 0,
    definitionsVersion: Number(manifest.definitionsVersion) || 0,
    officialJsChanged: Boolean(catalog.officialJsChanged),
    generatedAt: catalog.generatedAt || null,
    now: new Date().toISOString(),
  });
}

/** 未知设备上报：校验 → 限流 → repository_dispatch（SPEC 9.5） */
async function handleReportUnknown(request, env) {
  if (request.method !== 'POST') {
    return json({ error: 'method_not_allowed' }, 405, { Allow: 'POST' });
  }
  const tokenError = requireToken(env);
  if (tokenError) return tokenError;

  const raw = await request.text();
  if (raw.length > MAX_BODY_BYTES) {
    return json({ error: 'body_too_large' }, 413);
  }
  let payload;
  try {
    payload = JSON.parse(raw);
  } catch {
    return json({ error: 'invalid_json' }, 400);
  }
  const vid = toNumber(payload && payload.vid);
  const pid = toNumber(payload && payload.pid);
  if (!MCHOSE_VIDS.has(vid) || !Number.isInteger(pid) || pid < 0 || pid > 0xffff) {
    return json({ error: 'invalid_vid_pid', hint: 'VID 必须在 0x3837/0x291D/0x0E6A 内' }, 400);
  }
  const productName = typeof payload.productName === 'string' ? payload.productName.slice(0, 64) : '';
  const appVersion = typeof payload.appVersion === 'string' ? payload.appVersion.slice(0, 32) : '';
  const usagePages = Array.isArray(payload.usagePages)
    ? payload.usagePages.slice(0, 16).map((page) => toNumber(page)).filter((page) => Number.isInteger(page)).map((page) => `0x${page.toString(16).toUpperCase()}`)
    : [];

  const ip = request.headers.get('CF-Connecting-IP') || 'unknown';
  const ipKey = `https://rate.mchose.internal/ip/${encodeURIComponent(ip)}/${Math.floor(Date.now() / 3600000)}`;
  if (!(await bumpCounter(ipKey, REPORT_PER_IP_HOUR))) {
    return json({ error: 'rate_limited' }, 429, { 'Retry-After': '3600' });
  }

  // 同一 VID:PID 每天只触发一次抓取（其余只记录）
  const deviceKey = `https://rate.mchose.internal/dev/${vid.toString(16)}-${pid.toString(16)}/${Math.floor(Date.now() / 86400000)}`;
  if (!(await bumpCounter(deviceKey, 1))) {
    return json({ ok: true, dispatched: false, deduped: true });
  }

  const response = await fetch(`https://api.github.com/repos/${REPO}/dispatches`, {
    method: 'POST',
    headers: {
      Authorization: `Bearer ${env.GITHUB_TOKEN}`,
      Accept: 'application/vnd.github+json',
      'User-Agent': 'mchose-gateway',
      'X-GitHub-Api-Version': '2022-11-28',
      'Content-Type': 'application/json',
    },
    body: JSON.stringify({
      event_type: EVENT_TYPE,
      client_payload: {
        vid: `0x${vid.toString(16).toUpperCase()}`,
        pid: `0x${pid.toString(16).toUpperCase()}`,
        productName,
        usagePages,
        appVersion,
      },
    }),
  });
  if (!response.ok) {
    return json({ error: 'dispatch_failed', status: response.status }, 502);
  }
  return json({ ok: true, dispatched: true });
}

function toNumber(value) {
  if (typeof value === 'number') return Math.trunc(value);
  if (typeof value === 'string') {
    const trimmed = value.trim();
    const parsed = /^0x/i.test(trimmed) ? Number.parseInt(trimmed.slice(2), 16) : Number.parseInt(trimmed, 10);
    return Number.isNaN(parsed) ? NaN : parsed;
  }
  return NaN;
}

/** 计数型限流：同一窗口内累计超过 limit 返回 false */
async function bumpCounter(key, limit) {
  const cacheKey = new Request(key);
  const cached = await caches.default.match(cacheKey);
  const current = cached ? Number(await cached.text()) || 0 : 0;
  if (current >= limit) return false;
  await caches.default.put(
    cacheKey,
    new Response(String(current + 1), { headers: { 'Cache-Control': 'max-age=86400' } }),
  );
  return true;
}
