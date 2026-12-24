# ADR 0001: Shadow DOM for Widget Isolation

**Status:** Accepted
**Date:** 2025-12-15
**Decision Makers:** Cayman Roden

## Context

The embeddable chat widget must render on any third-party website without breaking the host page's layout or being affected by its styles. Three isolation strategies were evaluated:

| Approach | CSS Isolation | JS Isolation | Bundle Overhead | Cross-Origin Issues |
|----------|--------------|--------------|-----------------|---------------------|
| **Shadow DOM** | Full | None | Minimal | None |
| **iframe** | Full | Full | Significant | CORS, message passing |
| **Plain DOM** | None | None | Minimal | None |

## Decision

Use Shadow DOM via `attachShadow({ mode: 'open' })` for widget isolation.

The widget is a single IIFE (`widget/src/chatbot.js`) that reads configuration from `data-*` attributes on its own `<script>` tag, creates a Shadow DOM root, and renders the entire chat UI inside it. All styles are scoped to the shadow root.

## Consequences

**Benefits:**
- Page styles and widget styles stay separate, whatever framework the page uses
- No external dependencies
- No cross-origin restrictions -- widget communicates directly with the API via WebSocket/REST
- No second document to load, as an iframe would need

**Tradeoffs:**
- No JavaScript isolation from the host page. A malicious host page can read and change the shadow DOM. For a chat widget, this is acceptable -- the widget handles no secrets beyond a public API key.
- Needs a browser with Shadow DOM v1. No polyfill is included.

**Not measured:** load time, time to interactive and behavior across real third-party pages.
