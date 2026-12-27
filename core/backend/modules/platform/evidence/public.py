"""Public evidence router providers."""


from backend.architecture.platform_module_public import module_is_enabled as _enabled

MODULE_ID = "platform.evidence"


def office_classification_prompt_source():
    from . import office_archive_classification
    return office_archive_classification.__file__


def module_is_enabled() -> bool:
    return _enabled(MODULE_ID)


def OWNER_THRESHOLD_DEFAULTS() -> dict[str, dict]:
    # 2 天：10-20～12-25 提炉的 245 块，243 块当天到第 2 天入库，最长 5 天；再长，漏发的入库就发现得晚（#4791）。
    return {"booking_wait_days": {
        "value": 2, "unit": "天", "note": "办公表格、照片里有、账上还没入库的批次，先等几天再报", "source": "platform/evidence/public.py"}}


def job_factory() -> None:
    return None


_EDIT_SERVICE_EXPORTS = frozenset({
    "BusinessEditError",
    "OWNER_AGENT_EDITOR_PREFIX",
    "DatasetSpec",
    "EditDatasetContribution",
    "RowNow",
    "assemble_edit_datasets",
    "create_only_dataset",
    "edit_dataset_specs",
    "edit_field_validators",
    "owner_relay_identity",
    "relay_attribution",
    "run_owner_correction_relay", "VerifiedMessageIds", "resolve_edit_dataset_key",
    "row_key_for",
    "_impact",
})


def __getattr__(name: str):
    if name in {"FolderInboxTransport", "OfficeArchiveProfile", "OfficeArchiveSourceSpec",
                "SourceOffline", "is_ignored_sync_temp_file", "match_excluded_office_path", "run_office_archive_sync",
                "verify_external_volume_uuid"}:
        from . import office_archive_sync

        return getattr(office_archive_sync, name)
    if name in {"OFFICE_SYNC_ATTENTION_ROWS", "OFFICE_SYNC_SCOPE", "UNREAD_PARTY", "name_office_party", "statement_wording", "office_sync_attention_behavior", "office_sync_duty_resolved"}:
        from . import office_archive_classification

        return getattr(office_archive_classification, name)
    if name in _EDIT_SERVICE_EXPORTS:
        from . import business_edit_service as _business_edit_service

        return getattr(_business_edit_service, name)
    if name in {"normalize_managed_sales_storage_key", "resolve_managed_sales_storage_key", "media_delivery_policy",
                "BusinessEvidenceMediaError", "resolve_managed_business_evidence_asset",
                "read_evidence_file", "attached_originals", "archived_originals", "read_archived_source", "document_original_files", "evidence_file_reader"}:
        from . import business_evidence_media_service as _business_evidence_media

        return getattr(_business_evidence_media, name)
    if name in {"read_source_file", "read_mail_body", "SourceFileReadError", "IMAGE_EXTENSIONS", "DOCUMENT_EXTENSIONS", "SUPPORTED_EXTENSIONS"}:
        from . import source_file_service
        return getattr(source_file_service, name)
    if name == "MAX_WORKBOOK_BYTES":
        from . import workbook_preview_service as _workbook_preview

        return _workbook_preview.MAX_WORKBOOK_BYTES
    if name == "resolve_live_media_path":
        from . import live_media_resolver as _live_media_resolver

        return _live_media_resolver.resolve_live_media_path
    if name in {"resolve_mail_attachment_path", "find_mail_attachment_files", "find_mail_attachment_file",
                "verify_mail_attachment_content"}:
        from . import mail_attachment_paths

        return getattr(mail_attachment_paths, name)
    if name == "resolve_live_media_path_async":
        from . import live_media_resolver as _live_media_resolver

        return _live_media_resolver.resolve_live_media_path_async
    if name in {
        "browser_image_media_type",
        "load_cached_preview",
        "prepare_browser_preview",
        "store_cached_preview",
    }:
        from . import image_preview_cache_service as _image_preview_cache

        return getattr(_image_preview_cache, name)
    if name == "scanned_page_images":
        from . import office_archive_classification

        return office_archive_classification.scanned_page_images
    if name in {"build_workbook_preview", "load_workbook_sheets"}:
        from . import workbook_preview_service as _workbook_preview

        return getattr(_workbook_preview, name)
    if name in {"refresh_archive_search_index", "search_archived_documents"}:
        from . import archive_search_service as _archive_search

        return getattr(_archive_search, name)
    raise AttributeError(name)


__getattr__.__doc__ = "Lazy media-storage-key surface for customer modules."

__all__ = [
    "office_classification_prompt_source",
    "OWNER_THRESHOLD_DEFAULTS",
    "BusinessEditError",
    "OWNER_AGENT_EDITOR_PREFIX",
    "DatasetSpec",
    "EditDatasetContribution",
    "RowNow",
    "assemble_edit_datasets",
    "create_only_dataset",
    "edit_dataset_specs",
    "edit_field_validators",
    "owner_relay_identity",
    "relay_attribution",
    "run_owner_correction_relay", "VerifiedMessageIds", "resolve_edit_dataset_key",
    "row_key_for",
    "build_workbook_preview",
    "read_source_file",
    "read_mail_body",
    "SourceFileReadError",
    "IMAGE_EXTENSIONS",
    "DOCUMENT_EXTENSIONS",
    "SUPPORTED_EXTENSIONS",
    "load_workbook_sheets",
    "MAX_WORKBOOK_BYTES",
    "browser_image_media_type",
    "prepare_browser_preview",
    "MODULE_ID",
    "load_cached_preview",
    "module_is_enabled",
    "media_delivery_policy",
    "normalize_managed_sales_storage_key",
    "resolve_live_media_path",
    "resolve_live_media_path_async",
    "resolve_mail_attachment_path",
    "find_mail_attachment_files",
    "find_mail_attachment_file",
    "verify_mail_attachment_content",
    "resolve_managed_sales_storage_key",
    "resolve_managed_business_evidence_asset",
    "archived_originals",
    "attached_originals",
    "read_archived_source",
    "document_original_files",
    "read_evidence_file",
    "evidence_file_reader",
    "BusinessEvidenceMediaError",
    "store_cached_preview",
    "OFFICE_SYNC_ATTENTION_ROWS",
    "OFFICE_SYNC_SCOPE",
    "UNREAD_PARTY",
    "name_office_party",
    "statement_wording",
    "office_sync_attention_behavior",
    "office_sync_duty_resolved",
    "FolderInboxTransport",
    "is_ignored_sync_temp_file",
    "match_excluded_office_path",
    "refresh_archive_search_index",
    "search_archived_documents",
]


# Read-only symbols resolvable through "platform.evidence.read"; append on demand, writer functions never enter.
__read_api__: tuple[str, ...] = ("OWNER_THRESHOLD_DEFAULTS",)
