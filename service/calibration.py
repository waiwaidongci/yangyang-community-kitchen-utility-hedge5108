"""Top-level shim for the shared-furnace calibration service.

The implementation lives in :mod:`service.domain.calibration`; importing this
module gives callers a short, stable entry point regardless of the layout used
by tests or operators.
"""
from .domain.calibration import (  # noqa: F401
    ACTIONS,
    configure,
    minimax_allocation,
    allocate,
    split_bill,
    repair_history,
    repair_overload_history,
    receipt_promise,
    settlement_statement,
    overload_profile,
    diff_profiles,
    open_case,
    repair_history_action,
    case_detail,
    issue_bill,
    amend_bill,
    record_quotes,
    add_quote,
    allocate_action,
    issue_receipt,
    read_receipt,
    collect_payment,
    topup_fund,
    fund_status,
    checkout,
    read_checkout,
)
from .domain.calibration_core import (  # noqa: F401
    SETTLED,
    PREPAID,
    PROMISE_TERMS,
    brute_force_minimax,
)
