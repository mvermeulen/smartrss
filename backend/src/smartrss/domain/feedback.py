"""Pure domain logic for explicit feedback, two-stage vote convergence, budgets & calibration
(1g)."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from smartrss.domain.clustering import is_dedupable_canonical_url
from smartrss.domain.sync_merge import normalize_utc
from smartrss.llm.prompts import (
    FEED_INSTRUCTIONS_BUDGET_TOKENS,
    estimate_tokens,
    format_feed_instructions_section,
)

VOTE_FEEDBACK_TYPES: tuple[str, ...] = ("thumbs_up", "thumbs_down", "clear_vote")
VOTE_TYPE_RANK: dict[str, int] = {
    "clear_vote": 1,
    "thumbs_down": 2,
    "thumbs_up": 3,
}
NIL_DEVICE_UUID = uuid.UUID("00000000-0000-0000-0000-000000000000")

MAX_REASON_TEXT_CHARS = 500
MAX_CURATION_INSTRUCTIONS_CHARS = 4000
MAX_ACTIVE_FEED_INSTRUCTIONS = 20
DEFAULT_CALIBRATION_MAX_EXAMPLES = 6
MAX_CALIBRATION_PER_OTHER_FEED = 2
CALIBRATION_SAME_FEED_POOL_LIMIT = 50
CALIBRATION_GLOBAL_POOL_LIMIT = 150


class FeedInstructionsBudgetExceededError(ValueError):
    """Raised when standing instructions + active feed notes exceed 450 estimated tokens (GD-01)."""

    def __init__(self, *, estimated_tokens: int, budget_tokens: int) -> None:
        self.estimated_tokens = estimated_tokens
        self.budget_tokens = budget_tokens
        super().__init__(
            f"Combined feed instructions and active notes ({estimated_tokens} estimated tokens) "
            f"exceed the {budget_tokens}-token budget. Archive or shorten instructions first."
        )


@dataclass(frozen=True, slots=True)
class ItemVoteRecord:
    """Pure representation of a feedback_events vote row for two-stage resolution (GD-02)."""

    id: uuid.UUID
    device_id: uuid.UUID | None
    client_seq: int | None
    client_mutation_id: uuid.UUID | None
    feedback_type: Literal["thumbs_up", "thumbs_down", "clear_vote"]
    reason_text: str | None
    effective_ts: datetime
    created_at: datetime


@dataclass(frozen=True, slots=True)
class CalibrationCandidate:
    """Labeled historical item eligible for few-shot calibration injection (1g §5.2)."""

    item_id: uuid.UUID
    feed_id: uuid.UUID
    feed_title: str
    item_title: str
    feedback_type: Literal["thumbs_up", "thumbs_down"]
    reason_text: str | None
    snapshot_tier: int | None
    effective_ts: datetime
    canonical_url: str | None = None
    cluster_id: uuid.UUID | None = None


def sanitize_reason_text(
    reason_text: str | None,
    *,
    required: bool = False,
    max_chars: int = MAX_REASON_TEXT_CHARS,
) -> str | None:
    """Validate and normalize feedback/instruction text (NUL-free, stripped, <= max_chars)."""
    if reason_text is None:
        if required:
            raise ValueError("reason_text is required and cannot be empty")
        return None
    if "\x00" in reason_text:
        raise ValueError("reason_text must not contain NUL bytes")
    cleaned = reason_text.strip()
    if not cleaned:
        if required:
            raise ValueError("reason_text is required and cannot be empty")
        return None
    if len(cleaned) > max_chars:
        raise ValueError(f"reason_text exceeds maximum length of {max_chars} characters")
    return cleaned


def validate_feed_instructions_budget(
    curation_instructions: str,
    active_notes: Sequence[str] = (),
    *,
    budget_tokens: int = FEED_INSTRUCTIONS_BUDGET_TOKENS,
) -> int:
    """Enforce the shared 450-token write-time budget for standing + active feed notes (GD-01)."""
    if "\x00" in curation_instructions:
        raise ValueError("curation_instructions must not contain NUL bytes")
    if len(curation_instructions) > MAX_CURATION_INSTRUCTIONS_CHARS:
        raise ValueError(
            f"curation_instructions exceeds maximum length of "
            f"{MAX_CURATION_INSTRUCTIONS_CHARS} characters"
        )
    merged = format_feed_instructions_section(curation_instructions, active_notes)
    est = estimate_tokens(merged)
    if est > budget_tokens:
        raise FeedInstructionsBudgetExceededError(
            estimated_tokens=est,
            budget_tokens=budget_tokens,
        )
    return est


def _stage1_device_key(rec: ItemVoteRecord) -> tuple[datetime, int, int, datetime, str]:
    """Per-device latest ordering: effective_ts DESC, client_seq DESC NULLS LAST, created_at
    DESC, id
    DESC."""
    has_seq = 1 if rec.client_seq is not None else 0
    seq_val = rec.client_seq if rec.client_seq is not None else -1
    return (
        normalize_utc(rec.effective_ts),
        has_seq,
        seq_val,
        normalize_utc(rec.created_at),
        str(rec.id),
    )


def _stage2_cross_device_key(rec: ItemVoteRecord) -> tuple[datetime, int, str, int, str, str]:
    """Cross-device deterministic ordering: effective_ts DESC, vote_rank DESC, reason DESC,
    mutation_id
    DESC, id DESC."""
    has_mid = 1 if rec.client_mutation_id is not None else 0
    mid_str = str(rec.client_mutation_id) if rec.client_mutation_id is not None else ""
    return (
        normalize_utc(rec.effective_ts),
        VOTE_TYPE_RANK[rec.feedback_type],
        rec.reason_text or "",
        has_mid,
        mid_str,
        str(rec.id),
    )


def resolve_winning_vote(votes: Sequence[ItemVoteRecord]) -> ItemVoteRecord | None:
    """Two-stage deterministic vote resolution (GD-02).

    Stage 1 picks each device's latest action (honoring client_seq even under +5m clamping).
    Stage 2 selects the cross-device winner strictly independent of push arrival order.
    Returns the winning ItemVoteRecord (possibly feedback_type='clear_vote'), or None if empty.
    """
    if not votes:
        return None

    per_device: dict[uuid.UUID, ItemVoteRecord] = {}
    for rec in votes:
        dev_key = rec.device_id if rec.device_id is not None else NIL_DEVICE_UUID
        prev = per_device.get(dev_key)
        if prev is None or _stage1_device_key(rec) > _stage1_device_key(prev):
            per_device[dev_key] = rec

    return max(per_device.values(), key=_stage2_cross_device_key)


def is_same_story_or_self(
    candidate: CalibrationCandidate,
    *,
    target_item_id: uuid.UUID,
    target_canonical_url: str | None = None,
    target_cluster_id: uuid.UUID | None = None,
) -> bool:
    """Return True if candidate is the target item or shares its dedupable URL / cluster (GD-05)."""
    if candidate.item_id == target_item_id:
        return True
    if (
        target_canonical_url
        and candidate.canonical_url
        and is_dedupable_canonical_url(target_canonical_url)
        and candidate.canonical_url == target_canonical_url
    ):
        return True
    return target_cluster_id is not None and candidate.cluster_id == target_cluster_id


def _candidate_score(c: CalibrationCandidate) -> tuple[int, int, datetime, str]:
    has_reason = 1 if (c.reason_text and c.reason_text.strip()) else 0
    is_corrective = (
        1
        if (
            (
                c.feedback_type == "thumbs_down"
                and c.snapshot_tier is not None
                and c.snapshot_tier >= 3
            )
            or (
                c.feedback_type == "thumbs_up"
                and c.snapshot_tier is not None
                and c.snapshot_tier <= 2
            )
        )
        else 0
    )
    return (has_reason, is_corrective, normalize_utc(c.effective_ts), str(c.item_id))


def select_calibration_examples(
    candidates: Sequence[CalibrationCandidate],
    *,
    target_feed_id: uuid.UUID,
    target_item_id: uuid.UUID | None = None,
    target_canonical_url: str | None = None,
    target_cluster_id: uuid.UUID | None = None,
    exclude_same_story: bool = False,
    as_of: datetime | None = None,
    max_examples: int = DEFAULT_CALIBRATION_MAX_EXAMPLES,
) -> list[CalibrationCandidate]:
    """Deterministically select bounded, diverse, same-feed-prioritized calibration examples (1g
    §5.2)."""
    if max_examples <= 0 or not candidates:
        return []

    as_of_utc = normalize_utc(as_of) if as_of is not None else None

    # Deduplicate by item_id (keeping highest effective_ts / vote rank) and enforce exclusions
    deduped: dict[uuid.UUID, CalibrationCandidate] = {}
    for c in candidates:
        if target_item_id is not None:
            if exclude_same_story:
                if is_same_story_or_self(
                    c,
                    target_item_id=target_item_id,
                    target_canonical_url=target_canonical_url,
                    target_cluster_id=target_cluster_id,
                ):
                    continue
            elif c.item_id == target_item_id:
                continue
        if as_of_utc is not None and normalize_utc(c.effective_ts) >= as_of_utc:
            continue
        prev = deduped.get(c.item_id)
        if prev is None or (
            normalize_utc(c.effective_ts),
            VOTE_TYPE_RANK[c.feedback_type],
            c.reason_text or "",
        ) > (
            normalize_utc(prev.effective_ts),
            VOTE_TYPE_RANK[prev.feedback_type],
            prev.reason_text or "",
        ):
            deduped[c.item_id] = c

    if not deduped:
        return []

    same_pos: list[CalibrationCandidate] = []
    same_neg: list[CalibrationCandidate] = []
    other_pos: list[CalibrationCandidate] = []
    other_neg: list[CalibrationCandidate] = []

    for c in deduped.values():
        if c.feed_id == target_feed_id:
            if c.feedback_type == "thumbs_up":
                same_pos.append(c)
            else:
                same_neg.append(c)
        else:
            if c.feedback_type == "thumbs_up":
                other_pos.append(c)
            else:
                other_neg.append(c)

    for bucket in (same_pos, same_neg, other_pos, other_neg):
        bucket.sort(key=_candidate_score, reverse=True)

    pos_quota = (max_examples + 1) // 2
    neg_quota = max_examples // 2

    selected: list[CalibrationCandidate] = []
    selected_ids: set[uuid.UUID] = set()
    other_feed_counts: dict[uuid.UUID, int] = {}

    def _take(item: CalibrationCandidate) -> None:
        selected.append(item)
        selected_ids.add(item.item_id)
        if item.feed_id != target_feed_id:
            other_feed_counts[item.feed_id] = other_feed_counts.get(item.feed_id, 0) + 1

    # Pass 1: Same-feed priority (up to min(2, quota) per polarity)
    pos_taken = 0
    for c in same_pos:
        if pos_taken >= min(2, pos_quota):
            break
        _take(c)
        pos_taken += 1

    neg_taken = 0
    for c in same_neg:
        if neg_taken >= min(2, neg_quota):
            break
        _take(c)
        neg_taken += 1

    # Pass 2: Global diverse fill for remaining polarity quotas (cap MAX_CALIBRATION_PER_OTHER_FEED)
    for c in other_pos:
        if pos_taken >= pos_quota:
            break
        if other_feed_counts.get(c.feed_id, 0) >= MAX_CALIBRATION_PER_OTHER_FEED:
            continue
        _take(c)
        pos_taken += 1

    for c in other_neg:
        if neg_taken >= neg_quota:
            break
        if other_feed_counts.get(c.feed_id, 0) >= MAX_CALIBRATION_PER_OTHER_FEED:
            continue
        _take(c)
        neg_taken += 1

    # Pass 3: Backfill remaining slots — same-feed first, then other-feed (capped, then uncapped)
    if len(selected) < max_examples:
        remaining_same = sorted(
            [c for c in (*same_pos, *same_neg) if c.item_id not in selected_ids],
            key=_candidate_score,
            reverse=True,
        )
        for c in remaining_same:
            if len(selected) >= max_examples:
                break
            _take(c)

    if len(selected) < max_examples:
        remaining_other = sorted(
            [c for c in (*other_pos, *other_neg) if c.item_id not in selected_ids],
            key=_candidate_score,
            reverse=True,
        )
        for c in remaining_other:
            if len(selected) >= max_examples:
                break
            if other_feed_counts.get(c.feed_id, 0) >= MAX_CALIBRATION_PER_OTHER_FEED:
                continue
            _take(c)

        if len(selected) < max_examples:
            for c in remaining_other:
                if len(selected) >= max_examples:
                    break
                if c.item_id in selected_ids:
                    continue
                _take(c)

    # Final deterministic order: same-feed first, then effective_ts DESC, item_id ASC
    selected.sort(
        key=lambda c: (
            0 if c.feed_id == target_feed_id else 1,
            -normalize_utc(c.effective_ts).timestamp(),
            str(c.item_id),
        )
    )
    return selected


def compute_calibration_examples_hash(
    examples: Sequence[tuple[str, str, str | None, int | None]],
) -> str | None:
    """Compute canonical SHA-256 over ordered (item_id, feedback_type, reason_text, snapshot_tier)
    (GD-07)."""
    if not examples:
        return None
    canonical = json.dumps(
        [
            {
                "item_id": str(item_id).lower(),
                "feedback_type": fb_type,
                "reason_text": reason.strip() if reason else None,
                "snapshot_tier": tier,
            }
            for item_id, fb_type, reason, tier in examples
        ],
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
