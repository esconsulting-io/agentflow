from typing import Any, Dict, List
from fastapi import HTTPException, Path  # type: ignore

from framework.knowledge.knowledge_base import KnowledgeBase
from . import router, logger


@router.put("/{id}")
async def update_knowledge_base(request: Dict[str, Any], id: str = Path(...)):
    try:
        kb = KnowledgeBase.get(id)
        if not kb:
            raise HTTPException(status_code=404, detail=f"Knowledge base '{id}' not found")

        updated_fields: List[str] = []
        if (desc := request.get("description")) is not None:
            kb.description = desc
            updated_fields.append("description")
        if (tags := request.get("tags")) is not None:
            kb.tags = tags
            updated_fields.append("tags")
        if (group := request.get("group")) is not None:
            kb.group = group
            updated_fields.append("group")
        if (icon := request.get("icon")) is not None:
            kb.icon = icon
            updated_fields.append("icon")
        if (icon_color := request.get("icon_color")) is not None:
            kb.icon_color = icon_color
            updated_fields.append("icon_color")
        if (animation_type := request.get("animation_type")) is not None:
            try:
                kb.animation_type = animation_type
                updated_fields.append("animation_type")
            except Exception:
                pass
        if (st := request.get("search_type")) is not None:
            kb.search_type = kb._validate_search_type(st)
            updated_fields.append("search_type")
        if (tk := request.get("top_k")) is not None:
            kb.top_k = tk
            updated_fields.append("top_k")
        if (th := request.get("similarity_threshold")) is not None:
            kb.similarity_threshold = th
            updated_fields.append("similarity_threshold")

        from datetime import datetime, timezone
        kb.source_info["last_updated"] = datetime.now(timezone.utc).isoformat()

        result = {
            "message": f"Knowledge base '{id}' updated successfully",
            "name": kb.name,
            "updated_fields": updated_fields,
            "configuration": kb.to_dict(),
        }
        logger.info(f"Updated knowledge base '{id}': {', '.join(updated_fields)}")
        return result
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating knowledge base '{id}': {e}", exc_info=True)
        raise HTTPException(status_code=500, detail=f"Error updating knowledge base: {str(e)}")


