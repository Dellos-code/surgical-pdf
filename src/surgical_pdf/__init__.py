"""surgical-pdf: surgical in-place PDF editing with pixel-level verification.

Replace exactly the regions you name -- a formula, a code listing, a figure -- and prove that
nothing else on any page changed.

Quick start::

    from surgical_pdf import apply_patches, verify_documents
    report = apply_patches("book.pdf", "patches.json", "book.fixed.pdf")
    assert report["result"] == "OK"
    assert verify_documents("book.pdf", "book.fixed.pdf").ok
"""
__version__ = "0.1.0"

from .schema import Patch, PatchSpec, SpecError, load_spec, validate_spec_data  # noqa: E402

__all__ = ["__version__", "Patch", "PatchSpec", "SpecError", "load_spec", "validate_spec_data",
           "apply_patches", "check_spec", "verify_documents", "analyze_page", "profile"]


def __getattr__(name):  # lazy: importing the schema must not need PyMuPDF
    if name in ("apply_patches", "check_spec"):
        from . import composer
        return getattr(composer, name)
    if name == "verify_documents":
        from .verifier import verify_documents
        return verify_documents
    if name in ("analyze_page", "profile"):
        from . import geometry
        return getattr(geometry, name)
    raise AttributeError(name)
