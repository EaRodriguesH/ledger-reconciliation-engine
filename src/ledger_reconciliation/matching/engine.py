"""Deterministic multi-layer financial matching engine."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from itertools import combinations
from math import comb

from ledger_reconciliation.domain import (
    DiscrepancyCandidate,
    DiscrepancyType,
    EngineTransaction,
    MatchCandidate,
    MatchConfig,
    MatchLayer,
    ReconciliationOutcome,
)
from ledger_reconciliation.matching.similarity import description_similarity


def _sort_key(tx: EngineTransaction) -> tuple[str, str, int, str, str, int]:
    return (
        tx.account_id,
        tx.transaction_date.isoformat(),
        tx.amount_cents,
        tx.currency,
        tx.normalized_description,
        tx.id,
    )


def _date_diff(a: EngineTransaction, b: EngineTransaction) -> int:
    return abs((a.transaction_date - b.transaction_date).days)


def _same_scope(a: EngineTransaction, b: EngineTransaction) -> bool:
    return a.account_id == b.account_id and a.currency == b.currency


def _has_exact_identifier_or_description(a: EngineTransaction, b: EngineTransaction) -> str | None:
    if a.external_id and b.external_id and a.external_id == b.external_id:
        return "exact_external_id"
    if a.reference and b.reference and a.reference == b.reference:
        return "exact_reference"
    if a.normalized_description and a.normalized_description == b.normalized_description:
        return "exact_normalized_description"
    return None


def _run_exact_layer(
    bank_pool: list[EngineTransaction],
    ledger_pool: list[EngineTransaction],
    used_bank: set[int],
    used_ledger: set[int],
) -> list[MatchCandidate]:
    candidates: list[tuple[int, int, int, EngineTransaction, EngineTransaction, str]] = []
    ledger_by_key: dict[tuple[str, str, int, str], list[EngineTransaction]] = defaultdict(list)
    for ltx in ledger_pool:
        if ltx.id not in used_ledger:
            key = (ltx.account_id, ltx.currency, ltx.amount_cents, ltx.transaction_date.isoformat())
            ledger_by_key[key].append(ltx)

    for btx in bank_pool:
        if btx.id in used_bank:
            continue
        key = (btx.account_id, btx.currency, btx.amount_cents, btx.transaction_date.isoformat())
        for ltx in ledger_by_key.get(key, ()):
            reason = _has_exact_identifier_or_description(btx, ltx)
            if reason is None:
                continue
            priority = (
                0 if reason == "exact_external_id" else (1 if reason == "exact_reference" else 2)
            )
            candidates.append((priority, btx.id, ltx.id, btx, ltx, reason))

    candidates.sort(key=lambda item: (item[0], item[1], item[2]))

    matches: list[MatchCandidate] = []
    for _prio, _bid, _lid, btx, ltx, reason in candidates:
        if btx.id in used_bank or ltx.id in used_ledger:
            continue
        used_bank.add(btx.id)
        used_ledger.add(ltx.id)
        matches.append(
            MatchCandidate(
                layer=MatchLayer.EXACT,
                bank_tx_ids=(btx.id,),
                ledger_tx_ids=(ltx.id,),
                bank_total_cents=btx.amount_cents,
                ledger_total_cents=ltx.amount_cents,
                amount_diff_cents=0,
                date_diff_days=0,
                confidence=1.0,
                rationale=f"Exact match on amount, date, and {reason}.",
            )
        )
    return matches


def _run_amount_date_tolerance_layer(
    bank_pool: list[EngineTransaction],
    ledger_pool: list[EngineTransaction],
    used_bank: set[int],
    used_ledger: set[int],
    config: MatchConfig,
) -> list[MatchCandidate]:
    ledger_by_amount: dict[tuple[str, str, int], list[EngineTransaction]] = defaultdict(list)
    for ltx in ledger_pool:
        if ltx.id not in used_ledger:
            ledger_by_amount[(ltx.account_id, ltx.currency, ltx.amount_cents)].append(ltx)

    candidates: list[tuple[int, float, int, int, EngineTransaction, EngineTransaction]] = []
    for btx in bank_pool:
        if btx.id in used_bank:
            continue
        for ltx in ledger_by_amount.get((btx.account_id, btx.currency, btx.amount_cents), ()):
            diff_days = _date_diff(btx, ltx)
            if diff_days <= config.date_tolerance_days:
                sim = description_similarity(btx.normalized_description, ltx.normalized_description)
                candidates.append((diff_days, -sim, btx.id, ltx.id, btx, ltx))

    candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3]))

    matches: list[MatchCandidate] = []
    for diff_days, neg_sim, _bid, _lid, btx, ltx in candidates:
        if btx.id in used_bank or ltx.id in used_ledger:
            continue
        used_bank.add(btx.id)
        used_ledger.add(ltx.id)
        sim = -neg_sim
        penalty = 0.04 * diff_days
        confidence = round(max(0.80, min(0.96, 0.94 - penalty + 0.02 * sim)), 4)
        matches.append(
            MatchCandidate(
                layer=MatchLayer.AMOUNT_DATE_TOLERANCE,
                bank_tx_ids=(btx.id,),
                ledger_tx_ids=(ltx.id,),
                bank_total_cents=btx.amount_cents,
                ledger_total_cents=ltx.amount_cents,
                amount_diff_cents=0,
                date_diff_days=diff_days,
                confidence=confidence,
                rationale=(
                    f"Exact amount match within {diff_days}d tolerance "
                    f"(description similarity {sim:.2f})."
                ),
            )
        )
    return matches


def _run_description_similarity_layer(
    bank_pool: list[EngineTransaction],
    ledger_pool: list[EngineTransaction],
    used_bank: set[int],
    used_ledger: set[int],
    config: MatchConfig,
) -> list[MatchCandidate]:
    remaining_ledger = [tx for tx in ledger_pool if tx.id not in used_ledger]
    candidates: list[tuple[float, int, int, int, int, EngineTransaction, EngineTransaction]] = []

    for btx in bank_pool:
        if btx.id in used_bank:
            continue
        for ltx in remaining_ledger:
            if not _same_scope(btx, ltx):
                continue
            amount_diff = abs(btx.amount_cents - ltx.amount_cents)
            if amount_diff > config.amount_tolerance_cents:
                continue
            diff_days = _date_diff(btx, ltx)
            if diff_days > config.similarity_date_tolerance_days:
                continue
            sim = description_similarity(btx.normalized_description, ltx.normalized_description)
            if sim < config.min_description_similarity:
                continue
            candidates.append((-sim, amount_diff, diff_days, btx.id, ltx.id, btx, ltx))

    candidates.sort(key=lambda item: (item[0], item[1], item[2], item[3], item[4]))

    matches: list[MatchCandidate] = []
    for neg_sim, _abs_diff, diff_days, _bid, _lid, btx, ltx in candidates:
        if btx.id in used_bank or ltx.id in used_ledger:
            continue
        used_bank.add(btx.id)
        used_ledger.add(ltx.id)
        sim = -neg_sim
        signed_diff = btx.amount_cents - ltx.amount_cents
        matches.append(
            MatchCandidate(
                layer=MatchLayer.DESCRIPTION_SIMILARITY,
                bank_tx_ids=(btx.id,),
                ledger_tx_ids=(ltx.id,),
                bank_total_cents=btx.amount_cents,
                ledger_total_cents=ltx.amount_cents,
                amount_diff_cents=signed_diff,
                date_diff_days=diff_days,
                confidence=round(sim, 4),
                rationale=(
                    f"Description similarity {sim:.2f} within {diff_days}d "
                    f"and {abs(signed_diff)} cents diff."
                ),
            )
        )
    return matches


def _find_exact_subset(
    target: EngineTransaction,
    candidates: list[EngineTransaction],
    config: MatchConfig,
) -> tuple[EngineTransaction, ...] | None:
    """Find a deterministic subset of size 2..max_group_size summing exactly to target."""
    if target.amount_cents == 0:
        return None
    target_sign = 1 if target.amount_cents > 0 else -1
    target_abs = abs(target.amount_cents)

    eligible = [
        tx
        for tx in candidates
        if _same_scope(target, tx)
        and tx.amount_cents != 0
        and (1 if tx.amount_cents > 0 else -1) == target_sign
        and abs(tx.amount_cents) < target_abs
        and _date_diff(target, tx) <= config.group_date_tolerance_days
    ]
    if len(eligible) < 2:
        return None

    # Bound candidate list deterministically by date proximity, descending magnitude, then id
    eligible.sort(key=lambda tx: (_date_diff(target, tx), -abs(tx.amount_cents), tx.id))
    bounded = eligible[: config.max_group_candidates]

    best_subset: tuple[EngineTransaction, ...] | None = None
    best_rank: tuple[int, int, float, tuple[int, ...]] | None = None

    remaining_budget = config.max_group_combinations
    max_size = min(config.max_group_size, len(bounded))
    for size in range(2, max_size + 1):
        if remaining_budget <= 0:
            break
        # Bound candidate slice for this cardinality so work stays strictly within budget
        effective_count = len(bounded)
        while effective_count > size and comb(effective_count, size) > remaining_budget:
            effective_count -= 1
        if comb(effective_count, size) > remaining_budget:
            break

        for combo in combinations(bounded[:effective_count], size):
            remaining_budget -= 1
            if sum(tx.amount_cents for tx in combo) != target.amount_cents:
                continue
            max_day_diff = max(_date_diff(target, tx) for tx in combo)
            avg_sim = (
                sum(
                    description_similarity(target.normalized_description, tx.normalized_description)
                    for tx in combo
                )
                / size
            )
            ids_tuple = tuple(sorted(tx.id for tx in combo))
            rank = (size, max_day_diff, -avg_sim, ids_tuple)
            if best_rank is None or rank < best_rank:
                best_rank = rank
                best_subset = tuple(sorted(combo, key=lambda tx: tx.id))
        if best_subset is not None:
            # Prefer smallest valid cardinality
            break

    return best_subset


def _run_grouped_layer(
    bank_pool: list[EngineTransaction],
    ledger_pool: list[EngineTransaction],
    used_bank: set[int],
    used_ledger: set[int],
    config: MatchConfig,
) -> list[MatchCandidate]:
    matches: list[MatchCandidate] = []

    # 1 bank transaction -> N ledger transactions (e.g., settlement batch)
    unmatched_bank = sorted(
        (tx for tx in bank_pool if tx.id not in used_bank),
        key=lambda tx: (-abs(tx.amount_cents), tx.transaction_date, tx.id),
    )
    for btx in unmatched_bank:
        if btx.id in used_bank:
            continue
        avail_ledger = [tx for tx in ledger_pool if tx.id not in used_ledger]
        subset = _find_exact_subset(btx, avail_ledger, config)
        if subset is None:
            continue
        used_bank.add(btx.id)
        for ltx in subset:
            used_ledger.add(ltx.id)
        max_days = max(_date_diff(btx, ltx) for ltx in subset)
        confidence = round(max(0.75, 0.90 - 0.02 * len(subset) - 0.02 * max_days), 4)
        matches.append(
            MatchCandidate(
                layer=MatchLayer.GROUPED_ONE_TO_MANY,
                bank_tx_ids=(btx.id,),
                ledger_tx_ids=tuple(ltx.id for ltx in subset),
                bank_total_cents=btx.amount_cents,
                ledger_total_cents=sum(ltx.amount_cents for ltx in subset),
                amount_diff_cents=0,
                date_diff_days=max_days,
                confidence=confidence,
                rationale=(f"1-to-{len(subset)} exact sum match within {max_days}d window."),
            )
        )

    # N bank transactions -> 1 ledger transaction (e.g., split payments)
    unmatched_ledger = sorted(
        (tx for tx in ledger_pool if tx.id not in used_ledger),
        key=lambda tx: (-abs(tx.amount_cents), tx.transaction_date, tx.id),
    )
    for ltx in unmatched_ledger:
        if ltx.id in used_ledger:
            continue
        avail_bank = [tx for tx in bank_pool if tx.id not in used_bank]
        subset = _find_exact_subset(ltx, avail_bank, config)
        if subset is None:
            continue
        used_ledger.add(ltx.id)
        for btx in subset:
            used_bank.add(btx.id)
        max_days = max(_date_diff(ltx, btx) for btx in subset)
        confidence = round(max(0.75, 0.90 - 0.02 * len(subset) - 0.02 * max_days), 4)
        matches.append(
            MatchCandidate(
                layer=MatchLayer.GROUPED_MANY_TO_ONE,
                bank_tx_ids=tuple(btx.id for btx in subset),
                ledger_tx_ids=(ltx.id,),
                bank_total_cents=sum(btx.amount_cents for btx in subset),
                ledger_total_cents=ltx.amount_cents,
                amount_diff_cents=0,
                date_diff_days=max_days,
                confidence=confidence,
                rationale=(f"{len(subset)}-to-1 exact sum match within {max_days}d window."),
            )
        )

    return matches


def _detect_discrepancies(
    matches: list[MatchCandidate],
    unmatched_bank: list[EngineTransaction],
    unmatched_ledger: list[EngineTransaction],
    bank_by_id: dict[int, EngineTransaction],
) -> list[DiscrepancyCandidate]:
    discrepancies: list[DiscrepancyCandidate] = []

    for idx, match in enumerate(matches):
        if match.amount_diff_cents != 0:
            first_bank = bank_by_id[match.bank_tx_ids[0]]
            discrepancies.append(
                DiscrepancyCandidate(
                    discrepancy_type=DiscrepancyType.AMOUNT_MISMATCH,
                    source=None,
                    transaction_id=None,
                    match_index=idx,
                    amount_cents=match.amount_diff_cents,
                    currency=first_bank.currency,
                    details=(
                        f"Matched via {match.layer.value} with {match.amount_diff_cents} cents "
                        f"difference (bank={match.bank_total_cents}, "
                        f"ledger={match.ledger_total_cents})."
                    ),
                )
            )

    def _classify_unmatched(
        items: list[EngineTransaction],
        missing_type: DiscrepancyType,
        side_label: str,
    ) -> None:
        seen_signatures: dict[tuple[str, str, int, str, str], int] = {}
        for tx in items:
            sig = (
                tx.account_id,
                tx.transaction_date.isoformat(),
                tx.amount_cents,
                tx.currency,
                tx.normalized_description,
            )
            if sig in seen_signatures:
                discrepancies.append(
                    DiscrepancyCandidate(
                        discrepancy_type=DiscrepancyType.DUPLICATE_SUSPECT,
                        source=tx.source,
                        transaction_id=tx.id,
                        match_index=None,
                        amount_cents=tx.amount_cents,
                        currency=tx.currency,
                        details=(
                            f"Potential duplicate {side_label} entry matching transaction "
                            f"#{seen_signatures[sig]} ({tx.raw_description})."
                        ),
                    )
                )
            else:
                seen_signatures[sig] = tx.id
                discrepancies.append(
                    DiscrepancyCandidate(
                        discrepancy_type=missing_type,
                        source=tx.source,
                        transaction_id=tx.id,
                        match_index=None,
                        amount_cents=tx.amount_cents,
                        currency=tx.currency,
                        details=(
                            f"Unmatched {side_label} transaction on "
                            f"{tx.transaction_date.isoformat()}: {tx.raw_description}."
                        ),
                    )
                )

    _classify_unmatched(unmatched_bank, DiscrepancyType.MISSING_IN_LEDGER, "bank")
    _classify_unmatched(unmatched_ledger, DiscrepancyType.MISSING_IN_BANK, "ledger")
    return discrepancies


def reconcile_transactions(
    bank_transactions: Sequence[EngineTransaction],
    ledger_transactions: Sequence[EngineTransaction],
    config: MatchConfig | None = None,
) -> ReconciliationOutcome:
    """Execute the 4-layer deterministic matching pipeline and classify discrepancies."""
    effective_config = config or MatchConfig()

    bank_pool = sorted(bank_transactions, key=_sort_key)
    ledger_pool = sorted(ledger_transactions, key=_sort_key)
    bank_by_id = {tx.id: tx for tx in bank_pool}

    used_bank: set[int] = set()
    used_ledger: set[int] = set()
    all_matches: list[MatchCandidate] = []

    all_matches.extend(_run_exact_layer(bank_pool, ledger_pool, used_bank, used_ledger))
    all_matches.extend(
        _run_amount_date_tolerance_layer(
            bank_pool, ledger_pool, used_bank, used_ledger, effective_config
        )
    )
    all_matches.extend(
        _run_description_similarity_layer(
            bank_pool, ledger_pool, used_bank, used_ledger, effective_config
        )
    )
    all_matches.extend(
        _run_grouped_layer(bank_pool, ledger_pool, used_bank, used_ledger, effective_config)
    )

    unmatched_bank = [tx for tx in bank_pool if tx.id not in used_bank]
    unmatched_ledger = [tx for tx in ledger_pool if tx.id not in used_ledger]

    discrepancies = _detect_discrepancies(all_matches, unmatched_bank, unmatched_ledger, bank_by_id)

    return ReconciliationOutcome(
        matches=tuple(all_matches),
        discrepancies=tuple(discrepancies),
        unmatched_bank_ids=tuple(tx.id for tx in unmatched_bank),
        unmatched_ledger_ids=tuple(tx.id for tx in unmatched_ledger),
    )
