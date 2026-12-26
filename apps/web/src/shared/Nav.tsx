"use client";

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { apiFetch } from "./api";

const LINKS = [
  { href: "/", label: "Chat" },
  { href: "/orders", label: "Orders" },
  { href: "/profile", label: "Profile" },
  { href: "/connect", label: "Integrations" },
];

export function Nav() {
  const pathname = usePathname();
  const router = useRouter();

  async function handleLogout() {
    await apiFetch("/api/auth/logout", { method: "POST" }).catch(() => {});
    if (typeof window !== "undefined") {
      for (const k of Object.keys(window.sessionStorage)) {
        if (k.startsWith("tg_chat_")) window.sessionStorage.removeItem(k);
      }
    }
    router.push("/login");
  }

  return (
    <header className="border-b border-border bg-panel">
      <div className="mx-auto flex max-w-6xl flex-wrap items-center justify-between gap-2 px-4 py-3">
        <div className="flex flex-wrap items-center gap-3 sm:gap-6">
          <Link href="/" className="text-lg font-bold tracking-tight text-ink">
            Twiggy Genie
          </Link>
          <nav className="flex flex-wrap items-center gap-1 sm:gap-2" aria-label="Primary">
            {LINKS.map((item) => {
              const active = pathname === item.href;
              return (
                <Link
                  key={item.href}
                  href={item.href}
                  className={`rounded-md px-2.5 py-1.5 text-xs font-medium sm:px-3 sm:text-sm focus:outline-none focus:ring-2 focus:ring-leaf ${
                    active
                      ? "bg-leaf text-white dark:text-surface"
                      : "text-muted hover:text-ink"
                  }`}
                >
                  {item.label}
                </Link>
              );
            })}
          </nav>
        </div>
        <button
          type="button"
          onClick={handleLogout}
          className="rounded-md border border-border px-3 py-1.5 text-sm font-medium text-muted hover:text-ink focus:outline-none focus:ring-2 focus:ring-leaf"
        >
          Log out
        </button>
      </div>
    </header>
  );
}
