# Solo Founder Ops Runbook — SupportBot SaaS

> Built for a solo college-student founder: triage in under 5 minutes without waking up panicked or accidentally breaking customer data.

---

## 1. Automated Watchdog Rules & Hard Guardrails

The Watchdog worker (`python -m watchdog.worker`) runs every **5 minutes** and checks:
1. `GET /health` (API status, `pgvector`, LLM provider circuit breakers)
2. Direct PostgreSQL connectivity (`SELECT 1`)
3. Per-tenant error/security spike (`>= 5` events in 5 min)
4. Stuck ingestion jobs (`queued` or `running` > 20 min)

**Retry policy:** Tries safe auto-remediation quietly up to **2 times**. After **2 failed retries**, it sends **one concise Telegram alert** with `tenant_id`, `error_code`, and `trace_id`.

### What the Watchdog MAY Do Automatically (`ALLOWED_AUTO_ACTIONS`)
- Log incidents to structured JSON stdout
- Quarantine a noisy/failing tenant (`status = 'suspended'`, reversible)
- Mark stuck ingestion jobs as `failed` so the queue never wedges
- Call an optional non-destructive restart hook (`WATCHDOG_RESTART_HOOK_URL`)
- Send Telegram alerts

### What Automation Is STRICTLY FORBIDDEN From Doing (Requires Human Approval)
Enforced in code by `watchdog/guardrails.py`:
- **No destructive DB deletes:** `DELETE FROM`, `DROP TABLE`, `TRUNCATE`, purging tenant chats/leads/documents
- **No refunds or billing edits:** issuing refunds, cancelling subscriptions, manual quota overrides
- **No key/secret rotations:** rotating API keys, revoking all keys, rotating `PAYMENT_WEBHOOK_SECRET` or `ADMIN_API_KEY`

---

## 2. 5-Step Incident Debug Checklist

When a Telegram alert arrives, grab its `tenant_id`, `error_code`, and `trace_id` and walk down these 5 steps in order:

### Step 1 — Confirm Scope (30 seconds)
- Open `GET /health` (or check Owner Admin view).
- Is **everyone** affected (`DB_UNREACHABLE`, `HEALTH_HTTP_503`, all LLMs `open`), or just **one tenant** (`TENANT_ERROR_SPIKE`, `INGESTION_JOB_STUCK`)?
- Check whether **Lead Capture** is still saving emails (it does NOT need an LLM!).

### Step 2 — Grep Logs by `trace_id` (60 seconds)
```bash
docker compose logs api --since 15m | grep "<trace_id>"
docker compose logs watchdog --since 30m
```
Look for the root cause:
- `llm_provider_timeout` / `HTTP 429` → upstream AI outage or rate limit
- `security.prompt_injection_blocked` → abusive visitor hitting one widget
- `DB_UNREACHABLE` → Postgres crashed, disk full, or connection pool exhausted
- `INGESTION_JOB_STUCK` → huge/broken PDF or hanging website crawl

### Step 3 — Verify Lead Capture & Fallback Safety (30 seconds)
- Ensure failing tenants are returning **Safe Mode** or **Lead Capture fallback** (never silent 500s).
- If a single tenant is spamming or causing crashes, leave them **quarantined** until you inspect their traffic.
- **Do NOT** run `DELETE` queries, refunds, or key rotations under stress.

### Step 4 — Apply the Smallest Reversible Fix (2 minutes)
- **Single API hang:** `docker compose restart api`
- **One LLM provider down (e.g. Gemini 503):** Do nothing if Groq/OpenAI backup is `closed` — fallback is already serving traffic. Check provider status page.
- **Database connection glitch:** `docker compose restart db` (wait for healthy), then `docker compose restart api`.
- **Stuck ingestion job:** Watchdog already marks it `failed`. Ask client to retry 1-click re-crawl or check PDF size.
- **False-positive tenant quarantine:** Release them in **Owner Admin → Release** or run:
  ```sql
  -- Human-verified manual release (single row update, never deletes data)
  UPDATE tenants SET status = 'active', updated_at = NOW() WHERE id = '<tenant_id>';
  ```

### Step 5 — Communicate, Verify & Post-Mortem Note (1 minute)
- If customer-facing impact lasted **> 5 minutes**, send one of the templates below.
- Confirm `GET /health` returns `"status": "healthy"` and no new alerts fire on the next 5-minute watchdog run.
- Jot 2 lines in your notes: *What broke → What fixed it → One small test/guardrail to add this weekend.*

---

## 3. Client Status Message Templates

### Template A — Degraded Mode (Backup AI Active, Lead Capture Active)
> **Subject:** Brief update on your SupportBot widget
>
> Hi {{Client Name}},
>
> We're seeing elevated latency from our primary AI provider, so your chat widget is automatically running on our backup AI provider to keep answers flowing. Responses may take a few extra seconds, and **your lead capture form is fully active** so no visitor inquiries are lost.
>
> No action is needed on your side. We'll send a quick note once primary speed is fully restored.
>
> — {{Your Name}}, SupportBot

### Template B — Safe Mode (All AI Providers Temporarily Down, Lead Capture Active)
> **Subject:** Temporary pause on AI replies — Lead Capture is still active
>
> Hi {{Client Name}},
>
> Our AI providers are experiencing a temporary upstream outage. To prevent inaccurate or broken replies, your widget has automatically switched to **Safe Mode**.
>
> **Visitors can still submit their email and question through the built-in Lead Capture form**, and every inquiry is saved safely in your dashboard (plus CSV export). We're actively monitoring and will restore full AI replies as soon as the outage clears.
>
> Thanks for your patience,
> — {{Your Name}}, SupportBot

### Template C — 100% Quota Paused (Lead Capture Still Active)
> **Subject:** Monthly AI quota reached — Lead Capture active
>
> Hi {{Client Name}},
>
> Your workspace has reached 100% of this month's AI token quota. To protect you from unexpected charges, AI generation is paused and your widget is displaying the **Lead Capture form** so visitors can still reach your team directly.
>
> You can top up or upgrade anytime in your dashboard to re-enable instant AI replies immediately.
>
> — {{Your Name}}, SupportBot

### Template D — All Clear / Resolved
> **Subject:** Resolved: SupportBot is back to normal
>
> Hi {{Client Name}},
>
> Everything is back to normal and your chat widget is responding at full speed. Any leads submitted during the window are saved in your **Leads** tab ready for follow-up.
>
> Thanks for bearing with us — reply anytime if you have questions!
>
> — {{Your Name}}, SupportBot

---

## 4. Quick Watchdog Commands
```bash
# Run a single check cycle right now
python -m watchdog.worker --once

# Run continuously (every 5 minutes)
python -m watchdog.worker

# Check Docker status & recent logs
docker compose ps
docker compose logs --tail=100 api watchdog
```

> **Production Note:** If PostgreSQL enforces RLS on a non-superuser role, run the watchdog DB user with a read-only/BYPASSRLS monitoring policy (or limit DB checks to `SELECT 1` + `/health`) so cross-tenant spike queries see all tenants without disabling RLS for the API role.
