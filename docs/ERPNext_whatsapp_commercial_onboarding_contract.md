# ERPNext ↔ Connector — WhatsApp Commercial Embedded Signup Onboarding

**Phase:** 3.6.4.3 (staging acceptance; deploy with feature OFF)  
**Flow:** WhatsApp Embedded Signup v4 (`sessionInfoVersion=3`, `response_type=code`)  
**Public API prefix:** `/api` (reverse-proxy) → Connector routes below without `/api`  
**Feature flag:** `ENABLE_WHATSAPP_COMMERCIAL_SIGNUP` (default `false`)

When the flag is OFF, all commercial routes return **404**. Legacy `ENABLE_WHATSAPP_SIGNUP` start/complete is unchanged.

## Authentication

| Actor | Auth |
|-------|------|
| ERPNext server | `X-API-Key` tenant header |
| Browser launcher | One-time `ticket` (GET launcher) then `launcher_proof` (POST writes) + Origin allowlist |
| Never | Access tokens, App Secret, registration PIN, or API keys in browser responses |

## Return URL (never browser-supplied)

Path: `/omnichannel/whatsapp/signup/return`  
Origin: administratively registered Facebook OAuth return origin for the tenant  
(or explicit WhatsApp settings row when `erpnext_return_enabled=1`).

Opt-out: `tenant_whatsapp_oauth_settings.erpnext_return_enabled=0`.

## Session lifecycle

1. ERPNext `POST /whatsapp/commercial/signup/prepare` → `session_id`, `launcher_url` (contains one-time ticket).
2. Browser opens launcher → ticket redeemed once → HTML authorization-only page (not a dashboard).
3. Meta Embedded Signup; launcher posts `session-event` + `authorization-code` with `launcher_proof`.
4. Connector exchanges code, verifies permissions/WABA/phones, stores encrypted session token + asset snapshot. **No phones connected yet.**
5. ERPNext polls `GET .../status` and `GET .../phones`.
6. For each selected phone: `POST .../confirm` (optional `registration_pin`).
7. Inventory: `GET /whatsapp/commercial/connections`.

**Multi-phone:** same authorized session supports repeated `confirm` (one `phone_number_id` per call). New Embedded Signup only when authorization expires or a different WABA is needed.

### Session status values

`pending` | `launcher_ready` | `authorizing` | `authorized` | `cancelled` | `expired` | `failed`

Legacy statuses may also appear on the shared table: `processing` | `completed`.

### Expiry

| Artifact | TTL |
|----------|-----|
| Signup session | 900s |
| Launcher ticket | 600s (one-time) |
| Launcher proof | ≤ ticket TTL / session expiry |

Cancel / expire scrubs ticket, proof, encrypted access token, and encrypted authorization code.

---

## Routes (ERPNext)

### `POST /whatsapp/commercial/signup/prepare`

**Auth:** tenant API key  

**Response 200:**
```json
{
  "provider": "whatsapp",
  "flow": "commercial_embedded_signup",
  "session_id": "<opaque>",
  "tenant_id": "<tenant>",
  "launcher_url": "https://connect.tarteebagency.com/api/whatsapp/commercial/signup/launcher?ticket=<one-time>",
  "return_url": "https://<erpnext-host>/omnichannel/whatsapp/signup/return",
  "expires_in": 900,
  "ticket_expires_in": 600,
  "app_id": "<META_APP_ID>",
  "configuration_id": "<WHATSAPP_CONFIG_ID>",
  "embedded_signup_version": "v4",
  "session_info_version": "3",
  "response_type": "code",
  "status": "launcher_pending",
  "requires_explicit_phone_confirmation": true,
  "multi_phone_confirmations_supported": true
}
```

**Errors:** `403` ineligible/opt-out; `409` return URL invalid; `503` misconfigured; `404` feature OFF.

### `GET /whatsapp/commercial/signup/status?session_id=`

**Auth:** tenant API key  

**Response 200:**
```json
{
  "provider": "whatsapp",
  "flow": "commercial_embedded_signup",
  "session_id": "...",
  "tenant_id": "...",
  "status": "authorized",
  "flow_mode": "erpnext_return",
  "error_code": null,
  "authorization_complete": true,
  "waba_id": "<verified>",
  "requires_explicit_phone_confirmation": true,
  "connection_executable": true,
  "multi_phone_confirmations_supported": true,
  "expires_at": 0,
  "return_url": "https://.../omnichannel/whatsapp/signup/return"
}
```

**Errors:** `404` unknown/cross-tenant; `404` feature OFF.

### `GET /whatsapp/commercial/signup/phones?session_id=`

**Auth:** tenant API key  

Authorized phone inventory for the session (no connect).  

**Errors:** `404` / `409` invalid session; `404` feature OFF.

### `POST /whatsapp/commercial/signup/cancel`

**Auth:** tenant API key  

**Request:**
```json
{ "session_id": "..." }
```

**Response 200:** `{ "provider":"whatsapp", "session_id":"...", "status":"cancelled", "error_code":"signup_cancelled" }`

### `POST /whatsapp/commercial/signup/confirm`

**Auth:** tenant API key  

**Request:**
```json
{
  "session_id": "...",
  "phone_number_id": "1234567890",
  "registration_pin": "123456"
}
```

`registration_pin` is optional unless the connector returns `phone_registration_required`. Pattern: exactly six digits. **Never logged or returned.**

**Success 200:**
```json
{
  "provider": "whatsapp",
  "session_id": "...",
  "phone_number_id": "...",
  "waba_id": "...",
  "display_phone_number": "+1...",
  "verified_name": "...",
  "authorization_complete": true,
  "phone_registered": true,
  "webhook_verified": true,
  "connection_status": "connected",
  "messaging_delivery_tested": false,
  "duplicate": false,
  "registration_status": "already_registered|registered|registered_reconciled",
  "webhook_status": "subscribed",
  "attempt_id": "..."
}
```

Idempotent duplicate (`duplicate: true`) when the phone is already active for the tenant.

**PIN required 409:**
```json
{
  "detail": {
    "error_code": "phone_registration_required",
    "message": "A six-digit Cloud API registration PIN is required",
    "action": "provide_registration_pin",
    "session_id": "...",
    "phone_number_id": "...",
    "registration_state": "registration_required"
  }
}
```

### `GET /whatsapp/commercial/connections`

**Auth:** tenant API key  

Read-only inventory (no Graph mutations, no tokens):

```json
{
  "provider": "whatsapp",
  "tenant_id": "...",
  "count": 1,
  "connections": [
    {
      "waba_id": "...",
      "phone_number_id": "...",
      "display_phone_number": "+1...",
      "verified_name": "...",
      "connection_status": "connected|disconnected",
      "registration_status": "...",
      "webhook_status": "...",
      "webhook_verified": true,
      "token_health": "present|missing|expired",
      "connected_at": 0,
      "reconnection_required": false,
      "reconnection_reasons": []
    }
  ]
}
```

---

## Launcher browser contracts (public)

### `GET /whatsapp/commercial/signup/launcher?ticket=`

- One-time redeem → HTML authorization UI.
- Issues `launcher_proof` into page boot JSON (never in URL).
- Headers: `Cache-Control: no-store`, `Referrer-Policy: no-referrer`.
- Ticket values are redacted from application access logs.
- Replay → `400`; expired → `410`.

### `POST /whatsapp/commercial/signup/session-event`

**Body:** `session_id`, `launcher_proof`, `event`, optional `waba_id` / `phone_number_id` / `business_id` (hints only; Graph-verified).  
**Origin:** `https://connect.tarteebagency.com` when Origin/Referer present.  
Meta `postMessage` accepted only from HTTPS `facebook.com` / `*.facebook.com`.

### `POST /whatsapp/commercial/signup/authorization-code`

**Body:** `session_id`, `launcher_proof`, `code`. Code consumed once (encrypted at rest until exchange).

`session_id` alone **cannot** authorize these writes.

---

## Error codes → HTTP

| error_code | HTTP | Notes |
|------------|------|-------|
| (feature off) | 404 | All commercial routes |
| `invalid_session` | 403/404 | Proof/ticket/session |
| `session_expired` | 410 | Ticket/proof/session TTL |
| `signup_cancelled` | 200 (cancel) / 409 | |
| `coexistence_unsupported` | 409 | |
| `unauthorized_phone` | 403 | |
| `missing_required_permissions` / `granular_access_denied` | 403 | |
| `token_exchange_failed` / `token_validation_failed` / Graph stages | 502 | |
| `phone_registration_required` | 409 | `action=provide_registration_pin` |
| `phone_registration_failed` | 502 | PIN mismatch → `action=provide_registration_pin` |
| `phone_registration_unknown` / `connection_recovery_required` | 502 | Reconcile/retry |
| `phone_verification_failed` | 409 | |
| `phone_ownership_conflict` | 409 | Cross-tenant; no remote mutation after reject |
| `webhook_subscription_failed` / `webhook_verification_failed` | 502/503 | No active mapping |
| `connection_persistence_failed` | 502 | |
| `connection_in_progress` | 409 | Concurrent confirm / stale worker |

## Connection success criteria

All must be true: `authorization_complete`, `phone_registered`, `webhook_verified`, `connection_status=connected`.  
`messaging_delivery_tested` is **always false** during onboarding.

## Retry / recovery

- Graph HTTP never inside an open SQLite write transaction.
- Checkpoints in `whatsapp_connection_attempts`; lease blocks concurrent confirms.
- Uncertain registration → re-inspect remote before repeating `register`.
- Stale workers with outdated `updated_at` are rejected.
- Shared WABA: single-phone failure does not unsubscribe the WABA.

## Feature OFF behavior

Commercial prepare/launcher/writes/confirm/connections → **404**.  
Legacy WhatsApp signup/start/complete and messaging/FB/IG routes unchanged.
