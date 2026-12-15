import AsyncStorage from "@react-native-async-storage/async-storage";
import Constants from "expo-constants";
import * as Notifications from "expo-notifications";
import { Platform } from "react-native";
import { readValidatedString } from "@/storage/validated-storage";
import {
  ExpoPushTokenSchema,
  expoPushTokenStorageKey,
  resolveExpoPushTokenWithDeps,
} from "./expo-token-resolution";
import type { ResolvePushTokenOptions } from "./types";

function getExpoProjectId(): string | null {
  if (Platform.OS === "android") {
    const fromAndroidBuild = ExpoPushTokenSchema.safeParse(
      Constants.expoConfig?.extra?.androidPushProjectId,
    );
    if (fromAndroidBuild.success) return fromAndroidBuild.data;
  }
  const fromEas = ExpoPushTokenSchema.safeParse(Constants.easConfig?.projectId);
  if (fromEas.success) return fromEas.data;
  const fromExtra = ExpoPushTokenSchema.safeParse(Constants.expoConfig?.extra?.eas?.projectId);
  return fromExtra.success ? fromExtra.data : null;
}

async function ensurePushPermission(): Promise<boolean> {
  const existing = await Notifications.getPermissionsAsync();
  if (existing.status === Notifications.PermissionStatus.GRANTED) return true;
  if (!existing.canAskAgain) return false;
  const requested = await Notifications.requestPermissionsAsync();
  return requested.status === Notifications.PermissionStatus.GRANTED;
}

export async function readCachedExpoPushToken(serverId: string): Promise<string | null> {
  return readValidatedString(AsyncStorage, expoPushTokenStorageKey(serverId), ExpoPushTokenSchema);
}

export async function removeCachedExpoPushToken(serverId: string): Promise<void> {
  await AsyncStorage.removeItem(expoPushTokenStorageKey(serverId));
}

export async function resolveExpoPushToken(
  serverId: string,
  options?: ResolvePushTokenOptions,
): Promise<string | null> {
  return resolveExpoPushTokenWithDeps(
    serverId,
    {
      storage: AsyncStorage,
      ensurePermission: ensurePushPermission,
      prepareChannel:
        Platform.OS === "android"
          ? async () => {
              await Notifications.setNotificationChannelAsync("default", {
                name: "default",
                importance: Notifications.AndroidImportance.DEFAULT,
              });
            }
          : undefined,
      getProjectId: getExpoProjectId,
      fetchToken: async (projectId) => {
        const result = await Notifications.getExpoPushTokenAsync({ projectId });
        return result.data;
      },
    },
    options,
  );
}
