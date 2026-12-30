const ADMIN_TOKEN_KEY = "panbox.admin-token";
export const ADMIN_REQUIRED_EVENT = "panbox:admin-required";

export function getAdminToken() {
  try {
    return localStorage.getItem(ADMIN_TOKEN_KEY) || "";
  } catch {
    return "";
  }
}

export function setAdminToken(value) {
  try {
    localStorage.setItem(ADMIN_TOKEN_KEY, String(value || ""));
  } catch {
    /* private mode: the token then lives for this page load only */
  }
}

export function clearAdminToken() {
  try {
    localStorage.removeItem(ADMIN_TOKEN_KEY);
  } catch {
    /* ignore */
  }
}

async function request(path, options = {}) {
  const { timeoutMs = 15000, signal, ...fetchOptions } = options;
  const token = getAdminToken();
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  const abort = () => controller.abort();
  if (signal) {
    if (signal.aborted) controller.abort();
    else signal.addEventListener("abort", abort, { once: true });
  }
  try {
    const response = await fetch(path, {
      ...fetchOptions,
      headers: {
        "Content-Type": "application/json",
        ...(token ? { "X-Admin-Token": token } : {}),
        ...fetchOptions.headers,
      },
      signal: controller.signal,
    }).catch((error) => {
      if (error?.name === "AbortError") throw error;
      throw new Error("网络请求失败，请检查服务是否运行。");
    });
    return await parseResponse(response);
  } catch (error) {
    if (error?.name !== "AbortError") throw error;
    const cancelled = signal?.aborted;
    const failure = new Error(cancelled ? "请求已取消。" : "请求超时，请稍后重试。");
    failure.name = cancelled ? "AbortError" : "TimeoutError";
    throw failure;
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener("abort", abort);
  }
}

async function parseResponse(response) {
  const contentType = response.headers.get("content-type") || "";
  if (response.status === 204) return {};
  if (!contentType.includes("application/json")) {
    const text = await response.text().catch((error) => {
      if (error?.name === "AbortError") throw error;
      return "";
    });
    if (!response.ok) {
      throw new Error(text.slice(0, 200) || `请求失败 (${response.status})`);
    }
    throw new Error(text.trimStart().startsWith("<!doctype") ? "接口未就绪，请重启服务后重试" : "服务返回了非 JSON 数据");
  }
  const payload = await response.json().catch((error) => {
    if (error?.name === "AbortError") throw error;
    return null;
  });
  if (payload === null) throw new Error("服务返回了无法解析的数据");
  if (!response.ok) {
    if (payload.code === "admin_token_required") {
      window.dispatchEvent(new CustomEvent(ADMIN_REQUIRED_EVENT));
      throw new Error("需要管理访问令牌：请读取服务器上的 data/admin-token 文件后粘贴。");
    }
    const message =
      typeof payload.error === "string"
        ? payload.error
        : typeof payload.detail === "string"
          ? payload.detail
          : `请求失败 (${response.status})`;
    throw new Error(message);
  }
  return payload;
}

export function getStats() {
  return request("/api/stats");
}

export function getDashboardOverview(days = 30, signal) {
  return request(`/api/dashboard/overview?days=${encodeURIComponent(days)}`, { signal });
}

export function getConfig() {
  return request("/api/config");
}

export function getIngestionConfig() {
  return request("/api/v1/settings/ingestion");
}

export function saveIngestionConfig(apiKey) {
  return request("/api/v1/settings/ingestion", { method: "POST", body: JSON.stringify({ api_key: apiKey }) });
}

export function getImports() {
  return request("/api/imports?limit=100");
}

export function getIngestionRecords(status, query, signal) {
  const filters = [];
  if (status && status !== "all") filters.push(`status=${encodeURIComponent(status)}`);
  if (query) filters.push(`q=${encodeURIComponent(query)}`);
  const suffix = filters.length ? `&${filters.join("&")}` : "";
  return request(`/api/ingestion/records?limit=100${suffix}`, { signal });
}

export function getIngestionRecord(ingestionId, signal) {
  return request(`/api/ingestion/records/${encodeURIComponent(ingestionId)}`, { signal });
}

export function reprocessIgnoredIngestion(limit = 100) {
  return request("/api/ingestion/reprocess", { method: "POST", body: JSON.stringify({ limit }) });
}

export function retryIngestionRecord(ingestionId) {
  return request(`/api/ingestion/records/${encodeURIComponent(ingestionId)}/retry`, { method: "POST", body: "{}" });
}

export function retryFailedIngestions(limit = 100) {
  return request("/api/ingestion/retry-failed", { method: "POST", body: JSON.stringify({ limit }) });
}

export function getMediaFilters(signal) {
  return request("/api/media/filters", { signal });
}

export function getMedia(params, signal) {
  const query = new URLSearchParams();
  Object.entries(params).forEach(([key, value]) => {
    if (value !== undefined && value !== null && value !== "") {
      query.set(key, String(value));
    }
  });
  return request(`/api/media?${query.toString()}`, { signal });
}

export function getMediaDetail(mediaId, signal) {
  return request(`/api/media/${mediaId}`, { signal });
}



export function getResources(params, signal) {
  const query = new URLSearchParams();
  Object.entries(params).forEach(([key, value]) => {
    if (value !== undefined && value !== null && value !== "") query.set(key, String(value));
  });
  return request(`/api/resources?${query.toString()}`, { signal });
}

export function getResourceGroup(groupId, params, signal, page = 1) {
  const query = new URLSearchParams({ group_id: groupId, page: String(page), page_size: "50" });
  Object.entries(params).forEach(([key, value]) => {
    if (key === "include_resources" || key === "page" || key === "page_size") return;
    if (value !== undefined && value !== null && value !== "") query.set(key, String(value));
  });
  return request(`/api/resources/group?${query.toString()}`, { signal });
}

export function getResourceFilters() {
  return request("/api/resources/filters");
}

export function getResourceDetail(resourceId, signal) {
  return request(`/api/resources/${resourceId}`, { signal });
}

/**
 * Explicit reveal of one share link (admin API).
 *
 * Resource lists and details only carry masked links; the full URL and access
 * code come from this dedicated call, which the server records in its audit
 * log. Call it when the operator actually copies/opens a link.
 */
export function getResourceAccess(resourceId) {
  return request(`/api/resources/${resourceId}/access`);
}

export function updateResource(resourceId, values) {
  return request(`/api/resources/${resourceId}`, {
    method: "PATCH",
    body: JSON.stringify(values),
  });
}

export function checkResource(resourceId) {
  return request(`/api/resources/${resourceId}/check`, { method: "POST", body: "{}" });
}

export function updateMedia(mediaId, values) {
  return request(`/api/media/${mediaId}`, {
    method: "PATCH",
    body: JSON.stringify(values),
  });
}

export function importText(name, content, kind = "auto") {
  return request("/api/import", {
    method: "POST",
    body: JSON.stringify({ name, content, kind }),
  });
}

export function searchCandidates(mediaId) {
  return request(`/api/media/${mediaId}/candidates`, {
    method: "POST",
    body: JSON.stringify({ auto_link: false }),
  });
}

export function searchTmdb(params, signal) {
  const query = new URLSearchParams(params);
  return request(`/api/tmdb/search?${query}`, { signal });
}

export function linkCandidate(mediaId, candidate) {
  return request(`/api/media/${mediaId}/tmdb/link`, {
    method: "POST",
    body: JSON.stringify({
      tmdb_id: candidate.tmdb_id,
      media_type: candidate.media_type,
      confidence: candidate.score ?? 1,
      method: "manual",
    }),
  });
}

export function rejectCandidate(mediaId, candidateId) {
  return request(`/api/media/${mediaId}/candidates/${candidateId}/reject`, {
    method: "POST",
    body: "{}",
  });
}

export function unlinkTmdb(mediaId) {
  return request(`/api/media/${mediaId}/tmdb/unlink`, {
    method: "POST",
    body: "{}",
  });
}

export function syncPending(limit = 20) {
  return request("/api/tmdb/sync/background", {
    method: "POST",
    body: JSON.stringify({ limit }),
  });
}

export function getSyncStatus() {
  return request("/api/tmdb/sync/background");
}
