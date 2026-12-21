"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { CartPanel } from "@/features/cart/CartPanel";
import { apiFetch, ApiClientError, streamChat } from "@/shared/api";
import { Nav } from "@/shared/Nav";
import type {
  Cart,
  ChatMessageItem,
  ChatToolTrace,
  OrderPreview,
  Profile,
} from "@/shared/types";
import { OrderTicket } from "./OrderTicket";

const TOOL_LABELS: Record<string, string> = {
  search_restaurants: "Searching menus",
  get_menu: "Checking menu",
  add_to_cart: "Adding to cart",
  update_cart_item: "Updating cart",
  view_cart: "Checking cart",
  preview_order: "Preparing order ticket",
  place_order: "Placing order",
  track_order: "Checking order status",
  cancel_order: "Cancelling order",
};

const EMPTY_CART: Cart = {
  cart_id: null,
  restaurant_id: null,
  restaurant_name: null,
  extra_allergens: [],
  version: 0,
  items: [],
  total: 0,
  eta_minutes: null,
  warnings: [],
};

function examplePrompts(profile: Profile): string[] {
  const dietWord = profile.diet === "nonveg" ? "biryani or curry" : "spicy veg meal";
  const allergy = profile.allergens[0] ? `, no ${profile.allergens[0]}` : "";
  return [
    `Find ${dietWord} in ${profile.city} under ₹350 in 35 minutes${allergy}`,
    `Show top rated South Indian options in ${profile.city}`,
    `Order my usual or suggest a quick dinner under ₹400`,
  ];
}

export function ChatWorkspace() {
  const router = useRouter();
  const [profile, setProfile] = useState<Profile | null>(null);
  const [cart, setCart] = useState<Cart>(EMPTY_CART);
  const [messages, setMessages] = useState<ChatMessageItem[]>([]);
  const [sessionId, setSessionId] = useState<string | null>(null);
  const [input, setInput] = useState("");
  const [sending, setSending] = useState(false);
  const [busyDishId, setBusyDishId] = useState<string | null>(null);
  const [mobileCartOpen, setMobileCartOpen] = useState(false);
  const [confirmedIds, setConfirmedIds] = useState<Set<string>>(new Set());

  const refreshCart = useCallback(async () => {
    try {
      const data = await apiFetch<Cart>("/api/cart");
      setCart(data);
    } catch {
      // ignore transient cart refresh issues
    }
  }, []);

  useEffect(() => {
    Promise.all([apiFetch<Profile>("/api/profile"), apiFetch<Cart>("/api/cart")])
      .then(([p, c]) => {
        setProfile(p);
        setCart(c);
      })
      .catch((err) => {
        if (err instanceof ApiClientError && err.status === 401) {
          router.push("/login");
        }
      });
  }, [router]);

  async function handleUpdateQty(dishId: string, quantity: number) {
    setBusyDishId(dishId);
    try {
      const next = await apiFetch<Cart>(`/api/cart/items/${dishId}`, {
        method: "PATCH",
        body: JSON.stringify({ quantity }),
      });
      setCart(next);
    } finally {
      setBusyDishId(null);
    }
  }

  async function sendMessage(text: string) {
    const trimmed = text.trim();
    if (!trimmed || sending) return;
    setInput("");
    setSending(true);

    const userMsgId = crypto.randomUUID();
    const asstMsgId = crypto.randomUUID();
    setMessages((prev) => [
      ...prev,
      { id: userMsgId, role: "user", text: trimmed },
      { id: asstMsgId, role: "assistant", text: "", tools: [] },
    ]);

    try {
      await streamChat({ message: trimmed, session_id: sessionId }, (event, data) => {
        setMessages((prev) =>
          prev.map((m) => {
            if (m.id !== asstMsgId) return m;
            if (event === "tool_start") {
              const name = String(data.name ?? "");
              const nextTool: ChatToolTrace = { name, status: "running" };
              return { ...m, tools: [...(m.tools ?? []), nextTool] };
            }
            if (event === "tool_result") {
              const name = String(data.name ?? "");
              const isErr = Boolean(data.is_error);
              const tools = (m.tools ?? []).map((t, i, arr) =>
                i === arr.length - 1 && t.name === name && t.status === "running"
                  ? { ...t, status: (isErr ? "error" : "done") as "error" | "done", is_error: isErr }
                  : t
              );
              return { ...m, tools };
            }
            if (event === "preview") {
              return { ...m, preview: data as unknown as OrderPreview };
            }
            if (event === "order_placed") {
              const placed = data as {
                order_id: string;
                status: string;
                eta_minutes: number;
                total: number;
              };
              setConfirmedIds((old) => new Set(old).add("latest"));
              return { ...m, orderPlaced: placed };
            }
            if (event === "text_delta") {
              return { ...m, text: m.text + String(data.delta ?? "") };
            }
            if (event === "error") {
              return {
                ...m,
                errorMessage: String(data.message ?? "Something went wrong."),
              };
            }
            if (event === "done" && data.session_id) {
              setSessionId(String(data.session_id));
            }
            return m;
          })
        );
      });
    } catch (err) {
      const msg = err instanceof ApiClientError ? err.message : "Failed to send message.";
      setMessages((prev) =>
        prev.map((m) => (m.id === asstMsgId ? { ...m, errorMessage: msg } : m))
      );
    } finally {
      setSending(false);
      await refreshCart();
    }
  }

  function onSubmit(e: React.FormEvent) {
    e.preventDefault();
    void sendMessage(input);
  }

  const totalCount = cart.items.reduce((acc, it) => acc + it.quantity, 0);

  return (
    <div className="flex min-h-screen flex-col">
      <Nav />
      <div className="mx-auto grid w-full max-w-6xl flex-1 grid-cols-1 gap-4 px-4 py-4 pb-20 lg:grid-cols-[1fr_340px] lg:pb-4">
        <section className="flex min-h-[70vh] flex-col rounded-xl border border-border bg-panel">
          <div className="flex flex-wrap items-center gap-2 border-b border-border px-4 py-3">
            {profile ? (
              <>
                <span className="rounded-full bg-leaf/10 px-2.5 py-0.5 text-xs font-semibold text-leaf">
                  {profile.diet}
                </span>
                <span className="rounded-full bg-surface px-2.5 py-0.5 text-xs font-medium text-ink">
                  {profile.city}
                </span>
                {profile.allergens.map((al) => (
                  <span
                    key={al}
                    className="rounded-full bg-chilli/10 px-2.5 py-0.5 text-xs font-medium text-chilli"
                  >
                    No {al}
                  </span>
                ))}
                {profile.default_budget && (
                  <span className="rounded-full bg-surface px-2.5 py-0.5 text-xs text-muted tabular-nums">
                    Budget ₹{profile.default_budget}
                  </span>
                )}
              </>
            ) : (
              <span className="text-xs text-muted">Loading profile...</span>
            )}
          </div>

          <div
            className="flex-1 space-y-4 overflow-y-auto p-4"
            aria-live="polite"
            aria-relevant="additions text"
          >
            {messages.length === 0 && profile && (
              <div className="py-8">
                <h1 className="text-lg font-bold text-ink">What are you craving?</h1>
                <p className="mt-1 text-sm text-muted">
                  Genie checks your dietary profile and asks before placing any order.
                </p>
                <div className="mt-4 grid gap-2">
                  {examplePrompts(profile).map((prompt) => (
                    <button
                      key={prompt}
                      type="button"
                      onClick={() => void sendMessage(prompt)}
                      className="rounded-lg border border-border bg-surface px-3.5 py-2.5 text-left text-sm text-ink hover:border-leaf focus:outline-none focus:ring-2 focus:ring-leaf"
                    >
                      {prompt}
                    </button>
                  ))}
                </div>
              </div>
            )}

            {messages.map((msg) => (
              <div
                key={msg.id}
                className={`flex flex-col ${
                  msg.role === "user" ? "items-end" : "items-start"
                }`}
              >
                <div
                  className={`max-w-[85%] rounded-xl px-4 py-2.5 text-sm ${
                    msg.role === "user"
                      ? "bg-leaf text-white dark:text-surface"
                      : "border border-border bg-surface text-ink"
                  }`}
                >
                  {msg.tools && msg.tools.length > 0 && (
                    <div className="mb-2 space-y-1 border-b border-border/70 pb-2 text-xs text-muted">
                      {msg.tools.map((t, idx) => (
                        <div key={idx} className="flex items-center gap-1.5">
                          <span aria-hidden="true">
                            {t.status === "running" ? "▸" : t.status === "error" ? "!" : "✓"}
                          </span>
                          <span>{TOOL_LABELS[t.name] ?? t.name}</span>
                        </div>
                      ))}
                    </div>
                  )}

                  {msg.text ? (
                    <p className="whitespace-pre-wrap">{msg.text}</p>
                  ) : (
                    msg.role === "assistant" &&
                    !msg.errorMessage &&
                    sending && <p className="text-muted">Thinking...</p>
                  )}

                  {msg.errorMessage && (
                    <p role="alert" className="mt-1 font-medium text-chilli">
                      {msg.errorMessage}
                    </p>
                  )}

                  {msg.preview && (
                    <OrderTicket
                      preview={msg.preview}
                      confirmed={
                        confirmedIds.has(msg.preview.confirmation_id) ||
                        confirmedIds.has("latest")
                      }
                      onConfirm={() => {
                        setConfirmedIds((old) =>
                          new Set(old).add(msg.preview!.confirmation_id)
                        );
                        void sendMessage("yes");
                      }}
                    />
                  )}

                  {msg.orderPlaced && (
                    <div className="mt-2 rounded-lg border border-leaf/40 bg-leaf/10 p-2.5 text-xs text-leaf">
                      <p className="font-semibold">
                        Order placed · ETA {msg.orderPlaced.eta_minutes} min
                      </p>
                      <Link
                        href="/orders"
                        className="mt-1 inline-block font-semibold underline focus:outline-none focus:ring-2 focus:ring-leaf"
                      >
                        Track live order →
                      </Link>
                    </div>
                  )}
                </div>
              </div>
            ))}
          </div>

          <form onSubmit={onSubmit} className="flex gap-2 border-t border-border p-3">
            <input
              type="text"
              value={input}
              onChange={(e) => setInput(e.target.value)}
              placeholder="Ask for spicy veg under ₹300, or reply yes to confirm..."
              aria-label="Message Genie"
              className="flex-1 rounded-lg border border-border bg-surface px-3.5 py-2.5 text-sm text-ink focus:outline-none focus:ring-2 focus:ring-leaf"
            />
            <button
              type="submit"
              disabled={sending || !input.trim()}
              className="rounded-lg bg-leaf px-4 py-2.5 text-sm font-semibold text-white dark:text-surface disabled:opacity-50 focus:outline-none focus:ring-2 focus:ring-leaf"
            >
              Send
            </button>
          </form>
        </section>

        <aside className="hidden lg:block">
          <CartPanel cart={cart} busyDishId={busyDishId} onUpdateQty={handleUpdateQty} />
        </aside>
      </div>

      {/* Mobile cart bottom bar */}
      <div className="fixed inset-x-0 bottom-0 border-t border-border bg-panel px-4 py-3 lg:hidden">
        <button
          type="button"
          onClick={() => setMobileCartOpen(true)}
          className="flex w-full items-center justify-between rounded-lg bg-leaf px-4 py-2.5 text-sm font-semibold text-white dark:text-surface focus:outline-none focus:ring-2 focus:ring-leaf"
        >
          <span>Cart ({totalCount})</span>
          <span className="tabular-nums">₹{cart.total}</span>
        </button>
      </div>

      {mobileCartOpen && (
        <div className="fixed inset-0 z-50 flex items-end bg-black/50 lg:hidden">
          <div className="max-h-[80vh] w-full rounded-t-2xl bg-panel p-4">
            <div className="mb-2 flex justify-end">
              <button
                type="button"
                onClick={() => setMobileCartOpen(false)}
                className="rounded px-2 py-1 text-sm text-muted hover:text-ink"
              >
                Close
              </button>
            </div>
            <CartPanel cart={cart} busyDishId={busyDishId} onUpdateQty={handleUpdateQty} />
          </div>
        </div>
      )}
    </div>
  );
}
