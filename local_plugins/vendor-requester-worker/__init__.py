"""Hermes plugin entry point for a protected, explicitly configured worker."""
from hermes_requester.bootstrap import TrustedWorkerStartup, build_native_worker
from hermes_requester.startup import load_protected_startup
from hermes_requester.relay import RELAY_FILE, load_protected_relay
import os
import hashlib
import json
import tempfile
from pathlib import Path


_startup = None
_integration = None


def _publish_ready(role):
    """Publish only after native platform/worker registration has succeeded."""
    home = Path(os.environ["HERMES_HOME"]).resolve(strict=True)
    startup = home / (RELAY_FILE if role == "relay" else "requester-worker-startup.json")
    value = {"schema": "hermes.requester.bootstrap-ready/v1", "pid": os.getpid(),
             "home": str(home), "role": role,
             "release": str(Path(__file__).resolve().parents[2]),
             "startup_sha256": hashlib.sha256(startup.read_bytes()).hexdigest(),
             "plugin_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
    descriptor, temporary = tempfile.mkstemp(prefix=".requester-bootstrap-", dir=home)
    try:
        with os.fdopen(descriptor, "w") as handle:
            json.dump(value, handle, sort_keys=True); handle.write("\n")
            handle.flush(); os.fsync(handle.fileno())
        os.replace(temporary, home / "requester-bootstrap-state.json")
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def configure(startup):
    """Called once by protected service startup before PluginManager.register."""
    global _startup
    if type(startup) is not TrustedWorkerStartup or _startup is not None:
        raise RuntimeError("requester_trusted_startup_configuration_required")
    _startup = startup


def register(ctx):
    global _startup, _integration
    if _integration is not None:
        raise RuntimeError("requester_trusted_startup_configuration_required")
    if _startup is None:
        home = Path(os.environ.get("HERMES_HOME", "."))
        if (home / RELAY_FILE).exists():
            if (home / "requester-worker-startup.json").exists():
                raise RuntimeError("requester_startup_role_ambiguous")
            _integration = load_protected_relay(home / RELAY_FILE)
            _integration.register(ctx)
            _publish_ready("relay")
            return
        _startup = load_protected_startup()
    _integration = build_native_worker(_startup)
    _integration.register(ctx)
    _publish_ready("worker")
