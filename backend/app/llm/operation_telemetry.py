"""Bounded operational metadata and shared query scope; no private payloads."""
from typing import Literal
from sqlalchemy import or_, select, true
from app.db.models.llm_observability import LlmRun
from app.db.models.project import Project

OperationType = Literal[
    "rag_assistant_generation", "diagnostic_generation", "deterministic_metric_answer",
    "semantic_feature_extraction", "legacy_unclassified",
]
OPERATIONS = set(OperationType.__args__)
OUTCOMES = {
    "validated_answer", "validation_fallback", "validation_warning", "provider_fallback",
    "deterministic_answer", "diagnostic_passed", "diagnostic_failed", "diagnostic_response",
    "rejected", "failed", "cancelled",
}
FAILURE_CATEGORIES = {
    "timeout", "provider_limit", "provider_access", "model_unavailable", "network_error",
    "provider_error", "unexpected_response", "admission", "configuration", "cancelled",
    "application_error", "unknown",
}


def operation_predicate(operation_type=None):
    if operation_type is None:
        return true()
    if operation_type not in OPERATIONS:
        raise ValueError("Unsupported operation filter.")
    if operation_type == "legacy_unclassified":
        return or_(LlmRun.operation_type.is_(None), LlmRun.operation_type == operation_type)
    return LlmRun.operation_type == operation_type


def operation_scope(project_id=None, owner_id=None, operation_type=None):
    scope = operation_predicate(operation_type)
    if project_id is not None:
        scope = scope & (LlmRun.project_id == project_id)
    if owner_id is not None:
        owned = select(Project.id).where(Project.owner_user_id == owner_id)
        scope = scope & LlmRun.project_id.in_(owned)
    return scope


def runtime_operation():
    return or_(LlmRun.execution_mode.is_(None), LlmRun.execution_mode == 'runtime')


def outcome_metadata(outcome, *, failure_category=None, validation=None):
    if outcome not in OUTCOMES:
        raise ValueError("Unsupported operation outcome.")
    result = {"outcome_version": "1.0.0", "outcome": outcome}
    if failure_category is not None:
        result["failure_category"] = failure_category if failure_category in FAILURE_CATEGORIES else "unknown"
    if validation is not None:
        result["validation"] = {
            "used_fallback": bool(validation.used_fallback),
            "warning_count": len(validation.warnings),
        }
    return result
