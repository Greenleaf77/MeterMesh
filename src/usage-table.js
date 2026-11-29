export const USAGE_TABLE_PAGE_SIZE = 15;
export const DEFAULT_MODEL_SORT = { key: "total_with_cached_tokens", direction: "desc" };
export const DEFAULT_DAILY_SORT = { key: "day", direction: "desc" };

export function nextTableSort(currentSort, columnKey, defaultDirection = "desc") {
  if (currentSort.key !== columnKey) return { key: columnKey, direction: defaultDirection };
  return { key: columnKey, direction: currentSort.direction === "desc" ? "asc" : "desc" };
}

function numericValue(row, key) {
  return Number(row[key] || 0);
}

export function sortModelRows(rows, sort = DEFAULT_MODEL_SORT, {
  displayNameFor = (row) => row.model,
  totalWithCachedTokens
} = {}) {
  const { key, direction } = sort;
  const order = direction === "asc" ? 1 : -1;
  const shareTotal = Math.max(Number(totalWithCachedTokens || 0), 1);
  const compareNames = (a, b) => String(displayNameFor(a) ?? "")
    .localeCompare(String(displayNameFor(b) ?? ""), undefined, { sensitivity: "accent" });

  function compareColumn(a, b) {
    if (key === "model") return compareNames(a, b);
    if (key === "share") {
      return numericValue(a, "total_with_cached_tokens") / shareTotal
        - numericValue(b, "total_with_cached_tokens") / shareTotal;
    }
    return numericValue(a, key) - numericValue(b, key);
  }

  return [...rows].sort((a, b) => order * compareColumn(a, b)
    || numericValue(b, "total_with_cached_tokens") - numericValue(a, "total_with_cached_tokens")
    || numericValue(b, "total_tokens") - numericValue(a, "total_tokens")
    || compareNames(a, b));
}

export function sortDailyRows(rows, sort = DEFAULT_DAILY_SORT) {
  const { key, direction } = sort;
  const order = direction === "asc" ? 1 : -1;
  return [...rows].sort((a, b) => {
    const comparison = key === "day" ? a.day.localeCompare(b.day) : numericValue(a, key) - numericValue(b, key);
    return order * comparison || b.day.localeCompare(a.day);
  });
}

export function paginateRows(rows, requestedPage, pageSize = USAGE_TABLE_PAGE_SIZE) {
  const totalPages = Math.max(1, Math.ceil(rows.length / pageSize));
  const page = Math.min(Math.max(Number(requestedPage) || 1, 1), totalPages);
  const start = (page - 1) * pageSize;
  return {
    items: rows.slice(start, start + pageSize),
    page,
    totalPages
  };
}

export function truncateModelName(value, maxLength = 20) {
  const name = String(value ?? "");
  return name.length > maxLength ? `${name.slice(0, maxLength)}...` : name;
}
