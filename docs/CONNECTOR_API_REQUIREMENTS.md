# Connector API Requirements

Base URL (allowlisted): `https://connector.example.com`  
Auth: `X-API-Key: <tenant_api_key>`

## Confirmed (implemented in Frappe)

| Method | Path | Purpose |
|--------|------|---------|
| GET | `/api/facebook/conversations?limit&offset` | List conversations |
| GET | `/api/facebook/conversations/{page_id}/{sender_id}/messages?limit&offset` | Message history |
| POST | `/api/facebook/messages/send` | Outbound text (`page_id`, `recipient_id`, `text`, `idempotency_key`) |
| GET | `/api/instagram/conversations?limit&offset` | List Instagram conversations (Step 1) |

### Instagram list envelope (confirmed)

Top-level keys: `tenant_id`, `provider`, `total`, `conversations`, `limit`, `offset`, `has_more`, `next_offset`.

### Instagram conversation **item** fields

Required for DocType sync (fail closed if absent on non-empty items):

- `account_id` (required)
- `sender_id` (required)

Optional display fields (mapped when present/valid; never block sync):

- `last_message` → `last_message_preview` (max 500)
- `last_message_at` → `last_message_at` (ISO string or Unix seconds/ms)
- `last_message_direction` (reserved; not mapped in Step 1)
- `message_count` (reserved; not mapped in Step 1)

An empty `conversations: []` list is a successful zero-import sync.

Pagination fields: `total`, `limit`, `offset`, `has_more`, `next_offset`  
History: each batch chronological; offset `0` = newest batch.

## Pending (not invented / not called)

### Instagram

- Message history (exact path + item schema)
- Send text / media (outbound disabled in Frappe Step 1)
- OAuth asset linking

### WhatsApp

- List conversations
- Message history
- Session send text / media
- Template send
- Delivery status webhooks
- 24-hour window metadata

### Onboarding / OAuth (Facebook Phase 3.1 — confirmed)

Auth: `X-API-Key` (server-side). Base URL must not duplicate `/api`.

| Method | Path | Purpose |
|--------|------|---------|
| POST | `/api/auth/facebook/prepare` | Start Facebook OAuth session |
| GET | `/api/auth/facebook/authorization?session_id=` | **Authoritative** session status (authorization ≠ page connection) |

#### Prepare (`POST /api/auth/facebook/prepare`)

- **Request body:** empty / unused (ERPNext sends `{}`). Do **not** send `flow_mode` or `return_url`.
- **`flow_mode`:** determined by the Connector (global feature flag + registered tenant config).
- **Return URL:** registered on the Connector tenant (not passed per request).
- **OAuth session TTL:** `expires_in` seconds; confirmed default/max **600**.
- **Success response fields:** `tenant_id`, `login_url`, `expires_in`, `session_id`, `flow_mode`, `provider`, `page_connection_status`.
- **Login URL field name:** `login_url` (not `authorize_url` / `authorization_url`).
- ERPNext maps Connector `login_url` → response `login_url`, and may expose compatibility alias `authorize_url` = same value.
- ERPNext treats return flow as ready only when `flow_mode` is `erpnext_return` (not `legacy`).

#### Authorization status (`GET /api/auth/facebook/authorization`)

- Query: `session_id`
- Authoritative for pending / authorized / cancelled / expired / failed
- Browser return query hints are untrusted: `provider`, `session_id`, `status`, `reason` (optional), `page_connection_status`

ERPNext browser return path: `/omnichannel/facebook/oauth/return`.

Page discovery / connect (Phase 3.2 — confirmed):

| Method | Path | Purpose |
|--------|------|---------|
| POST | `/api/facebook/pages/list` | Body: `{ "facebook_user_id" }`. Returns `{ "pages": [{ "id", "name", "tasks" }] }`. No tokens. |
| POST | `/api/facebook/pages/connect` | Body: `{ "facebook_user_id", "page_id" }`. Returns `{ "tenant_id", "provider", "page_id", "page_name", "credentials_connected", "webhook_status", "webhook_verified", "subscribed_fields", "webhook_error", "profiles_reopened?" }`. Verifies Meta `/{page-id}/subscribed_apps`. Same endpoint supports webhook retry / reconnect. |
| GET | `/api/facebook/pages/connections` | Local-first connected Page inventory (no Graph). Returns `{ "tenant_id", "provider", "connections": [{ "page_id", "page_name", "connection_status", "webhook_status", "webhook_verified", "token_health", "connected_at", "updated_at", "reconnection_required", "reconnection_reasons", "remote_unsubscribe_*" }] }`. Statuses: `active`/`revoked`/`paused`. |
| POST | `/api/facebook/pages/disconnect` | Body: `{ "page_id" }`. Returns `{ "tenant_id", "provider", "page_id", "status", "profiles_deleted", "webhook_unsubscribe", "webhook_unsubscribe_error", "idempotent", "instagram_protection" }`. History-preserving on ERPNext. |
| POST | `/api/facebook/pages/delete/preview` | Permanent deletion preview (feature-flagged). Body: `{ "page_id" }`. Returns counts, `generation`, `confirmation_token` (TTL ~900s). |
| POST | `/api/facebook/pages/delete` | Permanent Connector purge. Body: `{ "page_id", "confirm": true, "confirmation_token" }`. Returns `deletion_operation_id`, `lifecycle_status=connector_purged`, `cross_system_complete=false`. |
| GET | `/api/facebook/pages/delete/operation` | Recover operation by `page_id` or `deletion_operation_id`. |
| POST | `/api/facebook/pages/delete/complete` | Body: `{ "deletion_operation_id", "confirm": true }` after ERPNext local purge + exclusive file cleanup. |

Legacy suggested paths (not called):

- `GET /api/meta/assets` (pending)
- `POST /api/meta/assets/link` (pending)

### Incremental sync (recommended)

- Cursor-based conversation delta feed to avoid unbounded polling

### Inbound notifications (Frappe receiver ready — Connector client pending)

Frappe exposes a guest HMAC endpoint for near-real-time Facebook inbound
message tips. Exact payload, headers, and signing rules:

→ `docs/FACEBOOK_INBOUND_NOTIFICATIONS.md`

Connector must POST after verifying Meta webhooks; Frappe never trusts
caller-supplied conversation names or job paths.

## Frappe guarantees

- No Meta access tokens stored in Frappe
- API keys never sent to browser JS
- One site ↔ one connector tenant ID in Omnichannel Settings
