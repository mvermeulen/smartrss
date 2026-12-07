"""Internal HTTP client for the opt-in CPU HHEM-2.1-open faithfulness container (1l §5.2, S2)."""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import httpx

logger = logging.getLogger(__name__)

MAX_HHEM_RESPONSE_BYTES = 1 * 1024 * 1024  # 1 MiB streaming cap (S2/S5)
MAX_HHEM_CLIENT_BATCH_SIZE = 32  # Client batch cap <= 32 (server rejects > 64, 1l §5.2, 1l-T03)
MAX_HHEM_PREMISE_CHARS = 8_192
MAX_HHEM_HYPOTHESIS_CHARS = 2_048


class HhemClientError(RuntimeError):
    """Base error for HHEM faithfulness scoring client."""


class HhemUnconfiguredError(HhemClientError):
    """HHEM_BASE_URL is empty or invalid."""


class HhemUnavailableError(HhemClientError):
    """HHEM service is unreachable, timed out, or returned HTTP 5xx."""


class HhemResponseError(HhemClientError):
    """HHEM returned malformed, oversized, or schema-invalid response."""


@dataclass(frozen=True, slots=True)
class HhemHealthInfo:
    model_id: str
    model_revision: str
    foundation_id: str
    foundation_revision: str
    device: str


class HhemClient:
    """Bounded operator-configured HTTP client for eval-hhem (S2: no redirects, trust_env=False)."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout_seconds: float = 120.0,
        batch_size: int = MAX_HHEM_CLIENT_BATCH_SIZE,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        cleaned = base_url.strip().rstrip("/")
        if not cleaned or not (cleaned.startswith("http://") or cleaned.startswith("https://")):
            raise HhemUnconfiguredError(
                "HHEM_BASE_URL must be configured with an http(s):// URL (e.g. http://eval-hhem:8180)"
            )
        self._base_url = cleaned
        self._timeout_seconds = max(1.0, float(timeout_seconds))
        self._batch_size = max(1, min(int(batch_size), MAX_HHEM_CLIENT_BATCH_SIZE))
        self._client = httpx.AsyncClient(
            base_url=self._base_url,
            timeout=httpx.Timeout(self._timeout_seconds, connect=10.0),
            follow_redirects=False,
            trust_env=False,
            transport=transport,
        )

    @property
    def base_url(self) -> str:
        return self._base_url

    @property
    def batch_size(self) -> int:
        return self._batch_size

    async def aclose(self) -> None:
        await self._client.aclose()

    async def __aenter__(self) -> HhemClient:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        await self.aclose()

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            async with self._client.stream(method, path, json=json_body) as resp:
                chunks: list[bytes] = []
                total = 0
                async for chunk in resp.aiter_bytes():
                    total += len(chunk)
                    if total > MAX_HHEM_RESPONSE_BYTES:
                        raise HhemResponseError(
                            f"HHEM response exceeded {MAX_HHEM_RESPONSE_BYTES} bytes cap"
                        )
                    chunks.append(chunk)
                raw = b"".join(chunks)
                status = resp.status_code
        except HhemClientError:
            raise
        except (TimeoutError, httpx.TimeoutException) as exc:
            raise HhemUnavailableError(f"HHEM request timed out: {exc}") from exc
        except httpx.HTTPError as exc:
            raise HhemUnavailableError(
                f"HHEM transport error ({type(exc).__name__}): {exc}"
            ) from exc

        if 300 <= status < 400:
            raise HhemResponseError(f"HHEM returned unexpected redirect HTTP {status}")
        if status >= 500:
            raise HhemUnavailableError(f"HHEM returned HTTP {status}")
        if status != 200:
            raise HhemResponseError(
                f"HHEM returned HTTP {status}: {raw.decode('utf-8', 'replace')[:200]}"
            )

        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HhemResponseError(f"HHEM returned invalid JSON: {exc}") from exc
        if not isinstance(payload, dict):
            raise HhemResponseError("HHEM response must be a JSON object")
        return payload

    async def check_health(self) -> HhemHealthInfo:
        data = await self._request_json("GET", "/health")
        model_id = str(data.get("model_id") or "").strip()
        model_rev = str(data.get("model_revision") or "").strip()
        if not model_id or not model_rev:
            raise HhemResponseError(
                "HHEM /health response missing required pinned model_id or model_revision"
            )
        return HhemHealthInfo(
            model_id=model_id,
            model_revision=model_rev,
            foundation_id=str(data.get("foundation_id") or "").strip(),
            foundation_revision=str(data.get("foundation_revision") or "").strip(),
            device=str(data.get("device") or "cpu").strip(),
        )

    async def score_pairs(
        self,
        pairs: Sequence[tuple[str, str]],
    ) -> tuple[list[float], str, str]:
        """Score (premise, hypothesis) pairs in <= 32-pair batches; return (scores, model, rev)."""
        if not pairs:
            health = await self.check_health()
            return [], health.model_id, health.model_revision

        all_scores: list[float] = []
        model_id = ""
        model_rev = ""
        for idx in range(0, len(pairs), self._batch_size):
            batch = pairs[idx : idx + self._batch_size]
            body = {
                "pairs": [
                    {
                        "premise": p[:MAX_HHEM_PREMISE_CHARS],
                        "hypothesis": h[:MAX_HHEM_HYPOTHESIS_CHARS],
                    }
                    for p, h in batch
                ]
            }
            data = await self._request_json("POST", "/score", json_body=body)
            raw_scores = data.get("scores")
            if not isinstance(raw_scores, list) or len(raw_scores) != len(batch):
                got_desc = (
                    len(raw_scores) if isinstance(raw_scores, list) else type(raw_scores).__name__
                )
                raise HhemResponseError(
                    f"HHEM /score returned {got_desc} scores for {len(batch)} pairs"
                )
            mid = str(data.get("model_id") or "").strip()
            mrev = str(data.get("model_revision") or "").strip()
            if not mid or not mrev:
                raise HhemResponseError(
                    "HHEM /score response missing pinned model_id or model_revision"
                )
            model_id = mid
            model_rev = mrev
            for val in raw_scores:
                if not isinstance(val, (int, float)) or isinstance(val, bool):
                    raise HhemResponseError(f"HHEM score is not numeric: {val!r}")
                fval = float(val)
                if fval < 0.0 or fval > 1.0:
                    raise HhemResponseError(f"HHEM score out of [0, 1] range: {fval}")
                all_scores.append(fval)

        return all_scores, model_id, model_rev
