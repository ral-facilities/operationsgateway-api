import io
import json
from zipfile import ZipFile

from fastapi.testclient import TestClient
import h5py
import numpy as np
from PIL import Image
import pytest

from test.conftest import (
    IMAGE_SERIES_CHANNEL_NAME,
    MARK_EPAC_TEST,
    RECORD_ID_05_0800,
    RECORD_ID_TMP,
)

# 3 frames of 2x2 pixels of 16 bit data (uint16)
FRAMES = np.array(
    [
        [[0, 255], [256, 4095]],
        [[65535, 1], [32768, 1024]],
        [[42, 128], [2048, 8192]],
    ],
    dtype=np.uint16,
)

# 3 frames of 2x2 pixels of 12 bit data.
FRAMES_12_BIT = np.array(
    [
        [[0, 255], [256, 4095]],
        [[4095, 1], [2048, 1024]],
        [[42, 128], [2048, 3000]],
    ],
    dtype=np.uint16,
)

# 3 frames of 2x2 pixels of 8 bit data (uint8).
FRAMES_8_BIT = np.array(
    [
        [[0, 255], [128, 64]],
        [[255, 1], [200, 100]],
        [[42, 128], [17, 230]],
    ],
    dtype=np.uint8,
)


def create_image_series_hdf_file(
    frames: np.ndarray = FRAMES,
    bit_depth: int | None = None,
) -> None:
    with h5py.File("test.h5", "w") as f:
        f.attrs.create("epac_ops_data_version", "1.0")
        record = f["/"]
        record.attrs.create("timestamp", "2020-04-07T14:28:16+00:00")
        record.attrs.create("shotnum", 366272, dtype="u8")
        record.attrs.create("active_area", "ea1")
        record.attrs.create("active_experiment", "90097341")

        image_series = record.create_group(IMAGE_SERIES_CHANNEL_NAME)
        image_series.attrs.create("channel_dtype", "image_series")
        image_series.attrs.create("frame_rate_hz", 100.0)
        # Defines whether the system infers it or not
        if bit_depth is not None:
            image_series.attrs.create("bit_depth", bit_depth)
        image_series.create_dataset("data", data=frames)


@MARK_EPAC_TEST
class TestGetImageSeriesFrame:
    @pytest.mark.parametrize(
        ("frames", "bit_depth", "expected_pixels", "expected_mode"),
        [
            # Stored as it was submitted, in a 16 bit PNG
            pytest.param(
                FRAMES,
                16,
                [[65535, 1], [32768, 1024]],
                "I;16",
                id="16 bit",
            ),
            # Each value is shifted up 4 bits (times 16) to fill the 16 bit PNG
            pytest.param(
                FRAMES_12_BIT,
                12,
                [[65520, 16], [32768, 16384]],
                "I;16",
                id="12 bit",
            ),
            # Stored as it was submitted, in an 8 bit PNG
            pytest.param(
                FRAMES_8_BIT,
                8,
                [[255, 1], [200, 100]],
                "L",
                id="8 bit",
            ),
        ],
    )
    def test_submit_series_success(
        self,
        reset_record_storage,
        test_app: TestClient,
        login_and_get_token,
        frames: np.ndarray,
        bit_depth: int,
        expected_pixels: list[list[int]],
        expected_mode: str,
    ):
        """
        Submit an HDF file containing an image series of 3 frames, then
        get the middle frame back through the API and check it is the right one,
        at each of the bit depths.
        """
        headers = {"Authorization": f"Bearer {login_and_get_token}"}
        # Here the bit depth is declared explicitly
        create_image_series_hdf_file(frames, bit_depth)

        with open("test.h5", "rb") as file:
            submit_response = test_app.post(
                "/submit/hdf",
                headers=headers,
                files={"file": ("test.h5", file)},
            )
        assert submit_response.status_code == 201, submit_response.text

        response = test_app.get(
            f"/image-series/{RECORD_ID_TMP}/{IMAGE_SERIES_CHANNEL_NAME}/frames/1",
            params={"original_image": True},
            headers=headers,
        )

        assert response.status_code == 200, response.text
        assert response.headers["content-type"] == "image/png"
        with Image.open(io.BytesIO(response.content)) as image:
            assert image.mode == expected_mode
            # Check the shift is correct
            np.testing.assert_array_equal(np.array(image), expected_pixels)
        # Check the sBIT chunk records the bit depth the data was submitted with
        assert response.content[response.content.find(b"sBIT") + 4] == bit_depth


@MARK_EPAC_TEST
class TestGetImageSeriesCrosshair:
    def test_get_middle_frame_crosshair(
        self,
        reset_record_storage,
        test_app: TestClient,
        login_and_get_token,
    ):
        """
        Submit an HDF file containing an image series of 3 frames, then
        get the crosshair for the middle frame at a given position and check the row
        and column are the pixels of that frame through that position.
        """
        headers = {"Authorization": f"Bearer {login_and_get_token}"}
        # No bit depth is given, so ingest infers 16 from the uint16 data
        create_image_series_hdf_file()

        with open("test.h5", "rb") as file:
            submit_response = test_app.post(
                "/submit/hdf",
                headers=headers,
                files={"file": ("test.h5", file)},
            )
        assert submit_response.status_code == 201, submit_response.text

        response = test_app.get(
            f"/image-series/{RECORD_ID_TMP}/{IMAGE_SERIES_CHANNEL_NAME}/frames/1/crosshair",
            params={"position": json.dumps([1, 0])},  # x is 1, y is 0
            headers=headers,
        )

        assert response.status_code == 200, response.text
        crosshair = response.json()

        row_pixels = crosshair["row"]["intensity"]["y"]
        column_pixels = crosshair["column"]["intensity"]["y"]

        assert crosshair["row"]["position"] == 0
        assert row_pixels == [65535, 1]
        assert crosshair["column"]["position"] == 1
        assert column_pixels == [1, 1024]


@MARK_EPAC_TEST
class TestExportImageSeries:
    def test_export_contents_success(
        self,
        reset_record_storage,
        test_app: TestClient,
        login_and_get_token,
    ):
        """
        Submit an HDF file containing an image series of 3 frames, then
        export the record and check the zip holds the whole series as a .npy file,
        alongside the csv, with the same frames that were submitted.
        """
        headers = {"Authorization": f"Bearer {login_and_get_token}"}
        # No bit depth is given, so ingest infers 16 from the uint16 data
        create_image_series_hdf_file()

        with open("test.h5", "rb") as file:
            submit_response = test_app.post(
                "/submit/hdf",
                headers=headers,
                files={"file": ("test.h5", file)},
            )
        assert submit_response.status_code == 201, submit_response.text

        export_response = test_app.get(
            "/export",
            params={
                "conditions": json.dumps({"_id": {"$eq": RECORD_ID_TMP}}),
                "projection": [
                    "metadata.timestamp",
                    f"channels.{IMAGE_SERIES_CHANNEL_NAME}",
                ],
                "export_image_series": True,
            },
            headers=headers,
        )

        assert export_response.status_code == 200, export_response.text
        assert export_response.headers["content-type"] == "application/zip"
        npy_filename = f"{RECORD_ID_TMP}_{IMAGE_SERIES_CHANNEL_NAME}.npy"

        with ZipFile(io.BytesIO(export_response.content)) as zip_file:
            assert sorted(zip_file.namelist()) == [f"{RECORD_ID_TMP}.csv", npy_filename]
            exported = np.load(zip_file.open(npy_filename))
        np.testing.assert_array_equal(exported, FRAMES)

    def test_export_excluded_by_option(
        self,
        reset_record_storage,
        test_app: TestClient,
        login_and_get_token,
    ):
        """
        Test to check that turning image export on and image series export off
        leaves out the series.
        """
        headers = {"Authorization": f"Bearer {login_and_get_token}"}
        # No bit depth is given, so ingest infers 16 from the uint16 data
        create_image_series_hdf_file()

        with open("test.h5", "rb") as file:
            submit_response = test_app.post(
                "/submit/hdf",
                headers=headers,
                files={"file": ("test.h5", file)},
            )
        assert submit_response.status_code == 201, submit_response.text

        export_response = test_app.get(
            "/export",
            params={
                "conditions": json.dumps({"_id": {"$eq": RECORD_ID_TMP}}),
                "projection": [
                    "metadata.timestamp",
                    f"channels.{IMAGE_SERIES_CHANNEL_NAME}",
                ],
                "export_images": True,
                "export_image_series": False,
            },
            headers=headers,
        )

        # Check the series is left out, so only the csv is returned and not a zip
        assert export_response.status_code == 200, export_response.text
        assert "text/plain" in export_response.headers["content-type"]

    @pytest.mark.parametrize(
        ("frames", "bit_depth", "expected_dtype"),
        [
            pytest.param(FRAMES, 16, np.uint16, id="16 bit"),
            pytest.param(FRAMES_12_BIT, 12, np.uint16, id="12 bit"),
            pytest.param(FRAMES_8_BIT, 8, np.uint8, id="8 bit"),
        ],
    )
    def test_export_hdf_success(
        self,
        reset_record_storage,
        test_app: TestClient,
        login_and_get_token,
        frames: np.ndarray,
        bit_depth: int,
        expected_dtype: type,
    ):
        """
        Submit an HDF file containing an image series of 3 frames, then export the
        record as HDF and check the series, read back from Echo, check it's in the
        file with the values it was submitted with, at each of the bit depths.
        """
        headers = {"Authorization": f"Bearer {login_and_get_token}"}
        create_image_series_hdf_file(frames, bit_depth)

        with open("test.h5", "rb") as file:
            submit_response = test_app.post(
                "/submit/hdf",
                headers=headers,
                files={"file": ("test.h5", file)},
            )
        assert submit_response.status_code == 201, submit_response.text

        export_response = test_app.get(
            "/export",
            params={
                "conditions": json.dumps({"_id": {"$eq": RECORD_ID_TMP}}),
                "projection": [f"channels.{IMAGE_SERIES_CHANNEL_NAME}"],
                "export_hdf": True,
            },
            headers=headers,
        )

        assert export_response.status_code == 200, export_response.text
        # Check the response is an HDF file named after the record and the channel
        assert export_response.headers["content-type"] == "application/x-hdf5"
        assert export_response.headers["content-disposition"] == (
            f'attachment; filename="{RECORD_ID_TMP}_{IMAGE_SERIES_CHANNEL_NAME}.h5"'
        )

        with h5py.File(io.BytesIO(export_response.content)) as hdf_file:
            # Check the file has a single group, for the record
            assert list(hdf_file) == [RECORD_ID_TMP]
            record_group = hdf_file[RECORD_ID_TMP]

            # Check the record metadata is in the attributes of the record group
            assert record_group.attrs["shotnum"] == 366272
            assert record_group.attrs["timestamp"] == "2020-04-07T14:28:16.000+00:00"
            assert record_group.attrs["active_area"] == "ea1"
            assert record_group.attrs["active_experiment"] == "90097341"

            # Check the channel group has the channel metadata as attributes
            channel_group = record_group[IMAGE_SERIES_CHANNEL_NAME]
            assert channel_group.attrs["channel_dtype"] == "image_series"
            assert channel_group.attrs["frame_rate_hz"] == 100.0
            assert channel_group.attrs["bit_depth"] == bit_depth
            assert list(channel_group) == ["data"]
            exported = channel_group["data"][()]

        # Check the dtype is the one it is stored with, and the frames are the values
        # that were submitted, not the values shifted up to fill the stored bits
        assert exported.dtype == expected_dtype
        np.testing.assert_array_equal(exported, frames)

    @pytest.mark.parametrize(
        "expression",
        [
            pytest.param("{channel}", id="Channel on its own"),
            pytest.param("{channel} + 1", id="Operation"),
            pytest.param("mean({channel})", id="Reductive"),
        ],
    )
    @pytest.mark.parametrize(
        ["channel_name", "channel_type"],
        [
            pytest.param("FE-204-NSS-WFS-COEF", "vector", id="Vector"),
            pytest.param("FE-204-NSS-WFS", "float_image", id="Float image"),
            pytest.param("ASTRA_CONTROL_MODE_STRING", "string", id="String"),
            pytest.param(IMAGE_SERIES_CHANNEL_NAME, "image_series", id="Image series"),
        ],
    )
    @pytest.mark.parametrize("export_hdf", [False, True], ids=["zip", "hdf"])
    def test_export_function_on_unsupported_channel_recorded_in_errors(
        self,
        test_app: TestClient,
        login_and_get_token,
        expression: str,
        channel_name: str,
        channel_type: str,
        export_hdf: bool,
    ):
        """
        Export a record with a projected function that uses a channel of a type that
        functions do not support, and check the export carries on, with the function
        left out and an error recorded for it, in both the zip and HDF formats.
        """
        export_response = test_app.get(
            "/export",
            params={
                "conditions": json.dumps({"_id": {"$eq": RECORD_ID_05_0800}}),
                "projection": ["metadata.timestamp", "channels.a"],
                "functions": json.dumps(
                    {
                        "name": "a",
                        "expression": expression.format(channel=channel_name),
                    },
                ),
                "export_hdf": export_hdf,
            },
            headers={"Authorization": f"Bearer {login_and_get_token}"},
        )

        assert export_response.status_code == 200, export_response.text
        expected_error = (
            f"Could not export function a: it uses the {channel_type} channel "
            f"{channel_name}, which functions do not support"
        )

        if export_hdf:
            with h5py.File(io.BytesIO(export_response.content)) as hdf_file:
                errors = [error.decode() for error in hdf_file["EXPORT_ERRORS"][()]]
                record_channels = list(hdf_file[RECORD_ID_05_0800])

            # Check the error is recorded in the file and the function is not in it
            assert errors == [expected_error]
            assert "a" not in record_channels
        else:
            with ZipFile(io.BytesIO(export_response.content)) as zip_file:
                errors = zip_file.read("EXPORT_ERRORS.txt").decode()

            # Check the error is recorded in the error file of the zip
            assert errors == f"{expected_error}\n"
