"""Unit and Hypothesis property-based tests for the 4-layer matching engine."""

from __future__ import annotations

import random
import time
from datetime import date, timedelta

from hypothesis import given, settings
from hypothesis import strategies as st

from ledger_reconciliation.domain import (
    DiscrepancyType,
    EngineTransaction,
    MatchConfig,
    MatchLayer,
    TransactionSource,
)
from ledger_reconciliation.ingestion.normalizer import normalize_description
from ledger_reconciliation.matching.engine import reconcile_transactions


def _tx(
    tx_id: int,
    source: TransactionSource,
    day: int,
    amount_cents: int,
    desc: str,
    *,
    ext_id: str | None = None,
    ref: str | None = None,
    currency: str = "BRL",
) -> EngineTransaction:
    return EngineTransaction(
        id=tx_id,
        source=source,
        account_id="acct-main",
        transaction_date=date(2026, 5, day),
        amount_cents=amount_cents,
        currency=currency,
        raw_description=desc,
        normalized_description=normalize_description(desc),
        external_id=ext_id,
        reference=ref,
    )


def test_all_four_matching_layers_and_discrepancies() -> None:
    bank = [
        # Layer 1: EXACT
        _tx(1, TransactionSource.BANK, 10, 100_00, "PIX REC Cliente Alfa", ext_id="E1"),
        # Layer 2: AMOUNT_DATE_TOLERANCE (+2 days)
        _tx(2, TransactionSource.BANK, 12, -250_00, "TED Fornecedor Beta"),
        # Layer 3: DESCRIPTION_SIMILARITY (10 cents fee diff, +1 day)
        _tx(3, TransactionSource.BANK, 14, -499_90, "AWS Cloud Services Sao Paulo"),
        # Layer 4: GROUPED_ONE_TO_MANY (1 bank settlement = 3 ledger sales)
        _tx(4, TransactionSource.BANK, 15, 600_00, "Liquidacao Adquirente Lote 15"),
        # Unmatched bank -> MISSING_IN_LEDGER
        _tx(5, TransactionSource.BANK, 16, -35_00, "Tarifa Manutencao Conta"),
        # Duplicate unmatched bank -> DUPLICATE_SUSPECT
        _tx(6, TransactionSource.BANK, 16, -35_00, "Tarifa Manutencao Conta"),
    ]
    ledger = [
        _tx(101, TransactionSource.LEDGER, 10, 100_00, "Cliente Alfa Fatura 1", ext_id="E1"),
        _tx(102, TransactionSource.LEDGER, 10, -250_00, "Pagamento Beta NF 88"),
        _tx(103, TransactionSource.LEDGER, 13, -500_00, "AWS Cloud Services"),
        _tx(104, TransactionSource.LEDGER, 14, 150_00, "Venda Pedido 1001"),
        _tx(105, TransactionSource.LEDGER, 14, 200_00, "Venda Pedido 1002"),
        _tx(106, TransactionSource.LEDGER, 15, 250_00, "Venda Pedido 1003"),
        # Unmatched ledger -> MISSING_IN_BANK
        _tx(107, TransactionSource.LEDGER, 18, 900_00, "Boleto Emitido Pendente"),
    ]

    cfg = MatchConfig(
        date_tolerance_days=2,
        similarity_date_tolerance_days=3,
        amount_tolerance_cents=50,
        min_description_similarity=0.60,
        group_date_tolerance_days=2,
        max_group_size=5,
    )
    outcome = reconcile_transactions(bank, ledger, config=cfg)

    layers = [m.layer for m in outcome.matches]
    assert MatchLayer.EXACT in layers
    assert MatchLayer.AMOUNT_DATE_TOLERANCE in layers
    assert MatchLayer.DESCRIPTION_SIMILARITY in layers
    assert MatchLayer.GROUPED_ONE_TO_MANY in layers

    grouped = next(m for m in outcome.matches if m.layer == MatchLayer.GROUPED_ONE_TO_MANY)
    assert grouped.bank_tx_ids == (4,)
    assert grouped.ledger_tx_ids == (104, 105, 106)
    assert grouped.amount_diff_cents == 0

    disc_types = {d.discrepancy_type for d in outcome.discrepancies}
    assert DiscrepancyType.AMOUNT_MISMATCH in disc_types
    assert DiscrepancyType.MISSING_IN_LEDGER in disc_types
    assert DiscrepancyType.MISSING_IN_BANK in disc_types
    assert DiscrepancyType.DUPLICATE_SUSPECT in disc_types


def test_grouped_many_to_one_layer() -> None:
    bank = [
        _tx(1, TransactionSource.BANK, 20, -300_00, "Parcela 1 Fornecedor X"),
        _tx(2, TransactionSource.BANK, 21, -700_00, "Parcela 2 Fornecedor X"),
    ]
    ledger = [
        _tx(10, TransactionSource.LEDGER, 20, -1000_00, "Fatura Consolidada Fornecedor X"),
    ]
    outcome = reconcile_transactions(bank, ledger)
    assert len(outcome.matches) == 1
    assert outcome.matches[0].layer == MatchLayer.GROUPED_MANY_TO_ONE
    assert outcome.matches[0].bank_tx_ids == (1, 2)
    assert outcome.matches[0].ledger_tx_ids == (10,)
    assert outcome.discrepancies == ()


def test_grouped_layer_respects_combination_budget_worst_case() -> None:
    # Unsolvable odd target with 60 even smaller ledger entries of same sign
    bank = [_tx(1, TransactionSource.BANK, 10, 999_999, "Lote Sem Soma Exata")]
    ledger = [
        _tx(100 + i, TransactionSource.LEDGER, 10, 200 * (i + 1), f"Venda {i}") for i in range(60)
    ]
    cfg = MatchConfig(
        max_group_size=6,
        max_group_candidates=40,
        max_group_combinations=50_000,
    )
    started = time.perf_counter()
    outcome = reconcile_transactions(bank, ledger, config=cfg)
    elapsed = time.perf_counter() - started

    assert elapsed < 1.0
    assert outcome.matches == ()
    assert outcome.unmatched_bank_ids == (1,)
    assert len(outcome.unmatched_ledger_ids) == 60


@st.composite
def _transaction_pair_strategy(
    draw: st.DrawFn,
) -> tuple[list[EngineTransaction], list[EngineTransaction]]:
    base_date = date(2026, 6, 1)
    descriptions = [
        "cliente alfa",
        "fornecedor beta",
        "aws cloud",
        "venda cartao",
        "tarifa bancaria",
        "assinatura saas",
    ]
    n_bank = draw(st.integers(min_value=0, max_value=14))
    n_ledger = draw(st.integers(min_value=0, max_value=14))

    bank: list[EngineTransaction] = []
    for idx in range(1, n_bank + 1):
        amt = draw(st.integers(min_value=-5000, max_value=5000).filter(lambda x: x != 0))
        offset = draw(st.integers(min_value=0, max_value=7))
        desc = draw(st.sampled_from(descriptions))
        bank.append(
            EngineTransaction(
                id=idx,
                source=TransactionSource.BANK,
                account_id="acct-prop",
                transaction_date=base_date + timedelta(days=offset),
                amount_cents=amt,
                currency="BRL",
                raw_description=desc,
                normalized_description=desc,
            )
        )

    ledger: list[EngineTransaction] = []
    for idx in range(1, n_ledger + 1):
        amt = draw(st.integers(min_value=-5000, max_value=5000).filter(lambda x: x != 0))
        offset = draw(st.integers(min_value=0, max_value=7))
        desc = draw(st.sampled_from(descriptions))
        ledger.append(
            EngineTransaction(
                id=1000 + idx,
                source=TransactionSource.LEDGER,
                account_id="acct-prop",
                transaction_date=base_date + timedelta(days=offset),
                amount_cents=amt,
                currency="BRL",
                raw_description=desc,
                normalized_description=desc,
            )
        )
    return bank, ledger


@given(_transaction_pair_strategy(), st.integers(min_value=0, max_value=1000))
@settings(max_examples=120, deadline=None)
def test_reconciliation_invariants_and_order_independence(
    pair: tuple[list[EngineTransaction], list[EngineTransaction]],
    seed: int,
) -> None:
    bank, ledger = pair
    cfg = MatchConfig(date_tolerance_days=2, amount_tolerance_cents=50, max_group_size=4)

    outcome = reconcile_transactions(bank, ledger, config=cfg)

    # 1. No double-matching on either side
    matched_bank_ids = [tx_id for m in outcome.matches for tx_id in m.bank_tx_ids]
    matched_ledger_ids = [tx_id for m in outcome.matches for tx_id in m.ledger_tx_ids]
    assert len(matched_bank_ids) == len(set(matched_bank_ids))
    assert len(matched_ledger_ids) == len(set(matched_ledger_ids))

    # 2. Exact partition of all input transactions
    assert set(matched_bank_ids) | set(outcome.unmatched_bank_ids) == {t.id for t in bank}
    assert set(matched_bank_ids).isdisjoint(set(outcome.unmatched_bank_ids))
    assert set(matched_ledger_ids) | set(outcome.unmatched_ledger_ids) == {t.id for t in ledger}
    assert set(matched_ledger_ids).isdisjoint(set(outcome.unmatched_ledger_ids))

    # 3. Exact monetary conservation in integer cents
    bank_by_id = {t.id: t.amount_cents for t in bank}
    ledger_by_id = {t.id: t.amount_cents for t in ledger}
    assert sum(m.bank_total_cents for m in outcome.matches) + sum(
        bank_by_id[i] for i in outcome.unmatched_bank_ids
    ) == sum(bank_by_id.values())
    assert sum(m.ledger_total_cents for m in outcome.matches) + sum(
        ledger_by_id[i] for i in outcome.unmatched_ledger_ids
    ) == sum(ledger_by_id.values())

    # 4. Input-order independence (determinism)
    rng = random.Random(seed)
    shuffled_bank = list(bank)
    shuffled_ledger = list(ledger)
    rng.shuffle(shuffled_bank)
    rng.shuffle(shuffled_ledger)
    outcome_shuffled = reconcile_transactions(shuffled_bank, shuffled_ledger, config=cfg)
    assert outcome_shuffled == outcome
