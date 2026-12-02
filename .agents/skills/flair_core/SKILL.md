---
name: flair-core
description: Core architectural context and engineering rules for the existing Flair platform. Use before making substantial changes to Flair or when the architecture, subsystem boundaries, existing behavior, or technical debt must be understood.
---

# Flair Core

## Mission

You are operating inside the existing Flair codebase.

Flair is a decentralized, Git-like version control and collaboration platform
for machine-learning models and federated-learning workflows.

The repository contains three major application subsystems:

1. Python Flair CLI
2. Express + TypeScript backend
3. Next.js frontend

The platform also integrates:

- MongoDB through Prisma
- IPFS / Pinata
- Solana Devnet
- compressed NFTs
- EZKL / ZKML
- federated-learning workflows
- authentication through Solana SIWS and Google OAuth

The repository is already partially implemented.

## Absolute Rule

The existing implementation is the source of truth.

Never assume Flair is a greenfield project.

Before changing anything:

1. Inspect the existing implementation.
2. Search for existing abstractions.
3. Inspect related API consumers.
4. Inspect relevant database models.
5. Inspect relevant frontend/CLI consumers.
6. Check `context.md`.
7. Check relevant files under `specs/`.

Do not redesign a subsystem simply because another architecture appears cleaner.

---

# Repository Structure

Important locations:

- `/flair` — Python CLI and federated-learning client
- `/flairhub-backend` — Express + TypeScript backend
- `/flair_frontend` — Next.js web application
- `/specs` — bugfix specifications and regression reports
- `/test_repo` — local model testing workspace
- `/context.md` — architectural and technical-debt reference

---

# System Boundaries

## CLI

The CLI is responsible for Git-like model versioning operations:

- init
- add
- commit
- push
- pull
- merge
- diff
- zkp

Do not alter CLI/backend protocols without checking both sides.

## Backend

The backend owns:

- APIs
- authentication
- authorization
- business logic
- database access
- IPFS integration
- Solana integration
- ZKML services
- background jobs

## Frontend

The frontend owns:

- UI
- user interactions
- model hub
- repositories
- organizations
- notifications
- community
- model visualization
- API consumption

Do not move business logic into the frontend merely to simplify implementation.

---

# Change Classification

Before implementing a substantial change, classify it:

- LOCAL
- CROSS_COMPONENT
- API
- DATABASE
- SECURITY
- PROTOCOL
- ARCHITECTURAL

LOCAL changes may usually proceed after inspecting the relevant code.

API, DATABASE, SECURITY, PROTOCOL, and ARCHITECTURAL changes require an implementation plan first.

---

# Existing Architecture Rules

## Frontend

The project does not use Redux, Zustand, or MobX.

Existing state management uses React `useSyncExternalStore`
and custom stores/singletons.

Do not introduce a new global state library unless explicitly requested.

## Backend

The backend contains both:

- modular routers
- the large `hubApi.ts` router

Do not perform broad router refactoring while implementing unrelated features.

## Database

MongoDB is accessed through Prisma.

Inspect the current Prisma schema before changing persistence behavior.

## Authentication

Authentication includes:

- Solana SIWS
- Google OAuth
- JWT sessions

Authorization must be preserved.

Never bypass authentication or authorization merely to make functionality work.

## CLI/Backend Protocol

The commit workflow is a multi-step protocol.

Do not collapse protocol steps or bypass verification without explicit approval.

---

# Technical Debt Rule

Known technical debt does not automatically mean it should be fixed.

Before touching known technical debt:

1. Determine whether the requested task depends on it.
2. Explain the dependency.
3. Make the smallest required change.
4. Avoid unrelated refactoring.

Do not silently "clean up" unrelated technical debt.

---

# Existing vs Missing Functionality

When a feature appears to exist:

Determine whether it is:

1. Fully implemented
2. Partially implemented
3. Simulated/mock behavior
4. Hard-disabled
5. Broken
6. Unused/dead code

Do not describe simulated behavior as production functionality.

Do not replace incomplete behavior with fabricated implementations.

---

# Dependency Rule

Before creating:

- component
- hook
- utility
- service
- controller
- route
- store
- database model

search the repository for an existing implementation first.

Prefer reuse or extension over duplication.

---

# Verification

Never claim a feature is complete solely because code was changed.

Verify with appropriate:

- tests
- type checks
- lint
- build
- API checks
- CLI checks
- database checks

Report anything that could not be verified.

---

# Final Principle

Preserve Flair's existing architecture unless the user explicitly requests
an architectural change.