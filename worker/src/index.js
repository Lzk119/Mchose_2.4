/**
 * MCHOSE 只读规则代理（Cloudflare Worker）
 *
 * 职责：
 *   GET  仅允许 index.json、versions.json、devices/**，用 Secret GITHUB_TOKEN 读取私库并以只读方式返回；
 *   POST /dispatch 用 Secret GITHUB_TOKEN 触发 GitHub repository_dispatch（event_type=cdn-changed），
 *        必须带正确的 X-Trigger-Key（Secret X_TRIGGER_KEY），并做频率限制。
 *
 * 安全边界：
 *   - 不接受任何写方法写仓库（除 /dispatch 触发 CI 外没有任何写能力）；
 *   - 路径白名单 + 拒绝 .. 越界；
 *   - token 只存在 Worker 环境变量里，绝不回显到响应或日志。
 */

const REPO = "Lzk119/Mchose_2.4";
const BRANCH = "main";
const EVENT_TYPE = "cdn-changed";

const CACHE_SECONDS = 300;
const RATE_LIMIT_PER_MINUTE = 1;
const RATE_LIMIT_PER_HOUR = 6;

const LOCAL_ORIGIN = /^http:\/\/127\.0\.0\.1(:\d+)?$/;
const ALLOWED_PATH = /^(index\.json|versions\.json|devices\/[A-Za-z0-9._\-\/]+)$/;

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const origin = request.headers.get("Origin") || "";
    const cors = corsHeaders(origin);

    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers: cors });
    }

    if (url.pathname === "/dispatch") {
      return handleDispatch(request, env, cors, origin);
    }

    if (request.method !== "GET" && request.method !== "HEAD") {
      return json({ error: "method_not_allowed" }, 405, cors, { Allow: "GET, HEAD, OPTIONS" });
    }

    const path = safePath(url.pathname);
    if (path === null || !ALLOWED_PATH.test(path)) {
      return json({ error: "not_found", path }, 404, cors);
    }
    if (!env.GITHUB_TOKEN) {
      return json({ error: "server_not_configured", hint: "缺少 GITHUB_TOKEN Secret" }, 503, cors);
    }

    const apiUrl = `https://api.github.com/repos/${REPO}/contents/${encodeURIComponent(path)
      .replace(/%2F/g, "/")}?ref=${BRANCH}`;
    const upstream = await fetch(apiUrl, {
      headers: {
        Authorization: `Bearer ${env.GITHUB_TOKEN}`,
        Accept: "application/vnd.github.raw",
        "User-Agent": "mchose-rules-worker",
        "X-GitHub-Api-Version": "2022-11-28",
      },
    });

    if (!upstream.ok) {
      // 不转发 GitHub 的错误正文，避免泄露仓库细节
      const status = upstream.status === 404 ? 404 : upstream.status === 401 || upstream.status === 403 ? 502 : 502;
      return json({ error: "upstream_error", status: upstream.status }, status, cors);
    }

    const body = await upstream.arrayBuffer();
    const etag = upstream.headers.get("ETag") || `"${await sha256Hex(body)}"`;
    const lastModified = upstream.headers.get("Last-Modified") || new Date().toUTCString();

    if (request.headers.get("If-None-Match") === etag) {
      return new Response(null, { status: 304, headers: { ...cors, ETag: etag } });
    }

    const headers = {
      ...cors,
      "Content-Type": path.endsWith(".json") ? "application/json; charset=utf-8" : "text/plain; charset=utf-8",
      "Cache-Control": `public, max-age=${CACHE_SECONDS}`,
      ETag: etag,
      "Last-Modified": lastModified,
    };
    return new Response(request.method === "HEAD" ? null : body, { status: 200, headers });
  },
};

async function handleDispatch(request, env, cors, origin) {
  if (request.method !== "POST") {
    return json({ error: "method_not_allowed" }, 405, cors, { Allow: "POST, OPTIONS" });
  }
  // 浏览器来源只允许本机页面；原生客户端不带 Origin
  if (origin && !LOCAL_ORIGIN.test(origin)) {
    return json({ error: "origin_not_allowed" }, 403, cors);
  }
  if (!env.X_TRIGGER_KEY) {
    return json({ error: "dispatch_disabled", hint: "未配置 X_TRIGGER_KEY Secret" }, 503, cors);
  }
  const provided = (request.headers.get("X-Trigger-Key") || "").trim();
  if (!timingSafeEqual(provided, (env.X_TRIGGER_KEY || "").trim())) {
    return json({ error: "bad_trigger_key" }, 401, cors);
  }
  if (!env.GITHUB_TOKEN) {
    return json({ error: "server_not_configured", hint: "缺少 GITHUB_TOKEN Secret" }, 503, cors);
  }

  const limited = checkRateLimit(env);
  if (limited) {
    return json({ error: "rate_limited", retryAfterSeconds: limited }, 429, cors, { "Retry-After": String(limited) });
  }

  let payload = {};
  try {
    payload = await request.json();
  } catch {
    payload = {};
  }

  const response = await fetch(`https://api.github.com/repos/${REPO}/dispatches`, {
    method: "POST",
    headers: {
      Authorization: `Bearer ${env.GITHUB_TOKEN}`,
      Accept: "application/vnd.github+json",
      "User-Agent": "mchose-rules-worker",
      "X-GitHub-Api-Version": "2022-11-28",
      "Content-Type": "application/json",
    },
    body: JSON.stringify({
      event_type: EVENT_TYPE,
      client_payload: {
        fingerprint: String(payload.fingerprint || "").slice(0, 128),
        reason: String(payload.reason || "").slice(0, 200),
        files: Array.isArray(payload.files) ? payload.files.slice(0, 20).map((f) => String(f).slice(0, 200)) : [],
      },
    }),
  });

  if (response.status === 204) {
    return json({ ok: true, event: EVENT_TYPE }, 202, cors);
  }
  return json({ error: "dispatch_failed", status: response.status }, 502, cors);
}

/**
 * 频率限制：Workers 每个 isolate 都有独立内存，这里是“尽力而为”的限流；
 * 真正的兜底是 GitHub Actions 的 concurrency 与幂等抓取。
 */
function checkRateLimit(env) {
  const now = Date.now();
  const state = (env.__rateState ||= { hits: [] });
  state.hits = state.hits.filter((t) => now - t < 60 * 60 * 1000);
  const lastMinute = state.hits.filter((t) => now - t < 60 * 1000).length;
  if (lastMinute >= RATE_LIMIT_PER_MINUTE) {
    return 60 - Math.floor((now - state.hits[state.hits.length - 1]) / 1000);
  }
  if (state.hits.length >= RATE_LIMIT_PER_HOUR) {
    return 3600 - Math.floor((now - state.hits[0]) / 1000);
  }
  state.hits.push(now);
  return 0;
}

function safePath(pathname) {
  let path;
  try {
    path = decodeURIComponent(pathname.replace(/^\/+/, ""));
  } catch {
    return null;
  }
  if (!path || path.includes("..") || path.includes("\\") || path.startsWith("/")) {
    return null;
  }
  return path;
}

function corsHeaders(origin) {
  const allow = LOCAL_ORIGIN.test(origin) ? origin : "null";
  return {
    "Access-Control-Allow-Origin": allow,
    "Access-Control-Allow-Methods": "GET, HEAD, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, X-Trigger-Key, If-None-Match",
    "Access-Control-Max-Age": "600",
    Vary: "Origin",
  };
}

function json(body, status, cors, extra = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { ...cors, ...extra, "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store" },
  });
}

function timingSafeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || a.length !== b.length) {
    return false;
  }
  let diff = 0;
  for (let i = 0; i < a.length; i++) {
    diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  }
  return diff === 0;
}

async function sha256Hex(buffer) {
  const digest = await crypto.subtle.digest("SHA-256", buffer);
  return [...new Uint8Array(digest)].map((b) => b.toString(16).padStart(2, "0")).join("");
}
