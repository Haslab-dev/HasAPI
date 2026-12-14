"""KilatPy (HasAPI) benchmark server - runs natively on Granian RSGI (Rust Hyper + Tokio)."""

from kilatpy import KilatPy, FastRequest, FastTextResponse, FastJSONResponse

app = KilatPy(docs=False)

_HI_RESP = FastTextResponse("Hi")


@app.get("/")
async def index():
    return _HI_RESP


@app.get("/json")
async def json_route():
    return FastJSONResponse({"message": "Hello, World!"})


@app.get("/id/:id")
async def dynamic_route(request: FastRequest):
    id_val = request.path_params.get("id", "")
    name = request.query("name", "") or ""
    return FastTextResponse(f"{id_val} {name}")


@app.post("/json")
async def post_json(request: FastRequest):
    body = await request.json()
    return FastJSONResponse(body)
