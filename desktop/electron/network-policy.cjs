function originForRemoteRequest(value) {
  let parsed;
  try {
    parsed = new URL(value);
  } catch {
    return null;
  }
  if (parsed.protocol === "https:") return parsed.origin;
  if (parsed.protocol === "wss:") {
    parsed.protocol = "https:";
    return parsed.origin;
  }
  if (parsed.protocol === "blob:") return parsed.origin;
  if (parsed.protocol === "data:") return "data:";
  return null;
}

function remoteRequestAllowed(value, allowedOrigins) {
  const origin = originForRemoteRequest(value);
  return origin === "data:" || (origin !== null && allowedOrigins.includes(origin));
}

// 官方客户端下载页与苹果 TestFlight 链接：仅限精确域名、HTTPS、标准端口且无凭据。
const OFFICIAL_EXTERNAL_HOSTS = new Set([
  "qilinshuzhi.com",
  "www.qilinshuzhi.com",
  "testflight.apple.com",
]);

function newWindowUrl(value) {
  if (typeof value !== "string") return null;
  try {
    const url = new URL(value);
    return url.protocol === "https:" && !url.username && !url.password ? url : null;
  } catch {
    return null;
  }
}

function isAppPath(pathname) {
  return pathname === "/" || /^\/(?:app|ext)(?:\/|$)/.test(pathname);
}

function isOwnAppInternalUrl(value, allowedOrigins) {
  const url = newWindowUrl(value);
  return url !== null && Array.isArray(allowedOrigins) && allowedOrigins.includes(url.origin) && isAppPath(url.pathname);
}

// 后台和下载仍可外开。未获工作区授权的子域名也不能把工作台链接转交浏览器。
function ownSiteExternalUrl(value, allowedOrigins) {
  const url = newWindowUrl(value);
  if (!url || !Array.isArray(allowedOrigins)) return null;
  try {
    if (url.port === "" && OFFICIAL_EXTERNAL_HOSTS.has(url.hostname.toLowerCase()) && !allowedOrigins.includes(url.origin)) {
      return url.href;
    }
    if (isAppPath(url.pathname)) return null;
    const own = allowedOrigins.some((origin) => {
      const base = new URL(origin);
      return base.protocol === "https:" && (url.hostname === base.hostname || url.hostname.endsWith(`.${base.hostname}`));
    });
    return own ? url.href : null;
  } catch {
    return null;
  }
}

module.exports = {
  isOwnAppInternalUrl,
  ownSiteExternalUrl,
  originForRemoteRequest,
  remoteRequestAllowed,
};
