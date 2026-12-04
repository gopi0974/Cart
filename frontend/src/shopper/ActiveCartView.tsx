import React, { useState, useEffect } from 'react';
import {
  Camera, CheckCircle2, Clock, AlertTriangle, ShieldCheck,
  LogOut, ChevronRight, ShoppingCart, RefreshCw, Trash2, X, AlertCircle, RotateCcw, Loader2
} from 'lucide-react';
import { CartSession, CartItem } from '../types';
import { WarningBanner } from './WarningBanner';
import { BarcodeScannerModal } from './BarcodeScannerModal';
import { CheckoutModal } from './CheckoutModal';
import { api, getWsBaseUrl } from '../services/api';
import { wsRegistry } from '../services/wsRegistry';
import { audioFeedback } from '../services/audioFeedback';
import { useTranslation } from '../services/i18n';

interface Props {
  session: CartSession;
  onDisconnect: () => Promise<void> | void;
  onCheckoutComplete: () => void;
}

export const ActiveCartView: React.FC<Props> = ({ session: initialSession, onDisconnect, onCheckoutComplete }) => {
  const [session, setSession] = useState<CartSession>(initialSession);
  const [scannerOpen, setScannerOpen] = useState(false);
  const [scannerMode, setScannerMode] = useState<'ADD' | 'REMOVE'>('ADD');
  const [checkoutOpen, setCheckoutOpen] = useState(false);
  const [isRefreshing, setIsRefreshing] = useState(false);
  const [isExiting, setIsExiting] = useState(false);
  const [exitError, setExitError] = useState<string | null>(null);

  // User-Side Item Removal State
  const [activeRemovalItem, setActiveRemovalItem] = useState<CartItem | null>(null);
  const [removalStep, setRemovalStep] = useState<'TAKE_OUT' | 'AWAITING_RESCAN' | null>(null);
  const [removalStatusMsg, setRemovalStatusMsg] = useState<string>('');
  const [removalVerifying, setRemovalVerifying] = useState<boolean>(false);
  const [removalToast, setRemovalToast] = useState<string | null>(null);

  const { t } = useTranslation();

  // Keep session token synced in memory and localStorage whenever active session updates
  useEffect(() => {
    if (session?.id && session?.session_token) {
      api.setShopperSessionAuth(session.id, session.session_token);
    }
  }, [session.id, session.session_token]);

  // Restore pending removal state across page refresh
  useEffect(() => {
    if (!session.items) return;
    const pendingItem = session.items.find(
      (i) => i.status === 'REMOVING' || i.status === 'REMOVED_PENDING_RESCAN'
    );
    if (pendingItem) {
      setActiveRemovalItem(pendingItem);
      if (pendingItem.status === 'REMOVING') {
        setRemovalStep('TAKE_OUT');
        setRemovalStatusMsg('Take this item out of the cart, then rescan its barcode.');
      } else {
        setRemovalStep('AWAITING_RESCAN');
        setRemovalStatusMsg('Item removed. Please rescan its barcode to take it off your bill.');
      }
    } else if (activeRemovalItem && !session.items.some(i => i.id === activeRemovalItem.id && (i.status === 'REMOVING' || i.status === 'REMOVED_PENDING_RESCAN'))) {
      setActiveRemovalItem(null);
      setRemovalStep(null);
      setRemovalStatusMsg('');
    }
  }, [session.items]);

  // Periodic 1-second refresh when items are PENDING to keep elapsed time and diagnostics live
  const [, setPendingTick] = useState(0);
  useEffect(() => {
    const hasPending = session.items?.some((i) => i.status === 'PENDING');
    if (!hasPending) return;
    const timer = setInterval(() => {
      setPendingTick((t) => t + 1);
    }, 1000);
    return () => clearInterval(timer);
  }, [session.items]);

  // Fallback: poll every 2.5s while active items, empty check, or warnings exist so UI stays responsive even if WS blips
  useEffect(() => {
    const hasActivityOrWarnings =
      !session.cart_empty_verified ||
      (session.items && session.items.length > 0) ||
      (session.active_warnings && session.active_warnings.length > 0);
    if (!hasActivityOrWarnings) return;
    const timer = setInterval(() => {
      refreshSession();
    }, 2500);
    return () => clearInterval(timer);
  }, [session.cart_empty_verified, session.active_warnings, session.items]);

  // Sync state & connect to Cart WebSocket (with keep-alive ping + auto-reconnect)
  useEffect(() => {
    let ws: WebSocket | null = null;
    let unregisterWs: (() => void) | null = null;
    let pingTimer: ReturnType<typeof setInterval> | null = null;
    let reconnectTimer: ReturnType<typeof setTimeout> | null = null;
    let unmounted = false;
    let reconnectAttempts = 0;

    const connect = () => {
      if (unmounted) return;
      const sessionToken = session.session_token || (typeof window !== 'undefined' ? localStorage.getItem('smartcart_session_token') : null);
      const tokenQuery = sessionToken ? `?token=${encodeURIComponent(sessionToken)}` : '';
      try {
        ws = new WebSocket(`${getWsBaseUrl()}/ws/cart/${session.cart_id}${tokenQuery}`);
        unregisterWs = wsRegistry.register(ws);
        ws.onopen = () => {
          reconnectAttempts = 0;
          refreshSession();
          if (pingTimer) clearInterval(pingTimer);
          pingTimer = setInterval(() => {
            if (ws && ws.readyState === WebSocket.OPEN) {
              ws.send('ping');
            }
          }, 20000);
        };
        ws.onmessage = (event) => {
          if (event.data === 'pong') return;
          try {
            const payload = JSON.parse(event.data);
            const { event: evtType } = payload;

            if (evtType === 'ITEM_VERIFIED') {
              audioFeedback.playItemVerified();
              refreshSession();
            } else if (evtType === 'CART_NOT_EMPTY') {
              audioFeedback.playWarning();
              setRemovalToast('Please empty the cart.');
              setTimeout(() => setRemovalToast(null), 4000);
              refreshSession();
            } else if (evtType === 'CART_EMPTY_VERIFIED') {
              audioFeedback.playItemVerified();
              setRemovalToast('Cart verified empty. Ready to scan items.');
              setTimeout(() => setRemovalToast(null), 3000);
              refreshSession();
            } else if (evtType === 'ITEM_REMOVED') {
              audioFeedback.playItemVerified();
              setRemovalToast(payload.message || 'Item removed from cart.');
              setTimeout(() => setRemovalToast(null), 3500);
              refreshSession();
            } else if (
              evtType === 'ITEM_MISMATCH' ||
              evtType === 'UNSCANNED_ITEM_DETECTED' ||
              evtType === 'ITEM_REMOVAL_DETECTED' ||
              evtType === 'ITEM_REMOVAL_INITIATED' ||
              evtType === 'ITEM_WARNING' ||
              evtType === 'ALERT_TRIGGERED'
            ) {
              audioFeedback.playWarning();
              refreshSession();
            } else if (evtType === 'ITEM_REMOVED_AWAITING_RESCAN') {
              audioFeedback.playItemVerified();
              setRemovalStep('AWAITING_RESCAN');
              setRemovalStatusMsg('Item removed. Please rescan its barcode to take it off your bill.');
              refreshSession();
            } else if (evtType === 'WARNING_CLEARED' || evtType === 'ALERT_CLEARED' || evtType === 'ITEM_SCANNED_PENDING' || evtType === 'REMOVAL_CANCELLED' || evtType === 'CART_REFERENCE_CAPTURED') {
              refreshSession();
            } else if (evtType === 'CART_CAMERA_STATUS') {
              const nextCameraStatus = payload.data?.camera_status ?? payload.camera_status;
              if (nextCameraStatus) {
                setSession((prev) => ({
                  ...prev,
                  camera_status: nextCameraStatus,
                  can_checkout: nextCameraStatus === 'ONLINE' ? prev.can_checkout : false
                }));
              }
              refreshSession();
            }
          } catch (e) {
            console.error('Error parsing WS message:', e);
          }
        };
        ws.onclose = () => {
          if (pingTimer) {
            clearInterval(pingTimer);
            pingTimer = null;
          }
          if (unregisterWs) {
            unregisterWs();
            unregisterWs = null;
          }
          if (!unmounted) {
            const delay = Math.min(1500 * Math.pow(1.5, reconnectAttempts), 5000);
            reconnectAttempts++;
            reconnectTimer = setTimeout(connect, delay);
          }
        };
      } catch (e) {
        console.warn('WS connection error:', e);
      }
    };

    connect();

    return () => {
      unmounted = true;
      if (pingTimer) clearInterval(pingTimer);
      if (reconnectTimer) clearTimeout(reconnectTimer);
      if (unregisterWs) unregisterWs();
      if (ws) {
        ws.onclose = null;
        ws.close();
      }
    };
  }, [session.cart_id]);

  const refreshSession = async () => {
    setIsRefreshing(true);
    try {
      const updated = await api.getSession(session.id);
      setSession(updated);
    } catch (e) {
      console.error('Failed to refresh session:', e);
    } finally {
      setIsRefreshing(false);
    }
  };

  const handleExitClick = async () => {
    if (isExiting) return;
    const hasItems = session.items && session.items.length > 0;
    const confirmMessage = hasItems
      ? `You have ${session.items.length} item(s) in your basket (₹${session.total_amount.toFixed(2)}). Exiting will end this session and free the cart for other shoppers. Are you sure you want to exit?`
      : 'Exit shopping session and release this cart?';

    if (!window.confirm(confirmMessage)) return;

    setIsExiting(true);
    setExitError(null);
    try {
      await onDisconnect();
    } catch (err: any) {
      setIsExiting(false);
      const msg = err?.message || 'Could not end session on server. Please try again.';
      setExitError(msg);
      alert(`Exit failed: ${msg}`);
    }
  };

  const handleSwitchCart = async () => {
    if (isExiting) return;
    const hasItems = session.items && session.items.length > 0;
    const confirmMessage = hasItems
      ? `You have ${session.items.length} item(s) in your basket. Switching carts will end this session and return to the scanner. Proceed?`
      : 'End session and switch to a different cart?';

    if (!window.confirm(confirmMessage)) return;

    setIsExiting(true);
    setExitError(null);
    try {
      await onDisconnect();
    } catch (err: any) {
      setIsExiting(false);
      const msg = err?.message || 'Could not end session on server. Please try again.';
      setExitError(msg);
      alert(`Switch cart failed: ${msg}`);
    }
  };

  // 1. Shopper clicks "Remove" on an item
  const handleInitiateRemove = async (item: CartItem) => {
    try {
      if (item.status === 'PENDING') {
        // A.2 Remove on a PENDING item (scanned but never placed): delete immediately, with no camera check and no rescan.
        await api.initiateItemRemove(session.id, item.id);
        setRemovalToast(`${item.product_name} removed.`);
        setTimeout(() => setRemovalToast(null), 3000);
        audioFeedback.playItemVerified();
        await refreshSession();
        return;
      }

      setActiveRemovalItem(item);
      setRemovalStep('TAKE_OUT');
      setRemovalStatusMsg('Take this item out of the cart, then rescan its barcode.');
      audioFeedback.playWarning();

      const updatedItem = await api.initiateItemRemove(session.id, item.id);
      await refreshSession();

      // Trigger AI camera check after giving user a moment to reach in
      const targetId = updatedItem?.id || item.id;
      setTimeout(() => {
        triggerRemovalVerification(targetId);
      }, 1600);
    } catch (err: any) {
      alert(err.message || 'Failed to initiate item removal');
    }
  };

  // 2. Cart Camera AI verification of physical item removal
  const triggerRemovalVerification = async (itemId: string) => {
    setRemovalVerifying(true);
    try {
      const res = await api.verifyItemRemoval(session.id, itemId);
      if (res.removed) {
        // AI verified item has physically departed the cart!
        setRemovalStep('AWAITING_RESCAN');
        setRemovalStatusMsg('Item removed. Please rescan its barcode to take it off your bill.');
        audioFeedback.playItemVerified();
        await refreshSession();

        // Prompt shopper with barcode scanner in REMOVE mode
        setScannerMode('REMOVE');
        setScannerOpen(true);
      } else {
        // Still in cart, hand occluded, or uncertain
        setRemovalStep('TAKE_OUT');
        setRemovalStatusMsg(res.message || 'We still see this item in the cart. Please take it out.');
        audioFeedback.playWarning();
        await refreshSession();
      }
    } catch (err: any) {
      console.error('Verification error:', err);
    } finally {
      setRemovalVerifying(false);
    }
  };

  // 3. Shopper taps "Cancel" to keep the item in cart
  const handleCancelRemove = async (itemId: string) => {
    try {
      await api.cancelItemRemove(session.id, itemId);
      setActiveRemovalItem(null);
      setRemovalStep(null);
      setRemovalStatusMsg('');
      await refreshSession();
    } catch (err: any) {
      alert(err.message || 'Failed to cancel removal');
    }
  };

  // 4. Barcode scanned during ADD or REMOVE mode
  const handleBarcodeDetected = async (barcode: string) => {
    if (scannerMode === 'REMOVE') {
      try {
        const res = await api.rescanRemove(session.id, barcode);
        const removedName = res.product_name || activeRemovalItem?.product_name || 'Item';

        // Success notification
        setRemovalToast(`${removedName} removed from cart.`);
        setTimeout(() => setRemovalToast(null), 4500);

        audioFeedback.playItemVerified();
        setActiveRemovalItem(null);
        setRemovalStep(null);
        setRemovalStatusMsg('');

        await refreshSession();
      } catch (err: any) {
        audioFeedback.playWarning();
        if (err?.statusCode === 401 || err?.statusCode === 403 || (err?.statusCode === 404 && /session/i.test(err?.message || ''))) {
          setScannerOpen(false);
        }
        // Propagate error to modal for explicit mismatch message
        throw new Error(err.message || `This barcode does not match the item you are removing.`);
      }
    } else {
      try {
        const newItem = await api.scanItem(session.id, barcode);
        if (newItem && newItem.id) {
          setSession((prev) => {
            const existingIdx = prev.items.findIndex((i) => i.id === newItem.id);
            const updatedItems: CartItem[] = existingIdx >= 0
              ? prev.items.map((it, idx) => (idx === existingIdx ? newItem : it))
              : [newItem, ...prev.items];
            return {
              ...prev,
              items: updatedItems,
              can_checkout: false
            };
          });
        }
        // Background refresh to sync calculated totals without blocking scanner completion
        refreshSession().catch(() => {});
      } catch (err: any) {
        if (err?.statusCode === 401 || err?.statusCode === 403 || (err?.statusCode === 404 && /session/i.test(err?.message || ''))) {
          setScannerOpen(false);
        }
        throw err instanceof Error ? err : new Error(err?.message || `Product not found (barcode ${barcode})`);
      }
    }
  };

  const openAddScanner = () => {
    // R1: Check empty cart verified
    const hasCartNotEmptyAlert = session.active_warnings?.some(w => w.type === 'CART_NOT_EMPTY_AT_START');
    if (session.cart_empty_verified === false || hasCartNotEmptyAlert) {
      setRemovalToast('Please empty the cart first.');
      setTimeout(() => setRemovalToast(null), 3500);
      audioFeedback.playWarning();
      return;
    }

    // R2: One pending at a time
    const hasPendingItem = session.items?.some(i => i.status === 'PENDING');
    if (hasPendingItem) {
      setRemovalToast('Place the scanned item first.');
      setTimeout(() => setRemovalToast(null), 3500);
      audioFeedback.playWarning();
      return;
    }

    // R5: Cannot scan while an item is REMOVING
    const hasRemovingItem = session.items?.some(i => i.status === 'REMOVING' || i.status === 'REMOVED_PENDING_RESCAN');
    if (hasRemovingItem) {
      setRemovalToast('Item removal in progress. Complete removal first.');
      setTimeout(() => setRemovalToast(null), 3500);
      audioFeedback.playWarning();
      return;
    }

    setScannerMode('ADD');
    setScannerOpen(true);
  };

  const openRemoveScanner = (barcode?: string) => {
    setScannerMode('REMOVE');
    setScannerOpen(true);
  };

  // Checkout is blocked if any removal is pending, camera is offline, or unverified items exist
  const hasPendingRemoval = session.items.some(
    (i) => i.status === 'REMOVING' || i.status === 'REMOVED_PENDING_RESCAN'
  ) || activeRemovalItem !== null;

  const checkoutBlocked = hasPendingRemoval || !session.can_checkout || session.camera_status === 'OFFLINE';

  return (
    <div className="max-w-md mx-auto min-h-screen flex flex-col justify-between pb-36 animate-fade-in relative">
      {/* Floating Success Toast */}
      {removalToast && (
        <div className="fixed top-16 left-4 right-4 z-50 max-w-sm mx-auto bg-emerald-600 text-white px-4 py-3 rounded-2xl shadow-2xl flex items-center gap-2.5 animate-bounce">
          <CheckCircle2 className="w-5 h-5 shrink-0" />
          <span className="text-xs font-semibold">{removalToast}</span>
        </div>
      )}

      {/* Top Cart Status Header */}
      <div className="sticky top-0 z-20 glass-panel border-b border-slate-200 dark:border-slate-800 px-4 py-3 space-y-2 shadow-sm">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-2.5">
            <div className="w-3 h-3 rounded-full bg-emerald-500 animate-pulse"></div>
            <div>
              <div className="flex items-center gap-2">
                <h1 className="font-display font-black text-lg sm:text-xl text-slate-900 dark:text-white tracking-tight">
                  Connected to {session.cart_number.replace(/^CART-0*/i, 'Cart ')}
                </h1>
                <span className="text-[10px] font-mono font-bold px-2 py-0.5 rounded-full bg-emerald-100 dark:bg-emerald-950 text-emerald-700 dark:text-emerald-300">
                  ACTIVE
                </span>
              </div>
              <div className="text-[11px] text-slate-400">
                Session #{session.id.slice(0, 8)} • Cart ID: {session.cart_number}
              </div>
            </div>
          </div>

          <div className="flex items-center gap-1.5">
            <button
              onClick={refreshSession}
              className={`p-2 rounded-xl text-slate-500 hover:bg-slate-100 dark:hover:bg-slate-800 transition-colors ${isRefreshing ? 'animate-spin text-emerald-600' : ''
                }`}
              title="Refresh Cart"
            >
              <RefreshCw className="w-4 h-4" />
            </button>
            <button
              onClick={handleExitClick}
              disabled={isExiting}
              className="text-xs text-red-500 dark:text-red-400 hover:bg-red-50 dark:hover:bg-red-950/40 px-2.5 py-1.5 rounded-xl border border-red-200 dark:border-red-900/50 flex items-center gap-1 active:scale-95 transition-all disabled:opacity-50 disabled:pointer-events-none"
              title="Exit session and release cart"
            >
              {isExiting ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <LogOut className="w-3.5 h-3.5" />}
              {isExiting ? 'Ending...' : 'Exit'}
            </button>
          </div>
        </div>

        {/* Switch Cart Bar */}
        <div className="flex items-center justify-between pt-1.5 border-t border-slate-200/60 dark:border-slate-800/60 text-xs">
          <span className="text-slate-500 dark:text-slate-400 text-[11px]">Paired via official QR code</span>
          <button
            onClick={handleSwitchCart}
            disabled={isExiting}
            className="text-[11px] font-bold text-amber-700 dark:text-amber-300 hover:text-amber-800 dark:hover:text-amber-200 bg-amber-50 hover:bg-amber-100 dark:bg-amber-950/40 dark:hover:bg-amber-900/50 px-2.5 py-1 rounded-xl border border-amber-300 dark:border-amber-800/60 flex items-center gap-1.5 active:scale-95 transition-all shadow-sm disabled:opacity-50 disabled:pointer-events-none"
            title="End this session and switch to another cart"
          >
            {isExiting ? <Loader2 className="w-3 h-3 animate-spin text-amber-600" /> : <RotateCcw className="w-3 h-3 text-amber-500" />}
            <span>{isExiting ? 'Ending session...' : 'Wrong cart? Switch cart'}</span>
          </button>
        </div>

        {exitError && (
          <div className="mt-2 p-2.5 rounded-xl bg-red-50 dark:bg-red-950/40 border border-red-200 dark:border-red-900/60 text-xs text-red-600 dark:text-red-300 flex items-center justify-between">
            <span>{exitError}</span>
            <button onClick={() => setExitError(null)} className="p-1 hover:opacity-80">
              <X className="w-3.5 h-3.5" />
            </button>
          </div>
        )}
      </div>

      {/* Main Cart Body */}
      <div className="p-4 flex-1">
        {/* Camera Offline Warning Banner */}
        {session.camera_status === 'OFFLINE' && (
          <div className="mb-4 p-4 rounded-2xl bg-amber-500/10 border-2 border-amber-500/30 text-amber-800 dark:text-amber-200 flex items-start gap-3 shadow-sm animate-pulse">
            <AlertTriangle className="w-5 h-5 text-amber-500 shrink-0 mt-0.5" />
            <div className="text-xs">
              <div className="font-bold text-sm">Cart Camera Disconnected</div>
              <p className="mt-0.5 leading-relaxed font-medium text-amber-700 dark:text-amber-300">
                This cart's camera is not connected. Verification is paused.
              </p>
            </div>
          </div>
        )}

        {/* Dynamic Warning Banners */}
        <WarningBanner
          warnings={session.active_warnings}
          onScanClick={openAddScanner}
          onRescanRemoveClick={openRemoveScanner}
          onCancelRemove={handleCancelRemove}
          onVerifyRemovalClick={triggerRemovalVerification}
        />

        {/* Dedicated Removal Flow Banner / Card */}
        {activeRemovalItem && (
          <div className="mb-5 p-4 rounded-2xl bg-amber-50 dark:bg-amber-950/40 border-2 border-amber-400 dark:border-amber-600/70 text-amber-950 dark:text-amber-100 shadow-xl space-y-3 animate-fade-in">
            <div className="flex items-start justify-between">
              <div className="flex items-center gap-2">
                <div className="w-2.5 h-2.5 rounded-full bg-amber-500 animate-ping" />
                <span className="font-bold text-sm text-amber-950 dark:text-amber-100">
                  Removing: {activeRemovalItem.product_name}
                </span>
              </div>
              <button
                onClick={() => handleCancelRemove(activeRemovalItem.id)}
                className="text-xs text-slate-500 hover:text-slate-800 dark:hover:text-white px-2 py-1 rounded-lg hover:bg-black/5 dark:hover:bg-white/5 flex items-center gap-1"
                title="Cancel removal and keep item"
              >
                <X className="w-3.5 h-3.5" />
                Cancel
              </button>
            </div>

            {removalStep === 'TAKE_OUT' && (
              <div className="space-y-2.5">
                <div className="p-3 rounded-xl bg-white/90 dark:bg-slate-900/90 border border-amber-300 dark:border-amber-700/60 text-xs">
                  <p className="font-semibold text-slate-900 dark:text-white text-sm">
                    Take this item out of the cart, then rescan its barcode.
                  </p>
                  {removalStatusMsg && (
                    <p className="mt-1 text-amber-700 dark:text-amber-300 font-medium">
                      {removalStatusMsg}
                    </p>
                  )}
                </div>
                <div className="flex gap-2">
                  <button
                    onClick={() => triggerRemovalVerification(activeRemovalItem.id)}
                    disabled={removalVerifying}
                    className="flex-1 bg-amber-600 hover:bg-amber-700 text-white font-semibold py-2.5 px-3 rounded-xl text-xs flex items-center justify-center gap-1.5 shadow-md active:scale-95 transition-all"
                  >
                    <RefreshCw className={`w-3.5 h-3.5 ${removalVerifying ? 'animate-spin' : ''}`} />
                    {removalVerifying ? 'Checking Cart Camera...' : "I've Removed It (Check Camera)"}
                  </button>
                  <button
                    onClick={() => handleCancelRemove(activeRemovalItem.id)}
                    className="px-3 py-2.5 rounded-xl border border-slate-300 dark:border-slate-700 text-xs font-semibold text-slate-700 dark:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800"
                  >
                    Cancel (Keep Item)
                  </button>
                </div>
              </div>
            )}

            {removalStep === 'AWAITING_RESCAN' && (
              <div className="space-y-2.5">
                <div className="p-3 rounded-xl bg-blue-50 dark:bg-blue-950/70 border border-blue-300 dark:border-blue-700/60 text-xs">
                  <p className="font-semibold text-blue-950 dark:text-blue-100 text-sm">
                    Item removed. Please rescan its barcode to take it off your bill.
                  </p>
                  <p className="mt-1 text-blue-700 dark:text-blue-300">
                    Scan the barcode on <strong>{activeRemovalItem.product_name}</strong> to confirm and drop it from your bill.
                  </p>
                </div>
                <div className="flex gap-2">
                  <button
                    onClick={() => {
                      setScannerMode('REMOVE');
                      setScannerOpen(true);
                    }}
                    className="flex-1 bg-blue-600 hover:bg-blue-700 text-white font-semibold py-2.5 px-3 rounded-xl text-xs flex items-center justify-center gap-1.5 shadow-md active:scale-95 transition-all"
                  >
                    <Camera className="w-4 h-4" />
                    Rescan Barcode to Drop from Bill
                  </button>
                  <button
                    onClick={() => handleCancelRemove(activeRemovalItem.id)}
                    className="px-3 py-2.5 rounded-xl border border-slate-300 dark:border-slate-700 text-xs font-semibold text-slate-700 dark:text-slate-200 hover:bg-slate-100 dark:hover:bg-slate-800"
                  >
                    Cancel (Keep Item)
                  </button>
                </div>
              </div>
            )}
          </div>
        )}

        {/* Section Heading */}
        <div className="flex items-center justify-between mb-3">
          <h2 className="text-sm font-semibold uppercase tracking-wider text-slate-500 dark:text-slate-400">
            {t.cartItems} ({session.items.length})
          </h2>
          <span className="text-xs text-slate-400 flex items-center gap-1">
            <ShieldCheck className="w-3.5 h-3.5 text-emerald-500" />
            Camera AI Monitoring
          </span>
        </div>

        {/* Items List */}
        {session.items.length === 0 ? (
          <div className="bg-white dark:bg-[#131B2E] border border-dashed border-slate-300 dark:border-slate-800 rounded-3xl p-8 text-center my-6">
            <div className="w-16 h-16 bg-slate-100 dark:bg-slate-800 rounded-2xl mx-auto flex items-center justify-center text-slate-400 mb-3">
              <ShoppingCart className="w-8 h-8" />
            </div>
            <h3 className="font-semibold text-slate-800 dark:text-slate-200 text-sm">
              {t.emptyCartTitle}
            </h3>
            <p className="text-xs text-slate-500 dark:text-slate-400 mt-1 max-w-xs mx-auto">
              {t.emptyCartDesc}
            </p>
            <button
              onClick={openAddScanner}
              className="mt-4 bg-emerald-600 hover:bg-emerald-700 text-white text-xs font-semibold px-4 py-2.5 rounded-xl shadow-md shadow-emerald-600/20 inline-flex items-center gap-1.5"
            >
              <Camera className="w-4 h-4" />
              {t.scanBarcode}
            </button>
          </div>
        ) : (
          <div className="space-y-3">
            {session.items.map((item: CartItem) => {
              const isItemRemoving = item.status === 'REMOVING';
              const isItemRemovedPending = item.status === 'REMOVED_PENDING_RESCAN';

              return (
                <div
                  key={item.id}
                  className={`bg-white dark:bg-[#131B2E] border rounded-2xl p-3.5 shadow-sm transition-all flex items-start gap-3 relative overflow-hidden ${isItemRemoving
                      ? 'border-amber-400/90 dark:border-amber-500/80 shadow-amber-500/10 shadow-lg ring-1 ring-amber-400'
                      : isItemRemovedPending
                        ? 'border-blue-400/90 dark:border-blue-500/80 shadow-blue-500/10 shadow-lg ring-1 ring-blue-400'
                        : item.status === 'PENDING' || item.status === 'NEEDS_STAFF_CHECK'
                          ? 'border-amber-400/80 dark:border-amber-500/70 shadow-amber-500/10 shadow-lg'
                          : item.status === 'VERIFIED'
                            ? 'border-emerald-200 dark:border-emerald-900/60'
                            : 'border-red-300 dark:border-red-900/60'
                    }`}
                >
                  {/* Product Thumbnail */}
                  <div className="w-14 h-14 bg-slate-100 dark:bg-slate-800 rounded-xl overflow-hidden flex-shrink-0 flex items-center justify-center border border-slate-100 dark:border-slate-800">
                    {item.product_image_url ? (
                      <img
                        src={item.product_image_url}
                        alt={item.product_name}
                        className="w-full h-full object-cover"
                      />
                    ) : (
                      <ShoppingCart className="w-6 h-6 text-slate-400" />
                    )}
                  </div>

                  {/* Info & State */}
                  <div className="flex-1 min-w-0">
                    <div className="flex justify-between items-start">
                      <h4 className="font-semibold text-sm text-slate-900 dark:text-white truncate pr-2">
                        {item.product_name}
                      </h4>
                      <div className="text-right flex-shrink-0">
                        <span className="font-mono font-bold text-sm text-slate-900 dark:text-white">
                          ₹{item.unit_price.toFixed(2)}
                        </span>
                      </div>
                    </div>

                    <div className="flex items-center justify-between text-[11px] text-slate-400 font-mono mt-0.5">
                      <span>{item.brand} • Qty: {item.quantity}</span>

                      {/* Remove Button for Verified/Pending Items */}
                      {!isItemRemoving && !isItemRemovedPending && (
                        <button
                          onClick={() => handleInitiateRemove(item)}
                          className="text-red-500 hover:text-red-600 dark:text-red-400 hover:bg-red-50 dark:hover:bg-red-950/40 text-xs px-2 py-0.5 rounded-lg border border-red-200 dark:border-red-900/50 flex items-center gap-1 active:scale-95 transition-all font-sans"
                          title="Remove item from cart"
                        >
                          <Trash2 className="w-3 h-3" />
                          <span>{t.removeItem || 'Remove'}</span>
                        </button>
                      )}
                    </div>

                    {/* Dynamic Status Badges */}
                    <div className="mt-2 flex flex-wrap items-center gap-2">
                      {item.status === 'VERIFIED' && (
                        <span className="inline-flex items-center gap-1 text-[11px] font-semibold text-emerald-700 dark:text-emerald-400 bg-emerald-50 dark:bg-emerald-950/50 px-2 py-0.5 rounded-md border border-emerald-200 dark:border-emerald-800/40">
                          <CheckCircle2 className="w-3.5 h-3.5 text-emerald-600 dark:text-emerald-400" />
                          {item.staff_approved ? 'Verified • Approved by staff' : 'Verified by camera'}
                          {!item.staff_approved && item.confidence_score && (
                            <span className="opacity-75 font-mono text-[10px]">
                              ({(item.confidence_score * 100).toFixed(0)}%)
                            </span>
                          )}
                        </span>
                      )}

                      {isItemRemoving && (
                        <span className="inline-flex items-center gap-1.5 text-[11px] font-semibold text-amber-800 dark:text-amber-300 bg-amber-100 dark:bg-amber-950/60 px-2.5 py-0.5 rounded-md border border-amber-300 dark:border-amber-700 animate-pulse">
                          <AlertTriangle className="w-3.5 h-3.5 text-amber-600" />
                          Take out of cart, then rescan barcode
                        </span>
                      )}

                      {isItemRemovedPending && (
                        <span className="inline-flex items-center gap-1.5 text-[11px] font-semibold text-red-800 dark:text-red-300 bg-red-100 dark:bg-red-950/60 px-2.5 py-0.5 rounded-md border border-red-300 dark:border-red-700">
                          <AlertTriangle className="w-3.5 h-3.5 text-red-600" />
                          Item taken out • Rescan barcode to remove from bill
                        </span>
                      )}

                      {item.status === 'PENDING' && (() => {
                        const elapsedSec = item.scanned_at ? (Date.now() - new Date(item.scanned_at).getTime()) / 1000 : 0;
                        const isPast60s = elapsedSec >= 60;
                        const isDelayed = elapsedSec > 15;
                        const reason = item.pending_reason || (session.camera_status === 'OFFLINE' ? 'camera offline' : 'waiting for steady placement');

                        if (isPast60s) {
                          return (
                            <div className="flex flex-col gap-1.5 w-full p-2.5 rounded-xl bg-amber-500/15 border border-amber-500/40 text-amber-900 dark:text-amber-200">
                              <div className="flex items-center justify-between">
                                <span className="inline-flex items-center gap-1.5 text-xs font-bold text-amber-800 dark:text-amber-300">
                                  <Clock className="w-4 h-4 text-amber-600 animate-pulse shrink-0" />
                                  <span>Reminder: Place scanned item</span>
                                </span>
                                <button
                                  onClick={() => handleInitiateRemove(item)}
                                  className="text-[11px] font-semibold text-red-600 dark:text-red-400 bg-red-100 dark:bg-red-950/60 hover:bg-red-200 px-2.5 py-1 rounded-lg border border-red-300 dark:border-red-800 transition-colors"
                                >
                                  Cancel item
                                </button>
                              </div>
                              <p className="text-[11px] leading-relaxed font-medium">
                                Please place '{item.product_name}' in the cart or tap Cancel to remove it ({Math.floor(elapsedSec)}s elapsed).
                              </p>
                            </div>
                          );
                        }

                        return isDelayed ? (
                          <div className="flex flex-col gap-1 w-full">
                            <span className="inline-flex items-center gap-1.5 text-[11px] font-semibold text-amber-800 dark:text-amber-300 bg-amber-100 dark:bg-amber-950/70 px-2.5 py-1 rounded-md border border-amber-300 dark:border-amber-700 animate-pulse">
                              <Clock className="w-3.5 h-3.5 text-amber-600 shrink-0" />
                              <span>Waiting for the camera to check this item</span>
                            </span>
                            <span className="text-[10px] text-amber-700 dark:text-amber-400 font-medium pl-1">
                              Reason: <span className="font-semibold">{reason}</span> ({Math.floor(elapsedSec)}s elapsed)
                            </span>
                          </div>
                        ) : (
                          <span className="inline-flex items-center gap-1.5 text-[11px] font-semibold text-amber-700 dark:text-amber-400 bg-amber-50 dark:bg-amber-950/50 px-2 py-0.5 rounded-md border border-amber-300 dark:border-amber-700/60 animate-pulse">
                            <Clock className="w-3.5 h-3.5 text-amber-600 dark:text-amber-400" />
                            Scanned • Place item in cart ({Math.floor(elapsedSec)}s)
                          </span>
                        );
                      })()}

                      {item.status === 'NEEDS_STAFF_CHECK' && (
                        <span className="inline-flex items-center gap-1.5 text-[11px] font-semibold text-amber-800 dark:text-amber-300 bg-amber-50 dark:bg-amber-950/50 px-2.5 py-1 rounded-md border border-amber-300 dark:border-amber-700/60">
                          <AlertTriangle className="w-3.5 h-3.5 text-amber-600 shrink-0" />
                          <span>We can't check this item automatically. Please ask staff.</span>
                        </span>
                      )}

                      {(item.status === 'WARNING' || item.status === 'WARNING_MISMATCH' || item.status === 'WARNING_UNSCANNED') && (
                        <span className="inline-flex items-center gap-1.5 text-[11px] font-semibold text-red-700 dark:text-red-400 bg-red-50 dark:bg-red-950/50 px-2.5 py-1 rounded-md border border-red-300 dark:border-red-700/60">
                          <AlertTriangle className="w-3.5 h-3.5 text-red-600 shrink-0" />
                          <span>
                            {item.warning_reason === 'MISMATCH' || item.status === 'WARNING_MISMATCH'
                              ? `Wrong item placed • Please remove the item from cart`
                              : item.warning_reason === 'REPOSITION'
                              ? 'Please reposition item or show label'
                              : item.warning_reason === 'FACE_WITHHELD' || item.warning_reason === 'FACE_IN_PACKAGING' || item.warning_reason === 'LOW_CONFIDENCE'
                              ? "We can't check this item. Please ask staff"
                              : item.status === 'WARNING_UNSCANNED'
                              ? 'Wrong item detected • Take this out or scan its barcode'
                              : (item.warning_reason || 'Warning • Please check item')}
                          </span>
                        </span>
                      )}
                    </div>

                    {/* Inline actions for removing items */}
                    {isItemRemoving && (
                      <div className="flex items-center gap-2 mt-2 pt-1 border-t border-slate-100 dark:border-slate-800">
                        <button
                          onClick={() => triggerRemovalVerification(item.id)}
                          disabled={removalVerifying}
                          className="bg-amber-600 hover:bg-amber-700 text-white text-[11px] font-semibold px-2.5 py-1 rounded-lg flex items-center gap-1 shadow-sm"
                        >
                          <RefreshCw className={`w-3 h-3 ${removalVerifying ? 'animate-spin' : ''}`} />
                          Check Camera
                        </button>
                        <button
                          onClick={() => handleCancelRemove(item.id)}
                          className="border border-slate-300 dark:border-slate-700 text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 text-[11px] px-2.5 py-1 rounded-lg"
                        >
                          Cancel
                        </button>
                      </div>
                    )}

                    {isItemRemovedPending && (
                      <div className="flex items-center gap-2 mt-2 pt-1 border-t border-slate-100 dark:border-slate-800">
                        <button
                          onClick={() => {
                            setActiveRemovalItem(item);
                            setScannerMode('REMOVE');
                            setScannerOpen(true);
                          }}
                          className="bg-blue-600 hover:bg-blue-700 text-white text-[11px] font-semibold px-2.5 py-1 rounded-lg flex items-center gap-1 shadow-sm"
                        >
                          <Camera className="w-3 h-3" />
                          Rescan Barcode
                        </button>
                        <button
                          onClick={() => handleCancelRemove(item.id)}
                          className="border border-slate-300 dark:border-slate-700 text-slate-600 dark:text-slate-300 hover:bg-slate-100 dark:hover:bg-slate-800 text-[11px] px-2.5 py-1 rounded-lg"
                        >
                          Cancel
                        </button>
                      </div>
                    )}
                  </div>
                </div>
              );
            })}
          </div>
        )}

      </div>

      {/* Persistent Sticky Bottom Action Deck */}
      <div className="fixed bottom-0 left-0 right-0 z-30 max-w-md mx-auto p-4 bg-white/95 dark:bg-[#131B2E]/95 backdrop-blur-lg border-t border-slate-200 dark:border-slate-800 shadow-2xl pb-safe">
        {/* Live Running Total Summary */}
        <div className="flex items-center justify-between mb-3 px-1 text-xs">
          <div className="text-slate-500 dark:text-slate-400">
            {t.subtotal}: <span className="font-mono text-slate-800 dark:text-slate-200">₹{session.subtotal_amount.toFixed(2)}</span>
            <span className="mx-1.5">•</span>
            {t.tax}: <span className="font-mono text-slate-800 dark:text-slate-200">₹{session.total_tax.toFixed(2)}</span>
            {session.total_discount > 0 && (
              <>
                <span className="mx-1.5">•</span>
                <span className="text-emerald-600 font-mono">-₹{session.total_discount.toFixed(2)}</span>
              </>
            )}
          </div>
          <div className="font-display font-bold text-base text-slate-900 dark:text-white">
            {t.total}: <span className="font-mono text-emerald-600 dark:text-emerald-400">₹{session.total_amount.toFixed(2)}</span>
          </div>
        </div>

        {/* Dual Primary Action CTAs */}
        <div className="flex gap-2.5">
          {/* Big Barcode Scan Button */}
          <button
            onClick={openAddScanner}
            className="flex-1 bg-slate-900 hover:bg-slate-800 dark:bg-slate-800 dark:hover:bg-slate-700 text-white font-semibold py-3.5 px-4 rounded-2xl shadow-lg flex items-center justify-center gap-2 active:scale-95 transition-all text-sm"
          >
            <Camera className="w-5 h-5 text-emerald-400" />
            {t.scanBarcode}
          </button>

          {/* Pay Button with Verification & Removal Guards */}
          <button
            onClick={() => setCheckoutOpen(true)}
            disabled={checkoutBlocked}
            title={
              hasPendingRemoval
                ? 'Please complete the item removal before checking out.'
                : session.camera_status === 'OFFLINE'
                  ? "This cart's camera is not connected. Verification is paused. Please ask staff for assistance."
                  : !session.can_checkout
                    ? 'All items must be verified by camera and warnings cleared before paying'
                    : 'Proceed to Payment'
            }
            className={`flex-1 font-semibold py-3.5 px-4 rounded-2xl shadow-lg flex items-center justify-center gap-1.5 transition-all text-sm ${!checkoutBlocked
                ? 'bg-emerald-600 hover:bg-emerald-700 text-white shadow-emerald-600/30 active:scale-95'
                : 'bg-slate-200 dark:bg-slate-800 text-slate-400 dark:text-slate-600 cursor-not-allowed shadow-none'
              }`}
          >
            <span>{t.pay} ₹{session.total_amount.toFixed(2)}</span>
            <ChevronRight className="w-4 h-4" />
          </button>
        </div>

        {checkoutBlocked && session.items.length > 0 && (
          <p className="text-[11px] text-center text-amber-600 dark:text-amber-400 mt-2 font-medium">
            {hasPendingRemoval
              ? 'Item removal in progress: please rescan the removed item or cancel before checkout.'
              : session.camera_status === 'OFFLINE'
                ? "This cart's camera is not connected. Verification is paused. Please ask staff for assistance."
                : session.items.some((i) => i.status === 'WARNING' || i.status === 'WARNING_MISMATCH' || i.status === 'WARNING_UNSCANNED')
                  ? 'Please resolve item warnings or ask staff before checkout.'
                  : session.items.some((i) => i.status === 'PENDING')
                    ? 'Place scanned item(s) in cart to verify before checkout.'
                    : "Checkout opens once all items are placed and verified in cart."}
          </p>
        )}
      </div>

      {/* Barcode Scanner Modal */}
      <BarcodeScannerModal
        isOpen={scannerOpen}
        onClose={() => setScannerOpen(false)}
        onBarcodeDetected={handleBarcodeDetected}
        mode={scannerMode}
        targetProductName={activeRemovalItem?.product_name}
      />

      {/* Checkout Modal */}
      <CheckoutModal
        isOpen={checkoutOpen}
        onClose={() => setCheckoutOpen(false)}
        session={session}
        onPaymentSuccess={onCheckoutComplete}
      />
    </div>
  );
};
