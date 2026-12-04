from backend.api.graph import router as graph_router
from backend.api.hub import router as hub_router
from backend.api.issues import router as issues_router
from backend.api.missions import router as missions_router
from backend.api.monitoring import monitoring_router
from backend.api.permissions import router as permissions_router
from backend.api.settings import router as settings_router
from backend.api.stream import stream_router
from backend.api.tasks import router as tasks_router

__all__ = [
    "graph_router",
    "hub_router",
    "issues_router",
    "missions_router",
    "monitoring_router",
    "permissions_router",
    "settings_router",
    "stream_router",
    "tasks_router",
]
