"use client";

import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { apiFetch, ApiClientError } from "@/shared/api";
import { Nav } from "@/shared/Nav";
import type { Profile } from "@/shared/types";

const CITIES = ["Bengaluru", "Mumbai", "Delhi", "Hyderabad", "Chennai", "Pune"];
const DIETS: Profile["diet"][] = ["veg", "jain", "eggetarian", "nonveg"];
const ALLERGENS = ["peanut", "tree_nut", "dairy", "soy", "gluten", "egg", "shellfish"];

export function ProfileScreen() {
  const router = useRouter();
  const [profile, setProfile] = useState<Profile | null>(null);
  const [diet, setDiet] = useState<Profile["diet"]>("veg");
  const [allergens, setAllergens] = useState<string[]>([]);
  const [city, setCity] = useState("Bengaluru");
  const [address, setAddress] = useState("");
  const [budget, setBudget] = useState("");
  const [status, setStatus] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    apiFetch<Profile>("/api/profile")
      .then((p) => {
        setProfile(p);
        setDiet(p.diet);
        setAllergens(p.allergens);
        setCity(p.city);
        setAddress(p.address ?? "");
        setBudget(p.default_budget ? String(p.default_budget) : "");
      })
      .catch((err) => {
        if (err instanceof ApiClientError && err.status === 401) {
          router.push("/login");
        } else {
          setError("Could not load profile.");
        }
      });
  }, [router]);

  function toggleAllergen(item: string) {
    setAllergens((prev) =>
      prev.includes(item) ? prev.filter((x) => x !== item) : [...prev, item]
    );
  }

  async function onSave(e: React.FormEvent) {
    e.preventDefault();
    setSaving(true);
    setStatus(null);
    setError(null);
    try {
      const updated = await apiFetch<Profile>("/api/profile", {
        method: "PUT",
        body: JSON.stringify({
          diet,
          allergens,
          city,
          address: address.trim() || null,
          default_budget: budget ? Number(budget) : null,
        }),
      });
      setProfile(updated);
      setStatus("Profile saved.");
    } catch (err) {
      setError(err instanceof ApiClientError ? err.message : "Failed to save.");
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="min-h-screen flex flex-col">
      <Nav />
      <main className="mx-auto w-full max-w-xl flex-1 px-4 py-8">
        <div className="rounded-xl border border-border bg-panel p-6">
          <h1 className="text-xl font-bold text-ink">Dietary & delivery profile</h1>
          <p className="mt-1 text-sm text-muted">
            Every search, cart addition, and order check enforces these rules in server code.
          </p>

          {!profile && !error ? (
            <p className="mt-6 text-sm text-muted">Loading profile...</p>
          ) : (
            <form onSubmit={onSave} className="mt-6 space-y-5">
              <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                <div>
                  <label htmlFor="diet" className="block text-sm font-medium text-ink">
                    Diet
                  </label>
                  <select
                    id="diet"
                    value={diet}
                    onChange={(e) => setDiet(e.target.value as Profile["diet"])}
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
                <span className="block text-sm font-medium text-ink">Allergens to block</span>
                <div className="mt-2 flex flex-wrap gap-2">
                  {ALLERGENS.map((al) => {
                    const active = allergens.includes(al);
                    return (
                      <button
                        key={al}
                        type="button"
                        onClick={() => toggleAllergen(al)}
                        aria-pressed={active}
                        className={`rounded-full border px-3 py-1 text-xs font-medium focus:outline-none focus:ring-2 focus:ring-leaf ${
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
                <label htmlFor="address" className="block text-sm font-medium text-ink">
                  Delivery address
                </label>
                <input
                  id="address"
                  type="text"
                  value={address}
                  onChange={(e) => setAddress(e.target.value)}
                  placeholder="Street, neighbourhood"
                  className="mt-1 w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm text-ink focus:outline-none focus:ring-2 focus:ring-leaf"
                />
              </div>

              <div>
                <label htmlFor="budget" className="block text-sm font-medium text-ink">
                  Default budget (₹)
                </label>
                <input
                  id="budget"
                  type="number"
                  min={1}
                  value={budget}
                  onChange={(e) => setBudget(e.target.value)}
                  placeholder="Optional warning threshold"
                  className="mt-1 w-full rounded-lg border border-border bg-surface px-3 py-2 text-sm text-ink tabular-nums focus:outline-none focus:ring-2 focus:ring-leaf"
                />
              </div>

              {error && (
                <div role="alert" className="rounded-lg border border-chilli/40 bg-chilli/10 px-3 py-2 text-sm text-chilli">
                  {error}
                </div>
              )}
              {status && (
                <div role="status" className="rounded-lg border border-leaf/40 bg-leaf/10 px-3 py-2 text-sm text-leaf">
                  {status}
                </div>
              )}

              <button
                type="submit"
                disabled={saving}
                className="rounded-lg bg-leaf px-5 py-2.5 text-sm font-semibold text-white dark:text-surface disabled:opacity-50 focus:outline-none focus:ring-2 focus:ring-leaf"
              >
                {saving ? "Saving..." : "Save profile"}
              </button>
            </form>
          )}
        </div>
      </main>
    </div>
  );
}
