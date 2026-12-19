"""Lazy loading and strict result validation for an optional vault resolver.

A configured resolver is trusted Python code, runs synchronously in the bridge
turn path, and must be fast. This module is imported lazily by the bridge only
when ``BDH_VAULT_RESOLVER`` is configured.
"""

import importlib


class ResolverConfigurationError(ValueError):
    """The configured module:function does not identify a callable."""


class ResolverExecutionError(RuntimeError):
    """The configured callable raised while resolving a vault."""


class ResolverResultError(ValueError):
    """The resolver returned a value outside the documented contract."""


def _load_resolver(spec):
    if not isinstance(spec, str) or not spec or spec != spec.strip() or spec.count(":") != 1:
        raise ResolverConfigurationError(
            "BDH_VAULT_RESOLVER must use the 'package.module:function' format"
        )

    module_name, attribute_name = spec.split(":", 1)
    if (
        not module_name
        or not attribute_name
        or not all(part.isidentifier() for part in module_name.split("."))
        or not attribute_name.isidentifier()
    ):
        raise ResolverConfigurationError(
            "BDH_VAULT_RESOLVER must use the 'package.module:function' format"
        )

    try:
        module = importlib.import_module(module_name)
    except Exception as exc:
        raise ResolverConfigurationError(
            f"cannot import configured resolver module {module_name!r}"
        ) from exc

    try:
        resolver = getattr(module, attribute_name)
    except Exception as exc:
        raise ResolverConfigurationError(
            f"configured resolver attribute {attribute_name!r} is missing"
        ) from exc
    if not callable(resolver):
        raise ResolverConfigurationError(
            f"configured resolver attribute {attribute_name!r} is not callable"
        )
    return resolver


def _validate_result(result):
    if result is None:
        return None
    if not isinstance(result, dict):
        raise ResolverResultError("resolver must return None or a documented result dict")

    keys = set(result)
    if keys == {"vault_id"}:
        vault_id = result["vault_id"]
        if not isinstance(vault_id, str) or not vault_id.strip():
            raise ResolverResultError("resolver selection requires a non-empty string vault_id")
        return {"vault_id": vault_id.strip()}

    if keys == {"vault_id", "error"} and result["vault_id"] is None:
        error = result["error"]
        if not isinstance(error, str) or not error.strip():
            raise ResolverResultError("resolver denial requires a non-empty string error")
        return {"vault_id": None, "error": " ".join(error.split())[:300]}

    raise ResolverResultError("resolver returned an invalid result shape")


def invoke_vault_resolver(spec, context):
    """Load and invoke the configured resolver, then validate its tri-state result.

    ``None`` means no configuration and also represents a resolver abstention;
    the caller distinguishes those cases by checking the configuration first.
    """
    if spec is None:
        return None
    if not isinstance(context, dict):
        raise TypeError("resolver context must be a dict")

    resolver = _load_resolver(spec)
    try:
        result = resolver(dict(context))
    except Exception as exc:
        raise ResolverExecutionError(
            f"configured resolver raised {type(exc).__name__}"
        ) from exc
    return _validate_result(result)