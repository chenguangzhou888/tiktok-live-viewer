"""
TikTok Live Viewer — FastAPI backend.

Endpoints:
  GET /api/check?username=xxx[&proxy=...]
  GET /api/stream?username=xxx[&proxy=...]
  GET /api/proxy_stream?url=...    (relays FLV/HLS through backend)
"""

from fastapi import FastAPI, Query, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import StreamingResponse
import httpx
import os

from tiktok_client import TikTokLiveClient, LiveInfo

app = FastAPI(title="TikTok Live Viewer")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


def _get_proxy(proxy: str | None = None) -> str | None:
    return proxy or os.environ.get("TIKTOK_PROXY")


# ---------------------------------------------------------------------------
# API routes
# ---------------------------------------------------------------------------


@app.get("/api/check")
async def check_live(
    username: str = Query(..., description="TikTok username (without @)"),
    proxy: str | None = Query(None, description="Proxy URL (http://host:port or socks5://host:port)"),
):
    """Check if a user is currently live. Returns room info if they are."""
    client = TikTokLiveClient(proxy=_get_proxy(proxy))
    info = client.check_live(username)
    return _info_to_dict(info)


@app.get("/api/stream")
async def get_stream(
    username: str = Query(..., description="TikTok username (without @)"),
    proxy: str | None = Query(None, description="Proxy URL"),
):
    """Get full stream data with playback URLs for a live user."""
    client = TikTokLiveClient(proxy=_get_proxy(proxy))
    info = client.get_stream(username)
    return _info_to_dict(info)


@app.get("/api/proxy_stream")
async def proxy_stream(url: str = Query(..., description="FLV or HLS stream URL")):
    """Relay a stream through the backend (useful when CDN is blocked or CORS).

    WARNING: Proxying video is bandwidth-intensive. For best results,
    prefer direct playback in the browser when possible.
    """
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(60, connect=10)) as client:
            # Stream the response chunk-by-chunk
            req = client.build_request("GET", url)
            resp = await client.send(req, stream=True)

            content_type = resp.headers.get("content-type", "video/x-flv")

            async def chunk_generator():
                async for chunk in resp.aiter_bytes(65536):
                    yield chunk

            return StreamingResponse(
                chunk_generator(),
                media_type=content_type,
                headers={
                    "Cache-Control": "no-cache",
                    "Access-Control-Allow-Origin": "*",
                },
            )
    except httpx.RequestError as exc:
        raise HTTPException(status_code=502, detail=f"Upstream error: {exc}")


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _info_to_dict(info: LiveInfo) -> dict:
    return {
        "live": info.live,
        "room_id": info.room_id,
        "title": info.title,
        "nickname": info.nickname,
        "viewer_count": info.viewer_count,
        "flv_urls": info.flv_urls,
        "hls_urls": info.hls_urls,
        "cover_url": info.cover_url,
        "error": info.error,
    }


# ---------------------------------------------------------------------------
# entrypoint
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
