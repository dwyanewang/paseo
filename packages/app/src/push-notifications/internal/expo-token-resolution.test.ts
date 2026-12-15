import { describe, expect, it, vi } from "vitest";
import {
  expoPushTokenStorageKey,
  resolveExpoPushTokenWithDeps,
  type ExpoPushTokenStorage,
} from "./expo-token-resolution";

function createMemoryStorage(initial: Record<string, string> = {}): ExpoPushTokenStorage & {
  snapshot: () => Record<string, string>;
} {
  const store = new Map<string, string>(Object.entries(initial));
  return {
    async getItem(key: string) {
      return store.get(key) ?? null;
    },
    async setItem(key: string, value: string) {
      store.set(key, value);
    },
    async removeItem(key: string) {
      store.delete(key);
    },
    snapshot() {
      return Object.fromEntries(store);
    },
  };
}

describe("resolveExpoPushTokenWithDeps", () => {
  it("reports cached token immediately and falls back to it when refresh fails", async () => {
    const key = expoPushTokenStorageKey("srv-1");
    const storage = createMemoryStorage({ [key]: "ExponentPushToken[cached-1]" });
    const cachedReports: string[] = [];
    const warnings: string[] = [];

    let rejectFetch!: (error: Error) => void;
    const fetchPromise = new Promise<string>((_resolve, reject) => {
      rejectFetch = reject;
    });

    const pending = resolveExpoPushTokenWithDeps(
      "srv-1",
      {
        storage,
        ensurePermission: async () => true,
        getProjectId: () => "362101cc-ea1d-4182-ac32-64d87508a36a",
        fetchToken: () => fetchPromise,
        warn: (message) => warnings.push(message),
      },
      {
        onCachedToken: (token) => cachedReports.push(token),
      },
    );

    await vi.waitFor(() => {
      expect(cachedReports).toEqual(["ExponentPushToken[cached-1]"]);
    });

    rejectFetch(new Error("SERVICE_NOT_AVAILABLE"));
    const resolved = await pending;

    expect(resolved).toBe("ExponentPushToken[cached-1]");
    expect(storage.snapshot()).toEqual({ [key]: "ExponentPushToken[cached-1]" });
    expect(warnings).toHaveLength(1);
  });

  it("updates cached storage when network refresh returns a newer token", async () => {
    const key = expoPushTokenStorageKey("srv-1");
    const storage = createMemoryStorage({ [key]: "ExponentPushToken[cached-1]" });
    const cachedReports: string[] = [];

    const resolved = await resolveExpoPushTokenWithDeps(
      "srv-1",
      {
        storage,
        ensurePermission: async () => true,
        getProjectId: () => "362101cc-ea1d-4182-ac32-64d87508a36a",
        fetchToken: async () => "  ExponentPushToken[fresh-2]  ",
      },
      {
        onCachedToken: (token) => cachedReports.push(token),
      },
    );

    expect(cachedReports).toEqual(["ExponentPushToken[cached-1]"]);
    expect(resolved).toBe("ExponentPushToken[fresh-2]");
    expect(storage.snapshot()).toEqual({ [key]: "ExponentPushToken[fresh-2]" });
  });

  it("clears cached token and skips onCachedToken when notification permission is denied", async () => {
    const key = expoPushTokenStorageKey("srv-1");
    const storage = createMemoryStorage({ [key]: "ExponentPushToken[cached-1]" });
    const cachedReports: string[] = [];
    const fetchToken = vi.fn(async () => "ExponentPushToken[should-not-fetch]");

    const resolved = await resolveExpoPushTokenWithDeps(
      "srv-1",
      {
        storage,
        ensurePermission: async () => false,
        getProjectId: () => "362101cc-ea1d-4182-ac32-64d87508a36a",
        fetchToken,
      },
      {
        onCachedToken: (token) => cachedReports.push(token),
      },
    );

    expect(resolved).toBeNull();
    expect(cachedReports).toEqual([]);
    expect(fetchToken).not.toHaveBeenCalled();
    expect(storage.snapshot()).toEqual({});
  });

  it("rethrows fetch errors when no cached token exists", async () => {
    const storage = createMemoryStorage();

    await expect(
      resolveExpoPushTokenWithDeps("srv-1", {
        storage,
        ensurePermission: async () => true,
        getProjectId: () => "362101cc-ea1d-4182-ac32-64d87508a36a",
        fetchToken: async () => {
          throw new Error("SERVICE_NOT_AVAILABLE");
        },
      }),
    ).rejects.toThrow("SERVICE_NOT_AVAILABLE");
  });

  it("falls back to cached token when projectId is missing", async () => {
    const key = expoPushTokenStorageKey("srv-1");
    const storage = createMemoryStorage({ [key]: "ExponentPushToken[cached-1]" });
    const warnings: string[] = [];

    const resolved = await resolveExpoPushTokenWithDeps("srv-1", {
      storage,
      ensurePermission: async () => true,
      getProjectId: () => null,
      fetchToken: async () => "ExponentPushToken[unused]",
      warn: (message) => warnings.push(message),
    });

    expect(resolved).toBe("ExponentPushToken[cached-1]");
    expect(warnings).toHaveLength(1);
  });
});
