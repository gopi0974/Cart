import { CartSession, CartItem, Product, ReceiptData, CartFleetItem, CartRegistrationResult, AdminAlert, ReviewCase } from '../types';
import { wsRegistry } from './wsRegistry';

let activeShopperSessionId: string | null = null;
let activeShopperSessionToken: string | null = null;

function setShopperSessionAuthState(sessionId: string | null, sessionToken: string | null | undefined) {
  activeShopperSessionId = sessionId;
  activeShopperSessionToken = sessionToken || null;
  if (typeof window !== 'undefined') {
    try {
      if (sessionId) {
        localStorage.setItem('smartcart_session_id', sessionId);
      }
      if (sessionToken) {
        localStorage.setItem('smartcart_session_token', sessionToken);
      }
    } catch {}
  }
}

function clearShopperSessionAuthState() {
  activeShopperSessionId = null;
  activeShopperSessionToken = null;
}

export function getApiBaseUrl(): string {
  // Read ONLY from build-time Vite environment variable
  const envApi = (import.meta as any).env?.VITE_API_URL || (import.meta as any).env?.NEXT_PUBLIC_API_URL;
  if (envApi && typeof envApi === 'string' && envApi.trim()) {
    const raw = envApi.trim().replace(/\/+$/, '');
    return raw.endsWith('/api/v1') ? raw : `${raw}/api/v1`;
  }

  // Local development fallback only
  const host = typeof window !== 'undefined' ? window.location.hostname : 'localhost';
  if (host === 'localhost' || host === '127.0.0.1') {
    return 'http://localhost:8000/api/v1';
  }

  // In deployed environment, NEVER fall back to same-origin silently.
  throw new Error(
    'CONFIGURATION ERROR: VITE_API_URL environment variable was not provided at build time. ' +
    'Please set VITE_API_URL in your hosting platform (Vercel) to your Render backend URL.'
  );
}

export function getWsBaseUrl(): string {
  const envApi = (import.meta as any).env?.VITE_API_URL || (import.meta as any).env?.NEXT_PUBLIC_API_URL;
  if (envApi && typeof envApi === 'string' && envApi.trim()) {
    const wsProto = envApi.trim().startsWith('https') ? 'wss' : 'ws';
    const cleanHost = envApi.trim().replace(/^https?:\/\//, '').replace(/\/+$/, '').replace(/\/api\/v1$/, '');
    return `${wsProto}://${cleanHost}`;
  }

  const host = typeof window !== 'undefined' ? window.location.hostname : 'localhost';
  if (host === 'localhost' || host === '127.0.0.1') {
    return 'ws://localhost:8000';
  }

  throw new Error(
    'CONFIGURATION ERROR: WebSocket backend URL cannot be determined because VITE_API_URL is missing.'
  );
}

export interface FriendlyApiError extends Error {
  isWakingUp?: boolean;
  isNetworkOffline?: boolean;
  statusCode?: number;
}

interface CacheEntry<T = any> {
  data: T;
  timestamp: number;
}

const swrCache = new Map<string, CacheEntry>();
const inFlightGets = new Map<string, Promise<any>>();

type AdminEventMessage = { event: string; data?: any };
type AdminEventListener = (msg: AdminEventMessage) => void;

const adminListeners = new Set<AdminEventListener>();
let adminWs: WebSocket | null = null;
let adminWsUnregister: (() => void) | null = null;
let adminWsPingTimer: ReturnType<typeof setInterval> | null = null;
let adminWsReconnectTimer: ReturnType<typeof setTimeout> | null = null;
let adminWsReconnectAttempts = 0;

function stopAdminWs() {
  if (adminWsPingTimer) {
    clearInterval(adminWsPingTimer);
    adminWsPingTimer = null;
  }
  if (adminWsReconnectTimer) {
    clearTimeout(adminWsReconnectTimer);
    adminWsReconnectTimer = null;
  }
  if (adminWsUnregister) {
    adminWsUnregister();
    adminWsUnregister = null;
  }
  if (adminWs) {
    try {
      adminWs.onclose = null;
      adminWs.close(1000, 'Closed');
    } catch {}
    adminWs = null;
  }
  adminWsReconnectAttempts = 0;
}

function patchCachedCartStatus(data: any) {
  if (!data) return;
  const cached = swrCache.get('/admin/carts');
  if (cached && Array.isArray(cached.data)) {
    const updated = cached.data.map((c: CartFleetItem) =>
      c.id === data.cart_id || c.cart_number === data.cart_number
        ? {
            ...c,
            camera_status: data.camera_status || c.camera_status,
            status: data.status || c.status,
            last_seen: data.last_seen || c.last_seen,
            frames_per_minute: data.frames_per_minute !== undefined ? data.frames_per_minute : c.frames_per_minute,
            last_heartbeat: data.last_heartbeat || c.last_heartbeat,
          }
        : c
    );
    swrCache.set('/admin/carts', { data: updated, timestamp: Date.now() });
  }
  invalidateCache(['/admin/overview', '/admin/rules/checklist']);
}

function ensureAdminWs() {
  if (typeof window === 'undefined' || adminListeners.size === 0) return;
  if (adminWs && (adminWs.readyState === WebSocket.OPEN || adminWs.readyState === WebSocket.CONNECTING)) {
    return;
  }
  const token = localStorage.getItem('smartcart_admin_token');
  if (!token) return;

  try {
    const ws = new WebSocket(`${getWsBaseUrl()}/ws/admin?token=${encodeURIComponent(token)}`);
    adminWs = ws;
    adminWsUnregister = wsRegistry.register(ws);

    ws.onopen = () => {
      adminWsReconnectAttempts = 0;
      if (adminWsPingTimer) clearInterval(adminWsPingTimer);
      adminWsPingTimer = setInterval(() => {
        if (ws.readyState === WebSocket.OPEN) {
          ws.send('ping');
        }
      }, 15000);
    };

    ws.onmessage = (event) => {
      if (event.data === 'pong') return;
      try {
        const msg = JSON.parse(event.data);
        if (msg && msg.event) {
          if ((msg.event === 'CART_STATUS_CHANGE' || msg.event === 'CART_CAMERA_STATUS') && msg.data) {
            patchCachedCartStatus(msg.data);
          } else if (msg.event === 'NEW_ALERT' || msg.event === 'ALERT_RESOLVED') {
            invalidateCache(['/admin/alerts', '/admin/overview', '/admin/reports']);
          }
          adminListeners.forEach((cb) => {
            try {
              cb(msg);
            } catch {}
          });
        }
      } catch {}
    };

    ws.onclose = () => {
      if (adminWsPingTimer) {
        clearInterval(adminWsPingTimer);
        adminWsPingTimer = null;
      }
      if (adminWsUnregister) {
        adminWsUnregister();
        adminWsUnregister = null;
      }
      if (adminWs === ws) {
        adminWs = null;
      }
      if (adminListeners.size > 0 && localStorage.getItem('smartcart_admin_token')) {
        const delay = Math.min(1000 * Math.pow(1.5, adminWsReconnectAttempts), 5000);
        adminWsReconnectAttempts++;
        adminWsReconnectTimer = setTimeout(ensureAdminWs, delay);
      }
    };
  } catch (e) {
    console.warn('[SmartCart API] Failed to connect /ws/admin:', e);
  }
}

function invalidateCache(prefixes: string[]): void {
  for (const key of Array.from(swrCache.keys())) {
    if (prefixes.some((prefix) => key.startsWith(prefix))) {
      swrCache.delete(key);
    }
  }
}

async function cachedGet<T>(
  endpoint: string,
  options: { ttlMs?: number; force?: boolean; cacheKey?: string } = {}
): Promise<T> {
  const key = options.cacheKey || endpoint;
  const ttlMs = options.ttlMs ?? 10000;
  const force = Boolean(options.force);

  if (!force) {
    const cached = swrCache.get(key);
    if (cached && Date.now() - cached.timestamp < ttlMs) {
      return cached.data as T;
    }
    const pending = inFlightGets.get(key);
    if (pending) {
      return pending as Promise<T>;
    }
  }

  const fetchPromise = request<T>(endpoint)
    .then((data) => {
      swrCache.set(key, { data, timestamp: Date.now() });
      return data;
    })
    .finally(() => {
      if (inFlightGets.get(key) === fetchPromise) {
        inFlightGets.delete(key);
      }
    });

  inFlightGets.set(key, fetchPromise);
  return fetchPromise;
}

async function request<T>(endpoint: string, options: RequestInit = {}, retries = 7): Promise<T> {
  const isFullUrl = endpoint.startsWith('http://') || endpoint.startsWith('https://');
  const baseUrl = getApiBaseUrl();
  const url = isFullUrl
    ? endpoint
    : endpoint.startsWith('/health')
    ? `${baseUrl.replace(/\/api\/v1$/, '')}/health`
    : `${baseUrl}${endpoint}`;

  const isShopperEndpoint = endpoint.startsWith('/shopper/');
  const adminToken = typeof window !== 'undefined' ? localStorage.getItem('smartcart_admin_token') : null;
  let sessionToken = typeof window !== 'undefined' ? localStorage.getItem('smartcart_session_token') : null;
  if (!sessionToken && isShopperEndpoint && activeShopperSessionToken) {
    const idMatch = endpoint.match(/^\/shopper\/([^/?]+)/);
    if (!idMatch || !activeShopperSessionId || idMatch[1] === activeShopperSessionId) {
      sessionToken = activeShopperSessionToken;
      if (typeof window !== 'undefined') {
        try {
          localStorage.setItem('smartcart_session_token', activeShopperSessionToken);
          if (activeShopperSessionId) {
            localStorage.setItem('smartcart_session_id', activeShopperSessionId);
          }
        } catch {}
      }
    }
  }
  const isFormData = typeof FormData !== 'undefined' && options.body instanceof FormData;
  const headers: Record<string, string> = {
    ...(isFormData ? {} : { 'Content-Type': 'application/json' }),
    ...(!isShopperEndpoint && adminToken ? { 'Authorization': `Bearer ${adminToken}` } : {}),
    ...(isShopperEndpoint && !sessionToken && adminToken ? { 'Authorization': `Bearer ${adminToken}` } : {}),
    ...(sessionToken ? { 'X-Session-Token': sessionToken } : {}),
    ...(options.headers as Record<string, string> || {}),
  };

  let lastError: any = null;

  for (let attempt = 1; attempt <= retries; attempt++) {
    const controller = new AbortController();
    const timeoutId = setTimeout(() => controller.abort(), 60000); // 60s timeout

    try {
      const response = await fetch(url, {
        ...options,
        headers,
        signal: controller.signal,
      });
      clearTimeout(timeoutId);

      if (!response.ok) {
        let errorDetail = '';
        try {
          const errorBody = await response.json();
          if (typeof errorBody.detail === 'string') {
            errorDetail = errorBody.detail;
          } else if (errorBody.detail && typeof errorBody.detail === 'object') {
            errorDetail = errorBody.detail.message || errorBody.detail.reason_code || JSON.stringify(errorBody.detail);
          } else if (Array.isArray(errorBody.detail)) {
            errorDetail = errorBody.detail.map((d: any) => d.msg || d.detail || JSON.stringify(d)).join(', ');
          } else if (errorBody.message) {
            errorDetail = errorBody.message;
          }
        } catch {}

        // Developer logging: log status and endpoint path to console only (no backend URL shown to user)
        console.error(`[SmartCart API] HTTP ${response.status} on endpoint: ${endpoint}`, {
          status: response.status,
          endpoint,
          detail: errorDetail || '(none)',
        });

        // 1. HTTP 401: Separate shopper cart session auth from admin JWT session expiration
        if (response.status === 401) {
          if (isShopperEndpoint) {
            const cleanDetail = (errorDetail || 'Cart session expired or unauthorized. Please re-pair with your cart.').replace(/https?:\/\/[^\s'"]+/g, 'server');
            if (typeof window !== 'undefined' && !endpoint.startsWith('/shopper/pair') && !endpoint.startsWith('/shopper/connect')) {
              window.dispatchEvent(new CustomEvent('smartcart:shopper-session-invalid', { detail: cleanDetail }));
            }
            const err: FriendlyApiError = new Error(cleanDetail);
            err.statusCode = 401;
            err.isWakingUp = false;
            throw err;
          }
          if (typeof window !== 'undefined') {
            window.dispatchEvent(new CustomEvent('smartcart:session-expired'));
          }
          const err: FriendlyApiError = new Error('Session expired');
          err.statusCode = 401;
          err.isWakingUp = false;
          throw err;
        }

        if (
          isShopperEndpoint &&
          typeof window !== 'undefined' &&
          !endpoint.startsWith('/shopper/pair') &&
          !endpoint.startsWith('/shopper/connect') &&
          !endpoint.endsWith('/receipt') &&
          (response.status === 403 || (response.status === 404 && /session not found/i.test(errorDetail)))
        ) {
          const cleanDetail = (errorDetail || 'Your cart session is no longer active. Please pair with the cart again.').replace(/https?:\/\/[^\s'"]+/g, 'server');
          window.dispatchEvent(new CustomEvent('smartcart:shopper-session-invalid', { detail: cleanDetail }));
        }

        // 2. HTTP 500: Internal server error (never say server is waking up)
        if (response.status === 500) {
          const err: FriendlyApiError = new Error('Something went wrong on our side. Please try again.');
          err.statusCode = 500;
          err.isWakingUp = false;
          throw err;
        }

        // 3. Genuine wake-up situations on Render free tier (502, 503, 504)
        if ([502, 503, 504].includes(response.status)) {
          if (attempt < retries) {
            const delayMs = Math.min(attempt * 1500, 5000);
            console.warn(`[SmartCart API] Server waking up (${response.status}) on ${endpoint}, retrying ${attempt}/${retries} in ${delayMs}ms...`);
            await new Promise((r) => setTimeout(r, delayMs));
            continue;
          }
          const wakeErr: FriendlyApiError = new Error('Starting the cart server, this can take up to a minute... Please tap Retry.');
          wakeErr.statusCode = response.status;
          wakeErr.isWakingUp = true;
          throw wakeErr;
        }

        // 4. User-facing client/auth error: sanitize any backend URLs
        const cleanMsg = (errorDetail || `Request failed (HTTP ${response.status})`).replace(/https?:\/\/[^\s'"]+/g, 'server');
        const err: FriendlyApiError = new Error(cleanMsg);
        err.statusCode = response.status;
        err.isWakingUp = false;
        throw err;
      }

      const responseTimeHeader = response.headers.get('X-Response-Time-Ms');
      const dbQueriesHeader = response.headers.get('X-DB-Queries');

      const data = await response.json();
      if (data && typeof data === 'object') {
        if (responseTimeHeader !== null && (data as any)._response_time_ms === undefined) {
          (data as any)._response_time_ms = parseFloat(responseTimeHeader);
        }
        if (dbQueriesHeader !== null && (data as any)._db_queries === undefined) {
          (data as any)._db_queries = parseInt(dbQueriesHeader, 10);
        }
      }
      return data;
    } catch (err: any) {
      clearTimeout(timeoutId);
      lastError = err;

      // Re-throw if already handled with explicit statusCode
      if (err.statusCode) {
        throw err;
      }

      // Abort / timeout error (genuine wake-up situation)
      if (err.name === 'AbortError') {
        console.error(`[SmartCart API] Request timeout on endpoint: ${endpoint}`);
        const timeoutErr: FriendlyApiError = new Error('Starting the cart server, this can take up to a minute... Please tap Retry.');
        timeoutErr.isWakingUp = true;
        throw timeoutErr;
      }

      // Transient network failure while waking up (skip retries if browser is clearly offline)
      const isFetchFailure = err.name === 'TypeError' || err.message === 'Failed to fetch';
      const isOnline = typeof navigator === 'undefined' || navigator.onLine !== false;
      if (isFetchFailure && isOnline && attempt < retries) {
        const delayMs = Math.min(attempt * 1500, 5000);
        console.warn(`[SmartCart API] Network attempt ${attempt}/${retries} failed on ${endpoint}, retrying in ${delayMs}ms...`);
        await new Promise((r) => setTimeout(r, delayMs));
        continue;
      }

      if (isFetchFailure) {
        const isOffline = typeof navigator !== 'undefined' && !navigator.onLine;
        console.error(`[SmartCart API] Network failure on endpoint: ${endpoint}`, { offline: isOffline });
        const friendlyErr: FriendlyApiError = new Error(
          isOffline
            ? 'No internet connection. Please check your network and try again.'
            : 'Starting the cart server, this can take up to a minute... Please tap Retry.'
        );
        friendlyErr.isWakingUp = !isOffline;
        friendlyErr.isNetworkOffline = isOffline;
        throw friendlyErr;
      }

      console.error(`[SmartCart API] Request error on endpoint: ${endpoint}:`, err.message);
      throw err;
    }
  }

  throw lastError || new Error('Connection failed. Please retry.');
}

export interface ScanJobResponse {
  job_id: string;
  product_id: string;
  status: 'PENDING' | 'PROCESSING' | 'ENROLLED' | 'FAILED' | 'CANCELLED';
  stage: string;
  stage_message?: string;
  done: number;
  total: number;
  error?: string;
  created_at?: string;
  updated_at?: string;
}

export const api = {
  // Staff Auth & Access Control
  async login(email: string, password: string): Promise<{ access_token: string; role: string; full_name: string; email: string }> {
    return request('/auth/login', {
      method: 'POST',
      body: JSON.stringify({ email, password }),
    });
  },

  async getStaff(force: boolean = false): Promise<any[]> {
    return cachedGet('/auth/staff', { ttlMs: 30000, force });
  },

  async createStaff(data: any): Promise<any> {
    const res = await request('/auth/staff', {
      method: 'POST',
      body: JSON.stringify(data),
    });
    invalidateCache(['/auth/staff']);
    return res;
  },

  async getReports(force: boolean = false): Promise<any> {
    return cachedGet('/admin/reports', { ttlMs: 20000, force });
  },

  // Shopper Mobile Endpoints
  async getShopperConfig(): Promise<{ demo_mode: boolean; base_url?: string | null }> {
    return request('/shopper/config');
  },

  async pairCart(
    cartNumberOrToken: string | { cart_number?: string; qr_token?: string; signature?: string; customer_phone?: string },
    phone?: string,
    signature?: string,
    cartNumber?: string
  ): Promise<CartSession> {
    let body: any = {};
    if (typeof cartNumberOrToken === 'object') {
      body = cartNumberOrToken;
    } else {
      body = {
        cart_number: cartNumber || cartNumberOrToken,
        qr_token: cartNumberOrToken.startsWith('QR-') ? cartNumberOrToken : undefined,
        customer_phone: phone,
        signature: signature,
      };
    }
    const sess = await request<CartSession>('/shopper/pair', {
      method: 'POST',
      body: JSON.stringify(body),
    });
    if (sess?.id && sess?.session_token) {
      setShopperSessionAuthState(sess.id, sess.session_token);
    }
    return sess;
  },

  async connectViaQR(cartNumber: string, sig?: string, phone?: string): Promise<CartSession> {
    const params = new URLSearchParams({ cart: cartNumber });
    if (sig) params.append('sig', sig);
    if (phone) params.append('phone', phone);
    const sess = await request<CartSession>(`/shopper/connect?${params.toString()}`);
    if (sess?.id && sess?.session_token) {
      setShopperSessionAuthState(sess.id, sess.session_token);
    }
    return sess;
  },

  async getSession(sessionId: string): Promise<CartSession> {
    const sess = await request<CartSession>(`/shopper/${sessionId}`);
    if (sess?.id && sess?.session_token) {
      setShopperSessionAuthState(sess.id, sess.session_token);
    }
    return sess;
  },

  setShopperSessionAuth(sessionId: string | null, sessionToken: string | null | undefined): void {
    setShopperSessionAuthState(sessionId, sessionToken);
  },

  clearShopperSessionAuth(): void {
    clearShopperSessionAuthState();
  },

  async scanItem(sessionId: string, barcode: string): Promise<CartItem> {
    return request<CartItem>(`/shopper/${sessionId}/scan-item`, {
      method: 'POST',
      body: JSON.stringify({ barcode }),
    });
  },

  async initiateItemRemove(sessionId: string, itemId: string): Promise<CartItem> {
    return request<CartItem>(`/shopper/${sessionId}/items/${itemId}/initiate-remove`, {
      method: 'POST',
    });
  },

  async verifyItemRemoval(sessionId: string, itemId: string, imageDataUrl?: string): Promise<{
    removed: boolean;
    status: string;
    message: string;
    uncertain?: boolean;
    evidence_url?: string;
  }> {
    return request(`/shopper/${sessionId}/items/${itemId}/verify-removal`, {
      method: 'POST',
      body: JSON.stringify({ image_data_url: imageDataUrl }),
    });
  },

  async cancelItemRemove(sessionId: string, itemId: string): Promise<CartItem> {
    return request<CartItem>(`/shopper/${sessionId}/items/${itemId}/cancel-remove`, {
      method: 'POST',
    });
  },

  async rescanRemove(sessionId: string, barcode: string): Promise<{ status: string; message: string; product_name?: string }> {
    return request(`/shopper/${sessionId}/rescan-remove`, {
      method: 'POST',
      body: JSON.stringify({ barcode }),
    });
  },

  async checkout(sessionId: string, paymentMethod: string = 'UPI', upiId?: string) {
    return request<{ status: string; receipt_number: string; amount_paid: number }>(
      `/shopper/${sessionId}/checkout`,
      {
        method: 'POST',
        body: JSON.stringify({ payment_method: paymentMethod, upi_id: upiId }),
      }
    );
  },

  async getReceipt(sessionId: string): Promise<ReceiptData> {
    return request<ReceiptData>(`/shopper/${sessionId}/receipt`);
  },

  async exitSession(sessionId: string): Promise<{ status: string; message: string }> {
    return request<{ status: string; message: string }>(`/shopper/${sessionId}/end-session`, {
      method: 'POST',
    });
  },

  async checkHealth(): Promise<{
    status: string;
    model_loaded: boolean;
    database_ok: boolean;
    schema_ok: boolean;
  }> {
    return request('/health');
  },

  warmupBackend(): void {
    if (typeof window === 'undefined') return;
    try {
      const baseUrl = getApiBaseUrl();
      const healthUrl = `${baseUrl.replace(/\/api\/v1$/, '')}/health`;
      fetch(healthUrl, { method: 'GET' }).catch(() => {});
    } catch {}
  },

  peekCache<T = any>(key: string): T | null {
    const entry = swrCache.get(key);
    return entry ? (entry.data as T) : null;
  },

  invalidateCaches(prefixes: string[]): void {
    invalidateCache(prefixes);
  },

  clearAllCaches(): void {
    stopAdminWs();
    swrCache.clear();
    inFlightGets.clear();
    if (typeof sessionStorage !== 'undefined') {
      try {
        sessionStorage.clear();
      } catch {}
    }
  },

  subscribeAdminEvents(listener: AdminEventListener): () => void {
    adminListeners.add(listener);
    ensureAdminWs();
    return () => {
      adminListeners.delete(listener);
      if (adminListeners.size === 0) {
        stopAdminWs();
      }
    };
  },

  async getSystemHealth(fresh: boolean = false): Promise<{
    status: string;
    model_loaded: boolean;
    database_ok: boolean;
    schema_ok: boolean;
    current_revision?: string | null;
    head_revision?: string | null;
    migration_error?: string | null;
    model_name?: string;
    vector_dimension?: number;
    storage_ok?: boolean;
    storage_type?: string;
    total_products?: number;
    vectors_count?: number;
    products_enrolled?: number;
    embed_ms_last?: number | null;
    embed_ms_avg?: number | null;
    memory_rss_mb?: number;
    ram_budget_mb?: number;
    scan_worker_metrics?: {
      download_storage_ms_total?: number;
      download_storage_ms_avg?: number;
      background_removal_ms_total?: number;
      background_removal_ms_avg?: number;
      crop_resize_ms_total?: number;
      crop_resize_ms_avg?: number;
      embedding_ms_total?: number;
      embedding_ms_avg?: number;
      database_save_ms_total?: number;
      total_duration_ms?: number;
      frames_processed?: number;
      last_job_id?: string | null;
      last_job_status?: string | null;
      updated_at?: string | null;
    };
    demo_mode?: boolean;
    use_mock?: boolean;
    _response_time_ms?: number;
    _db_queries?: number;
  }> {
    const endpoint = `/admin/system-health${fresh ? '?fresh=true' : ''}`;
    return cachedGet(endpoint, {
      cacheKey: '/admin/system-health',
      ttlMs: 12000,
      force: fresh,
    });
  },

  // Products Master
  async getProducts(search?: string, category?: string, force: boolean = false): Promise<Product[]> {
    const params = new URLSearchParams();
    if (search) params.append('search', search);
    if (category) params.append('category', category);
    const qs = params.toString();
    const endpoint = `/products?${qs}`;
    // Cache unfiltered default catalog longer (30s) and reuse across Overview, Products, 360 Scan, Preview, Recognition Lab
    const isDefault = !search && (!category || category === 'All');
    return cachedGet<Product[]>(endpoint, {
      cacheKey: isDefault ? '/products' : endpoint,
      ttlMs: isDefault ? 30000 : 10000,
      force,
    });
  },

  async createProduct(data: Partial<Product>): Promise<Product> {
    const res = await request<Product>('/products', {
      method: 'POST',
      body: JSON.stringify(data),
    });
    invalidateCache(['/products', '/admin/system-health', '/admin/model-health']);
    return res;
  },

  async updateProduct(productId: string, data: Partial<Product>): Promise<Product> {
    const res = await request<Product>(`/products/${productId}`, {
      method: 'PUT',
      body: JSON.stringify(data),
    });
    invalidateCache(['/products', '/admin/system-health']);
    return res;
  },

  async deleteProduct(productId: string) {
    const res = await request<{ status: string; message: string; product_id: string; product_name: string }>(
      `/products/${productId}`,
      { method: 'DELETE' }
    );
    invalidateCache(['/products', '/admin/system-health', '/admin/model-health']);
    return res;
  },

  async restoreProduct(productId: string) {
    const res = await request<{ status: string; message: string }>(`/products/${productId}/restore`, {
      method: 'POST',
    });
    invalidateCache(['/products', '/admin/system-health', '/admin/model-health']);
    return res;
  },

  async bulkDeleteProducts(productIds: string[]) {
    const res = await request<{ status: string; message: string; deleted_count: number; deleted_names: string[] }>(
      '/products/bulk-delete',
      {
        method: 'POST',
        body: JSON.stringify({ product_ids: productIds }),
      }
    );
    invalidateCache(['/products', '/admin/system-health', '/admin/model-health']);
    return res;
  },

  async bulkUploadCSV(file: File): Promise<{ success_count: number; error_count: number; errors: string[] }> {
    const formData = new FormData();
    formData.append('file', file);
    const res = await request<{ success_count: number; error_count: number; errors: string[] }>('/products/bulk-upload', {
      method: 'POST',
      body: formData,
    });
    invalidateCache(['/products', '/admin/system-health', '/admin/model-health']);
    return res;
  },

  // Admin Fleet & Incident Management
  async getAdminOverview(force: boolean = false) {
    return cachedGet<{
      active_carts: number;
      total_carts: number;
      revenue_today: number;
      open_incidents: number;
      ai_accuracy: number;
      recent_alerts: any[];
    }>('/admin/overview', { ttlMs: 4000, force });
  },

  async getAdminCarts(force: boolean = false): Promise<CartFleetItem[]> {
    return cachedGet<CartFleetItem[]>('/admin/carts', { ttlMs: 1000, force });
  },

  async getCartCameraPreview(cartId: string): Promise<{
    cart_id: string;
    cart_number: string;
    camera_status: string;
    has_frame: boolean;
    frame_data?: string | null;
    captured_at?: string | null;
    is_reference?: boolean;
    frames_per_minute: number;
    last_seen?: string | null;
    warning?: string | null;
  }> {
    return request(`/admin/carts/${cartId}/camera-preview`);
  },

  async registerCart(cartNumber: string): Promise<CartRegistrationResult> {
    const res = await request<CartRegistrationResult>('/admin/carts', {
      method: 'POST',
      body: JSON.stringify({ cart_number: cartNumber }),
    });
    invalidateCache(['/admin/carts', '/admin/overview']);
    return res;
  },

  async regenerateCartQR(cartId: string): Promise<CartFleetItem> {
    const res = await request<CartFleetItem>(`/admin/carts/${cartId}/regenerate-qr`, {
      method: 'POST',
    });
    invalidateCache(['/admin/carts']);
    return res;
  },

  async regenerateDeviceToken(cartId: string): Promise<CartRegistrationResult> {
    const res = await request<CartRegistrationResult>(`/admin/carts/${cartId}/regenerate-token`, {
      method: 'POST',
    });
    invalidateCache(['/admin/carts']);
    return res;
  },

  async toggleCartStatus(cartId: string): Promise<CartFleetItem> {
    const res = await request<CartFleetItem>(`/admin/carts/${cartId}/toggle-status`, {
      method: 'POST',
    });
    invalidateCache(['/admin/carts', '/admin/overview']);
    return res;
  },

  async resetCartSession(cartId: string): Promise<{ status: string; message: string }> {
    const res = await request<{ status: string; message: string }>(`/admin/carts/${cartId}/reset-session`, {
      method: 'POST',
    });
    invalidateCache(['/admin/carts', '/admin/overview', '/admin/alerts', '/admin/rules/checklist']);
    return res;
  },

  async captureCartReference(cartId: string): Promise<{ status: string; message: string; reference_image_path: string }> {
    const res = await request<{ status: string; message: string; reference_image_path: string }>(`/admin/carts/${cartId}/capture-reference`, {
      method: 'POST',
      body: JSON.stringify({}),
    });
    invalidateCache(['/admin/carts', '/admin/rules/checklist']);
    return res;
  },

  async updateCart(cartId: string, updates: Partial<{ cart_number: string; status: string; is_enabled: boolean; battery_level: number; camera_status: string }>): Promise<CartFleetItem> {
    const res = await request<CartFleetItem>(`/admin/carts/${cartId}`, {
      method: 'PATCH',
      body: JSON.stringify(updates),
    });
    invalidateCache(['/admin/carts', '/admin/overview']);
    return res;
  },

  async getAdminAlerts(status?: string, force: boolean = false): Promise<AdminAlert[]> {
    const q = status ? `?status=${status}` : '';
    return cachedGet<AdminAlert[]>(`/admin/alerts${q}`, { ttlMs: 3000, force });
  },

  async resolveAlert(alertId: string, notes: string, action: string = 'RESOLVED'): Promise<AdminAlert> {
    const res = await request<AdminAlert>(`/admin/alerts/${alertId}`, {
      method: 'PATCH',
      body: JSON.stringify({ resolution_notes: notes, action }),
    });
    invalidateCache(['/admin/alerts', '/admin/overview', '/admin/carts', '/admin/rules/checklist', '/admin/reports']);
    return res;
  },

  async forceRemoveFromAlert(alertId: string, reason: string, cartItemId?: string, barcode?: string) {
    const res = await request<{
      status: string;
      message: string;
      product_name: string;
      new_subtotal: number;
      new_total: number;
    }>(`/admin/alerts/${alertId}/force-remove`, {
      method: 'POST',
      body: JSON.stringify({ reason, cart_item_id: cartItemId, barcode }),
    });
    invalidateCache(['/admin/alerts', '/admin/overview', '/admin/carts', '/admin/sessions/', '/admin/rules/checklist']);
    return res;
  },

  async forceRemoveSessionItem(sessionId: string, itemId: string, reason: string) {
    const res = await request<{
      status: string;
      message: string;
      product_name: string;
      new_subtotal: number;
      new_total: number;
    }>(`/admin/sessions/${sessionId}/items/${itemId}/force-remove`, {
      method: 'POST',
      body: JSON.stringify({ reason }),
    });
    invalidateCache(['/admin/carts', '/admin/overview', '/admin/alerts', `/admin/sessions/${sessionId}/items`]);
    return res;
  },

  async getAdminSessionItems(sessionId: string) {
    return request<{
      session_id: string;
      cart_id: string;
      status: string;
      item_count: number;
      subtotal_amount: number;
      total_amount: number;
      items: CartItem[];
    }>(`/admin/sessions/${sessionId}/items`);
  },


  async getReviewQueue(force: boolean = false): Promise<ReviewCase[]> {
    return cachedGet<ReviewCase[]>('/admin/review-queue', { ttlMs: 4000, force });
  },

  async submitReviewDecision(caseId: string, decision: 'APPROVE' | 'REJECT', notes?: string) {
    const res = await request(`/admin/review-queue/${caseId}/decision`, {
      method: 'POST',
      body: JSON.stringify({ decision, notes, save_for_training: true }),
    });
    invalidateCache(['/admin/review-queue', '/admin/alerts', '/admin/overview']);
    return res;
  },

  async getModels(force: boolean = false) {
    return cachedGet<any[]>('/admin/models', { ttlMs: 25000, force });
  },

  async getModelHealth(force: boolean = false): Promise<{
    status: string;
    model_name: string;
    model_version: string;
    vector_dimension: number;
    enrolled_products_count: number;
    total_vectors_count: number;
    last_enrollment_time: string | null;
    offline_cached: boolean;
    confidence_high: number;
    confidence_low: number;
    min_margin?: number;
    thresholds_calibrated?: boolean;
  }> {
    return cachedGet('/admin/model-health', { ttlMs: 15000, force });
  },

  async updateModelThresholds(confidenceHigh: number, confidenceLow: number, minMargin?: number) {
    const res = await request('/admin/model-thresholds', {
      method: 'POST',
      body: JSON.stringify({
        confidence_high: confidenceHigh,
        confidence_low: confidenceLow,
        ...(minMargin !== undefined ? { min_margin: minMargin } : {}),
      }),
    });
    invalidateCache(['/admin/model-health', '/vision/calibration/stats']);
    return res;
  },

  async activateModel(modelId: string) {
    const res = await request(`/admin/models/${modelId}/activate`, { method: 'POST' });
    invalidateCache(['/admin/models', '/admin/model-health', '/admin/overview']);
    return res;
  },

  // Vision Simulator & 360 Scan
  async simulateAction(payload: {
    cart_id: string;
    action_type: 'PLACE_CORRECT' | 'PLACE_WRONG' | 'PLACE_UNSCANNED' | 'REMOVE_ITEM';
    barcode?: string;
    detected_barcode?: string;
    confidence?: number;
    evidence_url?: string;
  }) {
    return request<{ status: string; event: string; item_name?: string; detected_as?: string }>(
      '/vision/simulate-action',
      {
        method: 'POST',
        body: JSON.stringify(payload),
      }
    );
  },

  async init360ScanUpload(productId: string, files: { angle_tag: string; filename: string; poor_crop?: boolean }[]) {
    return request<{
      job_id: string;
      product_id: string;
      direct_upload: boolean;
      upload_items: {
        angle_tag: string;
        filename: string;
        upload_url: string;
        frame_ref: string;
        poor_crop: boolean;
      }[];
    }>(`/vision/products/${productId}/360-scan/init-upload`, {
      method: 'POST',
      body: JSON.stringify({ files }),
    });
  },

  async complete360Scan(
    productId: string,
    payload:
      | { angle_tag: string; image_data_url: string; original_image_data_url?: string; poor_crop?: boolean }[]
      | {
          job_id?: string;
          frames?: { angle_tag: string; frame_ref: string; poor_crop?: boolean }[];
          captures?: { angle_tag: string; image_data_url: string; original_image_data_url?: string; poor_crop?: boolean }[];
        }
  ) {
    const body = Array.isArray(payload) ? { captures: payload } : payload;
    const res = await request<ScanJobResponse>(
      `/vision/products/${productId}/360-scan/complete`,
      {
        method: 'POST',
        body: JSON.stringify(body),
      }
    );
    invalidateCache(['/products', '/admin/system-health', '/admin/model-health', '/vision/active-jobs']);
    return res;
  },

  async getScanJob(jobId: string) {
    return request<ScanJobResponse>(`/vision/jobs/${jobId}`, {
      method: 'GET',
    });
  },

  async retryScanJob(jobId: string, payload?: { confirm_partial?: boolean }) {
    const res = await request<{
      status: string;
      job_id?: string;
      message: string;
      requires_confirmation?: boolean;
      surviving_count?: number;
      total_count?: number;
      missing_angles?: string[];
    }>(
      `/vision/jobs/${jobId}/retry`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload || {}),
      }
    );
    invalidateCache(['/vision/active-jobs']);
    return res;
  },

  async cancelScanJob(jobId: string) {
    const res = await request<{ status: string; job_id: string; message: string }>(
      `/vision/jobs/${jobId}/cancel`,
      {
        method: 'POST',
      }
    );
    invalidateCache(['/vision/active-jobs']);
    return res;
  },

  async deleteScanJob(jobId: string) {
    const res = await request<{ status: string; job_id: string; message: string }>(
      `/vision/jobs/${jobId}`,
      {
        method: 'DELETE',
      }
    );
    invalidateCache(['/vision/active-jobs']);
    return res;
  },

  async logAuditOverride(payload: {
    product_id: string;
    angle_tag: string;
    reason: string;
    confirmed_by: string;
    face_details?: any;
  }) {
    return request<{ status: string; timestamp: string; confirmed_by: string }>(
      '/vision/scan-jobs/audit-override',
      {
        method: 'POST',
        body: JSON.stringify(payload),
      }
    );
  },

  async getActiveScanJobs() {
    return cachedGet<{ jobs_by_product: Record<string, ScanJobResponse> }>('/vision/active-jobs', {
      ttlMs: 2500,
    });
  },

  async getProductActiveJob(productId: string) {
    return request<{ has_active_job: boolean; job: ScanJobResponse | null }>(
      `/vision/products/${productId}/active-job`,
      {
        method: 'GET',
      }
    );
  },

  async previewTest(imageDataUrl: string, targetBarcode?: string) {
    return request<{
      matched: boolean;
      confidence: number;
      product_name?: string;
      barcode?: string;
      target_barcode?: string;
      target_confidence?: number;
      threshold_high?: number;
      top_matches?: Array<{
        product_id: string;
        product_name: string;
        barcode: string;
        similarity: number;
        matched_angle: string;
        image_path?: string;
      }>;
      message: string;
    }>('/vision/products/preview-test', {
      method: 'POST',
      body: JSON.stringify({ image_data_url: imageDataUrl, target_barcode: targetBarcode }),
    });
  },

  async recordCalibrationSample(data: {
    target_barcode: string;
    image_data_url: string;
    angle_label?: string;
    hand_present?: boolean;
    face_present?: boolean;
  }) {
    return request<{
      sample: any;
      total_samples: number;
      is_same_product: boolean;
      message: string;
    }>('/vision/calibration/sample', {
      method: 'POST',
      body: JSON.stringify(data),
    });
  },

  async getCalibrationStats() {
    return request<{
      samples: any[];
      total_samples: number;
      same_product_stats: any;
      diff_product_stats: any;
      threshold_matrix: Array<{
        threshold: number;
        false_accepts: number;
        false_accept_rate: number;
        false_rejects: number;
        false_reject_rate: number;
      }>;
      suggested_high: number;
      suggested_low: number;
      active_high: number;
      active_low: number;
    }>('/vision/calibration/stats');
  },

  async resetCalibrationSession() {
    return request<{ message: string; count: number }>('/vision/calibration/reset', {
      method: 'POST',
    });
  },

  async applyCalibrationThresholds(confidence_high: number, confidence_low: number) {
    return request<{
      confidence_high: number;
      confidence_low: number;
      message: string;
    }>('/vision/calibration/apply-thresholds', {
      method: 'POST',
      body: JSON.stringify({ confidence_high, confidence_low }),
    });
  },

  async getCartVerificationTrace(cartId: string, limit: number = 20, force: boolean = false) {
    return cachedGet<{
      cart_id: string;
      cart_number: string;
      camera_status: string;
      empty_reference_present: boolean;
      total_judgements: number;
      session_alerts?: any[];
      recent_close_events?: Array<{
        closed_at: string;
        code: number;
        reason: string;
        cart_id: string;
        cart_number: string;
      }>;
      traces: any[];
    }>(`/admin/carts/${cartId}/verification-trace?limit=${limit}`, { ttlMs: 4000, force });
  },

  async getRulesChecklist(cartId?: string, force: boolean = false) {
    const query = cartId ? `?cart_id=${encodeURIComponent(cartId)}` : '';
    return cachedGet<{
      rules: Array<{
        id: string;
        name: string;
        summary: string;
        enforcement: string;
        reason_code: string;
        privacy_gate: string;
        status: string;
      }>;
      total_rules: number;
      cart_status?: {
        cart_id: string;
        cart_number: string;
        camera_status: string;
        has_active_session: boolean;
        session_id: string | null;
        cart_empty_verified: boolean | null;
        pending_count: number;
        removing_count: number;
        verified_count: number;
        open_alerts_count: number;
        open_alert_types: string[];
        r1_passed: boolean;
        r2_passed: boolean;
        r5_passed: boolean;
        r6_passed: boolean;
        r9_passed: boolean;
      };
    }>(`/admin/rules/checklist${query}`, { ttlMs: 20000, force });
  },

  async runCartVerificationNow(cartId: string) {
    return request<{
      status: string;
      decision: string;
      message: string;
      trace: any;
    }>(`/admin/carts/${cartId}/run-verification`, {
      method: 'POST',
    });
  },

  async saveDebugFrame(payload: {
    image_data: string;
    cart_id?: string;
    cart_number?: string;
    barcode?: string;
    product_name?: string;
    notes?: string;
  }) {
    return request<{
      status: string;
      filename: string;
      file_path: string;
      width: number;
      height: number;
      saved_at: string;
    }>('/vision/debug-frames', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },

  async recordRecognitionLabSample(payload: {
    expected_barcode: string;
    image_data_url: string;
    angle_label?: string;
    source?: string;
    filename?: string;
  }) {
    return request<{
      status: string;
      sample: any;
      message: string;
    }>('/vision/recognition-lab/sample', {
      method: 'POST',
      body: JSON.stringify(payload),
    });
  },

  async getRecognitionLabResults(force: boolean = false) {
    return cachedGet<{
      total_samples: number;
      unique_products_count: number;
      overall_top1_accuracy: number;
      samples: any[];
      per_product_accuracy: Array<{
        barcode: string;
        product_name: string;
        sample_count: number;
        correct_top1_count: number;
        accuracy_percent: number;
        avg_score_scanned: number;
        avg_margin: number;
      }>;
      sensitivity_matrix: Array<{
        threshold: number;
        margin: number;
        true_accepts: number;
        false_rejects: number;
        false_reject_rate: number;
        false_accepts: number;
        false_accept_rate: number;
        total_samples_evaluated: number;
      }>;
      confusion_matrix: {
        labels: string[];
        matrix: Array<{
          expected: string;
          predictions: number[];
        }>;
      };
      data_origin_statement: string;
    }>('/vision/recognition-lab/results', { ttlMs: 15000, force });
  },

  async resetRecognitionLab() {
    const res = await request<{ status: string; cleared_count: number; message: string }>('/vision/recognition-lab/reset', {
      method: 'POST',
    });
    invalidateCache(['/vision/recognition-lab/results']);
    return res;
  },

  async deleteRecognitionLabSample(sampleId: string) {
    const res = await request<{ status: string; sample_id: string }>(`/vision/recognition-lab/sample/${sampleId}`, {
      method: 'DELETE',
    });
    invalidateCache(['/vision/recognition-lab/results']);
    return res;
  },

  prefetchAdminRoute(routeId: string): void {
    switch (routeId) {
      case 'DASHBOARD':
        this.getAdminOverview().catch(() => {});
        break;
      case 'FLEET':
      case 'CARTS_REGISTRY':
        this.getAdminCarts().catch(() => {});
        break;
      case 'ALERTS':
        this.getAdminAlerts('OPEN').catch(() => {});
        break;
      case 'REVIEWS':
        this.getReviewQueue().catch(() => {});
        break;
      case 'PRODUCTS':
      case 'SCAN_360':
      case 'PREVIEW_TEST':
        this.getProducts().catch(() => {});
        break;
      case 'RECOGNITION_LAB':
        this.getProducts().catch(() => {});
        this.getRecognitionLabResults().catch(() => {});
        break;
      case 'MODEL_DETAILS':
        this.getModels().catch(() => {});
        this.getModelHealth().catch(() => {});
        this.getProducts().catch(() => {});
        this.getAdminCarts().catch(() => {});
        this.getRulesChecklist().catch(() => {});
        break;
      case 'SYSTEM':
        this.getSystemHealth(false).catch(() => {});
        break;
      case 'REPORTS':
        this.getAdminOverview().catch(() => {});
        this.getReports().catch(() => {});
        break;
      case 'STAFF':
        this.getStaff().catch(() => {});
        break;
    }
  },

  prefetchAdminWorkspace(): void {
    // Warm primary endpoints immediately; secondary ones follow shortly after to avoid crowding Render's DB pool
    Promise.allSettled([
      this.getProducts(),
      this.getAdminCarts(),
      this.getAdminOverview(),
      this.getSystemHealth(false),
    ]).then(() => {
      setTimeout(() => {
        Promise.allSettled([
          this.getModels(),
          this.getModelHealth(),
          this.getAdminAlerts('OPEN'),
          this.getReviewQueue(),
          this.getReports(),
          this.getStaff(),
          this.getRulesChecklist(),
        ]).catch(() => {});
      }, 250);
    });
  },
};
