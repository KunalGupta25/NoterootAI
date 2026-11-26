// Helper to ensure URLs don't end with a trailing slash, preventing //chat errors.
function cleanUrl(url: string): string {
  const trimmed = url.trim();
  return trimmed.endsWith('/') ? trimmed.slice(0, -1) : trimmed;
}

// Production backend (Dokploy). Override with VITE_BACKEND_URL in Vercel when it moves.
const PRODUCTION_BACKEND_URL = 'https://noteroot-api.mexus.tech';
const DEV_BACKEND_URL = 'http://localhost:8000';

const configuredUrl = (import.meta.env.VITE_BACKEND_URL as string | undefined)?.trim();

export const BACKEND_URL: string = cleanUrl(
  configuredUrl || (import.meta.env.DEV ? DEV_BACKEND_URL : PRODUCTION_BACKEND_URL)
);

// One FastAPI service now handles auth, notes, graph, plugins and AI.
// These aliases keep older imports working.
export const AI_URL: string = BACKEND_URL;
export const SYNC_URL: string = BACKEND_URL;
