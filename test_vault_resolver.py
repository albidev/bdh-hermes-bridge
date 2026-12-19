"""Unit tests for the optional, standard-library vault resolver loader."""

import sys
import types
import uuid

import pytest

from vault_resolver_loader import (
    ResolverConfigurationError,
    ResolverExecutionError,
    ResolverResultError,
    invoke_vault_resolver,
)


def _module_with_resolver(monkeypatch, resolve, *, name=None):
    name = name or f"resolver_test_{uuid.uuid4().hex}"
    module = types.ModuleType(name)
    setattr(module, "resolve", resolve)
    monkeypatch.setitem(sys.modules, name, module)
    return f"{name}:resolve"


def test_unset_configuration_abstains_without_importing_external_module():
    module_name = f"resolver_not_imported_{uuid.uuid4().hex}"

    assert invoke_vault_resolver(None, {"operation": "scope"}) is None
    assert module_name not in sys.modules


@pytest.mark.parametrize(
    "spec", ["", "   ", "missing-colon", ":resolve", "module:", "module:a:b", 42]
)
def test_malformed_spec_is_a_configuration_error(spec):
    with pytest.raises(ResolverConfigurationError):
        invoke_vault_resolver(spec, {})


def test_missing_module_is_a_configuration_error():
    with pytest.raises(ResolverConfigurationError):
        invoke_vault_resolver(f"resolver_missing_{uuid.uuid4().hex}:resolve", {})


def test_missing_attribute_is_a_configuration_error(monkeypatch):
    name = f"resolver_without_attribute_{uuid.uuid4().hex}"
    monkeypatch.setitem(sys.modules, name, types.ModuleType(name))

    with pytest.raises(ResolverConfigurationError):
        invoke_vault_resolver(f"{name}:resolve", {})


def test_non_callable_attribute_is_a_configuration_error(monkeypatch):
    name = f"resolver_non_callable_{uuid.uuid4().hex}"
    module = types.ModuleType(name)
    setattr(module, "resolve", "not callable")
    monkeypatch.setitem(sys.modules, name, module)

    with pytest.raises(ResolverConfigurationError):
        invoke_vault_resolver(f"{name}:resolve", {})


def test_resolver_exception_is_wrapped_as_execution_error(monkeypatch):
    def resolve(_context):
        raise RuntimeError("private resolver detail")

    spec = _module_with_resolver(monkeypatch, resolve)

    with pytest.raises(ResolverExecutionError):
        invoke_vault_resolver(spec, {})


def test_none_result_abstains(monkeypatch):
    spec = _module_with_resolver(monkeypatch, lambda _context: None)

    assert invoke_vault_resolver(spec, {"operation": "scope"}) is None


def test_valid_vault_selection_is_normalized(monkeypatch):
    spec = _module_with_resolver(
        monkeypatch, lambda _context: {"vault_id": "  project-vault  "}
    )

    assert invoke_vault_resolver(spec, {}) == {"vault_id": "project-vault"}


@pytest.mark.parametrize("vault_id", ["", "   "])
def test_empty_or_whitespace_vault_is_invalid(monkeypatch, vault_id):
    spec = _module_with_resolver(monkeypatch, lambda _context: {"vault_id": vault_id})

    with pytest.raises(ResolverResultError):
        invoke_vault_resolver(spec, {})


@pytest.mark.parametrize(
    "result",
    ["vault-id", {"vault_id": 7}, {"error": "denied"}, {"vault_id": "v", "error": None},
     {"vault_id": "v", "extra": True}],
)
def test_invalid_result_shapes_fail_closed(monkeypatch, result):
    spec = _module_with_resolver(monkeypatch, lambda _context: result)

    with pytest.raises(ResolverResultError):
        invoke_vault_resolver(spec, {})


def test_authoritative_denial_is_returned_with_reason(monkeypatch):
    spec = _module_with_resolver(
        monkeypatch, lambda _context: {"vault_id": None, "error": "project is disabled"}
    )

    assert invoke_vault_resolver(spec, {}) == {
        "vault_id": None,
        "error": "project is disabled",
    }


def test_denial_requires_a_non_empty_reason(monkeypatch):
    spec = _module_with_resolver(
        monkeypatch, lambda _context: {"vault_id": None, "error": "  "}
    )

    with pytest.raises(ResolverResultError):
        invoke_vault_resolver(spec, {})


def test_input_is_a_plain_copy_of_the_documented_context(monkeypatch):
    received = []
    context = {"session_id": "s1", "project_id": "p1", "operation": "scope"}
    spec = _module_with_resolver(monkeypatch, lambda value: received.append(value))

    assert invoke_vault_resolver(spec, context) is None
    assert received == [context]
    assert received[0] is not context
