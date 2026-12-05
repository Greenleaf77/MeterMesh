export const providerOptions = [
  { value: "all", label: "ALL" },
  { value: "codex", label: "CODEX" },
  { value: "claude", label: "CLAUDE" },
  { value: "opencode", label: "OPENCODE" },
  { value: "antigravity", label: "ANTIGRAVITY" },
  { value: "zcode", label: "ZCODE" },
  { value: "cliproxy", label: "CLIPROXY" }
];

export function normalizeProvider(value) {
  return providerOptions.some((option) => option.value === value) ? value : "all";
}

export function visibleProviderOptions(availableProviders) {
  if (!Array.isArray(availableProviders)) return providerOptions;
  return providerOptions.filter(({ value }) => value === "all" || availableProviders.includes(value));
}

export function shouldFallbackUnavailableProvider(activeProvider, availableProviders) {
  return activeProvider !== "all" && Array.isArray(availableProviders) && !availableProviders.includes(activeProvider);
}
