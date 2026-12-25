"use client";

import { useState } from "react";
import { useRouter } from "next/navigation";
import { apiFetch, ApiClientError } from "@/shared/api";

const CITIES = ["Bengaluru", "Mumbai", "Delhi", "Hyderabad", "Chennai", "Pune"];
const DIETS = ["veg", "jain", "eggetarian", "nonveg"] as const;
const ALLERGENS = ["peanut", "tree_nut", "dairy", "soy", "gluten", "egg", "shellfish"];

export function AuthScreen() {
  const router = useRouter();
  const [mode, setMode] = useState<"login" | "signup">("login");
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [diet, setDiet] = useState<string>("veg");
  const [city, setCity] = useState<string>("Bengaluru");
  const [allergens, setAllergens] = useState<string[]>([]);
  const [budget, setBudget] = useState<string>("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  function toggleAllergen(item: string) {
    setAllergens((prev) =>
      prev.includes(item) ? prev.filter((x) => x !== item) : [...prev, item]
    );
  }

  async function onSubmit(e: React.FormEvent) {
    e.preventDefault();
    setError(null);
    setBusy(true);
    try {
      if (mode === "login") {
        await apiFetch("/api/auth/login", {
          method: "POST",
          body: JSON.stringify({ email, password }),
        });
      } else {
        await apiFetch("/api/auth/signup", {
          method: "POST",
          body: JSON.stringify({
            email,
            password,
            diet,
            city,
            allergens,
            default_budget: budget ? Number(budget) : null,
          }),
        });
      }
      router.push("/");
    } catch (err) {
      setError(err instanceof ApiClientError ? err.message : "Authentication failed.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <main className="mx-auto flex min-h-screen w-full max-w-md flex-col justify-center px-4 py-10">
      <div className="rounded-xl border border-border bg-panel p-6 shadow-xs">
        <h1 className="text-2xl font-bold text-ink">Twiggy Genie</h1>
        <p className="mt-1 text-sm text-muted">
          Diet, allergen, and confirmation guardrails enforced on the server.
        </p>

        <div className="mt-5 grid grid-cols-2 rounded-lg border border-border p-1">
          {(["login", "signup"] as const).map((tab) => (
            <button
              key={tab}
              type="button"
              onClick={() => {
                setMode(tab);
                setError(null);
              }}
              className={`rounded-md py-1.5 text-sm font-medium focus:outline-none focus:ring-2 focus:ring-leaf ${
                mode === tab ? "bg-leaf text-white dark:text-surface" : "text-muted"
              }`}
            >
              {tab === "login" ? "Log in" : "Sign up"}
            </button>
          ))}
        </div>

        <form onSubmit={onSubmit} className="mt-5 space-y-4">
          <div>
            <label htmlFor="email" className="block text-sm font-medium text-ink">
              Email
            </label>
            <input
              id="email"
              name="email"
              type="email"
              autoComplete="email"
              required
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              className="mt-1 w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm text-ink focus:outline-none focus:ring-2 focus:ring-leaf"
            />
          </div>

          <div>
            <label htmlFor="password" className="block text-sm font-medium text-ink">
              Password {mode === "signup" && <span className="text-xs text-muted">(min 10 chars)</span>}
            </label>
            <input
              id="password"
              name="password"
              type="password"
              autoComplete={mode === "login" ? "current-password" : "new-password"}
              required
              minLength={mode === "signup" ? 10 : 1}
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              className="mt-1 w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm text-ink focus:outline-none focus:ring-2 focus:ring-leaf"
            />
          </div>

          {mode === "signup" && (
            <>
              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label htmlFor="diet" className="block text-sm font-medium text-ink">
                    Diet
                  </label>
                  <select
                    id="diet"
                    value={diet}
                    onChange={(e) => setDiet(e.target.value)}
                    className="mt-1 w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm text-ink focus:outline-none focus:ring-2 focus:ring-leaf"
                  >
                    {DIETS.map((d) => (
                      <option key={d} value={d}>
                        {d}
                      </option>
                    ))}
                  </select>
                </div>
                <div>
                  <label htmlFor="city" className="block text-sm font-medium text-ink">
                    City
                  </label>
                  <select
                    id="city"
                    value={city}
                    onChange={(e) => setCity(e.target.value)}
                    className="mt-1 w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm text-ink focus:outline-none focus:ring-2 focus:ring-leaf"
                  >
                    {CITIES.map((c) => (
                      <option key={c} value={c}>
                        {c}
                      </option>
                    ))}
                  </select>
                </div>
              </div>

              <div>
                <span className="block text-sm font-medium text-ink">Allergens</span>
                <div className="mt-1.5 flex flex-wrap gap-2">
                  {ALLERGENS.map((al) => {
                    const active = allergens.includes(al);
                    return (
                      <button
                        key={al}
                        type="button"
                        onClick={() => toggleAllergen(al)}
                        aria-pressed={active}
                        className={`rounded-full border px-2.5 py-1 text-xs font-medium focus:outline-none focus:ring-2 focus:ring-leaf ${
                          active
                            ? "border-chilli bg-chilli/10 text-chilli"
                            : "border-border text-muted"
                        }`}
                      >
                        {al}
                      </button>
                    );
                  })}
                </div>
              </div>

              <div>
                <label htmlFor="budget" className="block text-sm font-medium text-ink">
                  Default budget (₹, optional)
                </label>
                <input
                  id="budget"
                  type="number"
                  min={1}
                  placeholder="e.g. 500"
                  value={budget}
                  onChange={(e) => setBudget(e.target.value)}
                  className="mt-1 w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm text-ink tabular-nums focus:outline-none focus:ring-2 focus:ring-leaf"
                />
              </div>
            </>
          )}

          {error && (
            <div role="alert" className="rounded-lg border border-chilli/40 bg-chilli/10 px-3 py-2 text-sm text-chilli">
              {error}
            </div>
          )}

          <button
            type="submit"
            disabled={busy}
            className="w-full rounded-lg bg-leaf px-4 py-2.5 text-sm font-semibold text-white dark:text-surface disabled:opacity-50 focus:outline-none focus:ring-2 focus:ring-leaf"
          >
            {busy ? "Please wait..." : mode === "login" ? "Log in" : "Create account"}
          </button>
        </form>
      </div>
    </main>
  );
}
