import { QueryClient } from "@tanstack/react-query";
import {
  DEFAULT_NOTIFICATION_PREFERENCES,
  type NotificationPreferences,
} from "@getpaseo/protocol/notification-preferences";
import type { ServerInfoStatusPayload, SessionOutboundMessage } from "@getpaseo/protocol/messages";
import type { ConnectionState } from "@getpaseo/client/internal/daemon-client";
import { describe, expect, it, vi } from "vitest";
import { createFakeDesktopBridge, createInMemoryKeyValueStorage } from "@/hooks/use-settings/fakes";
import {
  APP_SETTINGS_QUERY_KEY,
  DEFAULT_CLIENT_SETTINGS,
  saveAppSettings,
  type AppSettings,
  type SettingsDeps,
} from "@/hooks/use-settings/storage";
import { startSubscription } from "./subscriptions";
import type { PushNotificationClient } from "./types";

function createFakePushClient(options?: {
  isConnected?: boolean;
  pushNotificationPreferences?: boolean;
}) {
  let connected = options?.isConnected ?? true;
  let serverInfo: ServerInfoStatusPayload = {
    status: "server_info",
    serverId: "srv-test",
    hostname: "test-host",
    version: "0.18.0",
    ...(options?.pushNotificationPreferences !== undefined
      ? {
          features: {
            pushNotificationPreferences: options.pushNotificationPreferences,
          },
        }
      : {}),
  };

  const connectionListeners = new Set<(state: ConnectionState) => void>();
  const statusListeners = new Set<(message: SessionOutboundMessage) => void>();
  const registrations: Array<{
    token: string;
    preferencesProvided: boolean;
    preferences: NotificationPreferences | undefined;
  }> = [];

  const client: PushNotificationClient = {
    get isConnected() {
      return connected;
    },
    registerPushToken(token: string, preferences?: NotificationPreferences) {
      registrations.push({
        token,
        preferencesProvided: arguments.length >= 2 && preferences !== undefined,
        preferences,
      });
    },
    async unregisterPushToken() {},
    getLastServerInfoMessage() {
      return serverInfo;
    },
    subscribeConnectionStatus(listener: (state: ConnectionState) => void) {
      connectionListeners.add(listener);
      return () => {
        connectionListeners.delete(listener);
      };
    },
    on(type: "status", handler: (message: SessionOutboundMessage) => void) {
      if (type === "status") {
        statusListeners.add(handler);
      }
      return () => {
        statusListeners.delete(handler);
      };
    },
  };

  return {
    client,
    registrations,
    setConnected(nextConnected: boolean) {
      connected = nextConnected;
      const state: ConnectionState = nextConnected
        ? { status: "connected" }
        : { status: "disconnected" };
      for (const listener of connectionListeners) {
        listener(state);
      }
    },
    emitServerInfo(nextFeatures?: ServerInfoStatusPayload["features"]) {
      serverInfo = {
        status: "server_info",
        serverId: "srv-test",
        hostname: "test-host",
        version: "0.18.0",
        ...(nextFeatures ? { features: nextFeatures } : {}),
      };
      const message: Extract<SessionOutboundMessage, { type: "status" }> = {
        type: "status",
        payload: serverInfo,
      };
      for (const listener of statusListeners) {
        listener(message);
      }
    },
  };
}

function makeSettingsEnv(initialNotifications?: NotificationPreferences): {
  queryClient: QueryClient;
  settingsDeps: SettingsDeps;
} {
  const queryClient = new QueryClient();
  const settings: AppSettings = {
    ...DEFAULT_CLIENT_SETTINGS,
    ...(initialNotifications ? { notifications: initialNotifications } : {}),
  };
  queryClient.setQueryData<AppSettings>(APP_SETTINGS_QUERY_KEY, settings);
  const settingsDeps: SettingsDeps = {
    storage: createInMemoryKeyValueStorage(),
    desktop: createFakeDesktopBridge(),
  };
  return { queryClient, settingsDeps };
}

async function flushMicrotasks(): Promise<void> {
  await Promise.resolve();
  await Promise.resolve();
  await Promise.resolve();
}

describe("startSubscription push notification preferences sync", () => {
  it("sends current notification preferences on connect when pushNotificationPreferences is supported", async () => {
    const fake = createFakePushClient({
      isConnected: true,
      pushNotificationPreferences: true,
    });
    const { queryClient, settingsDeps } = makeSettingsEnv();

    const stop = startSubscription({
      client: fake.client,
      serverId: "srv-test",
      queryClient,
      settingsDeps,
      resolveToken: async () => "ExponentPushToken[device-1]",
    });

    await flushMicrotasks();

    expect(fake.registrations).toEqual([
      {
        token: "ExponentPushToken[device-1]",
        preferencesProvided: true,
        preferences: DEFAULT_NOTIFICATION_PREFERENCES,
      },
    ]);

    stop();
  });

  it("re-syncs preferences immediately when AppSettings.notifications changes while connected", async () => {
    const fake = createFakePushClient({
      isConnected: true,
      pushNotificationPreferences: true,
    });
    const { queryClient, settingsDeps } = makeSettingsEnv();

    const stop = startSubscription({
      client: fake.client,
      serverId: "srv-test",
      queryClient,
      settingsDeps,
      resolveToken: async () => "ExponentPushToken[device-1]",
    });

    await flushMicrotasks();
    expect(fake.registrations).toHaveLength(1);

    const updatedPreferences: NotificationPreferences = {
      ...DEFAULT_NOTIFICATION_PREFERENCES,
      events: {
        ...DEFAULT_NOTIFICATION_PREFERENCES.events,
        agentFinished: true,
      },
      plugins: {
        enabled: true,
        muted: ["ci-watchdog"],
      },
    };

    await saveAppSettings({
      queryClient,
      deps: settingsDeps,
      updates: { notifications: updatedPreferences },
    });

    expect(fake.registrations).toHaveLength(2);
    expect(fake.registrations[1]).toEqual({
      token: "ExponentPushToken[device-1]",
      preferencesProvided: true,
      preferences: updatedPreferences,
    });

    stop();
  });

  it("omits preferences against older daemons without pushNotificationPreferences", async () => {
    const fake = createFakePushClient({
      isConnected: true,
      pushNotificationPreferences: undefined,
    });
    const { queryClient, settingsDeps } = makeSettingsEnv();

    const stop = startSubscription({
      client: fake.client,
      serverId: "srv-test",
      queryClient,
      settingsDeps,
      resolveToken: async () => "ExponentPushToken[legacy-device]",
    });

    await flushMicrotasks();

    expect(fake.registrations).toEqual([
      {
        token: "ExponentPushToken[legacy-device]",
        preferencesProvided: false,
        preferences: undefined,
      },
    ]);

    await saveAppSettings({
      queryClient,
      deps: settingsDeps,
      updates: {
        notifications: {
          ...DEFAULT_NOTIFICATION_PREFERENCES,
          enabled: false,
        },
      },
    });

    for (const registration of fake.registrations) {
      expect(registration.preferencesProvided).toBe(false);
      expect(registration.preferences).toBeUndefined();
    }

    stop();
  });

  it("re-syncs preferences on reconnect and when server_info upgrades pushNotificationPreferences", async () => {
    const fake = createFakePushClient({
      isConnected: true,
      pushNotificationPreferences: false,
    });
    const { queryClient, settingsDeps } = makeSettingsEnv();

    const stop = startSubscription({
      client: fake.client,
      serverId: "srv-test",
      queryClient,
      settingsDeps,
      resolveToken: async () => "ExponentPushToken[upgrade-device]",
    });

    await flushMicrotasks();

    expect(fake.registrations).toEqual([
      {
        token: "ExponentPushToken[upgrade-device]",
        preferencesProvided: false,
        preferences: undefined,
      },
    ]);

    fake.emitServerInfo({ pushNotificationPreferences: true });

    expect(fake.registrations).toHaveLength(2);
    expect(fake.registrations[1]).toEqual({
      token: "ExponentPushToken[upgrade-device]",
      preferencesProvided: true,
      preferences: DEFAULT_NOTIFICATION_PREFERENCES,
    });

    fake.setConnected(false);
    fake.setConnected(true);

    expect(fake.registrations).toHaveLength(3);
    expect(fake.registrations[2]).toEqual({
      token: "ExponentPushToken[upgrade-device]",
      preferencesProvided: true,
      preferences: DEFAULT_NOTIFICATION_PREFERENCES,
    });

    stop();
  });

  it("registers cached token immediately while refresh is pending and only re-registers if token changes", async () => {
    const fake = createFakePushClient({
      isConnected: true,
      pushNotificationPreferences: true,
    });
    const { queryClient, settingsDeps } = makeSettingsEnv();

    let resolveRefresh!: (token: string | null) => void;
    const stop = startSubscription({
      client: fake.client,
      serverId: "srv-test",
      queryClient,
      settingsDeps,
      resolveToken: (_serverId, options) => {
        options?.onCachedToken?.("ExponentPushToken[cached-device]");
        return new Promise<string | null>((resolve) => {
          resolveRefresh = resolve;
        });
      },
    });

    expect(fake.registrations).toEqual([
      {
        token: "ExponentPushToken[cached-device]",
        preferencesProvided: true,
        preferences: DEFAULT_NOTIFICATION_PREFERENCES,
      },
    ]);

    resolveRefresh("ExponentPushToken[cached-device]");
    await flushMicrotasks();
    expect(fake.registrations).toHaveLength(1);

    stop();
  });

  it("updates registration when slow refresh returns a newer token than cached", async () => {
    const fake = createFakePushClient({
      isConnected: true,
      pushNotificationPreferences: true,
    });
    const { queryClient, settingsDeps } = makeSettingsEnv();

    let resolveRefresh!: (token: string | null) => void;
    const stop = startSubscription({
      client: fake.client,
      serverId: "srv-test",
      queryClient,
      settingsDeps,
      resolveToken: (_serverId, options) => {
        options?.onCachedToken?.("ExponentPushToken[cached-device]");
        return new Promise<string | null>((resolve) => {
          resolveRefresh = resolve;
        });
      },
    });

    expect(fake.registrations).toHaveLength(1);
    resolveRefresh("ExponentPushToken[refreshed-device]");
    await flushMicrotasks();

    expect(fake.registrations).toHaveLength(2);
    expect(fake.registrations[1]?.token).toBe("ExponentPushToken[refreshed-device]");

    stop();
  });

  it("retries token resolution on reconnect after an initial failure without cached token", async () => {
    const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    try {
      const fake = createFakePushClient({
        isConnected: true,
        pushNotificationPreferences: true,
      });
      const { queryClient, settingsDeps } = makeSettingsEnv();

      let attempts = 0;
      const stop = startSubscription({
        client: fake.client,
        serverId: "srv-test",
        queryClient,
        settingsDeps,
        resolveToken: async () => {
          attempts += 1;
          if (attempts === 1) {
            throw new Error("SERVICE_NOT_AVAILABLE");
          }
          return "ExponentPushToken[recovered-device]";
        },
      });

      await flushMicrotasks();
      expect(attempts).toBe(1);
      expect(fake.registrations).toHaveLength(0);

      fake.setConnected(false);
      fake.setConnected(true);
      await flushMicrotasks();

      expect(attempts).toBe(2);
      expect(fake.registrations).toEqual([
        {
          token: "ExponentPushToken[recovered-device]",
          preferencesProvided: true,
          preferences: DEFAULT_NOTIFICATION_PREFERENCES,
        },
      ]);

      stop();
    } finally {
      warnSpy.mockRestore();
    }
  });

  it("retries token resolution on foreground return without overlapping in-flight fetches", async () => {
    const warnSpy = vi.spyOn(console, "warn").mockImplementation(() => undefined);
    try {
      const fake = createFakePushClient({
        isConnected: true,
        pushNotificationPreferences: true,
      });
      const { queryClient, settingsDeps } = makeSettingsEnv();
      const foregroundListeners = new Set<() => void>();

      let attempts = 0;
      let finishSecondAttempt!: (token: string | null) => void;
      const stop = startSubscription({
        client: fake.client,
        serverId: "srv-test",
        queryClient,
        settingsDeps,
        subscribeForeground: (listener) => {
          foregroundListeners.add(listener);
          return () => {
            foregroundListeners.delete(listener);
          };
        },
        resolveToken: async () => {
          attempts += 1;
          if (attempts === 1) {
            throw new Error("SERVICE_NOT_AVAILABLE");
          }
          return new Promise<string | null>((resolve) => {
            finishSecondAttempt = resolve;
          });
        },
      });

      await flushMicrotasks();
      expect(attempts).toBe(1);
      expect(fake.registrations).toHaveLength(0);

      for (const listener of foregroundListeners) listener();
      for (const listener of foregroundListeners) listener();
      expect(attempts).toBe(2);

      finishSecondAttempt("ExponentPushToken[foreground-device]");
      await flushMicrotasks();

      expect(fake.registrations).toEqual([
        {
          token: "ExponentPushToken[foreground-device]",
          preferencesProvided: true,
          preferences: DEFAULT_NOTIFICATION_PREFERENCES,
        },
      ]);

      stop();
      expect(foregroundListeners.size).toBe(0);
    } finally {
      warnSpy.mockRestore();
    }
  });

  it("re-registers the push token when only hidePreviews changes", async () => {
    const fake = createFakePushClient({
      isConnected: true,
      pushNotificationPreferences: true,
    });
    const { queryClient, settingsDeps } = makeSettingsEnv();

    const stop = startSubscription({
      client: fake.client,
      serverId: "srv-test",
      queryClient,
      settingsDeps,
      resolveToken: async () => "ExponentPushToken[device-1]",
    });

    await vi.waitFor(() => expect(fake.registrations).toHaveLength(1));

    await saveAppSettings({
      queryClient,
      deps: settingsDeps,
      updates: { notifications: { ...DEFAULT_NOTIFICATION_PREFERENCES, hidePreviews: true } },
    });

    expect(
      fake.registrations.map((registration) => registration.preferences?.hidePreviews),
    ).toEqual([false, true]);

    stop();
  });
});
