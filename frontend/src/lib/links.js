export function safeHttpUrl(value) {
  try {
    const url = new URL(value);
    return ["http:", "https:"].includes(url.protocol) ? url.href : "";
  } catch {
    return "";
  }
}

export function isEd2k(value) {
  return typeof value === "string" && value.trim().toLowerCase().startsWith("ed2k:");
}

export async function copyText(value) {
  if (!value) throw new Error("链接暂不可用。");
  await navigator.clipboard.writeText(value);
}

/** Open web links only; ED2K is copied because browsers cannot safely open it. */
export async function openOrCopyLink(value) {
  const url = String(value || "").trim();
  if (isEd2k(url)) {
    await copyText(url);
    return "ed2k-copied";
  }
  const scheme = (() => {
    try { return new URL(url, window.location.origin).protocol; } catch { return ""; }
  })();
  if (!/^https?:$/.test(scheme)) throw new Error("仅支持打开 HTTP/HTTPS 链接。");
  window.open(url, "_blank", "noopener,noreferrer");
  return "opened";
}
