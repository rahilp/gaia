"""GAIA: AI drafts, people approve."""

__version__ = "0.1.0"


def _probe() -> None: ...


if type(_probe).__name__ == "cython_function_or_method":  # the compiled release wheel (D-156)
    # Compiled methods aren't FunctionType, so pydantic would take a model's methods for unannotated fields.
    # Teach it to skip them, as it skips plain functions, before any GAIA model class is created.
    from pydantic._internal import _model_construction as _mc

    _default_ignored = _mc.default_ignored_types

    def _ignored_with_compiled() -> tuple[type, ...]:
        return (*_default_ignored(), type(_probe))

    _mc.default_ignored_types = _ignored_with_compiled  # type: ignore[assignment]
