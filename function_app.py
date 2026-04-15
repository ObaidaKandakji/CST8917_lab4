"""
PhotoPipe Function App - Event-Driven Image Processing
CST8917 Lab 4 | Winter 2026

This Function App contains:
- process-image: Event Grid trigger that processes uploaded images and writes metadata
- audit-log: Event Grid trigger that logs all upload events to Table Storage
- get-results: HTTP trigger that returns all processed image metadata
- get-audit-log: HTTP trigger that returns all audit log entries
- health: HTTP trigger for deployment verification
"""

import io
import json
import logging
import os
from datetime import datetime, timezone
from urllib.parse import unquote, urlparse

import azure.functions as func
from azure.core.exceptions import ResourceExistsError, ResourceNotFoundError
from azure.data.tables import TableServiceClient
from azure.storage.blob import BlobServiceClient, ContentSettings, PublicAccess
from PIL import Image, UnidentifiedImageError

app = func.FunctionApp(http_auth_level=func.AuthLevel.ANONYMOUS)

UPLOADS_CONTAINER = "image-uploads"
RESULTS_CONTAINER = "image-results"
THUMBNAILS_CONTAINER = "image-thumbnails"
PROCESSING_TABLE = "processinglog"
THUMBNAIL_MAX_SIZE = (320, 320)


def get_storage_connection_string() -> str:
    return os.environ["STORAGE_CONNECTION_STRING"]


def get_blob_service_client() -> BlobServiceClient:
    return BlobServiceClient.from_connection_string(get_storage_connection_string())


def get_table_client():
    service = TableServiceClient.from_connection_string(get_storage_connection_string())
    return service.create_table_if_not_exists(PROCESSING_TABLE)


def ensure_container(blob_service: BlobServiceClient, name: str, public_access=None):
    try:
        blob_service.create_container(name, public_access=public_access)
    except ResourceExistsError:
        pass
    return blob_service.get_container_client(name)


def parse_blob_reference(blob_url: str) -> tuple[str, str]:
    parsed = urlparse(blob_url)
    path_parts = parsed.path.lstrip("/").split("/", 1)
    container_name = path_parts[0] if path_parts else ""
    blob_name = unquote(path_parts[1]) if len(path_parts) > 1 else ""
    return container_name, blob_name


def format_file_size(size_bytes: int) -> str:
    if size_bytes < 1024:
        return f"{size_bytes} B"
    if size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    return f"{size_bytes / (1024 * 1024):.1f} MB"


def rgb_to_hex(rgb: tuple[int, int, int]) -> str:
    return "#{:02x}{:02x}{:02x}".format(*rgb)


def get_dominant_color(image: Image.Image) -> tuple[int, int, int]:
    sample = image.convert("RGB").copy()
    sample.thumbnail((64, 64))
    palette = sample.convert("P", palette=Image.ADAPTIVE, colors=1)
    return palette.convert("RGB").getpixel((0, 0))


def build_thumbnail(image: Image.Image, preferred_format: str) -> tuple[bytes, str, int, int, str]:
    thumbnail = image.convert("RGB").copy()
    thumbnail.thumbnail(THUMBNAIL_MAX_SIZE)
    buffer = io.BytesIO()

    if preferred_format == "JPEG":
        thumbnail.save(buffer, format="JPEG", quality=85, optimize=True)
        content_type = "image/jpeg"
        extension = ".jpg"
    else:
        thumbnail.save(buffer, format="PNG", optimize=True)
        content_type = "image/png"
        extension = ".png"

    return buffer.getvalue(), content_type, thumbnail.width, thumbnail.height, extension


def analyze_image(blob_bytes: bytes) -> dict:
    with Image.open(io.BytesIO(blob_bytes)) as image:
        working_image = image.convert("RGB")
        dominant_rgb = get_dominant_color(working_image)
        preferred_format = "JPEG" if (image.format or "").upper() in {"JPEG", "JPG"} else "PNG"
        thumbnail_bytes, thumbnail_content_type, thumb_width, thumb_height, thumb_extension = (
            build_thumbnail(working_image, preferred_format)
        )

        return {
            "width": working_image.width,
            "height": working_image.height,
            "mode": working_image.mode,
            "dominantColor": {
                "rgb": list(dominant_rgb),
                "hex": rgb_to_hex(dominant_rgb),
            },
            "thumbnailBytes": thumbnail_bytes,
            "thumbnailContentType": thumbnail_content_type,
            "thumbnailWidth": thumb_width,
            "thumbnailHeight": thumb_height,
            "thumbnailExtension": thumb_extension,
        }


def json_response(payload, status_code: int = 200) -> func.HttpResponse:
    return func.HttpResponse(
        body=json.dumps(payload, indent=2),
        mimetype="application/json",
        status_code=status_code,
    )


@app.function_name(name="process-image")
@app.event_grid_trigger(arg_name="event")
def process_image(event: func.EventGridEvent):
    logging.info("process-image triggered by Event Grid event: %s", event.id)

    event_data = event.get_json()
    blob_url = event_data.get("url", "")
    content_type = event_data.get("contentType", "application/octet-stream")
    content_length = event_data.get("contentLength", 0)
    container_name, blob_name = parse_blob_reference(blob_url)

    if container_name != UPLOADS_CONTAINER or not blob_name:
        logging.warning("Ignoring unexpected blob event for %s", blob_url)
        return

    logging.info("Processing image %s (%s, %s bytes)", blob_name, content_type, content_length)

    try:
        blob_service = get_blob_service_client()
        uploads_container = ensure_container(blob_service, UPLOADS_CONTAINER, public_access=PublicAccess.Blob)
        results_container = ensure_container(blob_service, RESULTS_CONTAINER)
        thumbnails_container = ensure_container(blob_service, THUMBNAILS_CONTAINER, public_access=PublicAccess.Blob)

        original_blob = uploads_container.get_blob_client(blob_name)
        blob_bytes = original_blob.download_blob().readall()
        image_analysis = analyze_image(blob_bytes)

        file_stem, _ = os.path.splitext(os.path.basename(blob_name))
        thumbnail_blob_name = f"{file_stem}-thumb{image_analysis['thumbnailExtension']}"
        thumbnail_blob = thumbnails_container.get_blob_client(thumbnail_blob_name)
        thumbnail_blob.upload_blob(
            image_analysis["thumbnailBytes"],
            overwrite=True,
            content_settings=ContentSettings(content_type=image_analysis["thumbnailContentType"]),
        )

        now = datetime.now(timezone.utc).isoformat()
        metadata = {
            "originalFileName": blob_name,
            "originalUrl": blob_url,
            "contentType": content_type,
            "fileSizeBytes": content_length,
            "fileSizeFormatted": format_file_size(content_length),
            "eventId": event.id,
            "eventType": event.event_type,
            "eventTime": event.event_time.isoformat() if event.event_time else now,
            "processedAt": now,
            "thumbnail": {
                "status": "generated",
                "path": f"{THUMBNAILS_CONTAINER}/{thumbnail_blob_name}",
                "url": thumbnail_blob.url,
                "width": image_analysis["thumbnailWidth"],
                "height": image_analysis["thumbnailHeight"],
            },
            "imageAnalysis": {
                "width": image_analysis["width"],
                "height": image_analysis["height"],
                "mode": image_analysis["mode"],
                "dominantColor": image_analysis["dominantColor"],
            },
            "status": "processed",
        }

        results_container.upload_blob(
            name=f"{blob_name}.json",
            data=json.dumps(metadata, indent=2),
            overwrite=True,
            content_settings=ContentSettings(content_type="application/json"),
        )
        logging.info("Metadata and thumbnail created for %s", blob_name)
    except UnidentifiedImageError:
        logging.error("Uploaded file %s is not a valid image.", blob_name)
        raise
    except Exception as exc:
        logging.error("Failed to process image %s: %s", blob_name, exc)
        raise


@app.function_name(name="audit-log")
@app.event_grid_trigger(arg_name="event")
def audit_log(event: func.EventGridEvent):
    logging.info("audit-log triggered by Event Grid event: %s", event.id)

    event_data = event.get_json()
    blob_url = event_data.get("url", "")
    content_type = event_data.get("contentType", "application/octet-stream")
    content_length = event_data.get("contentLength", 0)
    _, blob_name = parse_blob_reference(blob_url)
    now = datetime.now(timezone.utc)

    entity = {
        "PartitionKey": now.strftime("%Y-%m-%d"),
        "RowKey": event.id,
        "BlobName": blob_name,
        "BlobUrl": blob_url,
        "ContentType": content_type,
        "ContentLength": content_length,
        "EventType": event.event_type,
        "EventTime": event.event_time.isoformat() if event.event_time else now.isoformat(),
        "ProcessedAt": now.isoformat(),
        "Status": "logged",
    }

    try:
        table_client = get_table_client()
        table_client.upsert_entity(entity)
        logging.info("Audit log entry written for %s", blob_name)
    except Exception as exc:
        logging.error("Failed to write audit log: %s", exc)
        raise


@app.function_name(name="get-results")
@app.route(route="get-results", methods=["GET"])
def get_results(req: func.HttpRequest) -> func.HttpResponse:
    logging.info("get-results called")

    try:
        blob_service = get_blob_service_client()
        results_container = ensure_container(blob_service, RESULTS_CONTAINER)
        results = []

        for blob in results_container.list_blobs():
            if not blob.name.endswith(".json"):
                continue

            blob_client = results_container.get_blob_client(blob.name)
            data = blob_client.download_blob().readall()
            results.append(json.loads(data))

        results.sort(key=lambda item: item.get("processedAt", ""), reverse=True)
        return json_response(results)
    except Exception as exc:
        logging.error("Failed to get results: %s", exc)
        return json_response({"error": str(exc)}, status_code=500)


@app.function_name(name="get-audit-log")
@app.route(route="get-audit-log", methods=["GET"])
def get_audit_log(req: func.HttpRequest) -> func.HttpResponse:
    logging.info("get-audit-log called")

    try:
        table_client = get_table_client()
        entities = list(table_client.list_entities())
        results = [
            {
                "partitionKey": entity["PartitionKey"],
                "rowKey": entity["RowKey"],
                "blobName": entity.get("BlobName", ""),
                "blobUrl": entity.get("BlobUrl", ""),
                "contentType": entity.get("ContentType", ""),
                "contentLength": entity.get("ContentLength", 0),
                "eventType": entity.get("EventType", ""),
                "eventTime": entity.get("EventTime", ""),
                "processedAt": entity.get("ProcessedAt", ""),
                "status": entity.get("Status", ""),
            }
            for entity in entities
        ]

        results.sort(key=lambda item: item.get("processedAt", ""), reverse=True)
        return json_response(results)
    except Exception as exc:
        logging.error("Failed to get audit log: %s", exc)
        return json_response({"error": str(exc)}, status_code=500)


@app.function_name(name="health")
@app.route(route="health", methods=["GET"])
def health(req: func.HttpRequest) -> func.HttpResponse:
    storage_configured = bool(os.environ.get("STORAGE_CONNECTION_STRING"))

    try:
        blob_service = get_blob_service_client()
        ensure_container(blob_service, RESULTS_CONTAINER)
        ensure_container(blob_service, THUMBNAILS_CONTAINER, public_access=PublicAccess.Blob)
        storage_status = "connected"
    except KeyError:
        storage_status = "not-configured"
    except Exception as exc:
        logging.error("Storage health check failed: %s", exc)
        storage_status = "degraded"

    return json_response(
        {
            "status": "healthy" if storage_configured else "degraded",
            "service": "PhotoPipe Function App",
            "storage": storage_status,
        }
    )
