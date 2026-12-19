# Zero-Knowledge Per-User Encryption Vault

Meetings Cloud uses **Operator-Blind, Stateless Envelope Encryption (AES-256-GCM)** so that **only the authenticated user can decrypt their data** — neither the app operator, nor Neon PostgreSQL, nor GCP Secret Manager holds the key to decrypt any user's meetings, transcripts, actions, calendar events, projects, digests, annotations, or chat history.

---

## How It Works

```
┌─────────────────────────────────────────────────────────────────────────┐
│ 1. User clicks "Continue with Google" (scope: drive.appdata)            │
│    └─► Backend fetches (or creates) a random 256-bit DEK stored ONLY    │
│        in the user's private Google Drive `appDataFolder`               │
│        (`meetings-vault-dek-v1.json`).                                  │
│    └─► DEK is NEVER written to Neon DB, disk, or GCP Secret Manager.    │
│                                                                         │
│ 2. Stateless Session Delivery                                           │
│    └─► DEK is sealed with a session-bound HKDF key into an              │
│        HttpOnly; Secure; SameSite=Lax browser cookie (`meetings_vault`).│
│    └─► Cloud Run stays 100% stateless — zero keys cached between reqs.  │
│                                                                         │
│ 3. Per-Request In-RAM Encryption & Decryption (AES-256-GCM + AAD)       │
│    └─► Middleware unwraps DEK into Python ContextVar for the duration   │
│        of the single HTTP request, then discards it.                    │
│    └─► Every sensitive field is encrypted with a fresh 96-bit nonce and │
│        AAD = "meetings-zk-v1|{user_id}|{table}|{field}".                │
│    └─► Stored in Neon DB strictly as `zk:v1:<base64url(nonce||ct||tag)>`│
│                                                                         │
│ 4. Zero-Leak Full-Text Search                                           │
│    └─► When the vault is active, search runs in RAM over the user's     │
│        decrypted records (<5ms) — zero plaintext enters Postgres FTS.   │
└─────────────────────────────────────────────────────────────────────────┘
```

## Encrypted Tables & Columns

| Table | Encrypted Columns (AES-256-GCM) |
|---|---|
| `meetings` | `title`, `summary_md`, `transcript_text`, `raw_md`, `drive_url`, `attendees`, `decisions`, `meta` |
| `meeting_digests` | `data` (email context, AI summaries, research) |
| `actions` | `text`, `owner` |
| `projects` | `name`, `description`, `summary` |
| `calendar_events` | `title`, `description`, `hangout_link`, `html_link`, `attendees`, `prep_brief`, `raw` |
| `annotations` | `quote`, `note` |
| `chats` | `question`, `answer`, `sources` |

## Threat Model Summary

- **Full Neon PostgreSQL database dump**: Attacker gets only `zk:v1:...` AES-256-GCM ciphertexts. Zero plaintext titles, transcripts, emails, or actions.
- **Operator with Neon DB + GCP Secret Manager (`SESSION_SECRET` + `SAAS_ENCRYPTION_KEY`)**: Still **cannot decrypt** any user's vault data because the 256-bit `DEK` is never stored in Neon DB or Secret Manager — it exists only in the user's own Google Drive `appDataFolder` and their live `HttpOnly` browser cookie.
- **Cross-user / cross-column tampering**: Every ciphertext is authenticated with `AAD = "meetings-zk-v1|{user_id}|{table}|{field}"`. Copying ciphertext from User A to User B or modifying 1 bit immediately raises `InvalidTag`.
- **Logout**: Deletes both `meetings_session` and `meetings_vault` cookies; the server retains zero decryption capability.

## Enabling on Existing Accounts

1. Re-sign in with Google once (grants `https://www.googleapis.com/auth/drive.appdata`).
2. Open **Settings → Account & Preferences → Zero-Trust & Zero-Knowledge Security** and click **Encrypt existing rows** (`POST /api/vault/migrate`) to convert any pre-vault plaintext rows to AES-256-GCM ciphertext.

---

## Strict Zero-Trust Mode (Client-Side WebCrypto PBKDF2-SHA256)

For maximum **Zero-Trust** (where even compromising **Google Drive + Neon DB + GCP Secret Manager + Cloud Run** simultaneously cannot decrypt a single byte):

1. Open **Settings → Account & Preferences → Upgrade to Strict Zero-Trust Passphrase**.
2. Your browser generates a fresh 256-bit `DEK` locally via `window.crypto.subtle`, derives a 256-bit `KEK` via **PBKDF2-HMAC-SHA256 (600,000 iterations)** from your passphrase, and wraps `DEK` with **AES-256-GCM**.
3. **Your passphrase never leaves the browser.** Only `{wrapped_dek, salt_b64, iv_b64, iterations, fingerprint}` is saved via `POST /api/vault/envelope`.
4. The server immediately **deletes the `meetings_vault` cookie**, re-encrypts all existing rows AND your BYOK AI credentials (`ai_credentials`) under your personal `DEK` (`zk:v1:...`), and enforces **`423 Locked`** on every `/api/*` data endpoint unless the browser sends the valid ephemeral `X-Vault-Key` header (held only in tab `sessionStorage`, wiped on tab close or **Lock Vault Now**).
5. Every HTTP response includes strict Zero-Trust headers (`Strict-Transport-Security`, `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `Permissions-Policy`).
