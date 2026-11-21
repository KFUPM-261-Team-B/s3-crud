from fastapi import FastAPI

app = FastAPI(title="S3 History Service")


@app.get("/health")
def health():
    return {"status": "ok"}


import base64
import binascii
from datetime import datetime, timezone

from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from google.cloud import firestore, storage
from pydantic import BaseModel, Field

PROJECT_ID = "kfupm-261-team-b"
BUCKET_NAME = "kfupm-261-team-b-genai-media"


class HistoryCreate(BaseModel):
    prompt: str = Field(min_length=1)
    image_base64: str = Field(min_length=1)
    image_mime: str = Field(pattern=r"^image/(png|jpeg|webp)$")
    title: str | None = None
    text: str | None = None


@app.exception_handler(RequestValidationError)
async def invalid_request(_request, _error):
    return JSONResponse(
        status_code=400,
        content={"error": "Check the required fields and image type."},
    )


@app.post("/history", status_code=201)
def save_history(item: HistoryCreate):
    try:
        image_bytes = base64.b64decode(item.image_base64, validate=True)
    except (binascii.Error, ValueError):
        return JSONResponse(
            status_code=400,
            content={"error": "image_base64 must contain valid Base64."},
        )

    db = firestore.Client(project=PROJECT_ID)
    document = db.collection("history").document()
    extension = item.image_mime.split("/", 1)[1]
    image_path = f"history/{document.id}.{extension}"
    created_at = datetime.now(timezone.utc)

    bucket = storage.Client(project=PROJECT_ID).bucket(BUCKET_NAME)
    bucket.blob(image_path).upload_from_string(
        image_bytes,
        content_type=item.image_mime,
        if_generation_match=0,
    )

    try:
        document.create({
            "prompt": item.prompt,
            "title": item.title or "",
            "text": item.text or "",
            "created_at": created_at,
            "image_path": image_path,
            "image_mime": item.image_mime,
        })
    except (GoogleAPICallError, RetryError):
        # A timeout can happen after Firestore committed the document.
        # Confirm it is absent before removing its uploaded image.
        try:
            saved = document.get()
            if not saved.exists:
                bucket.blob(image_path).delete()
        except (GoogleAPICallError, RetryError):
            logger.exception("Could not verify or clean up the uploaded image.")
        raise
    return {"id": document.id, "created_at": created_at.isoformat()}


@app.get("/history/{id}")
def get_history(id: str):
    db = firestore.Client(project=PROJECT_ID)
    snapshot = db.collection("history").document(id).get()

    if not snapshot.exists:
        return JSONResponse(
            status_code=404,
            content={"error": "History item not found."},
        )

    item = snapshot.to_dict()
    return {
        "id": snapshot.id,
        "title": (item.get("title") or ""),
        "prompt": item["prompt"],
        "text": (item.get("text") or ""),
        "created_at": item["created_at"].isoformat(),
    }


from fastapi import Response
from google.api_core.exceptions import NotFound


@app.get("/history/{id}/image")
def get_history_image(id: str):
    db = firestore.Client(project=PROJECT_ID)
    snapshot = db.collection("history").document(id).get()

    if not snapshot.exists:
        return JSONResponse(
            status_code=404,
            content={"error": "History item not found."},
        )

    saved_item = snapshot.to_dict()
    image_path = saved_item["image_path"]
    bucket = storage.Client(project=PROJECT_ID).bucket(BUCKET_NAME)

    try:
        blob = bucket.get_blob(image_path)
        if blob is None:
            raise NotFound("Image object not found.")
        image_bytes = blob.download_as_bytes()
    except NotFound:
        return JSONResponse(
            status_code=404,
            content={"error": "Saved image not found."},
        )

    return Response(content=image_bytes, media_type=saved_item.get("image_mime") or blob.content_type)


@app.get("/history")
def list_history():
    db = firestore.Client(project=PROJECT_ID)
    documents = db.collection("history").order_by(
        "created_at", direction=firestore.Query.DESCENDING
    ).stream()

    results = []
    for document in documents:
        item = document.to_dict()
        results.append({
            "id": document.id,
            "title": (item.get("title") or ""),
            "prompt": item["prompt"],
            "text": (item.get("text") or ""),
            "created_at": item["created_at"].isoformat(),
        })

    return results


class HistoryRename(BaseModel):
    title: str = Field(min_length=1)


@app.patch("/history/{id}")
def rename_history(id: str, item: HistoryRename):
    db = firestore.Client(project=PROJECT_ID)
    document = db.collection("history").document(id)

    try:
        document.update({"title": item.title})
    except NotFound:
        return JSONResponse(
            status_code=404,
            content={"error": "History item not found."},
        )

    return get_history(id)


@app.delete("/history/{id}", status_code=204)
def delete_history(id: str):
    db = firestore.Client(project=PROJECT_ID)
    document = db.collection("history").document(id)
    snapshot = document.get()

    if not snapshot.exists:
        return JSONResponse(
            status_code=404,
            content={"error": "History item not found."},
        )

    saved_item = snapshot.to_dict()
    image_path = saved_item["image_path"]
    bucket = storage.Client(project=PROJECT_ID).bucket(BUCKET_NAME)

    try:
        bucket.blob(image_path).delete()
    except NotFound:
        # A previous attempt may have already removed the image.
        pass

    document.delete()
    return Response(status_code=204)


from fastapi.middleware.cors import CORSMiddleware

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["GET", "POST", "PATCH", "DELETE"],
    allow_headers=["Content-Type"],
)


import logging

from google.api_core.exceptions import GoogleAPICallError, RetryError

logger = logging.getLogger(__name__)


@app.exception_handler(GoogleAPICallError)
@app.exception_handler(RetryError)
async def handle_upstream_error(_request, error):
    logger.error("S3 storage operation failed", exc_info=error)
    return JSONResponse(
        status_code=502,
        content={"error": "Firestore or Cloud Storage operation failed."},
    )
