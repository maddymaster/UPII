import os
import sys
import threading
from typing import List, Optional

from upii.analysis.model_cache import model_is_cached  # noqa: F401
from upii.core.config import config


def prefer_offline_if_cached(model_name: Optional[str] = None) -> bool:
    """Set HF_HUB_OFFLINE / TRANSFORMERS_OFFLINE when the embedding model is cached,
    so loading it never waits on a Hugging Face metadata check (demos, no Wi-Fi).

    An explicit value of either variable always wins (``HF_HUB_OFFLINE=0`` turns the
    check back on, e.g. to pull a model update). Returns True if offline was set.
    """
    if "HF_HUB_OFFLINE" in os.environ or "TRANSFORMERS_OFFLINE" in os.environ:
        return False
    if not model_is_cached(model_name or getattr(config, "embedding_model", "all-MiniLM-L6-v2")):
        return False
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    # huggingface_hub reads the variable once, at import; if something imported it
    # first, update the constant it already computed.
    constants = sys.modules.get("huggingface_hub.constants")
    if constants is not None:
        constants.HF_HUB_OFFLINE = True
    return True


# Must run before sentence_transformers (and with it huggingface_hub) is imported.
prefer_offline_if_cached()

from sentence_transformers import SentenceTransformer  # noqa: E402


class Embedder:
    _instance = None
    _named = (None, None)  # a loaded model and the setting it was loaded under
    _lock = threading.RLock()

    @classmethod
    def get_instance(cls):
        return cls._loaded()[0]

    @classmethod
    def _loaded(cls):
        """The loaded model and its name. It stays loaded when the setting changes."""
        with cls._lock:
            model_name = getattr(config, 'embedding_model', 'all-MiniLM-L6-v2')
            if cls._instance is None:
                # Suppress tqdm progress bars during model loading and encoding.
                from transformers.utils.logging import disable_progress_bar  # noqa: E402
                disable_progress_bar()
                import logging  # noqa: E402
                logging.getLogger("sentence_transformers").setLevel(logging.WARNING)
                cls._instance = SentenceTransformer(model_name)
            if cls._named[0] is not cls._instance:
                cls._named = (cls._instance, model_name)
            return cls._named

    def bound(self) -> "BoundEmbedder":
        """An embedder that keeps the model loaded now, whatever is loaded or set later."""
        return BoundEmbedder(*self._loaded())

    def embed(self, texts: List[str], batch_size: int = 32) -> List[List[float]]:
        return self.bound().embed(texts, batch_size)


class BoundEmbedder:
    """One loaded model together with its name."""

    def __init__(self, model, model_name: str):
        self._model, self.model_name = model, model_name

    def embed(self, texts: List[str], batch_size: int = 32) -> List[List[float]]:
        embeddings = self._model.encode(texts, batch_size=batch_size, show_progress_bar=False)
        return embeddings.tolist()
