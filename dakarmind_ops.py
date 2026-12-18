"""Observation locale de DakarMind.

Greffe facultative : compteurs quotidiens, journaux JSONL, santé et anomalies.
Cette greffe ne contient aucune clé, aucun texte utilisateur et ne fait aucun appel réseau.
"""

import json
import os
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path


VERSION = "1.0.0"


def env_on(name, default="True"):
    return os.getenv(name, default).strip().lower() in ("1", "true", "yes", "on")


def utc_now():
    return datetime.now(timezone.utc)


def utc_day():
    return utc_now().date().isoformat()


def safe_int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


class OpsStore:
    def __init__(self, state_dir, enabled=True, metrics=True, alerts=True):
        self.enabled = enabled
        self.metrics = enabled and metrics
        self.alerts = enabled and alerts
        self.state_dir = Path(state_dir)
        self.state_path = self.state_dir / "dakarmind_ops.json"
        self.log_path = self.state_dir / "dakarmind_ops.jsonl"
        self.max_log_bytes = safe_int(os.getenv("OPS_LOG_MAX_BYTES", "1048576"), 1048576)
        self.lock = threading.RLock()
        self.data = self._load()

    def _load(self):
        try:
            with self.state_path.open("r", encoding="utf-8") as handle:
                value = json.load(handle)
            if isinstance(value, dict):
                return value
        except (FileNotFoundError, OSError, ValueError):
            pass
        return self._empty()

    def _empty(self):
        return {
            "version": VERSION,
            "date": utc_day(),
            "loop": {
                "cycles": 0,
                "errors": 0,
                "silent_cycles": 0,
                "last_cycle_at": None,
                "last_error_at": None,
                "last_cycle_duration_ms": 0,
            },
            "actions": {
                "posts": 0,
                "comments": 0,
                "unverified": 0,
                "follows": 0,
            },
            "llm": {
                "calls": 0,
                "success": 0,
                "failure": 0,
                "latency_ms": 0,
                "providers": {},
            },
        }

    def _reset_if_needed(self):
        if self.data.get("date") != utc_day():
            self.data = self._empty()

    def _save(self):
        if not self.metrics:
            return
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                "w",
                encoding="utf-8",
                dir=str(self.state_dir),
                prefix=".dakarmind_ops.",
                suffix=".tmp",
                delete=False,
            ) as handle:
                json.dump(self.data, handle, ensure_ascii=False)
                handle.flush()
                os.fsync(handle.fileno())
                temp_name = handle.name
            os.replace(temp_name, self.state_path)
        except (OSError, TypeError, ValueError):
            return

    def _write_event(self, event):
        if not self.metrics:
            return
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            with self.log_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n")
                handle.flush()
            if self.log_path.exists() and self.log_path.stat().st_size > max(4096, self.max_log_bytes):
                lines = self.log_path.read_text(encoding="utf-8", errors="replace").splitlines()
                tail = lines[-1000:]
                self.log_path.write_text("\n".join(tail) + "\n", encoding="utf-8")
        except (OSError, UnicodeError):
            return

    @staticmethod
    def _timestamp():
        return utc_now().isoformat()

    @staticmethod
    def _epoch():
        return time.time()

    def heartbeat(self, duration_seconds=0, silent=False):
        if not self.metrics:
            return
        with self.lock:
            self._reset_if_needed()
            loop = self.data.setdefault("loop", {})
            loop["cycles"] = safe_int(loop.get("cycles"), 0) + 1
            loop["last_cycle_at"] = self._timestamp()
            loop["last_cycle_duration_ms"] = max(0, round(duration_seconds * 1000))
            if silent:
                loop["silent_cycles"] = safe_int(loop.get("silent_cycles"), 0) + 1
            self._save()
            self._write_event({
                "event": "loop_cycle",
                "ts": loop["last_cycle_at"],
                "duration_ms": loop["last_cycle_duration_ms"],
                "silent": bool(silent),
            })

    def loop_error(self, error_category="exception"):
        if not self.metrics:
            return
        category = str(error_category or "exception").lower().replace(" ", "_")[:32]
        with self.lock:
            self._reset_if_needed()
            loop = self.data.setdefault("loop", {})
            loop["errors"] = safe_int(loop.get("errors"), 0) + 1
            loop["last_error_at"] = self._timestamp()
            self._save()
            self._write_event({
                "event": "loop_error",
                "ts": loop["last_error_at"],
                "category": category,
            })

    def publication(self, kind, verified=None):
        if not self.metrics:
            return
        if kind not in ("post", "comment", "unverified", "follow"):
            return
        key = "posts" if kind == "post" else ("comments" if kind == "comment" else ("follows" if kind == "follow" else "unverified"))
        with self.lock:
            self._reset_if_needed()
            actions = self.data.setdefault("actions", {})
            actions[key] = safe_int(actions.get(key), 0) + 1
            self._save()
            event = {"event": "publication", "ts": self._timestamp(), "kind": kind}
            if verified is not None:
                event["verified"] = bool(verified)
            self._write_event(event)

    def llm(self, provider, model, task, success, duration_seconds, category=None):
        if not self.metrics:
            return
        provider = str(provider or "unknown").strip().lower()[:24] or "unknown"
        model = str(model or "unknown").strip().lower()[:64] or "unknown"
        task = str(task or "unknown").strip().lower()[:24] or "unknown"
        latency = max(0, round(float(duration_seconds or 0) * 1000))
        with self.lock:
            self._reset_if_needed()
            llm = self.data.setdefault("llm", {"calls": 0, "success": 0, "failure": 0, "latency_ms": 0, "providers": {}})
            llm["calls"] = safe_int(llm.get("calls"), 0) + 1
            llm["latency_ms"] = safe_int(llm.get("latency_ms"), 0) + latency
            llm["success" if success else "failure"] = safe_int(llm.get("success" if success else "failure"), 0) + 1
            providers = llm.setdefault("providers", {})
            item = providers.setdefault(provider, {"calls": 0, "success": 0, "failure": 0, "latency_ms": 0})
            item["calls"] = safe_int(item.get("calls"), 0) + 1
            item["latency_ms"] = safe_int(item.get("latency_ms"), 0) + latency
            item["success" if success else "failure"] = safe_int(item.get("success" if success else "failure"), 0) + 1
            item.setdefault("models", {})
            model_item = item["models"].setdefault(model, {"calls": 0, "success": 0, "failure": 0})
            model_item["calls"] = safe_int(model_item.get("calls"), 0) + 1
            model_item["success" if success else "failure"] = safe_int(model_item.get("success" if success else "failure"), 0) + 1
            self._save()
            event = {
                "event": "llm",
                "ts": self._timestamp(),
                "provider": provider,
                "model": model,
                "task": task,
                "success": bool(success),
                "duration_ms": latency,
            }
            if category:
                event["category"] = str(category)[:32]
            self._write_event(event)

    def collect(self, success):
        if not self.metrics:
            return
        with self.lock:
            self._reset_if_needed()
            collect = self.data.setdefault("collect", {"attempts": 0, "success": 0, "failure": 0})
            collect["attempts"] = safe_int(collect.get("attempts"), 0) + 1
            collect["success" if success else "failure"] = safe_int(collect.get("success" if success else "failure"), 0) + 1
            collect["last_attempt_at"] = self._timestamp()
            self._save()
            self._write_event({"event": "collect", "ts": collect["last_attempt_at"], "success": bool(success)})

    def snapshot(self):
        if not self.metrics:
            return {
                "version": VERSION,
                "enabled": bool(self.enabled),
                "metrics": False,
                "alerts": bool(self.alerts),
                "date": utc_day(),
                "anomalies": [],
            }
        with self.lock:
            self._reset_if_needed()
            loop = self.data.get("loop", {})
            llm = self.data.get("llm", {})
            actions = self.data.get("actions", {})
            anomalies = []
            last_cycle = loop.get("last_cycle_at")
            if last_cycle:
                try:
                    age = utc_now().timestamp() - datetime.fromisoformat(last_cycle).timestamp()
                except (TypeError, ValueError, OverflowError):
                    age = 0
                if age > safe_int(os.getenv("OPS_LOOP_SILENT_SECONDS", "900"), 900):
                    anomalies.append("loop_silent")
            elif loop.get("cycles", 0) == 0:
                anomalies.append("loop_not_started")
            if safe_int(loop.get("errors"), 0) >= safe_int(os.getenv("OPS_LOOP_ERROR_THRESHOLD", "3"), 3):
                anomalies.append("loop_errors_repeated")
            if safe_int(llm.get("failure"), 0) >= safe_int(os.getenv("OPS_LLM_FAILURE_THRESHOLD", "5"), 5):
                anomalies.append("llm_failures_repeated")
            return {
                "version": VERSION,
                "enabled": True,
                "metrics": True,
                "alerts": bool(self.alerts),
                "date": self.data.get("date"),
                "loop": dict(loop),
                "actions": dict(actions),
                "llm": dict(llm),
                "anomalies": anomalies,
            }


def attach(app, store):
    """Ajoute une route locale de santé détaillée."""
    if not store.enabled:
        return
    from flask import jsonify

    @app.route("/plus/ops/health")
    def _ops_health():
        return jsonify(store.snapshot())
