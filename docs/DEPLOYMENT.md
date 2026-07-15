# Deployment Guide — Tevet-7

This guide deploys the Tevet-7 **demo** (FastAPI backend + Next.js frontend) on Railway. The same Dockerfiles run on any container host (Fly.io, Render, Cloud Run).

> **What this deploys today.** The backend runs on the SQLite database it creates and seeds at boot (the Drive Producteur demo tenant, accounts `marie` / `pierre` / `admin`, password `tevet7demo`). Data is re-seeded on every restart: it is a demo, not a production data store.
>
> **Not supported yet: PostgreSQL as the application database.** Startup creates SQLite-only FTS5 tables and the SQL templates use the SQLite dialect, so pointing `DATABASE_URL` at Postgres makes the backend fail at boot. Tenants can still connect *their own* Postgres through onboarding (read-only connector); that is a different thing.

---

## 1. Architecture

```
                 ┌───────────────────────────────────────────┐
                 │              Railway project               │
   HTTPS ───────►│  tevet7-frontend (Next.js, public domain)  │
                 │        │  /api/* proxies (server-side)     │
                 │        ▼  private network                  │
                 │  tevet7-backend (FastAPI + SQLite, private)│
                 └───────────────────────────────────────────┘
```

The browser only talks to the frontend. Every `/api/*` route is a server-side proxy that adds the session's backend JWT and forwards to `BACKEND_URL`. The backend therefore needs **no public domain**: keep it on Railway's private network.

---

## 2. Prerequisites

- Push access to the GitHub repo.
- A [Railway](https://railway.com) account.
- An LLM key for at least one provider (`GROQ_API_KEY`, `DEEPSEEK_API_KEY`, `OPENAI_API_KEY` for OpenRouter, or `GEMINI_API_KEY`). Without one, the agent runs on its rule-based path.

---

## 3. Create the two services

Both services come from the same repo. Railway's config file does **not** follow a service's Root Directory, so each service points at its own `railway.json` by absolute path.

### 3.1 Backend — `tevet7-backend`

1. **New Project → Deploy from GitHub repo → tevet-7**, then rename the service `tevet7-backend`.
2. **Settings → Source → Root Directory:** `/agentic-service`
3. **Settings → Config-as-code → Railway config file:** `/agentic-service/railway.json`
   (Dockerfile build, health check on `/ready`, restart on failure.)
4. Set the [backend variables](#41-backend-tevet7-backend). Do **not** generate a public domain.
5. Deploy. The logs should end with `Application startup complete`.

The image listens on `$PORT` (set it to `8001`, see 4.1). Projects whose environment was created before 16 Oct 2025 resolve private names to IPv6 only: set `HOST=::` on the backend there.

### 3.2 Frontend — `tevet7-frontend`

1. **+ New → GitHub Repo → tevet-7**, rename it `tevet7-frontend`.
2. Leave the Root Directory empty (repo root). The default config file `railway.json` at the root applies.
3. Set the [frontend variables](#42-frontend-tevet7-frontend).
4. **Settings → Networking → Generate Domain.** This is the only public URL.
5. Deploy, open the domain, sign in as `marie@tevet7.dev` / `tevet7demo`.

---

## 4. Environment variables

### 4.1 Backend (`tevet7-backend`)

| Variable | Required | Value | Notes |
|---|---|---|---|
| `PORT` | ✅ | `8001` | Fixed port, so the frontend can reach the backend at a known address on the private network. |
| `ENV` | ✅ | `staging` | A public demo. `staging` still refuses to boot with a weak `JWT_SECRET` or with `ALLOW_LEGACY_BODY_IDENTITY`, but allows the demo accounts. `production` also forbids demo seeding, so it is for a real data store only. |
| `JWT_SECRET` | ✅ | `openssl rand -base64 32` | At least 32 characters. |
| `ENABLE_DEMO_SEED` | ✅ | `true` | Seeds the demo tenant at boot. |
| `CORS_ORIGINS` | — | `https://<frontend-domain>` | The browser never calls the backend directly, so CORS only matters if you expose it. |
| `GROQ_API_KEY` / `DEEPSEEK_API_KEY` / `OPENAI_API_KEY` / `GEMINI_API_KEY` | — | provider key | At least one to enable the LLM path. |
| `SQL_TIMEOUT_SECONDS` | — | `10` | Max run time of one agent query. |
| `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` | — | `pk-lf-...` / `sk-lf-...` | Both set → Langfuse tracing. |
| `HOST` | — | `::` | Only for pre-Oct-2025 Railway environments (see 3.1). |
| `LOG_LEVEL` | — | `INFO` | |

Never set `ALLOW_LEGACY_BODY_IDENTITY` on a deployed service: it exists for the local eval only, and the backend refuses to start with it outside `development`.

### 4.2 Frontend (`tevet7-frontend`)

| Variable | Required | Value | Notes |
|---|---|---|---|
| `BACKEND_URL` | ✅ | `http://${{tevet7-backend.RAILWAY_PRIVATE_DOMAIN}}:8001` | Private-network address of the backend (same port as its `PORT`). Read by every `/api/*` proxy (`src/lib/server/backend.ts`). |
| `NEXTAUTH_SECRET` | ✅ | `openssl rand -base64 32` | Signs the session cookie that carries the backend JWT. |
| `NEXTAUTH_URL` | ✅ | `https://<frontend-domain>` | Public URL of the frontend. |

`AGENTIC_SERVICE_URL` is still read as a fallback for `BACKEND_URL`.

---

## 5. Moving to a persistent database (not done yet)

Running on real customer data needs work that is **not** in the codebase:

1. Make startup dialect-aware (no FTS5 on Postgres; use `tsvector` or pgvector for RAG).
2. Generate SQL in the target dialect instead of SQLite's.
3. Versioned migrations (Alembic) instead of create-on-boot.
4. Move the per-process rate limiter and caches to Redis before running more than one replica.

Until then, use `ENV=staging` with the seeded demo.

---

## 6. Langfuse setup

Langfuse is the LLM observability layer — every `/api/chat` request emits a trace with spans for the orchestrator loop, the LLM call, and each tool execution.

### 6.1 Create a Langfuse project

1. Sign up at [cloud.langfuse.com](https://cloud.langfuse.com).
2. **+ New Project → Tevet-7 Production**.
3. Go to **Settings → API Keys → + Create new API keys**.
4. Copy the **Public** and **Secret** keys.

### 6.2 Wire the keys to the backend

In Railway's backend service, set:

```
LANGFUSE_PUBLIC_KEY=pk-lf-...
LANGFUSE_SECRET_KEY=sk-lf-...
LANGFUSE_HOST=https://cloud.langfuse.com
```

Restart the service. The startup log should now show `Tracer active: LangfuseTracer` instead of `Tracer active: LocalTracer`.

### 6.3 Verify traces

1. Log in as `marie@tevet7.dev / tevet7demo`.
2. Ask "Quels sont mes 5 produits les plus vendus ce mois-ci ?"
3. Open Langfuse → **Traces**. You should see a single trace with:
   - Tool spans for `sql_read_tool` (with the rewritten SQL).
   - Latency and token counts. Token counts are only non-zero when an LLM key
     is set: the rule-based path used by the demo makes no LLM call.

### 6.4 (Optional) Self-host Langfuse

For tenants with data-residency requirements, self-host Langfuse via `agentic-service/docker-compose.yml` (Postgres + Langfuse). Set `LANGFUSE_HOST` to your self-hosted URL. Langfuse needs its own Postgres.

---

## 7. Custom domain

### 7.1 Frontend (the user-facing app)

1. In Railway's frontend service → **Settings → Networking → Generate Domain** (gives you `*.up.railway.app`) or **Custom Domain → Add**.
2. For a custom domain like `app.tevet7.dev`:
   - Add a `CNAME` record in your DNS provider pointing at the Railway-generated domain.
   - Railway issues the TLS certificate automatically via Let's Encrypt.
3. Wait for the certificate to provision (usually under 60 seconds).
4. Update `CORS_ORIGINS` on the backend to include the new domain.

### 7.2 Backend (no public access needed)

The backend should NOT be exposed on a custom domain — only the frontend talks to it, via the `BACKEND_URL` env var. If you want to lock it down further:

- In Railway's backend service → **Settings → Networking → Private Networking**. The backend becomes reachable only from within the Railway project (`tevet7-backend.railway.internal`).
- Set `BACKEND_URL` to `http://tevet7-backend.railway.internal:<port>` (see section 4.2).

### 7.3 API documentation

The FastAPI auto-docs (`/docs` and `/redoc`) are exposed by default. For production, restrict them by setting `OPENAPI_URL=None` in `app/main.py` or by gating them behind an admin JWT check.

---

## 8. Post-deploy verification checklist

- [ ] The backend's latest deployment is healthy in Railway (its health check hits `/ready`). The backend has no public domain, so it cannot be curled from outside.
- [ ] `curl https://<frontend>/` returns the auth screen HTML.
- [ ] Login as `marie@tevet7.dev / tevet7demo` succeeds (JWT issued).
- [ ] A "Quels sont mes 5 produits les plus vendus ce mois-ci ?" question returns 5 products with `producer_id = 42` in the SQL (visible in the inspector).
- [ ] Login as `pierre@tevet7.dev` returns producer 99's data — NOT producer 42's.
- [ ] Login as `admin@tevet7.dev` shows the admin console with tenant stats.
- [ ] Langfuse shows a trace for each chat request.
- [ ] The security tests pass: `cd agentic-service && pytest tests/test_sql_security.py tests/test_rls_hardening.py -v`.
- [ ] The 39-case eval passes against a local backend (see `agentic-service/eval/README.md`). It needs `ALLOW_LEGACY_BODY_IDENTITY=true`, which the deployed backend refuses, so it is not run against Railway.

---

## 9. Rollback

Railway keeps every deploy as an immutable image. To roll back:

1. Open the failing service in Railway.
2. Go to **Deployments**.
3. Click **Promote to latest** on the previous good deploy.

The rollback is instant (container swap). The demo database is re-seeded at every boot, so there is no data to restore.

---

## 10. Cost optimization

- **Backend**: the FastAPI service is I/O-bound (LLM + DB calls). Run a single replica: the rate limiter, caches and SQLite file are per-container (see section 5).
- **Frontend**: Next.js is mostly static. A 256MB container is plenty.
- **LLM**: `gpt-4o-mini` is ~$0.15/M input tokens. The 200K/day quota caps a tenant at ~$30/day worst case. Tune `TOKEN_QUOTA_PER_TENANT_PER_DAY` per-tier.
- **Langfuse**: the cloud free tier covers 10K observations/month — enough for staging + low-traffic prod. Above that, self-host.

---

## 11. Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| `/health` returns 502 | Container crashed on startup | Check logs: usually a missing env var or DB connection refused. |
| Login returns 401 | `JWT_SECRET` mismatch between frontend and backend | Both services MUST share the same `JWT_SECRET`. |
| Chat returns `Tracer active: LocalTracer` despite Langfuse keys set | One of the Langfuse env vars is missing or still has the `pk-lf-replace-me` placeholder | Verify all three (`LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY`, `LANGFUSE_HOST`) are set. |
| CORS error in browser console | `CORS_ORIGINS` on backend doesn't include the frontend domain | Set `CORS_ORIGINS=https://app.tevet7.dev` (no trailing slash). |
| SQL tool returns `SqlSecurityError` on every query | The schema.yaml's `tenant_scope_column` doesn't match the database column name | Check `app/schema.yaml` vs. the actual DB schema. |
| ML forecast tool returns "model not trained" | `stock_shortage_model.pkl` is missing AND the training script failed | Check the startup log for `ensure_model_trained() failed`. Re-run `python3 -m ml.train_stock_model`. |

For anything else, consult the [worklog](../worklog.md) — every phase has a "Stage Summary" section that explains the design trade-offs.
