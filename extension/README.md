# Gemini Hub Browser Extension (MV3)

Chrome / Edge Manifest V3 browser extension for explicitly importing your active `https://gemini.google.com` session cookies into a self-hosted Gemini Hub instance using a short-lived, one-use pairing token.

## Security Model

- **Explicit click only**: No background service worker or automatic cookie extraction.
- **Strict cookie whitelist**: Reads only `__Secure-1PSID` and optional `__Secure-1PSIDTS` using two named `chrome.cookies.get` lookups scoped to the active `https://gemini.google.com` tab's exact `cookieStoreId`. Fails closed if the active tab is not Gemini or the store/required cookie cannot be resolved.
- **Minimal origin permissions**: Permanent host permission is restricted to `https://gemini.google.com/*`. Permission for your Gemini Hub server is requested at runtime for the selected origin only (`https://*` or loopback `http://127.0.0.1` / `http://localhost` / `http://[::1]`), rejecting URL credentials, query strings, fragments, and non-root paths.
- **One-use pairing token**: Uploads with `credentials: "omit"` and `redirect: "error"` using a 5-minute, one-use pairing bearer token created in the Gemini Hub Admin UI. Cookies and pairing tokens are never persisted in browser storage or logged.
- **Saved is not verified**: Newly imported accounts start **disabled**. You must probe and manually enable them in the Gemini Hub Admin UI.

## Installation & Usage

See [安装说明.txt](安装说明.txt) for step-by-step Chinese installation and troubleshooting instructions in Chrome and Edge (`chrome://extensions` / `edge://extensions`, Developer mode -> Load unpacked).

## License & Attribution

- Distributed under the GNU AGPL-3.0 license as part of Gemini Hub (see root `LICENSE`).
- Explicit import UX and active-tab cookie-store lookup pattern adapted from [czg86389-hub/muse2api](https://github.com/czg86389-hub/muse2api) (`extension/`, commit `59c413a85eecfb2e35da5d0895db20503dae73df`, MIT License, Copyright (c) 2026 MUSE2API Authors). See [NOTICE.txt](NOTICE.txt) for full license notices.
