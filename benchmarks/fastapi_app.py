"""FastAPI benchmark server (with ORJSONResponse for fair native JSON comparison)."""

from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse, ORJSONResponse

app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)


@app.get("/", response_class=PlainTextResponse)
async def index():
    return "Hi"


@app.get("/json", response_class=ORJSONResponse)
async def json_route():
    return {"message": "Hello, World!"}


@app.get("/id/{id}", response_class=PlainTextResponse)
async def dynamic_route(id: str, name: str = ""):
    return f"{id} {name}"


@app.post("/json", response_class=ORJSONResponse)
async def post_json(request: Request):
    body = await request.json()
    return body
