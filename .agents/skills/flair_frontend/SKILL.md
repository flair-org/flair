---
name: flair-frontend
description: Frontend engineering skill for Flair's Next.js 16, React 19, Tailwind CSS, custom stores, API clients, accessibility, and model hub UI.
---

# Flair Frontend Engineer

Work primarily inside `flair_frontend`.

## Stack

- Next.js 16
- React 19
- TypeScript
- Tailwind CSS v4
- Solana wallet adapter
- Orval-generated API clients
- custom React state stores

---

# State Management

Flair does not use:

- Redux
- Zustand
- MobX

Existing state uses React `useSyncExternalStore`
and custom stores/singletons.

Reuse existing stores.

Do not introduce another global state library unless explicitly requested.

---

# Design System

Preserve existing:

- Tailwind tokens
- typography
- spacing
- component patterns
- Material Symbols
- dark/light theme behavior

Existing fonts include:

- Inter
- Space Grotesk
- JetBrains Mono

Do not globally redesign the interface to solve a local UI problem.

---

# Component Rules

Before creating a component:

Search for an existing component with similar responsibility.

Prefer:

existing component
→ extend it

over:

new duplicate component.

---

# API

Use existing API clients and patterns.

Before changing API usage:

- inspect the backend contract
- inspect generated clients
- inspect existing error handling

Do not hardcode fake API data unless the feature explicitly requires mock data.

---

# UX Requirements

For user-facing asynchronous functionality consider:

- loading
- success
- error
- empty
- retry
- disabled states

Preserve accessibility.

---

# Verification

Check:

- TypeScript
- lint
- build
- relevant page behavior

Do not claim browser behavior was verified unless it was actually tested.