"""Starts the real app for test_app_with_database.py, cut off from outside services."""

import os
import sys
from typing import Any

import uvicorn
from sqlalchemy import make_url
from voyageai import client_async

ALLOWED_HOSTS = {None, "127.0.0.1", "localhost", make_url(os.environ["DB_URI"]).host}


def stop_on_outside_call(event: str, args: tuple[Any, ...]) -> None:
    if event != "socket.getaddrinfo":
        return
    host = args[0].decode() if isinstance(args[0], bytes) else args[0]
    if host not in ALLOWED_HOSTS:
        # Exit instead of raising, because the app could catch or retry an error.
        print(f"The app tried to connect to {host}", file=sys.stderr, flush=True)
        os._exit(1)


class LocalVoyageClient(client_async.AsyncClient):
    """Voyage has no environment variable for its address, unlike Anthropic."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, base_url=os.environ["VOYAGE_BASE_URL"], **kwargs)


if __name__ == "__main__":
    sys.addaudithook(stop_on_outside_call)
    client_async.AsyncClient = LocalVoyageClient
    uvicorn.run("main:app", host="127.0.0.1", port=int(os.environ["PORT"]))
