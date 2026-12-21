"use client";

import { useEffect, useState } from "react";
import type { OrderPreview } from "@/shared/types";

interface OrderTicketProps {
  preview: OrderPreview;
  confirmed: boolean;
  onConfirm: () => void;
}

export function OrderTicket({ preview, confirmed, onConfirm }: OrderTicketProps) {
  const [secondsLeft, setSecondsLeft] = useState<number>(() =>
    Math.max(0, Math.floor((new Date(preview.expires_at).getTime() - Date.now()) / 1000))
  );

  useEffect(() => {
    const timer = setInterval(() => {
      const rem = Math.max(
        0,
        Math.floor((new Date(preview.expires_at).getTime() - Date.now()) / 1000)
      );
      setSecondsLeft(rem);
    }, 1000);
    return () => clearInterval(timer);
  }, [preview.expires_at]);

  const expired = secondsLeft <= 0 && !confirmed;
  const mins = String(Math.floor(secondsLeft / 60)).padStart(2, "0");
  const secs = String(secondsLeft % 60).padStart(2, "0");

  return (
    <div className="mt-3 rounded-lg border-2 border-dashed border-border bg-surface p-4 font-mono text-xs text-ink">
      <div className="flex items-center justify-between border-b border-dashed border-border pb-2">
        <span className="font-sans text-xs font-bold uppercase tracking-wider text-leaf">
          Kitchen Order Ticket
        </span>
        <span className="tabular-nums text-muted">
          {confirmed ? "Confirmed" : expired ? "Expired" : `Expires ${mins}:${secs}`}
        </span>
      </div>

      <p className="mt-2 font-sans text-sm font-semibold text-ink">
        {preview.restaurant_name}
      </p>

      <ul className="mt-2 space-y-1 border-b border-dashed border-border pb-2">
        {preview.items.map((it) => (
          <li key={it.dish_id} className="flex justify-between gap-2">
            <span>
              {it.quantity} × {it.name}
            </span>
            <span className="tabular-nums">₹{it.unit_price * it.quantity}</span>
          </li>
        ))}
      </ul>

      <div className="mt-2 space-y-1">
        <div className="flex justify-between font-bold">
          <span>TOTAL</span>
          <span className="tabular-nums">₹{preview.total}</span>
        </div>
        <div className="flex justify-between text-muted">
          <span>ETA</span>
          <span className="tabular-nums">{preview.eta_minutes} min</span>
        </div>
        <div className="flex justify-between text-muted">
          <span>DELIVER TO</span>
          <span className="truncate text-right">
            {preview.address_snapshot.address || preview.address_snapshot.city || "Saved city"}
          </span>
        </div>
      </div>

      {(preview.needs_high_value_ack || preview.needs_budget_ack) && (
        <div className="mt-3 rounded border border-turmeric/50 bg-turmeric/10 p-2 font-sans text-xs text-turmeric">
          {preview.needs_high_value_ack && <p>High-value order (&gt; ₹2,000) — explicit confirmation required.</p>}
          {preview.needs_budget_ack && <p>Exceeds your default profile budget — confirm to proceed.</p>}
        </div>
      )}

      {expired ? (
        <p className="mt-3 font-sans text-xs font-medium text-chilli">
          This preview expired. Get a new one.
        </p>
      ) : (
        !confirmed && (
          <button
            type="button"
            onClick={onConfirm}
            className="mt-3 w-full rounded-md bg-leaf px-3 py-2 font-sans text-sm font-semibold text-white dark:text-surface focus:outline-none focus:ring-2 focus:ring-leaf"
          >
            Confirm &amp; place order
          </button>
        )
      )}
    </div>
  );
}
