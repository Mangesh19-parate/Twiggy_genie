export type VoiceMicState =
  | "idle"
  | "listening"
  | "processing"
  | "permission_denied"
  | "unsupported"
  | "error";

export type VoiceLocale = "en-IN" | "hi-IN";

export interface BrowserSpeechResultEvent {
  results: ArrayLike<{
    isFinal?: boolean;
    0?: { transcript?: string; confidence?: number };
  }>;
}

export interface BrowserSpeechErrorEvent {
  error?: string;
}

export interface BrowserSpeechRecognition {
  lang: string;
  interimResults: boolean;
  maxAlternatives: number;
  continuous: boolean;
  onstart: (() => void) | null;
  onresult: ((ev: BrowserSpeechResultEvent) => void) | null;
  onerror: ((ev: BrowserSpeechErrorEvent) => void) | null;
  onend: (() => void) | null;
  start(): void;
  stop(): void;
  abort(): void;
}

type SpeechCtor = new () => BrowserSpeechRecognition;

export function getSpeechRecognitionCtor(): SpeechCtor | null {
  if (typeof window === "undefined") return null;
  const win = window as unknown as {
    SpeechRecognition?: SpeechCtor;
    webkitSpeechRecognition?: SpeechCtor;
  };
  return win.SpeechRecognition ?? win.webkitSpeechRecognition ?? null;
}

export function isSpeechSynthesisSupported(): boolean {
  return typeof window !== "undefined" && "speechSynthesis" in window;
}

export function mapSpeechError(code: string | undefined): {
  state: VoiceMicState;
  message: string;
} {
  switch (code) {
    case "not-allowed":
    case "service-not-allowed":
      return {
        state: "permission_denied",
        message: "Microphone access denied. Enable mic permission in browser settings or type below.",
      };
    case "audio-capture":
      return {
        state: "error",
        message: "No microphone detected. Check your mic or continue using text input.",
      };
    case "no-speech":
      return {
        state: "error",
        message: "No clear speech detected (background noise or silence). Retry or type below.",
      };
    case "network":
      return {
        state: "error",
        message: "Speech recognition service interrupted. You can retry or type your order.",
      };
    case "aborted":
      return { state: "idle", message: "" };
    default:
      return {
        state: "error",
        message: "Could not recognize speech. Please retry or type below.",
      };
  }
}

/** Strip raw JSON, confirmation UUIDs, tokens, and internal IDs before speaking aloud. */
export function sanitizeSpeechText(raw: string): string {
  return raw
    .replace(/```[\s\S]*?```/g, " ")
    .replace(/\{[^}]{0,400}\}/g, " ")
    .replace(/tw_[A-Za-z0-9_-]+/g, "")
    .replace(/\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b/gi, "")
    .replace(/\b(?:dish_id|restaurant_id|confirmation_id|order_id)\s*=\s*[A-Za-z0-9_-]+/gi, "")
    .replace(/[`*_#]/g, "")
    .replace(/\s+/g, " ")
    .trim();
}
