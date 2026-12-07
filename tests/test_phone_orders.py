"""Phone orders: Mary (voice agent) → n8n → /api/phone-order → SMS link → /upload/<token> → flow."""
import io
import logging
import re

import pytest
import requests

import app as app_module
from app import PRODUCTS

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
KEY = "test-phone-order-key"
AUTH = {"X-Phone-Order-Key": KEY}


class FakeResponse:
    def __init__(self, status_code=202):
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"{self.status_code} error")


@pytest.fixture
def phone_orders(monkeypatch, temp_storage):
    """Phone orders switched on, with storage in a temporary folder."""
    monkeypatch.setattr(app_module, "PHONE_ORDER_KEY", KEY)
    return temp_storage


@pytest.fixture
def flow(monkeypatch):
    calls = []

    def fake_post(url, json, timeout):
        calls.append({"url": url, "json": json, "timeout": timeout})
        return FakeResponse()

    monkeypatch.setattr(app_module, "FLOW_ORDER_URL", "https://example.test/flow")
    monkeypatch.setattr(app_module.requests, "post", fake_post)
    return calls


@pytest.fixture
def phone_order():
    """What n8n sends after Mary takes an order for 500 double-sided silk cards."""
    return {
        "key": "business_cards",
        "variant": "standard_c2s_silk",
        "sides": "4/4",
        "qty": 500,
        "rounded_corners": True,
        "customer_name": "Maple Street Bakery",
        "phone": "(780) 555-1234",
        "needs_design": False,
        "notes": "Pickup preferred",
    }


def create(client, payload, headers=AUTH):
    response = client.post("/api/phone-order", json=payload, headers=headers)
    return response.status_code, response.get_json()


def token_from(upload_url):
    return upload_url.rsplit("/upload/", 1)[1]


def upload(client, token, data=PNG, filename="design.png"):
    return client.post(f"/upload/{token}", data={"file": (io.BytesIO(data), filename)},
                       content_type="multipart/form-data")


@pytest.fixture
def created(client, phone_orders, phone_order):
    """A phone order that is waiting for its design. Returns (response data, token)."""
    status, data = create(client, phone_order)
    assert status == 201
    return data, token_from(data["upload_url"])


# ---------- Creating a phone order ----------

def test_phone_order_is_created_with_server_price(client, phone_orders, phone_order):
    status, data = create(client, {**phone_order, "price": 1, "amount": 1})
    variant = PRODUCTS["business_cards"]["variants"]["standard_c2s_silk"]
    expected = variant["sides_pricing"]["4/4"]["500"] + PRODUCTS["business_cards"]["addons"]["rounded_corners"]["price"]
    assert status == 201
    assert data["amount"] == expected
    assert data["status"] == "awaiting_design"
    assert re.fullmatch(r"[0-9A-F]{8}", data["order_id"])


def test_phone_order_returns_an_absolute_upload_link(client, phone_orders, phone_order):
    _, data = create(client, phone_order)
    assert data["upload_url"].startswith("http://localhost/upload/")
    assert data["link_valid_days"] == 7


def test_upload_link_is_https_behind_app_service(client, phone_orders, phone_order):
    response = client.post("/api/phone-order", json=phone_order,
                           headers={**AUTH, "X-Forwarded-Proto": "https"})
    assert response.get_json()["upload_url"].startswith("https://localhost/upload/")


def test_phone_order_is_saved_but_not_sent_to_flow_yet(client, phone_orders, phone_order, flow):
    _, data = create(client, phone_order)
    saved = phone_orders.load_json(f"phone-order-{data['order_id']}")
    assert saved["status"] == "awaiting_design"
    assert saved["phone"] == "7805551234"      # punctuation removed
    assert saved["customer_name"] == "Maple Street Bakery"
    assert saved["notes"] == "Pickup preferred"
    assert flow == []                            # the team gets it once the design arrives


def test_every_phone_order_gets_its_own_id_and_link(client, phone_orders, phone_order):
    _, first = create(client, phone_order)
    _, second = create(client, phone_order)
    assert first["order_id"] != second["order_id"]
    assert first["upload_url"] != second["upload_url"]


def test_upload_link_is_never_logged(client, phone_orders, phone_order, caplog):
    with caplog.at_level(logging.INFO):
        _, data = create(client, phone_order)
    assert data["order_id"] in caplog.text
    assert token_from(data["upload_url"]) not in caplog.text


def test_notes_are_trimmed_to_300_characters(client, phone_orders, phone_order):
    _, data = create(client, {**phone_order, "notes": "x" * 1000})
    assert len(phone_orders.load_json(f"phone-order-{data['order_id']}")["notes"]) == 300


# ---------- Who may create phone orders ----------

def test_phone_orders_are_off_without_a_key(client, temp_storage, phone_order, monkeypatch):
    monkeypatch.setattr(app_module, "PHONE_ORDER_KEY", None)
    status, _ = create(client, phone_order)
    assert status == 503


@pytest.mark.parametrize("headers", [{}, {"X-Phone-Order-Key": "wrong"}, {"X-Phone-Order-Key": ""}])
def test_phone_order_needs_the_right_key(client, phone_orders, phone_order, headers):
    status, _ = create(client, phone_order, headers=headers)
    assert status == 401


# ---------- Validation ----------

@pytest.mark.parametrize("name", ["", "   ", None, "A" * 101])
def test_phone_order_rejects_invalid_name(client, phone_orders, phone_order, name):
    status, _ = create(client, {**phone_order, "customer_name": name})
    assert status == 400


@pytest.mark.parametrize("phone", ["", None, "call me", "12345", "1" * 16, ["7805551234"]])
def test_phone_order_rejects_invalid_phone(client, phone_orders, phone_order, phone):
    status, data = create(client, {**phone_order, "phone": phone})
    assert status == 400
    assert "phone" in data["error"]


@pytest.mark.parametrize("phone, saved", [("+1 780 555 1234", "+17805551234"), ("780.555.1234", "7805551234")])
def test_phone_order_accepts_common_phone_formats(client, phone_orders, phone_order, phone, saved):
    _, data = create(client, {**phone_order, "phone": phone})
    assert phone_orders.load_json(f"phone-order-{data['order_id']}")["phone"] == saved


def test_phone_order_rejects_options_that_have_no_price(client, phone_orders, phone_order):
    status, data = create(client, {**phone_order, "qty": 300})
    assert status == 400
    assert data["error"]


@pytest.mark.parametrize("key", ["design_services", "does_not_exist", None])
def test_phone_order_rejects_products_that_cannot_be_ordered(client, phone_orders, phone_order, key):
    status, _ = create(client, {**phone_order, "key": key})
    assert status == 400


@pytest.mark.parametrize("body", [[1, 2], "just text", None])
def test_phone_order_body_that_is_not_an_object_is_rejected(client, phone_orders, body):
    response = client.post("/api/phone-order", json=body, headers=AUTH)
    assert response.status_code == 400


# ---------- The upload page ----------

def test_upload_page_shows_the_order(client, created):
    data, token = created
    response = client.get(f"/upload/{token}")
    assert response.status_code == 200
    assert data["order_id"].encode() in response.data
    assert b"Maple Street Bakery" in response.data
    assert b'id="upload-form"' in response.data


@pytest.mark.parametrize("token", ["nonsense", "a.b.c"])
def test_upload_page_with_a_bad_link_is_404(client, phone_orders, token):
    response = client.get(f"/upload/{token}")
    assert response.status_code == 404
    assert b"link doesn" in response.data


def test_upload_link_expires(client, created, monkeypatch):
    _, token = created
    monkeypatch.setattr(app_module, "UPLOAD_LINK_SECONDS", -1)
    assert client.get(f"/upload/{token}").status_code == 404
    assert upload(client, token).status_code == 404


def test_a_design_download_token_is_not_an_upload_link(client, phone_orders, uploaded_file):
    # Tokens are signed for one purpose only (different salt).
    download_token = phone_orders.signed_url(uploaded_file).rsplit("/", 1)[1]
    assert client.get(f"/upload/{download_token}").status_code == 404


def test_upload_page_for_a_deleted_order_is_404(client, created, phone_orders):
    data, token = created
    import os
    os.remove(os.path.join(phone_orders.root, f"phone-order-{data['order_id']}.json"))
    assert client.get(f"/upload/{token}").status_code == 404


# ---------- Uploading the design completes the order ----------

def test_upload_sends_the_complete_order_to_flow(client, created, flow):
    data, token = created
    response = upload(client, token)
    assert response.status_code == 202
    assert len(flow) == 1
    sent = flow[0]["json"]
    assert sent["order_id"] == data["order_id"]
    assert sent["amount"] == data["amount"]
    assert sent["customer_name"] == "Maple Street Bakery"
    assert sent["product"] == PRODUCTS["business_cards"]["category"]
    assert "qty 500" in sent["details"] and "Rounded corners" in sent["details"]
    assert sent["source"] == "phone"
    assert sent["phone"] == "7805551234"


def test_flow_gets_a_working_link_to_the_uploaded_design(client, created, flow):
    _, token = created
    upload(client, token)
    link = flow[0]["json"]["design_url"]
    download = client.get(link.replace("http://localhost", ""))
    assert download.status_code == 200
    assert download.data.startswith(b"\x89PNG")


def test_order_is_marked_as_received_after_upload(client, created, flow, phone_orders):
    data, token = created
    upload(client, token)
    saved = phone_orders.load_json(f"phone-order-{data['order_id']}")
    assert saved["status"] == "design_received"
    assert phone_orders.exists(saved["file_id"])
    page = client.get(f"/upload/{token}")
    assert page.status_code == 200
    assert b"We have your design" in page.data


def test_second_upload_with_the_same_link_is_refused(client, created, flow):
    _, token = created
    upload(client, token)
    second = upload(client, token)
    assert second.status_code == 409
    assert len(flow) == 1


def test_invalid_file_is_rejected_and_order_still_waits(client, created, flow, phone_orders):
    data, token = created
    response = upload(client, token, data=b"PK\x03\x04" + b"\x00" * 32, filename="design.pdf")
    assert response.status_code == 400
    assert flow == []
    assert phone_orders.load_json(f"phone-order-{data['order_id']}")["status"] == "awaiting_design"


def test_missing_file_is_rejected(client, created, flow):
    _, token = created
    response = client.post(f"/upload/{token}", data={}, content_type="multipart/form-data")
    assert response.status_code == 400
    assert flow == []


def test_flow_failure_lets_the_customer_try_again(client, created, monkeypatch, phone_orders):
    data, token = created
    monkeypatch.setattr(app_module, "FLOW_ORDER_URL", "https://example.test/flow")
    monkeypatch.setattr(app_module.requests, "post", lambda url, json, timeout: FakeResponse(500))
    assert upload(client, token).status_code == 502
    assert phone_orders.load_json(f"phone-order-{data['order_id']}")["status"] == "awaiting_design"


def test_upload_is_unavailable_without_flow_url(client, created, monkeypatch):
    _, token = created
    monkeypatch.setattr(app_module, "FLOW_ORDER_URL", None)
    assert upload(client, token).status_code == 503
