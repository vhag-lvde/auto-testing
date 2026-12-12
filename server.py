"""
Local API Server
=================
Run locally:
    python server.py
Access at:
    http://localhost:8000
    http://localhost:8000/docs
"""

import uvicorn

if __name__ == "__main__":
    print("Starting VegaMovies & NexDrive Bypasser API on http://localhost:8000 ...")
    uvicorn.run("api.index:app", host="0.0.0.0", port=8000, reload=True)

