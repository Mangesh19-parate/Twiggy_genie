"use client";

import { useEffect, useState } from "react";
import type { OrderPreview, TicketState } from "@/shared/types";

interface OrderTicketProps {
  preview: OrderPreview;
  state: TicketState;
  errorMessage?: string;
  disabled?: boolean;
  onConfirm: () => void;
  onConfirmSecond: () => void;
  onRequestNewPreview: () => void;
}

const BADGE_LABELS: Record<TicketState, string> = {
  PREVIEW_READY: "Ready",
  SUBMITTING: "Confirming...",
  AWAITING_SECOND_APPROVAL: "Second approval needed",
  CONFIRMED: "Confirmed",
  EXPIRED: "Expired",
  INVALIDATED: "Outdated",
  FAILED: "Failed",
};

export function OrderTicket({
  preview,
  state,
  errorMessage,
  disabled = false,
  onConfirm,
  onConfirmSecond,
  onRequestNewPreview,
}: OrderTicketProps) {
  const [secondsLeft, setSecondsLeft] = useState<number>(() =>
    Math.max(0, Math.floor((new Date(preview.expires_at).getTime() - Date.now()) / 1000))
  );

  useEffect(() => {
    const update = () => {
      const rem = Math.max(
        0,
        Math.floor((new Date(preview.expires_at).getTime() - Date.now()) / 1000)
      );
      setSecondsLeft(rem);
    };
    update();
    const timer = setInterval(update, 1000);
    return () => clearInterval(timer);
  }, [preview.expires_at]);

  const timerExpired =
    secondsLeft <= 0 &&
    state !== "CONFIRMED" &&
    state !== "INVALIDATED" &&
    state !== "SUBMITTING";
  const effectiveState: TicketState = timerExpired ? "EXPIRED" : state;
  const mins = String(Math.floor(secondsLeft / 60)).padStart(2, "0");
  const secs = String(secondsLeft % 60).padStart(2, "0");
  const needsSecond = preview.needs_high_value_ack || preview.needs_budget_ack;

  const statusText =
    effectiveState === "PREVIEW_READY"
      ? `Expires ${mins}:${secs}`
      : BADGE_LABELS[effectiveState];

  return (
    <div
      data-testid={`order-ticket-${preview.confirmation_id}`}
      data-ticket-state={effectiveState}
      className="mt-3 rounded-lg border-2 border-dashed border-border bg-surface p-4 font-mono text-xs text-ink"
    >
      <div className="flex items-center justify-between gap-2 border-b border-dashed border-border pb-2">
        <span className="font-sans text-xs font-bold uppercase tracking-wider text-leaf">
          Kitchen Order Ticket
        </span>
        <span
          className={`tabular-nums ${
            effectiveState === "CONFIRMED"
              ? "font-semibold text-leaf"
              : effectiveState === "EXPIRED" || effectiveState === "FAILED"
                ? "font-semibold text-chilli"
                : effectiveState === "AWAITING_SECOND_APPROVAL"
                  ? "font-semibold text-turmeric"
                  : "text-muted"
          }`}
        >
          {statusText}
        </span>
      </div>

      <p className="mt-2 break-words font-sans text-sm font-semibold text-ink">
        {preview.restaurant_name}
      </p>

      <ul className="mt-2 space-y-1 border-b border-dashed border-border pb-2">
        {preview.items.map((it) => (
          <li key={it.dish_id} className="flex justify-between gap-2">
            <span className="min-w-0 break-words">
              {it.quantity} × {it.name}
            </span>
            <span className="shrink-0 tabular-nums">₹{it.unit_price * it.quantity}</span>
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

      {needsSecond && effectiveState !== "CONFIRMED" && (
        <div className="mt-3 rounded border border-turmeric/50 bg-turmeric/10 p-2 font-sans text-xs text-turmeric">
          {preview.needs_high_value_ack && (
            <p>High-value order (&gt; ₹2,000) — separate second approval for ₹{preview.total} required.</p>
          )}
          {preview.needs_budget_ack && (
            <p>Exceeds your default profile budget — separate confirmation for ₹{preview.total} required.</p>
          )}
        </div>
      )}

      {effectiveState === "CONFIRMED" && (
        <p role="status" className="mt-3 font-sans text-xs font-semibold text-leaf">
          Order confirmed by server.
        </p>
      )}

      {effectiveState === "INVALIDATED" && (
        <div className="mt-3 space-y-2">
          <p role="status" className="font-sans text-xs font-medium text-muted">
            Cart or preview changed. This ticket is no longer valid.
          </p>
          <button
            type="button"
            disabled={disabled}
            onClick={onRequestNewPreview}
            className="w-full rounded-md border border-border bg-panel px-3 py-2 font-sans text-xs font-semibold text-ink hover:border-leaf disabled:opacity-50 focus:outline-none focus:ring-2 focus:ring-leaf"
          >
            Request new preview
          </button>
        </div>
      )}

      {effectiveState === "EXPIRED" && (
        <div className="mt-3 space-y-2">
          <p role="alert" className="font-sans text-xs font-medium text-chilli">
            This preview expired. Request a new preview to continue.
          </p>
          <button
            type="button"
            disabled={disabled}
            onClick={onRequestNewPreview}
            className="w-full rounded-md border border-border bg-panel px-3 py-2 font-sans text-xs font-semibold text-ink hover:border-leaf disabled:opacity-50 focus:outline-none focus:ring-2 focus:ring-leaf"
          >
            Request new preview
          </button>
        </div>
      )}

      {effectiveState === "FAILED" && (
        <div className="mt-3 space-y-2">
          <p role="alert" className="font-sans text-xs font-medium text-chilli">
            {errorMessage || "Could not place order. Check your cart or try again."}
          </p>
          <div className="flex gap-2">
            <button
              type="button"
              disabled={disabled}
              onClick={needsSecond ? onConfirmSecond : onConfirm}
              className="flex-1 rounded-md bg-leaf px-3 py-2 font-sans text-xs font-semibold text-white dark:text-surface disabled:opacity-50 focus:outline-none focus:ring-2 focus:ring-leaf"
            >
              Retry ₹{preview.total}
            </button>
            <button
              type="button"
              disabled={disabled}
              onClick={onRequestNewPreview}
              className="flex-1 rounded-md border border-border bg-panel px-3 py-2 font-sans text-xs font-semibold text-ink hover:border-leaf disabled:opacity-50 focus:outline-none focus:ring-2 focus:ring-leaf"
            >
              New preview
            </button>
          </div>
        </div>
      )}

      {effectiveState === "AWAITING_SECOND_APPROVAL" && (
        <div className="mt-3 space-y-2">
          <p role="status" className="font-sans text-xs font-medium text-turmeric">
            Confirm the exact total of ₹{preview.total} to place this order.
          </p>
          <button
            type="button"
            disabled={disabled}
            onClick={onConfirmSecond}
            className="w-full rounded-md bg-leaf px-3 py-2 font-sans text-sm font-semibold text-white dark:text-surface disabled:opacity-50 focus:outline-none focus:ring-2 focus:ring-leaf"
          >
            Approve &amp; place ₹{preview.total}
          </button>
        </div>
      )}

      {(effectiveState === "PREVIEW_READY" || effectiveState === "SUBMITTING") && (
        <button
          type="button"
          disabled={disabled || effectiveState === "SUBMITTING"}
          aria-busy={effectiveState === "SUBMITTING"}
          onClick={onConfirm}
          className="mt-3 w-full rounded-md bg-leaf px-3 py-2 font-sans text-sm font-semibold text-white dark:text-surface disabled:opacity-50 focus:outline-none focus:ring-2 focus:ring-leaf"
        >
          {effectiveState === "SUBMITTING"
            ? "Confirming order..."
            : needsSecond
              ? `Continue to ₹${preview.total} approval`
              : "Confirm & place order"}
        </button>
      )}
    </div>
  );
}
