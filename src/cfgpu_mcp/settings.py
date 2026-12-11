"""Central configuration for cfgpu-mcp.

All non-secret configuration lives in ``config.yaml`` — it is the single source,
so each field has exactly one place to be set. The only values read from the
environment are the secret ``CFGPU_API_TOKEN`` and ``CFGPU_CONFIG`` /
``CFGPU_DOTENV`` (which point at the config and .env files themselves). The DB
URL can still come from the environment via the ``$VAR`` form on ``task_db.url``.

Precedence:  config.yaml  >  built-in defaults.

A missing config file is fine — everything falls back to defaults so stdio works
zero-config.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)

_DEFAULT_BASE_URL = "https://www.cfgpu.com/userapi/v1"
_DEFAULT_TASK_DB_URL = "sqlite:///~/.cfgpu/tasks.db"


@dataclass
class HttpSettings:
    host: str = "0.0.0.0"
    port: int = 8080
    stateless: bool = True


@dataclass
class DispatchSettings:
    """How submissions run inside a long-lived server (``dispatch:``; streamable-http only).

    ``background`` lets a sync model's ``generate_*(wait=False)`` return as soon as its
    row is ``dispatching`` while the POST runs on (sync-model-to-async.md). ``sweep`` runs
    the stale-row sweeper (``task_sweeper.py``), which converges rows whose dispatch died
    with its process; it never resends anything. ``drain_seconds`` is how long shutdown
    waits for in-flight dispatches to write their rows before cancelling them.
    """

    background: bool = True
    sweep: bool = True
    sweep_interval: float = 30.0
    #: Extra seconds past (request ceiling + write-back margin) before a ``dispatching``
    #: row is declared lost — slack for clock skew between instances sharing the store.
    sweep_margin: float = 60.0
    #: A ``submitting`` row is milliseconds from ``dispatching``; this old, it never will be.
    submitting_after: float = 60.0
    drain_seconds: float = 30.0


@dataclass
class PublicHttpSettings:
    """Where template covers are publicly reachable (``public_http``).

    This process no longer serves covers: the public read-only ``/covers/`` service lives in
    cfdream-file-server (its ``template_covers`` mount points at ``templates/covers``).
    ``public_base_url`` is all the MCP process needs — it turns a record's cover path
    (``covers/<id>/<version>.<ext>``) into a URL; left unset, no cover is returned at all
    rather than a link that resolves nowhere.
    """

    #: Externally reachable base whose ``/covers/`` reaches cfdream-file-server, e.g.
    #: ``https://assets.example.com``; no trailing slash needed.
    public_base_url: str | None = None


#: Keys of the former in-process cover service, now configured in cfdream-file-server.
#: Accepted and ignored (with a warning) so an existing config.yaml keeps loading.
_MOVED_PUBLIC_HTTP_KEYS = frozenset({"host", "port", "covers_dir", "cache_max_age", "skill_roots", "skill_rescan_interval"})


#: The built-in provider — the CFGPU API itself. Models that declare no
#: ``provider:`` belong to it, which is every model that predates this field.
DEFAULT_PROVIDER = "cfgpu"


@dataclass
class ProviderSettings:
    """One upstream API this server can talk to.

    Everything before this existed spoke to exactly one upstream (``cfgpu``),
    whose settings live at the top level of ``Settings`` and are mirrored into a
    synthesized provider entry by :func:`load_settings`. Extra providers are
    declared under ``providers:`` in config.yaml and exist so a model can be
    served by something else — the first is ``comfy``, a co-located gateway
    wrapping local ComfyUI weights.

    ``token_env`` is the *only* place a non-cfgpu provider's credential may come
    from. It is deliberately not the request ContextVar and deliberately not
    ``CFGPU_API_TOKEN``: see ``use_request_token`` on CFGPUClient.
    """

    name: str
    base_url: str
    auth_scheme: str = "bearer"        # "bearer" → `Bearer <t>`; "raw" → bare `<t>`
    token_env: str = "CFGPU_API_TOKEN"
    http_timeout: float | None = None  # None → inherit the top-level cfgpu_api value
    connect_timeout: float | None = None


@dataclass
class Settings:
    transport: str = "stdio"  # "stdio" | "streamable-http"
    http: HttpSettings = field(default_factory=HttpSettings)
    public_http: PublicHttpSettings = field(default_factory=PublicHttpSettings)
    dispatch: DispatchSettings = field(default_factory=DispatchSettings)
    base_url: str = _DEFAULT_BASE_URL
    http_timeout: float = 120.0
    connect_timeout: float = 10.0
    task_db_url: str = _DEFAULT_TASK_DB_URL
    task_db_pool_min: int = 1   # Postgres connection pool (ignored by SQLite)
    task_db_pool_max: int = 10
    #: Models to keep out of this deployment. None / [] = load every model.
    #: A blacklist rather than a whitelist because the fleet grows and a config
    #: that names what to *drop* stays correct when a model is added; a whitelist
    #: silently hides every new model until someone remembers to extend it.
    disabled_models: list[str] | None = None
    #: MCP tools to leave unregistered. None / [] = expose the whole surface.
    disabled_tools: list[str] | None = None
    #: Keyed by provider name; always contains DEFAULT_PROVIDER.
    providers: dict[str, ProviderSettings] = field(default_factory=dict)


def _config_path() -> Path | None:
    """Locate config.yaml: CFGPU_CONFIG env, else ./config.yaml. None if absent."""
    raw = os.getenv("CFGPU_CONFIG")
    if raw:
        return Path(raw).expanduser()
    default = Path.cwd() / "config.yaml"
    return default if default.exists() else None


def _expand_env(value: str) -> str:
    """Expand a leading ``$VAR`` / ``${VAR}`` reference to its environment value.

    Lets config.yaml keep the DB URL (which carries a password) out of the file:
    ``url: $DATABASE_URL`` resolves to the env var at load time. Raises if the
    referenced variable is unset, so a typo fails loudly instead of handing the
    literal ``"$DATABASE_URL"`` to the DB driver.
    """
    if not isinstance(value, str):
        return value
    name = None
    if value.startswith("${") and value.endswith("}"):
        name = value[2:-1]
    elif value.startswith("$"):
        name = value[1:]
    if name is None:
        return value
    resolved = os.getenv(name)
    if resolved is None:
        raise ValueError(f"task_db.url references ${name}, but that environment variable is not set")
    return resolved


def parse_positive_float(raw: str | None, fallback: float) -> float:
    """Parse a positive float; fall back on missing/invalid. Shared by client._env_float."""
    if not raw:
        return fallback
    try:
        val = float(raw)
        return val if val > 0 else fallback
    except ValueError:
        return fallback


def _load_dotenv() -> None:
    """Load a local ``.env`` into the process environment, if present.

    Lets secrets (CFGPU_API_TOKEN, the DB URL referenced by ``$DATABASE_URL``)
    live in a gitignored ``.env`` instead of being exported by hand each run.
    ``override=False`` keeps the real environment authoritative, so an explicitly
    exported var still wins over ``.env`` — matching our precedence (env > yaml).
    A missing python-dotenv degrades silently: ``.env`` is a convenience, not a
    requirement, and stdio must still work zero-config.
    """
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    path = Path(os.getenv("CFGPU_DOTENV", ".env")).expanduser()
    if path.exists():
        load_dotenv(path, override=False)


def _parse_name_list(raw: object, key: str) -> list[str] | None:
    """Normalize a ``disabled_*`` config entry to a list of names, or None.

    ``[]`` / ``null`` (the shape a key left with no entries takes) both mean
    "nothing is disabled" and collapse to None. A bare scalar is tolerated —
    forgetting YAML list syntax for a single entry is the common slip and reading
    it as a one-item list is unambiguous. Anything else fails at load time.
    """
    if isinstance(raw, str):
        raw = [raw]
    elif raw is not None and not isinstance(raw, list):
        raise ValueError(f"{key} must be a string or list, got {type(raw).__name__}")
    if not raw:
        return None
    return [str(item).strip() for item in raw if str(item).strip()] or None


def _reject_enabled_models(data: dict) -> None:
    """Fail on the removed ``enabled_models`` whitelist instead of ignoring it.

    It was replaced by ``disabled_models``, whose meaning is *inverted*. Silently
    ignoring a leftover whitelist would load the models it was written to exclude
    — the opposite of the operator's intent, and invisible until something routes
    to a model that was supposed to be off. An empty/null leftover key excluded
    nothing anyway, so it only warns: no deployment breaks on the upgrade.
    """
    if "enabled_models" not in data:
        return
    message = (
        "config.yaml 的 enabled_models 已被 disabled_models 取代，含义相反："
        "现在列出的是要**排除**的模型，省略 / 留空 = 全量加载。"
    )
    if data.get("enabled_models"):
        raise ValueError(
            f"{message} 请把 {data['enabled_models']!r} 改写为要禁用的模型列表，或直接删除该字段。"
        )
    logger.warning("%s 该字段当前为空，可直接删除。", message)


def load_settings() -> Settings:
    """Build Settings from defaults < config.yaml < environment overrides."""
    _load_dotenv()
    s = Settings()

    path = _config_path()
    if path and path.exists():
        data = yaml.safe_load(path.read_text()) or {}
        s.transport = data.get("transport", s.transport)

        for key, value in (data.get("http") or {}).items():
            if hasattr(s.http, key):
                setattr(s.http, key, value)

        public_http = dict(data.get("public_http") or {})
        moved = sorted(_MOVED_PUBLIC_HTTP_KEYS & set(public_http))
        if moved:
            logger.warning("public_http %s ignored: the cover service moved to cfdream-file-server (PUBLIC_MOUNTS_FILE)", moved)
            for key in moved:
                del public_http[key]
        unknown = set(public_http) - set(PublicHttpSettings.__dataclass_fields__)
        if unknown:
            raise ValueError(f"public_http has unknown keys: {sorted(unknown)}")
        for key, value in public_http.items():
            setattr(s.public_http, key, value)

        dispatch = data.get("dispatch") or {}
        unknown = set(dispatch) - set(DispatchSettings.__dataclass_fields__)
        if unknown:
            raise ValueError(f"dispatch has unknown keys: {sorted(unknown)}")
        for key, value in dispatch.items():
            default = getattr(s.dispatch, key)
            if isinstance(default, bool):
                if not isinstance(value, bool):
                    raise ValueError(f"dispatch.{key} must be true or false, got {value!r}")
                setattr(s.dispatch, key, value)
            else:
                setattr(s.dispatch, key, parse_positive_float(str(value), default))

        api = data.get("cfgpu_api") or {}
        s.base_url = api.get("base_url", s.base_url)
        # Route through parse_positive_float so a non-positive yaml value (e.g. 0)
        # falls back to the default instead of being silently dropped downstream.
        if "http_timeout" in api:
            s.http_timeout = parse_positive_float(str(api["http_timeout"]), s.http_timeout)
        if "connect_timeout" in api:
            s.connect_timeout = parse_positive_float(str(api["connect_timeout"]), s.connect_timeout)

        task_db = data.get("task_db") or {}
        s.task_db_url = _expand_env(task_db.get("url", s.task_db_url))
        s.task_db_pool_min = int(task_db.get("pool_min", s.task_db_pool_min))
        s.task_db_pool_max = int(task_db.get("pool_max", s.task_db_pool_max))

        s.providers = _parse_providers(data.get("providers") or {})

        _reject_enabled_models(data)
        s.disabled_models = _parse_name_list(data.get("disabled_models"), "disabled_models")
        s.disabled_tools = _parse_name_list(data.get("disabled_tools"), "disabled_tools")

    # The cfgpu provider is synthesized from the top-level cfgpu_api settings
    # rather than declared under `providers:`. Those fields predate providers and
    # remain the documented way to configure the CFGPU API, so having them mirror
    # into a provider entry keeps one place to set them; declaring `providers:
    # cfgpu:` explicitly is allowed and wins.
    s.providers.setdefault(
        DEFAULT_PROVIDER,
        ProviderSettings(
            name=DEFAULT_PROVIDER,
            base_url=s.base_url,
            auth_scheme="bearer",
            token_env="CFGPU_API_TOKEN",
            http_timeout=s.http_timeout,
            connect_timeout=s.connect_timeout,
        ),
    )

    # config.yaml is the single source for these fields — no env overrides, so
    # there is exactly one place to set them. The secret CFGPU_API_TOKEN stays in
    # the environment (never in config), and the DB URL can still be pulled from
    # the environment via the `$VAR` form on task_db.url (see _expand_env).
    return s


def _parse_providers(raw: object) -> dict[str, ProviderSettings]:
    """Parse the ``providers:`` mapping. Unknown keys are rejected, not ignored.

    A typo in ``token_env`` silently degrades into "provider has no credential",
    which surfaces as a 401 from the upstream — a long way from its cause. Since
    this block is hand-written and short, failing at load time is cheap.
    """
    if not isinstance(raw, dict):
        raise ValueError(f"providers must be a mapping, got {type(raw).__name__}")

    out: dict[str, ProviderSettings] = {}
    for name, cfg in raw.items():
        if not isinstance(cfg, dict):
            raise ValueError(f"providers.{name} must be a mapping, got {type(cfg).__name__}")
        unknown = set(cfg) - {"base_url", "auth_scheme", "token_env", "http_timeout", "connect_timeout"}
        if unknown:
            raise ValueError(f"providers.{name} has unknown keys: {sorted(unknown)}")
        base_url = cfg.get("base_url")
        if not base_url:
            raise ValueError(f"providers.{name}.base_url is required")
        auth_scheme = str(cfg.get("auth_scheme", "bearer")).lower()
        if auth_scheme not in ("bearer", "raw"):
            raise ValueError(
                f"providers.{name}.auth_scheme must be 'bearer' or 'raw', got {auth_scheme!r}"
            )
        token_env = cfg.get("token_env") or "CFGPU_API_TOKEN"
        if name != DEFAULT_PROVIDER and token_env == "CFGPU_API_TOKEN":
            # Pointing a third-party provider at the CFGPU token would ship the
            # user-facing CFGPU credential to a host that is not CFGPU. Nothing
            # downstream can detect that, so refuse it here.
            raise ValueError(
                f"providers.{name}.token_env must not be CFGPU_API_TOKEN — a non-cfgpu "
                f"provider must have its own credential, never the CFGPU one"
            )
        out[name] = ProviderSettings(
            name=name,
            base_url=str(base_url),
            auth_scheme=auth_scheme,
            token_env=str(token_env),
            http_timeout=(
                parse_positive_float(str(cfg["http_timeout"]), 120.0)
                if "http_timeout" in cfg else None
            ),
            connect_timeout=(
                parse_positive_float(str(cfg["connect_timeout"]), 10.0)
                if "connect_timeout" in cfg else None
            ),
        )
    return out
