"""Dependency queries over installed packages and the catalog."""

from __future__ import annotations

from collections.abc import Callable, Iterable

from brewery.core.models import Package, PackageKind


def runtime_closure(
    names: Iterable[str],
    runtime_deps: Callable[[str], list[str]],
    resolve_alias: Callable[[str], str],
    *,
    include_roots: bool,
) -> set[str]:
    """The transitive runtime-dependency closure of `names`.

    Args:
        names: The formula names to walk from; aliases are resolved.
        runtime_deps: Direct runtime dependency names of a formula.
        resolve_alias: A name or alias to its canonical formula name.
        include_roots: Whether the roots themselves are part of the result;
            when False a root still appears if it is genuinely its own
            transitive dependency.

    Returns:
        The set of canonical names in the closure.
    """
    roots = [resolve_alias(n) for n in names]
    stack = (
        list(roots) if include_roots else [d for r in roots for d in runtime_deps(r)]
    )

    seen: set[str] = set()
    while stack:
        name = resolve_alias(stack.pop())
        if name in seen:
            continue

        seen.add(name)
        stack.extend(runtime_deps(name))

    return seen


def blocking_dependents(
    packages: list[Package], removal: set[str]
) -> dict[str, list[str]]:
    """Installed formulae outside `removal` that still require a target.

    Reads each target's receipt-derived reverse-deps and drops any dependent
    that is itself being removed in the same batch.

    Args:
        packages: Installed packages to search; non-formulae are ignored.
        removal: Canonical formula names slated for removal.

    Returns:
        target -> sorted installed formulae that require it (empty if none).
    """
    if not removal:
        return {}

    installed = {p.name: p for p in packages if p.kind == PackageKind.FORMULA}

    blockers: dict[str, list[str]] = {}
    for name in removal:
        pkg = installed.get(name)
        if pkg is None:
            continue

        deps = sorted(d for d in pkg.used_by if d not in removal)
        if deps:
            blockers[name] = deps

    return blockers
