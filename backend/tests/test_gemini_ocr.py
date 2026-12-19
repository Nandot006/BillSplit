"""Gemini-backed OCR + taxonomy (app/services/ocr/gemini.py), plus the
receipt regression fixtures in tests/fixtures/receipts/. A fake client
stands in for the google-genai SDK, so nothing here touches the network."""

import json
import uuid
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.models.bill import Bill, BillStatus
from app.models.group import Group
from app.models.taxonomy import BaseType, DietaryFlag, FlavorTag
from app.models.user import User
from app.services.ocr.base import OCRProviderError
from app.services.ocr.gemini import (
    GeminiReceiptOCRProvider,
    GeminiTaxonomyClassifier,
    ItemTags,
    ItemTagsBatch,
    ReceiptExtraction,
    build_taxonomy_prompt,
    detect_image_media_type,
    receipt_extraction_to_ocr_result,
)
from app.services.ocr.pipeline import process_bill
from app.services.ocr.taxonomy_classifier import TaxonomyClassificationError

FIXTURE_DIR = Path(__file__).parent / "fixtures" / "receipts"
FIXTURES = sorted(FIXTURE_DIR.glob("*.json"))

JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 16
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16


class FakeModels:
    """Stands in for google.genai's client.models. `outputs` are the
    Pydantic objects the API would return; each is served both as
    response.parsed and as response.text (JSON), like the real SDK."""

    def __init__(self, outputs=None, error=None, parsed_empty=False):
        self.outputs = list(outputs or [])
        self.error = error
        self.parsed_empty = parsed_empty
        self.calls = []

    def generate_content(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        output = self.outputs.pop(0)
        return SimpleNamespace(
            parsed=None if self.parsed_empty else output,
            text=output.model_dump_json(),
            usage_metadata=SimpleNamespace(prompt_token_count=1, candidates_token_count=1),
        )


class FakeClient:
    def __init__(self, outputs=None, error=None, parsed_empty=False):
        self.models = FakeModels(outputs, error, parsed_empty)


def _load(path: Path) -> dict:
    return json.loads(path.read_text())


def _money(value):
    return None if value is None else Decimal(value)


# --- regression fixtures -----------------------------------------------------


@pytest.mark.parametrize("fixture_path", FIXTURES, ids=lambda p: p.stem)
def test_receipt_fixture_normalizes_as_expected(fixture_path):
    fixture = _load(fixture_path)
    extraction = ReceiptExtraction.model_validate(fixture["model_response"])
    expected = fixture["expected"]

    result = receipt_extraction_to_ocr_result(extraction)

    assert result.merchant_name == expected["merchant_name"]
    assert result.tax_total == _money(expected["tax_total"])
    assert result.tip_total == _money(expected["tip_total"])
    assert [(i.parsed_name, i.price, i.quantity) for i in result.line_items] == [
        (i["parsed_name"], Decimal(i["price"]), i["quantity"]) for i in expected["items"]
    ]


@pytest.mark.parametrize("fixture_path", FIXTURES, ids=lambda p: p.stem)
def test_receipt_fixture_through_full_pipeline(fixture_path, db_session_factory):
    fixture = _load(fixture_path)
    expected = fixture["expected"]
    db = db_session_factory()
    user = User(id=uuid.uuid4(), email="u@example.com")
    db.add(user)
    db.flush()
    group = Group(name="Fixture Group", creator_user_id=user.id)
    db.add(group)
    db.flush()
    bill = Bill(group_id=group.id, status=BillStatus.PROCESSING, image_storage_path="x.jpg")
    db.add(bill)
    db.commit()

    receipt_client = FakeClient([ReceiptExtraction.model_validate(fixture["model_response"])])
    item_count = len(expected["items"])
    taxonomy_client = FakeClient(
        [
            ItemTagsBatch(
                items=[
                    ItemTags(index=i, base_type=BaseType.ENTREE, flavor_tags=[], dietary_flags=[])
                    for i in range(item_count)
                ]
            )
        ]
    )

    process_bill(
        db,
        bill,
        JPEG_BYTES,
        GeminiReceiptOCRProvider(client=receipt_client, model="test-model"),
        GeminiTaxonomyClassifier(client=taxonomy_client, model="test-model"),
    )
    db.refresh(bill)

    if expected["items"]:
        assert bill.status == BillStatus.NEEDS_REVIEW
        assert bill.subtotal == Decimal(expected["subtotal"])
        assert bill.merchant_name == expected["merchant_name"]
        assert sorted(i.parsed_name for i in bill.items) == sorted(
            i["parsed_name"] for i in expected["items"]
        )
        assert all(i.base_type == BaseType.ENTREE for i in bill.items)
    else:
        assert bill.status == BillStatus.NEEDS_MANUAL_ENTRY
        assert bill.items == []
        assert taxonomy_client.models.calls == []  # no items -> no tagging call
    db.close()


# --- GeminiReceiptOCRProvider ------------------------------------------------


def test_detect_image_media_type():
    assert detect_image_media_type(JPEG_BYTES) == "image/jpeg"
    assert detect_image_media_type(PNG_BYTES) == "image/png"
    assert detect_image_media_type(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "image/webp"
    assert detect_image_media_type(b"GIF89a....") == "image/gif"
    assert detect_image_media_type(b"\x00\x00\x00\x18ftypheic") is None  # HEIC


def test_receipt_provider_sends_image_and_schema():
    client = FakeClient([ReceiptExtraction(is_receipt=True, items=[])])
    GeminiReceiptOCRProvider(client=client, model="gemini-3.1-flash-lite").extract(PNG_BYTES)

    call = client.models.calls[0]
    assert call["model"] == "gemini-3.1-flash-lite"
    assert call["config"].response_schema is ReceiptExtraction
    assert call["config"].response_mime_type == "application/json"
    image_part = call["contents"][0]
    assert image_part.inline_data.mime_type == "image/png"
    assert image_part.inline_data.data == PNG_BYTES


def test_receipt_provider_falls_back_to_json_text_when_parsed_is_empty():
    receipt = ReceiptExtraction(
        is_receipt=True, items=[{"name": "Tea", "quantity": 1, "line_total": 20.0}]
    )
    client = FakeClient([receipt], parsed_empty=True)
    result = GeminiReceiptOCRProvider(client=client).extract(JPEG_BYTES)
    assert [(i.parsed_name, i.price) for i in result.line_items] == [("Tea", Decimal("20.00"))]


def test_receipt_provider_rejects_unsupported_format_without_calling_api():
    client = FakeClient()
    with pytest.raises(OCRProviderError):
        GeminiReceiptOCRProvider(client=client).extract(b"not an image")
    assert client.models.calls == []


def test_receipt_provider_wraps_api_errors():
    client = FakeClient(error=RuntimeError("rate limited"))
    with pytest.raises(OCRProviderError):
        GeminiReceiptOCRProvider(client=client).extract(JPEG_BYTES)


def test_receipt_provider_without_api_key_raises(monkeypatch):
    import app.services.ocr.gemini as gemini_module

    monkeypatch.setattr(gemini_module.settings, "GEMINI_API_KEY", None)
    with pytest.raises(OCRProviderError):
        GeminiReceiptOCRProvider().extract(JPEG_BYTES)


# --- GeminiTaxonomyClassifier ------------------------------------------------


def test_taxonomy_prompt_numbers_items():
    prompt = build_taxonomy_prompt(["Masala Dosa", "Filter Coffee"])
    assert "0. Masala Dosa" in prompt
    assert "1. Filter Coffee" in prompt
    # Hard-filter safety: the prompt must ask for the "obvious" flags too,
    # or anyone who doesn't drink / avoids pork is never matched to food.
    assert "no-alcohol" in prompt and "almost all food" in prompt
    assert "no-pork / no-beef" in prompt


def test_classify_many_is_one_call_and_maps_by_index():
    batch = ItemTagsBatch(
        items=[
            ItemTags(
                index=1,
                base_type=BaseType.DRINK_NON_ALCOHOLIC,
                flavor_tags=[],
                dietary_flags=[DietaryFlag.NO_ALCOHOL, DietaryFlag.NO_ALCOHOL],
            ),
            ItemTags(
                index=0,
                base_type=BaseType.ENTREE,
                flavor_tags=[FlavorTag.SAVORY, FlavorTag.SPICY],
                dietary_flags=[DietaryFlag.VEGETARIAN],
            ),
            ItemTags(index=7, base_type=BaseType.SIDE, flavor_tags=[], dietary_flags=[]),
        ]
    )
    client = FakeClient([batch])
    results = GeminiTaxonomyClassifier(client=client).classify_many(
        ["Masala Dosa", "Filter Coffee", "Unreadable"]
    )

    assert len(client.models.calls) == 1
    assert results[0].base_type == BaseType.ENTREE
    assert results[0].dietary_flags == [DietaryFlag.VEGETARIAN]
    assert results[1].base_type == BaseType.DRINK_NON_ALCOHOLIC
    assert results[1].dietary_flags == [DietaryFlag.NO_ALCOHOL]  # de-duplicated
    assert results[2] is None  # index 7 out of range is ignored; item 2 left untagged


def test_classify_many_wraps_api_errors():
    client = FakeClient(error=RuntimeError("boom"))
    with pytest.raises(TaxonomyClassificationError):
        GeminiTaxonomyClassifier(client=client).classify_many(["Tea"])


def test_classify_many_empty_input_makes_no_call():
    client = FakeClient()
    assert GeminiTaxonomyClassifier(client=client).classify_many([]) == []
    assert client.models.calls == []


def test_whole_batch_failure_still_creates_untagged_items(db_session_factory):
    db = db_session_factory()
    user = User(id=uuid.uuid4(), email="u@example.com")
    db.add(user)
    db.flush()
    group = Group(name="G", creator_user_id=user.id)
    db.add(group)
    db.flush()
    bill = Bill(group_id=group.id, status=BillStatus.PROCESSING, image_storage_path="x.jpg")
    db.add(bill)
    db.commit()

    receipt = ReceiptExtraction(
        is_receipt=True,
        items=[{"name": "Idli", "quantity": 2, "line_total": 60.0}],
    )
    process_bill(
        db,
        bill,
        JPEG_BYTES,
        GeminiReceiptOCRProvider(client=FakeClient([receipt])),
        GeminiTaxonomyClassifier(client=FakeClient(error=RuntimeError("down"))),
    )
    db.refresh(bill)
    assert bill.status == BillStatus.NEEDS_REVIEW
    assert [(i.parsed_name, i.price, i.quantity, i.base_type) for i in bill.items] == [
        ("Idli", Decimal("30.00"), 2, None)
    ]
    db.close()


def test_switch_to_manual_entry_during_ocr_discards_result(db_session_factory):
    """design.md SS13: manual entry is always available on a bill stuck in
    processing. If the user switches while Gemini is still reading the
    receipt, the late OCR result must not overwrite their choice."""
    db = db_session_factory()
    user = User(id=uuid.uuid4(), email="u@example.com")
    db.add(user)
    db.flush()
    group = Group(name="G", creator_user_id=user.id)
    db.add(group)
    db.flush()
    bill = Bill(group_id=group.id, status=BillStatus.PROCESSING, image_storage_path="x.jpg")
    db.add(bill)
    db.commit()
    bill_id = bill.id

    class SwitchingProvider(GeminiReceiptOCRProvider):
        def extract(self, image_bytes):
            other = db_session_factory()
            other.get(Bill, bill_id).status = BillStatus.NEEDS_MANUAL_ENTRY
            other.commit()
            other.close()
            return receipt_extraction_to_ocr_result(
                ReceiptExtraction(
                    is_receipt=True, items=[{"name": "Tea", "quantity": 1, "line_total": 20.0}]
                )
            )

    process_bill(
        db, bill, JPEG_BYTES, SwitchingProvider(client=FakeClient()), GeminiTaxonomyClassifier()
    )
    db.refresh(bill)
    assert bill.status == BillStatus.NEEDS_MANUAL_ENTRY
    assert bill.items == []
    db.close()
