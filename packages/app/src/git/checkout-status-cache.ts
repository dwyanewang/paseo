import type { QueryClient } from "@tanstack/react-query";
import type { CheckoutStatusResponse, CheckoutStatusUpdate } from "@getpaseo/protocol/messages";
import equal from "fast-deep-equal/es6";
import {
  checkoutCommitsQueryKey,
  checkoutPrStatusQueryKey,
  checkoutStatusQueryKey,
  invalidatePrPaneTimelineForCheckout,
} from "@/git/query-keys";
import { invalidateDraftAgentCommandsForCwd } from "@/agent-commands/cache";
import { type CheckoutPrStatusPayload, normalizeCheckoutPrStatusPayload } from "@/git/pr-status";
import { normalizeWorkspacePath } from "@/utils/workspace-identity";

export type CheckoutStatusPayload = CheckoutStatusResponse["payload"];
export type { CheckoutPrStatusPayload } from "@/git/pr-status";

export interface CheckoutStatusClient {
  getCheckoutStatus: (cwd: string) => Promise<CheckoutStatusPayload>;
}

function normalizeCheckoutStatusPayload<T extends CheckoutStatusPayload>(payload: T): T {
  const baseNormalized = normalizeCheckoutBaseRef(payload);
  const cwd = normalizeWorkspacePath(baseNormalized.cwd) ?? baseNormalized.cwd;
  return cwd === baseNormalized.cwd ? baseNormalized : { ...baseNormalized, cwd };
}

export async function fetchCheckoutStatus({
  client,
  cwd,
}: {
  client: CheckoutStatusClient;
  serverId: string;
  cwd: string;
}): Promise<CheckoutStatusPayload> {
  const payload = normalizeCheckoutStatusPayload(await client.getCheckoutStatus(cwd));
  return payload;
}

export async function ensureCheckoutStatus({
  queryClient,
  client,
  serverId,
  cwd,
}: {
  queryClient: QueryClient;
  client: CheckoutStatusClient;
  serverId: string;
  cwd: string;
}): Promise<CheckoutStatusPayload> {
  return await queryClient.fetchQuery({
    queryKey: checkoutStatusQueryKey(serverId, cwd),
    queryFn: () => fetchCheckoutStatus({ client, serverId, cwd }),
    staleTime: Infinity,
  });
}

export function applyCheckoutStatusUpdateFromEvent({
  queryClient,
  serverId,
  message,
}: {
  queryClient: QueryClient;
  serverId: string;
  message: CheckoutStatusUpdate;
}): void {
  const payload = normalizeCheckoutStatusPayload(message.payload);
  const prStatus = payload.prStatus
    ? normalizeCheckoutPrStatusPayload(payload.prStatus)
    : undefined;
  const cachePayload = prStatus ? { ...payload, prStatus } : payload;
  const statusQueryKey = checkoutStatusQueryKey(serverId, payload.cwd);
  const previousStatus = queryClient.getQueryData<CheckoutStatusPayload>(statusQueryKey);
  const checkoutIdentityChanged =
    previousStatus === undefined ||
    previousStatus.isGit !== payload.isGit ||
    previousStatus.currentBranch !== payload.currentBranch ||
    previousStatus.headOid !== payload.headOid;
  const worktreeChanged =
    previousStatus !== undefined &&
    (payload.worktreeRevision !== undefined
      ? previousStatus.worktreeRevision !== payload.worktreeRevision
      : previousStatus.isDirty !== payload.isDirty);
  queryClient.setQueryData(statusQueryKey, cachePayload);
  void queryClient.invalidateQueries({
    queryKey: checkoutCommitsQueryKey(serverId, payload.cwd),
  });
  if (checkoutIdentityChanged || worktreeChanged) {
    // Project skills are checkout-scoped. Identity changes refresh an open menu immediately;
    // working-tree revisions only mark it stale so editing cannot restart discovery mid-typing.
    void invalidateDraftAgentCommandsForCwd({
      queryClient,
      serverId,
      cwd: payload.cwd,
      timing: checkoutIdentityChanged ? "now" : "next-open",
    });
  }

  if (!prStatus) {
    return;
  }

  const previous = queryClient.getQueryData<CheckoutPrStatusPayload>(
    checkoutPrStatusQueryKey(serverId, prStatus.cwd),
  );
  queryClient.setQueryData(checkoutPrStatusQueryKey(serverId, prStatus.cwd), prStatus);

  // The PR activity timeline has no push channel; mark it stale when the pushed PR status
  // meaningfully changed. Active panes refetch immediately, evicted ones on next mount.
  if (hasPrStatusChanged(previous, prStatus)) {
    void invalidatePrPaneTimelineForCheckout(queryClient, { serverId, cwd: prStatus.cwd });
  }
}

function normalizeCheckoutBaseRef<T extends CheckoutStatusPayload>(payload: T): T {
  // COMPAT(workspaceBaseBranch): hosts <= v0.11.2 only send the display ref; remove after 2027-10-14.
  return !payload.isGit || payload.baseRefExact === undefined
    ? payload
    : { ...payload, baseRef: payload.baseRefExact };
}

// requestId changes on every emission and carries no PR state.
function prStatusWithoutVolatileFields(
  prStatus: CheckoutPrStatusPayload,
): Omit<CheckoutPrStatusPayload, "requestId"> {
  const { requestId: _requestId, ...rest } = prStatus;
  return rest;
}

function hasPrStatusChanged(
  previous: CheckoutPrStatusPayload | undefined,
  next: CheckoutPrStatusPayload,
): boolean {
  if (!previous) {
    return true;
  }
  return !equal(prStatusWithoutVolatileFields(previous), prStatusWithoutVolatileFields(next));
}
