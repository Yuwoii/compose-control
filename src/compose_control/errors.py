from collections.abc import Iterable


class ConfigError(Exception):
    """The program cannot start. Each problem is one line for the operator and contains no secret."""

    def __init__(self, problems: Iterable[str]) -> None:
        self.problems = list(problems)
        super().__init__("; ".join(self.problems))


class ServiceError(Exception):
    """An adapter could not do what was asked. The text is sent to the client."""

    status_code = 409


class BackendDenied(ServiceError):
    """The socket proxy or Kubernetes RBAC rejected the call."""

    status_code = 502


class BackendUnavailable(ServiceError):
    """The backend cannot be reached, so asking it about another service is pointless."""

    status_code = 503


class IntegrationError(Exception):
    """AdGuard Home failed. The text is sent to the client."""
