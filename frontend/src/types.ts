// 与后端 schemas 对齐的前端类型；行情视图不含他人限价
export interface TokenInfo {
  access_token: string;
  token_type: string;
  wallet_id: number;
  name: string;
  is_host: boolean;
}

export interface ClockInfo {
  now_virtual: string;
  paused: boolean;
  rate: number;
}

export interface BidView {
  bid_id: number;
  wallet_id: number;
  wallet_name: string;
  accept_seq: number;
  accept_second: string | null;
  status: string;
  is_mine: boolean;
  max_price: number | null; // 仅本人可见
}

export interface DeadlineExtensionInfo {
  id: number;
  bid_id: number;
  trigger: string; // PLACE / RAISE
  accept_second: string;
  accept_rel_second: number;
  from_deadline: string;
  to_deadline: string;
  from_rel_second: number;
  to_rel_second: number;
  public_price_before: number | null;
  public_price_after: number | null;
  old_generation: number;
  new_generation: number;
  reason: string;
}

export interface ItemInfo {
  id: number;
  title: string;
  description: string;
  start_price: number;
  increment: number;
  deadline: string;
  original_deadline: string;
  opened_at: string;
  original_deadline_rel_second: number;
  deadline_rel_second: number;
  now_virtual: string;
  now_rel_second: number;
  seconds_to_deadline: number;
  extension_count: number;
  schedule_generation: number;
  status: string;
  version: number;
  leading_price: number | null;
  leader_wallet_id: number | null;
  leader_name: string | null;
  active_bid_count: number;
  winner_wallet_id: number | null;
  winner_name: string | null;
  sale_price: number | null;
  settled_at: string | null;
  bids: BidView[];
  extensions: DeadlineExtensionInfo[];
}

export interface BidInfo {
  id: number;
  item_id: number;
  wallet_id: number;
  max_price: number;
  accept_seq: number;
  accept_second: string | null;
  status: string;
  frozen_amount: number;
  version: number;
  filled_price: number | null;
  filled_at: string | null;
}

export interface WalletInfo {
  id: number;
  name: string;
  balance: number;
  frozen_total: number;
  available: number;
  is_host: boolean;
}

export interface FrozenRow {
  item_id: number;
  item_title: string;
  bid_id: number;
  frozen_amount: number;
  accept_seq: number;
  status: string;
}

export interface TradeInfo {
  item_id: number;
  item_title: string;
  bid_id: number;
  wallet_id: number;
  wallet_name: string;
  sale_price: number;
  filled_at: string;
  settlement_attempt_id: number;
}
