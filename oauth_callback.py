"""Callback server - Pure-Python, uses starlette (you already have it)."""
from starlette.applications import Starlette
from starlette.responses import HTMLResponse, JSONResponse
from starlette.routing import Route
import oauth_gateway as oauth

async def callback(request):
    code = request.query_params.get("code")
    state = request.query_params.get("state")
    try:
        _user_id, prov = await oauth.exchange_code(state, code, request.query_params.get("client_id", ""))
        return HTMLResponse(f"""<html><body style="font-family:sans-serif;text-align:center;padding:50px"><h1>✅ Logged in to {prov}</h1><p>Close this tab, go back to Telegram.</p><p>Send /login and tap <b>My Models</b>.</p></body></html>""")
    except Exception as e:
        return HTMLResponse(f"<h1>❌ Login failed</h1><p>{e}</p>", status_code=400)

async def root(request):
    return JSONResponse({"ok": True, "providers": list(oauth.PROVIDERS.keys())})

async def kilo_client_metadata(request):
    # Kilo OAuth 2.1 CIMD document (client_id URL Kilo fetches before login); see main.py.
    return JSONResponse(oauth.kilo_client_metadata())

app = Starlette(routes=[
    Route("/oauth/callback", callback),
    Route("/oauth/client.json", kilo_client_metadata),
    Route("/", root),
])
