"""Settlement-facing re-export shim for the calibration ledger.

The receipt promises, minimax allocation and checkout statement all live in
:mod:`service.domain.calibration`; this module gives the settlement workflow a
stable import path of its own.
"""
from .calibration_core import (
    SETTLED,
    PREPAID,
    PROMISE_TERMS,
    minimax_allocation,
    receipt_promise,
    settlement_statement,
    repair_history,
    overload_profile,
    diff_profiles,
)
from .calibration import (
    ACTIONS,
    configure,
    issue_receipt,
    read_receipt,
    collect_payment,
    topup_fund,
    checkout,
    case_detail,
)

allocate = minimax_allocation
split_bill = minimax_allocation

__all__ = [
    "SETTLED", "PREPAID", "PROMISE_TERMS", "minimax_allocation", "allocate",
    "split_bill", "receipt_promise", "settlement_statement", "repair_history",
    "overload_profile", "diff_profiles", "ACTIONS", "configure",
    "issue_receipt", "read_receipt", "collect_payment", "topup_fund",
    "checkout", "case_detail",
]
