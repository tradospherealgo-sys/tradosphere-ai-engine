from fastapi import FastAPI

from app.config import get_settings

settings = get_settings()

app = FastAPI(
    title=settings.app_name,
    description=settings.app_description,
    version=settings.app_version,
    debug=settings.debug,
)


@app.get("/")
def home() -> dict[str, str]:
    return {"status": "online", "project": settings.app_name}


@app.get("/health")
def health() -> dict[str, str]:
    # Liveness check only; does not verify database or exchange connectivity.
    return {"status": "healthy"}
