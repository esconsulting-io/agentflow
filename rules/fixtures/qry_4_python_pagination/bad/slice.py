# path: agentflow_core/app/endpoints/items.py
def page(items, available, start_idx, end_idx, offset, limit):
    page_items = items[start_idx:end_idx]  # expect: QRY-4/python-pagination
    window = available[offset : offset + limit]  # expect: QRY-4/python-pagination
    return page_items, window
