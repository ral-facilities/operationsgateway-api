import csv
from datetime import datetime, timedelta, timezone
import io
from unittest.mock import AsyncMock, MagicMock, patch

import h5py
import numpy as np
from PIL import Image as PILImage
import pytest

from operationsgateway_api.src.channels.channel_manifest import ChannelManifest
from operationsgateway_api.src.config import Config
from operationsgateway_api.src.exceptions import ExportError
from operationsgateway_api.src.models import (
    ImageChannelMetadataModel,
    PartialImageChannelModel,
    PartialRecordModel,
    PartialScalarChannelModel,
    PartialStringChannelModel,
    PartialVectorChannelModel,
    PartialWaveformChannelModel,
    RecordMetadataModel,
    ScalarChannelMetadataModel,
    StringChannelMetadataModel,
    VectorChannelMetadataModel,
    VectorModel,
    WaveformChannelMetadataModel,
    WaveformModel,
)
from operationsgateway_api.src.records.export_handler import ExportHandler
from operationsgateway_api.src.records.hdf_export_handler import HdfExportHandler
from operationsgateway_api.src.records.zip_export_handler import ZipExportHandler

RECORD_ID = "20230605080000"


class TestExportHandler:
    @pytest.mark.parametrize(
        ["channel"],
        [
            pytest.param(PartialWaveformChannelModel()),
            pytest.param(
                PartialWaveformChannelModel(metadata=WaveformChannelMetadataModel()),
            ),
            pytest.param(
                PartialWaveformChannelModel(
                    metadata=WaveformChannelMetadataModel(
                        x_units="x_units",
                        y_units="y_units",
                    ),
                ),
            ),
        ],
    )
    def test_ensure_waveform_metadata(self, channel: PartialWaveformChannelModel):
        ExportHandler._ensure_waveform_metadata(channel=channel)
        assert channel.metadata is not None
        assert channel.metadata.x_units is not None
        assert channel.metadata.y_units is not None

    @pytest.mark.asyncio
    async def test_process_projection(self):
        proj = "unrecognised.projection"
        export_handler = ZipExportHandler(
            [],
            None,
            [],
            0,
            255,
            8,
            None,
            [],
            False,
            False,
            False,
            False,
            False,
            False,
            False,
            False,
            False,
        )
        assert await export_handler._process_projection(None, {}, proj) == ""

    @pytest.mark.asyncio
    async def test_process_string_channel_when_string_export_disabled(self):
        channel_name = "string-channel"

        channel_manifest = MagicMock()
        channel_manifest.channels = {
            channel_name: MagicMock(type_="string"),
        }

        export_handler = ZipExportHandler(
            records_data=[],
            channel_manifest=channel_manifest,
            projection=[],
            lower_level=0,
            upper_level=255,
            limit_bit_depth=8,
            colourmap_name="viridis",
            functions=[],
            export_scalars=True,
            export_strings=False,
            export_images=True,
            export_image_series=True,
            export_float_images=True,
            export_waveform_csvs=True,
            export_waveform_images=True,
            export_vector_csvs=True,
            export_vector_images=True,
        )

        existing_line = "existing content"

        result = await export_handler._process_data_channel(
            channels={},
            record_id="20230605080000",
            raw_data={},
            channel_name=channel_name,
            line=existing_line,
        )

        assert result == existing_line

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ["channel_name"],
        [
            pytest.param("FE-204-NSS-CAM-1", id="Image"),
            pytest.param("FE-204-NSS-SP", id="Waveform"),
            pytest.param("FE-204-NSS-WFS", id="Float image"),
            pytest.param("FE-204-NSS-WFS-COEF", id="Vector"),
        ],
    )
    async def test_process_channel_empty_channels(self, channel_name: str):
        """
        Test that with `channels={}` we do not raise any KeyErrors. Nothing to assert,
        just that the function runs without exception.
        """
        export_handler = ZipExportHandler(
            records_data=[],
            channel_manifest=await ChannelManifest.get_most_recent_manifest(),
            projection=[],
            lower_level=0,
            upper_level=255,
            limit_bit_depth=8,
            colourmap_name="viridis",
            functions=[],
            export_scalars=True,
            export_strings=True,
            export_images=True,
            export_image_series=True,
            export_float_images=True,
            export_waveform_images=True,
            export_waveform_csvs=True,
            export_vector_images=True,
            export_vector_csvs=True,
        )
        await export_handler._process_data_channel(
            channels={},
            record_id="20230605080300",
            raw_data={},
            channel_name=channel_name,
            line="",
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ["channel_name"],
        [
            pytest.param("FE-204-NSS-CAM-1", id="Image"),
            pytest.param("FE-204-NSS-SP", id="Waveform"),
            pytest.param("FE-204-NSS-WFS", id="Float image"),
            pytest.param("FE-204-NSS-WFS-COEF", id="Vector"),
        ],
    )
    async def test_process_channel_missing_objects(self, channel_name: str):
        export_handler = ZipExportHandler(
            records_data=[],
            channel_manifest=await ChannelManifest.get_most_recent_manifest(),
            projection=[],
            lower_level=0,
            upper_level=255,
            limit_bit_depth=8,
            colourmap_name="viridis",
            functions=[],
            export_scalars=True,
            export_strings=True,
            export_images=True,
            export_image_series=True,
            export_float_images=True,
            export_waveform_images=True,
            export_waveform_csvs=True,
            export_vector_images=True,
            export_vector_csvs=True,
        )
        await export_handler._process_data_channel(
            channels={channel_name: MagicMock()},
            record_id="19700101000000",
            raw_data={},
            channel_name=channel_name,
            line="",
        )
        errors = export_handler.errors_file_in_memory.getvalue()
        assert errors.startswith("Could not find")
        assert errors.endswith(f"19700101000000 {channel_name}\n")

    # Check UTC headings and timestamp formatting for both EPAC and Gemini.
    # They should now display the '+00:00' to indicate utc
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ["timestamp", "expected_timestamp"],
        [
            pytest.param(
                datetime(2023, 6, 5, 8, 0, 0),
                "2023-06-05 08:00:00+00:00",
                id="naive-timestamp",
            ),
            pytest.param(
                datetime(2023, 6, 5, 8, 0, 0, 123000),
                "2023-06-05 08:00:00.123000+00:00",
                id="fractional-seconds",
            ),
            pytest.param(
                datetime(2023, 6, 5, 8, 0, 0, tzinfo=timezone.utc),
                "2023-06-05 08:00:00+00:00",
                id="already-utc",
            ),
            pytest.param(
                datetime(
                    2023,
                    6,
                    5,
                    0,
                    30,
                    0,
                    tzinfo=timezone(timedelta(hours=1)),
                ),
                "2023-06-04 23:30:00+00:00",
                id="convert-to-utc-across-midnight",
            ),
        ],
    )
    async def test_csv_timestamp_utc(self, timestamp, expected_timestamp):
        """Check the UTC heading, offset, conversion and timestamp precision."""
        export_handler = ZipExportHandler(
            records_data=[],
            channel_manifest=None,
            projection=["metadata.timestamp"],
            lower_level=0,
            upper_level=255,
            limit_bit_depth=8,
            colourmap_name=None,
            functions=[],
            export_scalars=True,
            export_strings=False,
            export_images=False,
            export_image_series=False,
            export_float_images=False,
            export_waveform_csvs=False,
            export_waveform_images=False,
            export_vector_csvs=False,
            export_vector_images=False,
        )

        # Supply the timestamp directly to test its export formatting.
        record = MagicMock()
        record.metadata.timestamp = timestamp

        try:
            export_handler._create_main_csv_headers()
            assert export_handler.main_csv_file_in_memory.getvalue() == (
                '"timestamp_utc",\n'
            )

            result = await export_handler._process_projection(
                record,
                {},
                "metadata.timestamp",
            )
            assert result == f"{expected_timestamp},"
        finally:
            export_handler.zip_file.close()


class TestExportTags:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "tags, expected_cell",
        [
            pytest.param(["tripped"], '"tripped",', id="one tag"),
            pytest.param(
                ["tripped", "failed"],
                '"tripped;failed",',
                id="several tags in one cell",
            ),
            pytest.param(None, ",", id="no tags"),
            pytest.param([], ",", id="empty tags"),
        ],
    )
    async def test_csv_tags(self, tags, expected_cell):
        export_handler = ZipExportHandler(
            records_data=[],
            channel_manifest=None,
            projection=["metadata.tags"],
            lower_level=0,
            upper_level=255,
            limit_bit_depth=8,
            colourmap_name=None,
            functions=[],
            export_scalars=True,
            export_strings=False,
            export_images=False,
            export_image_series=False,
            export_float_images=False,
            export_waveform_csvs=False,
            export_waveform_images=False,
            export_vector_csvs=False,
            export_vector_images=False,
        )

        # Supply the tags directly to test their export formatting.
        record = MagicMock()
        record.metadata.tags = tags

        try:
            export_handler._create_main_csv_headers()

            # Check the heading, and that the tags stay in a single CSV cell
            assert export_handler.main_csv_file_in_memory.getvalue() == '"tags",\n'
            result = await export_handler._process_projection(
                record,
                {},
                "metadata.tags",
            )
            assert result == expected_cell

            # Check a CSV parser reads the tags as one cell, followed by the empty cell
            # the trailing comma leaves
            assert next(csv.reader(io.StringIO(result))) == [";".join(tags or []), ""]
        finally:
            export_handler.zip_file.close()


def get_hdf_export_handler(
    channels: dict,
    channel_types: dict[str, str],
    projection: list[str],
    **metadata,
) -> HdfExportHandler:
    """Returns a handler for a record with the channels, whose types are given."""
    record = PartialRecordModel(
        _id=RECORD_ID,
        metadata=RecordMetadataModel(**metadata),
        channels=channels,
    )
    channel_manifest = MagicMock()
    channel_manifest.channels = {
        name: MagicMock(type_=channel_type)
        for name, channel_type in channel_types.items()
    }
    return HdfExportHandler([record], channel_manifest, projection, [])


class TestHdfExportHandler:
    @pytest.fixture(autouse=True)
    def use_record_ids_in_names(self, monkeypatch):
        """Name the record groups by record ID, whichever facility is configured."""
        monkeypatch.setattr(Config.config.export, "use_shotnum_in_filenames", False)

    def test_get_projection(self):
        projection = [
            "metadata.shotnum",
            "channels.A.data",
            "channels.A",
            "channels.B.metadata",
        ]

        # Check all of the metadata, and each channel's fields once, are projected
        assert HdfExportHandler.get_projection(projection) == [
            "metadata",
            "channels.A.metadata",
            "channels.A.data",
            "channels.A.shape",
            "channels.B.metadata",
            "channels.B.data",
            "channels.B.shape",
        ]

    @pytest.mark.asyncio
    async def test_process_records_values(self):
        """Export the metadata and a scalar and a string channel of a record."""
        export_handler = get_hdf_export_handler(
            channels={
                "SCALAR": PartialScalarChannelModel(
                    metadata=ScalarChannelMetadataModel(units="mJ"),
                    data=1.5,
                ),
                "STRING": PartialStringChannelModel(
                    metadata=StringChannelMetadataModel(),
                    data="EX",
                ),
            },
            channel_types={"SCALAR": "scalar", "STRING": "string"},
            projection=["metadata.shotnum", "channels.SCALAR", "channels.STRING"],
            shotnum=12345,
            timestamp=datetime(2023, 6, 5, 8, 0, 0),
            active_area="ea1",
        )

        await export_handler.process_records()

        with h5py.File(export_handler.get_export_file_bytes()) as hdf_file:
            # Check the record group has the metadata as attributes, and leaves out
            # the metadata that is not set
            record_group = hdf_file[RECORD_ID]
            assert record_group.attrs["shotnum"] == 12345
            assert record_group.attrs["timestamp"] == "2023-06-05T08:00:00.000+00:00"
            assert record_group.attrs["active_area"] == "ea1"
            assert "active_experiment" not in record_group.attrs

            # Check each channel is a group with its type, metadata and data
            scalar_group = record_group["SCALAR"]
            assert scalar_group.attrs["channel_dtype"] == "scalar"
            assert scalar_group.attrs["units"] == "mJ"
            assert scalar_group["data"][()] == 1.5
            string_group = record_group["STRING"]
            assert string_group.attrs["channel_dtype"] == "string"
            assert string_group["data"].asstr()[()] == "EX"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ["stored", "bit_depth", "expected"],
        [
            pytest.param(
                np.array([[0, 1], [256, 65535]], dtype=np.uint16),
                16,
                np.array([[0, 1], [256, 65535]], dtype=np.uint16),
                id="16 bit",
            ),
            # 12 bit values are stored shifted up 4 bits, so multiplied by 16
            pytest.param(
                np.array([[0, 255], [256, 4095]], dtype=np.uint16) * 16,
                12,
                np.array([[0, 255], [256, 4095]], dtype=np.uint16),
                id="12 bit",
            ),
            pytest.param(
                np.array([[0, 1], [128, 255]], dtype=np.uint8),
                8,
                np.array([[0, 1], [128, 255]], dtype=np.uint8),
                id="8 bit",
            ),
        ],
    )
    async def test_process_records_image(self, stored, bit_depth, expected):
        """Export an image that Echo returns as a PNG of the stored values."""
        png = io.BytesIO()
        PILImage.fromarray(stored).save(png, format="PNG")
        export_handler = get_hdf_export_handler(
            channels={
                "IMAGE": PartialImageChannelModel(
                    metadata=ImageChannelMetadataModel(bit_depth=bit_depth),
                ),
            },
            channel_types={"IMAGE": "image"},
            projection=["channels.IMAGE"],
        )

        with patch(
            "operationsgateway_api.src.records.export_handler.Image.get_image",
            new=AsyncMock(return_value=png.getvalue()),
        ):
            await export_handler.process_records()

        with h5py.File(export_handler.get_export_file_bytes()) as hdf_file:
            image_group = hdf_file[RECORD_ID]["IMAGE"]
            data = image_group["data"][()]

            # Check the type and bit depth are attributes
            assert image_group.attrs["channel_dtype"] == "image"
            assert image_group.attrs["bit_depth"] == bit_depth

        # Check the values are the ones that were ingested, in the stored dtype
        assert data.dtype == expected.dtype
        np.testing.assert_array_equal(data, expected)

    @pytest.mark.asyncio
    async def test_process_records_waveform_and_vector(self):
        """Export a waveform and a vector, which Echo returns as models."""
        export_handler = get_hdf_export_handler(
            channels={
                "WAVEFORM": PartialWaveformChannelModel(
                    metadata=WaveformChannelMetadataModel(x_units="ns", y_units="mV"),
                ),
                "VECTOR": PartialVectorChannelModel(
                    metadata=VectorChannelMetadataModel(
                        units="um",
                        labels=["x", "y"],
                    ),
                ),
            },
            channel_types={"WAVEFORM": "waveform", "VECTOR": "vector"},
            projection=["channels.WAVEFORM", "channels.VECTOR"],
        )

        with (
            patch(
                "operationsgateway_api.src.records.export_handler.Waveform"
                ".get_waveform",
                new=AsyncMock(
                    return_value=WaveformModel(x=[0.0, 1.0, 2.0], y=[5.0, 6.0, 7.0]),
                ),
            ),
            patch(
                "operationsgateway_api.src.records.export_handler.Vector.get_vector",
                new=AsyncMock(return_value=VectorModel(data=[1.5, 2.5])),
            ),
        ):
            await export_handler.process_records()

        with h5py.File(export_handler.get_export_file_bytes()) as hdf_file:
            # Check the waveform has its units, and its x and y as float arrays
            waveform_group = hdf_file[RECORD_ID]["WAVEFORM"]
            assert waveform_group.attrs["channel_dtype"] == "waveform"
            assert waveform_group.attrs["x_units"] == "ns"
            assert waveform_group.attrs["y_units"] == "mV"
            assert waveform_group["x"].dtype == np.float64
            np.testing.assert_array_equal(waveform_group["x"][()], [0.0, 1.0, 2.0])
            np.testing.assert_array_equal(waveform_group["y"][()], [5.0, 6.0, 7.0])

            # Check the vector has its units and labels, and its data as float64
            vector_group = hdf_file[RECORD_ID]["VECTOR"]
            assert vector_group.attrs["channel_dtype"] == "vector"
            assert vector_group.attrs["units"] == "um"
            assert list(vector_group.attrs["labels"]) == ["x", "y"]
            assert vector_group["data"].dtype == np.float64
            np.testing.assert_array_equal(vector_group["data"][()], [1.5, 2.5])

    @pytest.mark.asyncio
    async def test_process_records_fetch_failure(self):
        """Export a waveform that Echo cannot return, and check the failure is
        recorded and the export carries on."""
        export_handler = get_hdf_export_handler(
            channels={
                "WAVEFORM": PartialWaveformChannelModel(
                    metadata=WaveformChannelMetadataModel(),
                ),
            },
            channel_types={"WAVEFORM": "waveform"},
            projection=["channels.WAVEFORM"],
        )

        with patch(
            "operationsgateway_api.src.records.export_handler.Waveform.get_waveform",
            new=AsyncMock(side_effect=Exception("Not found")),
        ):
            await export_handler.process_records()

        with h5py.File(export_handler.get_export_file_bytes()) as hdf_file:
            errors = [error.decode() for error in hdf_file["EXPORT_ERRORS"][()]]
            channels = list(hdf_file[RECORD_ID])

        # Check the failure is in the error dataset and the channel is not in the file
        assert errors == [f"Could not find waveform for {RECORD_ID} WAVEFORM"]
        assert channels == []

    @pytest.mark.asyncio
    async def test_process_records_over_size_limit(self):
        """Check an export over the maximum file size is rejected."""
        export_handler = get_hdf_export_handler(
            channels={"SCALAR": PartialScalarChannelModel(data=1.5)},
            channel_types={"SCALAR": "scalar"},
            projection=["channels.SCALAR"],
        )

        with patch.object(ExportHandler, "max_filesize_bytes", 1):
            with pytest.raises(ExportError, match="Too much data requested"):
                await export_handler.process_records()
