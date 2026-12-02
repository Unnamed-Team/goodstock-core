import asyncio
import os
import time
from typing import Final

import httpx
import orjson
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from src.gen.contracts import (
    CatalogContract,
    ProductSpec,
    RescueOffer,
    RescueSource,
    SkuInventoryState,
)

__all__ = ["CheckoutRescueAgent"]

_GEMINI_ENDPOINT: Final[str] = (
    "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
)
_GROQ_ENDPOINT: Final[str] = "https://api.groq.com/openai/v1/chat/completions"
_GROQ_MODEL: Final[str] = "llama-3.1-8b-instant"
_MIN_DISCOUNT_PCT: Final[int] = 5
_MAX_DISCOUNT_PCT: Final[int] = 15


class _LlmRescueDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")

    substitute_sku_id: str = Field(min_length=1)
    discount_pct: int
    reason: str = Field(min_length=3, max_length=320)


class _GeminiPart(BaseModel):
    text: str | None = None
    thought: bool | None = None


class _GeminiContent(BaseModel):
    parts: list[_GeminiPart] | None = None


class _GeminiCandidate(BaseModel):
    content: _GeminiContent | None = None


class _GeminiResponseEnvelope(BaseModel):
    candidates: list[_GeminiCandidate] | None = None


class _GroqMessage(BaseModel):
    content: str | None = None


class _GroqChoice(BaseModel):
    message: _GroqMessage | None = None


class _GroqResponseEnvelope(BaseModel):
    choices: list[_GroqChoice] | None = None


def _resolve_api_key(explicit_key: str | None, env_var: str) -> str | None:
    raw_value = explicit_key if explicit_key is not None else os.environ.get(env_var)
    if raw_value is None:
        return None
    cleaned = raw_value.strip()
    return cleaned if cleaned else None


def _discounted_price_rounded_10(price_clp: int, discount_pct: int) -> int:
    return ((price_clp * (100 - discount_pct) + 500) // 1000) * 10


def _compute_min_allowed_price(product: ProductSpec) -> int:
    cost_clp = product.price_clp - product.unit_margin_clp
    min_preserved_margin_clp = max(100, int(product.unit_margin_clp * 0.4))
    return cost_clp + min_preserved_margin_clp


def _compute_max_safe_pct(product: ProductSpec) -> int:
    min_allowed_price = _compute_min_allowed_price(product)
    for pct in range(_MAX_DISCOUNT_PCT, _MIN_DISCOUNT_PCT - 1, -1):
        if _discounted_price_rounded_10(product.price_clp, pct) >= min_allowed_price:
            return pct
    return _MIN_DISCOUNT_PCT


def _apply_safe_discount(product: ProductSpec, desired_pct: int) -> tuple[int, int]:
    max_safe_pct = _compute_max_safe_pct(product)
    clamped_pct = min(max(desired_pct, _MIN_DISCOUNT_PCT), max_safe_pct)
    discounted_price = _discounted_price_rounded_10(product.price_clp, clamped_pct)
    min_allowed_price = _compute_min_allowed_price(product)
    if discounted_price < min_allowed_price:
        rounded_floor = ((min_allowed_price + 9) // 10) * 10
        discounted_price = rounded_floor
    return clamped_pct, discounted_price


class CheckoutRescueAgent:
    def __init__(
        self,
        catalog: CatalogContract,
        gemini_api_key: str | None = None,
        groq_api_key: str | None = None,
        timeout_seconds: float = 0.35,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._catalog: CatalogContract = catalog
        self._gemini_api_key: str | None = _resolve_api_key(gemini_api_key, "GEMINI_API_KEY")
        self._groq_api_key: str | None = _resolve_api_key(groq_api_key, "GROQ_API_KEY")
        self._timeout_seconds: float = max(0.01, timeout_seconds)
        self._external_client: httpx.AsyncClient | None = http_client
        self._owned_client: httpx.AsyncClient | None = None
        self._owned_client_loop: asyncio.AbstractEventLoop | None = None

        self._products_by_sku: dict[str, ProductSpec] = {
            product.sku_id: product for product in catalog.products
        }
        self._max_safe_pct_by_sku: dict[str, int] = {
            product.sku_id: _compute_max_safe_pct(product) for product in catalog.products
        }

        skus_by_category: dict[str, list[str]] = {}
        for product in catalog.products:
            skus_by_category.setdefault(product.category, []).append(product.sku_id)

        self._candidate_ids_by_sku: dict[str, tuple[str, ...]] = {}
        self._explicit_sub_rank_by_sku: dict[str, dict[str, int]] = {}
        for product in catalog.products:
            ordered_candidates: list[str] = []
            seen_candidates: set[str] = {product.sku_id}
            explicit_ranks: dict[str, int] = {}
            for rank_idx, sub_id in enumerate(product.substitute_sku_ids):
                if sub_id in self._products_by_sku and sub_id not in seen_candidates:
                    ordered_candidates.append(sub_id)
                    seen_candidates.add(sub_id)
                    explicit_ranks[sub_id] = rank_idx
            for same_cat_id in skus_by_category.get(product.category, ()):
                if same_cat_id not in seen_candidates:
                    ordered_candidates.append(same_cat_id)
                    seen_candidates.add(same_cat_id)
            self._candidate_ids_by_sku[product.sku_id] = tuple(ordered_candidates)
            self._explicit_sub_rank_by_sku[product.sku_id] = explicit_ranks

        bidirectional_weights: dict[str, dict[str, float]] = {}
        bidirectional_rationales: dict[tuple[str, str], str] = {}
        for link in catalog.causal_links:
            src_id = link.trigger_sku_id
            dst_id = link.dependent_sku_id
            forward_map = bidirectional_weights.setdefault(src_id, {})
            reverse_map = bidirectional_weights.setdefault(dst_id, {})
            if link.drop_probability >= forward_map.get(dst_id, 0.0):
                forward_map[dst_id] = link.drop_probability
                bidirectional_rationales[(src_id, dst_id)] = link.rationale
            if link.drop_probability >= reverse_map.get(src_id, 0.0):
                reverse_map[src_id] = link.drop_probability
                bidirectional_rationales[(dst_id, src_id)] = link.rationale

        self._bidirectional_weights: dict[str, dict[str, float]] = bidirectional_weights
        self._bidirectional_rationales: dict[tuple[str, str], str] = bidirectional_rationales

    def recommend_deterministic(
        self,
        original_sku_id: str,
        cart_sku_ids: list[str],
        inventory_by_sku: dict[str, SkuInventoryState],
    ) -> RescueOffer | None:
        evaluated = self._evaluate_deterministic(original_sku_id, cart_sku_ids, inventory_by_sku)
        if evaluated is None:
            return None
        return evaluated[2]

    async def recommend(
        self,
        original_sku_id: str,
        cart_sku_ids: list[str],
        inventory_by_sku: dict[str, SkuInventoryState],
    ) -> RescueOffer | None:
        started_at = time.perf_counter()
        evaluated = self._evaluate_deterministic(original_sku_id, cart_sku_ids, inventory_by_sku)
        if evaluated is None:
            return None

        original_product, candidates, baseline_offer = evaluated
        candidate_map = {candidate.sku_id: candidate for candidate in candidates}

        if self._gemini_api_key is not None:
            llm_offer = await self._recommend_via_gemini(
                api_key=self._gemini_api_key,
                original=original_product,
                candidates=candidates,
                candidate_map=candidate_map,
                cart_sku_ids=cart_sku_ids,
                inventory_by_sku=inventory_by_sku,
                baseline_discount_pct=baseline_offer.discount_pct,
                started_at=started_at,
            )
            return llm_offer if llm_offer is not None else baseline_offer

        if self._groq_api_key is not None:
            llm_offer = await self._recommend_via_groq(
                api_key=self._groq_api_key,
                original=original_product,
                candidates=candidates,
                candidate_map=candidate_map,
                cart_sku_ids=cart_sku_ids,
                inventory_by_sku=inventory_by_sku,
                baseline_discount_pct=baseline_offer.discount_pct,
                started_at=started_at,
            )
            return llm_offer if llm_offer is not None else baseline_offer

        return baseline_offer

    def _evaluate_deterministic(
        self,
        original_sku_id: str,
        cart_sku_ids: list[str],
        inventory_by_sku: dict[str, SkuInventoryState],
    ) -> tuple[ProductSpec, list[ProductSpec], RescueOffer] | None:
        started_at = time.perf_counter()
        original = self._products_by_sku.get(original_sku_id)
        if original is None:
            return None

        candidate_ids = self._candidate_ids_by_sku.get(original_sku_id, ())
        in_stock_candidates: list[ProductSpec] = []
        for sub_id in candidate_ids:
            inv_state = inventory_by_sku.get(sub_id)
            if inv_state is not None and inv_state.available_online > 0:
                in_stock_candidates.append(self._products_by_sku[sub_id])

        if not in_stock_candidates:
            return None

        unique_cart_others = tuple(
            dict.fromkeys(sku for sku in cart_sku_ids if sku != original_sku_id)
        )
        explicit_ranks = self._explicit_sub_rank_by_sku.get(original_sku_id, {})

        best_candidate = in_stock_candidates[0]
        best_score = -1.0
        for candidate in in_stock_candidates:
            score = self._score_candidate(
                original=original,
                candidate=candidate,
                explicit_ranks=explicit_ranks,
                other_cart_skus=unique_cart_others,
                available_online=inventory_by_sku[candidate.sku_id].available_online,
            )
            if score > best_score:
                best_score = score
                best_candidate = candidate

        desired_pct = self._compute_optimal_desired_pct(
            original=original,
            substitute=best_candidate,
            available_online=inventory_by_sku[best_candidate.sku_id].available_online,
        )
        discount_pct, discounted_price_clp = _apply_safe_discount(best_candidate, desired_pct)
        reason = self._build_chilean_spanish_reason(
            original=original,
            substitute=best_candidate,
            other_cart_skus=unique_cart_others,
            discount_pct=discount_pct,
        )
        latency_ms = round((time.perf_counter() - started_at) * 1000.0, 4)
        offer = RescueOffer(
            original_sku_id=original.sku_id,
            substitute_sku_id=best_candidate.sku_id,
            substitute_name=best_candidate.name,
            original_price_clp=best_candidate.price_clp,
            discounted_price_clp=discounted_price_clp,
            discount_pct=discount_pct,
            reason=reason,
            source="deterministic_ram",
            latency_ms=latency_ms,
        )
        return original, in_stock_candidates, offer

    def _score_candidate(
        self,
        original: ProductSpec,
        candidate: ProductSpec,
        explicit_ranks: dict[str, int],
        other_cart_skus: tuple[str, ...],
        available_online: int,
    ) -> float:
        rank = explicit_ranks.get(candidate.sku_id)
        explicit_bonus = (3.0 - min(rank, 5) * 0.25) if rank is not None else 0.0
        same_category_bonus = 0.3 if candidate.category == original.category else 0.0

        candidate_links = self._bidirectional_weights.get(candidate.sku_id, {})
        coherence_raw = sum(
            candidate_links.get(cart_sku, 0.0)
            for cart_sku in other_cart_skus
            if cart_sku != candidate.sku_id
        )
        coherence_score = min(3.0, coherence_raw * 1.5)

        stock_headroom = min(1.0, available_online / max(1, candidate.shelf_capacity))
        margin_ratio = candidate.unit_margin_clp / max(1, candidate.price_clp)

        return (
            explicit_bonus
            + same_category_bonus
            + coherence_score
            + (0.6 * stock_headroom)
            + (0.8 * margin_ratio)
        )

    def _compute_optimal_desired_pct(
        self,
        original: ProductSpec,
        substitute: ProductSpec,
        available_online: int,
    ) -> int:
        if substitute.price_clp > original.price_clp:
            gap_pct = round(
                ((substitute.price_clp - original.price_clp) * 100.0)
                / max(1, substitute.price_clp)
            )
            desired = max(8, min(_MAX_DISCOUNT_PCT, 6 + gap_pct))
        elif substitute.price_clp == original.price_clp:
            desired = 8
        else:
            desired = 6

        stock_ratio = available_online / max(1, substitute.shelf_capacity)
        if stock_ratio >= 0.6:
            desired += 2
        elif stock_ratio >= 0.35:
            desired += 1

        max_safe = self._max_safe_pct_by_sku.get(
            substitute.sku_id,
            _compute_max_safe_pct(substitute),
        )
        return min(max(desired, _MIN_DISCOUNT_PCT), max_safe)

    def _build_chilean_spanish_reason(
        self,
        original: ProductSpec,
        substitute: ProductSpec,
        other_cart_skus: tuple[str, ...],
        discount_pct: int,
    ) -> str:
        companions: list[ProductSpec] = []
        for sku_id in other_cart_skus:
            if sku_id == substitute.sku_id:
                continue
            comp = self._products_by_sku.get(sku_id)
            if comp is not None:
                companions.append(comp)

        companion_label = ""
        if len(companions) == 1:
            companion_label = companions[0].name
        elif len(companions) == 2:
            companion_label = f"{companions[0].name} y {companions[1].name}"
        elif len(companions) >= 3:
            companion_label = (
                f"{companions[0].name}, {companions[1].name} y el resto de tu carro"
            )

        context_fragments: list[str] = [sku.lower() for sku in other_cart_skus]
        context_fragments.extend(comp.name.lower() for comp in companions)
        for sku_id in other_cart_skus:
            orig_rationale = self._bidirectional_rationales.get((original.sku_id, sku_id))
            if orig_rationale is not None:
                context_fragments.append(orig_rationale.lower())
            sub_rationale = self._bidirectional_rationales.get((substitute.sku_id, sku_id))
            if sub_rationale is not None:
                context_fragments.append(sub_rationale.lower())
        context_blob = " ".join(context_fragments)

        if any(tok in context_blob for tok in ("vienesa", "palta", "completo", "once")):
            if companion_label:
                return (
                    f"Sustituto en stock con {discount_pct}% dcto. para acompañar tu "
                    f"{companion_label} y dejar listos tus completos y la once sin demoras."
                )
            return (
                f"Sustituto directo con {discount_pct}% dcto. disponible en sala para "
                "salvar tus completos y la once sin demoras."
            )

        if any(
            tok in context_blob
            for tok in ("fideos", "spaghetti", "pomarola", "salsa", "queso rallado", "pastas")
        ):
            if companion_label:
                return (
                    f"Alternativa en stock con {discount_pct}% dcto. ideal junto a tu "
                    f"{companion_label} para completar tu almuerzo de pastas sin demoras."
                )
            return (
                f"Alternativa directa en stock con {discount_pct}% dcto. para resolver "
                "tu almuerzo de hoy sin demoras."
            )

        if any(tok in context_blob for tok in ("pisco", "piscola", "coca-cola")):
            if companion_label:
                return (
                    f"Opción disponible en sala con {discount_pct}% dcto. para combinar con tu "
                    f"{companion_label} y recibir tu pedido listo sin demoras."
                )
            return (
                f"Opción disponible de inmediato con {discount_pct}% dcto. para despachar "
                "tus bebidas hoy sin demoras."
            )

        if any(tok in context_blob for tok in ("leche", "desayuno", "molde")):
            if companion_label:
                return (
                    f"Reemplazo disponible con {discount_pct}% dcto. para complementar tu "
                    f"{companion_label} y tener tu desayuno y once a tiempo sin demoras."
                )
            return (
                f"Reemplazo directo en stock con {discount_pct}% dcto. para recibir tu "
                "pedido de desayuno sin demoras."
            )

        if companion_label:
            return (
                f"Alternativa disponible en sala con {discount_pct}% dcto. para acompañar tu "
                f"{companion_label} y despachar tu carro completo sin demoras."
            )

        return (
            f"Alternativa directa de {substitute.category.lower()} con {discount_pct}% dcto. "
            "y stock confirmado en sala para despachar tu pedido sin demoras."
        )

    def _get_http_client(self) -> httpx.AsyncClient:
        if self._external_client is not None:
            return self._external_client
        running_loop = asyncio.get_running_loop()
        if (
            self._owned_client is None
            or self._owned_client.is_closed
            or self._owned_client_loop is not running_loop
        ):
            self._owned_client = httpx.AsyncClient(timeout=httpx.Timeout(self._timeout_seconds))
            self._owned_client_loop = running_loop
        return self._owned_client

    def _build_llm_prompts(
        self,
        original: ProductSpec,
        candidates: list[ProductSpec],
        cart_sku_ids: list[str],
        inventory_by_sku: dict[str, SkuInventoryState],
        baseline_discount_pct: int,
    ) -> tuple[str, str]:
        cart_descriptions: list[str] = []
        for sku_id in dict.fromkeys(cart_sku_ids):
            if sku_id == original.sku_id:
                continue
            item_spec = self._products_by_sku.get(sku_id)
            cart_descriptions.append(
                f"{sku_id} ({item_spec.name})" if item_spec is not None else sku_id
            )

        candidate_lines: list[str] = []
        for cand in candidates:
            avail = inventory_by_sku[cand.sku_id].available_online
            max_safe = self._max_safe_pct_by_sku.get(cand.sku_id, _compute_max_safe_pct(cand))
            candidate_lines.append(
                f"{cand.sku_id}: {cand.name} | precio={cand.price_clp} CLP | "
                f"stock={avail} | dcto_rango=5..{max_safe}%"
            )

        system_instruction = (
            "Eres el motor de rescate de checkout de un supermercado online chileno. "
            "Responde exclusivamente un objeto JSON valido con las claves exactas "
            "substitute_sku_id, discount_pct y reason en espanol chileno natural y breve."
        )
        cart_text = ", ".join(cart_descriptions) if cart_descriptions else "sin otros productos"
        user_prompt = (
            f"Agotado: {original.sku_id} ({original.name}, {original.price_clp} CLP).\n"
            f"Carro actual: {cart_text}.\n"
            f"Candidatos en stock:\n"
            + "\n".join(candidate_lines)
            + f"\nDescuento base sugerido: {baseline_discount_pct}%.\n"
            "Devuelve JSON con substitute_sku_id (solo uno de los candidatos en stock), "
            "discount_pct (entero entre 5 y el maximo permitido) y reason (1 frase corta en "
            "espanol chileno mencionando el contexto del carro, ej. completos/once/almuerzo, "
            "sin demoras)."
        )
        return system_instruction, user_prompt

    def _validate_and_build_llm_offer(
        self,
        raw_json_text: str,
        original_sku_id: str,
        candidate_map: dict[str, ProductSpec],
        source: RescueSource,
        started_at: float,
    ) -> RescueOffer | None:
        decision = _LlmRescueDecision.model_validate_json(raw_json_text)
        chosen_substitute = candidate_map.get(decision.substitute_sku_id)
        if chosen_substitute is None:
            return None
        cleaned_reason = " ".join(decision.reason.split())
        if len(cleaned_reason) < 3:
            return None
        discount_pct, discounted_price_clp = _apply_safe_discount(
            chosen_substitute,
            decision.discount_pct,
        )
        latency_ms = round((time.perf_counter() - started_at) * 1000.0, 3)
        return RescueOffer(
            original_sku_id=original_sku_id,
            substitute_sku_id=chosen_substitute.sku_id,
            substitute_name=chosen_substitute.name,
            original_price_clp=chosen_substitute.price_clp,
            discounted_price_clp=discounted_price_clp,
            discount_pct=discount_pct,
            reason=cleaned_reason,
            source=source,
            latency_ms=latency_ms,
        )

    async def _recommend_via_gemini(
        self,
        api_key: str,
        original: ProductSpec,
        candidates: list[ProductSpec],
        candidate_map: dict[str, ProductSpec],
        cart_sku_ids: list[str],
        inventory_by_sku: dict[str, SkuInventoryState],
        baseline_discount_pct: int,
        started_at: float,
    ) -> RescueOffer | None:
        system_instruction, user_prompt = self._build_llm_prompts(
            original=original,
            candidates=candidates,
            cart_sku_ids=cart_sku_ids,
            inventory_by_sku=inventory_by_sku,
            baseline_discount_pct=baseline_discount_pct,
        )
        payload: dict[str, object] = {
            "systemInstruction": {
                "parts": [{"text": system_instruction}],
            },
            "contents": [
                {
                    "role": "user",
                    "parts": [{"text": user_prompt}],
                }
            ],
            "generationConfig": {
                "temperature": 0.1,
                "maxOutputTokens": 160,
                "responseMimeType": "application/json",
                "responseSchema": {
                    "type": "OBJECT",
                    "properties": {
                        "substitute_sku_id": {"type": "STRING"},
                        "discount_pct": {"type": "INTEGER"},
                        "reason": {"type": "STRING"},
                    },
                    "required": ["substitute_sku_id", "discount_pct", "reason"],
                },
                "thinkingConfig": {"thinkingBudget": 0},
            },
        }
        try:
            client = self._get_http_client()
            response = await client.post(
                _GEMINI_ENDPOINT,
                headers={
                    "x-goog-api-key": api_key,
                    "Content-Type": "application/json",
                },
                content=orjson.dumps(payload),
                timeout=self._timeout_seconds,
            )
            response.raise_for_status()
            envelope = _GeminiResponseEnvelope.model_validate_json(response.content)
            if not envelope.candidates:
                return None
            first_content = envelope.candidates[0].content
            if first_content is None or not first_content.parts:
                return None
            raw_text: str | None = None
            for part in first_content.parts:
                if not part.thought and part.text:
                    raw_text = part.text
            if raw_text is None:
                return None
            return self._validate_and_build_llm_offer(
                raw_json_text=raw_text,
                original_sku_id=original.sku_id,
                candidate_map=candidate_map,
                source="gemini_flash",
                started_at=started_at,
            )
        except (
            httpx.TimeoutException,
            httpx.HTTPError,
            ValidationError,
            ValueError,
            KeyError,
            IndexError,
            TypeError,
        ):
            return None

    async def _recommend_via_groq(
        self,
        api_key: str,
        original: ProductSpec,
        candidates: list[ProductSpec],
        candidate_map: dict[str, ProductSpec],
        cart_sku_ids: list[str],
        inventory_by_sku: dict[str, SkuInventoryState],
        baseline_discount_pct: int,
        started_at: float,
    ) -> RescueOffer | None:
        system_instruction, user_prompt = self._build_llm_prompts(
            original=original,
            candidates=candidates,
            cart_sku_ids=cart_sku_ids,
            inventory_by_sku=inventory_by_sku,
            baseline_discount_pct=baseline_discount_pct,
        )
        payload: dict[str, object] = {
            "model": _GROQ_MODEL,
            "temperature": 0.1,
            "max_tokens": 160,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_instruction},
                {"role": "user", "content": user_prompt},
            ],
        }
        try:
            client = self._get_http_client()
            response = await client.post(
                _GROQ_ENDPOINT,
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                content=orjson.dumps(payload),
                timeout=self._timeout_seconds,
            )
            response.raise_for_status()
            envelope = _GroqResponseEnvelope.model_validate_json(response.content)
            if not envelope.choices:
                return None
            first_message = envelope.choices[0].message
            if first_message is None or not first_message.content:
                return None
            return self._validate_and_build_llm_offer(
                raw_json_text=first_message.content,
                original_sku_id=original.sku_id,
                candidate_map=candidate_map,
                source="groq_fast",
                started_at=started_at,
            )
        except (
            httpx.TimeoutException,
            httpx.HTTPError,
            ValidationError,
            ValueError,
            KeyError,
            IndexError,
            TypeError,
        ):
            return None
