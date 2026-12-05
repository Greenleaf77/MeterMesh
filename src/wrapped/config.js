export const WRAPPED_ENABLED = true;
export const WRAPPED_YEAR = 2026;

export function isWrappedAvailable(payload) {
  return WRAPPED_ENABLED && payload.wrapped_enabled !== false;
}

export function isWrappedSyncing(data, {
  manualRefreshPending = false,
  syncStatusPending = false,
  operationState = data?.operation?.state
} = {}) {
  return data?.sync?.state === "running"
    || manualRefreshPending
    || syncStatusPending
    || ["queued", "running"].includes(operationState);
}
