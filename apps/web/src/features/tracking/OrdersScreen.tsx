"use client";

import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { apiFetch, ApiClientError, subscribeOrderEvents } from "@/shared/api";
import { Nav } from "@/shared/Nav";
import { TERMINAL_ORDER_STATUSES, type OrderDetail, type OrderStreamStatus } from "@/shared/types";

const CANCELLABLE = new Set(["PLACED", "ACCEPTED"]);

export function OrdersScreen() {
  const router = useRouter();
  const [orders, setOrders] = useState<OrderDetail[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [streamStatus, setStreamStatus] = useState<Record<string, OrderStreamStatus>>({});
  const [streamEpoch, setStreamEpoch] = useState(0);

  useEffect(() => {
    apiFetch<OrderDetail[]>("/api/orders")
      .then(setOrders)
      .catch((err) => {
        if (err instanceof ApiClientError && err.status === 401) {
          router.push("/login");
        } else {
          setError("Could not load orders.");
        }
      })
      .finally(() => setLoading(false));
  }, [router]);

  const activeOrderIds = Array.from(
    new Set(
      orders
        .filter((o) => !TERMINAL_ORDER_STATUSES.has(o.status))
        .map((o) => o.order_id)
    )
  )
    .sort()
    .join(",");

  // Live SSE tracking for active orders
  useEffect(() => {
    if (!activeOrderIds) return;
    const cleanups = activeOrderIds.split(",").map((orderId) =>
      subscribeOrderEvents(orderId, {
        onUpdate: (updated) => {
          setOrders((prev) =>
            prev.map((o) => (o.order_id === updated.order_id ? updated : o))
          );
        },
        onStatusChange: (st) => {
          setStreamStatus((prev) => ({ ...prev, [orderId]: st }));
        },
      })
    );
    return () => {
      cleanups.forEach((fn) => fn());
    };
  }, [activeOrderIds, streamEpoch]);

  async function onCancel(orderId: string) {
    setError(null);
    try {
      await apiFetch(`/api/orders/${orderId}/cancel`, { method: "POST" });
      const fresh = await apiFetch<OrderDetail>(`/api/orders/${orderId}`);
      setOrders((prev) => prev.map((o) => (o.order_id === orderId ? fresh : o)));
    } catch (err) {
      setError(err instanceof ApiClientError ? err.message : "Could not cancel order.");
    }
  }

  return (
    <div className="flex min-h-screen flex-col">
      <Nav />
      <main className="mx-auto w-full max-w-3xl flex-1 px-4 py-8">
        <h1 className="text-xl font-bold text-ink">Orders &amp; live tracking</h1>

        {error && (
          <div role="alert" className="mt-4 rounded-lg border border-chilli/40 bg-chilli/10 p-3 text-sm text-chilli">
            {error}
          </div>
        )}

        {loading ? (
          <p className="mt-6 text-sm text-muted">Loading orders...</p>
        ) : orders.length === 0 ? (
          <p className="mt-6 text-sm text-muted">No orders placed yet.</p>
        ) : (
          <div className="mt-6 space-y-4" aria-live="polite">
            {orders.map((order) => (
              <article
                key={order.order_id}
                className="rounded-xl border border-border bg-panel p-5"
              >
                <div className="flex flex-wrap items-start justify-between gap-2">
                  <div className="min-w-0 flex-1">
                    <h2 className="break-words text-base font-bold text-ink">
                      {order.restaurant_name ?? order.restaurant_id}
                    </h2>
                    <p className="break-all font-mono text-xs text-muted">{order.order_id}</p>
                  </div>
                  <div className="flex shrink-0 items-center gap-2">
                    <span className="rounded-full bg-leaf/10 px-3 py-1 text-xs font-bold text-leaf">
                      {order.status}
                    </span>
                    <span className="text-sm font-bold text-ink tabular-nums">
                      ₹{order.total}
                    </span>
                  </div>
                </div>

                <ul className="mt-3 space-y-1 text-sm text-ink">
                  {order.items.map((it) => (
                    <li key={it.dish_id} className="flex justify-between">
                      <span>
                        {it.quantity} × {it.name}
                      </span>
                      <span className="tabular-nums">₹{it.unit_price * it.quantity}</span>
                    </li>
                  ))}
                </ul>

                <div className="mt-4 flex flex-wrap items-center justify-between gap-3 border-t border-border pt-3 text-xs text-muted">
                  <div className="flex flex-wrap gap-2">
                    {order.timeline.map((step) => (
                      <span
                        key={step.status}
                        className="rounded bg-surface px-2 py-0.5 font-medium text-ink"
                      >
                        {step.status}
                      </span>
                    ))}
                  </div>
                  {streamStatus[order.order_id] === "interrupted" && (
                    <button
                      type="button"
                      onClick={() => setStreamEpoch((n) => n + 1)}
                      className="rounded-md border border-border px-3 py-1 font-semibold text-ink hover:border-leaf focus:outline-none focus:ring-2 focus:ring-leaf"
                    >
                      Reconnect live updates
                    </button>
                  )}
                  {CANCELLABLE.has(order.status) && (
                    <button
                      type="button"
                      onClick={() => void onCancel(order.order_id)}
                      className="rounded-md border border-chilli px-3 py-1 font-semibold text-chilli hover:bg-chilli/10 focus:outline-none focus:ring-2 focus:ring-chilli"
                    >
                      Cancel order
                    </button>
                  )}
                </div>
              </article>
            ))}
          </div>
        )}
      </main>
    </div>
  );
}
