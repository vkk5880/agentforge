/** Return the URL only when it is plain http(s); anything else (javascript:, data:, ...) is dropped. */
export function safeHref(value: string): string | null {
  try {
    const url = new URL(value.trim());
    return url.protocol === "http:" || url.protocol === "https:" ? url.href : null;
  } catch {
    return null;
  }
}

const SCALE = 6;

/** Decimal string to integer micro-units, so budget ratios never touch floating point money. */
export function microUnits(value: string): bigint {
  const [whole = "0", fraction = ""] = value.split(".");
  return BigInt(whole || "0") * 10n ** BigInt(SCALE) + BigInt(fraction.padEnd(SCALE, "0").slice(0, SCALE) || "0");
}

export function percentOf(part: string, whole: string | null): number {
  if (whole === null) {
    return 0;
  }
  const total = microUnits(whole);
  if (total === 0n) {
    return 0;
  }
  return Math.min(100, Number((microUnits(part) * 100n) / total));
}
