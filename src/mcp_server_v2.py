import hmac
from typing import Literal, TypedDict

from mcp.server import MCPServer
import psycopg
from starlette.responses import JSONResponse
import os
from starlette.middleware.base import BaseHTTPMiddleware
from mcp.server.mcpserver.exceptions import ToolError
from src.query_engine import QueryEngine

from src.utils import get_db_connection_pool

mcp = MCPServer(
    "NZ Census Map Server",
    instructions="""
    NZ Census data for 2013, 2018 and 2023.
    """,
)


async def check_auth(request, call_next):
    provided_auth = request.headers.get("authorization", "").encode()

    if not hmac.compare_digest(provided_auth, EXPECTED_AUTH):
        return JSONResponse({"error": "Unauthorized"}, status_code=401)

    return await call_next(request)


EXPECTED_AUTH = f"Bearer {os.environ["MCP_BEARER_TOKEN"]}".encode()

app = mcp.streamable_http_app(stateless_http=True, host="0.0.0.0")
app.add_middleware(BaseHTTPMiddleware, dispatch=check_auth)

AREA_TYPE = Literal["SA1", "SA2", "SA3", "TA"]

query_engine = QueryEngine(
    db_pool=get_db_connection_pool(
        autocommit=True,
        username=os.environ["MCP_SERVER_ROLE_USERNAME"],
        password=os.environ["MCP_SERVER_ROLE_PASSWORD"],
    )
)


class Area(TypedDict):
    area_id: str
    area_name: str | None  # SA1 areas have no name
    area_type: AREA_TYPE


MAX_ROWS = 50

class RunSQLResult(TypedDict):
    rows: list[dict]
    truncated: bool

@mcp.tool()
def run_sql(query: str) -> RunSQLResult:
    """
    Runs a read-only PostgreSQL SELECT query. Returns at most 50 rows.
    If truncated is true, more rows exist: aggregate, filter or use a smaller LIMIT.

    This is the main data querying tool
    """
    try:
        rows = query_engine.run_query(query, as_dicts=True, limit=MAX_ROWS + 1)
    except psycopg.Error as e:
        raise ToolError(f"SQL error: {e}")
    return {"rows": rows[:MAX_ROWS], "truncated": len(rows) > MAX_ROWS}


# @mcp.tool()
# def search_variables(query: str, top_k: int = 10) -> list[dict]:
#     """
#     Searches variables according to a brief query, returns the top k matching variables

#     Queries should be short conceptual phrases, such as "asian community" or "elderly population", not entire sentences

#     Returns the top_k matching results as a list of dicts, where each dict has keys for variable_id, plain_name, description and available years
#     """
#     variable_ids = search_variables_by_query(query, top_k)
#     return query_engine.variable_info(variable_ids)


@mcp.tool()
def fuzzy_search_areas_by_name(
    query: str, area_type: AREA_TYPE | None = None, top_k: int = 10
) -> list[dict[str, str]]:
    """
    Fuzzy searches areas by their name with a query string

    Can be optionally filtered by their area type

    Note that SA1 areas don't have names, so they cannot be searched by name. Using area_type="SA1" will raise an error.

    Returns the top_k matching results as a list of dicts, where each dict has keys for area_id, area_name, area_type, ordered by their relevance
    """
    if area_type == "SA1":
        raise ToolError(
            "Cannot search for SA1 areas by name, since they don't have names"
        )

    return query_engine.fuzzy_search_areas_by_name(query, area_type, top_k)
