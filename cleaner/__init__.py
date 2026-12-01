"""Metadata Clearer engine - lossless, atomic metadata removal."""

from .base import CleanOptions, CleanResult
from .engine import SUPPORTED_EXTENSIONS, clean_file, clean_files, collect_files, file_type_for

__all__ = [
    "CleanOptions",
    "CleanResult",
    "SUPPORTED_EXTENSIONS",
    "clean_file",
    "clean_files",
    "collect_files",
    "file_type_for",
]
