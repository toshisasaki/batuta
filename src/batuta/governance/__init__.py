from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from batuta.governance.audit_log import (
        AuditAttestationRecord,
        GovernanceAuditLog,
        compute_attestation_sha256,
    )
    from batuta.governance.circuit_breaker import (
        BreakerReason,
        CircuitBreakerTrippedError,
        TicketCircuitBreaker,
    )
    from batuta.governance.config import (
        CircuitBreakerConfig,
        ControlServerConfig,
        GovernanceConfig,
        HitlPoliciesConfig,
        NotificationsConfig,
        load_governance_config,
    )
    from batuta.governance.notifications import InterruptAlertRecord, InterruptNotifier
    from batuta.governance.policies import GovernancePolicyEngine

_EXPORTS: dict[str, str] = {
    "AuditAttestationRecord": "batuta.governance.audit_log",
    "GovernanceAuditLog": "batuta.governance.audit_log",
    "compute_attestation_sha256": "batuta.governance.audit_log",
    "BreakerReason": "batuta.governance.circuit_breaker",
    "CircuitBreakerTrippedError": "batuta.governance.circuit_breaker",
    "TicketCircuitBreaker": "batuta.governance.circuit_breaker",
    "CircuitBreakerConfig": "batuta.governance.config",
    "ControlServerConfig": "batuta.governance.config",
    "GovernanceConfig": "batuta.governance.config",
    "HitlPoliciesConfig": "batuta.governance.config",
    "NotificationsConfig": "batuta.governance.config",
    "load_governance_config": "batuta.governance.config",
    "InterruptAlertRecord": "batuta.governance.notifications",
    "InterruptNotifier": "batuta.governance.notifications",
    "GovernancePolicyEngine": "batuta.governance.policies",
}


def __getattr__(name: str) -> Any:
    mod_name = _EXPORTS.get(name)
    if mod_name is not None:
        import importlib

        mod = importlib.import_module(mod_name)
        return getattr(mod, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "AuditAttestationRecord",
    "BreakerReason",
    "CircuitBreakerConfig",
    "CircuitBreakerTrippedError",
    "ControlServerConfig",
    "GovernanceAuditLog",
    "GovernanceConfig",
    "GovernancePolicyEngine",
    "HitlPoliciesConfig",
    "InterruptAlertRecord",
    "InterruptNotifier",
    "NotificationsConfig",
    "TicketCircuitBreaker",
    "compute_attestation_sha256",
    "load_governance_config",
]
