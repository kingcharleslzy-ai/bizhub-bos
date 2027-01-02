"""Numbered ToDo identities shared by the backend and ERPNext checks."""

from erpnext_apps.bizhub_erp.bizhub_erp.attention_keys import (
    ALLOCATION_WATCH_SCOPES, DELIVERY_OVERDUE, NOTIFICATION_TODO_RULES, OPENING_DEBT_BOOKED, PAYMENT_ALLOCATION_REMAINDER,
    PROCESSING_WATCH, PROCUREMENT_WATCH, SALES_DELIVERY_NOTIFICATION, SALES_WATCH, VAT_ALLOCATION_REMAINDER,
    VAT_LIST_REMAINDER, VAT_SOURCE_CONFLICT, alias_candidate_description, alias_candidate_fingerprint,
    alias_candidate_source_key, fingerprint, invoice_answers, invoice_exemptions, todo_key,
)

from .stock_batch import batch_label


def processing_watch_subject(batch):
    return batch_label(batch).partition("@")[0]
