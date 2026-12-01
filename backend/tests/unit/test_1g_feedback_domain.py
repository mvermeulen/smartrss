"""Unit & Hypothesis property tests for Milestone 1g feedback domain logic (1g-T07, GD-01,
GD-02)."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from smartrss.domain.feedback import (
    CalibrationCandidate,
    FeedInstructionsBudgetExceededError,
    ItemVoteRecord,
    compute_calibration_examples_hash,
    is_same_story_or_self,
    resolve_winning_vote,
    sanitize_reason_text,
    select_calibration_examples,
    validate_feed_instructions_budget,
)

BASE_TS = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)


def _cand(
    *,
    feed_id: uuid.UUID,
    feedback_type: str = "thumbs_up",
    reason_text: str | None = None,
    snapshot_tier: int | None = 3,
    offset_minutes: int = 0,
    item_id: uuid.UUID | None = None,
    canonical_url: str | None = None,
    cluster_id: uuid.UUID | None = None,
) -> CalibrationCandidate:
    return CalibrationCandidate(
        item_id=item_id or uuid.uuid4(),
        feed_id=feed_id,
        feed_title="Feed",
        item_title="Title",
        feedback_type=feedback_type,  # type: ignore[arg-type]
        reason_text=reason_text,
        snapshot_tier=snapshot_tier,
        effective_ts=BASE_TS + timedelta(minutes=offset_minutes),
        canonical_url=canonical_url,
        cluster_id=cluster_id,
    )


def test_sanitize_reason_text_validation() -> None:
    assert sanitize_reason_text(None) is None
    assert sanitize_reason_text("   ") is None
    assert sanitize_reason_text("  Keep benchmarks  ") == "Keep benchmarks"

    with pytest.raises(ValueError, match="required"):
        sanitize_reason_text(None, required=True)
    with pytest.raises(ValueError, match="required"):
        sanitize_reason_text("   ", required=True)
    with pytest.raises(ValueError, match="NUL"):
        sanitize_reason_text("bad\x00text")
    with pytest.raises(ValueError, match="maximum length"):
        sanitize_reason_text("a" * 501)


def test_validate_feed_instructions_budget_gd01() -> None:
    est = validate_feed_instructions_budget("Prefer original engineering posts.", ["Skip recaps"])
    assert 0 < est <= 450

    with pytest.raises(ValueError, match="NUL"):
        validate_feed_instructions_budget("bad\x00instruction")
    with pytest.raises(ValueError, match="maximum length"):
        validate_feed_instructions_budget("x" * 4001)

    # Combined standing + notes exceeding 450 estimated tokens raises
    # FeedInstructionsBudgetExceededError
    long_standing = "Prefer deep distributed systems architecture analysis. " * 30
    with pytest.raises(FeedInstructionsBudgetExceededError) as exc_info:
        validate_feed_instructions_budget(
            long_standing,
            ["Skip vendor announcements and marketing recaps. " * 10],
        )
    assert exc_info.value.estimated_tokens > 450
    assert exc_info.value.budget_tokens == 450


def test_resolve_winning_vote_same_device_clamped_tie_uses_client_seq_gd02() -> None:
    """GD-02: Under +5m clamping ties, Stage 1 uses client_seq DESC so rapid offline flips
    converge."""
    dev = uuid.uuid4()
    clamped_ts = BASE_TS + timedelta(minutes=5)
    vote_up = ItemVoteRecord(
        id=uuid.uuid4(),
        device_id=dev,
        client_seq=1,
        client_mutation_id=uuid.uuid4(),
        feedback_type="thumbs_up",
        reason_text="first",
        effective_ts=clamped_ts,
        created_at=BASE_TS,
    )
    vote_clear = ItemVoteRecord(
        id=uuid.uuid4(),
        device_id=dev,
        client_seq=2,
        client_mutation_id=uuid.uuid4(),
        feedback_type="clear_vote",
        reason_text=None,
        effective_ts=clamped_ts,
        created_at=BASE_TS + timedelta(seconds=1),
    )
    vote_down = ItemVoteRecord(
        id=uuid.uuid4(),
        device_id=dev,
        client_seq=3,
        client_mutation_id=uuid.uuid4(),
        feedback_type="thumbs_down",
        reason_text="changed mind",
        effective_ts=clamped_ts,
        created_at=BASE_TS + timedelta(seconds=2),
    )

    assert resolve_winning_vote([vote_up, vote_clear]) == vote_clear
    assert resolve_winning_vote([vote_down, vote_up, vote_clear]) == vote_down
    assert resolve_winning_vote([]) is None


@settings(max_examples=80, deadline=None)
@given(
    events=st.lists(
        st.tuples(
            st.integers(min_value=0, max_value=3),  # device bucket
            st.integers(min_value=0, max_value=10),  # effective_ts offset
            st.one_of(st.none(), st.integers(min_value=0, max_value=20)),  # client_seq
            st.sampled_from(["thumbs_up", "thumbs_down", "clear_vote"]),
            st.one_of(st.none(), st.sampled_from(["alpha", "beta", "gamma"])),
            st.uuids(),  # id
            st.uuids(),  # mutation_id
        ),
        min_size=1,
        max_size=15,
    )
)
def test_resolve_winning_vote_commutativity_property(
    events: list[tuple[int, int, int | None, str, str | None, uuid.UUID, uuid.UUID]],
) -> None:
    """Two-stage resolution is strictly invariant to input order (commutativity)."""
    devices = [
        None,
        uuid.UUID("11111111-1111-1111-1111-111111111111"),
        uuid.UUID("22222222-2222-2222-2222-222222222222"),
        uuid.UUID("33333333-3333-3333-3333-333333333333"),
    ]
    records = [
        ItemVoteRecord(
            id=rid,
            device_id=devices[dev_idx],
            client_seq=cseq,
            client_mutation_id=mid,
            feedback_type=ftype,  # type: ignore[arg-type]
            reason_text=None if ftype == "clear_vote" else reason,
            effective_ts=BASE_TS + timedelta(seconds=ts_off),
            created_at=BASE_TS + timedelta(seconds=idx),
        )
        for idx, (dev_idx, ts_off, cseq, ftype, reason, rid, mid) in enumerate(events)
    ]
    w_fwd = resolve_winning_vote(records)
    w_rev = resolve_winning_vote(list(reversed(records)))
    w_sorted = resolve_winning_vote(sorted(records, key=lambda r: str(r.id)))
    assert w_fwd == w_rev == w_sorted


def test_1g_t07_select_calibration_examples_priority_diversity_and_exclusions() -> None:
    """1g-T07: Same-feed priority, balanced polarity, reason/corrective ranking, diversity &
    exclusions."""
    target_feed = uuid.uuid4()
    other_feed_a = uuid.uuid4()
    other_feed_b = uuid.uuid4()
    other_feed_c = uuid.uuid4()
    target_item_id = uuid.uuid4()
    target_cluster = uuid.uuid4()
    dup_url = "https://example.org/deep-dive/consensus"

    # Self & same-story duplicates (must be excluded when exclude_same_story=True)
    self_cand = _cand(feed_id=target_feed, item_id=target_item_id, reason_text="self")
    url_dup = _cand(
        feed_id=other_feed_a,
        canonical_url=dup_url,
        reason_text="same url",
        offset_minutes=100,
    )
    cluster_dup = _cand(
        feed_id=other_feed_b,
        cluster_id=target_cluster,
        reason_text="same cluster",
        offset_minutes=100,
    )
    future_cand = _cand(
        feed_id=target_feed,
        reason_text="future",
        offset_minutes=200,
    )

    # Same-feed candidates: 2 positive (reason + corrective prioritized), 1 negative
    same_pos_reason_corr = _cand(
        feed_id=target_feed,
        feedback_type="thumbs_up",
        reason_text="Great kernel internals",
        snapshot_tier=2,  # corrective (<=2)
        offset_minutes=10,
    )
    same_pos_plain = _cand(
        feed_id=target_feed,
        feedback_type="thumbs_up",
        reason_text=None,
        snapshot_tier=4,
        offset_minutes=20,
    )
    same_pos_third = _cand(
        feed_id=target_feed,
        feedback_type="thumbs_up",
        reason_text="Second reason",
        snapshot_tier=4,
        offset_minutes=15,
    )
    same_neg_corr = _cand(
        feed_id=target_feed,
        feedback_type="thumbs_down",
        reason_text="Press release fluff",
        snapshot_tier=4,  # corrective (>=3)
        offset_minutes=12,
    )

    # Other feeds: feed_a has 4 negatives (should cap at MAX_CALIBRATION_PER_OTHER_FEED = 2)
    other_a_neg_1 = _cand(
        feed_id=other_feed_a,
        feedback_type="thumbs_down",
        reason_text="A1",
        snapshot_tier=4,
        offset_minutes=30,
    )
    other_a_neg_2 = _cand(
        feed_id=other_feed_a,
        feedback_type="thumbs_down",
        reason_text="A2",
        snapshot_tier=4,
        offset_minutes=29,
    )
    other_a_neg_3 = _cand(
        feed_id=other_feed_a,
        feedback_type="thumbs_down",
        reason_text="A3",
        snapshot_tier=4,
        offset_minutes=28,
    )
    other_b_pos = _cand(
        feed_id=other_feed_b,
        feedback_type="thumbs_up",
        reason_text="B pos",
        snapshot_tier=2,
        offset_minutes=25,
    )
    other_c_neg = _cand(
        feed_id=other_feed_c,
        feedback_type="thumbs_down",
        reason_text="C neg",
        snapshot_tier=3,
        offset_minutes=24,
    )

    pool = [
        self_cand,
        url_dup,
        cluster_dup,
        future_cand,
        same_pos_reason_corr,
        same_pos_plain,
        same_pos_third,
        same_neg_corr,
        other_a_neg_1,
        other_a_neg_2,
        other_a_neg_3,
        other_b_pos,
        other_c_neg,
    ]

    selected = select_calibration_examples(
        pool,
        target_feed_id=target_feed,
        target_item_id=target_item_id,
        target_canonical_url=dup_url,
        target_cluster_id=target_cluster,
        exclude_same_story=True,
        as_of=BASE_TS + timedelta(minutes=150),
        max_examples=6,
    )
    selected_ids = {c.item_id for c in selected}
    assert len(selected) == 6
    assert target_item_id not in selected_ids
    assert url_dup.item_id not in selected_ids
    assert cluster_dup.item_id not in selected_ids
    assert future_cand.item_id not in selected_ids

    # Same-feed winners come first in output order
    assert [c.feed_id == target_feed for c in selected[:3]] == [True, True, True]
    assert same_pos_reason_corr.item_id in selected_ids
    assert same_pos_third.item_id in selected_ids
    assert same_neg_corr.item_id in selected_ids

    # Other feed diversity cap respected (feed_a at most 2)
    other_a_count = sum(1 for c in selected if c.feed_id == other_feed_a)
    assert other_a_count <= 2
    assert other_b_pos.item_id in selected_ids

    # Deterministic across permutations
    selected_rev = select_calibration_examples(
        list(reversed(pool)),
        target_feed_id=target_feed,
        target_item_id=target_item_id,
        target_canonical_url=dup_url,
        target_cluster_id=target_cluster,
        exclude_same_story=True,
        as_of=BASE_TS + timedelta(minutes=150),
        max_examples=6,
    )
    assert [c.item_id for c in selected] == [c.item_id for c in selected_rev]

    # max_examples=0 returns empty
    assert select_calibration_examples(pool, target_feed_id=target_feed, max_examples=0) == []


def test_select_calibration_examples_backfill_and_same_story_helper() -> None:
    """Backfill fills remaining slots from same-feed then other-feed (capped then uncapped)."""
    target_feed = uuid.uuid4()
    other_feed = uuid.uuid4()
    only_neg = [
        _cand(feed_id=other_feed, feedback_type="thumbs_down", offset_minutes=i) for i in range(4)
    ]
    selected = select_calibration_examples(only_neg, target_feed_id=target_feed, max_examples=4)
    assert len(selected) == 4

    # Generic host root URL is NOT dedupable, so it does not falsely exclude
    root_cand = _cand(feed_id=other_feed, canonical_url="https://example.org/")
    assert not is_same_story_or_self(
        root_cand,
        target_item_id=uuid.uuid4(),
        target_canonical_url="https://example.org/",
    )


def test_compute_calibration_examples_hash_canonical() -> None:
    assert compute_calibration_examples_hash([]) is None
    iid = str(uuid.uuid4())
    h1 = compute_calibration_examples_hash([(iid.upper(), "thumbs_up", "  Reason  ", 2)])
    h2 = compute_calibration_examples_hash([(iid.lower(), "thumbs_up", "Reason", 2)])
    h3 = compute_calibration_examples_hash([(iid.lower(), "thumbs_down", "Reason", 2)])
    assert h1 is not None
    assert h1 == h2
    assert h1 != h3
