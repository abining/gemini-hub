# Third-Party Notices and Attribution

Gemini Hub incorporates or depends on the following third-party open-source projects.
All original copyright notices and license texts are preserved below.

---

## 1. Nativu5/Gemini-FastAPI

- **Repository**: https://github.com/Nativu5/Gemini-FastAPI
- **Verified Revision**: `36590ce68ed51225ab43347d819bf7d2e850e814` (2026-11-24)
- **Local Scope**: `app/` (upstream provider wrapper, LMDB conversation reuse store, OpenAI/Gemini schema & tool adapters, media handling, middleware) and `tests/upstream/` (upstream regression suite).
- **Adaptations in `app/`**:
  - `app/utils/config.py`: Added default empty list for `GeminiConfig.clients` and default factory for `Config.gemini` so the application can import and boot cleanly in empty-pool mode without a static `config/config.yaml` file.
- **License**: MIT License

```text
MIT License

Copyright (c) 2025 Yongkun Li

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```

---

## 2. HanaokaYuzu/Gemini-API (`gemini-webapi`)

- **Repository**: https://github.com/HanaokaYuzu/Gemini-API
- **PyPI Package**: `gemini-webapi==2.1.1` (pinned unmodified dependency; wheel sha256 `9192455580ad3eb0c6c0600df5962cc3bd40d9e311150c3f043c8a376e69680e`)
- **Inspected Revision**: `f14269ab3271f7d481191610195bd8c9ffee02e4` (2026-11-10)
- **License**: GNU Affero General Public License v3.0 (AGPL-3.0). See root `LICENSE` for the full license text. Corresponding source for the networked service must be made available to users in accordance with AGPL-3.0 Section 13.

---

## 3. Architectural References (Not Imported Directly)

- **zhiyu1998/Gemi2Api-Server** (https://github.com/zhiyu1998/Gemi2Api-Server, revision `702ab95730cbcb6bee323d7564db9e6bd5b5d2a3`, MIT License, Copyright (c) 2025 RrOrange): Referenced conceptually for multi-account cooldown/backoff and failure degradation patterns; no code or HTTP wire-patching fragments (`gemini_wire.py`) were copied.

---

## 4. Key Python Runtime Dependencies

Exact resolved versions and hashes are recorded in `uv.lock`:
- `fastapi` (MIT)
- `starlette` (BSD-3-Clause)
- `pydantic` / `pydantic-settings` (MIT)
- `uvicorn` (BSD-3-Clause)
- `curl-cffi` (MIT)
- `lmdb` (OpenLDAP Public License)
- `loguru` (MIT)
- `orjson` (Apache-2.0 / MIT)
- `cryptography` (Apache-2.0 OR BSD-3-Clause)
- `jsonschema` / `referencing` (MIT)
- `regex` (Apache-2.0)

---

## 5. Browser Rendering Libraries (Vendored)

- **markedjs/marked**: https://github.com/markedjs/marked, version `18.4.0`, MIT. The fixed browser bundle and original license are included in `web/vendor/marked/`.
- **cure53/DOMPurify**: https://github.com/cure53/DOMPurify, version `3.5.1`, dual-licensed under Apache-2.0 or MPL-2.0. The fixed browser bundle and original license texts are included in `web/vendor/dompurify/`.

---

## 6. czg86389-hub/muse2api (`extension/`)

- **Repository**: https://github.com/czg86389-hub/muse2api
- **Inspected Revision**: `59c413a85eecfb2e35da5d0895db20503dae73df`
- **Local Scope**: `extension/` (adapted the explicit click-to-import MV3 popup UX and active-tab cookie-store lookup pattern for Gemini cookies and Gemini Hub short-lived pairing tokens; did not copy permanent broad origin permissions or stored management API keys).
- **License**: MIT License

```text
MIT License

Copyright (c) 2026 MUSE2API Authors

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
