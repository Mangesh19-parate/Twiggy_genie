"use client";

import type { Cart } from "@/shared/types";

interface CartPanelProps {
  cart: Cart;
  busyDishId: string | null;
  onUpdateQty: (dishId: string, quantity: number) => void;
}

function vegLabel(vegType: "veg" | "egg" | "nonveg") {
  if (vegType === "veg") {
    return (
      <span className="inline-flex items-center rounded border border-leaf/50 px-1.5 py-0.5 text-[10px] font-semibold uppercase text-leaf">
        Veg
      </span>
    );
  }
  if (vegType === "egg") {
    return (
      <span className="inline-flex items-center rounded border border-turmeric/50 px-1.5 py-0.5 text-[10px] font-semibold uppercase text-turmeric">
        Egg
      </span>
    );
  }
  return (
    <span className="inline-flex items-center rounded border border-chilli/50 px-1.5 py-0.5 text-[10px] font-semibold uppercase text-chilli">
      Non-veg
    </span>
  );
}

export function CartPanel({ cart, busyDishId, onUpdateQty }: CartPanelProps) {
  return (
    <div className="flex h-full min-h-0 flex-col rounded-xl border border-border bg-panel p-4">
      <div className="flex items-center justify-between gap-2 border-b border-border pb-3">
        <div className="min-w-0 flex-1">
          <h2 className="text-base font-bold text-ink">Cart</h2>
          <p className="truncate text-xs text-muted">
            {cart.restaurant_name ?? "No restaurant selected"}
          </p>
        </div>
        {cart.eta_minutes !== null && (
          <span className="shrink-0 rounded-full bg-surface px-2.5 py-1 text-xs font-medium text-ink tabular-nums">
            ETA {cart.eta_minutes} min
          </span>
        )}
      </div>

      {cart.warnings.length > 0 && (
        <div role="alert" className="mt-3 rounded-lg border border-turmeric/40 bg-turmeric/10 p-2.5 text-xs text-turmeric">
          {cart.warnings.map((w, idx) => (
            <p key={idx}>{w}</p>
          ))}
        </div>
      )}

      <div className="mt-3 flex-1 space-y-3 overflow-y-auto">
        {cart.items.length === 0 ? (
          <p className="py-8 text-center text-sm text-muted">
            Your cart is empty. Ask Genie for a dish to begin.
          </p>
        ) : (
          cart.items.map((item) => {
            const disabled = busyDishId === item.dish_id;
            return (
              <div
                key={item.dish_id}
                className="flex items-start justify-between gap-2 border-b border-border/60 pb-3 last:border-0"
              >
                <div className="min-w-0 flex-1">
                  <div className="flex items-center gap-1.5">
                    {vegLabel(item.veg_type)}
                    <span className="truncate text-sm font-medium text-ink">
                      {item.name}
                    </span>
                  </div>
                  <div className="mt-1.5 flex items-center gap-2">
                    <button
                      type="button"
                      aria-label={`Decrease ${item.name}`}
                      disabled={disabled}
                      onClick={() => onUpdateQty(item.dish_id, item.quantity - 1)}
                      className="h-9 w-9 sm:h-7 sm:w-7 rounded border border-border text-sm font-medium text-ink hover:bg-surface disabled:opacity-50 focus:outline-none focus:ring-2 focus:ring-leaf"
                    >
                      −
                    </button>
                    <span className="w-5 text-center text-sm font-medium tabular-nums">
                      {item.quantity}
                    </span>
                    <button
                      type="button"
                      aria-label={`Increase ${item.name}`}
                      disabled={disabled}
                      onClick={() => onUpdateQty(item.dish_id, item.quantity + 1)}
                      className="h-9 w-9 sm:h-7 sm:w-7 rounded border border-border text-sm font-medium text-ink hover:bg-surface disabled:opacity-50 focus:outline-none focus:ring-2 focus:ring-leaf"
                    >
                      +
                    </button>
                    <button
                      type="button"
                      disabled={disabled}
                      onClick={() => onUpdateQty(item.dish_id, 0)}
                      className="ml-1 text-xs text-muted hover:text-chilli focus:outline-none focus:ring-2 focus:ring-leaf"
                    >
                      remove
                    </button>
                  </div>
                </div>
                <span className="text-sm font-semibold text-ink tabular-nums">
                  ₹{item.line_total}
                </span>
              </div>
            );
          })
        )}
      </div>

      <div className="mt-4 border-t border-border pt-3">
        <div className="flex items-center justify-between text-sm font-bold text-ink">
          <span>Food subtotal</span>
          <span className="tabular-nums">₹{cart.total}</span>
        </div>
        <p className="mt-1 text-[11px] text-muted">Taxes and fees calculated at checkout.</p>
      </div>
    </div>
  );
}
