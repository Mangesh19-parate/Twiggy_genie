import { TERMINAL_ORDER_STATUSES, type ApiErrorShape, type OrderDetail, type OrderStreamStatus } from "./types";

export class ApiClientError extends Error {
  code: string;
  status: number;
  details: Record<string, unknown>;

  constructor(code: string, message: string, status: number, details: Record<string, unknown> = {}) {
    super(message);
    this.code = code;
    this.status = status;
    this.details = details;
  }
}

export async function apiFetch<T>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers);
  if (init.body && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  const res = await fetch(path, {
    ...init,
    credentials: "include",
    headers,
  });

  if (!res.ok) {
    let parsed: ApiErrorShape | null = null;
    try {
      parsed = (await res.json()) as ApiErrorShape;
    } catch {
      parsed = null;
    }
    if (parsed?.error) {
      throw new ApiClientError(
        parsed.error.code,
        parsed.error.message,
        res.status,
        parsed.error.details ?? {}
      );
    }
    throw new ApiClientError("HTTP_ERROR", `Request failed (${res.status})`, res.status);
  }
  return (await res.json()) as T;
}

export async function streamChat(
  body: { message: string; session_id?: string | null },
  onEvent: (event: string, data: Record<string, unknown>) => void
): Promise<void> {
  const res = await fetch("/api/chat", {
    method: "POST",
    credentials: "include",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  if (!res.ok || !res.body) {
    let msg = `Chat failed (${res.status})`;
    try {
      const err = (await res.json()) as ApiErrorShape;
      msg = err.error?.message || msg;
    } catch {
      // ignore
    }
    throw new ApiClientError("CHAT_ERROR", msg, res.status);
  }

  const reader = res.body.getReader();
  const decoder = new TextDecoder();
  let buffer = "";
  const dispatchChunks = (rawChunks: string[]) => {
    for (const chunk of rawChunks) {
      const dataLine = chunk.split("\n").find((l) => l.startsWith("data: "));
      if (!dataLine) continue;
      const parsed = JSON.parse(dataLine.slice(6)) as {
        event: string;
        data: Record<string, unknown>;
      };
      onEvent(parsed.event, parsed.data);
    }
  };
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true }).replace(/\r\n/g, "\n");
    const chunks = buffer.split("\n\n");
    buffer = chunks.pop() ?? "";
    dispatchChunks(chunks);
  }
  if (buffer.trim()) {
    dispatchChunks([buffer]);
  }
}

/** Subscribe to an order SSE stream with deduplication, terminal close, and bounded backoff. */
export function subscribeOrderEvents(
  orderId: string,
  handlers: {
    onUpdate: (detail: OrderDetail) => void;
    onStatusChange?: (status: OrderStreamStatus) => void;
  }
): () => void {
  let closed = false;
  let es: EventSource | null = null;
  let retryTimer: ReturnType<typeof setTimeout> | null = null;
  let attempts = 0;
  let lastFingerprint = "";

  const closeCurrent = () => {
    if (retryTimer) {
      clearTimeout(retryTimer);
      retryTimer = null;
    }
    if (es) {
      es.close();
      es = null;
    }
  };

  const applyDetail = (detail: OrderDetail) => {
    const fp = `${detail.status}:${detail.timeline.length}:${detail.cancelled_at ?? ""}`;
    if (fp !== lastFingerprint) {
      lastFingerprint = fp;
      handlers.onUpdate(detail);
    }
    if (TERMINAL_ORDER_STATUSES.has(detail.status)) {
      closed = true;
      closeCurrent();
      handlers.onStatusChange?.("closed");
      return true;
    }
    return false;
  };

  const connect = () => {
    if (closed) return;
    closeCurrent();
    const source = new EventSource(`/api/orders/${orderId}/events`);
    es = source;

    source.onopen = () => {
      attempts = 0;
      if (!closed) handlers.onStatusChange?.("live");
    };

    source.onmessage = (ev) => {
      attempts = 0;
      try {
        const detail = JSON.parse(ev.data) as OrderDetail;
        if (!closed && !applyDetail(detail)) {
          handlers.onStatusChange?.("live");
        }
      } catch {
        // ignore malformed frame
      }
    };

    source.onerror = () => {
      closeCurrent();
      if (closed) return;
      handlers.onStatusChange?.("reconnecting");
      void apiFetch<OrderDetail>(`/api/orders/${orderId}`)
        .then((fresh) => {
          if (closed) return;
          if (applyDetail(fresh)) return;
          attempts += 1;
          if (attempts > 2) {
            handlers.onStatusChange?.("interrupted");
            return;
          }
          const delay = Math.min(4000, 500 * 2 ** (attempts - 1));
          retryTimer = setTimeout(connect, delay);
        })
        .catch(() => {
          if (closed) return;
          attempts += 1;
          if (attempts > 2) {
            handlers.onStatusChange?.("interrupted");
            return;
          }
          const delay = Math.min(4000, 500 * 2 ** (attempts - 1));
          retryTimer = setTimeout(connect, delay);
        });
    };
  };

  connect();
  return () => {
    closed = true;
    closeCurrent();
  };
}
