import { AppState } from "react-native";
import { revokeSubscription, startSubscription } from "./internal/subscriptions";
import type { RevokePushNotificationsInput, StartPushNotificationsInput } from "./internal/types";

function subscribeAppForeground(listener: () => void): () => void {
  let previousState = AppState.currentState;
  const subscription = AppState.addEventListener("change", (nextState) => {
    const wasBackground = previousState !== "active";
    previousState = nextState;
    if (wasBackground && nextState === "active") {
      listener();
    }
  });
  return () => {
    subscription.remove();
  };
}

export function startPushNotifications(input: StartPushNotificationsInput): () => void {
  return startSubscription({
    ...input,
    subscribeForeground: input.subscribeForeground ?? subscribeAppForeground,
  });
}

export function revokePushNotifications(input: RevokePushNotificationsInput): Promise<void> {
  return revokeSubscription(input).catch((error) => {
    console.warn("[PushNotifications] Failed to remove local push subscription", error);
  });
}
