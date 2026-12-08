const KEY = "printstash.return-after-login";
// Only deep links that arrive from another application are worth restoring.
const RESTORABLE = /^\/ingest\/[A-Za-z0-9_-]+(\?then=(print|save))?$/;

export function rememberReturnPath(path: string): void {
  if (RESTORABLE.test(path)) sessionStorage.setItem(KEY, path);
}

/** Where a fresh login lands: the remembered deep link once, else the library. */
export function takeReturnPath(): string {
  const path = sessionStorage.getItem(KEY);
  sessionStorage.removeItem(KEY);
  return path !== null && RESTORABLE.test(path) ? path : "/";
}
