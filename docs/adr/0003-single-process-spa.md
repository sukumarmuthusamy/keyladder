# ADR 0003: Dashboard is a static SPA served by the gateway

Status: accepted (2026-11-26)

## Context
The blueprint proposed Next.js. A Next.js server would add a Node runtime, a second port, and a
backend-for-frontend layer to secure.

## Decision
The dashboard is a React + TypeScript app built with Vite into static files that ship inside the
Python package and are served by the gateway on the same origin. The admin API uses an HttpOnly,
SameSite=Strict session cookie plus a CSRF header; there is no CORS on admin routes.

## Consequences
One process, one port, one thing to secure. Node is only needed to build the dashboard, not to run it.
