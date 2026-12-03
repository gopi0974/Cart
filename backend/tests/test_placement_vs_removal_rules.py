import json
import time
import uuid
import numpy as np
import pytest
from unittest.mock import AsyncMock, patch
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base
from app.models.cart import Cart
from app.models.product import Product
from app.models.session import CartSession, CartItem
from app.models.alert import Alert
from app.services.cart_state_machine import ViolationType
from app.websocket.device_handler import process_camera_frame, get_tracker, cart_trackers


engine = create_engine("sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)


@pytest.fixture
def db_session():
    Base.metadata.create_all(bind=engine)
    cart_trackers.clear()
    db = TestingSessionLocal()
    cart = Cart(id="cart-rules-1", cart_number="CART-R1", qr_code_token="tok-r1", is_enabled=True, status="ACTIVE")
    p1 = Product(id="prod-1", barcode="111111", name="Product One", brand="B1", category="Snacks", price=20.0, weight_grams=100, is_active=True)
    p2 = Product(id="prod-2", barcode="222222", name="Product Two", brand="B2", category="Snacks", price=30.0, weight_grams=150, is_active=True)
    db.add_all([cart, p1, p2])
    db.commit()
    try:
        yield db
    finally:
        db.close()
        cart_trackers.clear()
        Base.metadata.drop_all(bind=engine)


@pytest.mark.anyio
async def test_wrong_item_placement_records_wrong_item_placed_not_removed(db_session):
    """Placing a mismatched item after barcode scan must record WRONG_ITEM_PLACED, never WRONG_ITEM_REMOVED."""
    sess = CartSession(id=str(uuid.uuid4()), cart_id="cart-rules-1", status="ACTIVE", cart_empty_verified=True)
    db_session.add(sess)
    item = CartItem(id="itm-wrong-1", session_id=sess.id, product_id="prod-1", quantity=1, unit_price=20.0, status="PENDING")
    db_session.add(item)
    db_session.commit()

    tracker = get_tracker("cart-rules-1")
    tracker.ref_background = np.zeros((240, 320, 3), dtype=np.uint8)
    tracker.stable_start_time = time.time() - 2.0
    tracker.stable_frame_count = 4

    mock_ws = AsyncMock()
    frame = np.zeros((240, 320, 3), dtype=np.uint8)
    fake_emb = [0.2] * 512

    with (
        patch("app.ai.object_detector.object_detector.detect_all_objects", return_value=[(20, 20, 120, 120)]),
        patch("app.ai.feature_extractor.feature_extractor.get_embedding", return_value=fake_emb),
        patch(
            "app.ai.vector_store.VectorStoreMatcher.find_nearest_product",
            return_value=[{"barcode": "222222", "product_name": "Product Two", "similarity": 0.94}],
        ),
        patch("app.ai.object_detector.object_detector.save_evidence_snapshot", return_value="evidence/wrong.jpg"),
    ):
        await process_camera_frame(
            db=db_session,
            cart_id="cart-rules-1",
            cart_number="CART-R1",
            image_data=frame,
            websocket=mock_ws,
            hand_present=False,
            face_present=False,
            motion=False,
        )

    wrong_placed = db_session.query(Alert).filter(Alert.session_id == sess.id, Alert.violation_type == ViolationType.WRONG_ITEM_PLACED.value).first()
    wrong_removed = db_session.query(Alert).filter(Alert.session_id == sess.id, Alert.violation_type == ViolationType.WRONG_ITEM_REMOVED.value).first()
    assert wrong_placed is not None
    assert "Wrong item placed for 'Product One'" in wrong_placed.message
    assert "remove the item from cart" in wrong_placed.message
    assert wrong_removed is None


@pytest.mark.anyio
async def test_pending_placement_does_not_trigger_unauthorized_remove_on_verified_item(db_session):
    """While a PENDING item is being placed, temporary occlusion/unmatch of an existing VERIFIED item must not fire UNAUTHORIZED_REMOVE."""
    sess = CartSession(id=str(uuid.uuid4()), cart_id="cart-rules-1", status="ACTIVE", cart_empty_verified=True)
    db_session.add(sess)
    verified = CartItem(
        id="itm-ver-1",
        session_id=sess.id,
        product_id="prod-1",
        quantity=1,
        unit_price=20.0,
        status="VERIFIED",
        crop_embedding=json.dumps([-0.8] * 512),
        bounding_box=json.dumps({"x": 0.1, "y": 0.1, "width": 0.2, "height": 0.2}),
    )
    pending = CartItem(id="itm-pend-2", session_id=sess.id, product_id="prod-2", quantity=1, unit_price=30.0, status="PENDING")
    db_session.add_all([verified, pending])
    db_session.commit()

    tracker = get_tracker("cart-rules-1")
    tracker.ref_background = np.zeros((240, 320, 3), dtype=np.uint8)
    tracker.stable_start_time = time.time() - 2.0
    tracker.stable_frame_count = 4

    mock_ws = AsyncMock()
    frame = np.zeros((240, 320, 3), dtype=np.uint8)
    new_item_emb = [0.8] * 512

    with (
        patch("app.ai.object_detector.object_detector.detect_all_objects", return_value=[(140, 40, 240, 140)]),
        patch("app.ai.feature_extractor.feature_extractor.get_embedding", return_value=new_item_emb),
        patch(
            "app.ai.vector_store.VectorStoreMatcher.find_nearest_product",
            return_value=[{"barcode": "222222", "product_name": "Product Two", "similarity": 0.93}],
        ),
        patch("app.ai.object_detector.object_detector.save_evidence_snapshot", return_value="evidence/ok.jpg"),
    ):
        await process_camera_frame(
            db=db_session,
            cart_id="cart-rules-1",
            cart_number="CART-R1",
            image_data=frame,
            websocket=mock_ws,
            hand_present=False,
            face_present=False,
            motion=False,
        )

    rem_alert = db_session.query(Alert).filter(Alert.session_id == sess.id, Alert.violation_type == ViolationType.UNAUTHORIZED_REMOVE.value).first()
    assert rem_alert is None
    db_session.refresh(pending)
    assert pending.status == "VERIFIED"


@pytest.mark.anyio
async def test_reposition_warning_item_continues_to_verify_on_next_frame(db_session):
    """An item in WARNING(REPOSITION) must remain tracked for placement and verify on a better frame, not trigger UNSCANNED_ADD."""
    sess = CartSession(id=str(uuid.uuid4()), cart_id="cart-rules-1", status="ACTIVE", cart_empty_verified=True)
    db_session.add(sess)
    item = CartItem(
        id="itm-repo-1",
        session_id=sess.id,
        product_id="prod-1",
        quantity=1,
        unit_price=20.0,
        status="WARNING",
        warning_reason="REPOSITION",
    )
    db_session.add(item)
    db_session.commit()

    tracker = get_tracker("cart-rules-1")
    tracker.ref_background = np.zeros((240, 320, 3), dtype=np.uint8)
    tracker.stable_start_time = time.time() - 2.0
    tracker.stable_frame_count = 4
    tracker.last_scanned_time = time.time() - 30.0  # past grace period

    mock_ws = AsyncMock()
    frame = np.zeros((240, 320, 3), dtype=np.uint8)

    with (
        patch("app.ai.object_detector.object_detector.detect_all_objects", return_value=[(30, 30, 130, 130)]),
        patch("app.ai.feature_extractor.feature_extractor.get_embedding", return_value=[0.5] * 512),
        patch(
            "app.ai.vector_store.VectorStoreMatcher.find_nearest_product",
            return_value=[{"barcode": "111111", "product_name": "Product One", "similarity": 0.92}],
        ),
        patch("app.ai.object_detector.object_detector.save_evidence_snapshot", return_value="evidence/repo_ok.jpg"),
    ):
        await process_camera_frame(
            db=db_session,
            cart_id="cart-rules-1",
            cart_number="CART-R1",
            image_data=frame,
            websocket=mock_ws,
            hand_present=False,
            face_present=False,
            motion=False,
        )

    db_session.refresh(item)
    assert item.status == "VERIFIED"
    unscanned = db_session.query(Alert).filter(Alert.session_id == sess.id, Alert.violation_type == ViolationType.UNSCANNED_ADD.value).first()
    assert unscanned is None


@pytest.mark.anyio
async def test_removing_item_confirms_removal_only_when_physically_gone(db_session):
    """A REMOVING item must transition to REMOVED and emit ITEM_REMOVED when gone from cart."""
    sess = CartSession(id=str(uuid.uuid4()), cart_id="cart-rules-1", status="ACTIVE", cart_empty_verified=True)
    db_session.add(sess)
    removing = CartItem(
        id="itm-rem-1",
        session_id=sess.id,
        product_id="prod-1",
        quantity=1,
        unit_price=20.0,
        status="REMOVING",
        crop_embedding=json.dumps([0.6] * 512),
        bounding_box=json.dumps({"x": 0.1, "y": 0.1, "width": 0.2, "height": 0.2}),
    )
    db_session.add(removing)
    db_session.commit()

    tracker = get_tracker("cart-rules-1")
    tracker.ref_background = np.zeros((240, 320, 3), dtype=np.uint8)
    tracker.stable_start_time = time.time() - 2.0
    tracker.stable_frame_count = 4

    mock_ws = AsyncMock()
    empty_frame = np.zeros((240, 320, 3), dtype=np.uint8)

    with patch("app.ai.object_detector.object_detector.detect_all_objects", return_value=[]):
        await process_camera_frame(
            db=db_session,
            cart_id="cart-rules-1",
            cart_number="CART-R1",
            image_data=empty_frame,
            websocket=mock_ws,
            hand_present=False,
            face_present=False,
            motion=False,
        )

    db_session.refresh(removing)
    assert removing.status == "REMOVED"
    sent_actions = [c.args[0].get("action") for c in mock_ws.send_json.call_args_list if c.args]
    assert "ITEM_REMOVED" in sent_actions


@pytest.mark.anyio
async def test_verify_item_removal_without_image_does_not_raise_false_uncertain_alert(db_session):
    """verify_item_removal with image_data=None must wait for camera frame instead of creating UNCERTAIN_REMOVAL."""
    from app.services.session_service import SessionService

    sess = CartSession(id=str(uuid.uuid4()), cart_id="cart-rules-1", status="ACTIVE", cart_empty_verified=True)
    db_session.add(sess)
    removing = CartItem(id="itm-rem-2", session_id=sess.id, product_id="prod-1", quantity=1, unit_price=20.0, status="REMOVING")
    db_session.add(removing)
    db_session.commit()

    res = await SessionService.verify_item_removal(db_session, sess.id, removing.id, image_data=None)
    assert res["removed"] is False
    assert res["status"] == "REMOVING"
    alert = db_session.query(Alert).filter(Alert.session_id == sess.id, Alert.alert_type == "UNCERTAIN_REMOVAL").first()
    assert alert is None


def test_validate_can_checkout_blocks_warning_items(db_session):
    """R9: WARNING / NEEDS_STAFF_CHECK items must block validate_can_checkout."""
    from app.services.cart_state_machine import CartStateMachine

    sess = CartSession(id=str(uuid.uuid4()), cart_id="cart-rules-1", status="ACTIVE", cart_empty_verified=True)
    db_session.add(sess)
    item = CartItem(id="itm-warn-chk", session_id=sess.id, product_id="prod-1", quantity=1, unit_price=20.0, status="WARNING", warning_reason="REPOSITION")
    db_session.add(item)
    db_session.commit()

    ok, msg, reason = CartStateMachine.validate_can_checkout(sess, db_session, detected_objects_count=0)
    assert ok is False
    assert reason is not None


@pytest.mark.anyio
async def test_two_identical_verified_items_auto_clear_remove_alert_and_allow_checkout(db_session):
    """R10+R8: Two verified items of the same product must not trigger ambiguous-match STAFF_CHECK and must auto-clear open UNAUTHORIZED_REMOVE alerts."""
    from app.services.cart_state_machine import CartStateMachine

    sess = CartSession(id=str(uuid.uuid4()), cart_id="cart-rules-1", status="ACTIVE", cart_empty_verified=True)
    db_session.add(sess)
    emb = [0.7] * 512
    i1 = CartItem(
        id="itm-pen-1",
        session_id=sess.id,
        product_id="prod-1",
        quantity=1,
        unit_price=20.0,
        status="VERIFIED",
        crop_embedding=json.dumps(emb),
        bounding_box=json.dumps({"x": 0.1, "y": 0.1, "width": 0.2, "height": 0.2}),
    )
    i2 = CartItem(
        id="itm-pen-2",
        session_id=sess.id,
        product_id="prod-1",
        quantity=1,
        unit_price=20.0,
        status="VERIFIED",
        crop_embedding=json.dumps(emb),
        bounding_box=json.dumps({"x": 0.5, "y": 0.1, "width": 0.2, "height": 0.2}),
    )
    open_rem_alert = Alert(
        cart_id="cart-rules-1",
        session_id=sess.id,
        item_id="itm-pen-1",
        alert_type="UNAUTHORIZED_REMOVE",
        violation_type=ViolationType.UNAUTHORIZED_REMOVE.value,
        severity="HIGH",
        message="This item appears to have been removed: Product One",
        status="OPEN",
    )
    db_session.add_all([i1, i2, open_rem_alert])
    db_session.commit()

    tracker = get_tracker("cart-rules-1")
    tracker.ref_background = np.zeros((240, 320, 3), dtype=np.uint8)
    tracker.stable_start_time = time.time() - 2.0
    tracker.stable_frame_count = 4

    mock_ws = AsyncMock()
    frame = np.zeros((240, 320, 3), dtype=np.uint8)

    with (
        patch("app.ai.object_detector.object_detector.detect_all_objects", return_value=[(20, 20, 80, 80), (150, 20, 210, 80)]),
        patch("app.ai.feature_extractor.feature_extractor.get_embedding", return_value=emb),
    ):
        await process_camera_frame(
            db=db_session,
            cart_id="cart-rules-1",
            cart_number="CART-R1",
            image_data=frame,
            websocket=mock_ws,
            hand_present=False,
            face_present=False,
            motion=False,
        )

    db_session.refresh(open_rem_alert)
    assert open_rem_alert.status == "RESOLVED"
    ok, msg, reason = CartStateMachine.validate_can_checkout(sess, db_session, detected_objects_count=2)
    assert ok is True, msg


def test_wrong_item_triggers_at_low_threshold_when_margin_met():
    """R3: A mismatched runner-up >= th_low (e.g. 0.74) with >= min_margin must trigger WRONG_ITEM, not REVIEW."""
    from app.services.cart_state_machine import CartStateMachine, DecisionOutcome

    outcome, reason, _ = CartStateMachine.evaluate_placement(
        scanned_product_score=0.40,
        runner_up_score=0.74,
        runner_up_product_name="Bottle",
    )
    assert outcome == DecisionOutcome.WRONG_ITEM
    assert "Wrong item" in reason


@pytest.mark.anyio
async def test_extra_unscanned_object_while_pending_item_exists_raises_unscanned_add(db_session):
    """R4/R6: Scanning 1 item and placing 2 objects must flag UNSCANNED_ADD for the extra unscanned object."""
    sess = CartSession(id=str(uuid.uuid4()), cart_id="cart-rules-1", status="ACTIVE", cart_empty_verified=True)
    db_session.add(sess)
    item = CartItem(id="itm-extra-1", session_id=sess.id, product_id="prod-1", quantity=1, unit_price=20.0, status="PENDING")
    db_session.add(item)
    db_session.commit()

    tracker = get_tracker("cart-rules-1")
    tracker.ref_background = np.zeros((240, 320, 3), dtype=np.uint8)
    tracker.stable_start_time = time.time() - 2.0
    tracker.stable_frame_count = 4

    mock_ws = AsyncMock()
    frame = np.zeros((240, 320, 3), dtype=np.uint8)

    with (
        patch("app.ai.object_detector.object_detector.detect_all_objects", return_value=[(20, 20, 90, 90), (140, 20, 210, 90)]),
        patch("app.ai.feature_extractor.feature_extractor.get_embedding", return_value=[0.5] * 512),
        patch(
            "app.ai.vector_store.VectorStoreMatcher.find_nearest_product",
            side_effect=[
                [{"barcode": "111111", "product_name": "Product One", "similarity": 0.92}],
                [{"barcode": "222222", "product_name": "Product Two", "similarity": 0.88}],
            ],
        ),
        patch("app.ai.object_detector.object_detector.save_evidence_snapshot", return_value="evidence/extra.jpg"),
    ):
        await process_camera_frame(
            db=db_session,
            cart_id="cart-rules-1",
            cart_number="CART-R1",
            image_data=frame,
            websocket=mock_ws,
            hand_present=False,
            face_present=False,
            motion=False,
        )

    db_session.refresh(item)
    assert item.status == "VERIFIED"
    unscanned = db_session.query(Alert).filter(Alert.session_id == sess.id, Alert.violation_type == ViolationType.UNSCANNED_ADD.value).first()
    assert unscanned is not None
    assert "Product Two" in unscanned.message


@pytest.mark.anyio
async def test_wrong_item_low_score_unrelated_object_does_not_become_unscanned_or_staff_check(db_session):
    """Placing an unrelated/low-score wrong item after scan must trigger WRONG_ITEM_PLACED (not NEEDS_STAFF_CHECK) and not raise UNSCANNED_ADD on next frame."""
    sess = CartSession(id=str(uuid.uuid4()), cart_id="cart-rules-1", status="ACTIVE", cart_empty_verified=True)
    db_session.add(sess)
    item = CartItem(id="itm-wrong-unrel", session_id=sess.id, product_id="prod-1", quantity=1, unit_price=20.0, status="PENDING")
    db_session.add(item)
    db_session.commit()

    tracker = get_tracker("cart-rules-1")
    tracker.ref_background = np.zeros((240, 320, 3), dtype=np.uint8)
    tracker.stable_start_time = time.time() - 2.0
    tracker.stable_frame_count = 4
    tracker.last_scanned_time = time.time() - 30.0  # past grace period

    mock_ws = AsyncMock()
    frame = np.zeros((240, 320, 3), dtype=np.uint8)

    with (
        patch("app.ai.object_detector.object_detector.detect_all_objects", return_value=[(20, 20, 120, 120)]),
        patch("app.ai.feature_extractor.feature_extractor.get_embedding", return_value=[0.1] * 512),
        patch(
            "app.ai.vector_store.VectorStoreMatcher.find_nearest_product",
            return_value=[{"barcode": "111111", "product_name": "Product One", "similarity": 0.30}],
        ),
        patch("app.ai.object_detector.object_detector.save_evidence_snapshot", return_value="evidence/wrong_unrel.jpg"),
    ):
        # Frame 1 & Frame 2
        for _ in range(2):
            await process_camera_frame(
                db=db_session,
                cart_id="cart-rules-1",
                cart_number="CART-R1",
                image_data=frame,
                websocket=mock_ws,
                hand_present=False,
                face_present=False,
                motion=False,
            )

    db_session.refresh(item)
    assert item.status == "WARNING"
    assert item.warning_reason == "MISMATCH"
    staff_alert = db_session.query(Alert).filter(Alert.session_id == sess.id, Alert.alert_type == "NEEDS_STAFF_CHECK").first()
    unscanned_alert = db_session.query(Alert).filter(Alert.session_id == sess.id, Alert.violation_type == ViolationType.UNSCANNED_ADD.value).first()
    wrong_alert = db_session.query(Alert).filter(Alert.session_id == sess.id, Alert.violation_type == ViolationType.WRONG_ITEM_PLACED.value).first()
    assert staff_alert is None
    assert unscanned_alert is None
    assert wrong_alert is not None
    assert "Wrong item placed for 'Product One'" in wrong_alert.message


def test_session_details_signs_supabase_evidence_urls_for_removal_warning(db_session):
    """active_warnings must sign supabase:// paths instead of returning raw supabase:// URIs to the browser."""
    from app.services.session_service import SessionService

    sess = CartSession(id=str(uuid.uuid4()), cart_id="cart-rules-1", status="ACTIVE", cart_empty_verified=True)
    db_session.add(sess)
    item = CartItem(
        id="itm-ev-1",
        session_id=sess.id,
        product_id="prod-1",
        quantity=1,
        unit_price=20.0,
        status="VERIFIED",
        last_known_crop_path="supabase://smartcart-evidence/evidence/last_known.jpg",
    )
    alert = Alert(
        cart_id="cart-rules-1",
        session_id=sess.id,
        item_id="itm-ev-1",
        alert_type="UNAUTHORIZED_REMOVE",
        violation_type=ViolationType.UNAUTHORIZED_REMOVE.value,
        severity="HIGH",
        message="This item appears to have been removed: Product One",
        evidence_path="supabase://smartcart-evidence/evidence/curr_frame.jpg",
        status="OPEN",
    )
    db_session.add_all([item, alert])
    db_session.commit()

    with patch(
        "app.services.storage_service.storage_service.create_signed_download_url",
        side_effect=lambda p, expires_in=300: f"https://signed.example.com/{p.split('/')[-1]}",
    ):
        details = SessionService.get_session_details(db_session, sess.id)

    warn = details["active_warnings"][0]
    assert warn["evidence_url"] == "https://signed.example.com/curr_frame.jpg"
    assert warn["current_evidence"] == "https://signed.example.com/curr_frame.jpg"
    assert warn["last_known_image"] == "https://signed.example.com/last_known.jpg"


@pytest.mark.anyio
async def test_swapping_verified_item_for_another_item_raises_both_remove_and_unscanned_warnings(db_session):
    """Removing a VERIFIED item and placing another item (even within 10s grace) must raise UNAUTHORIZED_REMOVE and UNSCANNED_ADD."""
    sess = CartSession(id=str(uuid.uuid4()), cart_id="cart-rules-1", status="ACTIVE", cart_empty_verified=True)
    db_session.add(sess)
    # Stored snapshot for Product One
    emb1 = [1.0] + [0.0] * 511
    # Swapped object has moderate cosine sim (0.68 >= 0.65) to emb1, but strongly matches Product Two (0.95)
    emb2 = [0.68, 0.7332] + [0.0] * 510
    verified = CartItem(
        id="itm-swap-1",
        session_id=sess.id,
        product_id="prod-1",
        quantity=1,
        unit_price=20.0,
        status="VERIFIED",
        crop_embedding=json.dumps(emb1),
        bounding_box=json.dumps({"x": 0.1, "y": 0.1, "width": 0.2, "height": 0.2}),
    )
    db_session.add(verified)
    db_session.commit()

    tracker = get_tracker("cart-rules-1")
    tracker.ref_background = np.zeros((240, 320, 3), dtype=np.uint8)
    tracker.stable_start_time = time.time() - 1.0
    tracker.stable_frame_count = 3
    tracker.last_scanned_time = time.time() - 2.0  # within 10s grace period

    mock_ws = AsyncMock()
    frame = np.zeros((240, 320, 3), dtype=np.uint8)

    with (
        patch("app.ai.object_detector.object_detector.detect_all_objects", return_value=[(20, 20, 120, 120)]),
        patch("app.ai.feature_extractor.feature_extractor.get_embedding", return_value=emb2),
        patch(
            "app.ai.vector_store.VectorStoreMatcher.find_nearest_product",
            return_value=[{"barcode": "222222", "product_name": "Product Two", "similarity": 0.95}],
        ),
        patch("app.ai.object_detector.object_detector.save_evidence_snapshot", return_value="evidence/swap.jpg"),
    ):
        await process_camera_frame(
            db=db_session,
            cart_id="cart-rules-1",
            cart_number="CART-R1",
            image_data=frame,
            websocket=mock_ws,
            hand_present=False,
            face_present=False,
            motion=False,
        )

    rem_alert = db_session.query(Alert).filter(Alert.session_id == sess.id, Alert.violation_type == ViolationType.UNAUTHORIZED_REMOVE.value).first()
    add_alert = db_session.query(Alert).filter(Alert.session_id == sess.id, Alert.violation_type == ViolationType.UNSCANNED_ADD.value).first()
    assert rem_alert is not None
    assert add_alert is not None
    assert "Product Two" in add_alert.message


@pytest.mark.anyio
async def test_empty_cart_with_exposure_shift_or_stabilizing_does_not_raise_not_empty(db_session):
    """Uniform lighting/exposure shift or <2s stabilization on an empty cart must not raise CART_NOT_EMPTY_AT_START."""
    sess = CartSession(id=str(uuid.uuid4()), cart_id="cart-rules-1", status="ACTIVE", cart_empty_verified=False)
    db_session.add(sess)
    db_session.commit()

    tracker = get_tracker("cart-rules-1")
    tracker.ref_background = np.full((240, 320, 3), 100, dtype=np.uint8)
    # Only 0.8s stable (< 2.0s EMPTY_STABLE_SECONDS) with +25 exposure shift on an empty cart
    tracker.stable_start_time = time.time() - 0.8
    tracker.stable_frame_count = 2

    mock_ws = AsyncMock()
    shifted_empty = np.full((240, 320, 3), 125, dtype=np.uint8)

    await process_camera_frame(
        db=db_session,
        cart_id="cart-rules-1",
        cart_number="CART-R1",
        image_data=shifted_empty,
        websocket=mock_ws,
        hand_present=False,
        face_present=False,
        motion=False,
    )

    alert = db_session.query(Alert).filter(
        Alert.session_id == sess.id,
        Alert.violation_type == ViolationType.CART_NOT_EMPTY_AT_START.value,
    ).first()
    assert alert is None

    # After >= 2.0s stable with same exposure shift, empty start must verify cleanly
    tracker.stable_start_time = time.time() - 2.5
    await process_camera_frame(
        db=db_session,
        cart_id="cart-rules-1",
        cart_number="CART-R1",
        image_data=shifted_empty,
        websocket=mock_ws,
        hand_present=False,
        face_present=False,
        motion=False,
    )
    db_session.refresh(sess)
    assert sess.cart_empty_verified is True


@pytest.mark.anyio
async def test_idle_frame_skips_redundant_clip_and_thin_removal_triggers_immediately(db_session):
    """Unchanged idle frames skip heavy CLIP matching; removing even a small/thin item triggers judgement immediately."""
    sess = CartSession(
        id="sess-fast-removal",
        cart_id="cart-rules-1",
        status="ACTIVE",
        cart_empty_verified=True,
    )
    db_session.add(sess)
    db_session.flush()

    item = CartItem(
        id="item-pen-verified",
        session_id=sess.id,
        product_id="prod-1",
        quantity=1,
        unit_price=20.0,
        status="VERIFIED",
        crop_embedding=json.dumps([1.0] * 512),
        bounding_box=json.dumps({"x": 0.35, "y": 0.35, "width": 0.2, "height": 0.1}),
    )
    db_session.add(item)
    db_session.commit()

    tracker = get_tracker("cart-rules-1")
    empty_bg = np.full((240, 320, 3), 210, dtype=np.uint8)
    with_pen = empty_bg.copy()
    with_pen[90:115, 100:220] = (20, 110, 40)  # thin pen-like strip (~3.9% pixels)

    tracker.ref_background = empty_bg
    tracker.last_judged_frame = with_pen.copy()
    tracker.last_judged_time = time.time() - 0.5
    tracker.stable_start_time = time.time() - 1.0
    tracker.stable_frame_count = 3

    mock_ws = AsyncMock()

    # 1. Identical idle frame within 4s -> must skip heavy judgement (zero CLIP calls)
    with patch("app.ai.feature_extractor.feature_extractor.get_embedding") as mock_emb:
        await process_camera_frame(
            db=db_session,
            cart_id="cart-rules-1",
            cart_number="CART-R1",
            image_data=with_pen,
            websocket=mock_ws,
            hand_present=False,
            face_present=False,
            motion=False,
        )
        assert mock_emb.call_count == 0

    # 2. Pen removed -> small visual delta vs last_judged_frame triggers immediate UNAUTHORIZED_REMOVE alert
    mock_ws.reset_mock()
    tracker.stable_start_time = time.time() - 0.3
    tracker.stable_frame_count = 2
    with patch("app.ai.object_detector.object_detector.detect_all_objects", return_value=[]):
        await process_camera_frame(
            db=db_session,
            cart_id="cart-rules-1",
            cart_number="CART-R1",
            image_data=empty_bg,
            websocket=mock_ws,
            hand_present=False,
            face_present=False,
            motion=False,
        )

    alert = db_session.query(Alert).filter(
        Alert.session_id == sess.id,
        Alert.violation_type == ViolationType.UNAUTHORIZED_REMOVE.value,
        Alert.status == "OPEN",
    ).first()
    assert alert is not None


def test_detector_filters_thin_slivers_and_merges_adjacent_fragments():
    """Detector ignores thin border slivers and merges closely adjacent fragments of one item without merging separate items."""
    from app.ai.object_detector import object_detector

    ref = np.full((240, 320, 3), 210, dtype=np.uint8)
    curr = ref.copy()
    # Thin 1D edge sliver (width 6 px, height 220 px)
    curr[10:230, 2:8] = (20, 20, 20)
    # One item split into two fragments ~4px apart on left side
    curr[60:110, 40:80] = (15, 100, 180)
    curr[114:160, 40:80] = (15, 100, 180)
    # Second well-separated item on right side
    curr[60:140, 220:280] = (180, 40, 40)

    boxes = object_detector.detect_all_objects(ref, curr)
    assert len(boxes) == 2
    for (x1, y1, x2, y2) in boxes:
        assert (x2 - x1) >= 18 and (y2 - y1) >= 18


@pytest.mark.anyio
async def test_pending_item_picks_best_matching_region_and_clears_warning_reason(db_session):
    """When multiple unmatched boxes exist, pending item selects the best-matching region and clears warning_reason."""
    sess = CartSession(
        id="sess-best-region",
        cart_id="cart-rules-1",
        status="ACTIVE",
        cart_empty_verified=True,
    )
    db_session.add(sess)
    db_session.flush()

    pending = CartItem(
        id="itm-reposition-clear",
        session_id=sess.id,
        product_id="prod-1",
        quantity=1,
        unit_price=20.0,
        status="WARNING",
        warning_reason="REPOSITION",
    )
    db_session.add(pending)
    db_session.commit()

    tracker = get_tracker("cart-rules-1")
    tracker.ref_background = np.zeros((240, 320, 3), dtype=np.uint8)
    tracker.stable_start_time = time.time() - 1.0
    tracker.stable_frame_count = 3

    mock_ws = AsyncMock()
    frame = np.full((240, 320, 3), 120, dtype=np.uint8)
    vec_other = [0.1] * 512
    vec_match = [0.9] * 512

    def fake_nearest(db, qvec, top_k=5):
        if qvec[0] > 0.5:
            return [{"barcode": "111111", "product_name": "Product One", "similarity": 0.93}]
        return [{"barcode": "222222", "product_name": "Product Two", "similarity": 0.89}]

    with (
        patch("app.ai.object_detector.object_detector.detect_all_objects", return_value=[(10, 10, 70, 70), (140, 80, 240, 180)]),
        patch("app.ai.feature_extractor.feature_extractor.get_embedding", side_effect=[vec_other, vec_match]),
        patch("app.ai.vector_store.VectorStoreMatcher.find_nearest_product", side_effect=fake_nearest),
        patch("app.ai.vector_store.VectorStoreMatcher.verify_claimed_barcode", return_value=(False, 0.0)),
        patch("app.ai.object_detector.object_detector.save_evidence_snapshot", return_value="evidence/ok.jpg"),
    ):
        await process_camera_frame(
            db=db_session,
            cart_id="cart-rules-1",
            cart_number="CART-R1",
            image_data=frame,
            websocket=mock_ws,
            hand_present=False,
            face_present=False,
            motion=False,
        )

    db_session.refresh(pending)
    assert pending.status == "VERIFIED"
    assert pending.warning_reason is None
    extra_alert = db_session.query(Alert).filter(
        Alert.session_id == sess.id,
        Alert.violation_type == ViolationType.UNSCANNED_ADD.value,
        Alert.status == "OPEN",
    ).first()
    assert extra_alert is not None


@pytest.mark.anyio
async def test_removing_unscanned_item_clears_warning_even_with_missing_or_pending_item(db_session):
    """Removing an unscanned item must clear UNSCANNED_ADD alerts and WARNING_UNSCANNED placeholders immediately."""
    sess = CartSession(
        id="sess-clear-unscanned",
        cart_id="cart-rules-1",
        status="ACTIVE",
        cart_empty_verified=True,
    )
    db_session.add(sess)
    db_session.flush()

    # Existing missing verified item + placeholder WARNING_UNSCANNED + open UNSCANNED_ADD alert
    verified = CartItem(
        id="itm-pen-missing",
        session_id=sess.id,
        product_id="prod-1",
        quantity=1,
        unit_price=20.0,
        status="VERIFIED",
        crop_embedding=json.dumps([0.8] * 512),
        bounding_box=json.dumps({"x": 0.2, "y": 0.2, "width": 0.2, "height": 0.2}),
    )
    placeholder = CartItem(
        id="itm-placeholder-unscanned",
        session_id=sess.id,
        product_id="prod-2",
        quantity=1,
        unit_price=30.0,
        status="WARNING_UNSCANNED",
        warning_reason="UNSCANNED",
    )
    unscanned_alert = Alert(
        id="alt-unscanned-1",
        cart_id="cart-rules-1",
        session_id=sess.id,
        alert_type="UNSCANNED_ITEM",
        violation_type=ViolationType.UNSCANNED_ADD.value,
        severity="HIGH",
        message="Unscanned item placed in cart: GUM",
        status="OPEN",
    )
    db_session.add_all([verified, placeholder, unscanned_alert])
    db_session.commit()

    tracker = get_tracker("cart-rules-1")
    empty_bg = np.full((240, 320, 3), 210, dtype=np.uint8)
    # Simulate faint residual exposure/shadow (< 38 max diff) after removing the unscanned item
    shadow_empty = empty_bg.copy()
    shadow_empty[60:140, 100:180] = 180  # 30-level faint shadow (< 38 max diff, 210 - 180 = 30)

    tracker.ref_background = empty_bg
    tracker.last_judged_frame = shadow_empty.copy()  # Even if frame matches, open alert triggers evaluation
    tracker.last_judged_time = time.time() - 0.2
    tracker.stable_start_time = time.time() - 1.0
    tracker.stable_frame_count = 3

    mock_ws = AsyncMock()
    await process_camera_frame(
        db=db_session,
        cart_id="cart-rules-1",
        cart_number="CART-R1",
        image_data=shadow_empty,
        websocket=mock_ws,
        hand_present=False,
        face_present=False,
        motion=False,
    )

    db_session.refresh(unscanned_alert)
    assert unscanned_alert.status == "RESOLVED"
    remaining_placeholder = db_session.query(CartItem).filter(CartItem.id == "itm-placeholder-unscanned").first()
    assert remaining_placeholder is None


@pytest.mark.anyio
async def test_returning_removed_item_at_different_angle_clears_removal_warning_via_catalog(db_session):
    """Putting a removed item back in the basket at a rotated angle matches via 360 catalog vectors and clears the warning."""
    from app.models.product import ProductEmbedding
    from app.models.alert import ReviewCase

    vec_front = [1.0, 0.0] + [0.0] * 510
    vec_back = [0.0, 1.0] + [0.0] * 510  # orthogonal (0.0 cosine sim vs vec_front!)

    db_session.add(ProductEmbedding(
        product_id="prod-1",
        barcode="111111",
        angle_tag="back",
        embedding_json=json.dumps(vec_back),
        preprocessing_version="v2_bilinear_224",
    ))

    sess = CartSession(id="sess-return-rotated", cart_id="cart-rules-1", status="ACTIVE", cart_empty_verified=True)
    db_session.add(sess)
    db_session.flush()

    item = CartItem(
        id="itm-rotated-back",
        session_id=sess.id,
        product_id="prod-1",
        quantity=1,
        unit_price=20.0,
        status="VERIFIED",
        crop_embedding=json.dumps(vec_front),
        bounding_box=json.dumps({"x": 0.2, "y": 0.2, "width": 0.2, "height": 0.2}),
    )
    removal_alert = Alert(
        id="alt-remove-rotated",
        cart_id="cart-rules-1",
        session_id=sess.id,
        item_id=item.id,
        alert_type="UNAUTHORIZED_REMOVE",
        violation_type=ViolationType.UNAUTHORIZED_REMOVE.value,
        severity="HIGH",
        message="This item appears to have been removed: Product One",
        status="OPEN",
    )
    rc = ReviewCase(
        id="rc-rotated",
        alert_id=removal_alert.id,
        cart_id="cart-rules-1",
        confidence=0.2,
        evidence_image_url="",
        top_candidates_json="[]",
        status="PENDING",
    )
    db_session.add_all([item, removal_alert, rc])
    db_session.commit()

    tracker = get_tracker("cart-rules-1")
    tracker.ref_background = np.zeros((240, 320, 3), dtype=np.uint8)
    tracker.stable_start_time = time.time() - 1.0
    tracker.stable_frame_count = 3

    mock_ws = AsyncMock()
    frame = np.full((240, 320, 3), 120, dtype=np.uint8)

    with (
        patch("app.ai.object_detector.object_detector.detect_all_objects", return_value=[(80, 70, 180, 170)]),
        patch("app.ai.feature_extractor.feature_extractor.get_embedding", return_value=vec_back),
    ):
        await process_camera_frame(
            db=db_session,
            cart_id="cart-rules-1",
            cart_number="CART-R1",
            image_data=frame,
            websocket=mock_ws,
            hand_present=False,
            face_present=False,
            motion=False,
        )

    db_session.refresh(removal_alert)
    db_session.refresh(rc)
    db_session.refresh(item)
    assert removal_alert.status == "RESOLVED"
    assert rc.status == "RESOLVED"
    assert json.loads(item.crop_embedding) == vec_back
    unscanned = db_session.query(Alert).filter(
        Alert.session_id == sess.id,
        Alert.violation_type == ViolationType.UNSCANNED_ADD.value,
        Alert.status == "OPEN",
    ).first()
    assert unscanned is None


@pytest.mark.anyio
async def test_returning_one_of_two_removed_items_clears_only_returned_item_alert(db_session):
    """Returning item A while item B is still out resolves A's removal alert immediately while keeping B's open."""
    vec_a = [1.0, 0.0] + [0.0] * 510
    vec_b = [0.0, 1.0] + [0.0] * 510

    sess = CartSession(id="sess-partial-return", cart_id="cart-rules-1", status="ACTIVE", cart_empty_verified=True)
    db_session.add(sess)
    db_session.flush()

    item_a = CartItem(
        id="itm-part-a",
        session_id=sess.id,
        product_id="prod-1",
        quantity=1,
        unit_price=20.0,
        status="VERIFIED",
        crop_embedding=json.dumps(vec_a),
        bounding_box=json.dumps({"x": 0.1, "y": 0.2, "width": 0.2, "height": 0.2}),
    )
    item_b = CartItem(
        id="itm-part-b",
        session_id=sess.id,
        product_id="prod-2",
        quantity=1,
        unit_price=30.0,
        status="VERIFIED",
        crop_embedding=json.dumps(vec_b),
        bounding_box=json.dumps({"x": 0.6, "y": 0.2, "width": 0.2, "height": 0.2}),
    )
    alt_a = Alert(
        id="alt-part-a",
        cart_id="cart-rules-1",
        session_id=sess.id,
        item_id=item_a.id,
        alert_type="UNAUTHORIZED_REMOVE",
        violation_type=ViolationType.UNAUTHORIZED_REMOVE.value,
        severity="HIGH",
        message="Removed A",
        status="OPEN",
    )
    alt_b = Alert(
        id="alt-part-b",
        cart_id="cart-rules-1",
        session_id=sess.id,
        item_id=item_b.id,
        alert_type="UNAUTHORIZED_REMOVE",
        violation_type=ViolationType.UNAUTHORIZED_REMOVE.value,
        severity="HIGH",
        message="Removed B",
        status="OPEN",
    )
    db_session.add_all([item_a, item_b, alt_a, alt_b])
    db_session.commit()

    tracker = get_tracker("cart-rules-1")
    tracker.ref_background = np.zeros((240, 320, 3), dtype=np.uint8)
    tracker.stable_start_time = time.time() - 1.0
    tracker.stable_frame_count = 3

    mock_ws = AsyncMock()
    frame = np.full((240, 320, 3), 120, dtype=np.uint8)

    with (
        patch("app.ai.object_detector.object_detector.detect_all_objects", return_value=[(30, 40, 100, 110)]),
        patch("app.ai.feature_extractor.feature_extractor.get_embedding", return_value=vec_a),
    ):
        await process_camera_frame(
            db=db_session,
            cart_id="cart-rules-1",
            cart_number="CART-R1",
            image_data=frame,
            websocket=mock_ws,
            hand_present=False,
            face_present=False,
            motion=False,
        )

    db_session.refresh(alt_a)
    db_session.refresh(alt_b)
    assert alt_a.status == "RESOLVED"
    assert alt_b.status == "OPEN"
