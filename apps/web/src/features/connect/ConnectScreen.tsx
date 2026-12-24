"use client";

import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { apiFetch, ApiClientError } from "@/shared/api";
import { Nav } from "@/shared/Nav";
import type { Profile } from "@/shared/types";

export function ConnectScreen() {
  const router = useRouter();
  const [token, setToken] = useState<string | null>(null);
  const [expiresAt, setExpiresAt] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    apiFetch<Profile>("/api/profile").catch((err) => {
      if (err instanceof ApiClientError && err.status === 401) {
        router.push("/login");
      }
    });
  }, [router]);

  async function createToken() {
    setBusy(true);
    setMessage(null);
    try {
      const res = await apiFetch<{ token: string; expires_at: string }>("/api/tokens", {
        method: "POST",
      });
      setToken(res.token);
      setExpiresAt(res.expires_at);
    } finally {
      setBusy(false);
    }
  }

  async function revokeAll() {
    setBusy(true);
    setMessage(null);
    try {
      const res = await apiFetch<{ revoked: number }>("/api/tokens", {
        method: "DELETE",
      });
      setToken(null);
      setExpiresAt(null);
      setMessage(`Revoked ${res.revoked} active MCP token(s).`);
    } finally {
      setBusy(false);
    }
  }

  const origin = typeof window !== "undefined" ? window.location.origin : "https://YOUR_API";
  const claudeConfig = JSON.stringify(
    {
      mcpServers: {
        twiggy: {
          command: "npx",
          args: [
            "-y",
            "mcp-remote",
            `${origin}/mcp`,
            "--header",
            "Authorization:${TWIGGY_AUTH}",
          ],
          env: { TWIGGY_AUTH: `Bearer ${token ?? "YOUR_TOKEN"}` },
        },
      },
    },
    null,
    2
  );

  return (
    <div className="flex min-h-screen flex-col">
      <Nav />
      <main className="mx-auto w-full max-w-2xl flex-1 px-4 py-8">
        <div className="rounded-xl border border-border bg-panel p-6">
          <h1 className="text-xl font-bold text-ink">Connect an MCP assistant</h1>
          <p className="mt-1 text-sm text-muted">
            Create a personal bearer token (30-day lifetime, revocable anytime) for Claude or MCP Inspector.
          </p>

          <div className="mt-5 flex flex-wrap gap-3">
            <button
              type="button"
              disabled={busy}
              onClick={() => void createToken()}
              className="rounded-lg bg-leaf px-4 py-2 text-sm font-semibold text-white dark:text-surface disabled:opacity-50 focus:outline-none focus:ring-2 focus:ring-leaf"
            >
              Generate MCP token
            </button>
            <button
              type="button"
              disabled={busy}
              onClick={() => void revokeAll()}
              className="rounded-lg border border-chilli px-4 py-2 text-sm font-semibold text-chilli disabled:opacity-50 focus:outline-none focus:ring-2 focus:ring-chilli"
            >
              Revoke all MCP tokens
            </button>
          </div>

          {message && (
            <p role="status" className="mt-4 text-sm font-medium text-leaf">
              {message}
            </p>
          )}

          {token && (
            <div className="mt-5 rounded-lg border border-leaf/40 bg-surface p-4">
              <p className="text-xs font-semibold uppercase text-leaf">
                Copy now — shown once (expires {expiresAt ? new Date(expiresAt).toLocaleDateString() : "30d"})
              </p>
              <code className="mt-1 block break-all font-mono text-xs text-ink">
                {token}
              </code>
            </div>
          )}

          <div className="mt-6">
            <h2 className="text-sm font-bold text-ink">Claude Desktop / MCP Inspector config</h2>
            <p className="mt-1 text-xs text-muted">
              Note: If the frontend and API are hosted on separate domains, point{" "}
              <code className="font-mono">/mcp</code> to your public backend API URL.
            </p>
            <pre className="mt-2 overflow-x-auto rounded-lg border border-border bg-surface p-3 font-mono text-xs text-ink">
              {claudeConfig}
            </pre>
          </div>
        </div>
      </main>
    </div>
  );
}
