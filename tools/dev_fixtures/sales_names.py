"""Sales fixture names used by the defaults before tool registration."""

from __future__ import annotations

TIMESERIES_TOOL_NAME = "get_sales_timeseries"
ORDERS_TOOL_NAME = "get_sales_orders"
WAREHOUSE_TOOL_NAME = "query_sales_warehouse"
SALES_FIXTURE_TOOL_NAMES = frozenset({TIMESERIES_TOOL_NAME, ORDERS_TOOL_NAME, WAREHOUSE_TOOL_NAME})
