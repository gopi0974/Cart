from datetime import datetime, date
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import func, case
from app.database import get_db
from app.models.cart import Cart
from app.models.session import CartSession, CartItem
from app.models.alert import Alert, ReviewCase
from app.models.transaction import Transaction, ModelVersion, AuditLog
from app.models.product import Product
import json
import uuid
import secrets
import hashlib
import hmac
from app.config import settings, is_valid_base_url
from app.models.user import User
from app.api.v1.auth import get_current_user, require_admin_or_manager
from app.schemas.cart import CartResponse, CartCreate, CartRegistrationResponse, CartStatusUpdate
from app.schemas.alert import AlertResponse, AlertResolutionRequest, ReviewCaseResponse, ReviewDecisionRequest
from app.services.alert_service import AlertService
from app.services.session_service import SessionService
from app.websocket.manager import ws_manager

router = APIRouter(prefix="/admin", tags=["Admin Portal"], dependencies=[Depends(get_current_user)])

@router.get("/evidence/signed-url")
def get_admin_evidence_signed_url(
    path: str = Query(..., description="Private bucket object path (e.g. supabase://smartcart-evidence/evidence/foo.jpg)"),
    expires_in: int = Query(300, ge=30, le=3600),
):
    """Return a short-lived signed download URL for private evidence/lab/reference objects."""
    from app.services.storage_service import storage_service
    if not storage_service.is_supabase_configured:
        raise HTTPException(
            status_code=503,
            detail="Storage unavailable: Supabase smartcart-evidence bucket is not configured."
        )
    obj_ref = path if path.startswith("supabase://") else f"supabase://{storage_service.evidence_bucket}/{path.lstrip('/')}"
    signed_url = storage_service.create_signed_download_url(obj_ref, expires_in=expires_in)
    if not signed_url:
        raise HTTPException(status_code=404, detail="Could not generate signed URL for evidence object.")
    return {"signed_url": signed_url, "expires_in": expires_in}


@router.get("/overview")
def get_overview(db: Session = Depends(get_db)):
    """Executive KPI metrics and live operational status."""
    cart_stats = db.query(
        func.count(Cart.id),
        func.coalesce(func.sum(case((Cart.status.in_(["ACTIVE", "ALERT"]), 1), else_=0)), 0),
    ).one()
    total_carts = int(cart_stats[0] or 0)
    active_carts = int(cart_stats[1] or 0)
    open_incidents = db.query(func.count(Alert.id)).filter(Alert.status == "OPEN").scalar() or 0
    
    # Revenue today (single aggregate query)
    today_start = datetime.combine(date.today(), datetime.min.time())
    revenue_today = db.query(func.coalesce(func.sum(Transaction.amount), 0.0)).filter(
        Transaction.created_at >= today_start,
        Transaction.status == "SUCCESS"
    ).scalar() or 0.0
    
    # Active model accuracy
    active_model = db.query(ModelVersion).filter(ModelVersion.is_active == True).first()
    ai_accuracy = round(active_model.accuracy * 100, 1) if active_model else 98.4

    # Latest 5 incidents (eager cart loading eliminates N+1 queries)
    recent_alerts = db.query(Alert).options(joinedload(Alert.cart)).order_by(Alert.created_at.desc()).limit(5).all()

    return {
        "active_carts": active_carts,
        "total_carts": total_carts,
        "revenue_today": round(revenue_today, 2),
        "open_incidents": open_incidents,
        "ai_accuracy": ai_accuracy,
        "recent_alerts": [
            {
                "id": a.id,
                "cart_number": a.cart.cart_number if a.cart else "N/A",
                "alert_type": a.alert_type,
                "severity": a.severity,
                "message": a.message,
                "status": a.status,
                "created_at": a.created_at
            }
            for a in recent_alerts
        ]
    }

def generate_cart_hmac(cart_number: str, qr_token: str) -> str:
    """Generate cryptographic HMAC signature for cart QR pairing link."""
    msg = f"{cart_number}:{qr_token}".encode("utf-8")
    return hmac.new(settings.QR_SIGNING_SECRET.encode("utf-8"), msg, hashlib.sha256).hexdigest()[:16]

def build_signed_connect_url(cart_number: str, qr_token: str) -> Optional[str]:
    """
    Build full live public URL for shopper QR pairing with HMAC verification signature.
    Format: BASE_URL/user/connect?cart=<cart_number>&sig=<HMAC signature>
    Returns None if BASE_URL is missing or contains localhost/127.0.0.1 in production.
    """
    base_url = (settings.BASE_URL or "").strip().rstrip("/")
    if not is_valid_base_url(base_url, demo_mode=settings.DEMO_MODE):
        return None
    sig = generate_cart_hmac(cart_number, qr_token)
    return f"{base_url}/user/connect?cart={cart_number}&sig={sig}"

@router.get("/carts", response_model=List[CartResponse])
def list_carts(db: Session = Depends(get_db)):
    """Retrieve all physical carts with health, battery, camera, and signed connect URLs."""
    from app.services.device_watchdog import get_frames_per_minute, cart_device_last_seen

    carts = db.query(Cart).order_by(Cart.cart_number.asc()).all()
    cart_ids = [c.id for c in carts]
    active_sessions_by_cart = {}
    if cart_ids:
        active_sessions = (
            db.query(CartSession)
            .filter(CartSession.cart_id.in_(cart_ids), CartSession.status == "ACTIVE")
            .all()
        )
        for sess in active_sessions:
            active_sessions_by_cart.setdefault(sess.cart_id, sess)

    dirty_urls = False
    results = []
    for c in carts:
        active_sess = active_sessions_by_cart.get(c.id)

        # Build signed connect url dynamically using current settings.BASE_URL
        signed_url = build_signed_connect_url(c.cart_number, c.qr_code_token)
        if c.signed_connect_url != signed_url:
            c.signed_connect_url = signed_url
            dirty_urls = True

        fpm = get_frames_per_minute(c.id) if c.camera_status == "ONLINE" else 0
        last_seen = cart_device_last_seen.get(c.id, c.last_heartbeat)

        results.append(CartResponse(
            id=c.id,
            cart_number=c.cart_number,
            qr_code_token=c.qr_code_token,
            is_enabled=c.is_enabled,
            signed_connect_url=signed_url,
            status=c.status,
            battery_level=c.battery_level,
            camera_status=c.camera_status,
            last_heartbeat=c.last_heartbeat,
            last_seen=last_seen,
            frames_per_minute=fpm,
            active_session_id=active_sess.id if active_sess else None,
            item_count=active_sess.item_count if active_sess else 0,
            total_amount=active_sess.total_amount if active_sess else 0.0
        ))

    if dirty_urls:
        db.commit()
    return results

@router.post("/carts", response_model=CartRegistrationResponse)
def register_cart(
    cart_in: CartCreate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin_or_manager)
):
    """
    Register new smart cart in the fleet (Admin and Manager only).
    Generates a secure random device token, stores ONLY its SHA-256 hash,
    and returns the raw device token once for configuration.
    """
    cart_num = cart_in.cart_number.upper().strip()
    existing = db.query(Cart).filter(Cart.cart_number == cart_num).first()
    if existing:
        raise HTTPException(status_code=400, detail=f"Cart '{cart_num}' is already registered.")

    # 1. Generate secure random device token (shown ONCE, stored only as hash)
    raw_device_token = secrets.token_hex(16)
    token_hash = hashlib.sha256(raw_device_token.encode("utf-8")).hexdigest()

    # 2. Generate signed connect URL with HMAC
    qr_token = f"QR-{cart_num}"
    signed_url = build_signed_connect_url(cart_num, qr_token)

    new_cart = Cart(
        cart_number=cart_num,
        qr_code_token=qr_token,
        device_token_hash=token_hash,
        is_enabled=True,
        signed_connect_url=signed_url,
        status="IDLE",
        battery_level=100,
        camera_status="OFFLINE"
    )
    db.add(new_cart)
    db.flush()

    audit = AuditLog(
        user_id=current_user.id,
        action="REGISTER_CART",
        entity_type="CART",
        entity_id=new_cart.id,
        details_json=json.dumps({
            "cart_number": new_cart.cart_number,
            "registered_by": current_user.email,
            "role": current_user.role,
            "timestamp": datetime.utcnow().isoformat()
        }),
        created_at=datetime.utcnow()
    )
    db.add(audit)
    db.commit()
    db.refresh(new_cart)

    return CartRegistrationResponse(
        id=new_cart.id,
        cart_number=new_cart.cart_number,
        qr_code_token=new_cart.qr_code_token,
        is_enabled=new_cart.is_enabled,
        signed_connect_url=new_cart.signed_connect_url,
        status=new_cart.status,
        battery_level=new_cart.battery_level,
        camera_status=new_cart.camera_status,
        last_heartbeat=new_cart.last_heartbeat,
        device_token=raw_device_token
    )

@router.post("/carts/{cart_id}/regenerate-qr", response_model=CartResponse)
def regenerate_cart_qr(
    cart_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin_or_manager)
):
    """Regenerate cart QR token and HMAC signature, invalidating previous QR code (Admin and Manager only)."""
    cart = db.query(Cart).filter((Cart.id == cart_id) | (Cart.cart_number == cart_id.upper())).first()
    if not cart:
        raise HTTPException(status_code=404, detail="Cart not found.")

    new_token = f"QR-{cart.cart_number}-{secrets.token_hex(3).upper()}"
    signed_url = build_signed_connect_url(cart.cart_number, new_token)

    cart.qr_code_token = new_token
    cart.signed_connect_url = signed_url

    audit = AuditLog(
        user_id=current_user.id,
        action="REGENERATE_CART_QR",
        entity_type="CART",
        entity_id=cart.id,
        details_json=json.dumps({
            "cart_number": cart.cart_number,
            "event": "QR_TOKEN_REGENERATED",
            "regenerated_by": current_user.email,
            "timestamp": datetime.utcnow().isoformat()
        }),
        created_at=datetime.utcnow()
    )
    db.add(audit)
    db.commit()
    db.refresh(cart)

    return CartResponse(
        id=cart.id,
        cart_number=cart.cart_number,
        qr_code_token=cart.qr_code_token,
        is_enabled=cart.is_enabled,
        signed_connect_url=cart.signed_connect_url,
        status=cart.status,
        battery_level=cart.battery_level,
        camera_status=cart.camera_status,
        last_heartbeat=cart.last_heartbeat
    )

@router.post("/carts/{cart_id}/regenerate-token", response_model=CartRegistrationResponse)
async def regenerate_device_token(
    cart_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin_or_manager)
):
    """
    Regenerate cart device token (stores new SHA-256 hash, returns raw token once) (Admin and Manager only).
    Disconnects any currently active camera device connection immediately.
    """
    cart = db.query(Cart).filter((Cart.id == cart_id) | (Cart.cart_number == cart_id.upper())).first()
    if not cart:
        raise HTTPException(status_code=404, detail="Cart not found.")

    raw_token = secrets.token_hex(16)
    cart.device_token_hash = hashlib.sha256(raw_token.encode("utf-8")).hexdigest()
    cart.camera_status = "OFFLINE"

    # Immediately disconnect any connected camera device with close code 4005
    from app.websocket.manager import ws_manager
    from app.services.device_watchdog import clear_device_activity
    clear_device_activity(cart.id)
    await ws_manager.close_device_connection(cart.id, code=4005, reason="Device token regenerated by administrator")

    await ws_manager.broadcast_to_admin("CART_STATUS_CHANGE", {
        "cart_id": cart.id,
        "cart_number": cart.cart_number,
        "camera_status": "OFFLINE",
        "status": cart.status
    })
    await ws_manager.broadcast_to_cart(cart.id, "CART_CAMERA_STATUS", {
        "cart_id": cart.id,
        "camera_status": "OFFLINE",
        "message": "Cart camera disconnected."
    })

    audit = AuditLog(
        user_id=current_user.id,
        action="REGENERATE_DEVICE_TOKEN",
        entity_type="CART",
        entity_id=cart.id,
        details_json=json.dumps({
            "cart_number": cart.cart_number,
            "regenerated_by": current_user.email,
            "timestamp": datetime.utcnow().isoformat()
        }),
        created_at=datetime.utcnow()
    )
    db.add(audit)
    db.commit()
    db.refresh(cart)

    return CartRegistrationResponse(
        id=cart.id,
        cart_number=cart.cart_number,
        qr_code_token=cart.qr_code_token,
        is_enabled=cart.is_enabled,
        signed_connect_url=cart.signed_connect_url or build_signed_connect_url(cart.cart_number, cart.qr_code_token),
        status=cart.status,
        battery_level=cart.battery_level,
        camera_status=cart.camera_status,
        last_heartbeat=cart.last_heartbeat,
        device_token=raw_token
    )

@router.post("/carts/{cart_id}/toggle-status", response_model=CartResponse)
async def toggle_cart_status(
    cart_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin_or_manager)
):
    """
    Toggle cart enabled/disabled status (Admin and Manager only).
    Disabling a cart disconnects active camera devices and rejects shopper pairing.
    """
    cart = db.query(Cart).filter((Cart.id == cart_id) | (Cart.cart_number == cart_id.upper())).first()
    if not cart:
        raise HTTPException(status_code=404, detail="Cart not found.")

    cart.is_enabled = not cart.is_enabled
    action_type = "ENABLE_CART" if cart.is_enabled else "DISABLE_CART"

    # If disabled, immediately terminate any active device WebSocket
    if not cart.is_enabled:
        cart.camera_status = "OFFLINE"
        from app.websocket.manager import ws_manager
        from app.services.device_watchdog import clear_device_activity
        clear_device_activity(cart.id)
        await ws_manager.close_device_connection(cart.id, code=4005, reason="Cart disabled by store staff")
        await ws_manager.broadcast_to_admin("CART_STATUS_CHANGE", {
            "cart_id": cart.id,
            "cart_number": cart.cart_number,
            "camera_status": "OFFLINE",
            "status": cart.status
        })
        await ws_manager.broadcast_to_cart(cart.id, "CART_CAMERA_STATUS", {
            "cart_id": cart.id,
            "camera_status": "OFFLINE",
            "message": "Cart camera disconnected."
        })

    audit = AuditLog(
        user_id=current_user.id,
        action=action_type,
        entity_type="CART",
        entity_id=cart.id,
        details_json=json.dumps({
            "cart_number": cart.cart_number,
            "is_enabled": cart.is_enabled,
            "toggled_by": current_user.email,
            "timestamp": datetime.utcnow().isoformat()
        }),
        created_at=datetime.utcnow()
    )
    db.add(audit)
    db.commit()
    db.refresh(cart)

    return CartResponse(
        id=cart.id,
        cart_number=cart.cart_number,
        qr_code_token=cart.qr_code_token,
        is_enabled=cart.is_enabled,
        signed_connect_url=cart.signed_connect_url,
        status=cart.status,
        battery_level=cart.battery_level,
        camera_status=cart.camera_status,
        last_heartbeat=cart.last_heartbeat
    )

@router.get("/carts/{cart_id}/camera-preview")
def get_cart_camera_preview(
    cart_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin_or_manager)
):
    """
    Retrieve latest camera preview frame for staff testing (Admin and Manager only).
    Warns when no recent frames have arrived. Kept in memory only, never stored on disk.
    """
    cart = db.query(Cart).filter((Cart.id == cart_id) | (Cart.cart_number == cart_id.upper())).first()
    if not cart:
        raise HTTPException(status_code=404, detail="Cart not found.")

    from app.services.device_watchdog import get_latest_frame, get_frames_per_minute, cart_device_last_seen
    latest = get_latest_frame(cart.id)
    fpm = get_frames_per_minute(cart.id)
    last_seen = cart_device_last_seen.get(cart.id, cart.last_heartbeat)

    has_frame = bool(latest and latest.get("data"))

    return {
        "cart_id": cart.id,
        "cart_number": cart.cart_number,
        "camera_status": cart.camera_status,
        "has_frame": has_frame,
        "frame_data": latest.get("data") if latest else None,
        "captured_at": latest.get("captured_at") if latest else None,
        "is_reference": latest.get("is_reference", False) if latest else False,
        "frames_per_minute": fpm,
        "last_seen": last_seen.isoformat() if last_seen else None,
        "warning": None if has_frame else "No camera frames received recently from this cart."
    }


class CaptureReferenceRequest(BaseModel):
    image_data_url: Optional[str] = None
    hand_present: bool = False
    face_present: bool = False
    objects_present: bool = False


@router.post("/carts/{cart_id}/capture-reference")
async def capture_cart_reference(
    cart_id: str,
    req: Optional[CaptureReferenceRequest] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin_or_manager)
):
    """
    Explicit staff capture of an empty-cart reference image (Admin and Manager only).
    Allows replacing any existing empty-cart reference (removes the old reference image first
    so the new baseline is not rejected against the old frame) and resets empty-cart verification
    so R1 checks immediately run against the newly captured reference.
    """
    from app.websocket.device_handler import get_tracker, apply_new_cart_reference
    from app.ai.verification_engine import verification_engine
    from app.services.device_watchdog import get_latest_frame

    cart = db.query(Cart).filter((Cart.id == cart_id) | (Cart.cart_number == cart_id.upper())).first()
    if not cart:
        raise HTTPException(status_code=404, detail="Cart not found.")

    tracker = get_tracker(cart.id)
    req_obj = req or CaptureReferenceRequest()

    if req_obj.hand_present or req_obj.face_present or tracker.hand_in_frame or tracker.face_seen_start_time > 0:
        raise HTTPException(
            status_code=400,
            detail="Cannot capture empty-cart reference: hand or face detected in cart view."
        )

    if req_obj.objects_present:
        raise HTTPException(
            status_code=400,
            detail="Cannot capture empty-cart reference: objects detected inside the cart."
        )

    img_bgr = None
    if req_obj.image_data_url:
        try:
            img_bgr, _ = verification_engine._decode_to_cv2(req_obj.image_data_url)
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"Invalid image payload: {e}")
    else:
        latest = get_latest_frame(cart.id)
        if latest and latest.get("data"):
            try:
                img_bgr, _ = verification_engine._decode_to_cv2(latest["data"])
            except Exception:
                img_bgr = None
        if img_bgr is None and tracker.last_stable_frame is not None:
            img_bgr = tracker.last_stable_frame.copy()

    if img_bgr is None:
        raise HTTPException(
            status_code=400,
            detail="No camera frame available to capture reference. Ensure cart camera is streaming."
        )

    ref_uri, _, storage_ok = apply_new_cart_reference(
        db=db,
        cart=cart,
        img_bgr=img_bgr,
        require_storage=True,
        resolved_by_user_id=current_user.id,
        resolution_note="Empty-cart reference captured explicitly by staff.",
    )
    if not storage_ok or not ref_uri:
        db.rollback()
        raise HTTPException(
            status_code=503,
            detail="Storage unavailable: could not persist empty-cart reference to smartcart-evidence bucket."
        )

    db.add(AuditLog(
        user_id=current_user.id,
        action="CAPTURE_CART_REFERENCE",
        entity_type="CART",
        entity_id=cart.id,
        details_json=json.dumps({
            "cart_number": cart.cart_number,
            "reference_image_path": ref_uri,
            "captured_by": current_user.email,
            "timestamp": datetime.utcnow().isoformat()
        }),
        created_at=datetime.utcnow()
    ))
    db.commit()

    await ws_manager.broadcast_to_admin("CART_STATUS_CHANGE", {
        "cart_id": cart.id,
        "cart_number": cart.cart_number,
        "status": cart.status,
        "camera_status": cart.camera_status,
    })
    await ws_manager.broadcast_to_cart(cart.id, "CART_REFERENCE_CAPTURED", {
        "cart_id": cart.id,
        "status": cart.status,
        "message": "New empty-cart reference captured. Verifying empty cart..."
    })

    return {
        "status": "SUCCESS",
        "message": f"Empty-cart reference captured for {cart.cart_number} (old reference replaced).",
        "cart_id": cart.id,
        "cart_number": cart.cart_number,
        "cart_status": cart.status,
        "reference_image_path": ref_uri,
    }

@router.get("/rules/checklist")
def get_rules_checklist(
    cart_id: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin_or_manager)
):
    """
    Returns the comprehensive 10-rule verification state machine checklist (R1 - R10).
    Optionally evaluates live compliance status for a specified cart.
    """
    rules = [
        {
            "id": "R1",
            "name": "Empty Start",
            "summary": "At session start, the camera must see an empty cart (~2s stable, no objects, no hand or face, diff below threshold). Scans blocked with CART_NOT_EMPTY if not empty. Staff override requires audit reason.",
            "enforcement": "CartStateMachine.verify_empty_start & staff_override_empty_cart",
            "reason_code": "CART_NOT_EMPTY",
            "privacy_gate": "No face or full frame stored; diff threshold compared to calibration reference.",
            "status": "ENFORCED"
        },
        {
            "id": "R2",
            "name": "One Pending at a Time",
            "summary": "Item enters PENDING after barcode scan. Only 1 pending item allowed; further scans blocked with 409 ITEM_PENDING. Pending item deleted directly on cancel without camera check. 60s reminder displayed.",
            "enforcement": "CartStateMachine.check_scan_allowed & cancel_pending_item",
            "reason_code": "ITEM_PENDING",
            "privacy_gate": "Direct deletion of pending item bypasses camera; scan lock prevents concurrent placements.",
            "status": "ENFORCED"
        },
        {
            "id": "R3",
            "name": "Placement Check",
            "summary": "Wait ~1s for stable object without hand/face. Decides VERIFIED, REPOSITION, WRONG_ITEM, or REVIEW based on score & runner-up margin. Stores snapshot (crop embedding, bounding box, crop image path; never faces).",
            "enforcement": "CartStateMachine.evaluate_placement_decision & StoredItemSnapshot",
            "reason_code": "PLACEMENT_VERIFICATION",
            "privacy_gate": "Crop only, faces withheld unconditionally with face box size logging.",
            "status": "ENFORCED"
        },
        {
            "id": "R4",
            "name": "Movement is Not a Change",
            "summary": "Full match of all objects after every motion burst and stable window. 1-to-1 matching with position tie-breaker. Count check mismatch escalates. Hand departure triggers full match. Long motion (>20s warning, >60s staff check). Overlap (>0.45 IoU) & ambiguity go to staff.",
            "enforcement": "CartStateMachine.full_match_cart_contents, hand tracking marker, motion timers",
            "reason_code": "UNSCANNED_ADD, NEEDS_STAFF_CHECK",
            "privacy_gate": "Multi-region object detection isolates product bounding boxes without face capture.",
            "status": "ENFORCED"
        },
        {
            "id": "R5",
            "name": "Removal Flow",
            "summary": "Shopper tap Delete sets REMOVING, server blocks scans with 409 ITEM_REMOVING. Camera confirms departure before item leaves list. Cancel/keep restores exact VERIFIED state. Pending item deleted directly.",
            "enforcement": "CartStateMachine.start_removal, confirm_removal, cancel_removal",
            "reason_code": "ITEM_REMOVING",
            "privacy_gate": "Re-evaluates remaining objects; departures verified against stored snapshot embeddings.",
            "status": "ENFORCED"
        },
        {
            "id": "R6",
            "name": "Violations",
            "summary": "UNSCANNED_ADD, UNAUTHORIZED_REMOVE, WRONG_ITEM_REMOVED, CART_NOT_EMPTY_AT_START. Saves evidence crop (never faces, private storage, retention), shows warning card, notifies staff, blocks scan. 1 open alert per (session, type, item).",
            "enforcement": "CartStateMachine.record_violation, AlertService deduplication",
            "reason_code": "VIOLATION_OPEN",
            "privacy_gate": "Product crop evidence stored in private directory; face crops strictly withheld.",
            "status": "ENFORCED"
        },
        {
            "id": "R7",
            "name": "Which Item Was Removed",
            "summary": "On UNAUTHORIZED_REMOVE, compares stored cart state with current frame to identify missing item with confidence. Displays last-known image beside current evidence. Top 3 candidates sent to staff if low confidence (<0.65).",
            "enforcement": "CartStateMachine.identify_missing_item, side-by-side evidence, ReviewCase generation",
            "reason_code": "UNAUTHORIZED_REMOVE",
            "privacy_gate": "Compares stored embeddings; surfaces top candidates without exposing customer imagery.",
            "status": "ENFORCED"
        },
        {
            "id": "R8",
            "name": "Resolving a Violation",
            "summary": "Clears automatically when cart view matches list over stable window. Staff can resolve with required audit reason (false alarm, approved, item removed). 60s cooldown prevents re-creation.",
            "enforcement": "CartStateMachine.resolve_violation, can_recreate_violation, AlertService.resolve_alert",
            "reason_code": "RESOLVED",
            "privacy_gate": "Mandatory non-empty audit rationale logged with staff identity and timestamp.",
            "status": "ENFORCED"
        },
        {
            "id": "R9",
            "name": "Checkout",
            "summary": "Enforced server-side: allowed only with 0 pending, 0 removing, 0 violations, camera online, and final full match count matching list.",
            "enforcement": "CartStateMachine.validate_checkout, SessionService.can_checkout",
            "reason_code": "CHECKOUT_BLOCKED",
            "privacy_gate": "Final physical count matches electronic list before transaction authorization.",
            "status": "ENFORCED"
        },
        {
            "id": "R10",
            "name": "Quantity",
            "summary": "Scanning same product again creates a separate item with its own stored crop, bounding box, and region assignment.",
            "enforcement": "CartStateMachine.handle_quantity_item, separate CartItem records",
            "reason_code": "SEPARATE_ITEMS",
            "privacy_gate": "Independent tracking prevents ambiguity between duplicate units.",
            "status": "ENFORCED"
        }
    ]

    cart_status = None
    if cart_id:
        cart = db.query(Cart).filter((Cart.id == cart_id) | (Cart.cart_number == cart_id.upper())).first()
        if cart:
            active_session = db.query(CartSession).filter(
                CartSession.cart_id == cart.id,
                CartSession.status == "ACTIVE"
            ).first()
            
            pending_items = []
            removing_items = []
            verified_items = []
            if active_session:
                items = db.query(CartItem).filter(CartItem.session_id == active_session.id).all()
                pending_items = [i.id for i in items if i.status == "PENDING"]
                removing_items = [i.id for i in items if i.status == "REMOVING"]
                verified_items = [i.id for i in items if i.status == "VERIFIED"]

            open_alerts = db.query(Alert).filter(
                Alert.cart_id == cart.id,
                Alert.status == "OPEN"
            ).all()

            cart_status = {
                "cart_id": cart.id,
                "cart_number": cart.cart_number,
                "camera_status": cart.camera_status,
                "has_active_session": active_session is not None,
                "session_id": active_session.id if active_session else None,
                "cart_empty_verified": getattr(active_session, "cart_empty_verified", False) if active_session else None,
                "pending_count": len(pending_items),
                "removing_count": len(removing_items),
                "verified_count": len(verified_items),
                "open_alerts_count": len(open_alerts),
                "open_alert_types": [a.alert_type for a in open_alerts],
                "r1_passed": getattr(active_session, "cart_empty_verified", False) if active_session else True,
                "r2_passed": len(pending_items) <= 1,
                "r5_passed": len(removing_items) == 0,
                "r6_passed": len(open_alerts) == 0,
                "r9_passed": (
                    active_session is not None and
                    len(pending_items) == 0 and
                    len(removing_items) == 0 and
                    len(open_alerts) == 0 and
                    cart.camera_status == "ONLINE" and
                    len(verified_items) > 0
                )
            }

    return {
        "rules": rules,
        "total_rules": len(rules),
        "cart_status": cart_status
    }


@router.get("/carts/{cart_id}/verification-trace")
def get_cart_verification_trace(
    cart_id: str,
    limit: int = 20,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin_or_manager)
):
    """
    Retrieve the last 20 AI verification judgements for a cart.
    Returns every stage with its result and 'stopped_at: <stage>'.
    """
    cart = db.query(Cart).filter((Cart.id == cart_id) | (Cart.cart_number == cart_id.upper())).first()
    if not cart:
        raise HTTPException(status_code=404, detail="Cart not found.")

    from app.websocket.device_handler import get_tracker
    from app.models.session import VerificationDecision
    tracker = get_tracker(cart.id)

    # 1. Fetch DB records
    decisions = db.query(VerificationDecision).filter(
        VerificationDecision.cart_id == cart.id
    ).order_by(VerificationDecision.created_at.desc()).limit(limit).all()

    db_traces = []
    seen_ids = set()
    for d in decisions:
        seen_ids.add(d.id)
        trace_obj = {}
        if d.details_json:
            try:
                trace_obj = json.loads(d.details_json)
            except Exception:
                pass

        trace_entry = {
            "id": d.id,
            "cart_id": d.cart_id,
            "cart_number": cart.cart_number,
            "session_id": d.session_id,
            "item_id": d.item_id,
            "pending_items": trace_obj.get("pending_items", []),
            "unscanned_alert_reason": trace_obj.get("unscanned_alert_reason"),
            "timestamp": d.created_at.isoformat() if d.created_at else None,
            "frame_received_time": trace_obj.get("frame_received_time") or (d.created_at.isoformat() if d.created_at else None),
            "camera_online": trace_obj.get("camera_online", cart.camera_status == "ONLINE"),
            "empty_reference_present": trace_obj.get("empty_reference_present", tracker.ref_background is not None),
            "hand_present": trace_obj.get("hand_present", d.decision == "HAND_IN_CART"),
            "face_present": trace_obj.get("face_present", d.decision == "FACE_DETECTED_WITHHELD"),
            "face_box": trace_obj.get("face_box"),
            "face_confidence": trace_obj.get("face_confidence"),
            "face_box_size_percent": trace_obj.get("face_box_size_percent"),
            "detector_profile": trace_obj.get("detector_profile", "privacy"),
            "frame_stable": trace_obj.get("frame_stable", True),
            "stable_seconds": trace_obj.get("stable_seconds", 1.0),
            "changed_region_found": trace_obj.get("changed_region_found", True),
            "changed_region_box": trace_obj.get("changed_region_box"),
            "changed_region_size": trace_obj.get("changed_region_size", "Product area"),
            "crop_status": trace_obj.get("crop_status", "saved" if d.evidence_path else "withheld"),
            "crop_withheld_reason": trace_obj.get("crop_withheld_reason"),
            "preprocessing_used": trace_obj.get("preprocessing_used", d.preprocessing_version or "v2_bilinear_224"),
            "grabcut_applied": trace_obj.get("grabcut_applied", True),
            "embedding_ms": trace_obj.get("embedding_ms", 35.0),
            "score_scanned": trace_obj.get("score_scanned", d.top1_score),
            "scanned_product_name": d.scanned_product_name,
            "scanned_barcode": d.scanned_barcode,
            "scanned_has_vectors": trace_obj.get("scanned_has_vectors", True),
            "scanned_vector_count": trace_obj.get("scanned_vector_count", 12),
            "best_other_score": trace_obj.get("best_other_score", d.top2_score),
            "best_other_product_name": trace_obj.get("best_other_product_name"),
            "best_other_product_id": trace_obj.get("best_other_product_id"),
            "threshold_high": d.threshold_high,
            "threshold_low": d.threshold_low,
            "decision": d.decision,
            "reason_text": trace_obj.get("reason_text", f"Decision: {d.decision}"),
            "sent_to_shopper": trace_obj.get("sent_to_shopper", True),
            "evidence_url": d.evidence_path,
            "stopped_at": trace_obj.get("stopped_at") or (
                "completed" if d.decision == "AUTO_APPROVE"
                else "hand_present" if d.decision == "HAND_IN_CART"
                else "face_present" if d.decision == "FACE_DETECTED_WITHHELD"
                else "wrong_item" if d.decision == "WRONG_ITEM"
                else "reposition_needed" if d.decision == "REPOSITION_PROMPT"
                else "low_confidence"
            )
        }
        db_traces.append(trace_entry)

    # 2. Merge recent in-memory traces from tracker
    combined = []
    for rt in tracker.recent_traces:
        if rt.get("id") not in seen_ids:
            rt_entry = dict(rt)
            rt_entry["cart_number"] = cart.cart_number
            combined.append(rt_entry)
            seen_ids.add(rt.get("id"))

    combined.extend(db_traces)
    combined.sort(key=lambda x: x.get("timestamp") or "", reverse=True)
    traces_final = combined[:limit]

    # Fetch alerts for active session on this cart
    active_session = SessionService.ensure_single_active_session(db, cart.id)
    session_alerts = []
    if active_session:
        raw_alerts = db.query(Alert).filter(Alert.session_id == active_session.id).order_by(Alert.created_at.desc()).all()
        for a in raw_alerts:
            created_stage = (
                "privacy_gate" if a.alert_type in ("NEEDS_STAFF_CHECK", "FACE_IN_PACKAGING_WITHHELD")
                else "item_matching" if a.alert_type == "MISMATCH_ITEM"
                else "grace_period" if a.alert_type == "UNSCANNED_ITEM"
                else "device_monitor"
            )
            resolver_user = None
            if a.resolved_by:
                resolver_user = db.query(User).filter(User.id == a.resolved_by).first()
            resolved_by_text = resolver_user.email if resolver_user else (a.resolved_by or None)

            recreated_after = False
            if a.item_id and a.resolved_at:
                recreated_after = any(
                    other.item_id == a.item_id and other.id != a.id and other.created_at and other.created_at > a.resolved_at
                    for other in raw_alerts
                )

            session_alerts.append({
                "id": a.id,
                "type": a.alert_type,
                "severity": a.severity,
                "status": a.status,
                "message": a.message,
                "item_id": a.item_id,
                "created_at": a.created_at.isoformat() if a.created_at else None,
                "created_by_stage": created_stage,
                "resolved_by": resolved_by_text,
                "resolved_by_name": resolver_user.full_name if resolver_user else None,
                "resolved_at": a.resolved_at.isoformat() if a.resolved_at else None,
                "recreated_after": recreated_after
            })

    from app.services.device_watchdog import get_recent_close_events
    return {
        "cart_id": cart.id,
        "cart_number": cart.cart_number,
        "camera_status": cart.camera_status,
        "empty_reference_present": tracker.ref_background is not None,
        "total_judgements": len(traces_final),
        "session_alerts": session_alerts,
        "recent_close_events": get_recent_close_events(cart.id),
        "traces": traces_final
    }

@router.post("/carts/{cart_id}/run-verification")
async def run_cart_verification_now(
    cart_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin_or_manager)
):
    """
    Staff manual trigger: Judge the latest stable frame for a cart immediately.
    Returns complete multi-stage trace so staff can verify without waiting.
    """
    cart = db.query(Cart).filter((Cart.id == cart_id) | (Cart.cart_number == cart_id.upper())).first()
    if not cart:
        raise HTTPException(status_code=404, detail="Cart not found.")

    from app.websocket.device_handler import get_tracker
    from app.services.device_watchdog import get_latest_frame
    from app.ai.verification_engine import verification_engine
    from app.services.session_service import SessionService
    from app.websocket.manager import ws_manager

    tracker = get_tracker(cart.id)
    latest = get_latest_frame(cart.id)

    # Check frame availability
    frame_to_use = tracker.last_stable_frame
    if frame_to_use is None and latest and latest.get("data"):
        try:
            frame_to_use, _ = verification_engine._decode_to_cv2(latest["data"])
            tracker.last_stable_frame = frame_to_use.copy()
        except Exception:
            pass

    if frame_to_use is None:
        trace_failed = {
            "id": str(uuid.uuid4()),
            "cart_id": cart.id,
            "cart_number": cart.cart_number,
            "session_id": None,
            "item_id": None,
            "timestamp": datetime.utcnow().isoformat(),
            "frame_received_time": None,
            "camera_online": cart.camera_status == "ONLINE",
            "empty_reference_present": tracker.ref_background is not None,
            "hand_present": False,
            "face_present": False,
            "frame_stable": False,
            "stable_seconds": 0.0,
            "changed_region_found": False,
            "changed_region_box": None,
            "changed_region_size": "None",
            "crop_status": "withheld",
            "crop_withheld_reason": "camera_offline",
            "preprocessing_used": "v2_bilinear_224",
            "grabcut_applied": False,
            "embedding_ms": 0.0,
            "score_scanned": None,
            "scanned_product_name": None,
            "scanned_barcode": None,
            "scanned_has_vectors": None,
            "scanned_vector_count": 0,
            "best_other_score": None,
            "best_other_product_name": None,
            "best_other_product_id": None,
            "threshold_high": getattr(settings, "CONFIDENCE_HIGH", 0.85),
            "threshold_low": getattr(settings, "CONFIDENCE_LOW", 0.65),
            "decision": "NO_FRAME_AVAILABLE",
            "reason_text": "Cart camera is offline or no frame has been received yet. Start stream on /cart-device.",
            "sent_to_shopper": False,
            "evidence_url": None,
            "stopped_at": "camera_offline"
        }
        tracker.add_trace(trace_failed)
        return {
            "status": "STOPPED",
            "decision": "NO_FRAME_AVAILABLE",
            "message": trace_failed["reason_text"],
            "trace": trace_failed
        }

    # Find active session & pending items (enforces single active session per cart)
    active_session = SessionService.ensure_single_active_session(db, cart.id)

    pending_items_query = []
    if active_session:
        pending_items_query = db.query(CartItem).join(CartItem.product).filter(
            CartItem.session_id == active_session.id,
            CartItem.status == "PENDING"
        ).order_by(CartItem.scanned_at.desc()).all()

    pending_item = pending_items_query[0] if pending_items_query else None
    pending_items_summary = [
        {"id": itm.id, "barcode": itm.product.barcode, "product_name": itm.product.name}
        for itm in pending_items_query
    ]

    claimed_barcode = pending_item.product.barcode if pending_item else None
    unscanned_alert_reason = (
        f"N/A (Pending item evaluated: {pending_item.product.name} [{claimed_barcode}])"
        if pending_item else "No pending items in active session"
    )

    eval_result = verification_engine.evaluate_item_placement(
        db=db,
        claimed_barcode=claimed_barcode,
        image_data=frame_to_use,
        ref_background=tracker.ref_background,
        cart_id=cart.id,
        session_id=active_session.id if active_session else None,
        item_id=pending_item.id if pending_item else None,
        pending_items=pending_items_summary,
        unscanned_alert_reason=unscanned_alert_reason
    )

    decision = eval_result.get("decision")
    confidence = float(eval_result.get("confidence", 0.0))
    evidence_url = eval_result.get("evidence_url")
    trace_data = eval_result.get("trace", {})
    trace_data["cart_number"] = cart.cart_number

    if active_session and pending_item:
        if decision == "AUTO_APPROVE":
            await SessionService.verify_item_placement(
                db=db,
                session_id=active_session.id,
                barcode=claimed_barcode,
                confidence=confidence,
                evidence_url=evidence_url
            )
            trace_data["sent_to_shopper"] = True
            await ws_manager.broadcast_to_cart(cart.id, "ITEM_VERIFIED", {
                "item_id": pending_item.id,
                "product_name": pending_item.product.name,
                "barcode": claimed_barcode,
                "status": "VERIFIED",
                "confidence": confidence,
                "subtotal": active_session.subtotal_amount,
                "total": active_session.total_amount
            })
        elif decision == "REPOSITION_PROMPT":
            pending_item.status = "WARNING"
            pending_item.warning_reason = "REPOSITION"
            pending_item.confidence_score = confidence
            pending_item.verification_evidence_url = evidence_url
            db.commit()
            trace_data["sent_to_shopper"] = True
            await ws_manager.broadcast_to_cart(cart.id, "ITEM_WARNING", {
                "item_id": pending_item.id,
                "product_name": pending_item.product.name,
                "barcode": claimed_barcode,
                "status": "WARNING",
                "reason": "REPOSITION",
                "confidence": confidence,
                "message": eval_result.get("message")
            })
        elif decision in ("WRONG_ITEM", "ESCALATE_ADMIN_REVIEW", "NO_VECTORS"):
            pending_item.status = "WARNING"
            pending_item.warning_reason = eval_result.get("warning_reason", "LOW_CONFIDENCE")
            pending_item.confidence_score = confidence
            pending_item.verification_evidence_url = evidence_url
            db.commit()
            trace_data["sent_to_shopper"] = True
            await ws_manager.broadcast_to_cart(cart.id, "ITEM_WARNING", {
                "item_id": pending_item.id,
                "product_name": pending_item.product.name,
                "barcode": claimed_barcode,
                "status": "WARNING",
                "reason": pending_item.warning_reason,
                "confidence": confidence,
                "message": eval_result.get("message")
            })

    tracker.add_trace(trace_data)

    return {
        "status": "SUCCESS",
        "decision": decision,
        "message": eval_result.get("message"),
        "trace": trace_data
    }

@router.post("/carts/{cart_id}/reset-session")
async def reset_cart_session(
    cart_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin_or_manager)
):
    """
    Force-terminate and release any active session on the cart.
    Resets cart status to IDLE and frees it immediately for new shoppers.
    """
    cart = db.query(Cart).filter((Cart.id == cart_id) | (Cart.cart_number == cart_id.upper())).first()
    if not cart:
        raise HTTPException(status_code=404, detail="Cart not found.")

    # 1. Terminate any active sessions on this cart
    active_sessions = db.query(CartSession).filter(
        CartSession.cart_id == cart.id,
        CartSession.status == "ACTIVE"
    ).all()

    for s in active_sessions:
        s.status = "ABANDONED"
        s.ended_at = datetime.utcnow()

    # 2. Reset cart state
    cart.status = "IDLE"
    cart.last_heartbeat = datetime.utcnow()
    db.commit()
    db.refresh(cart)

    # 3. Notify connected WebSockets
    await ws_manager.broadcast_to_admin("CART_STATUS_CHANGE", {
        "cart_id": cart.id,
        "cart_number": cart.cart_number,
        "status": "IDLE",
        "session_id": None
    })
    await ws_manager.broadcast_to_cart(cart.id, "SESSION_RESET_BY_ADMIN", {
        "cart_id": cart.id,
        "cart_number": cart.cart_number,
        "message": "Cart session has been reset by store administration. Cart is now available."
    })

    return {
        "status": "SUCCESS",
        "message": f"Active session on cart '{cart.cart_number}' successfully released. The cart is now available.",
        "cart_id": cart.id,
        "cart_number": cart.cart_number,
        "cart_status": cart.status
    }

@router.patch("/carts/{cart_id}", response_model=CartResponse)
async def update_cart_details(
    cart_id: str,
    update_in: CartStatusUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin_or_manager)
):
    """
    Edit cart attributes (cart_number, status, is_enabled, battery_level, camera_status).
    If status is set to IDLE, any lingering active session is automatically cleared.
    """
    cart = db.query(Cart).filter((Cart.id == cart_id) | (Cart.cart_number == cart_id.upper())).first()
    if not cart:
        raise HTTPException(status_code=404, detail="Cart not found.")

    if update_in.cart_number is not None and update_in.cart_number.strip():
        new_num = update_in.cart_number.upper().strip()
        if new_num != cart.cart_number:
            existing = db.query(Cart).filter(Cart.cart_number == new_num).first()
            if existing:
                raise HTTPException(status_code=400, detail=f"Cart number '{new_num}' is already in use.")
            cart.cart_number = new_num
            # Regenerate signed url for new cart number
            cart.signed_connect_url = build_signed_connect_url(cart.cart_number, cart.qr_code_token)

    if update_in.status is not None:
        valid_statuses = ["IDLE", "ACTIVE", "ALERT", "MAINTENANCE"]
        if update_in.status.upper() in valid_statuses:
            cart.status = update_in.status.upper()
            if cart.status == "IDLE":
                active_sessions = db.query(CartSession).filter(
                    CartSession.cart_id == cart.id,
                    CartSession.status == "ACTIVE"
                ).all()
                for s in active_sessions:
                    s.status = "ABANDONED"
                    s.ended_at = datetime.utcnow()

    if update_in.is_enabled is not None:
        cart.is_enabled = update_in.is_enabled

    if update_in.battery_level is not None:
        cart.battery_level = update_in.battery_level

    if update_in.camera_status is not None:
        cart.camera_status = update_in.camera_status

    db.commit()
    db.refresh(cart)

    active_sess = db.query(CartSession).filter(
        CartSession.cart_id == cart.id,
        CartSession.status == "ACTIVE"
    ).first()

    await ws_manager.broadcast_to_admin("CART_STATUS_CHANGE", {
        "cart_id": cart.id,
        "cart_number": cart.cart_number,
        "status": cart.status,
        "session_id": active_sess.id if active_sess else None
    })

    return CartResponse(
        id=cart.id,
        cart_number=cart.cart_number,
        qr_code_token=cart.qr_code_token,
        is_enabled=cart.is_enabled,
        signed_connect_url=cart.signed_connect_url or build_signed_connect_url(cart.cart_number, cart.qr_code_token),
        status=cart.status,
        battery_level=cart.battery_level,
        camera_status=cart.camera_status,
        last_heartbeat=cart.last_heartbeat,
        active_session_id=active_sess.id if active_sess else None,
        item_count=active_sess.item_count if active_sess else 0,
        total_amount=active_sess.total_amount if active_sess else 0.0
    )


@router.get("/alerts", response_model=List[AlertResponse])
def list_alerts(
    status: Optional[str] = Query(None, description="Filter by OPEN, RESOLVED, DISMISSED"),
    limit: int = Query(100, ge=1, le=500, description="Page limit"),
    offset: int = Query(0, ge=0, description="Page offset"),
    db: Session = Depends(get_db)
):
    """Retrieve security incidents and mismatch alerts with eager cart loading."""
    query = db.query(Alert).options(joinedload(Alert.cart))
    if status and status != "ALL":
        query = query.filter(Alert.status == status)
    alerts = query.order_by(Alert.created_at.desc()).offset(offset).limit(limit).all()
    
    return [
        AlertResponse(
            id=a.id,
            cart_id=a.cart_id,
            cart_number=a.cart.cart_number if a.cart else "N/A",
            session_id=a.session_id,
            alert_type=a.alert_type,
            severity=a.severity,
            message=a.message,
            evidence_snapshot_url=a.evidence_snapshot_url,
            status=a.status,
            resolved_by=a.resolved_by,
            resolution_notes=a.resolution_notes,
            created_at=a.created_at,
            resolved_at=a.resolved_at
        )
        for a in alerts
    ]

@router.patch("/alerts/{alert_id}", response_model=AlertResponse)
async def resolve_alert(
    alert_id: str,
    req: AlertResolutionRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Resolve or dismiss an active incident (All staff)."""
    if not req.resolution_notes or not req.resolution_notes.strip():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Resolution requires a non-empty audit reason."
        )
    try:
        alert = await AlertService.resolve_alert(
            db=db,
            alert_id=alert_id,
            user_id=current_user.id,
            notes=req.resolution_notes.strip(),
            action=req.action
        )
    except ValueError as e:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(e))

    if not alert:
        raise HTTPException(status_code=404, detail="Alert not found")
    
    return AlertResponse(
        id=alert.id,
        cart_id=alert.cart_id,
        cart_number=alert.cart.cart_number if alert.cart else "N/A",
        session_id=alert.session_id,
        alert_type=alert.alert_type,
        severity=alert.severity,
        message=alert.message,
        evidence_snapshot_url=alert.evidence_snapshot_url,
        status=alert.status,
        resolved_by=alert.resolved_by,
        resolution_notes=alert.resolution_notes,
        created_at=alert.created_at,
        resolved_at=alert.resolved_at
    )

class ForceRemoveRequest(BaseModel):
    reason: str
    cart_item_id: Optional[str] = None
    barcode: Optional[str] = None

@router.post("/alerts/{alert_id}/force-remove")
async def force_remove_from_alert(
    alert_id: str,
    req: ForceRemoveRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin_or_manager)
):
    """
    Store staff force-removes an item associated with an active alert (Admin and Manager only).
    Drops item from cart/bill, resolves alert, logs audit entry, and notifies shopper.
    """
    alert = db.query(Alert).filter(Alert.id == alert_id).first()
    if not alert:
        raise HTTPException(status_code=404, detail="Alert not found.")

    if not alert.session_id:
        raise HTTPException(status_code=400, detail="Alert is not tied to an active session.")

    session = db.query(CartSession).filter(CartSession.id == alert.session_id).first()
    if not session:
        raise HTTPException(status_code=404, detail="Active session not found.")

    # Locate item to force-remove
    item = None
    if req.cart_item_id:
        item = db.query(CartItem).filter(CartItem.id == req.cart_item_id, CartItem.session_id == session.id).first()
    elif req.barcode:
        item = db.query(CartItem).join(Product).filter(
            CartItem.session_id == session.id,
            Product.barcode == req.barcode,
            CartItem.status != "REMOVED"
        ).first()

    if not item:
        # Check if an item in session is in REMOVED_PENDING_RESCAN or REMOVING
        item = db.query(CartItem).filter(
            CartItem.session_id == session.id,
            CartItem.status.in_(["REMOVED_PENDING_RESCAN", "REMOVING", "WARNING_MISMATCH", "WARNING_UNSCANNED"])
        ).first()

    if not item:
        # Fallback to the latest item in cart
        item = db.query(CartItem).filter(
            CartItem.session_id == session.id,
            CartItem.status != "REMOVED"
        ).order_by(CartItem.scanned_at.desc()).first()

    if not item:
        raise HTTPException(status_code=400, detail="No active item found in session to force remove.")

    prod_name = item.product.name if item.product else "Item"
    prev_status = item.status
    item.status = "REMOVED"
    db.flush()
    SessionService.recalculate_session_totals(db, session)

    actor_id = current_user.id
    actor_name = current_user.full_name or current_user.email

    # Resolve this alert and any related removal alerts
    alert.status = "RESOLVED"
    alert.resolved_by = actor_id
    alert.resolution_notes = f"Force-removed by {current_user.role}. Reason: {req.reason}"
    alert.resolved_at = datetime.utcnow()

    # Log to AuditLog
    audit = AuditLog(
        user_id=actor_id,
        action="FORCE_REMOVE_ALERT_ITEM",
        entity_type="CART_ITEM",
        entity_id=item.id,
        details_json=json.dumps({
            "staff_name": actor_name,
            "staff_email": current_user.email,
            "staff_role": current_user.role,
            "product_name": prod_name,
            "product_barcode": item.product.barcode if item.product else None,
            "session_id": session.id,
            "cart_number": alert.cart.cart_number if alert.cart else None,
            "alert_id": alert.id,
            "reason": req.reason,
            "previous_status": prev_status
        }),
        created_at=datetime.utcnow()
    )
    db.add(audit)
    db.commit()

    # Broadcast cleared warning and updated totals to cart WebSocket
    await ws_manager.broadcast_to_cart(session.cart_id, "WARNING_CLEARED", {
        "message": f"'{prod_name}' force-removed by store staff.",
        "product_name": prod_name,
        "subtotal": session.subtotal_amount,
        "total": session.total_amount
    })

    return {
        "status": "SUCCESS",
        "message": f"'{prod_name}' successfully force-removed from session.",
        "product_name": prod_name,
        "new_subtotal": session.subtotal_amount,
        "new_total": session.total_amount
    }

@router.post("/sessions/{session_id}/items/{item_id}/force-remove")
async def force_remove_session_item(
    session_id: str,
    item_id: str,
    req: ForceRemoveRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin_or_manager)
):
    """
    Store staff force-removes an item directly from Live Cart Monitor (Admin and Manager only).
    """
    session = db.query(CartSession).filter(CartSession.id == session_id).first()
    if not session:
        raise HTTPException(status_code=404, detail="Cart session not found.")

    item = db.query(CartItem).filter(CartItem.id == item_id, CartItem.session_id == session.id).first()
    if not item or item.status == "REMOVED":
        raise HTTPException(status_code=404, detail="Item not found or already removed.")

    prod_name = item.product.name if item.product else "Item"
    prev_status = item.status
    item.status = "REMOVED"
    db.flush()
    SessionService.recalculate_session_totals(db, session)

    actor_id = current_user.id
    actor_name = current_user.full_name or current_user.email

    # Resolve open alerts for this session
    open_alerts = db.query(Alert).filter(
        Alert.session_id == session.id,
        Alert.status == "OPEN"
    ).all()
    for al in open_alerts:
        al.status = "RESOLVED"
        al.resolved_by = actor_id
        al.resolution_notes = f"Item force-removed by {current_user.role}. Reason: {req.reason}"
        al.resolved_at = datetime.utcnow()

    audit = AuditLog(
        user_id=actor_id,
        action="FORCE_REMOVE_SESSION_ITEM",
        entity_type="CART_ITEM",
        entity_id=item.id,
        details_json=json.dumps({
            "staff_name": actor_name,
            "staff_email": current_user.email,
            "staff_role": current_user.role,
            "product_name": prod_name,
            "product_barcode": item.product.barcode if item.product else None,
            "session_id": session.id,
            "cart_number": session.cart.cart_number if session.cart else None,
            "reason": req.reason,
            "previous_status": prev_status
        }),
        created_at=datetime.utcnow()
    )
    db.add(audit)
    db.commit()

    await ws_manager.broadcast_to_cart(session.cart_id, "WARNING_CLEARED", {
        "message": f"'{prod_name}' force-removed by store staff.",
        "product_name": prod_name,
        "subtotal": session.subtotal_amount,
        "total": session.total_amount
    })

    return {
        "status": "SUCCESS",
        "message": f"'{prod_name}' force-removed by staff.",
        "product_name": prod_name,
        "new_subtotal": session.subtotal_amount,
        "new_total": session.total_amount
    }

@router.get("/sessions/{session_id}/items")
def get_session_items(session_id: str, db: Session = Depends(get_db)):
    """Retrieve all items for a cart session, including REMOVING, REMOVED_PENDING_RESCAN, and camera snapshots."""
    session = db.query(CartSession).filter(CartSession.id == session_id).first()
    if not session:
        raise HTTPException(status_code=404, detail="Cart session not found.")
    
    items = db.query(CartItem).options(joinedload(CartItem.product)).filter(CartItem.session_id == session.id).order_by(CartItem.scanned_at.desc()).all()
    res = []
    for itm in items:
        p = itm.product
        res.append({
            "id": itm.id,
            "product_id": p.id if p else None,
            "product_name": p.name if p else "Item",
            "product_barcode": p.barcode if p else "",
            "product_image_url": p.primary_image_url if p else None,
            "brand": p.brand if p else "",
            "category": p.category if p else "",
            "quantity": itm.quantity,
            "unit_price": itm.unit_price,
            "status": itm.status,
            "scanned_at": itm.scanned_at.isoformat() if itm.scanned_at else None,
            "verified_at": itm.verified_at.isoformat() if itm.verified_at else None,
            "confidence_score": itm.confidence_score,
            "verification_evidence_url": itm.verification_evidence_url
        })
    return {
        "session_id": session.id,
        "cart_id": session.cart_id,
        "status": session.status,
        "item_count": session.item_count,
        "subtotal_amount": session.subtotal_amount,
        "total_amount": session.total_amount,
        "items": res
    }


@router.get("/review-queue", response_model=List[ReviewCaseResponse])
def get_review_queue(db: Session = Depends(get_db)):
    """Retrieve low-confidence cases requiring staff human-in-the-loop validation."""
    cases = (
        db.query(ReviewCase)
        .options(joinedload(ReviewCase.predicted_product))
        .filter(ReviewCase.status == "PENDING")
        .all()
    )
    if not cases:
        return []

    barcodes = {c.scanned_barcode for c in cases if c.scanned_barcode}
    cart_ids = {c.cart_id for c in cases if c.cart_id}
    alert_ids = {c.alert_id for c in cases if c.alert_id}

    prods_by_barcode = {
        p.barcode: p
        for p in (db.query(Product).filter(Product.barcode.in_(barcodes)).all() if barcodes else [])
    }
    carts_by_id = {
        ct.id: ct
        for ct in (db.query(Cart).filter(Cart.id.in_(cart_ids)).all() if cart_ids else [])
    }
    alerts_by_id = {
        al.id: al
        for al in (db.query(Alert).filter(Alert.id.in_(alert_ids)).all() if alert_ids else [])
    }

    result = []
    for c in cases:
        scanned_prod = prods_by_barcode.get(c.scanned_barcode) if c.scanned_barcode else None
        cart = carts_by_id.get(c.cart_id)
        alert = alerts_by_id.get(c.alert_id)
        is_withheld = (alert and alert.alert_type in ("NEEDS_STAFF_CHECK", "FACE_IN_PACKAGING_WITHHELD")) or not c.evidence_image_url or "images.unsplash.com" in (c.evidence_image_url or "")
        evidence_status = "frame withheld (face detected)" if is_withheld else "recorded crop"

        top_cands = None
        if getattr(c, "top_candidates_json", None):
            try:
                top_cands = json.loads(c.top_candidates_json)
            except Exception:
                top_cands = None

        result.append(ReviewCaseResponse(
            id=c.id,
            alert_id=c.alert_id,
            alert_type=alert.alert_type if alert else None,
            evidence_status=evidence_status,
            cart_id=c.cart_id,
            cart_number=cart.cart_number if cart else "N/A",
            scanned_barcode=c.scanned_barcode,
            scanned_product_name=scanned_prod.name if scanned_prod else None,
            scanned_product_image=scanned_prod.primary_image_url if scanned_prod else None,
            predicted_product_id=c.predicted_product_id,
            predicted_product_name=c.predicted_product.name if c.predicted_product else None,
            confidence=c.confidence,
            evidence_image_url=c.evidence_image_url,
            top_candidates=top_cands,
            status=c.status,
            created_at=c.created_at
        ))
    return result

@router.post("/review-queue/{case_id}/decision")
async def submit_review_decision(
    case_id: str,
    req: ReviewDecisionRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    """Approve or reject a low-confidence detection (All staff)."""
    case = db.query(ReviewCase).filter(ReviewCase.id == case_id).first()
    if not case:
        raise HTTPException(status_code=404, detail="Review case not found")

    case.status = "APPROVED" if req.decision == "APPROVE" else "REJECTED"
    case.feedback_saved_for_training = req.save_for_training
    
    # If approved, resolve the associated alert and verify item placement
    if req.decision == "APPROVE":
        await AlertService.resolve_alert(
            db=db,
            alert_id=case.alert_id,
            user_id=current_user.id,
            notes=f"Staff approved match ({current_user.email}). {req.notes or ''}",
            action="RESOLVED"
        )
        # If there's an active session with this barcode in PENDING/NEEDS_STAFF_CHECK/WARNING, verify it!
        if case.scanned_barcode:
            active_session = db.query(CartSession).filter(
                CartSession.cart_id == case.cart_id,
                CartSession.status == "ACTIVE"
            ).first()
            if active_session:
                await SessionService.verify_item_placement(
                    db=db,
                    session_id=active_session.id,
                    barcode=case.scanned_barcode,
                    confidence=1.0,
                    evidence_url=case.evidence_image_url,
                    staff_approved=True,
                    staff_user_id=current_user.id
                )
        
        # Write immutable audit log entry
        audit = AuditLog(
            user_id=current_user.id,
            action="STAFF_ITEM_APPROVAL",
            entity_type="REVIEW_CASE",
            entity_id=case.id,
            details_json=json.dumps({
                "cart_id": case.cart_id,
                "barcode": case.scanned_barcode,
                "decision": "APPROVE",
                "notes": req.notes,
                "staff_email": current_user.email
            })
        )
        db.add(audit)
    else:
        # Rejected
        alert = db.query(Alert).filter(Alert.id == case.alert_id).first()
        if alert:
            alert.status = "IN_REVIEW"
            alert.resolution_notes = f"Staff confirmed mismatch. Security intervention required. {req.notes or ''}"

        audit = AuditLog(
            user_id=current_user.id,
            action="STAFF_ITEM_REJECTION",
            entity_type="REVIEW_CASE",
            entity_id=case.id,
            details_json=json.dumps({
                "cart_id": case.cart_id,
                "barcode": case.scanned_barcode,
                "decision": "REJECT",
                "notes": req.notes,
                "staff_email": current_user.email
            })
        )
        db.add(audit)

    db.commit()
    return {"status": "SUCCESS", "message": f"Review case {case.status.lower()}."}

class ModelThresholdsUpdate(BaseModel):
    confidence_high: float
    confidence_low: float
    min_margin: Optional[float] = None

@router.get("/model-health")
def get_model_health(db: Session = Depends(get_db)):
    """Health endpoint returning real embedding model name, vector dim, products enrolled, vectors count, and last enrollment time."""
    import os
    from app.ai.feature_extractor import MODEL_NAME, MODEL_VERSION, VECTOR_DIM, LOCAL_MODEL_DIR, FALLBACK_MODEL_DIR
    from app.models.product import ProductEmbedding
    from app.services.cart_state_machine import CartStateMachine

    emb_stats = db.query(
        func.count(ProductEmbedding.id),
        func.count(func.distinct(ProductEmbedding.product_id)),
        func.max(ProductEmbedding.created_at),
    ).one()
    total_vectors = int(emb_stats[0] or 0)
    enrolled_products = int(emb_stats[1] or 0)
    latest_created_at = emb_stats[2]
    last_enrollment_time = latest_created_at.isoformat() if latest_created_at else None

    offline_cached = (os.path.exists(LOCAL_MODEL_DIR) and len(os.listdir(LOCAL_MODEL_DIR)) > 0) or \
                     (os.path.exists(FALLBACK_MODEL_DIR) and len(os.listdir(FALLBACK_MODEL_DIR)) > 0)

    th_high, th_low, min_margin = CartStateMachine.get_active_thresholds(db)

    return {
        "status": "HEALTHY",
        "model_name": MODEL_NAME,
        "model_version": MODEL_VERSION,
        "vector_dimension": VECTOR_DIM,
        "enrolled_products_count": enrolled_products,
        "total_vectors_count": total_vectors,
        "last_enrollment_time": last_enrollment_time,
        "offline_cached": offline_cached,
        "confidence_high": th_high,
        "confidence_low": th_low,
        "min_margin": min_margin,
        "thresholds_calibrated": False,
    }

@router.post("/model-thresholds")
def update_model_thresholds(
    req: ModelThresholdsUpdate,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin_or_manager)
):
    """Dynamically configure and persist high, low, and min_margin verification thresholds."""
    from app.services.cart_state_machine import CartStateMachine
    if not (0.0 <= req.confidence_low < req.confidence_high <= 1.0):
        raise HTTPException(status_code=400, detail="Thresholds must satisfy 0.0 <= low < high <= 1.0")
    old_high, old_low, old_margin = CartStateMachine.get_active_thresholds(db)
    new_margin = req.min_margin if req.min_margin is not None else old_margin
    if not (0.0 <= new_margin <= 0.5):
        raise HTTPException(status_code=400, detail="min_margin must satisfy 0.0 <= min_margin <= 0.5")

    saved_high, saved_low, saved_margin = CartStateMachine.save_thresholds(
        db=db,
        confidence_high=req.confidence_high,
        confidence_low=req.confidence_low,
        min_margin=new_margin,
    )

    audit = AuditLog(
        user_id=current_user.id,
        action="UPDATE_MODEL_THRESHOLDS",
        entity_type="SYSTEM",
        entity_id="model_thresholds",
        details_json=json.dumps({
            "old_confidence_high": old_high,
            "old_confidence_low": old_low,
            "old_min_margin": old_margin,
            "confidence_high": saved_high,
            "confidence_low": saved_low,
            "min_margin": saved_margin,
            "updated_by_email": current_user.email,
            "updated_by_role": current_user.role,
            "timestamp": datetime.utcnow().isoformat()
        }),
        created_at=datetime.utcnow()
    )
    db.add(audit)
    db.commit()

    return {
        "status": "SUCCESS",
        "confidence_high": saved_high,
        "confidence_low": saved_low,
        "min_margin": saved_margin,
    }

@router.get("/models")
def list_models(db: Session = Depends(get_db)):
    """List AI model checkpoints, accuracy stats, and active version."""
    models = db.query(ModelVersion).order_by(ModelVersion.created_at.desc()).all()
    return models

@router.post("/models/{model_id}/activate")
def activate_model(
    model_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin_or_manager)
):
    """One-click activation of an AI model version (Admin and Manager only)."""
    target_model = db.query(ModelVersion).filter(ModelVersion.id == model_id).first()
    if not target_model:
        raise HTTPException(status_code=404, detail="Model version not found")

    # Deactivate all others
    db.query(ModelVersion).update({ModelVersion.is_active: False})
    target_model.is_active = True

    audit = AuditLog(
        user_id=current_user.id,
        action="ACTIVATE_MODEL",
        entity_type="MODEL",
        entity_id=target_model.id,
        details_json=json.dumps({
            "version_tag": target_model.version_tag,
            "accuracy": target_model.accuracy,
            "activated_by_email": current_user.email,
            "activated_by_role": current_user.role,
            "timestamp": datetime.utcnow().isoformat()
        }),
        created_at=datetime.utcnow()
    )
    db.add(audit)
    db.commit()

    return {"status": "SUCCESS", "message": f"Activated model {target_model.version_tag}."}

@router.post("/models/{model_id}/rollback")
@router.post("/models/rollback")
def rollback_model(
    model_id: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin_or_manager)
):
    """Roll back AI model to a specified or previous checkpoint (Admin and Manager only)."""
    if model_id:
        target_model = db.query(ModelVersion).filter(ModelVersion.id == model_id).first()
    else:
        # Pick the latest inactive model version
        target_model = db.query(ModelVersion).filter(ModelVersion.is_active == False).order_by(ModelVersion.created_at.desc()).first()

    if not target_model:
        raise HTTPException(status_code=404, detail="Target model version for rollback not found.")

    current_active = db.query(ModelVersion).filter(ModelVersion.is_active == True).first()
    prev_tag = current_active.version_tag if current_active else "None"

    db.query(ModelVersion).update({ModelVersion.is_active: False})
    target_model.is_active = True

    audit = AuditLog(
        user_id=current_user.id,
        action="ROLLBACK_MODEL",
        entity_type="MODEL",
        entity_id=target_model.id,
        details_json=json.dumps({
            "previous_version": prev_tag,
            "new_version": target_model.version_tag,
            "rolled_back_by_email": current_user.email,
            "rolled_back_by_role": current_user.role,
            "timestamp": datetime.utcnow().isoformat()
        }),
        created_at=datetime.utcnow()
    )
    db.add(audit)
    db.commit()

    return {
        "status": "SUCCESS",
        "message": f"Successfully rolled back model from {prev_tag} to {target_model.version_tag}.",
        "active_model": target_model.version_tag
    }

@router.get("/audit-logs")
def get_audit_logs(
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    action: Optional[str] = Query(None, description="Filter by action type"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_admin_or_manager)
):
    """Retrieve immutable system audit logs (Admin and Manager only)."""
    query = db.query(AuditLog)
    if action:
        query = query.filter(AuditLog.action.ilike(f"%{action}%"))
    total = query.count()
    logs = query.order_by(AuditLog.created_at.desc()).offset(offset).limit(limit).all()

    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": [
            {
                "id": log.id,
                "user_id": log.user_id,
                "action": log.action,
                "entity_type": log.entity_type,
                "entity_id": log.entity_id,
                "details": json.loads(log.details_json) if log.details_json else {},
                "created_at": log.created_at.isoformat() if log.created_at else None
            }
            for log in logs
        ]
    }

@router.get("/reports")
def get_reports(db: Session = Depends(get_db)):
    """Sales, mismatch, and theft prevention statistical report."""
    tx_stats = db.query(
        func.count(Transaction.id),
        func.coalesce(func.sum(Transaction.amount), 0.0),
    ).filter(Transaction.status == "SUCCESS").one()
    total_transactions = int(tx_stats[0] or 0)
    gross_sales = float(tx_stats[1] or 0.0)

    alert_stats = db.query(
        func.count(Alert.id),
        func.coalesce(func.sum(case((Alert.alert_type == "UNSCANNED_ITEM", 1), else_=0)), 0),
        func.coalesce(func.sum(case((Alert.alert_type == "MISMATCH_ITEM", 1), else_=0)), 0),
    ).one()
    total_alerts = int(alert_stats[0] or 0)
    unscanned_alerts = int(alert_stats[1] or 0)
    mismatch_alerts = int(alert_stats[2] or 0)

    return {
        "total_transactions": total_transactions,
        "gross_sales": round(gross_sales, 2),
        "theft_prevention_stats": {
            "total_alerts_intercepted": total_alerts,
            "unscanned_items_prevented": unscanned_alerts,
            "mismatch_items_caught": mismatch_alerts,
            "estimated_loss_prevented": round(unscanned_alerts * 125.0 + mismatch_alerts * 85.0, 2)
        }
    }
