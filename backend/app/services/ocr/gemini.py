"""Gemini API implementations of the OCR pipeline's two swappable steps
(decision 2026-12-19: back to Google's free tier, replacing the paid API
used since 2026-11-20):

  - GeminiReceiptOCRProvider (OCRProvider): receipt photo -> line items,
    merchant, tax, tip.
  - GeminiTaxonomyClassifier (TaxonomyClassifier): item names -> the fixed
    v1 taxonomy (design.md SS3).

Both use structured output (a Pydantic schema passed as response_schema),
so the reply is JSON of the right shape - no free-text parsing. The
deterministic scorer still does all attribution (CLAUDE.md SS6); Gemini
only reads the receipt and tags items.

Free-tier note: Google may use free-tier prompts (including receipt photos)
to improve its products, and the free tier has low rate limits. A rate-limit
error is just another OCR failure: the bill falls back to manual entry.

The google-genai client is built lazily (and can be injected), so this
module imports fine without an API key and tests never hit the network.
"""

from __future__ import annotations

import logging
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from pydantic import BaseModel, Field

from app.core.config import settings
from app.models.taxonomy import BaseType, DietaryFlag, FlavorTag
from app.services.ocr.base import OCRLineItem, OCRProvider, OCRProviderError, OCRResult
from app.services.ocr.taxonomy_classifier import (
    TaxonomyClassification,
    TaxonomyClassificationError,
    TaxonomyClassifier,
)

logger = logging.getLogger("billsplit.ocr")

CENT = Decimal("0.01")

# Image formats we send. The web client converts HEIC to JPEG before upload
# (design.md SS14), so receipts arrive as JPEG; PNG/GIF/WebP are accepted too.
_MAGIC_BYTES: list[tuple[bytes, str]] = [
    (b"\xff\xd8\xff", "image/jpeg"),
    (b"\x89PNG\r\n\x1a\n", "image/png"),
    (b"GIF87a", "image/gif"),
    (b"GIF89a", "image/gif"),
]


def detect_image_media_type(image_bytes: bytes) -> str | None:
    for magic, media_type in _MAGIC_BYTES:
        if image_bytes.startswith(magic):
            return media_type
    if image_bytes[:4] == b"RIFF" and image_bytes[8:12] == b"WEBP":
        return "image/webp"
    return None


def _to_money(value: float) -> Decimal:
    return Decimal(str(value)).quantize(CENT, rounding=ROUND_HALF_UP)


# --- Receipt extraction ------------------------------------------------------


class ReceiptLine(BaseModel):
    name: str = Field(description="The item as printed, cleaned up for display.")
    quantity: int = Field(description="How many were ordered on this line. 1 if not shown.")
    line_total: float = Field(
        description="The total price printed for this line (quantity already included)."
    )


class ReceiptExtraction(BaseModel):
    is_receipt: bool = Field(
        description="False if the image is not a readable restaurant/cafe receipt or bill."
    )
    merchant_name: str | None = None
    items: list[ReceiptLine]
    tax_total: float | None = Field(
        default=None,
        description="Sum of all tax lines (GST, CGST + SGST, VAT, sales tax). Null if none.",
    )
    tip_total: float | None = Field(
        default=None,
        description="Sum of tip / gratuity / service charge lines. Null if none.",
    )


RECEIPT_PROMPT = """Read this restaurant or cafe receipt and extract it.

Rules:
- items: one entry per ordered food/drink line. Do NOT include subtotal, total,
  tax, tip, service charge, discount, rounding, change, or payment lines.
- line_total is the price printed on that line (already multiplied by quantity).
- If a line shows a quantity (e.g. "2 x Coke" or a Qty column), put it in quantity;
  otherwise quantity is 1.
- tax_total: add up every tax line (e.g. CGST + SGST). tip_total: add up tip,
  gratuity and service charge lines.
- Use the numbers exactly as printed. Do not guess values you cannot read.
- If this is not a receipt, or no items are readable, set is_receipt to false
  and items to an empty list."""


def receipt_extraction_to_ocr_result(extraction: ReceiptExtraction) -> OCRResult:
    """Normalizes Gemini's structured receipt read into the pipeline's
    OCRResult. Kept separate from the API call so it's unit-testable
    against recorded responses (tests/fixtures/receipts/).

    BillItem stores a *unit* price and a quantity (subtotal = price x
    quantity, app/services/bills.py), but receipts print line totals. When a
    line total divides evenly into its quantity we keep both; when it
    doesn't (e.g. 3 for 10.00), we store the line as quantity 1 at the full
    line total, so the bill's subtotal always matches the receipt to the
    cent.
    """
    if not extraction.is_receipt:
        return OCRResult()

    line_items: list[OCRLineItem] = []
    for line in extraction.items:
        name = line.name.strip()
        line_total = _to_money(line.line_total)
        if not name or line_total <= 0:
            # Free items / discounts / unreadable prices: nothing to split.
            continue
        quantity = max(1, line.quantity)
        unit_price = (line_total / quantity).quantize(CENT, rounding=ROUND_HALF_UP)
        if unit_price * quantity != line_total:
            name = f"{name} (x{quantity})"
            quantity, unit_price = 1, line_total
        raw_text = f"{line.quantity} x {line.name} {line_total}"
        line_items.append(
            OCRLineItem(raw_text=raw_text, parsed_name=name, price=unit_price, quantity=quantity)
        )

    return OCRResult(
        line_items=line_items,
        merchant_name=(extraction.merchant_name or "").strip() or None,
        tax_total=_to_money(extraction.tax_total) if extraction.tax_total else None,
        tip_total=_to_money(extraction.tip_total) if extraction.tip_total else None,
    )


def _make_client(api_key: str | None) -> Any:
    if not api_key:
        return None
    from google import genai

    return genai.Client(api_key=api_key)


def _json_config(schema: type[BaseModel]) -> Any:
    from google.genai import types

    return types.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=schema,
        temperature=0,
    )


def _parsed(response: Any, schema: type[BaseModel]) -> Any:
    """response.parsed when the SDK filled it; otherwise validate the JSON
    text ourselves (the SDK leaves parsed empty for some schemas)."""
    parsed = getattr(response, "parsed", None)
    if isinstance(parsed, schema):
        return parsed
    text = getattr(response, "text", None)
    if not text:
        return None
    return schema.model_validate_json(text)


def _usage(response: Any) -> tuple[Any, Any]:
    usage = getattr(response, "usage_metadata", None)
    return (
        getattr(usage, "prompt_token_count", None),
        getattr(usage, "candidates_token_count", None),
    )


class GeminiReceiptOCRProvider(OCRProvider):
    def __init__(self, client: Any = None, model: str | None = None):
        self._client = client if client is not None else _make_client(settings.GEMINI_API_KEY)
        self._model = model or settings.GEMINI_MODEL

    def extract(self, image_bytes: bytes) -> OCRResult:
        if self._client is None:
            raise OCRProviderError("GEMINI_API_KEY is not configured.")

        media_type = detect_image_media_type(image_bytes)
        if media_type is None:
            raise OCRProviderError("Unsupported image format (expected JPEG, PNG, GIF or WebP).")

        from google.genai import types

        try:
            response = self._client.models.generate_content(
                model=self._model,
                contents=[
                    types.Part.from_bytes(data=image_bytes, mime_type=media_type),
                    RECEIPT_PROMPT,
                ],
                config=_json_config(ReceiptExtraction),
            )
            extraction = _parsed(response, ReceiptExtraction)
        except Exception as exc:  # network, auth, rate limit, safety block, bad JSON
            raise OCRProviderError(f"Gemini receipt read failed: {exc}") from exc

        if extraction is None:
            raise OCRProviderError("Gemini returned no structured receipt output.")

        result = receipt_extraction_to_ocr_result(extraction)
        input_tokens, output_tokens = _usage(response)
        logger.info(
            "ocr.receipt_read model=%s is_receipt=%s raw_lines=%d kept_items=%d "
            "tax=%s tip=%s input_tokens=%s output_tokens=%s",
            self._model,
            extraction.is_receipt,
            len(extraction.items),
            len(result.line_items),
            result.tax_total,
            result.tip_total,
            input_tokens,
            output_tokens,
        )
        return result


# --- Taxonomy classification -------------------------------------------------


class ItemTags(BaseModel):
    index: int = Field(description="The item's number from the list, starting at 0.")
    base_type: BaseType
    flavor_tags: list[FlavorTag]
    dietary_flags: list[DietaryFlag]


class ItemTagsBatch(BaseModel):
    items: list[ItemTags]


def build_taxonomy_prompt(item_names: list[str]) -> str:
    """Dietary flags are a *hard* filter in the scorer (design.md SS6): a
    person with a restriction is only ever matched to items carrying that
    flag. So a flag left off an item silently excludes everyone with that
    restriction - e.g. someone who doesn't drink would never be given a
    dosa unless it's tagged no-alcohol. The prompt therefore asks for every
    flag the item obviously satisfies, not just the notable ones."""
    numbered = "\n".join(f"{i}. {name}" for i, name in enumerate(item_names))
    return (
        "Tag each item from a restaurant receipt with a fixed taxonomy.\n\n"
        "- base_type: exactly one, the kind of dish or drink.\n"
        "- flavor_tags: zero or more flavors the dish clearly has.\n"
        "- dietary_flags: who the item is SAFE for. People with a restriction are only "
        "ever matched to items carrying that flag, so include every flag the item "
        "satisfies, including the obvious ones:\n"
        "  - no-alcohol: contains no alcohol (almost all food, and every soft drink, "
        "juice, tea or coffee).\n"
        "  - no-pork / no-beef: contains no pork / no beef (vegetarian dishes, chicken, "
        "fish and most drinks qualify).\n"
        "  - vegetarian: no meat, poultry or fish. vegan: also no dairy, egg or honey.\n"
        "  - gluten-free, dairy-free, nut-free: only when the name makes it reasonably "
        "clear (plain rice is gluten-free; paneer is not dairy-free).\n"
        "  Leave a flag out only when the item may well contain that thing.\n\n"
        "Return one entry per item, using the item's number as index.\n\n"
        f"Items:\n{numbered}"
    )


def tag_batch_to_classifications(
    batch: ItemTagsBatch, item_count: int
) -> list[TaxonomyClassification | None]:
    results: list[TaxonomyClassification | None] = [None] * item_count
    for tags in batch.items:
        if 0 <= tags.index < item_count and results[tags.index] is None:
            results[tags.index] = TaxonomyClassification(
                base_type=tags.base_type,
                flavor_tags=list(dict.fromkeys(tags.flavor_tags)),
                dietary_flags=list(dict.fromkeys(tags.dietary_flags)),
            )
    return results


class GeminiTaxonomyClassifier(TaxonomyClassifier):
    def __init__(self, client: Any = None, model: str | None = None):
        self._client = client if client is not None else _make_client(settings.GEMINI_API_KEY)
        self._model = model or settings.GEMINI_MODEL

    def classify(self, item_name: str) -> TaxonomyClassification:
        result = self.classify_many([item_name])[0]
        if result is None:
            raise TaxonomyClassificationError(f"No classification returned for {item_name!r}.")
        return result

    def classify_many(self, item_names: list[str]) -> list[TaxonomyClassification | None]:
        if not item_names:
            return []
        if self._client is None:
            raise TaxonomyClassificationError("GEMINI_API_KEY is not configured.")
        try:
            response = self._client.models.generate_content(
                model=self._model,
                contents=build_taxonomy_prompt(item_names),
                config=_json_config(ItemTagsBatch),
            )
            batch = _parsed(response, ItemTagsBatch)
        except Exception as exc:
            raise TaxonomyClassificationError(f"Gemini taxonomy call failed: {exc}") from exc

        if batch is None:
            raise TaxonomyClassificationError("Gemini returned no structured taxonomy output.")
        results = tag_batch_to_classifications(batch, len(item_names))
        logger.info(
            "ocr.taxonomy model=%s items=%d tagged=%d",
            self._model,
            len(item_names),
            sum(r is not None for r in results),
        )
        return results
