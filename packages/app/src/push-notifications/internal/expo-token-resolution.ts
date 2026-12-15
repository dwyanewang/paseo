import { z } from "zod";
import { readValidatedString, type ValidatedStorage } from "@/storage/validated-storage";
import type { ResolvePushTokenOptions } from "./types";

const STORAGE_PREFIX = "@paseo:expo-push-token:";
export const ExpoPushTokenSchema = z.string().trim().min(1);

export interface ExpoPushTokenStorage extends ValidatedStorage {
  setItem(key: string, value: string): Promise<void>;
}

export interface ResolveExpoPushTokenDeps {
  storage: ExpoPushTokenStorage;
  ensurePermission: () => Promise<boolean>;
  prepareChannel?: () => Promise<void>;
  getProjectId: () => string | null;
  fetchToken: (projectId: string) => Promise<string>;
  warn?: (message: string, error?: unknown) => void;
}

export function expoPushTokenStorageKey(serverId: string): string {
  return `${STORAGE_PREFIX}${serverId}`;
}

export async function resolveExpoPushTokenWithDeps(
  serverId: string,
  deps: ResolveExpoPushTokenDeps,
  options?: ResolvePushTokenOptions,
): Promise<string | null> {
  const key = expoPushTokenStorageKey(serverId);
  const cached = await readValidatedString(deps.storage, key, ExpoPushTokenSchema);
  if (!(await deps.ensurePermission())) {
    await deps.storage.removeItem(key);
    return null;
  }

  await deps.prepareChannel?.();

  if (cached) {
    options?.onCachedToken?.(cached);
  }

  const projectId = deps.getProjectId();
  const warn = deps.warn ?? ((message: string, error?: unknown) => console.warn(message, error));
  if (!projectId) {
    warn("[PushNotifications] Missing EAS projectId; cannot fetch Expo push token");
    return cached;
  }

  try {
    const token = (await deps.fetchToken(projectId)).trim();
    if (!token) return cached;
    await deps.storage.setItem(key, token);
    return token;
  } catch (error) {
    if (cached) {
      warn("[PushNotifications] Failed to refresh Expo push token; keeping cached token", error);
      return cached;
    }
    throw error;
  }
}
