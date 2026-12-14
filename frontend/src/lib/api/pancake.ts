import { handleResponse, getJson, jsonHeaders, requestApi } from "@/lib/api/request";
import type { GetJsonOptions } from "@/lib/api/request";

export type PancakeImportMode = "ask" | "objects" | "settings";

export interface PancakeStatus {
  configured: boolean;
  printer: string | null;
  process: string | null;
  import_mode: PancakeImportMode;
  reachable: boolean | null;
  checked_at: string | null;
  error: string | null;
}

export interface PancakeConfig extends PancakeStatus {
  url: string | null;
  has_token: boolean;
}

export interface PancakeConfigUpdate {
  url?: string;
  token?: string;
  printer?: string;
  process?: string;
  import_mode?: PancakeImportMode;
}

/** The settings and the ETag a conditional save must send back. */
export interface PancakeConfigSnapshot {
  config: PancakeConfig;
  etag: string;
}

const CONFIG_PATH = "/api/v1/integrations/pancake";

function snapshot(options: RequestInit): Promise<PancakeConfigSnapshot> {
  return requestApi<PancakeConfigSnapshot>(CONFIG_PATH, options, async (response, session) => ({
    config: await handleResponse<PancakeConfig>(response, session),
    etag: response.headers.get("ETag") ?? "",
  }));
}

export function getPancakeStatus(options: GetJsonOptions = {}): Promise<PancakeStatus> {
  return getJson<PancakeStatus>(`${CONFIG_PATH}/status`, options);
}

export function getPancakeConfig(options: GetJsonOptions = {}): Promise<PancakeConfigSnapshot> {
  return snapshot({ signal: options.signal, cache: "no-store" });
}

export function updatePancakeConfig(
  body: PancakeConfigUpdate,
  etag: string,
): Promise<PancakeConfigSnapshot> {
  return snapshot({
    method: "PUT",
    body: JSON.stringify(body),
    headers: {
      ...jsonHeaders(),
      "If-Match": etag,
      "X-PrintStash-Edit-Contract": "conditional-v1",
    },
  });
}

export function openInPancake(fileId: number): Promise<{ open_url: string; handoff_id: string }> {
  return requestApi(`/api/v1/files/${fileId}/open-in-pancake`, {
    method: "POST",
    headers: jsonHeaders(),
    body: "{}",
  });
}
