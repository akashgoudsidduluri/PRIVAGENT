# SEE — Known Limitations (honest, do not claim otherwise)

- Monitoring lifecycle proven on a controlled dynamic page and on a live Flipkart price read (₹8,999). A real external condition-change notification (e.g. an actual retailer price drop) has NOT been observed; the demo uses an already-satisfied threshold (₹8,999 < ₹9,000), which must be labelled initially-satisfied, never a price drop.
- Scheduled-task firing proven in controlled runs; a real scheduled fire on the laptop has not yet been observed.
- Extension-driven browser execution proven in headless Chromium with the real extension loaded; live pairing and navigation on the user's own Chrome has not yet been proven.
- Gmail: stored Google connection is the wrong account (b21650406@gmail.com) with a dead refresh token. Reconnect as akashgoudsidduluri@gmail.com is required; until then the Connectors page must show disconnected.
- `verify_connection` for Slack/GitHub is still presence-only (a dead token there would still show connected). Not used in the demo.
- `main.py:321` still hardcodes a `:5173` callback redirect. Not on the demo path when `PRIVAGENT_OAUTH_REDIRECT_ORIGIN=http://localhost:8001` is set.
- `EmailClassificationResult` has no persisted `classifier_degraded` field; degraded classification is visible only in the capped verdict + reasoning text.
- Browser-leg redirect hops are now validated (url_safety.py); the earlier browser_read.py:238 residual is closed in this build.
- OCR leg reports unavailable in this VM (tesseract absent); not used in the demo.
- Test suite: 25 skipped, 1 xfailed, 6 xpassed in the backend gate. The 6 xpasses are expected-failure markers that now pass (B10 review deferred past SEE); they do not hide failures.
- The pushed `see-final-demo` branch excludes binary images (snapshot tool is UTF-8 only, 16 MiB cap). Hero/screenshot PNGs are absent from the branch; the UI works without them.
- VM egress blocks some external HTTPS (Flipkart/LeetCode in the VM); the laptop run is the real external verification.
