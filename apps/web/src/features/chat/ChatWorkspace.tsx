"use client";

import Link from "next/link";
import { useCallback, useEffect, useRef, useState, useSyncExternalStore } from "react";
import { useRouter } from "next/navigation";
import { CartPanel } from "@/features/cart/CartPanel";
import { apiFetch, ApiClientError, streamChat, subscribeOrderEvents } from "@/shared/api";
import { Nav } from "@/shared/Nav";
import {
  getSpeechRecognitionCtor,
  isSpeechSynthesisSupported,
  mapSpeechError,
  sanitizeSpeechText,
  type BrowserSpeechRecognition,
  type VoiceLocale,
  type VoiceMicState,
} from "@/shared/voice";
import {
  ORDER_STAGES,
  TERMINAL_ORDER_STATUSES,
  type Cart,
  type ChatMessageItem,
  type ChatToolTrace,
  type OrderDetail,
  type OrderPreview,
  type OrderStreamStatus,
  type Profile,
  type TicketState,
} from "@/shared/types";
import { OrderTicket } from "./OrderTicket";

const TOOL_LABELS: Record<string, string> = {
  search_restaurants: "Searching restaurants",
  get_menu: "Checking dietary restrictions & menu",
  add_to_cart: "Updating cart & checking dietary restrictions",
  update_cart_item: "Updating cart",
  view_cart: "Checking cart & dietary restrictions",
  preview_order: "Preparing preview",
  place_order: "Placing order",
  track_order: "Tracking order",
  cancel_order: "Cancelling order",
};

const DIET_LABELS: Record<Profile["diet"], string> = {
  veg: "Vegetarian",
  jain: "Jain",
  eggetarian: "Eggetarian",
  nonveg: "Non-vegetarian",
};

const emptySubscribe = () => () => {};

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

const NON_TERMINAL_TICKETS = new Set<TicketState>([
  "PREVIEW_READY",
  "SUBMITTING",
  "AWAITING_SECOND_APPROVAL",
  "FAILED",
]);

function cartMatchesPreview(cart: Cart, preview: OrderPreview): boolean {
  if (cart.total !== preview.total || cart.items.length !== preview.items.length) {
    return false;
  }
  const qtyByDish = new Map(cart.items.map((it) => [it.dish_id, it.quantity]));
  return preview.items.every((it) => qtyByDish.get(it.dish_id) === it.quantity);
}

function isSimpleApprovalText(text: string): boolean {
  const low = text.trim().toLowerCase();
  return /^(yes|y|yep|yeah|yup|ok|okay|confirm|haan|han|haanji|kar\s*do|kardo)\b/.test(low) &&
    !/\b(but|lekin|make|change|add|remove|replace|instead|no|cancel)\b|\?/.test(low);
}

function renderFormattedText(text: string) {
  const parts = text.split(/(\*\*[^*]+\*\*)/g);
  return parts.map((part, idx) =>
    part.startsWith("**") && part.endsWith("**") && part.length > 4 ? (
      <strong key={idx} className="font-semibold">
        {part.slice(2, -2)}
      </strong>
    ) : (
      part
    )
  );
}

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
  const [ticketStates, setTicketStates] = useState<Record<string, TicketState>>({});
  const [ticketErrors, setTicketErrors] = useState<Record<string, string>>({});
  const [activePreviewId, setActivePreviewId] = useState<string | null>(null);
  const [liveOrders, setLiveOrders] = useState<Record<string, OrderDetail>>({});
  const [orderStreamStatus, setOrderStreamStatus] = useState<Record<string, OrderStreamStatus>>({});
  const [streamReconnectTick, setStreamReconnectTick] = useState(0);
  const [micState, setMicState] = useState<VoiceMicState>("idle");
  const [voiceLocale, setVoiceLocale] = useState<VoiceLocale>("en-IN");
  const [voiceNotice, setVoiceNotice] = useState<string | null>(null);
  const [voiceMuted, setVoiceMuted] = useState(false);
  const [speakingMsgId, setSpeakingMsgId] = useState<string | null>(null);
  const recognitionRef = useRef<BrowserSpeechRecognition | null>(null);
  const voiceSpokenIdsRef = useRef<Set<string>>(new Set());
  const speechSupported = useSyncExternalStore(
    emptySubscribe,
    () => Boolean(getSpeechRecognitionCtor()),
    () => false
  );
  const ttsSupported = useSyncExternalStore(
    emptySubscribe,
    () => isSpeechSynthesisSupported(),
    () => false
  );
  const effectiveMicState: VoiceMicState = speechSupported ? micState : "unsupported";

  const refreshCart = useCallback(async (): Promise<Cart | null> => {
    try {
      const data = await apiFetch<Cart>("/api/cart");
      setCart(data);
      return data;
    } catch {
      return null;
    }
  }, []);

  const [restoredUserId, setRestoredUserId] = useState<string | null>(null);

  useEffect(() => {
    Promise.all([apiFetch<Profile>("/api/profile"), apiFetch<Cart>("/api/cart")])
      .then(([p, c]) => {
        setProfile(p);
        setCart(c);
        try {
          const raw = window.sessionStorage.getItem(`tg_chat_${p.user_id}`);
          if (raw) {
            const saved = JSON.parse(raw) as {
              sessionId?: string | null;
              messages?: ChatMessageItem[];
              ticketStates?: Record<string, TicketState>;
              activePreviewId?: string | null;
              liveOrders?: Record<string, OrderDetail>;
            };
            if (saved.sessionId) setSessionId(saved.sessionId);
            if (Array.isArray(saved.messages)) setMessages(saved.messages);
            if (saved.ticketStates) setTicketStates(saved.ticketStates);
            if (saved.activePreviewId) setActivePreviewId(saved.activePreviewId);
            if (saved.liveOrders) setLiveOrders(saved.liveOrders);
          }
        } catch {
          // ignore malformed sessionStorage
        } finally {
          setRestoredUserId(p.user_id);
        }
      })
      .catch((err) => {
        if (err instanceof ApiClientError && err.status === 401) {
          router.push("/login");
        }
      });
  }, [router]);

  useEffect(() => {
    if (!profile || restoredUserId !== profile.user_id) return;
    try {
      window.sessionStorage.setItem(
        `tg_chat_${profile.user_id}`,
        JSON.stringify({ sessionId, messages, ticketStates, activePreviewId, liveOrders })
      );
    } catch {
      // ignore storage quota errors
    }
  }, [profile, restoredUserId, sessionId, messages, ticketStates, activePreviewId, liveOrders]);

  useEffect(() => {
    if (!mobileCartOpen) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key === "Escape") setMobileCartOpen(false);
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [mobileCartOpen]);

  const stopSpeaking = useCallback(() => {
    if (typeof window !== "undefined" && "speechSynthesis" in window) {
      window.speechSynthesis.cancel();
    }
    setSpeakingMsgId(null);
  }, []);

  const speakMessage = useCallback(
    (msgId: string, rawText: string) => {
      if (!isSpeechSynthesisSupported() || voiceMuted) return;
      const clean = sanitizeSpeechText(rawText);
      if (!clean) return;
      window.speechSynthesis.cancel();
      const utter = new SpeechSynthesisUtterance(clean);
      utter.lang = voiceLocale;
      utter.onend = () => setSpeakingMsgId((cur) => (cur === msgId ? null : cur));
      utter.onerror = () => setSpeakingMsgId((cur) => (cur === msgId ? null : cur));
      setSpeakingMsgId(msgId);
      window.speechSynthesis.speak(utter);
    },
    [voiceLocale, voiceMuted]
  );

  useEffect(() => {
    return () => {
      recognitionRef.current?.abort();
      if (typeof window !== "undefined" && "speechSynthesis" in window) {
        window.speechSynthesis.cancel();
      }
    };
  }, []);

  useEffect(() => {
    if (voiceMuted || sending) return;
    const last = messages[messages.length - 1];
    if (
      last &&
      last.role === "assistant" &&
      last.text &&
      !voiceSpokenIdsRef.current.has(last.id)
    ) {
      voiceSpokenIdsRef.current.add(last.id);
      speakMessage(last.id, last.text);
    }
  }, [messages, sending, voiceMuted, speakMessage]);

  function handleMicClick() {
    stopSpeaking();
    const Ctor = getSpeechRecognitionCtor();
    if (!Ctor) {
      setMicState("unsupported");
      setVoiceNotice("Speech input is not supported in this browser; text input remains available.");
      return;
    }
    if (micState === "listening") {
      setMicState("processing");
      setVoiceNotice("Processing speech...");
      recognitionRef.current?.stop();
      return;
    }
    try {
      recognitionRef.current?.abort();
      const rec = new Ctor();
      rec.lang = voiceLocale;
      rec.interimResults = true;
      rec.maxAlternatives = 1;
      rec.continuous = false;
      recognitionRef.current = rec;
      setMicState("listening");
      setVoiceNotice(`Listening (${voiceLocale}) — tap mic again to stop.`);

      let latestTranscript = "";
      let lowConfidence = false;

      rec.onstart = () => {
        setMicState("listening");
      };

      rec.onresult = (ev) => {
        let combined = "";
        let finalized = false;
        for (let i = 0; i < ev.results.length; i++) {
          const item = ev.results[i];
          const alt = item[0];
          if (alt?.transcript) {
            combined += `${alt.transcript} `;
            if (typeof alt.confidence === "number" && alt.confidence > 0 && alt.confidence < 0.7) {
              lowConfidence = true;
            }
          }
          if (item.isFinal) finalized = true;
        }
        latestTranscript = combined.trim();
        if (latestTranscript) {
          setInput(latestTranscript);
          setVoiceNotice(
            lowConfidence
              ? "Low confidence transcript — please inspect or edit before pressing Send."
              : finalized
                ? "Transcript ready — inspect or edit before pressing Send."
                : `Listening (${voiceLocale}): capturing speech...`
          );
        }
      };

      rec.onerror = (ev) => {
        const mapped = mapSpeechError(ev.error);
        setMicState(mapped.state);
        setVoiceNotice(mapped.message || null);
      };

      rec.onend = () => {
        recognitionRef.current = null;
        setMicState((cur) => {
          if (cur === "permission_denied" || cur === "unsupported" || cur === "error") {
            return cur;
          }
          return "idle";
        });
        if (latestTranscript) {
          setVoiceNotice((cur) =>
            cur && cur.startsWith("Low confidence")
              ? cur
              : "Transcript ready — inspect or edit before pressing Send."
          );
        } else {
          setVoiceNotice((cur) =>
            cur?.startsWith("Listening") || cur?.startsWith("Processing")
              ? "No speech captured. Tap mic to retry or type below."
              : cur
          );
        }
      };

      rec.start();
    } catch {
      setMicState("error");
      setVoiceNotice("Could not start microphone. Please use text input.");
    }
  }

  const activeChatOrderIds = Array.from(
    new Set(
      messages
        .map((m) => m.orderPlaced?.order_id)
        .filter((oid): oid is string => {
          if (!oid) return false;
          const st = liveOrders[oid]?.status ?? "PLACED";
          return !TERMINAL_ORDER_STATUSES.has(st);
        })
    )
  )
    .sort()
    .join(",");

  useEffect(() => {
    if (!activeChatOrderIds) return;
    const cleanups = activeChatOrderIds.split(",").map((orderId) =>
      subscribeOrderEvents(orderId, {
        onUpdate: (detail) => {
          setLiveOrders((prev) => ({ ...prev, [orderId]: detail }));
        },
        onStatusChange: (status) => {
          setOrderStreamStatus((prev) => ({ ...prev, [orderId]: status }));
        },
      })
    );
    return () => {
      cleanups.forEach((fn) => fn());
    };
  }, [activeChatOrderIds, streamReconnectTick]);

  async function refreshChatOrder(orderId: string) {
    try {
      const fresh = await apiFetch<OrderDetail>(`/api/orders/${orderId}`);
      setLiveOrders((prev) => ({ ...prev, [orderId]: fresh }));
    } catch {
      // keep existing card recovery state
    }
    setStreamReconnectTick((n) => n + 1);
  }

  const invalidatePendingTickets = useCallback(() => {
    setTicketStates((prev) => {
      const next = { ...prev };
      let changed = false;
      for (const [cid, st] of Object.entries(next)) {
        if (NON_TERMINAL_TICKETS.has(st)) {
          next[cid] = "INVALIDATED";
          changed = true;
        }
      }
      return changed ? next : prev;
    });
    setActivePreviewId(null);
  }, []);

  async function handleUpdateQty(dishId: string, quantity: number) {
    setBusyDishId(dishId);
    try {
      const next = await apiFetch<Cart>(`/api/cart/items/${dishId}`, {
        method: "PATCH",
        body: JSON.stringify({ quantity }),
      });
      setCart(next);
      invalidatePendingTickets();
    } catch {
      await refreshCart();
    } finally {
      setBusyDishId(null);
    }
  }

  async function sendMessage(text: string, explicitTicketId?: string) {
    const trimmed = text.trim();
    if (!trimmed || sending) return;
    stopSpeaking();
    if (micState === "listening") {
      recognitionRef.current?.abort();
      setMicState("idle");
    }
    setVoiceNotice(null);
    setInput("");
    setSending(true);

    const targetCid =
      explicitTicketId ??
      (activePreviewId && isSimpleApprovalText(trimmed) ? activePreviewId : undefined);
    const prevTargetState = targetCid ? ticketStates[targetCid] : undefined;

    if (targetCid) {
      setTicketStates((prev) => ({ ...prev, [targetCid]: "SUBMITTING" }));
      setTicketErrors((prev) => {
        if (!(targetCid in prev)) return prev;
        const next = { ...prev };
        delete next[targetCid];
        return next;
      });
    }

    const userMsgId = crypto.randomUUID();
    const asstMsgId = crypto.randomUUID();
    setMessages((prev) => [
      ...prev,
      { id: userMsgId, role: "user", text: trimmed },
      { id: asstMsgId, role: "assistant", text: "", tools: [] },
    ]);

    let sawOrderPlaced = false;
    let sawServerTicketState = false;
    let sawErrorMsg: string | null = null;
    let spawnedPreview: OrderPreview | null = null;

    try {
      await streamChat({ message: trimmed, session_id: sessionId }, (event, data) => {
        if (event === "tool_result") {
          const tName = String(data.name ?? "");
          if (
            !data.is_error &&
            data.result &&
            (tName === "add_to_cart" || tName === "update_cart_item" || tName === "view_cart")
          ) {
            setCart(data.result as unknown as Cart);
          }
        } else if (event === "preview") {
          const preview = data as unknown as OrderPreview;
          spawnedPreview = preview;
          setActivePreviewId(preview.confirmation_id);
          setTicketStates((prev) => {
            const next: Record<string, TicketState> = {};
            for (const [cid, st] of Object.entries(prev)) {
              next[cid] = NON_TERMINAL_TICKETS.has(st) ? "INVALIDATED" : st;
            }
            next[preview.confirmation_id] = "PREVIEW_READY";
            return next;
          });
        } else if (event === "order_placed") {
          const placedCid = data.confirmation_id ? String(data.confirmation_id) : targetCid;
          if (placedCid) {
            sawOrderPlaced = true;
            setTicketStates((prev) => ({ ...prev, [placedCid]: "CONFIRMED" }));
            setActivePreviewId((cur) => (cur === placedCid ? null : cur));
          }
        } else if (event === "error") {
          const msg = String(data.message ?? "Order placement failed.");
          sawErrorMsg = msg;
          const errCid = data.confirmation_id ? String(data.confirmation_id) : targetCid;
          if (errCid) {
            setTicketErrors((prev) => ({ ...prev, [errCid]: msg }));
          }
        } else if (event === "done") {
          if (data.session_id) {
            setSessionId(String(data.session_id));
          }
          const doneCid = data.confirmation_id ? String(data.confirmation_id) : targetCid;
          const srvState = data.ticket_state ? String(data.ticket_state) : null;
          if (doneCid && srvState) {
            if (srvState === "CONFIRMED" && !sawOrderPlaced) {
              // Never mark CONFIRMED without an actual order_placed event
            } else if (
              srvState === "PREVIEW_READY" ||
              srvState === "AWAITING_SECOND_APPROVAL" ||
              srvState === "CONFIRMED" ||
              srvState === "EXPIRED" ||
              srvState === "INVALIDATED" ||
              srvState === "FAILED"
            ) {
              sawServerTicketState = true;
              setTicketStates((prev) => ({ ...prev, [doneCid]: srvState }));
              if (srvState === "EXPIRED" || srvState === "INVALIDATED" || srvState === "CONFIRMED") {
                setActivePreviewId((cur) => (cur === doneCid ? null : cur));
              }
            }
          }
        }

        setMessages((prev) =>
          prev.map((m) => {
            if (m.id !== asstMsgId) return m;
            if (event === "tool_start") {
              const name = String(data.name ?? "");
              const nextTool: ChatToolTrace = {
                name,
                status: "running",
                startedAt: Date.now(),
              };
              return { ...m, tools: [...(m.tools ?? []), nextTool] };
            }
            if (event === "tool_result") {
              const name = String(data.name ?? "");
              const isErr = Boolean(data.is_error);
              const srvDur = typeof data.duration_ms === "number" ? data.duration_ms : undefined;
              const rawRes = data.result as { error?: { code?: string } } | undefined;
              const errCode = isErr ? rawRes?.error?.code : undefined;
              const tools = (m.tools ?? []).map((t, i, arr) =>
                i === arr.length - 1 && t.name === name && t.status === "running"
                  ? {
                      ...t,
                      status: (isErr ? "error" : "done") as "error" | "done",
                      is_error: isErr,
                      durationMs: srvDur ?? (t.startedAt ? Date.now() - t.startedAt : undefined),
                      errorCode: errCode,
                    }
                  : t
              );
              return { ...m, tools };
            }
            if (event === "tool_result") {
          const tName = String(data.name ?? "");
          if (
            !data.is_error &&
            data.result &&
            (tName === "add_to_cart" || tName === "update_cart_item" || tName === "view_cart")
          ) {
            setCart(data.result as unknown as Cart);
          }
        } else if (event === "preview") {
              return { ...m, preview: data as unknown as OrderPreview };
            }
            if (event === "order_placed") {
              const placed = data as {
                order_id: string;
                status: string;
                eta_minutes: number;
                total: number;
              };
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
            return m;
          })
        );
      });
    } catch (err) {
      const msg =
        err instanceof ApiClientError
          ? err.message
          : "Network interruption while contacting Genie. Check your cart and retry.";
      sawErrorMsg = msg;
      setMessages((prev) =>
        prev.map((m) => (m.id === asstMsgId ? { ...m, errorMessage: msg } : m))
      );
      if (targetCid) {
        setTicketStates((prev) => ({ ...prev, [targetCid]: "FAILED" }));
        setTicketErrors((prev) => ({ ...prev, [targetCid]: msg }));
      }
    } finally {
      const latestCart = await refreshCart();
      setSending(false);
      if (targetCid && !sawOrderPlaced && !sawServerTicketState && !spawnedPreview) {
        const targetMsg = messages.find((m) => m.preview?.confirmation_id === targetCid);
        const p = targetMsg?.preview;
        if (sawErrorMsg) {
          setTicketStates((prev) => ({ ...prev, [targetCid]: "FAILED" }));
        } else if (p && latestCart && !cartMatchesPreview(latestCart, p)) {
          setTicketStates((prev) => ({ ...prev, [targetCid]: "INVALIDATED" }));
          setActivePreviewId((cur) => (cur === targetCid ? null : cur));
        } else if (
          prevTargetState === "PREVIEW_READY" &&
          p &&
          (p.needs_high_value_ack || p.needs_budget_ack)
        ) {
          setTicketStates((prev) => ({ ...prev, [targetCid]: "AWAITING_SECOND_APPROVAL" }));
        } else {
          setTicketStates((prev) => ({
            ...prev,
            [targetCid]: prevTargetState ?? "PREVIEW_READY",
          }));
        }
      }
    }
  }

  function onSubmit(e: React.FormEvent) {
    e.preventDefault();
    void sendMessage(input);
  }

  const totalCount = cart.items.reduce((acc, it) => acc + it.quantity, 0);

  let latestPreviewId: string | null = null;
  for (let i = messages.length - 1; i >= 0; i--) {
    const cid = messages[i].preview?.confirmation_id;
    if (cid) {
      latestPreviewId = cid;
      break;
    }
  }

  return (
    <div className="flex min-h-screen flex-col">
      <Nav />
      <div className="mx-auto grid w-full max-w-6xl flex-1 grid-cols-1 gap-4 px-4 py-4 pb-24 lg:grid-cols-[1fr_340px] lg:pb-4">
        <section className="flex min-h-[70vh] min-w-0 flex-col rounded-xl border border-border bg-panel">
          <div className="flex flex-wrap items-center gap-2 border-b border-border px-4 py-3">
            {profile ? (
              <>
                <span className="rounded-full bg-leaf/10 px-2.5 py-0.5 text-xs font-semibold text-leaf">
                  {DIET_LABELS[profile.diet]}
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
                <div className="ml-auto flex flex-wrap items-center gap-1.5">
                  <label className="sr-only" htmlFor="voice-lang-select">
                    Voice language
                  </label>
                  <select
                    id="voice-lang-select"
                    aria-label="Voice language"
                    value={voiceLocale}
                    onChange={(e) => setVoiceLocale(e.target.value as VoiceLocale)}
                    className="rounded-md border border-border bg-surface px-2 py-1 text-xs text-ink focus:outline-none focus:ring-2 focus:ring-leaf"
                  >
                    <option value="en-IN">Voice: en-IN</option>
                    <option value="hi-IN">Voice: hi-IN</option>
                  </select>
                  {ttsSupported && (
                    <button
                      type="button"
                      aria-pressed={!voiceMuted}
                      onClick={() => {
                        if (!voiceMuted) stopSpeaking();
                        setVoiceMuted((m) => !m);
                      }}
                      className="rounded-md border border-border bg-surface px-2.5 py-1 text-xs font-medium text-ink hover:border-leaf focus:outline-none focus:ring-2 focus:ring-leaf"
                    >
                      {voiceMuted ? "Voice: Muted" : "Voice: On"}
                    </button>
                  )}
                  {speakingMsgId && (
                    <button
                      type="button"
                      onClick={stopSpeaking}
                      className="rounded-md border border-chilli px-2 py-1 text-xs font-semibold text-chilli focus:outline-none focus:ring-2 focus:ring-chilli"
                    >
                      Stop audio
                    </button>
                  )}
                </div>
              </>
            ) : (
              <span className="text-xs text-muted">Loading profile...</span>
            )}
          </div>

          <div
            className="flex flex-1 flex-col space-y-4 overflow-y-auto p-4"
            aria-live="polite"
            aria-relevant="additions text"
          >
            {messages.length === 0 && profile && (
              <div className="my-auto py-4">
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
                      className="group flex w-full cursor-pointer items-center justify-between gap-3 rounded-lg border border-[#E5E7EB] bg-panel px-3.5 py-2.5 text-left text-sm text-ink shadow-xs transition-colors hover:border-leaf focus:outline-none focus:ring-2 focus:ring-leaf dark:border-border"
                    >
                      <span>{prompt}</span>
                      <span
                        aria-hidden="true"
                        className="shrink-0 text-muted transition-transform group-hover:translate-x-0.5 group-hover:text-leaf"
                      >
                        →
                      </span>
                    </button>
                  ))}
                </div>
              </div>
            )}

            {messages.map((msg) => {
              const preview = msg.preview;
              let ticketState: TicketState = preview
                ? (ticketStates[preview.confirmation_id] ?? "PREVIEW_READY")
                : "PREVIEW_READY";
              if (
                preview &&
                ticketState !== "CONFIRMED" &&
                ticketState !== "EXPIRED" &&
                ticketState !== "INVALIDATED" &&
                ticketState !== "SUBMITTING" &&
                !sending &&
                (preview.confirmation_id !== latestPreviewId || !cartMatchesPreview(cart, preview))
              ) {
                ticketState = "INVALIDATED";
              }

              return (
                <div
                  key={msg.id}
                  data-testid={`chat-msg-${msg.role}`}
                  className={`flex flex-col ${
                    msg.role === "user" ? "items-end" : "items-start"
                  }`}
                >
                  <div
                    className={`min-w-0 max-w-[85%] rounded-xl px-4 py-2.5 text-sm ${
                      msg.role === "user"
                        ? "bg-leaf text-white dark:text-surface"
                        : "border border-border bg-surface text-ink"
                    }`}
                  >
                    {msg.tools && msg.tools.length > 0 && (
                      <div className="mb-2 space-y-1 border-b border-border/70 pb-2 text-xs text-muted">
                        {msg.tools.map((t, idx) => (
                          <div key={idx} className="flex flex-wrap items-center justify-between gap-2">
                            <span className="flex items-center gap-1.5">
                              <span
                                aria-hidden="true"
                                className={t.status === "error" ? "text-chilli" : t.status === "done" ? "text-leaf" : ""}
                              >
                                {t.status === "running" ? "▸" : t.status === "error" ? "!" : "✓"}
                              </span>
                              <span className={t.status === "error" ? "text-chilli" : ""}>
                                {TOOL_LABELS[t.name] ?? t.name}
                                {t.errorCode ? ` (${t.errorCode})` : ""}
                              </span>
                            </span>
                            {typeof t.durationMs === "number" && (
                              <span className="font-mono text-[11px] tabular-nums text-muted">
                                {t.durationMs}ms
                              </span>
                            )}
                          </div>
                        ))}
                      </div>
                    )}

                    {msg.text ? (
                      <div>
                        <p className="whitespace-pre-wrap">
                          {msg.role === "assistant" ? renderFormattedText(msg.text) : msg.text}
                        </p>
                        {msg.role === "assistant" && ttsSupported && !sending && (
                          <div className="mt-1.5 flex items-center gap-2">
                            {speakingMsgId === msg.id ? (
                              <button
                                type="button"
                                onClick={stopSpeaking}
                                className="rounded border border-chilli/50 px-2 py-0.5 text-[11px] font-medium text-chilli focus:outline-none focus:ring-2 focus:ring-chilli"
                              >
                                Stop reading
                              </button>
                            ) : (
                              <button
                                type="button"
                                onClick={() => speakMessage(msg.id, msg.text)}
                                disabled={voiceMuted}
                                className="rounded border border-border px-2 py-0.5 text-[11px] font-medium text-muted hover:text-ink disabled:opacity-50 focus:outline-none focus:ring-2 focus:ring-leaf"
                              >
                                Replay audio
                              </button>
                            )}
                          </div>
                        )}
                      </div>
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

                    {preview && (
                      <OrderTicket
                        preview={preview}
                        state={ticketState}
                        errorMessage={ticketErrors[preview.confirmation_id]}
                        disabled={sending}
                        onConfirm={() => void sendMessage("yes", preview.confirmation_id)}
                        onConfirmSecond={() =>
                          void sendMessage(`yes ${preview.total}`, preview.confirmation_id)
                        }
                        onRequestNewPreview={() =>
                          void sendMessage("Please prepare a fresh order preview for my current cart.")
                        }
                      />
                    )}

                    {msg.orderPlaced && (() => {
                      const oid = msg.orderPlaced.order_id;
                      const live = liveOrders[oid];
                      const currentStatus = live?.status ?? msg.orderPlaced.status;
                      const streamSt = orderStreamStatus[oid] ?? "live";
                      const stageIdx = ORDER_STAGES.indexOf(
                        currentStatus as (typeof ORDER_STAGES)[number]
                      );
                      const isCancelled = currentStatus === "CANCELLED";
                      return (
                        <div
                          data-testid={`chat-order-card-${oid}`}
                          data-order-status={currentStatus}
                          className="mt-3 rounded-lg border border-leaf/40 bg-panel p-3 text-xs text-ink"
                        >
                          <div className="flex flex-wrap items-center justify-between gap-2">
                            <span className="font-semibold text-leaf">
                              Order #{oid.slice(0, 8)} · ETA {live?.eta_minutes ?? msg.orderPlaced.eta_minutes} min
                            </span>
                            <span
                              className={`rounded-full px-2.5 py-0.5 text-[11px] font-bold ${
                                isCancelled
                                  ? "bg-chilli/15 text-chilli"
                                  : "bg-leaf/15 text-leaf"
                              }`}
                            >
                              {currentStatus}
                            </span>
                          </div>

                          {isCancelled ? (
                            <p role="status" className="mt-2 font-medium text-chilli">
                              Order cancelled.
                            </p>
                          ) : (
                            <div className="mt-2 flex flex-wrap gap-1.5">
                              {ORDER_STAGES.map((st, idx) => {
                                const reached = stageIdx >= idx;
                                return (
                                  <span
                                    key={st}
                                    className={`rounded px-2 py-0.5 text-[11px] font-medium ${
                                      st === currentStatus
                                        ? "bg-leaf text-white dark:text-surface"
                                        : reached
                                          ? "bg-leaf/15 text-leaf"
                                          : "bg-surface text-muted"
                                    }`}
                                  >
                                    {st}
                                  </span>
                                );
                              })}
                            </div>
                          )}

                          <div className="mt-2.5 flex flex-wrap items-center justify-between gap-2 border-t border-border/70 pt-2">
                            {streamSt === "interrupted" ? (
                              <div className="flex flex-wrap items-center gap-2">
                                <span role="alert" className="text-chilli">
                                  Live updates interrupted.
                                </span>
                                <button
                                  type="button"
                                  onClick={() => void refreshChatOrder(oid)}
                                  className="rounded border border-border px-2 py-0.5 font-semibold text-ink hover:border-leaf focus:outline-none focus:ring-2 focus:ring-leaf"
                                >
                                  Reconnect tracking
                                </button>
                              </div>
                            ) : (
                              <span className="text-muted">
                                {TERMINAL_ORDER_STATUSES.has(currentStatus)
                                  ? "Tracking complete"
                                  : streamSt === "reconnecting"
                                    ? "Reconnecting live updates..."
                                    : "Live updates active"}
                              </span>
                            )}
                            <Link
                              href="/orders"
                              className="font-semibold text-leaf underline focus:outline-none focus:ring-2 focus:ring-leaf"
                            >
                              View orders →
                            </Link>
                          </div>
                        </div>
                      );
                    })()}
                  </div>
                </div>
              );
            })}
          </div>

          {(voiceNotice || effectiveMicState === "unsupported") && (
            <div
              data-testid="voice-status"
              data-voice-state={effectiveMicState}
              role={
                effectiveMicState === "permission_denied" || effectiveMicState === "error"
                  ? "alert"
                  : "status"
              }
              className={`border-t border-border px-4 py-1.5 text-xs ${
                effectiveMicState === "permission_denied" || effectiveMicState === "error"
                  ? "bg-chilli/5 font-medium text-chilli"
                  : "bg-surface text-muted"
              }`}
            >
              {voiceNotice ??
                "Voice input unavailable in this browser; type your order below."}
            </div>
          )}

          <form onSubmit={onSubmit} className="flex items-center gap-2 border-t border-border p-3">
            <button
              type="button"
              data-testid="voice-mic-btn"
              data-voice-state={effectiveMicState}
              disabled={sending || effectiveMicState === "unsupported"}
              aria-pressed={effectiveMicState === "listening"}
              aria-label={
                effectiveMicState === "unsupported"
                  ? "Voice input unsupported"
                  : effectiveMicState === "listening"
                    ? "Stop voice recording"
                    : "Start voice input"
              }
              onClick={handleMicClick}
              className={`shrink-0 rounded-lg border px-3 py-2.5 text-xs font-semibold focus:outline-none focus:ring-2 focus:ring-leaf disabled:opacity-50 ${
                effectiveMicState === "listening"
                  ? "border-chilli bg-chilli/10 text-chilli"
                  : effectiveMicState === "processing"
                    ? "border-turmeric bg-turmeric/10 text-turmeric"
                    : "border-border bg-surface text-ink hover:border-leaf"
              }`}
            >
              {effectiveMicState === "listening"
                ? "Listening..."
                : effectiveMicState === "processing"
                  ? "Processing..."
                  : effectiveMicState === "unsupported"
                    ? "No Mic API"
                    : "Mic"}
            </button>
            <input
              type="text"
              value={input}
              onChange={(e) => setInput(e.target.value)}
              placeholder="Ask Genie for a meal or restaurant..."
              aria-label="Message Genie"
              className="min-w-0 flex-1 rounded-lg border border-border bg-surface px-3.5 py-2.5 text-sm text-ink focus:outline-none focus:ring-2 focus:ring-leaf"
            />
            <button
              type="submit"
              disabled={sending || !input.trim()}
              className="shrink-0 rounded-lg bg-leaf px-4 py-2.5 text-sm font-semibold text-white dark:text-surface disabled:opacity-50 focus:outline-none focus:ring-2 focus:ring-leaf"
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
          aria-expanded={mobileCartOpen}
          className="flex w-full items-center justify-between rounded-lg bg-leaf px-4 py-2.5 text-sm font-semibold text-white dark:text-surface focus:outline-none focus:ring-2 focus:ring-leaf"
        >
          <span>Cart ({totalCount})</span>
          <span className="tabular-nums">₹{cart.total}</span>
        </button>
      </div>

      {mobileCartOpen && (
        <div
          role="dialog"
          aria-modal="true"
          aria-label="Cart"
          className="fixed inset-0 z-50 flex items-end bg-black/50 lg:hidden"
        >
          <div className="flex max-h-[80vh] w-full flex-col overflow-hidden rounded-t-2xl bg-panel p-4">
            <div className="mb-2 flex shrink-0 justify-end">
              <button
                type="button"
                aria-label="Close cart"
                onClick={() => setMobileCartOpen(false)}
                className="min-h-9 rounded px-3 py-1.5 text-sm text-muted hover:text-ink focus:outline-none focus:ring-2 focus:ring-leaf"
              >
                Close
              </button>
            </div>
            <div className="min-h-0 flex-1 overflow-y-auto">
              <CartPanel cart={cart} busyDishId={busyDishId} onUpdateQty={handleUpdateQty} />
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
