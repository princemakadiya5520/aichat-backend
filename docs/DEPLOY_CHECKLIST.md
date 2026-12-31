# aichat — Production Go-Live Checklist

## 1. Rotate Secrets First (Before Any Public Launch)
Keys shared during local setup should be regenerated:
- **Google AI Studio**: create a new `GEMINI_API_KEY`
- **Groq Console**: create a new `GROQ_API_KEY`
- **Telegram `@BotFather`**: run `/revoke` for a fresh `TELEGRAM_BOT_TOKEN`
- Generate strong random strings for `API_KEY_PEPPER`, `ADMIN_API_KEY`, and `PAYMENT_WEBHOOK_SECRET` (Render can auto-generate these via `render.yaml`).

---

## 2. Cloud PostgreSQL + `pgvector` (Free Tier)
1. Create a free project on **[neon.tech](https://neon.tech)** or **[supabase.com](https://supabase.com)**.
2. Run in its SQL editor:
   ```sql
   CREATE EXTENSION IF NOT EXISTS vector;
   ```
3. Run Alembic migrations from your PC pointing at the cloud DB URL:
   ```cmd
   set "DATABASE_SYNC_URL=postgresql+psycopg2://USER:PASS@HOST/DB?sslmode=require"
   .venv\Scripts\alembic upgrade head
   ```

---

## 3. Push Safely to Private GitHub Repos
Both folders already include `.gitignore` blocking `.env`, `.env.local`, `.venv/`, `node_modules/`, and `dist/`.

**Backend (`aichat-backend`):**
```cmd
cd /d "C:\Users\prince\.gemini\antigravity\scratch\chatbot-saas-backend"
git init
git add .
git status
# Double-check .env is NOT listed!
git commit -m "Initial aichat backend"
git branch -M main
git remote add origin https://github.com/YOUR_USERNAME/aichat-backend.git
git push -u origin main
```

**Frontend (`aichat-frontend`):**
```cmd
cd /d "C:\Users\prince\.gemini\antigravity\scratch\chatbot-saas-frontend"
git init
git add .
git status
# Double-check .env.local is NOT listed!
git commit -m "Initial aichat frontend"
git branch -M main
git remote add origin https://github.com/YOUR_USERNAME/aichat-frontend.git
git push -u origin main
```

---

## 4. Deploy Backend on Render (`render.yaml`) or Railway
1. Connect your private `aichat-backend` GitHub repo on **[render.com](https://render.com)** → **New → Blueprint** (auto-reads `render.yaml`).
2. Fill in the secret env vars (`DATABASE_URL`, `DATABASE_SYNC_URL`, `GEMINI_API_KEY`, `GROQ_API_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`).
3. Verify `https://<your-api-url>/health` returns `"status": "healthy"`.

---

## 5. Deploy Frontend on Vercel or Netlify
1. Import your private `aichat-frontend` GitHub repo on **[vercel.com](https://vercel.com)** (or Netlify).
   - `vercel.json` and `public/_redirects` are already included so `/pricing`, `/privacy`, `/terms`, `/refund`, and `/app` load directly.
2. Add **only** the public API URL env var:
   ```env
   VITE_API_BASE_URL=https://api.your-domain.com
   ```
   *(Never add `VITE_ADMIN_API_KEY` or `VITE_TENANT_API_KEY` to production frontend builds!)*
3. Verify `public/widget-demo.html` before public release so it does not contain a local demo key.

---

## 6. Lemon Squeezy Verification & Webhook
1. Submit your live `aichat` domain (`https://your-domain.com`) with working:
   - `/` (Landing page)
   - `/pricing` (`$49/mo`, `$129/3 mo`, `$449/yr`)
   - `/privacy`, `/terms`, `/refund`
   - Real support email forwarding (`support@your-domain.com` via Cloudflare Email Routing)
2. Add webhook in Lemon Squeezy pointing to:
   - `https://api.your-domain.com/webhooks/payment`
   - Signing secret = your `PAYMENT_WEBHOOK_SECRET`
