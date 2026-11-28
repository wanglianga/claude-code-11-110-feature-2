import type {
  BidInfo,
  ClockInfo,
  FrozenRow,
  ItemInfo,
  TokenInfo,
  TradeInfo,
  WalletInfo,
} from "./types";

const TOKEN_KEY = "auction_token";

export function getToken(): string | null {
  return localStorage.getItem(TOKEN_KEY);
}

export function setToken(token: string | null) {
  if (token) localStorage.setItem(TOKEN_KEY, token);
  else localStorage.removeItem(TOKEN_KEY);
}

export class ApiError extends Error {
  status: number;
  constructor(status: number, message: string) {
    super(message);
    this.status = status;
  }
}

async function request<T>(method: string, path: string, body?: unknown): Promise<T> {
  const headers: Record<string, string> = { "Content-Type": "application/json" };
  const token = getToken();
  if (token) headers.Authorization = `Bearer ${token}`;
  const resp = await fetch(path, {
    method,
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  const text = await resp.text();
  const data = text ? JSON.parse(text) : null;
  if (!resp.ok) {
    throw new ApiError(resp.status, data?.detail ?? `请求失败（${resp.status}）`);
  }
  return data as T;
}

// 前端生成幂等键：重复提交/网络重试只产生一次受理
export function newIdemKey(): string {
  if (typeof window.crypto?.randomUUID === "function") {
    return `fe-${crypto.randomUUID().replaceAll("-", "")}`;
  }
  return `fe-${Date.now()}-${Math.random().toString(16).slice(2)}`;
}

export const api = {
  login: (username: string, password: string) =>
    request<TokenInfo>("POST", "/api/auth/login", { username, password }),
  clock: () => request<ClockInfo>("GET", "/api/clock"),
  advance: (seconds: number) => request<ClockInfo>("POST", "/api/clock/advance", { seconds }),
  pause: (paused: boolean) => request<ClockInfo>("POST", "/api/clock/pause", { paused }),

  items: () => request<ItemInfo[]>("GET", "/api/items"),
  item: (id: number) => request<ItemInfo>("GET", `/api/items/${id}`),
  createItem: (payload: {
    title: string;
    description: string;
    start_price: number;
    increment: number;
    duration_seconds: number;
    idem_key: string;
  }) => request<ItemInfo>("POST", "/api/items", payload),
  updateItem: (id: number, payload: Record<string, unknown>) =>
    request<ItemInfo>("PATCH", `/api/items/${id}`, payload),

  placeBid: (item_id: number, max_price: number, expected_item_version: number | null) =>
    request<BidInfo>("POST", "/api/bids", {
      item_id,
      max_price,
      idem_key: newIdemKey(),
      expected_item_version: expected_item_version,
    }),
  raiseBid: (bid_id: number, new_max_price: number, expected_bid_version: number) =>
    request<BidInfo>("POST", "/api/bids/raise", {
      bid_id,
      new_max_price,
      idem_key: newIdemKey(),
      expected_bid_version,
    }),
  withdrawBid: (bid_id: number, expected_bid_version: number) =>
    request<BidInfo>("POST", "/api/bids/withdraw", {
      bid_id,
      idem_key: newIdemKey(),
      expected_bid_version,
    }),
  myBids: () => request<BidInfo[]>("GET", "/api/bids/mine"),

  wallet: () => request<WalletInfo>("GET", "/api/wallet"),
  frozen: () => request<FrozenRow[]>("GET", "/api/wallet/frozen"),
  myTrades: () => request<TradeInfo[]>("GET", "/api/wallet/trades"),
  allTrades: () => request<TradeInfo[]>("GET", "/api/wallet/all-trades"),
};
