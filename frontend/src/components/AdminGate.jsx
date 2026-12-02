import { useEffect, useState } from "react";
import { KeyRound, ShieldCheck } from "lucide-react";
import {
  ADMIN_REQUIRED_EVENT,
  clearAdminToken,
  getAdminToken,
  getStats,
  setAdminToken,
} from "../api";

/**
 * Blocks the management UI until the operator pastes the server-side admin
 * token. The token is a real secret (data/admin-token or MEDIA_ADMIN_TOKEN),
 * stored in localStorage and sent as X-Admin-Token; a cross-site page cannot
 * read it, so it doubles as the CSRF credential.
 */
export default function AdminGate({ children }) {
  const [unlocked, setUnlocked] = useState(() => Boolean(getAdminToken()));
  const [value, setValue] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    const requireToken = () => {
      clearAdminToken();
      setUnlocked(false);
    };
    window.addEventListener(ADMIN_REQUIRED_EVENT, requireToken);
    return () => window.removeEventListener(ADMIN_REQUIRED_EVENT, requireToken);
  }, []);

  const submit = async (event) => {
    event.preventDefault();
    const token = value.trim();
    if (!token) {
      setError("请输入管理访问令牌。");
      return;
    }
    setBusy(true);
    setError("");
    setAdminToken(token);
    try {
      await getStats();
      setUnlocked(true);
      setValue("");
    } catch (nextError) {
      clearAdminToken();
      setError(nextError.message || "令牌无效，请重新读取服务器上的令牌文件。");
    } finally {
      setBusy(false);
    }
  };

  if (unlocked) return children;

  return (
    <div className="admin-gate">
      <form className="admin-gate-card" onSubmit={submit}>
        <ShieldCheck size={30} aria-hidden="true" />
        <h1>管理访问令牌</h1>
        <p>
          PanBox 的管理接口需要本机生成的访问令牌。读取服务器上的
          <code>data/admin-token</code>（或环境变量 <code>MEDIA_ADMIN_TOKEN</code>），粘贴到下方。
        </p>
        <label>
          <span>访问令牌</span>
          <input
            type="password"
            autoFocus
            autoComplete="off"
            spellCheck="false"
            value={value}
            onChange={(event) => setValue(event.target.value)}
            placeholder="粘贴令牌后按 Enter"
            aria-invalid={Boolean(error)}
          />
        </label>
        {error ? (
          <p className="admin-gate-error" role="alert">
            {error}
          </p>
        ) : (
          <p className="admin-gate-hint">
            <KeyRound size={14} aria-hidden="true" />令牌只保存在本浏览器 localStorage，可随时在设置页更换。
          </p>
        )}
        <button type="submit" className="button primary" disabled={busy}>
          {busy ? "验证中…" : "进入管理界面"}
        </button>
      </form>
    </div>
  );
}
