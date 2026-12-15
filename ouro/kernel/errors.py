from typing import Literal


class OuroError(Exception):
    """Base error for OURO runtime failures."""


class ConfigError(OuroError):
    """Configuration is missing or invalid."""


class CredentialError(OuroError):
    """A credential is missing or unusable."""


class PersistenceError(OuroError):
    """Local persistence failed."""


class InvalidConfigDataError(ConfigError, PersistenceError):
    """Saved configuration cannot satisfy the current contract and needs recovery."""


class UnsupportedDataVersionError(PersistenceError):
    """Persisted data uses a format this build does not support."""


class SessionNotFoundError(OuroError):
    """A requested canonical session does not exist."""


class ResourceError(OuroError):
    """A resource operation could not preserve its public contract."""


class ResourceInUseError(ResourceError):
    """A resource reference cannot be removed while canonical messages use it."""


class MediaCapacityError(OuroError):
    """Required media cannot fit in a request without dropping pending input."""


class CompactionError(OuroError):
    """Context compaction could not produce and activate a valid summary."""


class ContextOverflowError(CompactionError):
    """A context remains over its hard input budget after compaction."""


class ContextBlockedError(ContextOverflowError):
    """A run reached a durable boundary but cannot safely build another model context."""


class SkillManagementError(OuroError):
    """An Agent Skill management operation was invalid or unsafe."""


SkillActivationErrorCode = Literal[
    "unknown_skill",
    "ambiguous_skill",
    "disabled_skill",
    "unloadable_skill",
]


class SkillActivationError(OuroError):
    """A user-selected Agent Skill could not become canonical Run input."""

    def __init__(self, code: SkillActivationErrorCode, skill_name: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.skill_name = skill_name


class ConflictError(ValueError):
    """The accepted input conflicts with the current business state."""


class TreeMembershipChanged(ConflictError):
    """The session tree differs from the member list confirmed by the caller."""


class MissingRecordError(KeyError):
    """The requested business identity does not exist."""


class InvalidBundleError(ValueError):
    """A session archive is incomplete or internally inconsistent."""


class PluginPackageError(ValueError):
    """A package cannot be installed or activated with the supplied inputs."""


class UnknownToolOutcome(Exception):
    """Execution started, but its result could not be observed."""


class ToolNotDispatched(ValueError):
    """The adapter can prove that the operation was never sent."""


class ToolResultContractError(ValueError):
    """The handler returned no valid result for the requested operation."""
