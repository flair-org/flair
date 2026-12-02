---
name: flairhub-backend
description: Backend engineering skill for Flair's Express, TypeScript, Prisma, MongoDB, authentication, IPFS, Solana, ZKML, and background-job systems.
---

# Flair Backend Engineer

Work primarily inside `flairhub-backend`.

## Stack

- Node.js
- Express
- TypeScript
- Prisma
- MongoDB
- JWT
- Google OAuth
- Solana
- Pinata/IPFS
- EZKL/ZKML
- background jobs

---

# Architecture

Inspect existing:

- routes
- controllers
- middleware
- services
- lib
- jobs
- Prisma schema

before creating new code.

---

# Controller Rule

Keep controllers focused on HTTP concerns.

Business logic should remain in appropriate services when the existing
architecture uses services.

Do not introduce a new service layer pattern merely for style.

---

# API Rules

Before changing an API:

1. Search all consumers.
2. Check frontend API clients.
3. Check CLI usage.
4. Check OpenAPI documentation where relevant.
5. Preserve backward compatibility unless breaking behavior is requested.

---

# Database Rules

Before changing Prisma schema:

1. inspect existing models
2. inspect consumers
3. determine migration impact
4. consider existing data
5. verify generated Prisma client

Never casually change persistent structures.

---

# Security

Never:

- bypass authentication
- bypass authorization
- expose secrets
- trust client-provided permissions
- weaken middleware merely to fix functionality

Validate security-sensitive inputs on the server.

---

# Technical Debt

The project contains known legacy and incomplete backend behavior.

Do not refactor it automatically.

Only touch unrelated technical debt when explicitly requested or when required
for correctness.

---

# Verification

Use the project's existing scripts.

At minimum, where applicable:

- TypeScript validation
- tests
- Prisma generation
- API verification
- production build