"""Domain errors used by KYC and screening providers."""


class KYCProcessingError(Exception):
    """Verification could not be completed."""


class KYCNotFoundError(KYCProcessingError):
    """The subject or record does not exist."""


class KYCAlreadyCompletedError(KYCProcessingError):
    """A submission already exists."""


class ComplianceCheckError(KYCProcessingError):
    """Provider evidence was missing or invalid."""


class BiometricVerificationError(KYCProcessingError):
    """Biometric evidence could not be validated."""
