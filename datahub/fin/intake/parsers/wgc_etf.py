"""兼容旧的 WGC ETF XLSX 解析器导入路径。"""

from datahub.parsers.wgc_etf import AGG_COLS, HEADER_ROW, SHEET, declaration, parse

__all__ = ["AGG_COLS", "HEADER_ROW", "SHEET", "declaration", "parse"]
