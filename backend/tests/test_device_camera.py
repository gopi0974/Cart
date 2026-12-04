import os
import sys
import json
import hashlib
import pytest
from datetime import datetime, timedelta
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

# Ensure backend root is on sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.main import app
from app.database import Base, get_db
from app.models.user import User
from app.models.cart import Cart
from app.utils.security import hash_password, create_access_token
from app.services.device_watchdog import (
    clear_device_activity,
    get_latest_frame,
    check_cart_timeouts,
    cart_device_last_seen
)

TEST_DATABASE_URL = "sqlite:///:memory:"
test_engine = create_engine(
    TEST_DATABASE_URL,
    connect_args={"check_same_thread": False},
    poolclass=StaticPool
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=test_engine)

RAW_DEVICE_TOKEN = "sc_dev_testtoken_cart003_secure_secret"
TOKEN_HASH = hashlib.sha256(RAW_DEVICE_TOKEN.encode("utf-8")).hexdigest()

DISABLED_RAW_TOKEN = "sc_dev_testtoken_disabled_secure_secret"
DISABLED_TOKEN_HASH = hashlib.sha256(DISABLED_RAW_TOKEN.encode("utf-8")).hexdigest()

def override_get_db():
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()

@pytest.fixture(autouse=True)
def setup_test_db():
    Base.metadata.create_all(bind=test_engine)
    app.dependency_overrides[get_db] = override_get_db

    db = TestingSessionLocal()
    try:
        # Admin User
        admin_user = User(
            id="admin-device-test-id",
            email="admin.device@smartcart.internal",
            password_hash=hash_password("AdminPass!2026"),
            full_name="Device Admin",
            role="ADMIN",
            is_active=True
        )
        db.add(admin_user)

        # Staff User (non-admin/manager)
        staff_user = User(
            id="staff-device-test-id",
            email="staff.device@smartcart.internal",
            password_hash=hash_password("StaffPass!2026"),
            full_name="Device Staff",
            role="STAFF",
            is_active=True
        )
        db.add(staff_user)

        # Enabled Cart CART-003
        cart_003 = Cart(
            id="cart-003-test-id",
            cart_number="CART-003",
            qr_code_token="QR-DEV-003",
            device_token_hash=TOKEN_HASH,
            is_enabled=True,
            camera_status="OFFLINE",
            status="IDLE",
            battery_level=100
        )
        db.add(cart_003)

        # Disabled Cart CART-004
        cart_disabled = Cart(
            id="cart-disabled-test-id",
            cart_number="CART-004",
            qr_code_token="QR-DEV-004",
            device_token_hash=DISABLED_TOKEN_HASH,
            is_enabled=False,
            camera_status="OFFLINE",
            status="IDLE",
            battery_level=90
        )
        db.add(cart_disabled)

        db.commit()
    finally:
        db.close()

    yield

    clear_device_activity("cart-003-test-id")
    clear_device_activity("cart-disabled-test-id")
    app.dependency_overrides.clear()
    Base.metadata.drop_all(bind=test_engine)

def test_device_token_in_url_rejected():
    """URL query string token must be rejected with close code 4003 (Token in URL forbidden)."""
    client = TestClient(app)
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(f"/ws/device?token={RAW_DEVICE_TOKEN}"):
            pass
    assert exc.value.code == 4003

def test_device_unknown_token_rejected():
    """Unknown token in first message must be rejected with close code 4004 (Unknown device token)."""
    client = TestClient(app)
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/ws/device") as ws:
            ws.send_text(json.dumps({
                "type": "auth",
                "token": "unknown_random_device_token_9999"
            }))
            ws.receive_text()
    assert exc.value.code == 4004

def test_device_malformed_auth_rejected():
    """Malformed or invalid first message must be rejected with close code 4001."""
    client = TestClient(app)
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/ws/device") as ws:
            ws.send_text("not-a-json")
            ws.receive_text()
    assert exc.value.code == 4001

def test_device_disabled_cart_rejected():
    """Attempting connection with token for disabled cart must be rejected with close code 4005."""
    client = TestClient(app)
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/ws/device") as ws:
            ws.send_text(json.dumps({
                "type": "auth",
                "token": DISABLED_RAW_TOKEN
            }))
            ws.receive_text()
    assert exc.value.code == 4005

def test_device_valid_auth_and_heartbeat():
    """Valid auth handshake sets cart camera_status ONLINE and acknowledges heartbeats."""
    client = TestClient(app)
    with client.websocket_connect("/ws/device") as ws:
        # First message auth
        ws.send_text(json.dumps({
            "type": "auth",
            "token": RAW_DEVICE_TOKEN
        }))
        auth_ack = json.loads(ws.receive_text())
        assert auth_ack["type"] == "auth_ok"
        assert auth_ack["cart_number"] == "CART-003"
        assert auth_ack["camera_status"] == "ONLINE"

        # Verify DB cart status updated to ONLINE
        db = TestingSessionLocal()
        try:
            db_cart = db.query(Cart).filter(Cart.id == "cart-003-test-id").first()
            assert db_cart.camera_status == "ONLINE"
        finally:
            db.close()

        # Send heartbeat
        ws.send_text(json.dumps({
            "type": "heartbeat",
            "battery": 75
        }))
        hb_ack = json.loads(ws.receive_text())
        assert hb_ack["type"] == "heartbeat_ack"
        assert hb_ack["cart_number"] == "CART-003"

        # Verify DB battery updated
        db = TestingSessionLocal()
        try:
            db_cart = db.query(Cart).filter(Cart.id == "cart-003-test-id").first()
            assert db_cart.battery_level == 75
        finally:
            db.close()

def test_device_privacy_face_withheld():
    """If face_present is True, the frame image must be discarded and NOT forwarded or saved."""
    client = TestClient(app)
    with client.websocket_connect("/ws/device") as ws:
        ws.send_text(json.dumps({
            "type": "auth",
            "token": RAW_DEVICE_TOKEN
        }))
        auth_ack = json.loads(ws.receive_text())
        assert auth_ack["type"] == "auth_ok"

        # Send frame with face_present: True
        fake_frame = "data:image/jpeg;base64," + "A" * 500
        ws.send_text(json.dumps({
            "type": "frame",
            "data": fake_frame,
            "face_present": True,
            "hand_present": False,
            "motion_level": 0.35
        }))

        ack = json.loads(ws.receive_text())
        assert ack["type"] == "frame_ack"
        assert ack["status"] == "FACE_REDACTED"

        # Verify in-memory preview does NOT have the face frame
        latest = get_latest_frame("cart-003-test-id")
        assert latest is None or latest.get("data") is None

def test_device_reference_frame_preview():
    """Reference frame sent from device must update in-memory staff preview with is_reference flag."""
    client = TestClient(app)
    with client.websocket_connect("/ws/device") as ws:
        ws.send_text(json.dumps({
            "type": "auth",
            "token": RAW_DEVICE_TOKEN
        }))
        json.loads(ws.receive_text())

        ref_image = "data:image/jpeg;base64,/9j/4AAQSkZJRg=="
        ws.send_text(json.dumps({
            "type": "reference_frame",
            "data": ref_image,
            "is_reference": True,
            "face_present": False
        }))

        ack = json.loads(ws.receive_text())
        assert ack["type"] == "reference_ack"
        assert ack["status"] == "REFERENCE_SAVED"

        # Latest frame preview in memory while connected
        latest = get_latest_frame("cart-003-test-id")
        assert latest is not None
        assert latest["is_reference"] is True
        assert latest["data"] == ref_image


def test_device_reference_frame_replaces_old_and_resets_empty_verified():
    """Capturing a new reference_frame via device WS removes the old reference and resets cart_empty_verified."""
    import base64
    from io import BytesIO
    from unittest.mock import patch
    from PIL import Image
    from app.models.session import CartSession
    from app.websocket.device_handler import get_tracker

    old_uri = "supabase://smartcart-evidence/cart_references/cart-003-test-id/old_ref.jpg"
    db = TestingSessionLocal()
    try:
        cart = db.query(Cart).filter(Cart.id == "cart-003-test-id").first()
        cart.reference_image_path = old_uri
        sess = CartSession(
            id="sess-ws-ref-replace",
            cart_id=cart.id,
            status="ACTIVE",
            cart_empty_verified=True,
        )
        db.add(sess)
        db.commit()
    finally:
        db.close()

    img = Image.new("RGB", (160, 120), color=(210, 210, 210))
    buf = BytesIO()
    img.save(buf, format="JPEG")
    ref_image = "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("utf-8")

    deleted_refs = []

    def fake_delete(object_ref):
        deleted_refs.append(object_ref)
        return True

    def fake_upload(object_path, data, content_type="image/jpeg", bucket=None):
        return f"supabase://smartcart-evidence/{object_path}"

    with patch("app.services.storage_service.storage_service.delete_object", side_effect=fake_delete), \
         patch("app.services.storage_service.storage_service.upload_bytes", side_effect=fake_upload):
        client = TestClient(app)
        with client.websocket_connect("/ws/device") as ws:
            ws.send_text(json.dumps({
                "type": "auth",
                "token": RAW_DEVICE_TOKEN
            }))
            json.loads(ws.receive_text())

            ws.send_text(json.dumps({
                "type": "reference_frame",
                "data": ref_image,
                "is_reference": True,
                "face_present": False
            }))

            ack = json.loads(ws.receive_text())
            assert ack["type"] == "reference_ack"
            assert ack["status"] == "REFERENCE_SAVED"

    assert old_uri in deleted_refs
    tracker = get_tracker("cart-003-test-id")
    assert tracker.ref_background is not None
    assert tracker.last_stable_frame is None

    db = TestingSessionLocal()
    try:
        cart = db.query(Cart).filter(Cart.id == "cart-003-test-id").first()
        sess = db.query(CartSession).filter(CartSession.id == "sess-ws-ref-replace").first()
        assert cart.reference_image_path == "supabase://smartcart-evidence/cart_references/cart-003-test-id/reference.jpg"
        assert sess.cart_empty_verified is False
    finally:
        db.close()


def test_device_binary_jpeg_preview_and_invalid_rejected():
    """ESP32-CAM binary JPEG frames update live preview cleanly while corrupt non-JPEG bytes return frame_error."""
    from io import BytesIO
    from PIL import Image

    img = Image.new("RGB", (160, 120), color=(90, 150, 210))
    buf = BytesIO()
    img.save(buf, format="JPEG")
    valid_jpeg_bytes = buf.getvalue()

    client = TestClient(app)
    with client.websocket_connect("/ws/device") as ws:
        ws.send_text(json.dumps({"type": "auth", "token": RAW_DEVICE_TOKEN}))
        auth_ack = json.loads(ws.receive_text())
        assert auth_ack["type"] == "auth_ok"

        # 1. Corrupt non-JPEG binary bytes must return frame_error and not populate preview
        ws.send_bytes(b"NOT_A_JPEG_FRAME")
        err_msg = json.loads(ws.receive_text())
        assert err_msg["type"] == "frame_error"
        assert get_latest_frame("cart-003-test-id") is None

        # 2. Valid ESP32 binary JPEG bytes populate data URL preview for admin portal
        ws.send_bytes(valid_jpeg_bytes)
        ack = json.loads(ws.receive_text())
        assert ack["type"] in ("frame_ack", "vision_status")

        latest = get_latest_frame("cart-003-test-id")
        assert latest is not None
        assert latest["data"].startswith("data:image/jpeg;base64,")


def test_device_raw_base64_frame_gets_data_url_prefix():
    """JSON frames carrying raw base64 (without data:image prefix) are normalized so Admin <img> renders cleanly."""
    raw_b64 = "/9j/4AAQSkZJRgABAQAAAQABAAD/"
    client = TestClient(app)
    with client.websocket_connect("/ws/device") as ws:
        ws.send_text(json.dumps({"type": "auth", "token": RAW_DEVICE_TOKEN}))
        assert json.loads(ws.receive_text())["type"] == "auth_ok"

        ws.send_text(json.dumps({
            "type": "frame",
            "data": raw_b64,
            "face_present": False,
            "hand_present": False,
        }))
        json.loads(ws.receive_text())

        latest = get_latest_frame("cart-003-test-id")
        assert latest is not None
        assert latest["data"] == f"data:image/jpeg;base64,{raw_b64}"

def test_device_oversized_frame_rejected():
    """Frame exceeding 200 KB limit must be rejected with frame_error."""
    client = TestClient(app)
    with client.websocket_connect("/ws/device") as ws:
        ws.send_text(json.dumps({
            "type": "auth",
            "token": RAW_DEVICE_TOKEN
        }))
        json.loads(ws.receive_text())

        # Payload over 400,000 characters (> 200 KB base64)
        oversized = "data:image/jpeg;base64," + ("X" * (450 * 1024))
        ws.send_text(json.dumps({
            "type": "frame",
            "data": oversized,
            "face_present": False
        }))

        err = json.loads(ws.receive_text())
        assert err["type"] == "frame_error"
        assert "200 KB" in err["message"]

def test_device_camera_preview_rbac():
    """Admin/Manager can access camera preview; Staff or unauthenticated users are forbidden."""
    client = TestClient(app)
    admin_token = create_access_token(data={"sub": "admin.device@smartcart.internal", "role": "ADMIN"})
    staff_token = create_access_token(data={"sub": "staff.device@smartcart.internal", "role": "STAFF"})

    # 1. Staff -> 403 Forbidden
    res_staff = client.get(
        "/api/v1/admin/carts/cart-003-test-id/camera-preview",
        headers={"Authorization": f"Bearer {staff_token}"}
    )
    assert res_staff.status_code == 403

    # 2. Admin -> 200 OK
    res_admin = client.get(
        "/api/v1/admin/carts/cart-003-test-id/camera-preview",
        headers={"Authorization": f"Bearer {admin_token}"}
    )
    assert res_admin.status_code == 200
    data = res_admin.json()
    assert data["cart_number"] == "CART-003"
    assert "has_frame" in data
    assert "frames_per_minute" in data

def test_device_watchdog_timeout_transition():
    """Cart camera transitions from ONLINE to OFFLINE after 15s without activity."""
    db = TestingSessionLocal()
    try:
        cart = db.query(Cart).filter(Cart.id == "cart-003-test-id").first()
        cart.camera_status = "ONLINE"
        cart.last_heartbeat = datetime.utcnow() - timedelta(seconds=25)
        db.commit()

        # Set memory activity to 25s ago
        cart_device_last_seen[cart.id] = datetime.utcnow() - timedelta(seconds=25)

        # Run watchdog check
        import asyncio
        timed_out = asyncio.run(check_cart_timeouts(db=db, timeout_seconds=15))

        assert cart.id in timed_out

        db.refresh(cart)
        assert cart.camera_status == "OFFLINE"
    finally:
        db.close()

def test_skin_color_heuristics_completely_deleted_and_mediapipe_used():
    """Requirement 7: Test that all legacy skin-colour heuristics are deleted from frontend and real MediaPipe detector is wired."""
    frontend_src = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "frontend", "src"))
    assert os.path.exists(frontend_src), f"frontend/src not found at {frontend_src}"

    forbidden_tokens = ["isSkin", "skinPixelCount", "upperSkinPixels", "lowerSkinPixels", "skinRatio"]

    for root, _, files in os.walk(frontend_src):
        for f in files:
            if f.endswith((".ts", ".tsx", ".js")):
                filepath = os.path.join(root, f)
                with open(filepath, "r", encoding="utf-8") as file:
                    content = file.read()
                    for token in forbidden_tokens:
                        assert token not in content, (
                            f"Legacy skin-colour heuristic token '{token}' found in {f}! "
                            f"Must be completely replaced by real MediaPipe detector."
                        )

    # Verify real detector integration in both cartCamera.ts and Guided360ScanView.tsx
    cart_camera_path = os.path.join(frontend_src, "device", "cartCamera.ts")
    guided_scan_path = os.path.join(frontend_src, "admin", "Guided360ScanView.tsx")

    with open(cart_camera_path, "r", encoding="utf-8") as f:
        cart_camera_code = f.read()
        assert "privacyDetector" in cart_camera_code
        assert "privacyDetector.detect" in cart_camera_code

    with open(guided_scan_path, "r", encoding="utf-8") as f:
        guided_scan_code = f.read()
        assert "privacyDetector" in guided_scan_code
        assert "privacyDetector.detect" in guided_scan_code

    # Verify self-hosted model and wasm assets exist in frontend/public/mediapipe
    public_mediapipe = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "frontend", "public", "mediapipe"))
    assert os.path.exists(os.path.join(public_mediapipe, "wasm", "vision_wasm_internal.wasm")), "Missing vision_wasm_internal.wasm in public"
    assert os.path.exists(os.path.join(public_mediapipe, "models", "blaze_face_short_range.tflite")), "Missing blaze_face_short_range.tflite in public"
    assert os.path.exists(os.path.join(public_mediapipe, "models", "hand_landmarker.task")), "Missing hand_landmarker.task in public"

def test_device_safe_failure_when_detector_not_ready():
    """Safe failure: when detector_ready is false, client sends data: null, no image is processed."""
    client = TestClient(app)
    with client.websocket_connect("/ws/device") as ws:
        ws.send_text(json.dumps({
            "type": "auth",
            "token": RAW_DEVICE_TOKEN
        }))
        json.loads(ws.receive_text())

        # Frame with detector_ready: False and data: None
        ws.send_text(json.dumps({
            "type": "frame",
            "data": None,
            "detector_ready": False,
            "face_present": False,
            "hand_present": False,
            "hand_count": 0,
            "face_boxes": [],
            "hand_boxes": [],
            "motion_level": 0.15
        }))

        ack = json.loads(ws.receive_text())
        assert ack["type"] == "frame_ack"
        assert ack["status"] == "METADATA_ONLY"

        # In-memory preview has no image
        latest = get_latest_frame("cart-003-test-id")
        assert latest is None or latest.get("data") is None

def test_device_frame_with_face_and_hand_boxes():
    """Frame transmission transmits normalized boxes, hand_count, and respects face withholding."""
    client = TestClient(app)
    with client.websocket_connect("/ws/device") as ws:
        ws.send_text(json.dumps({
            "type": "auth",
            "token": RAW_DEVICE_TOKEN
        }))
        json.loads(ws.receive_text())

        # Frame with 1 hand box, 1 face box, face_present: True -> image data is null
        ws.send_text(json.dumps({
            "type": "frame",
            "data": None,
            "detector_ready": True,
            "face_present": True,
            "hand_present": True,
            "hand_count": 1,
            "face_boxes": [{"x": 0.4, "y": 0.1, "width": 0.2, "height": 0.25}],
            "hand_boxes": [{"x": 0.2, "y": 0.6, "width": 0.15, "height": 0.2}],
            "processing_ms": 14,
            "motion_level": 0.4
        }))

        ack = json.loads(ws.receive_text())
        assert ack["type"] == "frame_ack"
        assert ack["status"] == "FACE_REDACTED"


def test_device_concurrent_heartbeat_and_frame_session_isolation():
    """Background frame task must open its own short-lived DB session (db=None passed) and never block heartbeats."""
    from unittest.mock import patch
    from app.websocket import device_handler

    orig_process = device_handler.process_camera_frame
    observed_db_args = []

    async def spy_process(db, *args, **kwargs):
        observed_db_args.append(db)
        return await orig_process(db, *args, **kwargs)

    client = TestClient(app)
    with patch("app.websocket.device_handler.process_camera_frame", side_effect=spy_process):
        with client.websocket_connect("/ws/device") as ws:
            ws.send_text(json.dumps({"type": "auth", "token": RAW_DEVICE_TOKEN}))
            auth_ack = json.loads(ws.receive_text())
            assert auth_ack["type"] == "auth_ok"

            # Send a frame (spawns background task) and immediately send heartbeat concurrently
            ws.send_text(json.dumps({
                "type": "frame",
                "data": "data:image/jpeg;base64," + "A" * 200,
                "face_present": True,
                "hand_present": False,
            }))
            ws.send_text(json.dumps({"type": "heartbeat", "battery": 88}))

            msgs = [json.loads(ws.receive_text()), json.loads(ws.receive_text())]
            types = {m.get("type") for m in msgs}
            assert "heartbeat_ack" in types
            assert "frame_ack" in types
            assert len(observed_db_args) == 1
            assert observed_db_args[0] is None


def test_device_reconnect_does_not_overwrite_online_with_offline():
    """When a new device socket replaces an older one, the older socket closing must NOT mark cart OFFLINE."""
    client = TestClient(app)
    with client.websocket_connect("/ws/device") as ws1:
        ws1.send_text(json.dumps({"type": "auth", "token": RAW_DEVICE_TOKEN}))
        assert json.loads(ws1.receive_text())["type"] == "auth_ok"

        with client.websocket_connect("/ws/device") as ws2:
            ws2.send_text(json.dumps({"type": "auth", "token": RAW_DEVICE_TOKEN}))
            assert json.loads(ws2.receive_text())["type"] == "auth_ok"

            # Drain ws1 (replaced by ws2) and verify cart stays ONLINE
            try:
                ws1.close()
            except Exception:
                pass

            db = TestingSessionLocal()
            try:
                db_cart = db.query(Cart).filter(Cart.id == "cart-003-test-id").first()
                assert db_cart.camera_status == "ONLINE"
            finally:
                db.close()

            ws2.send_text(json.dumps({"type": "heartbeat", "battery": 95}))
            assert json.loads(ws2.receive_text())["type"] == "heartbeat_ack"

    # After ws2 cleanly closes, cart transitions OFFLINE
    db = TestingSessionLocal()
    try:
        db_cart = db.query(Cart).filter(Cart.id == "cart-003-test-id").first()
        assert db_cart.camera_status == "OFFLINE"
    finally:
        db.close()

