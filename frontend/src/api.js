function boot() {
  return window.omnichannelBoot || {};
}

function csrf() {
  return boot().csrf_token || (window.csrf_token || "");
}

/** Extract user-facing error text from a Frappe `/api/method` JSON body. */
export function frappeErrorMessage(data, fallback = "Request failed") {
  let message = fallback;
  try {
    const msgs = JSON.parse(data?._server_messages || "[]");
    if (msgs.length) message = JSON.parse(msgs[0]).message || message;
  } catch (_) {
    /* ignore */
  }
  if (data?.exception) message = data.exception;
  return message;
}

/**
 * Return the method payload from a Frappe JSON response.
 * `_server_messages` alone must not discard a successful `message` body.
 */
export function unwrapFrappeMessage(data, { ok = true } = {}) {
  if (!ok || data?.exc) {
    throw new Error(frappeErrorMessage(data, data?.exc || "Request failed"));
  }
  return data?.message;
}

export async function call(method, args = {}) {
  const body = new URLSearchParams();
  Object.entries(args).forEach(([key, value]) => {
    if (value === undefined || value === null) return;
    body.append(key, typeof value === "object" ? JSON.stringify(value) : String(value));
  });

  const response = await fetch(`/api/method/${method}`, {
    method: "POST",
    credentials: "same-origin",
    headers: {
      "Content-Type": "application/x-www-form-urlencoded; charset=UTF-8",
      Accept: "application/json",
      "X-Frappe-CSRF-Token": csrf(),
      "X-Requested-With": "XMLHttpRequest",
    },
    body,
  });

  const data = await response.json();
  return unwrapFrappeMessage(data, { ok: response.ok });
}

export function newNonce() {
  if (crypto?.randomUUID) return crypto.randomUUID();
  return `n-${Date.now()}-${Math.random().toString(16).slice(2)}`;
}
