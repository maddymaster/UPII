class UPIIError(Exception):
    """Base class for all UPII exceptions."""
    pass

class IngestionError(UPIIError):
    """Raised when file ingestion fails."""
    pass

class StorageError(UPIIError):
    """Raised when database or vector store operations fail."""
    pass

class ModelError(UPIIError):
    """Raised when local inference fails."""
    pass

class ModelUnavailableError(ModelError):
    """Raised when no answer model replies: Ollama is not running, or the model is not installed.

    The message says what to do. Nothing stands in for the missing answer.
    """
    pass
