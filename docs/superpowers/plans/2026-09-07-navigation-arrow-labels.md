# Navigation Arrow Labels Implementation Plan

> **For agentic workers:** REQUIRED: Use superpowers:subagent-driven-development (if subagents available) or superpowers:executing-plans to implement this plan. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Add left and right Unicode arrows to the reader's Previous and Next buttons.

**Architecture:** Keep the existing buttons, IDs, event listeners, and CSS unchanged; only their text labels change. Add a browser test assertion for the rendered labels.

**Tech Stack:** Static HTML, vanilla JavaScript browser tests with Node's test runner.

---

## Chunk 1: Labels and verification

**Files:**
- Modify: `reader/static/index.html:190,200`
- Test: `tests/test_app.mjs` (existing app DOM assertions)

- [ ] Update button labels to `← Previous` and `Next →`.
- [ ] Add assertions that the two buttons expose those exact labels.
- [ ] Run the focused browser test, then the full documented test and lint commands.
- [ ] Review documentation impact and commit the implementation.
- [ ] Note that static frontend changes are live on the next request; use
  `sudo systemctl restart tsumego.service` only when a restart is needed.
