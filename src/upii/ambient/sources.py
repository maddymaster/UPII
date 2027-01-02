"""Source abstraction and consent-gated registry for ambient connectors.

Each ambient connector (email, calendar, etc.) implements :class:`Source` and
must be registered manually before the inbox can enumerate it. Call register_connectors
from cli.py to wire in the real mail and calendar sources.
"""

import abc
import os
import yaml
import logging
from typing import Dict, Any, List, Optional
from upii.core.config import config
from upii.core.concurrency import SafeRunner
from upii.ambient.storage import StagingDB

logger = logging.getLogger("upii.ambient.sources")


class Source(abc.ABC):
    """Abstract Base Class for Ambient Sources."""

    def __init__(self, name: str, description: str):
        self.name = name
        self.description = description
        self.is_running = False
        self.config: Dict[str, Any] = {}
        self.storage = StagingDB()

    @abc.abstractmethod
    def start(self):
        """Start the passive capture loop."""
        pass

    @abc.abstractmethod
    def stop(self):
        """Stop capture."""
        pass

    def configure(self, new_config: Dict[str, Any]):
        """Update configuration."""
        self.config.update(new_config)


class SourceRegistry:
    """Manages lifecycle, consent state, and configuration of ambient sources."""

    _instance = None

    def __new__(cls):
        if cls._instance is None:
            cls._instance = super(SourceRegistry, cls).__new__(cls)
            cls._instance._init()
        return cls._instance

    def _init(self):
        self.sources: Dict[str, Source] = {}
        self.enabled_state: Dict[str, bool] = {}  # Persistent consent state (off by default)
        self.source_configs: Dict[str, Dict[str, Any]] = {}  # Persistent per-source config
        self.config_path = os.path.join(os.path.dirname(config.db_path), "sources.yaml")
        self._load_state()

    def reload(self, config_path: Optional[str] = None):
        """Reload persisted consent and config state from disk."""
        if config_path is not None:
            self.config_path = config_path
        self.enabled_state = {}
        self.source_configs = {}
        self._load_state()
        for name, src in self.sources.items():
            if name in self.source_configs:
                src.configure(self.source_configs[name])

    def register(self, source: Source):
        """Register a source plugin and apply any persisted config."""
        self.sources[source.name] = source
        if source.name in self.source_configs:
            source.configure(self.source_configs[source.name])
        logger.debug(f"Registered source: {source.name}")

    def configure_source(self, name: str, new_config: Dict[str, Any]):
        """Update and persist configuration for a registered source."""
        if name not in self.sources:
            raise ValueError(f"Source {name} not found")
        self.sources[name].configure(new_config)
        stored = dict(self.source_configs.get(name, {}))
        stored.update(self.sources[name].config)
        self.source_configs[name] = stored
        self._save_state()

    def is_enabled(self, name: str) -> bool:
        """Return True if consent is enabled for the named source."""
        return bool(self.enabled_state.get(name, False))

    def _audit(self, name: str, action: str, details: Dict[str, Any]):
        stg = StagingDB()
        stg.init_db()
        self.sources[name].storage = stg
        stg.log_audit(name, action, details)

    def enable(self, name: str):
        """Grant consent, call the source's start hook, attempt to save state and audit the change.

        Unknown names raise ValueError. Save failures are logged.
        """
        if name not in self.sources:
            raise ValueError(f"Source {name} not found")

        self.enabled_state[name] = True
        self.sources[name].start()
        self._save_state()
        self._audit(name, "enable", {"status": "started"})
        logger.info(f"Source enabled: {name}")

    def disable(self, name: str):
        """Revoke consent, call the source's stop hook, attempt to save state and audit the change.

        Unknown names raise ValueError. Save failures are logged.
        """
        if name not in self.sources:
            raise ValueError(f"Source {name} not found")

        self.enabled_state[name] = False
        self.sources[name].stop()
        self._save_state()
        self._audit(name, "disable", {"status": "stopped"})
        logger.info(f"Source disabled: {name}")

    def _load_state(self):
        if os.path.exists(self.config_path):
            try:
                with open(self.config_path, "r") as f:
                    data = yaml.safe_load(f) or {}
                    self.enabled_state = dict(data.get("enabled") or {})
                    self.source_configs = dict(data.get("configs") or {})
            except Exception as e:
                logger.error(f"Failed to load source state: {e}")

    def _save_state(self):
        try:
            parent = os.path.dirname(self.config_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            payload: Dict[str, Any] = {"enabled": self.enabled_state}
            if self.source_configs:
                payload["configs"] = self.source_configs
            with open(self.config_path, "w") as f:
                yaml.dump(payload, f)
        except Exception as e:
            logger.error(f"Failed to save source state: {e}")

    def get_all(self) -> List[Dict]:
        """Return a list of dicts describing every registered source."""
        return [
            {
                "name": s.name,
                "description": s.description,
                "enabled": self.is_enabled(s.name),
                "running": s.is_running,
                "config": dict(self.source_configs.get(s.name, s.config)),
            }
            for s in self.sources.values()
        ]


registry = SourceRegistry()
