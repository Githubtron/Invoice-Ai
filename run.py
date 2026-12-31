import uvicorn

from app import create_app
from app.config import settings

app = create_app()

if __name__ == "__main__":
    host = settings.host or ("127.0.0.1" if settings.debug else "0.0.0.0")
    uvicorn.run("run:app", host=host, port=settings.port, reload=settings.debug)
