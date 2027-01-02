"""Shared configuration for the UPII engine.

Loaded from ``.upii_config.yaml`` (or defaults) on import so callers can
access :data:`config` directly without a separate init step.  Exposed fields
include path, chunking, model/RAG, and fusion-rank weights; overrides are
applied by environment variables at load time.
"""

import os
from pathlib import Path
from dataclasses import dataclass, fields
import yaml


@dataclass
class Config:
    """Engine settings loaded from a YAML file or environment variables.

    Every field is a mutable attribute after construction; callers that need
    a per-call override can set the attribute on the returned instance before
    passing it along.  ``load()`` applies ``UPII_LLM_PROVIDER`` and
    ``UPII_RAG_MIN_SIMILARITY`` environment variables on top of the YAML values.
    """

    db_path: str = "upii.db"
    vector_store_path: str = "upii_vectors"
    chunk_size: int = 1000
    chunk_overlap: int = 200
    # Identity (used for self-authored style filtering & signatures)
    user_name: str = "Maddy"
    # Display only: the product name the overlay shows on its answer line. The package and
    # the CLI stay `upii`; `upii ask` and the API do not use it.
    display_brand: str = "Smritium"
    # LLM & RAG
    llm_model: str = "llama3.2" # Default to fast model
    # Which model answers: "local" (Ollama on this machine) or "remote" (Gemini).
    # Remote is used ONLY when set here (or via UPII_LLM_PROVIDER); a GEMINI_API_KEY
    # on its own never switches answers to the cloud.
    llm_provider: str = "local"
    embedding_model: str = "all-MiniLM-L6-v2"
    # Answer paths (ask, MCP, overlay, HTTP /ask) only use chunks whose absolute
    # cosine similarity to the question is at least this; if none pass, the answer is
    # "not found" and no model is called. It is a conservative pre-filter for clearly
    # unrelated questions: on the demo data, relevant and unrelated questions overlap
    # between ~0.20 and ~0.25, so that grey zone is left to the model's NOT_FOUND
    # flag. 0.20 keeps every scripted demo question (lowest 0.263) and every labelled
    # eval query (lowest 0.315); `python eval/run_abstention_eval.py` checks both.
    # Search and the retrieval eval ignore it.
    rag_min_similarity: float = 0.20
    rag_max_chunks: int = 5

    # --- v2 fusion ranking -------------------------------------------------
    # The rehydrator scores every candidate chunk on three signals, each
    # normalised to [0,1], then combines them as a weighted sum:
    #   fused = w_semantic*semantic + w_temporal*temporal + w_relational*relational
    # Semantic dominates; temporal/relational are re-ranking boosts. Tuned on the
    # eval set in eval/ (Recall@10 >= 0.85). Override per-call via `upii ask` flags.
    fusion_weight_semantic: float = 1.0
    fusion_weight_temporal: float = 0.10
    # Relational enabled at 0.15 (D-1): IDF-weighted multi-entity accumulation with a
    # >15% corpus-frequency stop-entity guard. The dev-split grid of the fusion
    # benchmark selects 0.35. 0.15 is the largest grid value that leaves the original
    # 12-query retrieval eval unregressed (0.20 and above drop its Recall@1 from 0.833
    # to 0.750). The pull request reports results at both settings.
    fusion_weight_relational: float = 0.15
    # Recency / calendar-proximity half-life in days: a chunk/event this old
    # contributes half of a fresh one to the temporal signal.
    temporal_halflife_days: float = 30.0

    def fusion_weights(self) -> dict:
        """Current fusion weights as a ``{signal: weight}`` dict."""
        return {
            "semantic": self.fusion_weight_semantic,
            "temporal": self.fusion_weight_temporal,
            "relational": self.fusion_weight_relational,
        }

    # Gemini Settings
    # Prefer the GEMINI_API_KEY env var; fall back to the hardcoded demo key.
    # Renew an expired key at https://aistudio.google.com/apikey
    gemini_api_key: str = os.environ.get("GEMINI_API_KEY", "")
    gemini_model: str = "gemini-2.5-flash"

    
    # v1.0 Ambient Settings
    staging_db_path: str = "staging.db"

    @classmethod
    def load(cls, config_path: str = ".upii_config.yaml") -> "Config":
        if os.path.exists(config_path):
            with open(config_path, "r") as f:
                data = yaml.safe_load(f) or {}
            # Tolerate keys this dataclass doesn't know about (e.g. an `mcp:` block
            # a user adds per docs/mcp_setup.md) rather than crashing startup with a
            # TypeError. MCP settings have their own loader (upii.mcp.config).
            known = {f.name for f in fields(cls)}
            cfg = cls(**{k: v for k, v in data.items() if k in known})
        else:
            cfg = cls()
        env_provider = os.environ.get("UPII_LLM_PROVIDER", "").strip()
        if env_provider:
            cfg.llm_provider = env_provider
        env_min_sim = os.environ.get("UPII_RAG_MIN_SIMILARITY", "").strip()
        if env_min_sim:
            try:
                val = float(env_min_sim)
                if 0.0 <= val <= 1.0:
                    cfg.rag_min_similarity = val
            except ValueError:
                pass
        return cfg

config = Config.load()
