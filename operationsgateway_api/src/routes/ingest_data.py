import ctypes
import logging

from fastapi import APIRouter, Depends, status, UploadFile
from fastapi.responses import JSONResponse
from typing_extensions import Annotated

from operationsgateway_api.src.auth.authorisation import authorise_route
from operationsgateway_api.src.backup.x_root_d_client import XRootDClient
from operationsgateway_api.src.channels.channel_manifest import ChannelManifest
from operationsgateway_api.src.channels.channel_stats import ChannelStats
from operationsgateway_api.src.error_handling import endpoint_error_handling
from operationsgateway_api.src.models import SubmitHDFResponse
from operationsgateway_api.src.records.float_image import FloatImage
from operationsgateway_api.src.records.image import Image
from operationsgateway_api.src.records.image_series import ImageSeries
from operationsgateway_api.src.records.ingestion.channel_checks import ChannelChecks
from operationsgateway_api.src.records.ingestion.file_checks import FileChecks
from operationsgateway_api.src.records.ingestion.hdf_handler import HDFDataHandler
from operationsgateway_api.src.records.ingestion.partial_import_checks import (
    PartialImportChecks,
)
from operationsgateway_api.src.records.ingestion.record_checks import RecordChecks
from operationsgateway_api.src.records.record import Record
from operationsgateway_api.src.records.vector import Vector
from operationsgateway_api.src.records.waveform import Waveform
from operationsgateway_api.src.routes.ingest_data_example_responses import (
    example_created_response_with_warning,
    example_updated_response,
)

log = logging.getLogger()
router = APIRouter()
AuthoriseRoute = Annotated[str, Depends(authorise_route)]


def _update_checker_response(
    checker_response: dict[str, list[str] | dict[str, list[str]]],
    channel: str,
) -> None:
    if channel in checker_response["accepted_channels"]:
        # Remove from accepted_channels and add to rejected_channels
        checker_response["accepted_channels"].remove(channel)
        checker_response["rejected_channels"][channel] = []

    # Append the failure reason to the existing reasons
    checker_response["rejected_channels"][channel].append("Upload to Echo failed")


async def _insert(
    entity: Waveform | Vector,
    failed_uploads: list[str],
    record: Record,
) -> None:
    failed_upload = await entity.insert()  # Returns channel name if failed
    if failed_upload:
        # if the upload to echo fails, don't process the any further
        return failed_uploads.append(failed_upload)

    entity.create_thumbnail()
    record.store_thumbnail(entity)  # in the record not echo


@router.post(
    "/submit/hdf",
    summary="Submit a HDF file for ingestion into MongoDB",
    response_description="ID of the record document that has been inserted/updated",
    tags=["Ingestion"],
    response_model=SubmitHDFResponse,
    responses={
        201: {
            "model": SubmitHDFResponse,
            "description": "Created and inserted new record with warning",
            "content": {
                "application/json": {"example": example_created_response_with_warning},
            },
        },
        200: {
            "model": SubmitHDFResponse,
            "description": "Updated existing record",
            "content": {"application/json": {"example": example_updated_response}},
        },
    },
)
@endpoint_error_handling
async def submit_hdf(
    file: UploadFile,
    access_token: AuthoriseRoute,
):
    """
    This endpoint accepts a HDF file, processes it and stores the data in MongoDB (with
    images being stored on disk). The HDF file should follow the format specified for
    the OperationsGateway project. Example files can be obtained via
    https://github.com/CentralLaserFacility/OG-HDF5, when you provide this tool with
    exported ecat data
    """

    log.info("Submitting CLF data in HDF file to be processed then stored in MongoDB")
    log.debug("Filename: %s, Content: %s", file.filename, file.content_type)

    warnings = []
    hdf_handler = HDFDataHandler(file.file)
    (
        record_data,
        waveforms,
        images,
        image_series,
        float_images,
        vectors,
        internal_failed_channel,
    ) = await hdf_handler.extract_data()

    record_original = Record(record_data)
    # a record is deemed existing in the db if the timestamp or shotnum exists
    stored_record = await record_original.find_existing_record()
    if stored_record is None and record_original.record.metadata.shotnum is not None:
        stored_record = await record_original.find_record_by_shotnum()

    file_checker = FileChecks(record_data)
    warning = file_checker.epac_data_version_checks()
    if warning:
        warnings.append(warning)

    record_checker = RecordChecks(record_data)
    record_checker.active_area_checks()
    record_checker.optional_metadata_checks()
    await record_checker.tag_checks()

    channel_checker = ChannelChecks(
        ingested_record=record_data,
        ingested_waveforms=waveforms,
        ingested_images=images,
        ingested_image_series=image_series,
        ingested_float_images=float_images,
        ingested_vectors=vectors,
        internal_failed_channels=internal_failed_channel,
    )
    manifest = await ChannelManifest.get_most_recent_manifest()
    channel_checker.set_channels(manifest)
    channel_dict = await channel_checker.channel_checks()

    if stored_record:
        partial_import_checker = PartialImportChecks(record_data, stored_record)
        accept_type = partial_import_checker.metadata_checks()
        checker_response = await partial_import_checker.channel_checks(channel_dict)
    else:
        checker_response = channel_dict

    checker_response["warnings"] = warnings

    record_data, images, image_series, float_images, waveforms, vectors = (
        HDFDataHandler._update_data(
            checker_response,
            record_data,
            images,
            image_series,
            float_images,
            waveforms,
            vectors=vectors,
        )
    )

    record = Record(record_data)

    log.debug("Processing waveforms")
    failed_waveform_uploads = []
    for w in waveforms:
        await _insert(Waveform(w), failed_waveform_uploads, record)

    failed_image_uploads = await record.concurrent_upload(images, Image)

    failed_float_image_uploads = await record.concurrent_upload(
        float_images,
        FloatImage,
    )

    failed_image_series_uploads = await record.concurrent_upload(
        image_series,
        ImageSeries,
    )

    log.debug("Processing vectors")
    failed_vector_uploads = []
    for vector_model in vectors:
        await _insert(Vector(vector_model), failed_vector_uploads, record)

    # Combine failed channels from waveforms and images and remove them from the record
    # Update the channel checker to reflect failed uploads
    all_failed_upload_channels = (
        failed_waveform_uploads
        + failed_image_uploads
        + failed_image_series_uploads
        + failed_float_image_uploads
        + failed_vector_uploads
    )
    for channel in all_failed_upload_channels:
        record.remove_channel(channel)
        _update_checker_response(checker_response, channel)

    if stored_record and accept_type == "accept_merge":
        log.debug(
            "Record matching ID %s already exists in the database, updating existing"
            " document",
            record.record.id_,
        )
        record.record.version = stored_record.version + 1
        await record.update()
        await ChannelStats.update_for_stored_record(
            record.record.id_,
            record.record.channels.keys(),
        )
        XRootDClient.cache_hdf(record_model=record.record, buffer=file.file)

        content = {
            "message": f"Updated {stored_record.id_}",
            "response": checker_response,
        }
        ctypes.CDLL("libc.so.6").malloc_trim(0)
        return content
    else:
        log.debug("Inserting new record into MongoDB")
        await record.insert()
        await ChannelStats.update_for_stored_record(
            record.record.id_,
            record.record.channels.keys(),
        )
        XRootDClient.cache_hdf(record_model=record.record, buffer=file.file)
        record_id = record.record.id_
        content = {
            "message": f"Added as {record_id}",
            "response": checker_response,
        }

        # Emptying variables to save memory
        images = []
        float_images = []
        hdf_handler.images = []
        hdf_handler.float_images = []
        hdf_handler.vectors = []
        hdf_handler = None
        channel_checker = None
        waveforms = None
        ctypes.CDLL("libc.so.6").malloc_trim(0)
        return JSONResponse(
            content,
            status_code=status.HTTP_201_CREATED,
            headers={"Location": f"/records/{record_id}"},
        )


@router.post(
    "/submit/manifest",
    summary="Submit a channel manifest file for ingestion into MongoDB",
    response_description="ID of the channel metadata document inserted/updated into DB",
    tags=["Ingestion"],
)
@endpoint_error_handling
async def submit_manifest(
    file: UploadFile,
    access_token: AuthoriseRoute,
    bypass_channel_check: bool = False,
):
    log.info("Submitting channel manifest file into database")
    log.debug("Filename: %s, Content: %s", file.filename, file.content_type)

    channel_manifest = ChannelManifest(file.file)
    await channel_manifest.validate(bypass_channel_check)

    await channel_manifest.insert()
    return JSONResponse(
        channel_manifest.data.id_,
        status_code=status.HTTP_201_CREATED,
    )
