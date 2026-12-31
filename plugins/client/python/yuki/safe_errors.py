"""Which words of a Host's or of yuki-core's error may be printed.

A parse error quotes the file it reads and a refusal may repeat what was submitted, so nothing is passed on
because it looks harmless: only the codes and sentences known to be fixed text are.
"""

from __future__ import annotations

import re

# The codes of the Host's HTTP refusals.
HTTP_CODES = frozenset(
    "unauthenticated forbidden not_found state_mismatch version_conflict request_conflict precondition_failed"
    " binding_ambiguous observe_only unavailable validation_error".split()
)
# The codes of yuki-core's operations and of its commands on files.
CODES = HTTP_CODES | frozenset(
    # control
    "command_secrets_unavailable configuration_not_writable configuration_unavailable control_unavailable"
    " character_unavailable invalid_character invalid_command_body invalid_control_record"
    " invalid_control_principal invalid_control_receipt missing_request observation_changed"
    " observation_unavailable operator_configuration_unavailable original_soul_operation_pending"
    " original_soul_operation_unavailable original_soul_unavailable revision_exhausted soul_document_invalid"
    " soul_document_too_large soul_unavailable unsupported_control_method"
    # memory
    " duplicate_fact duplicate_facts duplicate_member duplicate_topic empty_facts empty_reason empty_text"
    " empty_topic inactive_member lock_changed merged_person no_index_row no_members not_in_run not_offered"
    " owner_changed owner_gone owner_invalid pool_changed resident_set_locked_by_owner revision_changed"
    " signature_changed too_many too_many_members unavailable_fact unknown_person unknown_space"
    " unknown_version"
    # models, and their import
    " application_active destination_changed destination_exists_use_original_resume destination_unconfirmed"
    " duplicate_legacy_override effective_parameters_changed embedding_credential_unavailable"
    " embedding_policy_unavailable import_intent_changed import_source_changed"
    " independent_search_policy_unavailable invalid_database_snapshot invalid_dotenv invalid_dotenv_name"
    " invalid_environment_capture invalid_import_intent invalid_legacy_boolean invalid_legacy_model"
    " invalid_legacy_number invalid_legacy_override invalid_legacy_parameter invalid_legacy_setting_type"
    " invalid_profile invalid_profiles invalid_restart_override invalid_source_lock invalid_source_path"
    " invalid_thinking_mode legacy_changed legacy_retirement_unconfirmed main_profile_unavailable"
    " model_profile_catalog_unavailable model_profile_route_unavailable"
    " original_profile_credentials_unavailable original_profile_unavailable profile_environment_unavailable"
    " profile_service_unavailable provider_credential_unavailable route_missing"
    " saved_effective_parameters_changed saved_route_missing scoped_model_overrides"
    " search_profile_capability_unavailable search_profile_unavailable source_database_changed"
    " source_profile_missing source_revision_changed stopped_copy_required"
    " unsupported_dotenv_interpolation unsupported_dotenv_quotes unsupported_dotenv_syntax"
    " unsupported_embedding_document_template unsupported_legacy_schema"
    " unsupported_legacy_vision_provider unsupported_model_task unsupported_profile_feature".split()
)
SENTENCES = frozenset(
    {
        "OneBot access token missing",
        "SELF principles are written by the owner only",
        "SnowLuma password is too short",
        "SnowLuma settings changed during update",
        "an episode title needs text",
        "arguments on standard input are too long",
        "bundled gateway requires a dedicated config/onebot.json",
        "database missing; use init/migrate",
        "deployment changed while preparing gateway",
        "duplicate fact IDs",
        "gateway randomness unavailable",
        "hybrid memory requires [memory.embedding]; configure it or explicitly select lexical-only",
        "image required",
        "invalid SnowLuma clients",
        "invalid SnowLuma config",
        "invalid SnowLuma image",
        "invalid SnowLuma networks",
        "invalid SnowLuma owner",
        "invalid SnowLuma port",
        "invalid SnowLuma root",
        "invalid character name",
        "invalid config name",
        "invalid reverse WS URL",
        "lexical-only memory cannot enable an embedding route",
        "private entry without a person",
        "unknown entry",
        "unsupported configuration format",
        "writer stopped",
        "writer unavailable",
    }
)
# Sentences that vary only in their numbers, or by the library's version.
NUMBERED = re.compile(
    r"at most \d+ facts per owner"
    r"|fact \d+ is no active episode"
    r"|facts not eligible for this owner: \d+(,\d+)*"
    r"|not_offered: \d+"
    r"|no rows returned by a query( that expected to return at least one row)?"
)
# The operating system's own words, as Rust prints them.
SYSTEM = re.compile(r"[A-Z][A-Za-z ]{2,60} \(os error \d{1,5}\)")
FACTS = re.compile(r"\[(\d+(, \d+)*)?\]")
OWNER = re.compile(r"(space|private):[A-Za-z0-9:_-]{1,128}|self")
WRITER = "data directory writer unavailable"
HIDDEN = "原因不在可公开的列表里，没有显示"


def core_text(text: str) -> str | None:
    """An error of yuki-core as far as it may be printed, or None."""
    if text in CODES or text in SENTENCES or NUMBERED.fullmatch(text) or SYSTEM.fullmatch(text):
        return text
    code, found, detail = text.partition(": ")
    if code == WRITER:
        return code
    if not found or code not in CODES:
        return None
    # Only what the commands read back: the facts, or the owner, of a refusal.
    return text if FACTS.fullmatch(detail) or OWNER.fullmatch(detail) else code
