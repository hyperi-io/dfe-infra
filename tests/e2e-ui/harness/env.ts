// Project:   dfe-infra
// File:      tests/e2e-ui/harness/env.ts
// Purpose:   Deployment endpoints for the suite, from env with laptop defaults
//
// License:   BUSL-1.1
// Copyright: (c) 2026 HYPERI PTY LIMITED
//
// Single source for every endpoint the suite touches. Env-driven so the same
// suite runs against any deployment (product rule: no deployment is special);
// the defaults match the laptop port-forward layout in the README.

export const HYPERDX_URL = process.env.HYPERDX_URL ?? 'https://localhost:18080';
export const DFE_UI_URL = process.env.DFE_UI_URL ?? 'http://localhost:13001';
// 8000 because the engine builds its OIDC redirect URI from this origin, and an
// IdP accepts only registered ones.
export const ENGINE_URL = process.env.ENGINE_URL ?? 'https://localhost:8000';
