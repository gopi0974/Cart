import asyncio
import json
import uuid
import hashlib
import logging
from datetime import datetime
import numpy as np
from typing import Optional, Any, Dict, Tuple
from fastapi import WebSocket, WebSocketDisconnect
from sqlalchemy import or_, and_
from sqlalchemy.orm import Session
from app.database import SessionLocal, open_ws_db_session
from app.models.cart import Cart
from app.models.session import CartItem, CartSession
from app.models.alert import Alert
from app.models.transaction import AuditLog
from app.websocket.manager import ws_manager
from app.services.session_service import SessionService
import time
from app.config import settings
from app.ai.verification_engine import verification_engine
from app.ai.object_detector import object_detector
from app.ai.feature_extractor import feature_extractor
from app.ai.vector_store import VectorStoreMatcher
from app.services.scan_worker import preprocess_product_image_for_embedding
from app.services.alert_service import AlertService
from app.services.cart_state_machine import (
    BoundingBox,
    CartStateMachine,
    DecisionOutcome,
    DetectedRegion,
    ScanBlockReason,
    StoredItemSnapshot,
    ViolationType,
)
from app.services.device_watchdog import (
    record_device_activity,
    record_device_frame,
    clear_device_activity,
    get_frames_per_minute,
    record_device_close,
    record_judgement_memory,
)

# Concurrency limits: 1 judgement at a time per cart, 1 globally across server
cart_judging_active: set[str] = set()
global_judgement_semaphore = asyncio.Semaphore(1)

try:
    import cv2
    HAS_CV2 = True
except Exception:
    cv2 = None
    HAS_CV2 = False

logger = logging.getLogger("smartcart.device")


def load_persisted_cart_reference(cart_id: str, reference_image_path: Optional[str] = None) -> Optional[np.ndarray]:
    """Retrieve persisted empty-cart reference image from private smartcart-evidence bucket."""
    if not HAS_CV2:
        return None
    try:
        from app.services.storage_service import storage_service
        ref_uri = reference_image_path or f"supabase://{storage_service.evidence_bucket}/cart_references/{cart_id}/reference.jpg"
        raw_bytes = storage_service.download_bytes(ref_uri)
        if raw_bytes:
            arr = np.frombuffer(raw_bytes, np.uint8)
            img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
            if img is not None and img.size > 0:
                return img
    except Exception as e:
        logger.warning(f"Failed to load persisted cart reference for {cart_id}: {e}")
    return None


def delete_persisted_cart_reference(cart_id: str, reference_image_path: Optional[str] = None) -> bool:
    """Remove any old persisted empty-cart reference image from private smartcart-evidence bucket."""
    deleted = False
    try:
        from app.services.storage_service import storage_service
        default_uri = f"supabase://{storage_service.evidence_bucket}/cart_references/{cart_id}/reference.jpg"
        for ref_uri in {u for u in (reference_image_path, default_uri) if u}:
            if storage_service.delete_object(ref_uri):
                deleted = True
    except Exception as e:
        logger.warning(f"Failed to delete old persisted cart reference for {cart_id}: {e}")
    return deleted


def save_persisted_cart_reference(cart_id: str, img_bgr: np.ndarray) -> Optional[str]:
    """Upload empty-cart reference image to private smartcart-evidence bucket (path per cart)."""
    if img_bgr is None or not HAS_CV2:
        return None
    try:
        from app.services.storage_service import storage_service
        ok, buf = cv2.imencode(".jpg", img_bgr, [cv2.IMWRITE_JPEG_QUALITY, 85])
        if not ok:
            return None
        object_path = f"cart_references/{cart_id}/reference.jpg"
        return storage_service.upload_bytes(object_path=object_path, data=buf.tobytes(), content_type="image/jpeg")
    except Exception as e:
        logger.warning(f"Failed to persist cart reference for {cart_id}: {e}")
        return None


def apply_new_cart_reference(
    db: Session,
    cart: Cart,
    img_bgr: np.ndarray,
    *,
    require_storage: bool = False,
    resolved_by_user_id: Optional[str] = None,
    resolution_note: str = "Empty-cart reference captured.",
) -> Tuple[Optional[str], Optional[CartSession], bool]:
    """
    Replace a cart's empty reference image:
    1. Delete any previous persisted reference image so old baseline frames cannot linger.
    2. Persist the new empty reference image (unless storage is unavailable and not required).
    3. Clear stale stabilization state and re-arm empty-cart check (R1) if active session has 0 items.
    Returns (new_ref_uri, active_session, storage_ok).
    """
    tracker = get_tracker(cart.id)
    old_ref_path = getattr(cart, "reference_image_path", None)

    delete_persisted_cart_reference(cart.id, old_ref_path)
    tracker.ref_background = None
    cart.reference_image_path = None

    ref_uri = save_persisted_cart_reference(cart.id, img_bgr)
    if require_storage and not ref_uri:
        return None, None, False

    tracker.ref_background = img_bgr.copy()
    tracker.last_stable_frame = None
    tracker.last_judged_frame = None
    tracker.stable_start_time = 0.0
    tracker.stable_frame_count = 0
    tracker.hand_left_time = 0.0
    tracker.hand_activity_marker = False
    tracker.hand_in_frame = False
    tracker.face_seen_start_time = 0.0

    cart.reference_image_path = ref_uri

    active_sess = db.query(CartSession).filter(
        CartSession.cart_id == cart.id,
        CartSession.status == "ACTIVE"
    ).first()
    cart.status = "ACTIVE" if active_sess else "IDLE"

    if active_sess:
        active_items_count = db.query(CartItem).filter(
            CartItem.session_id == active_sess.id,
            CartItem.status != "REMOVED"
        ).count()
        if active_items_count == 0:
            active_sess.cart_empty_verified = False
            stale_empty_alerts = db.query(Alert).filter(
                Alert.session_id == active_sess.id,
                Alert.violation_type == ViolationType.CART_NOT_EMPTY_AT_START.value,
                Alert.status == "OPEN"
            ).all()
            for al in stale_empty_alerts:
                al.status = "RESOLVED"
                al.resolved_by = resolved_by_user_id
                al.resolved_at = datetime.utcnow()
                al.resolution_notes = "Superseded by newly captured empty-cart reference."

    open_ref_alerts = db.query(Alert).filter(
        Alert.cart_id == cart.id,
        Alert.alert_type == "NEEDS_REFERENCE",
        Alert.status == "OPEN"
    ).all()
    for al in open_ref_alerts:
        al.status = "RESOLVED"
        al.resolved_by = resolved_by_user_id
        al.resolved_at = datetime.utcnow()
        al.resolution_notes = resolution_note

    return ref_uri, active_sess, True


def reload_cart_references_on_startup(db: Session) -> int:
    """Reload persisted empty-cart references from smartcart-evidence bucket into trackers on startup."""
    loaded = 0
    try:
        carts = db.query(Cart).filter(Cart.reference_image_path.isnot(None)).all()
        for c in carts:
            img = load_persisted_cart_reference(c.id, c.reference_image_path)
            if img is not None:
                get_tracker(c.id).ref_background = img
                loaded += 1
        if loaded > 0:
            logger.info(f"Reloaded {loaded} persisted empty-cart reference(s) from storage.")
    except Exception as e:
        logger.warning(f"Startup cart reference reload skipped: {e}")
    return loaded


class CartVisionTracker:
    def __init__(self, cart_id: str):
        self.cart_id = cart_id
        self.hand_in_frame: bool = False
        self.hand_left_time: float = 0.0
        self.hand_activity_marker: bool = False
        self.stable_frame_count: int = 0
        self.stable_start_time: float = 0.0
        self.last_motion_time: float = 0.0
        self.motion_start_time: float = 0.0
        self.last_judged_time: float = 0.0
        self.last_scanned_time: float = 0.0
        self.last_pending_barcode: Optional[str] = None
        self.last_pending_item_id: Optional[str] = None
        self.has_pending_items: bool = False
        self.face_seen_start_time: float = 0.0
        self.last_needs_ref_alert_time: float = 0.0
        self.last_ref_load_attempt_time: float = 0.0
        self.ref_background: Optional[np.ndarray] = load_persisted_cart_reference(cart_id)
        self.last_stable_frame: Optional[np.ndarray] = None
        self.last_judged_frame: Optional[np.ndarray] = None
        self.recent_traces: list = []

    def add_trace(self, trace: dict):
        if not trace:
            return
        self.recent_traces.insert(0, trace)
        if len(self.recent_traces) > 20:
            self.recent_traces = self.recent_traces[:20]

cart_trackers: Dict[str, CartVisionTracker] = {}
_last_admin_frame_push: Dict[str, float] = {}


async def _push_admin_live_frame(cart_id: str, frame_data: Optional[str], is_reference: bool = False) -> None:
    """Push live camera preview frames directly over /ws/admin so Live Feed updates without DB polling lag."""
    if not frame_data or not ws_manager.admin_connections:
        return
    now_push = time.time()
    if now_push - _last_admin_frame_push.get(cart_id, 0.0) < 0.2:
        return
    _last_admin_frame_push[cart_id] = now_push
    await ws_manager.broadcast_to_admin("CART_CAMERA_FRAME", {
        "cart_id": cart_id,
        "has_frame": True,
        "frame_data": frame_data,
        "captured_at": datetime.utcnow().isoformat(),
        "is_reference": is_reference,
        "frames_per_minute": get_frames_per_minute(cart_id),
    })

def get_tracker(cart_id: str) -> CartVisionTracker:
    if cart_id not in cart_trackers:
        cart_trackers[cart_id] = CartVisionTracker(cart_id)
    return cart_trackers[cart_id]

def mask_face_regions(img_bgr, face_boxes: list):
    """
    Blurs detected face bounding boxes on the frame before embedding extraction.
    Ensures human face features are heavily obscured while preserving surrounding packaging texture.
    Never stores or persists the unmasked image.
    """
    if img_bgr is None or not face_boxes:
        return img_bgr
    import cv2
    h, w = img_bgr.shape[:2]
    masked = img_bgr.copy()
    for fb in face_boxes:
        bx = int(max(0, fb.get("x", 0) * w))
        by = int(max(0, fb.get("y", 0) * h))
        bw = int(min(w - bx, fb.get("width", 0) * w))
        bh = int(min(h - by, fb.get("height", 0) * h))
        if bw > 2 and bh > 2:
            sub = masked[by:by+bh, bx:bx+bw]
            ksize = max(15, (min(bw, bh) // 2) * 2 + 1)
            blurred = cv2.GaussianBlur(sub, (ksize, ksize), 30)
            masked[by:by+bh, bx:bx+bw] = blurred
    return masked


def _run_sync_judgement(
    cart_id: str,
    cart_number: str,
    session_id: str,
    img_bgr: np.ndarray,
    ref_background: Optional[np.ndarray],
    hand_was_present: bool,
    motion_sec: float,
    now: float,
    time_since_scan: float,
    grace_period: float,
    db_bind: Any = None,
) -> dict:
    """Worker thread function executing heavy vision inference and verification.

    Performs:
      - Memory profiling and bounds tracking (RSS MB peak)
      - Database schema readiness check before writing migration columns (R8)
      - Contour / difference object detection
      - PIL preprocessing and ONNX INT8 CLIP feature extraction
      - Vector store cosine similarity lookup
      - Hungarian bipartite state matching (R4)
      - Evidence snapshot generation and disk write
      - DB status updates and transaction commit
    """
    import psutil
    import gc
    proc = psutil.Process()
    try:
        rss_start = proc.memory_info().rss / (1024 * 1024)
        record_judgement_memory(rss_start, active=True)
    except Exception:
        pass

    db = Session(bind=db_bind) if db_bind is not None else SessionLocal()
    broadcasts = []
    websocket_messages = []
    trace_data = None
    item_verified = False

    try:
        # 1. Schema readiness guard (R8)
        schema_ok, schema_msg = CartStateMachine.check_schema_readiness(db)
        if not schema_ok:
            logger.warning(f"[{cart_number}] Judging paused: {schema_msg}")
            return {
                "status": "SCHEMA_ERROR",
                "message": schema_msg,
                "broadcasts": [],
                "websocket_messages": [{
                    "type": "frame_ack",
                    "status": "SCHEMA_MIGRATION_PAUSED",
                    "message": schema_msg
                }],
                "trace_data": None
            }

        active_session = db.query(CartSession).filter(CartSession.id == session_id).first()
        if not active_session:
            return {"status": "NO_SESSION", "broadcasts": [], "websocket_messages": [], "trace_data": None}

        verified_items = db.query(CartItem).join(CartItem.product).filter(
            CartItem.session_id == active_session.id,
            CartItem.status.in_(["VERIFIED", "REMOVING"])
        ).all()

        stored_items: list[StoredItemSnapshot] = []
        for itm in verified_items:
            emb = json.loads(itm.crop_embedding) if itm.crop_embedding else None
            box_dict = json.loads(itm.bounding_box) if itm.bounding_box else {}
            box = BoundingBox.from_dict(box_dict) if box_dict else BoundingBox(0, 0, 0, 0)
            if emb:
                stored_items.append(StoredItemSnapshot(
                    item_id=itm.id,
                    product_id=itm.product_id,
                    product_name=itm.product.name,
                    barcode=itm.product.barcode,
                    crop_embedding=emb,
                    bounding_box=box,
                    last_known_crop_path=itm.last_known_crop_path,
                    verified_at=itm.verified_at.isoformat() if itm.verified_at else ""
                ))

        pending_item = db.query(CartItem).join(CartItem.product).filter(
            CartItem.session_id == active_session.id,
            or_(
                CartItem.status == "PENDING",
                and_(CartItem.status == "WARNING", CartItem.warning_reason.in_(["REPOSITION", "MISMATCH"])),
            ),
            CartItem.staff_approved.is_(False)
        ).order_by(CartItem.scanned_at.desc()).first()

        has_pending = pending_item is not None

        # 2. Detect ALL objects
        h_frame, w_frame = img_bgr.shape[:2]
        detected_boxes = object_detector.detect_all_objects(ref_background, img_bgr)
        if not detected_boxes:
            mb = object_detector.compute_motion_box(ref_background, img_bgr)
            if mb:
                detected_boxes = [mb]

        detected_regions: list[DetectedRegion] = []
        for idx, dbox in enumerate(detected_boxes):
            x1, y1, x2, y2 = dbox
            norm_box = BoundingBox(
                x=round(x1 / w_frame, 4),
                y=round(y1 / h_frame, 4),
                width=round((x2 - x1) / w_frame, 4),
                height=round((y2 - y1) / h_frame, 4)
            )
            try:
                crop_pil = object_detector.crop_object(img_bgr, dbox)
                preprocessed_crop = preprocess_product_image_for_embedding(crop_pil)
                reg_emb = feature_extractor.get_embedding(preprocessed_crop)
                # Free cropped memory immediately to minimize peak RSS
                del crop_pil, preprocessed_crop
            except Exception as emb_err:
                logger.warning(f"[{cart_number}] Skipping region {dbox} embedding extraction error: {emb_err}")
                continue
            detected_regions.append(DetectedRegion(
                region_id=f"reg_{idx}_{int(now * 1000)}",
                bounding_box=norm_box,
                embedding=reg_emb,
                confidence=1.0,
            ))

        # 3. State Machine Multi-Object Matching (R4)
        th_high, th_low, min_margin = CartStateMachine.get_active_thresholds(db)
        full_match = CartStateMachine.run_full_match(
            stored_items=stored_items,
            detected_regions=detected_regions,
            has_pending_item=has_pending,
            hand_activity_occurred=hand_was_present,
            unstable_motion_seconds=motion_sec,
            threshold_low=th_low
        )

        # Reject swapped pairs where a different catalog product clearly beats the stored item snapshot
        if not has_pending and not full_match.requires_staff_check and full_match.matched_pairs:
            kept_pairs = []
            for stored_snap, det_reg, sim in full_match.matched_pairs:
                swapped = False
                if sim < th_high:
                    nearest_swap = VectorStoreMatcher.find_nearest_product(db, det_reg.embedding, top_k=2)
                    for cand in nearest_swap:
                        c_sim = float(cand.get("similarity", 0.0))
                        if (
                            cand.get("barcode") != stored_snap.barcode
                            and c_sim >= th_low
                            and (c_sim - sim) >= min_margin
                        ):
                            swapped = True
                            break
                if swapped:
                    full_match.unmatched_items.append(stored_snap)
                    full_match.unmatched_objects.append(det_reg)
                else:
                    kept_pairs.append((stored_snap, det_reg, sim))
            full_match.matched_pairs = kept_pairs

        expanded_touching_item_ids: set[str] = set()
        if (
            not has_pending
            and not full_match.requires_staff_check
            and ref_background is not None
            and not full_match.unmatched_objects
            and len(full_match.matched_pairs) > 0
        ):
            for stored_snap, det_reg, _ in full_match.matched_pairs:
                extra_px = object_detector.extract_expanded_extra_box(
                    ref_bgr=ref_background,
                    curr_bgr=img_bgr,
                    stored_box=(
                        stored_snap.bounding_box.x,
                        stored_snap.bounding_box.y,
                        stored_snap.bounding_box.width,
                        stored_snap.bounding_box.height,
                    ),
                    det_box=(
                        det_reg.bounding_box.x,
                        det_reg.bounding_box.y,
                        det_reg.bounding_box.width,
                        det_reg.bounding_box.height,
                    ),
                )
                if extra_px:
                    ex1, ey1, ex2, ey2 = extra_px
                    try:
                        extra_crop = object_detector.crop_object(img_bgr, extra_px)
                        extra_prep = preprocess_product_image_for_embedding(extra_crop)
                        extra_emb = feature_extractor.get_embedding(extra_prep)
                        del extra_crop, extra_prep
                        extra_reg = DetectedRegion(
                            region_id=f"touch_{stored_snap.item_id}_{int(now * 1000)}",
                            bounding_box=BoundingBox(
                                x=round(ex1 / w_frame, 4),
                                y=round(ey1 / h_frame, 4),
                                width=round((ex2 - ex1) / w_frame, 4),
                                height=round((ey2 - ey1) / h_frame, 4),
                            ),
                            embedding=extra_emb,
                            confidence=1.0,
                        )
                        full_match.unmatched_objects.append(extra_reg)
                        expanded_touching_item_ids.add(stored_snap.item_id)
                        logger.warning(
                            f"[{cart_number}] Detected expanded touching object on '{stored_snap.product_name}' "
                            f"(stored={stored_snap.bounding_box.to_dict()}, merged={det_reg.bounding_box.to_dict()})"
                        )
                    except Exception as exp_err:
                        logger.warning(f"[{cart_number}] Expanded crop extraction failed: {exp_err}")

        for stored_snap, det_reg, _sim in full_match.matched_pairs:
            if stored_snap.item_id in expanded_touching_item_ids:
                continue
            for itm in verified_items:
                if itm.id == stored_snap.item_id:
                    itm.bounding_box = json.dumps(det_reg.bounding_box.to_dict())

        # Fallback: match returned VERIFIED items placed back at a different angle/orientation
        # using their multi-angle 360-degree catalog ProductEmbeddings before raising removal/unscanned alerts.
        rematched_item_ids: set[str] = set()
        if not full_match.requires_staff_check and full_match.unmatched_items and full_match.unmatched_objects:
            verified_by_id = {i.id: i for i in verified_items if i.status == "VERIFIED"}
            candidate_triples = []
            for stored_snap in full_match.unmatched_items:
                if stored_snap.item_id not in verified_by_id:
                    continue
                for det_reg in full_match.unmatched_objects:
                    _, sim_cat = VectorStoreMatcher.verify_claimed_barcode(
                        db, stored_snap.barcode, det_reg.embedding, high_threshold=th_low
                    )
                    if sim_cat < th_low:
                        continue
                    beaten_by_other = False
                    nearest_cat = VectorStoreMatcher.find_nearest_product(db, det_reg.embedding, top_k=2)
                    for cand in nearest_cat:
                        c_sim = float(cand.get("similarity", 0.0))
                        if (
                            cand.get("barcode") != stored_snap.barcode
                            and c_sim >= th_low
                            and (c_sim - sim_cat) >= min_margin
                        ):
                            beaten_by_other = True
                            break
                    if not beaten_by_other:
                        candidate_triples.append((float(sim_cat), stored_snap, det_reg))

            candidate_triples.sort(key=lambda t: t[0], reverse=True)
            matched_region_ids: set[str] = set()
            for sim_cat, stored_snap, det_reg in candidate_triples:
                if stored_snap.item_id in rematched_item_ids or det_reg.region_id in matched_region_ids:
                    continue
                rematched_item_ids.add(stored_snap.item_id)
                matched_region_ids.add(det_reg.region_id)
                full_match.matched_pairs.append((stored_snap, det_reg, sim_cat))
                itm_obj = verified_by_id.get(stored_snap.item_id)
                if itm_obj is not None:
                    itm_obj.crop_embedding = json.dumps(det_reg.embedding)
                    itm_obj.bounding_box = json.dumps(det_reg.bounding_box.to_dict())

            if rematched_item_ids:
                full_match.unmatched_items = [
                    s for s in full_match.unmatched_items if s.item_id not in rematched_item_ids
                ]
                full_match.unmatched_objects = [
                    r for r in full_match.unmatched_objects if r.region_id not in matched_region_ids
                ]

        db.commit()

        if full_match.requires_staff_check:
            al = Alert(
                session_id=active_session.id,
                cart_id=cart_id,
                alert_type="NEEDS_STAFF_CHECK",
                message=full_match.staff_reason or "Staff check required.",
                severity="MEDIUM",
                status="OPEN"
            )
            db.add(al)
            db.commit()
            websocket_messages.append({
                "type": "verification_result",
                "action": "ESCALATE_ADMIN_REVIEW",
                "message": full_match.staff_reason
            })
            return {
                "status": "STAFF_CHECK",
                "broadcasts": broadcasts,
                "websocket_messages": websocket_messages,
                "trace_data": None
            }

        # 4. Handle Unmatched Items (Removal Events - R4.b, R5, R7)
        confirmed_removing_ids: set[str] = set()
        for missing_snap in full_match.unmatched_items:
            matched_itm = next((i for i in verified_items if i.id == missing_snap.item_id), None)
            if matched_itm and matched_itm.status == "REMOVING":
                confirmed = CartStateMachine.confirm_removal(
                    db, matched_itm, stored_items, detected_regions, threshold_low=th_low
                )
                if confirmed:
                    confirmed_removing_ids.add(matched_itm.id)
                    broadcasts.append({
                        "channel": "cart",
                        "event": "ITEM_REMOVED",
                        "data": {
                            "item_id": matched_itm.id,
                            "product_name": matched_itm.product.name,
                            "barcode": matched_itm.product.barcode,
                            "status": "REMOVED",
                            "subtotal": active_session.subtotal_amount,
                            "total": active_session.total_amount,
                            "message": f"'{matched_itm.product.name}' removed from cart."
                        }
                    })
                    websocket_messages.append({
                        "type": "verification_result",
                        "action": "ITEM_REMOVED",
                        "product_name": matched_itm.product.name,
                        "status": "REMOVED"
                    })
                else:
                    websocket_messages.append({
                        "type": "verification_result",
                        "action": "REMOVAL_STILL_IN_CART",
                        "product_name": matched_itm.product.name,
                        "status": "REMOVING",
                        "message": f"We still see '{matched_itm.product.name}' in the cart. Please take it out."
                    })
            elif matched_itm and matched_itm.status == "VERIFIED" and not has_pending:
                missing_item, missing_conf, top_cands = CartStateMachine.identify_missing_item(
                    stored_items=stored_items,
                    detected_regions=detected_regions,
                    threshold_low=th_low
                )
                ev_url = object_detector.save_evidence_snapshot(img_bgr, status="UNAUTHORIZED_REMOVE")
                alert_msg = f"This item appears to have been removed: {missing_snap.product_name}"
                v_alert = CartStateMachine.record_violation(
                    db=db,
                    session_id=active_session.id,
                    cart_id=cart_id,
                    violation_type=ViolationType.UNAUTHORIZED_REMOVE,
                    message=alert_msg,
                    evidence_path=ev_url,
                    item_id=missing_snap.item_id
                )
                if v_alert and missing_conf < th_low and top_cands:
                    from app.models.alert import ReviewCase
                    existing_case = db.query(ReviewCase).filter(ReviewCase.alert_id == v_alert.id).first()
                    if not existing_case:
                        rc = ReviewCase(
                            alert_id=v_alert.id,
                            cart_id=cart_id,
                            confidence=missing_conf,
                            evidence_image_url=ev_url or (missing_snap.last_known_crop_path or ""),
                            top_candidates_json=json.dumps([{
                                "item_id": c["item_id"],
                                "product_name": c["product_name"],
                                "missing_confidence": c["missing_confidence"]
                            } for c in top_cands]),
                            status="PENDING"
                        )
                        db.add(rc)
                        db.commit()

                if v_alert:
                    broadcasts.append({
                        "channel": "admin",
                        "event": "NEW_INCIDENT_ALERT",
                        "data": {
                            "id": v_alert.id,
                            "cart_id": cart_id,
                            "cart_number": cart_number,
                            "session_id": active_session.id,
                            "alert_type": "UNAUTHORIZED_REMOVE",
                            "violation_type": "UNAUTHORIZED_REMOVE",
                            "severity": "HIGH",
                            "message": alert_msg,
                            "item_id": missing_snap.item_id,
                            "product_name": missing_snap.product_name,
                            "confidence": missing_conf,
                            "last_known_image": missing_snap.last_known_crop_path,
                            "evidence_snapshot_url": ev_url,
                            "requires_staff_review": missing_conf < th_low,
                            "top_candidates": top_cands if missing_conf < th_low else None,
                            "created_at": v_alert.created_at.isoformat()
                        }
                    })

                broadcasts.append({
                    "channel": "cart",
                    "event": "ITEM_REMOVAL_DETECTED",
                    "data": {
                        "message": alert_msg,
                        "item_id": missing_snap.item_id,
                        "product_name": missing_snap.product_name,
                        "confidence": missing_conf,
                        "last_known_image": missing_snap.last_known_crop_path,
                        "current_evidence": ev_url,
                        "top_candidates": top_cands if missing_conf < th_low else None
                    }
                })
                websocket_messages.append({
                    "type": "verification_result",
                    "action": "UNAUTHORIZED_REMOVE_DETECTED",
                    "product_name": missing_snap.product_name,
                    "confidence": missing_conf
                })

        # Handle REMOVING items that lacked a stored crop_embedding (e.g. staff-approved items)
        for itm in verified_items:
            if (
                itm.status == "REMOVING"
                and itm.id not in confirmed_removing_ids
                and not itm.crop_embedding
                and len(detected_regions) < len(verified_items)
            ):
                if CartStateMachine.confirm_removal(db, itm, stored_items, detected_regions, threshold_low=th_low):
                    confirmed_removing_ids.add(itm.id)
                    broadcasts.append({
                        "channel": "cart",
                        "event": "ITEM_REMOVED",
                        "data": {
                            "item_id": itm.id,
                            "product_name": itm.product.name,
                            "barcode": itm.product.barcode,
                            "status": "REMOVED",
                            "subtotal": active_session.subtotal_amount,
                            "total": active_session.total_amount,
                            "message": f"'{itm.product.name}' removed from cart."
                        }
                    })
                    websocket_messages.append({
                        "type": "verification_result",
                        "action": "ITEM_REMOVED",
                        "product_name": itm.product.name,
                        "status": "REMOVED"
                    })

        # 5. R8: Automatic clearance per condition + full match
        def _resolve_alert_and_broadcast(ov: Alert, reason: str):
            ov.status = "RESOLVED"
            ov.resolved_at = datetime.utcnow()
            ov.resolution_notes = reason
            broadcasts.append({
                "channel": "cart",
                "event": "ALERT_CLEARED",
                "data": {
                    "alert_id": ov.id,
                    "alert_type": ov.alert_type,
                    "violation_type": ov.violation_type,
                    "message": reason,
                }
            })
            broadcasts.append({
                "channel": "admin",
                "event": "ALERT_RESOLVED",
                "data": {
                    "alert_id": ov.id,
                    "cart_id": cart_id,
                    "status": "RESOLVED",
                    "reason": reason,
                }
            })

        # 5a. If NO unmatched objects exist in the cart, any open UNSCANNED_ITEM / UNSCANNED_ADD warning MUST clear immediately
        #     (even if another item is PENDING placement or missing). Also remove any placeholder WARNING_UNSCANNED items.
        if not full_match.unmatched_objects:
            unscanned_alerts = (
                db.query(Alert)
                .filter(
                    Alert.session_id == active_session.id,
                    Alert.status == "OPEN",
                    (
                        Alert.violation_type.in_([
                            ViolationType.UNSCANNED_ADD.value,
                            ViolationType.CART_NOT_EMPTY_AT_START.value,
                        ])
                        | Alert.alert_type.in_(["UNSCANNED_ITEM", "UNSCANNED_ADD", "CART_NOT_EMPTY_AT_START"])
                    ),
                )
                .all()
            )
            placeholder_unscanned = (
                db.query(CartItem)
                .filter(
                    CartItem.session_id == active_session.id,
                    CartItem.status == "WARNING_UNSCANNED",
                )
                .all()
            )
            if unscanned_alerts or placeholder_unscanned:
                for ov in unscanned_alerts:
                    _resolve_alert_and_broadcast(ov, "Auto-cleared: unscanned item removed from cart.")
                for pi in placeholder_unscanned:
                    db.delete(pi)
                db.commit()

        # 5b. Clear open UNAUTHORIZED_REMOVE alerts per returned item (or all if zero unmatched items remain)
        missing_item_ids = {s.item_id for s in full_match.unmatched_items}
        removal_alerts_q = db.query(Alert).filter(
            Alert.session_id == active_session.id,
            Alert.status == "OPEN",
            or_(
                Alert.violation_type == ViolationType.UNAUTHORIZED_REMOVE.value,
                Alert.alert_type.in_(["UNAUTHORIZED_REMOVE", "REMOVAL_WITHOUT_RESCAN"]),
            ),
        )
        if missing_item_ids:
            removal_alerts_q = removal_alerts_q.filter(
                Alert.item_id.isnot(None),
                ~Alert.item_id.in_(missing_item_ids),
            )
        removal_alerts = removal_alerts_q.all()
        if removal_alerts:
            from app.models.alert import ReviewCase
            for ov in removal_alerts:
                _resolve_alert_and_broadcast(ov, "Auto-cleared: item returned to cart.")
                pending_rcs = db.query(ReviewCase).filter(
                    ReviewCase.alert_id == ov.id,
                    ReviewCase.status == "PENDING",
                ).all()
                for rc in pending_rcs:
                    rc.status = "RESOLVED"
                    rc.resolution_notes = "Auto-cleared: item returned to cart."
                    rc.resolved_at = datetime.utcnow()
            db.commit()

        # 5c. Full match auto-clearance for any remaining mismatch / staff-check / violation alerts
        if not full_match.unmatched_items and not full_match.unmatched_objects and not has_pending:
            open_violations = (
                db.query(Alert)
                .filter(
                    Alert.session_id == active_session.id,
                    Alert.status == "OPEN",
                    (
                        Alert.violation_type.in_([
                            ViolationType.UNSCANNED_ADD.value,
                            ViolationType.UNAUTHORIZED_REMOVE.value,
                            ViolationType.WRONG_ITEM_PLACED.value,
                            ViolationType.WRONG_ITEM_REMOVED.value,
                            ViolationType.CART_NOT_EMPTY_AT_START.value,
                        ])
                        | Alert.alert_type.in_([
                            "NEEDS_STAFF_CHECK",
                            "UNAUTHORIZED_REMOVE",
                            "REMOVAL_WITHOUT_RESCAN",
                            "UNSCANNED_ITEM",
                            "UNSCANNED_ADD",
                            "WRONG_ITEM_PLACED",
                            "WRONG_ITEM_REMOVED",
                            "CART_NOT_EMPTY_AT_START",
                        ])
                    ),
                )
                .all()
            )
            if open_violations:
                for ov in open_violations:
                    _resolve_alert_and_broadcast(ov, "Auto-cleared: cart items match scanned list over stable frame")
                db.commit()

        # 6. Handle Unmatched Objects (Add Events - R3 & R4.a)
        if full_match.unmatched_objects:
            if pending_item:
                target_barcode = pending_item.product.barcode
                best_region = full_match.unmatched_objects[0]
                best_scanned_score = -1.0
                best_runner_up_score = 0.0
                best_runner_up_name = None
                region_nearest_cache: Dict[int, list] = {}

                for cand_region in full_match.unmatched_objects:
                    nearest_prods = VectorStoreMatcher.find_nearest_product(db, cand_region.embedding, top_k=5)
                    region_nearest_cache[id(cand_region)] = nearest_prods
                    cand_scanned = 0.0
                    cand_runner_up = 0.0
                    cand_runner_name = None
                    found_in_nearest = False
                    for cand in nearest_prods:
                        if cand.get("barcode") == target_barcode:
                            found_in_nearest = True
                            cand_scanned = max(cand_scanned, float(cand.get("similarity", 0.0)))
                        else:
                            if float(cand.get("similarity", 0.0)) > cand_runner_up:
                                cand_runner_up = float(cand.get("similarity", 0.0))
                                cand_runner_name = cand.get("product_name")
                    # Exact claimed-barcode lookup only when top_k=5 missed the scanned barcode
                    if not found_in_nearest:
                        _, sim_exact = VectorStoreMatcher.verify_claimed_barcode(
                            db, target_barcode, cand_region.embedding
                        )
                        cand_scanned = max(cand_scanned, float(sim_exact))
                    if cand_scanned > best_scanned_score:
                        best_scanned_score = cand_scanned
                        best_runner_up_score = cand_runner_up
                        best_runner_up_name = cand_runner_name
                        best_region = cand_region

                target_region = best_region
                other_unmatched_regions = [r for r in full_match.unmatched_objects if r is not target_region]
                scanned_score = max(0.0, best_scanned_score)
                runner_up_score = best_runner_up_score
                runner_up_name = best_runner_up_name

                outcome, reason_text, margin = CartStateMachine.evaluate_placement(
                    scanned_product_score=scanned_score,
                    runner_up_score=runner_up_score,
                    runner_up_product_name=runner_up_name,
                    threshold_high=th_high,
                    threshold_low=th_low,
                    min_margin=min_margin,
                    face_detected=False
                )

                norm_b = target_region.bounding_box
                pixel_box = (
                    int(norm_b.x * w_frame),
                    int(norm_b.y * h_frame),
                    int((norm_b.x + norm_b.width) * w_frame),
                    int((norm_b.y + norm_b.height) * h_frame)
                )
                evidence_url = object_detector.save_evidence_snapshot(
                    image_bgr=img_bgr,
                    box=pixel_box,
                    label=f"{pending_item.product.name} ({scanned_score * 100:.1f}%)",
                    status="SUCCESS" if outcome == DecisionOutcome.VERIFIED else "UNCERTAIN"
                )

                if outcome == DecisionOutcome.VERIFIED:
                    item_verified = True
                    CartStateMachine.create_item_snapshot(
                        item=pending_item,
                        crop_embedding=target_region.embedding,
                        box=target_region.bounding_box,
                        crop_path=evidence_url
                    )
                    pending_item.status = "VERIFIED"
                    pending_item.warning_reason = None
                    pending_item.verified_at = datetime.utcnow()
                    pending_item.confidence_score = scanned_score
                    pending_item.verification_evidence_url = evidence_url
                    SessionService.recalculate_session_totals(db, active_session)

                    # Auto-clear open alerts
                    open_alerts = db.query(Alert).filter(
                        Alert.session_id == active_session.id,
                        (Alert.alert_type.in_(["UNSCANNED_ITEM", "NEEDS_STAFF_CHECK", "FACE_IN_PACKAGING_WITHHELD", "MISMATCH_ITEM"])) |
                        (Alert.violation_type.in_([ViolationType.UNSCANNED_ADD.value, ViolationType.WRONG_ITEM_REMOVED.value, ViolationType.WRONG_ITEM_PLACED.value])),
                        Alert.status == "OPEN"
                    ).all()
                    for al in open_alerts:
                        al.status = "RESOLVED"
                        al.resolution_notes = f"Auto-cleared: item verified as '{pending_item.product.name}'."
                        al.resolved_at = datetime.utcnow()
                        broadcasts.append({
                            "channel": "cart",
                            "event": "ALERT_CLEARED",
                            "data": {
                                "alert_id": al.id,
                                "alert_type": al.alert_type,
                                "item_id": pending_item.id,
                                "message": f"Alert cleared: item verified as '{pending_item.product.name}'."
                            }
                        })
                        broadcasts.append({
                            "channel": "admin",
                            "event": "ALERT_RESOLVED",
                            "data": {
                                "alert_id": al.id,
                                "cart_id": cart_id,
                                "status": "RESOLVED",
                                "reason": f"Auto-cleared: item verified as '{pending_item.product.name}'"
                            }
                        })
                    db.commit()

                    websocket_messages.append({
                        "type": "verification_result",
                        "action": "ITEM_VERIFIED",
                        "product_name": pending_item.product.name,
                        "barcode": target_barcode,
                        "confidence": scanned_score,
                        "evidence_url": evidence_url
                    })
                    broadcasts.append({
                        "channel": "cart",
                        "event": "ITEM_VERIFIED",
                        "data": {
                            "item_id": pending_item.id,
                            "product_name": pending_item.product.name,
                            "barcode": target_barcode,
                            "confidence": scanned_score,
                            "evidence_url": evidence_url,
                            "status": "VERIFIED",
                            "subtotal": active_session.subtotal_amount,
                            "total": active_session.total_amount
                        }
                    })

                elif outcome == DecisionOutcome.REPOSITION:
                    pending_item.status = "WARNING"
                    pending_item.warning_reason = "REPOSITION"
                    pending_item.confidence_score = scanned_score
                    pending_item.verification_evidence_url = evidence_url
                    db.commit()
                    broadcasts.append({
                        "channel": "cart",
                        "event": "ITEM_WARNING",
                        "data": {
                            "item_id": pending_item.id,
                            "product_name": pending_item.product.name,
                            "barcode": target_barcode,
                            "status": "WARNING",
                            "reason": "REPOSITION",
                            "message": reason_text
                        }
                    })
                    websocket_messages.append({
                        "type": "verification_result",
                        "action": "UNCERTAIN_REPOSITION",
                        "product_name": pending_item.product.name,
                        "confidence": scanned_score,
                        "message": reason_text
                    })

                elif outcome == DecisionOutcome.WRONG_ITEM:
                    mismatch_msg = (
                        f"Wrong item placed for '{pending_item.product.name}'"
                        + (f" (detected '{runner_up_name}')" if runner_up_name else "")
                        + ". Please remove the item from cart."
                    )
                    pending_item.status = "WARNING"
                    pending_item.warning_reason = "MISMATCH"
                    pending_item.confidence_score = scanned_score
                    pending_item.verification_evidence_url = evidence_url
                    db.commit()
                    w_alert = CartStateMachine.record_violation(
                        db=db,
                        session_id=active_session.id,
                        cart_id=cart_id,
                        violation_type=ViolationType.WRONG_ITEM_PLACED,
                        message=mismatch_msg,
                        evidence_path=evidence_url,
                        item_id=pending_item.id
                    )
                    if w_alert:
                        broadcasts.append({
                            "channel": "admin",
                            "event": "NEW_INCIDENT_ALERT",
                            "data": {
                                "id": w_alert.id,
                                "cart_id": cart_id,
                                "cart_number": cart_number,
                                "session_id": active_session.id,
                                "alert_type": "WRONG_ITEM_PLACED",
                                "violation_type": "WRONG_ITEM_PLACED",
                                "severity": "HIGH",
                                "message": mismatch_msg,
                                "evidence_snapshot_url": evidence_url,
                                "item_id": pending_item.id,
                                "product_name": pending_item.product.name,
                                "created_at": w_alert.created_at.isoformat()
                            }
                        })
                    broadcasts.append({
                        "channel": "cart",
                        "event": "ITEM_WARNING",
                        "data": {
                            "item_id": pending_item.id,
                            "product_name": pending_item.product.name,
                            "barcode": target_barcode,
                            "status": "WARNING",
                            "reason": "MISMATCH",
                            "detected_as": runner_up_name,
                            "message": mismatch_msg
                        }
                    })
                    websocket_messages.append({
                        "type": "verification_result",
                        "action": "ITEM_MISMATCH",
                        "scanned_barcode": target_barcode,
                        "detected_as": runner_up_name,
                        "confidence": scanned_score
                    })

                else:  # REVIEW
                    pending_item.status = "NEEDS_STAFF_CHECK"
                    pending_item.warning_reason = "LOW_CONFIDENCE"
                    pending_item.confidence_score = scanned_score
                    pending_item.verification_evidence_url = evidence_url
                    db.commit()
                    al = Alert(
                        session_id=active_session.id,
                        cart_id=cart_id,
                        item_id=pending_item.id,
                        alert_type="NEEDS_STAFF_CHECK",
                        message=reason_text,
                        severity="MEDIUM",
                        status="OPEN",
                        evidence_path=evidence_url
                    )
                    db.add(al)
                    db.commit()
                    broadcasts.append({
                        "channel": "cart",
                        "event": "ITEM_WARNING",
                        "data": {
                            "item_id": pending_item.id,
                            "product_name": pending_item.product.name,
                            "barcode": target_barcode,
                            "status": "NEEDS_STAFF_CHECK",
                            "reason": "LOW_CONFIDENCE",
                            "message": reason_text
                        }
                    })
                    websocket_messages.append({
                        "type": "verification_result",
                        "action": "ESCALATE_ADMIN_REVIEW",
                        "product_name": pending_item.product.name,
                        "confidence": scanned_score
                    })

                trace_data = {
                    "id": str(uuid.uuid4()),
                    "cart_id": cart_id,
                    "cart_number": cart_number,
                    "session_id": active_session.id,
                    "item_id": pending_item.id if pending_item else None,
                    "pending_items": [{"id": pending_item.id, "barcode": target_barcode, "product_name": pending_item.product.name}] if pending_item else [],
                    "unscanned_alert_reason": f"N/A (Pending item evaluated: {pending_item.product.name} [{target_barcode}])" if pending_item else None,
                    "timestamp": datetime.utcnow().isoformat(),
                    "frame_received_time": datetime.utcnow().isoformat(),
                    "camera_online": True,
                    "empty_reference_present": ref_background is not None,
                    "hand_present": False,
                    "face_present": False,
                    "frame_stable": True,
                    "score_scanned": scanned_score,
                    "scanned_product_name": pending_item.product.name if pending_item else None,
                    "scanned_barcode": target_barcode if pending_item else None,
                    "decision": outcome.value if hasattr(outcome, "value") else str(outcome),
                    "reason_text": reason_text,
                    "evidence_url": evidence_url,
                    "sent_to_shopper": True,
                }

                # If extra unmatched objects were also placed alongside the single scanned item, flag UNSCANNED_ADD
                if other_unmatched_regions:
                    extra_region = other_unmatched_regions[0]
                    eb = extra_region.bounding_box
                    extra_box = (
                        int(eb.x * w_frame),
                        int(eb.y * h_frame),
                        int((eb.x + eb.width) * w_frame),
                        int((eb.y + eb.height) * h_frame),
                    )
                    extra_ev = object_detector.save_evidence_snapshot(
                        image_bgr=img_bgr,
                        box=extra_box,
                        status="UNSCANNED_ADD",
                    )
                    nearest_extra = region_nearest_cache.get(id(extra_region))
                    if nearest_extra is None:
                        nearest_extra = VectorStoreMatcher.find_nearest_product(db, extra_region.embedding, top_k=1)
                    extra_name = nearest_extra[0]["product_name"] if nearest_extra else "Unscanned item"
                    u_extra = CartStateMachine.record_violation(
                        db=db,
                        session_id=active_session.id,
                        cart_id=cart_id,
                        violation_type=ViolationType.UNSCANNED_ADD,
                        message=f"Unscanned item placed in cart: {extra_name}",
                        evidence_path=extra_ev,
                    )
                    if u_extra:
                        broadcasts.append({
                            "channel": "admin",
                            "event": "NEW_INCIDENT_ALERT",
                            "data": {
                                "id": u_extra.id,
                                "cart_id": cart_id,
                                "cart_number": cart_number,
                                "session_id": active_session.id,
                                "alert_type": "UNSCANNED_ITEM",
                                "violation_type": "UNSCANNED_ADD",
                                "severity": "HIGH",
                                "message": f"Unscanned item placed in cart: {extra_name}",
                                "evidence_snapshot_url": extra_ev,
                                "created_at": u_extra.created_at.isoformat(),
                            },
                        })
                    broadcasts.append({
                        "channel": "cart",
                        "event": "UNSCANNED_ITEM_DETECTED",
                        "data": {
                            "message": "We noticed an item that wasn't scanned. Please scan its barcode.",
                            "detected_name": extra_name,
                        },
                    })

            else:
                # No pending item: grace check (never suppress when a verified item also disappeared / swapped)
                if time_since_scan < grace_period and not full_match.unmatched_items:
                    websocket_messages.append({
                        "type": "vision_status",
                        "status": "AWAITING_PLACEMENT",
                        "message": f"Grace period active ({time_since_scan:.1f}s / {grace_period:.1f}s). Waiting for scanned item placement."
                    })
                    return {
                        "status": "GRACE_ACTIVE",
                        "broadcasts": broadcasts,
                        "websocket_messages": websocket_messages,
                        "trace_data": None
                    }

                target_region = full_match.unmatched_objects[0]
                norm_b = target_region.bounding_box
                pixel_box = (
                    int(norm_b.x * w_frame),
                    int(norm_b.y * h_frame),
                    int((norm_b.x + norm_b.width) * w_frame),
                    int((norm_b.y + norm_b.height) * h_frame)
                )
                ev_url = object_detector.save_evidence_snapshot(
                    image_bgr=img_bgr,
                    box=pixel_box,
                    status="UNSCANNED_ADD"
                )
                nearest = VectorStoreMatcher.find_nearest_product(db, target_region.embedding, top_k=1)
                pred_name = nearest[0]["product_name"] if nearest else "Unscanned item"

                u_alert = CartStateMachine.record_violation(
                    db=db,
                    session_id=active_session.id,
                    cart_id=cart_id,
                    violation_type=ViolationType.UNSCANNED_ADD,
                    message=f"Unscanned item placed in cart: {pred_name}",
                    evidence_path=ev_url
                )
                if u_alert:
                    broadcasts.append({
                        "channel": "admin",
                        "event": "NEW_INCIDENT_ALERT",
                        "data": {
                            "id": u_alert.id,
                            "cart_id": cart_id,
                            "cart_number": cart_number,
                            "session_id": active_session.id,
                            "alert_type": "UNSCANNED_ITEM",
                            "violation_type": "UNSCANNED_ADD",
                            "severity": "HIGH",
                            "message": f"Unscanned item placed in cart: {pred_name}",
                            "evidence_snapshot_url": ev_url,
                            "created_at": u_alert.created_at.isoformat()
                        }
                    })
                broadcasts.append({
                    "channel": "cart",
                    "event": "UNSCANNED_ITEM_DETECTED",
                    "data": {
                        "message": "We noticed an item that wasn't scanned. Please scan its barcode.",
                        "detected_name": pred_name
                    }
                })
                unscanned_reason = f"No pending items found and grace period expired ({time_since_scan:.1f}s >= {grace_period:.1f}s)."
                trace_data = {
                    "id": str(uuid.uuid4()),
                    "cart_id": cart_id,
                    "cart_number": cart_number,
                    "session_id": active_session.id,
                    "pending_items": [],
                    "unscanned_alert_reason": unscanned_reason,
                    "timestamp": datetime.utcnow().isoformat(),
                    "frame_received_time": datetime.utcnow().isoformat(),
                    "camera_online": True,
                    "empty_reference_present": ref_background is not None,
                    "hand_present": False,
                    "face_present": False,
                    "frame_stable": True,
                    "decision": "UNSCANNED_DETECTED",
                    "reason_text": f"Unscanned item placed in cart: {pred_name}",
                    "evidence_url": ev_url,
                    "sent_to_shopper": True,
                }
                websocket_messages.append({
                    "type": "verification_result",
                    "action": "UNSCANNED_ITEM_DETECTED",
                    "detected_as": pred_name,
                    "confidence": nearest[0]["similarity"] if nearest else 0.88
                })
        else:
            websocket_messages.append({
                "type": "frame_ack",
                "status": "VERIFIED_ALL",
                "message": "Basket is steady."
            })

        db.commit()
        return {
            "status": "SUCCESS",
            "broadcasts": broadcasts,
            "websocket_messages": websocket_messages,
            "trace_data": trace_data,
            "item_verified": item_verified
        }

    except Exception as e:
        logger.error(f"[{cart_number}] Synchronous judgement worker failed: {e}", exc_info=True)
        return {
            "status": "ERROR",
            "message": str(e),
            "broadcasts": [],
            "websocket_messages": [{
                "type": "frame_error",
                "stage": "worker_judgement",
                "message": str(e)
            }],
            "trace_data": None
        }
    finally:
        try:
            rss_peak = proc.memory_info().rss / (1024 * 1024)
            record_judgement_memory(rss_peak, active=False)
        except Exception:
            pass
        db.close()
        gc.collect()


async def process_camera_frame(
    db: Optional[Session],
    cart_id: str,
    cart_number: str,
    image_data: Any,
    websocket: WebSocket,
    hand_present: bool = False,
    face_present: bool = False,
    motion: bool = False,
    face_boxes: Optional[list] = None,
    detector_profile: str = "privacy",
    db_bind: Any = None,
):
    """
    Process incoming camera frame from cart device using CartStateMachine (Phase 2).
    Implements:
      - Privacy-first face gate: frames with human faces are never stored; withheld for privacy.
      - Stable-frame logic: ignores motion bursts and hand presence; tracks long motion (>20s prompt, >60s staff check).
      - Hand-tracking activity marker: setting marker when hand enters, running full match upon departure.
      - R1: Empty start verification against calibration reference.
      - R4: Full Multi-Object Match detecting all regions (same preprocessing as enrollment).
      - R3: Placement evaluation with margin check and cart-state memory snapshots.
      - R5 & R7: Removal flow and missing item identification against stored cart state.
      - R6: Violation recording with evidence retention.
    """
    close_db_when_done = False
    if db is None:
        db = Session(bind=db_bind) if db_bind is not None else SessionLocal()
        close_db_when_done = True

    try:
        try:
            db.expire_all()
        except Exception:
            pass

        tracker = get_tracker(cart_id)
        now = time.time()

        # 1. PRIVACY CHECK: Faces on Packaging or in Frame
        face_on_packaging_mode = getattr(settings, "FACE_ON_PACKAGING_MODE", "withhold").lower()
        if face_present:
            if tracker.face_seen_start_time == 0.0:
                tracker.face_seen_start_time = now
            tracker.stable_frame_count = 0
            tracker.stable_start_time = 0.0

            active_session = SessionService.ensure_single_active_session(db, cart_id)
            pending_item = None
            if active_session:
                pending_item = db.query(CartItem).join(CartItem.product).filter(
                    CartItem.session_id == active_session.id,
                    CartItem.status.in_(["PENDING", "NEEDS_STAFF_CHECK"]),
                    CartItem.staff_approved.is_(False)
                ).order_by(CartItem.scanned_at.desc()).first()

            if face_on_packaging_mode == "mask_and_judge" and image_data and not hand_present and not motion:
                try:
                    img_bgr, _ = verification_engine._decode_to_cv2(image_data)
                    masked_bgr = mask_face_regions(img_bgr, face_boxes or [])
                    image_data = masked_bgr
                except Exception as ex:
                    logger.warning(f"Failed to mask face region: {ex}")
            else:
                if (now - tracker.face_seen_start_time) >= 1.0 and active_session and pending_item:
                    pending_item.status = "NEEDS_STAFF_CHECK"
                    pending_item.warning_reason = "FACE_DETECTED"
                    db.commit()

                    await ws_manager.broadcast_to_cart(cart_id, "ITEM_WARNING", {
                        "item_id": pending_item.id,
                        "product_name": pending_item.product.name,
                        "barcode": pending_item.product.barcode,
                        "status": "NEEDS_STAFF_CHECK",
                        "reason": "FACE_DETECTED",
                        "message": "We can't check this item automatically. Please ask staff. (Please hold the cover/barcode toward the camera.)"
                    })

                    await AlertService.create_alert(
                        db=db,
                        cart_id=cart_id,
                        session_id=active_session.id,
                        item_id=pending_item.id,
                        alert_type="NEEDS_STAFF_CHECK",
                        severity="MEDIUM",
                        message="We can't check this item automatically. Please ask staff.",
                        evidence_url=None,
                        create_review_case=True,
                        scanned_barcode=pending_item.product.barcode,
                        confidence=0.0
                    )

                first_box = face_boxes[0] if (face_boxes and len(face_boxes) > 0) else None
                box_coords = None
                face_conf = None
                box_size_pct = None
                if first_box:
                    box_coords = [
                        round(first_box.get("y", 0), 3),
                        round(first_box.get("x", 0), 3),
                        round(first_box.get("y", 0) + first_box.get("height", 0), 3),
                        round(first_box.get("x", 0) + first_box.get("width", 0), 3)
                    ]
                    face_conf = first_box.get("score")
                    box_size_pct = round((first_box.get("areaFraction") or (first_box.get("width", 0) * first_box.get("height", 0))) * 100, 2)

                trace_data = {
                    "id": str(uuid.uuid4()),
                    "cart_id": cart_id,
                    "cart_number": cart_number,
                    "session_id": active_session.id if active_session else None,
                    "item_id": pending_item.id if (active_session and pending_item) else None,
                    "timestamp": datetime.utcnow().isoformat(),
                    "frame_received_time": datetime.utcnow().isoformat(),
                    "camera_online": True,
                    "empty_reference_present": tracker.ref_background is not None,
                    "hand_present": hand_present,
                    "face_present": True,
                    "face_box": box_coords,
                    "face_confidence": face_conf,
                    "face_box_size_percent": box_size_pct,
                    "detector_profile": detector_profile,
                    "frame_stable": not motion,
                    "stable_seconds": round(max(0.0, now - tracker.face_seen_start_time), 1),
                    "crop_status": "withheld",
                    "crop_withheld_reason": "Human face detected in camera view (Privacy Protection Policy)",
                    "decision": "FACE_DETECTED_WITHHELD",
                    "reason_text": "Frame withheld: face detected in camera view.",
                    "stopped_at": "face_present",
                    "sent_to_shopper": bool(active_session and pending_item)
                }
                tracker.add_trace(trace_data)

                await websocket.send_json({
                    "type": "frame_ack",
                    "status": "FACE_REDACTED",
                    "message": "Face detected. Frame withheld for privacy."
                })
                return

        tracker.face_seen_start_time = 0.0

        # 2. Hand Occlusion & Motion Tracking Gate (R4)
        if hand_present:
            tracker.hand_activity_marker = True
            tracker.hand_in_frame = True
        else:
            if tracker.hand_in_frame:
                tracker.hand_left_time = now
            tracker.hand_in_frame = False

        if motion:
            if tracker.motion_start_time == 0.0:
                tracker.motion_start_time = now
            tracker.last_motion_time = now
            motion_dur = now - tracker.motion_start_time
            if motion_dur > CartStateMachine.MOTION_WARNING_SECONDS:
                await ws_manager.broadcast_to_cart(cart_id, "CART_MOTION_WARNING", {
                    "message": "Please keep the cart still for a moment."
                })
            if motion_dur > CartStateMachine.MOTION_ESCALATE_SECONDS:
                active_session_tmp = SessionService.ensure_single_active_session(db, cart_id)
                await AlertService.create_alert(
                    db=db,
                    cart_id=cart_id,
                    session_id=active_session_tmp.id if active_session_tmp else None,
                    alert_type="NEEDS_STAFF_CHECK",
                    message="Cart motion unstable for > 60 seconds. Staff inspection required.",
                    severity="MEDIUM"
                )
        else:
            tracker.motion_start_time = 0.0

        if hand_present or motion:
            tracker.stable_frame_count = 0
            tracker.stable_start_time = 0.0
            status_text = "HAND_IN_FRAME" if hand_present else "MOTION_DETECTED"
            msg_text = "Hand in frame: item placement in progress..." if hand_present else "Cart motion: waiting for basket to steady..."
            await websocket.send_json({
                "type": "vision_status",
                "status": status_text,
                "message": msg_text
            })
            return

        # 3. Stabilization Gate: Frame must be steady for ~1 second (R3 & R4)
        if tracker.stable_start_time == 0.0:
            tracker.stable_start_time = now
        tracker.stable_frame_count += 1
        duration_stable = now - tracker.stable_start_time

        if duration_stable < CartStateMachine.PLACEMENT_STABLE_SECONDS or tracker.stable_frame_count < 2:
            await websocket.send_json({
                "type": "vision_status",
                "status": "STABILIZING",
                "message": "Stabilizing basket image..."
            })
            return

        # Decode stable frame
        img_bgr, pil_full = verification_engine._decode_to_cv2(image_data)
        tracker.last_stable_frame = img_bgr.copy()
        h_frame, w_frame = img_bgr.shape[:2]

        # 4. Check active session on this cart (enforces single active session per cart)
        active_session = SessionService.ensure_single_active_session(db, cart_id)
        cart_obj = db.query(Cart).filter(Cart.id == cart_id).first()

        if tracker.ref_background is None:
            ref_path = getattr(cart_obj, "reference_image_path", None) if cart_obj else None
            if ref_path or (now - tracker.last_ref_load_attempt_time) >= 15.0:
                tracker.last_ref_load_attempt_time = now
                tracker.ref_background = load_persisted_cart_reference(cart_id, ref_path)

        # Never auto-create empty-cart reference from live frames: require explicit staff capture
        if tracker.ref_background is None:
            should_emit_ref_alert = (
                (now - tracker.last_needs_ref_alert_time) >= 15.0
                or (cart_obj is not None and cart_obj.status != "NEEDS_REFERENCE")
            )
            if should_emit_ref_alert:
                tracker.last_needs_ref_alert_time = now
                await AlertService.create_alert(
                    db=db,
                    cart_id=cart_id,
                    session_id=active_session.id if active_session else None,
                    alert_type="NEEDS_REFERENCE",
                    message=f"Cart '{cart_number}' has no empty-cart reference. Staff must capture reference.",
                    severity="MEDIUM",
                )
                if cart_obj and cart_obj.status != "NEEDS_REFERENCE":
                    cart_obj.status = "NEEDS_REFERENCE"
                    db.commit()
                await ws_manager.broadcast_to_admin("CART_STATUS_CHANGE", {
                    "cart_id": cart_id,
                    "cart_number": cart_number,
                    "status": "NEEDS_REFERENCE",
                    "camera_status": cart_obj.camera_status if cart_obj else "ONLINE",
                })
                await ws_manager.broadcast_to_cart(cart_id, "CART_NEEDS_REFERENCE", {
                    "cart_id": cart_id,
                    "status": "NEEDS_REFERENCE",
                    "message": "This cart is being prepared",
                })
            await websocket.send_json({
                "type": "vision_status",
                "status": "NEEDS_REFERENCE",
                "message": "This cart is being prepared"
            })
            return

        if not active_session:
            await websocket.send_json({
                "type": "frame_ack",
                "status": "IDLE",
                "message": "Cart is currently idle (no active shopper session)."
            })
            return

        active_items_count = db.query(CartItem).filter(
            CartItem.session_id == active_session.id,
            CartItem.status != "REMOVED"
        ).count()

        # 5. R1: Empty Start Check if not verified
        if not active_session.cart_empty_verified and active_items_count == 0:
            diff_val = 0.0
            if HAS_CV2 and tracker.ref_background is not None:
                ref_gray = cv2.cvtColor(cv2.resize(tracker.ref_background, (w_frame, h_frame)), cv2.COLOR_BGR2GRAY)
                curr_gray = cv2.cvtColor(img_bgr, cv2.COLOR_BGR2GRAY)
                # Compensate for uniform phone/auto-exposure brightness shift across empty background
                med_shift = int(np.clip(np.median(curr_gray.astype(np.int16) - ref_gray.astype(np.int16)), -35, 35))
                curr_norm = np.clip(curr_gray.astype(np.int16) - med_shift, 0, 255).astype(np.uint8)
                diff_val = float(np.mean(cv2.absdiff(ref_gray, curr_norm)) / 255.0)

            detected_empty_objs = object_detector.detect_all_objects(tracker.ref_background, img_bgr)
            is_empty, empty_msg, block_reason = CartStateMachine.evaluate_empty_start(
                camera_online=True,
                has_reference=tracker.ref_background is not None,
                diff_from_ref=diff_val,
                stable_seconds=duration_stable,
                hand_present=hand_present,
                face_present=face_present,
                detected_objects_count=len(detected_empty_objs)
            )
            if is_empty:
                active_session.cart_empty_verified = True
                db.commit()
                # Clear any open CART_NOT_EMPTY_AT_START alert
                open_empty_alerts = db.query(Alert).filter(
                    Alert.session_id == active_session.id,
                    Alert.violation_type == ViolationType.CART_NOT_EMPTY_AT_START.value,
                    Alert.status == "OPEN"
                ).all()
                for al in open_empty_alerts:
                    al.status = "RESOLVED"
                    al.resolved_at = datetime.utcnow()
                    al.resolution_notes = "Cart confirmed empty by camera."
                db.commit()
                await ws_manager.broadcast_to_cart(cart_id, "CART_EMPTY_VERIFIED", {
                    "message": "Cart verified empty. Ready to scan items."
                })
            else:
                is_only_stabilizing = (
                    block_reason == ScanBlockReason.CART_NOT_EMPTY
                    and len(detected_empty_objs) == 0
                    and diff_val <= CartStateMachine.EMPTY_DIFF_THRESHOLD
                    and not hand_present
                    and not face_present
                    and duration_stable < CartStateMachine.EMPTY_STABLE_SECONDS
                )
                if is_only_stabilizing:
                    await websocket.send_json({
                        "type": "vision_status",
                        "status": "STABILIZING",
                        "message": empty_msg
                    })
                    return
                if block_reason == ScanBlockReason.CART_NOT_EMPTY:
                    v_alert = CartStateMachine.record_violation(
                        db=db,
                        session_id=active_session.id,
                        cart_id=cart_id,
                        violation_type=ViolationType.CART_NOT_EMPTY_AT_START,
                        message=empty_msg
                    )
                    if v_alert:
                        await ws_manager.broadcast_to_admin("NEW_INCIDENT_ALERT", {
                            "id": v_alert.id,
                            "cart_id": cart_id,
                            "cart_number": cart_number,
                            "session_id": active_session.id,
                            "alert_type": "CART_NOT_EMPTY_AT_START",
                            "violation_type": "CART_NOT_EMPTY_AT_START",
                            "severity": "HIGH",
                            "message": empty_msg,
                            "created_at": v_alert.created_at.isoformat()
                        })
                    await ws_manager.broadcast_to_cart(cart_id, "CART_NOT_EMPTY", {
                        "message": "Please empty the cart. Remove any items inside before scanning."
                    })
                await websocket.send_json({
                    "type": "vision_status",
                    "status": "CART_NOT_EMPTY",
                    "message": empty_msg
                })
                return

        # 6. Load Verified Items for Cart-State Memory (R3 & R4)
        verified_items = db.query(CartItem).join(CartItem.product).filter(
            CartItem.session_id == active_session.id,
            CartItem.status.in_(["VERIFIED", "REMOVING"])
        ).all()

        stored_items: list[StoredItemSnapshot] = []
        for itm in verified_items:
            emb = json.loads(itm.crop_embedding) if itm.crop_embedding else None
            box_dict = json.loads(itm.bounding_box) if itm.bounding_box else {}
            box = BoundingBox.from_dict(box_dict) if box_dict else BoundingBox(0, 0, 0, 0)
            if emb:
                stored_items.append(StoredItemSnapshot(
                    item_id=itm.id,
                    product_id=itm.product_id,
                    product_name=itm.product.name,
                    barcode=itm.product.barcode,
                    crop_embedding=emb,
                    bounding_box=box,
                    last_known_crop_path=itm.last_known_crop_path,
                    verified_at=itm.verified_at.isoformat() if itm.verified_at else ""
                ))

        # Check for pending item scanned on mobile
        pending_item = db.query(CartItem).join(CartItem.product).filter(
            CartItem.session_id == active_session.id,
            or_(
                CartItem.status == "PENDING",
                and_(CartItem.status == "WARNING", CartItem.warning_reason.in_(["REPOSITION", "MISMATCH"])),
            ),
            CartItem.staff_approved.is_(False)
        ).order_by(CartItem.scanned_at.desc()).first()

        has_pending = pending_item is not None
        has_removing = any(i.status == "REMOVING" for i in verified_items)
        tracker.has_pending_items = has_pending
        if pending_item:
            tracker.last_pending_item_id = pending_item.id
            tracker.last_pending_barcode = pending_item.product.barcode

        # Fast visual change check against last judged frame so steady idle frames do not saturate CPU/semaphore,
        # while any added or removed object (even thin items like pens) triggers judgement immediately.
        frame_changed_from_judged = True
        if HAS_CV2 and tracker.last_judged_frame is not None:
            try:
                prev_small = cv2.cvtColor(cv2.resize(tracker.last_judged_frame, (64, 48)), cv2.COLOR_BGR2GRAY)
                curr_small = cv2.cvtColor(cv2.resize(img_bgr, (64, 48)), cv2.COLOR_BGR2GRAY)
                med_j = int(np.clip(np.median(curr_small.astype(np.int16) - prev_small.astype(np.int16)), -35, 35))
                curr_j_norm = np.clip(curr_small.astype(np.int16) - med_j, 0, 255).astype(np.uint8)
                abs_d = cv2.absdiff(prev_small, curr_j_norm)
                pixel_change_ratio = float(np.mean(abs_d > 18))
                frame_changed_from_judged = pixel_change_ratio > 0.008
            except Exception:
                frame_changed_from_judged = True

        has_open_alerts = (
            db.query(Alert.id)
            .filter(Alert.session_id == active_session.id, Alert.status == "OPEN")
            .first()
            is not None
        )

        # Evaluation eligibility rules (R4):
        # Full match is executed immediately when:
        # A) PENDING item exists (wait for steady placement)
        # B) REMOVING item exists (confirm departure)
        # C) Open warning alert exists (verify clearance immediately once item is removed/fixed)
        # D) Hand was inside cart and left (R4 hand-activity marker)
        # E) Visual change occurred vs last judged frame (catches item removal/placement without waiting)
        # F) Physical motion occurred since last judgement
        # G) Fallback periodic match check every 4.0s
        should_evaluate = (
            has_pending or
            has_removing or
            has_open_alerts or
            tracker.hand_activity_marker or
            frame_changed_from_judged or
            (tracker.last_motion_time > tracker.last_judged_time) or
            (now - tracker.last_judged_time) >= 4.0
        )

        if not should_evaluate:
            await websocket.send_json({
                "type": "frame_ack",
                "status": "VERIFIED_ALL",
                "message": "Basket is steady."
            })
            return

        if cart_id in cart_judging_active:
            await websocket.send_json({
                "type": "frame_ack",
                "status": "BUSY_SKIPPED",
                "message": "Cart judgement active; frame dropped."
            })
            return

        if global_judgement_semaphore.locked():
            await websocket.send_json({
                "type": "frame_ack",
                "status": "BUSY_SKIPPED",
                "message": "Server judgement capacity busy; frame dropped."
            })
            return

        tracker.last_judged_time = now
        hand_was_present = tracker.hand_activity_marker
        tracker.hand_activity_marker = False

        motion_sec = (now - tracker.motion_start_time) if tracker.motion_start_time > 0 else 0.0
        grace_period = getattr(settings, "UNSCANNED_GRACE_PERIOD_SECONDS", 10.0)
        time_since_scan = (now - tracker.last_scanned_time) if tracker.last_scanned_time > 0 else 999.0

        active_session_id = active_session.id
        judgement_bind = db.get_bind() if db else None
        if close_db_when_done and db:
            db.close()
            db = None

        cart_judging_active.add(cart_id)
        try:
            async with global_judgement_semaphore:
                judgement_res = await asyncio.to_thread(
                    _run_sync_judgement,
                    cart_id,
                    cart_number,
                    active_session_id,
                    img_bgr.copy(),
                    tracker.ref_background.copy() if tracker.ref_background is not None else None,
                    hand_was_present,
                    motion_sec,
                    now,
                    time_since_scan,
                    grace_period,
                    judgement_bind
                )
        finally:
            cart_judging_active.discard(cart_id)

        if judgement_res.get("status") == "SUCCESS":
            tracker.last_judged_frame = img_bgr.copy()

        # Dispatch broadcasts
        for bc in judgement_res.get("broadcasts", []):
            if bc["channel"] == "cart":
                await ws_manager.broadcast_to_cart(cart_id, bc["event"], bc["data"])
            elif bc["channel"] == "admin":
                await ws_manager.broadcast_to_admin(bc["event"], bc["data"])

        if judgement_res.get("item_verified"):
            tracker.has_pending_items = False
            tracker.last_pending_item_id = None
            tracker.last_scanned_time = 0.0

        # Dispatch websocket messages to cart camera client
        for ws_msg in judgement_res.get("websocket_messages", []):
            try:
                await websocket.send_json(ws_msg)
            except Exception:
                pass

        # Add trace to tracker if evaluated
        if judgement_res.get("trace_data"):
            tracker.add_trace(judgement_res["trace_data"])

    except Exception as e:
        logger.error(f"Error processing camera frame on cart {cart_number}: {e}")
        try:
            await websocket.send_json({
                "type": "frame_error",
                "message": str(e)
            })
        except Exception:
            pass
    finally:
        if close_db_when_done and db:
            db.close()

async def handle_device_websocket(
    websocket: WebSocket,
    token: Optional[str] = None,
    db: Optional[Session] = None
):
    """
    Dedicated WebSocket handler for Smart Cart Camera Hardware / Laptop Webcam.
    Authenticates via device token in the FIRST MESSAGE (not in the URL).
    The server derives the cart ID from the token hash only, never from the message body.
    Rejects unknown or disabled tokens with close codes and log lines without secrets.
    Limits: max frame size (200 KB), max rate, single connection per cart (replaces previous).
    """
    # 1. STRICT URL SECURITY: Reject any token in URL query string or parameter
    if websocket.query_params.get("token") or token:
        logger.warning("Device connection rejected: Device token in URL query string is forbidden. Must authenticate via first message.")
        await websocket.close(code=4003, reason="Token in URL forbidden. Use first-message auth.")
        return

    # 2. Accept WebSocket and await first message with 5s timeout
    await websocket.accept()

    try:
        raw_first = await asyncio.wait_for(websocket.receive_text(), timeout=5.0)
        first_payload = json.loads(raw_first)
    except asyncio.TimeoutError:
        logger.warning("Device connection rejected: Auth timeout (no first message within 5s).")
        await websocket.close(code=4001, reason="Auth timeout")
        return
    except Exception:
        logger.warning("Device connection rejected: Malformed first message.")
        await websocket.close(code=4001, reason="Malformed auth message")
        return

    if not isinstance(first_payload, dict) or first_payload.get("type") != "auth" or not first_payload.get("token"):
        logger.warning("Device connection rejected: First message must be type 'auth' with token.")
        await websocket.close(code=4001, reason="First message must be type 'auth'")
        return

    raw_token = str(first_payload.get("token")).strip()
    token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()

    # 3. Derive cart identity solely from token hash using a short-lived DB session
    cart_id: Optional[str] = None
    cart_number: Optional[str] = None
    cart_status_init: str = "IDLE"
    db_bind: Any = None
    auth_hb_iso: str = datetime.utcnow().isoformat()

    try:
        with open_ws_db_session(websocket) as auth_db:
            db_bind = auth_db.get_bind()
            cart = auth_db.query(Cart).filter(Cart.device_token_hash == token_hash).first()

            if not cart:
                logger.warning(f"Device auth failed: Unknown device token prefix '{raw_token[:4] if len(raw_token) >= 4 else '***'}...'")
                audit = AuditLog(
                    action="DEVICE_AUTH_FAILURE",
                    entity_type="CART_DEVICE",
                    details_json=json.dumps({"token_prefix": raw_token[:4] if len(raw_token) >= 4 else "none"})
                )
                auth_db.add(audit)
                auth_db.commit()
                await websocket.close(code=4004, reason="Unknown device token")
                return

            if not cart.is_enabled:
                logger.warning(f"Device connection rejected: Cart '{cart.cart_number}' is disabled.")
                audit = AuditLog(
                    action="DISABLED_DEVICE_ATTEMPT",
                    entity_type="CART_DEVICE",
                    entity_id=cart.id,
                    details_json=json.dumps({"cart_number": cart.cart_number})
                )
                auth_db.add(audit)
                auth_db.commit()
                await websocket.close(code=4005, reason="Cart is disabled by store staff")
                return

            cart_id = cart.id
            cart_number = cart.cart_number

            # 4. Concurrency Policy: Single device connection per cart (new connection replaces previous)
            await ws_manager.connect_device(cart_id, websocket)

            hb_now = datetime.utcnow()
            cart.camera_status = "ONLINE"
            cart.last_heartbeat = hb_now
            cart_status_init = cart.status
            auth_hb_iso = hb_now.isoformat()
            auth_db.commit()

        # Record activity timestamp in watchdog
        record_device_activity(cart_id)

        logger.info(f"Cart camera device connected and verified: {cart_number} (ID: {cart_id})")

        # Broadcast online status to store admin portal
        await ws_manager.broadcast_to_admin("CART_STATUS_CHANGE", {
            "cart_id": cart_id,
            "cart_number": cart_number,
            "camera_status": "ONLINE",
            "status": cart_status_init,
            "last_heartbeat": auth_hb_iso
        })

        # Broadcast online status to cart channel for mobile shopper app
        await ws_manager.broadcast_to_cart(cart_id, "CART_CAMERA_STATUS", {
            "cart_id": cart_id,
            "camera_status": "ONLINE",
            "message": "Cart camera connected."
        })

        # Send welcome ACK to device
        await websocket.send_json({
            "type": "auth_ok",
            "cart_id": cart_id,
            "cart_number": cart_number,
            "camera_status": "ONLINE",
            "server_time": datetime.utcnow().isoformat()
        })

        # 5. Server Ping & Dead-Socket Watch Loop (5s ping < 18s watchdog, < Render 55s idle proxy timeout)
        async def _server_ping_loop(ws: WebSocket, c_id: str):
            from app.services.device_watchdog import cart_device_last_seen
            try:
                while True:
                    await asyncio.sleep(5.0)
                    try:
                        if ws_manager.device_connections.get(c_id) is not ws:
                            break
                        last_seen = cart_device_last_seen.get(c_id)
                        if last_seen and (datetime.utcnow() - last_seen).total_seconds() > 18.0:
                            logger.warning(f"[{cart_number}] Stale device WebSocket (>18s without activity). Closing.")
                            try:
                                await ws.close(code=4008, reason="Device heartbeat timeout")
                            except Exception:
                                pass
                            break
                        if ws.client_state.name == "CONNECTED":
                            await ws.send_text("ping")
                        else:
                            break
                    except Exception:
                        try:
                            await ws.close(code=1001, reason="Ping failed")
                        except Exception:
                            pass
                        break
            except asyncio.CancelledError:
                pass

        ping_task = asyncio.create_task(_server_ping_loop(websocket, cart_id))

        # 6. Receive loop: limits (max frame size 200 KB, rate throttling, busy frame drops)
        MAX_FRAME_CHARS = 200 * 1024 * 2  # base64 representation max
        last_frame_processed_time = 0.0
        last_hb_db_sync_time = time.time()
        last_hb_battery: Optional[int] = None
        active_frame_task: Optional[asyncio.Task] = None

        while True:
            current_stage = "websocket_receive"
            try:
                msg = await websocket.receive()
            except WebSocketDisconnect:
                break
            except Exception as e:
                if "disconnect" in str(e).lower():
                    break
                raise e

            if msg.get("type") == "websocket.disconnect":
                break

            record_device_activity(cart_id)

            try:
                # Binary JPEG payload (ESP32-CAM direct buffer stream)
                if "bytes" in msg and msg["bytes"]:
                    current_stage = "binary_payload_validation"
                    jpeg_bytes = msg["bytes"]
                    if len(jpeg_bytes) > 200 * 1024:
                        await websocket.send_json({"type": "frame_error", "stage": current_stage, "message": "Frame exceeds 200 KB limit"})
                        continue
                    if len(jpeg_bytes) < 4 or jpeg_bytes[0] != 0xFF or jpeg_bytes[1] != 0xD8:
                        await websocket.send_json({"type": "frame_error", "stage": current_stage, "message": "Invalid JPEG binary payload"})
                        continue
                    if active_frame_task and not active_frame_task.done():
                        import base64
                        preview_url = "data:image/jpeg;base64," + base64.b64encode(jpeg_bytes).decode("ascii")
                        record_device_frame(cart_id, preview_url)
                        await _push_admin_live_frame(cart_id, preview_url)
                        await websocket.send_json({
                            "type": "frame_ack",
                            "status": "BUSY_SKIPPED",
                            "message": "Cart judgement active; frame dropped."
                        })
                        continue
                    import base64
                    preview_url = "data:image/jpeg;base64," + base64.b64encode(jpeg_bytes).decode("ascii")
                    record_device_frame(cart_id, preview_url)
                    await _push_admin_live_frame(cart_id, preview_url)
                    current_stage = "binary_frame_processing"
                    active_frame_task = asyncio.create_task(
                        process_camera_frame(
                            None,
                            cart_id,
                            cart_number,
                            jpeg_bytes,
                            websocket,
                            db_bind=db_bind,
                        )
                    )

                # Text payload (JSON or ping)
                elif "text" in msg and msg["text"]:
                    raw_text = msg["text"].strip()
                    if raw_text == "ping":
                        await websocket.send_text("pong")
                        continue
                    if raw_text == "pong":
                        continue

                    current_stage = "json_parse"
                    try:
                        payload = json.loads(raw_text)
                    except json.JSONDecodeError:
                        continue

                    event_type = payload.get("type")

                    if event_type == "heartbeat":
                        current_stage = "heartbeat"
                        was_offline = False
                        cart_status_now = cart_status_init
                        hb_time = datetime.utcnow()
                        hb_mono = time.time()
                        incoming_battery: Optional[int] = None
                        if "battery" in payload:
                            try:
                                incoming_battery = int(payload["battery"])
                            except (ValueError, TypeError):
                                incoming_battery = None

                        battery_changed = incoming_battery is not None and incoming_battery != last_hb_battery
                        if battery_changed or (hb_mono - last_hb_db_sync_time) >= 12.0:
                            with open_ws_db_session(websocket) as hb_db:
                                db_cart = hb_db.query(Cart).filter(Cart.id == cart_id).first()
                                if db_cart:
                                    was_offline = db_cart.camera_status != "ONLINE"
                                    db_cart.last_heartbeat = hb_time
                                    db_cart.camera_status = "ONLINE"
                                    cart_status_now = db_cart.status
                                    cart_status_init = cart_status_now
                                    if incoming_battery is not None:
                                        db_cart.battery_level = incoming_battery
                                        last_hb_battery = incoming_battery
                                    hb_db.commit()
                            last_hb_db_sync_time = hb_mono

                        if was_offline:
                            await ws_manager.broadcast_to_admin("CART_STATUS_CHANGE", {
                                "cart_id": cart_id,
                                "cart_number": cart_number,
                                "camera_status": "ONLINE",
                                "status": cart_status_now,
                                "last_heartbeat": hb_time.isoformat(),
                            })
                            await ws_manager.broadcast_to_cart(cart_id, "CART_CAMERA_STATUS", {
                                "cart_id": cart_id,
                                "camera_status": "ONLINE",
                                "message": "Cart camera connected.",
                            })

                        await websocket.send_json({
                            "type": "heartbeat_ack",
                            "cart_number": cart_number,
                            "timestamp": hb_time.isoformat()
                        })

                    elif event_type in ("frame", "reference_frame"):
                        current_stage = "frame_metadata_validation"
                        is_reference = event_type == "reference_frame" or bool(payload.get("is_reference", False))
                        face_present = bool(payload.get("face_present", False))
                        hand_present = bool(payload.get("hand_present", False))
                        face_boxes = payload.get("face_boxes") or []
                        detector_profile = payload.get("profile") or "privacy"
                        frame_data = payload.get("data") or payload.get("image")
                        if isinstance(frame_data, str) and frame_data and not frame_data.startswith("data:image/"):
                            frame_data = "data:image/jpeg;base64," + frame_data

                        # PRIVACY ENFORCEMENT: If face detected, image is discarded unless mode is mask_and_judge
                        face_mode = getattr(settings, "FACE_ON_PACKAGING_MODE", "withhold").lower()
                        if face_present and face_mode != "mask_and_judge":
                            frame_data = None

                        # Size check (200 KB)
                        if frame_data and len(frame_data) > MAX_FRAME_CHARS:
                            await websocket.send_json({"type": "frame_error", "stage": current_stage, "message": "Frame exceeds 200 KB limit"})
                            continue

                        # Rate throttle: max 10 FPS (0.08s min gap)
                        now_ts = time.time()
                        if now_ts - last_frame_processed_time < 0.08:
                            await websocket.send_json({
                                "type": "frame_ack",
                                "status": "BUSY_SKIPPED",
                                "message": "Frame rate throttled (>10 FPS); frame dropped."
                            })
                            continue
                        last_frame_processed_time = now_ts

                        # Record frame in watchdog (updates rolling frames per minute & in-memory preview)
                        record_device_frame(cart_id, frame_data, is_reference=is_reference)
                        await _push_admin_live_frame(cart_id, frame_data, is_reference=is_reference)

                        if is_reference and frame_data:
                            current_stage = "reference_frame_save"
                            cart_status_after = None
                            try:
                                img_bgr, _ = verification_engine._decode_to_cv2(frame_data)
                                with open_ws_db_session(websocket) as ref_db:
                                    cart_row = ref_db.query(Cart).filter(Cart.id == cart_id).first()
                                    if cart_row is not None:
                                        _, _, _ = apply_new_cart_reference(
                                            ref_db,
                                            cart_row,
                                            img_bgr,
                                            require_storage=False,
                                            resolution_note="Empty-cart reference captured from cart device.",
                                        )
                                        ref_db.commit()
                                        cart_status_after = cart_row.status
                                    else:
                                        tracker = get_tracker(cart_id)
                                        delete_persisted_cart_reference(cart_id)
                                        tracker.ref_background = img_bgr.copy()
                                        tracker.last_stable_frame = None
                                        tracker.last_judged_frame = None
                                        tracker.stable_start_time = 0.0
                                        tracker.stable_frame_count = 0
                                        tracker.hand_left_time = 0.0
                                        tracker.hand_activity_marker = False
                                        tracker.hand_in_frame = False
                                        tracker.face_seen_start_time = 0.0
                            except Exception as e:
                                logger.warning(f"[{cart_number}] Could not decode/persist reference frame: {e}")

                            if cart_status_after is not None:
                                await ws_manager.broadcast_to_admin("CART_STATUS_CHANGE", {
                                    "cart_id": cart_id,
                                    "cart_number": cart_number,
                                    "status": cart_status_after,
                                    "camera_status": "ONLINE",
                                })
                                await ws_manager.broadcast_to_cart(cart_id, "CART_REFERENCE_CAPTURED", {
                                    "cart_id": cart_id,
                                    "status": cart_status_after,
                                    "message": "New empty-cart reference captured. Verifying empty cart..."
                                })

                            await websocket.send_json({
                                "type": "reference_ack",
                                "status": "REFERENCE_SAVED",
                                "cart_number": cart_number,
                                "timestamp": datetime.utcnow().isoformat()
                            })
                            continue

                        if active_frame_task and not active_frame_task.done():
                            await websocket.send_json({
                                "type": "frame_ack",
                                "status": "BUSY_SKIPPED",
                                "message": "Cart judgement active; frame dropped."
                            })
                            continue

                        current_stage = "camera_frame_processing"
                        if face_present:
                            # Privacy: frame image is withheld (None) in withhold mode, metadata sent to processor
                            active_frame_task = asyncio.create_task(process_camera_frame(
                                None,
                                cart_id,
                                cart_number,
                                frame_data if face_mode == "mask_and_judge" else None,
                                websocket,
                                hand_present=hand_present,
                                face_present=True,
                                motion=bool(payload.get("motion", False)),
                                face_boxes=face_boxes,
                                detector_profile=detector_profile,
                                db_bind=db_bind,
                            ))
                        elif frame_data:
                            # Process frame if not a face and under limit
                            active_frame_task = asyncio.create_task(process_camera_frame(
                                None,
                                cart_id,
                                cart_number,
                                frame_data,
                                websocket,
                                hand_present=hand_present,
                                face_present=False,
                                motion=bool(payload.get("motion", False)),
                                face_boxes=face_boxes,
                                detector_profile=detector_profile,
                                db_bind=db_bind,
                            ))
                        else:
                            await websocket.send_json({
                                "type": "frame_ack",
                                "status": "METADATA_ONLY",
                                "frames_per_minute": get_frames_per_minute(cart_id)
                            })

                    elif event_type == "motion":
                        current_stage = "motion_event"
                        state = payload.get("state")
                        logger.debug(f"[{cart_number}] Motion sensor event: {state}")
                        await websocket.send_json({
                            "type": "motion_ack",
                            "state": state
                        })

            except Exception as frame_err:
                logger.error(
                    f"[{cart_number}] Frame processing failed at stage '{current_stage}' (cart_id={cart_id}): {frame_err}"
                )
                try:
                    await websocket.send_json({
                        "type": "frame_error",
                        "stage": current_stage,
                        "cart_id": cart_id,
                        "message": f"Frame error at stage '{current_stage}': {str(frame_err)}"
                    })
                except Exception:
                    pass
                continue

    except WebSocketDisconnect as ws_disc:
        close_code = getattr(ws_disc, "code", 1006)
        close_reason = getattr(ws_disc, "reason", None) or "Device disconnected"
        logger.info(f"[{cart_number or 'UNKNOWN'}] Cart camera device disconnected: code={close_code}, reason='{close_reason}'")
        if cart_id and cart_number:
            record_device_close(cart_id, cart_number, close_code, close_reason)
    except Exception as e:
        logger.error(f"[{cart_number or 'UNKNOWN'}] Cart camera device WebSocket error: {e}")
        if cart_id and cart_number:
            record_device_close(cart_id, cart_number, 1006, f"Unhandled server error: {str(e)[:100]}")
    finally:
        if 'ping_task' in locals() and ping_task and not ping_task.done():
            ping_task.cancel()
        if 'active_frame_task' in locals() and active_frame_task and not active_frame_task.done():
            active_frame_task.cancel()
        if cart_id:
            try:
                removed_active = ws_manager.disconnect_device(cart_id, websocket)
                # Only mark cart OFFLINE if this closing socket was still the active one;
                # if a newer socket has already replaced it, do NOT wipe its ONLINE state!
                if removed_active and cart_id not in ws_manager.device_connections:
                    clear_device_activity(cart_id, clear_preview=False)
                    offline_status = None
                    with open_ws_db_session(websocket) as disc_db:
                        db_cart = disc_db.query(Cart).filter(Cart.id == cart_id).first()
                        if db_cart:
                            db_cart.camera_status = "OFFLINE"
                            offline_status = db_cart.status
                            disc_db.commit()
                    if offline_status is not None:
                        await ws_manager.broadcast_to_admin("CART_STATUS_CHANGE", {
                            "cart_id": cart_id,
                            "cart_number": cart_number,
                            "camera_status": "OFFLINE",
                            "status": offline_status
                        })
                        await ws_manager.broadcast_to_cart(cart_id, "CART_CAMERA_STATUS", {
                            "cart_id": cart_id,
                            "camera_status": "OFFLINE",
                            "message": "Cart camera disconnected."
                        })
            except Exception as ex:
                logger.error(f"Error updating cart offline status: {ex}")
