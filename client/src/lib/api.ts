import { BACKEND_URL } from './constants';
import { useAuthStore } from '../stores/authStore';

export const AUTH_EXPIRED_EVENT = 'noteroot:auth-expired';

/** Thrown when the browser could not reach the backend at all (offline, DNS, CORS/TLS misconfiguration). */
export class ServerUnreachableError extends Error {
  constructor() {
    super(
      `Can't reach the NoteRoot server (${BACKEND_URL}). Check your connection; if it keeps happening the server may be restarting.`
    );
    this.name = 'ServerUnreachableError';
  }
}

/**
 * fetch() against the NoteRoot backend that always sends the session token.
 * - Network failures become a readable ServerUnreachableError instead of "NetworkError when attempting to fetch resource".
 * - A 401 from our own server means the session is no longer valid, so the app is told to sign the user out.
 *   (The backend never uses 401 for a provider rejecting the user's AI key, so this cannot misfire.)
 */
export async function apiFetch(path: string, init: RequestInit = {}): Promise<Response> {
  const headers = new Headers(init.headers);
  const auth = useAuthStore.getState().authHeaders();
  if (auth.Authorization && !headers.has('Authorization')) {
    headers.set('Authorization', auth.Authorization);
  }

  let response: Response;
  try {
    response = await fetch(`${BACKEND_URL}${path}`, { ...init, headers });
  } catch (error) {
    if (error instanceof DOMException && error.name === 'AbortError') throw error;
    throw new ServerUnreachableError();
  }

  if (response.status === 401 && auth.Authorization) {
    window.dispatchEvent(new Event(AUTH_EXPIRED_EVENT));
  }
  return response;
}

/** Same as apiFetch; named for call sites that talk to the AI endpoints. */
export const aiFetch = apiFetch;

/** Pull a human-readable message out of an error response ({ error } or FastAPI's { detail }). */
export async function readApiError(response: Response): Promise<string> {
  const text = await response.text().catch(() => '');
  try {
    const body = JSON.parse(text);
    if (typeof body.error === 'string') return body.error;
    if (typeof body.detail === 'string') return body.detail;
  } catch {
    // not JSON
  }
  return text || `Request failed (${response.status})`;
}
