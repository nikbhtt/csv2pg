"""Load messy CSV files into PostgreSQL (or any SQLAlchemy database) with inferred types and a reject report."""
from .infer import ColumnSpec, infer_columns, clean_names
from .loader import LoadResult, load_csv

__all__ = ["ColumnSpec", "infer_columns", "clean_names", "LoadResult", "load_csv"]
__version__ = "0.1.0"
