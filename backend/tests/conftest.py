import os

# Must run before `config` / `main` are imported: tests run with development semantics
# (local dev secrets, relaxed SSRF guard) and without rate limiting unless a test opts in.
os.environ["ENVIRONMENT"] = "development"
os.environ["RATE_LIMIT_ENABLED"] = "false"
os.environ.pop("JWT_SECRET", None)
os.environ.pop("ENCRYPTION_KEY", None)
os.environ["CLIENT_ORIGINS"] = "http://localhost:5173,https://noteroot-ai.vercel.app"
os.environ["CORS_ORIGIN_REGEX"] = ""
os.environ["PLUGIN_ADMIN_EMAILS"] = "admin@example.com"
os.environ["DEMO_ACCOUNT_EMAILS"] = "demo@noteroot.ai"
