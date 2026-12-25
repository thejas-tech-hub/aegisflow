const DEFAULT_API_BASE_URL = "http://127.0.0.1:8000";

function trimTrailingSlashes(url: string): string {
  return url.trim().replace(/\/+$/, "");
}

function deriveWsCorridorUrl(apiBaseUrl: string): string {
  if (apiBaseUrl.startsWith("https://")) {
    return `wss://${apiBaseUrl.slice("https://".length)}/ws/corridor`;
  }
  if (apiBaseUrl.startsWith("http://")) {
    return `ws://${apiBaseUrl.slice("http://".length)}/ws/corridor`;
  }
  if (apiBaseUrl.startsWith("wss://") || apiBaseUrl.startsWith("ws://")) {
    return apiBaseUrl.endsWith("/ws/corridor")
      ? apiBaseUrl
      : `${apiBaseUrl}/ws/corridor`;
  }
  return `ws://${apiBaseUrl}/ws/corridor`;
}

const rawApiUrl =
  import.meta.env.VITE_API_URL?.trim() ||
  import.meta.env.VITE_API_BASE_URL?.trim() ||
  "";

export const API_BASE_URL: string = rawApiUrl
  ? trimTrailingSlashes(rawApiUrl)
  : DEFAULT_API_BASE_URL;

const rawWsUrl = import.meta.env.VITE_WS_URL?.trim() || "";

export const WS_CORRIDOR_URL: string = rawWsUrl
  ? trimTrailingSlashes(rawWsUrl)
  : deriveWsCorridorUrl(API_BASE_URL);
