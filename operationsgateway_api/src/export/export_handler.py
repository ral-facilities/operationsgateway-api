from abc import ABC, abstractmethod
import asyncio
from io import BytesIO, StringIO
import logging

from operationsgateway_api.src.config import Config
from operationsgateway_api.src.exceptions import ExportError
from operationsgateway_api.src.functions.type_transformer import TypeTransformer
from operationsgateway_api.src.functions.variable_transformer import VariableTransformer
from operationsgateway_api.src.models import (
    ChannelDtype,
    ChannelManifestModel,
    PartialChannels,
    PartialRecordModel,
    PartialWaveformChannelModel,
    WaveformChannelMetadataModel,
    WaveformModel,
)
from operationsgateway_api.src.records.float_image import FloatImage
from operationsgateway_api.src.records.image import Image
from operationsgateway_api.src.records.image_series import ImageSeries
from operationsgateway_api.src.records.record_retriever import RecordRetriever
from operationsgateway_api.src.records.vector import Vector
from operationsgateway_api.src.records.waveform import Waveform

log = logging.getLogger()


class ExportHandler(ABC):
    """
    The behaviour that every export format shares, subclassed for each format. It loops
    through the records, evaluating any functions and fetching the projected channels,
    and the subclasses write what was fetched to the export.
    """

    max_filesize_bytes = Config.config.export.max_filesize_bytes
    # Passed to `RecordRetriever` for the images that functions return
    return_raw_bit_depth = False

    def __init__(
        self,
        records_data: list[PartialRecordModel],
        channel_manifest: ChannelManifestModel,
        projection: list[str],
        lower_level: int,
        upper_level: int,
        limit_bit_depth: int,
        colourmap_name: str,
        functions: "list[dict[str, str]]",
        export_scalars: bool,
        export_strings: bool,
        export_images: bool,
        export_image_series: bool,
        export_float_images: bool,
        export_waveform_csvs: bool,
        export_waveform_images: bool,
        export_vector_csvs: bool,
        export_vector_images: bool,
    ) -> None:
        """
        Store all of the information that needs to be processed during the export
        """
        self.records_data = records_data
        self.channel_manifest = channel_manifest
        self.projection = projection
        self.lower_level = lower_level
        self.upper_level = upper_level
        self.limit_bit_depth = limit_bit_depth
        self.colourmap_name = colourmap_name
        self.export_scalars = export_scalars
        self.export_strings = export_strings
        self.export_images = export_images
        self.export_image_series = export_image_series
        self.export_float_images = export_float_images
        self.export_waveform_csvs = export_waveform_csvs
        self.export_waveform_images = export_waveform_images
        self.export_vector_csvs = export_vector_csvs
        self.export_vector_images = export_vector_images

        self.record_ids = []
        self.errors_file_in_memory = StringIO()

        self.functions = functions
        self.function_types = {}

        self.use_shotnum_in_filenames = Config.config.export.use_shotnum_in_filenames
        self.shotnums_by_record_id = self._get_shotnums_by_record_id()
        self.shotnum_naming = self._shotnum_naming_applies()

    @property
    @abstractmethod
    def extension(self) -> str:
        """
        The file extension of the export, without the dot, which ends the name of the
        downloaded file. For example `csv`, `zip` or `h5`.
        """

    @property
    @abstractmethod
    def media_type(self) -> str:
        """
        The media type of the export, which is sent as the `Content-Type` of the
        response. It is not always the standard one for the extension. For example
        `text/plain` (for `csv`), `application/zip` or `application/x-hdf5`.
        """

    def _shotnum_naming_applies(self) -> bool:
        """
        Whether shot numbers should be used to name this export.

        Shot numbers are only used when every record in the export has one. If any
        record is missing a shot number the whole export falls back to record IDs,
        rather than mixing the two in a single name such as
        "423648000000_to_20230605170000".
        """
        if not self.use_shotnum_in_filenames:
            return False

        return all(
            shotnum is not None for shotnum in self.shotnums_by_record_id.values()
        )

    def _get_shotnums_by_record_id(self) -> dict[str, int | str | None]:
        """This creates a look up table; IDs : shotnum, for example:
        {
            "20230605080000": 12345,
            "20230605080300": 12346,
            "20230605080600": None,
        }
        """
        shotnums = {}

        if self.use_shotnum_in_filenames:
            for record in self.records_data:
                # Records without metadata have no shot number.
                shotnum = None
                if record.metadata is not None:
                    shotnum = record.metadata.shotnum

                shotnums[record.id_] = shotnum

        return shotnums

    @staticmethod
    def _ensure_waveform_metadata(channel: PartialWaveformChannelModel) -> None:
        """Utility method for ensuring Waveform Metadata and units are not None."""
        if channel.metadata is None:
            channel.metadata = WaveformChannelMetadataModel(x_units="", y_units="")
        else:
            if channel.metadata.x_units is None:
                channel.metadata.x_units = ""
            if channel.metadata.y_units is None:
                channel.metadata.y_units = ""

    @property
    def original_image(self) -> bool:
        """If none of the false colour parameters are set then the original
        image is required.
        """
        return (
            self.lower_level == 0
            and self.upper_level == 255
            and self.limit_bit_depth == 8
            and self.colourmap_name is None
        )

    # NOTE: needs to be async as it is calling async methods to get image and waveform
    # files from disk
    async def process_records(self) -> None:
        """
        Loop through the records, processing each of the projected values and
        channels. The subclass sets up the export in `_start_export`, writes what each
        record returns in `_finish_export`, and writes the channels as they are
        fetched.
        """
        if self.functions:
            await self._init_function_types()

        self._start_export()
        tasks = []
        async with asyncio.TaskGroup() as task_group:
            for record_data in self.records_data:
                task = task_group.create_task(self._process_record(record_data))
                tasks.append(task)

        self._finish_export([task.result() for task in tasks])

    @abstractmethod
    def _start_export(self) -> None:
        """Called once the function types are known and before any record is processed,
        for the subclass to set up its export.
        """

    @abstractmethod
    def _finish_export(self, lines: list[str]) -> None:
        """Called once every record has been processed, with the string that
        `_process_record` returned for each of them, for the subclass to finish its
        export.
        """

    async def _init_function_types(self):
        """Before writing the CSV header, need to determine function return types so
        that any scalar functions can be included as columns. Functions only support
        scalar, waveform and image channels, so a function that uses any other type
        (vector, float image, string or image series) is left out of `self.functions`
        and an error message is added for it.
        """
        transformer = TypeTransformer()
        supported = []
        for function_dict in self.functions:
            name = function_dict["name"]
            expression = function_dict["expression"]

            variable_transformer = VariableTransformer()
            variable_transformer.evaluate(expression)
            unsupported_variable = None
            for variable in variable_transformer.variables:
                channel = self.channel_manifest.channels.get(variable)
                variable_type = (
                    channel.type_ if channel else self.function_types.get(variable)
                )
                if variable_type not in (None, "scalar", "waveform", "image"):
                    unsupported_variable = variable
                    unsupported_type = variable_type
                    break

            if unsupported_variable is not None:
                self.errors_file_in_memory.write(
                    f"Could not export function {name}: it uses the {unsupported_type} "
                    f"channel {unsupported_variable}, which functions do not support\n",
                )
                # Kept as the type so that projecting the function is skipped
                self.function_types[name] = unsupported_type
                continue

            self.function_types[name] = await transformer.evaluate(name, expression)
            supported.append(function_dict)

        self.functions = supported

    def _get_channel_name(self, projection) -> str:
        """
        Get the name of the channel from the search projection
        """
        if projection == "_id":
            # this is a special case
            return "ID"
        else:
            projection_parts = projection.split(".")
            if len(projection_parts) < 2:
                message = f"Projection '{projection}' did not include a second term"
                raise ExportError(message)

            return projection_parts[1]

    def _get_channel_type(self, channel_name: str) -> ChannelDtype:
        """Extracts the "type" for either a function or channel."""
        if channel_name in self.function_types:
            return self.function_types[channel_name]
        elif channel_name in self.channel_manifest.channels:
            return self.channel_manifest.channels[channel_name].type_
        else:
            message = f"'{channel_name}' is not a recognised channel or function name"
            raise ExportError(message)

    async def _process_record(self, record_data: PartialRecordModel) -> str:
        """
        Process an individual record asynchronously. If functions are defined, these are
        evaluated first. Any channels fetched as part of this are stored, and re-used
        if present in self.projection to reduce the number of requests. Each projection
        for this record is handled concurrently.
        """
        record_id = record_data.id_
        self.record_ids.append(record_id)
        raw_data = {}
        if self.functions:
            record_retriever = RecordRetriever(
                record=record_data,
                functions=self.functions,
                original_image=self.original_image,
                lower_level=self.lower_level,
                upper_level=self.upper_level,
                limit_bit_depth=self.limit_bit_depth,
                colourmap_name=self.colourmap_name,
                return_thumbnails=False,
                return_raw_bit_depth=self.return_raw_bit_depth,
            )
            await record_retriever.process_functions()
            raw_data = record_retriever.raw_data

        line = ""
        tasks = []
        async with asyncio.TaskGroup() as task_group:
            for proj in self.projection:
                coroutine = self._process_projection(record_data, raw_data, proj)
                task = task_group.create_task(coroutine)
                tasks.append(task)

        for task in tasks:
            line += task.result()

        return line

    async def _process_projection(
        self,
        record_data: PartialRecordModel,
        raw_data: dict[str, BytesIO | WaveformModel],
        proj: str,
    ) -> str:
        """
        Asynchronously process a single projection. This may be metadata or may be
        channel data which needs to be fetched, taking a non-trivial amount of time.
        """
        projection_parts = proj.split(".")
        if proj == "_id" or projection_parts[0] == "metadata":
            return self._process_metadata(record_data, proj)

        elif projection_parts[0] == "channels":
            # process one of the data channels
            return await self._process_data_channel(
                record_data.channels,
                record_data.id_,
                raw_data,
                projection_parts[1],
                "",
            )
        else:
            log.warning(
                "Unrecognised first projection part: %s",
                projection_parts[0],
            )
            return ""

    @abstractmethod
    def _process_metadata(self, record_data: PartialRecordModel, proj: str) -> str:
        """
        Process the projection of the record ID (`_id`) or of a field of the record
        metadata, returning what is to be added to the line of the record.
        """

    @abstractmethod
    def _process_value_channel(
        self,
        channel_type: str,
        channels: PartialChannels,
        record_id: str,
        channel_name: str,
        line: str,
    ) -> str:
        """
        Process a projected scalar or string channel, returning the line with what is
        to be added for it.
        """

    async def _process_data_channel(
        self,
        channels: PartialChannels,
        record_id: str,
        raw_data: dict[str, BytesIO | WaveformModel],
        channel_name: str,
        line: str,
    ) -> str:
        """
        Process a projected data channel.

        Scalar and string values are processed by `_process_value_channel`. Images,
        image series, float images, waveforms and vectors are fetched and written
        with `_write_channel`, when their respective export options are enabled.
        """
        channel_type = self._get_channel_type(channel_name)

        if channel_type in ("scalar", "string"):
            return self._process_value_channel(
                channel_type,
                channels,
                record_id,
                channel_name,
                line,
            )

        if channel_type == "image":
            await self._add_image(
                channels,
                record_id,
                raw_data,
                channel_name,
            )
            return line

        if channel_type == "image_series":
            await self._add_image_series(
                channels,
                record_id,
                channel_name,
            )
            return line

        if channel_type == "float_image":
            await self._add_float_image(
                channels,
                record_id,
                channel_name,
            )
            return line

        if channel_type == "waveform":
            await self._add_waveform(
                channels,
                record_id,
                raw_data,
                channel_name,
            )
            return line

        if channel_type == "vector":
            await self._add_vector(
                channels,
                record_id,
                channel_name,
            )
            return line

        log.warning(
            "Unrecognised channel type %r for channel %r",
            channel_type,
            channel_name,
        )

        return line

    async def _add_image(
        self,
        channels: PartialChannels,
        record_id: str,
        raw_data: dict[str, BytesIO],
        channel_name: str,
    ) -> None:
        """
        Get an image from disk (Echo) and write it to the export.
        Note that although there is no specific requirement for it, the export
        functionality supports the export of colour mapped images. As well as
        mirroring the signature of the /records endpoint, the get_image() function
        supports this so it is easy to pass the false colour parameters on if they are
        specified. If none of them are specified the original image is used.
        """
        if not self.export_images or channel_name not in channels:
            return

        log.info("Getting image to export: %s %s", record_id, channel_name)
        try:
            if channel_name in self.function_types:
                image_bytes = channels[channel_name].data
            elif channel_name in raw_data:
                if self.original_image:
                    image_bytes = raw_data[channel_name]
                else:
                    image_bytes = Image.apply_false_colour(
                        image_bytes=raw_data[channel_name],
                        original_image=self.original_image,
                        lower_level=self.lower_level,
                        upper_level=self.upper_level,
                        limit_bit_depth=self.limit_bit_depth,
                        colourmap_name=self.colourmap_name,
                    )
            else:
                image_bytes = await Image.get_image(
                    record_id=record_id,
                    channel_name=channel_name,
                    original_image=self.original_image,
                    lower_level=self.lower_level,
                    upper_level=self.upper_level,
                    limit_bit_depth=self.limit_bit_depth,
                    colourmap_name=self.colourmap_name,
                )

            await self._write_channel(record_id, channel_name, "png", image_bytes)

            self._check_size()

        except Exception:
            log.exception("Could not find image for %s %s", record_id, channel_name)
            self.errors_file_in_memory.write(
                f"Could not find image for {record_id} {channel_name}\n",
            )

    async def _add_image_series(
        self,
        channels: PartialChannels,
        record_id: str,
        channel_name: str,
    ) -> None:
        """
        Get an image series from Echo and write it to the export. The stored .npy is
        exported as it is, because thats how we store it
        """
        if not self.export_image_series or channel_name not in channels:
            return

        log.info("Getting image series to export: %s %s", record_id, channel_name)
        try:
            storage_bytes = await ImageSeries.get_bytes(record_id, channel_name)

            await self._write_channel(record_id, channel_name, "npy", storage_bytes)

            self._check_size()
        except Exception:
            self.errors_file_in_memory.write(
                f"Could not find image series for {record_id} {channel_name}\n",
            )

    async def _add_float_image(
        self,
        channels: PartialChannels,
        record_id: str,
        channel_name: str,
    ) -> None:
        """
        Get a float image from Echo and write it to the export.
        """
        if not self.export_float_images or channel_name not in channels:
            return

        log.info("Getting float image to export: %s %s", record_id, channel_name)
        try:
            storage_bytes = await FloatImage.get_bytes(record_id, channel_name)

            await self._write_channel(record_id, channel_name, "npz", storage_bytes)

            self._check_size()
        except Exception:
            self.errors_file_in_memory.write(
                f"Could not find float image for {record_id} {channel_name}\n",
            )

    async def _add_waveform(
        self,
        channels: PartialChannels,
        record_id: str,
        raw_data: dict[str, WaveformModel],
        channel_name: str,
    ) -> None:
        """
        Get the arrays of x and y values for a waveform and then either write them to a
        CSV file or create a rendered image of the waveform (or both) and write the
        created file(s) to the export.
        """
        export_waveforms = self.export_waveform_csvs or self.export_waveform_images
        if not export_waveforms or channel_name not in channels:
            return

        log.info(
            "Getting waveform to export: %s %s",
            record_id,
            channel_name,
        )
        channel = channels[channel_name]
        ExportHandler._ensure_waveform_metadata(channel)
        try:
            if channel_name in self.function_types:
                waveform_model = channel.data
            elif channel_name in raw_data:
                waveform_model = raw_data[channel_name]
            else:
                waveform_model = await Waveform.get_waveform(record_id, channel_name)
        except Exception:
            self.errors_file_in_memory.write(
                f"Could not find waveform for {record_id} {channel_name}\n",
            )
            # no point trying to process the waveform so return at this point
            return

        if self.export_waveform_csvs:
            num_points = len(waveform_model.x)
            waveform_csv_in_memory = StringIO()
            for point_num in range(num_points):
                waveform_csv_in_memory.write(
                    str(waveform_model.x[point_num])
                    + ","
                    + str(waveform_model.y[point_num])
                    + "\n",
                )
            csv_bytes = waveform_csv_in_memory.getvalue()

            await self._write_channel(record_id, channel_name, "csv", csv_bytes)

            self._check_size()

        if self.export_waveform_images:
            # if rendered trace images have been requested then add those
            waveform = Waveform(waveform_model)
            png_bytes = waveform.get_fullsize_png(
                x_label=channel.metadata.x_units,
                y_label=channel.metadata.y_units,
            )

            await self._write_channel(record_id, channel_name, "png", png_bytes)

            self._check_size()

    async def _add_vector(
        self,
        channels: PartialChannels,
        record_id: str,
        channel_name: str,
    ) -> None:
        """
        Get vector data from echo and write it to the export in CSV or PNG form.
        """
        export_vectors = self.export_vector_csvs or self.export_vector_images
        if not export_vectors or channel_name not in channels:
            return

        channel = channels[channel_name]
        labels = None
        if channel.metadata and channel.metadata.labels:
            labels = channel.metadata.labels

        log.info(
            "Getting vector to export: %s %s",
            record_id,
            channel_name,
        )
        try:
            vector_model = await Vector.get_vector(record_id, channel_name)
        except Exception:
            self.errors_file_in_memory.write(
                f"Could not find vector for {record_id} {channel_name}\n",
            )
            # no point trying to process the vector so return at this point
            return

        if self.export_vector_csvs:
            string_io = StringIO()
            if labels:
                for label, value in zip(labels, vector_model.data, strict=True):
                    string_io.write(f"{label},{value}\n")
            else:
                for value in vector_model.data:
                    string_io.write(f"{value}\n")

            data = string_io.getvalue()

            await self._write_channel(record_id, channel_name, "csv", data)

            self._check_size()

        if self.export_vector_images:
            vector = Vector(vector_model)
            vector_image = vector.get_fullsize_png(labels)

            await self._write_channel(record_id, channel_name, "png", vector_image)

            self._check_size()

    async def _write_channel(
        self,
        record_id: str,
        channel_name: str,
        extension: str,
        data: str | bytes,
    ) -> None:
        """
        Write the data of a fetched channel to the export. `extension` is the type of
        file the data is. Subclasses that export channels must implement this.
        """
        raise NotImplementedError

    def _check_size(self) -> None:
        """
        Check the size of the export against `max_filesize_bytes`. Subclasses that
        export channels must implement this.
        """
        raise NotImplementedError

    @abstractmethod
    def get_export_file_bytes(self) -> BytesIO | StringIO:
        """Return the file to be downloaded."""

    def get_filename_stem(self) -> str:
        """
        Create a suitable download filename using record IDs or, when
        use_shotnum_in_filenames is enabled, shot numbers.

        For a single record, include its record ID or shot number.
        For multiple records, include the IDs or shot numbers of the first
        and last records, ordered by record ID.

        If only a single channel is being exported, include its name.
        Note that this does not include the file extension.
        """
        first, last = self._get_first_last_record_ids()

        # Use the shot numbers belonging to the first and last records.
        if self.shotnum_naming:
            first = self._filename_identifier(first)

            if last is not None:
                last = self._filename_identifier(last)

        filename = first
        if last is not None:
            filename += "_to_" + last
        if len(self.projection) == 1:
            channel_name = self._get_channel_name(self.projection[0])
            filename += "_" + channel_name
        return filename

    def _filename_identifier(self, record_id: str) -> str:
        """
        The identifier to use for `record_id` in an export filename: its shot
        number when `shotnum_naming` applies, otherwise the record ID.
        """
        shotnum = self.shotnums_by_record_id.get(record_id)
        return record_id if shotnum is None else str(shotnum)

    def _get_first_last_record_ids(self) -> tuple[str, str]:
        """
        Get the first and last record IDs by ordering the list of record IDs and then
        returning the first and last items.
        """
        record_ids_sorted = sorted(self.record_ids)
        first = record_ids_sorted[0]
        if len(record_ids_sorted) == 1:
            last = None
        else:
            last = record_ids_sorted[-1]
        return first, last
