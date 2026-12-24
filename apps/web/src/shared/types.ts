export interface ApiErrorShape {
  error: {
    code: string;
    message: string;
    details?: Record<string, unknown>;
  };
}

export interface Profile {
  user_id: string;
  diet: "veg" | "jain" | "eggetarian" | "nonveg";
  allergens: string[];
  city: string;
  address: string | null;
  lat: number;
  lng: number;
  default_budget: number | null;
}

export interface CartItem {
  dish_id: string;
  name: string;
  quantity: number;
  unit_price: number;
  line_total: number;
  prep_minutes: number;
  veg_type: "veg" | "egg" | "nonveg";
  allergens: string[];
}

export interface Cart {
  cart_id: string | null;
  restaurant_id: string | null;
  restaurant_name: string | null;
  extra_allergens: string[];
  version: number;
  items: CartItem[];
  total: number;
  eta_minutes: number | null;
  warnings: string[];
}

export interface OrderPreview {
  confirmation_id: string;
  restaurant_id: string;
  restaurant_name: string;
  items: { dish_id: string; name: string; unit_price: number; quantity: number }[];
  total: number;
  eta_minutes: number;
  expires_at: string;
  needs_high_value_ack: boolean;
  needs_budget_ack: boolean;
  address_snapshot: { city?: string; address?: string | null };
}

export interface OrderDetail {
  order_id: string;
  restaurant_id: string;
  restaurant_name: string | null;
  status: string;
  total: number;
  eta_minutes: number;
  address_snapshot: { city?: string; address?: string | null };
  placed_at: string;
  cancelled_at: string | null;
  items: { dish_id: string; name: string; unit_price: number; quantity: number }[];
  timeline: { status: string; at: string }[];
}

export const ORDER_STAGES = [
  "PLACED",
  "ACCEPTED",
  "PREPARING",
  "OUT_FOR_DELIVERY",
  "DELIVERED",
] as const;

export const TERMINAL_ORDER_STATUSES = new Set(["DELIVERED", "CANCELLED"]);

export type OrderStreamStatus = "live" | "reconnecting" | "interrupted" | "closed";

export interface ChatToolTrace {
  name: string;
  is_error?: boolean;
  status: "running" | "done" | "error";
  startedAt?: number;
  durationMs?: number;
  errorCode?: string;
}

export type TicketState =
  | "PREVIEW_READY"
  | "SUBMITTING"
  | "AWAITING_SECOND_APPROVAL"
  | "CONFIRMED"
  | "EXPIRED"
  | "INVALIDATED"
  | "FAILED";

export interface ChatMessageItem {
  id: string;
  role: "user" | "assistant";
  text: string;
  tools?: ChatToolTrace[];
  preview?: OrderPreview;
  orderPlaced?: { order_id: string; status: string; eta_minutes: number; total: number };
  errorMessage?: string;
}
