from datetime import datetime, timezone
from io import StringIO
import logging
from typing import Any

from operationsgateway_api.src.exceptions import ExportError
from operationsgateway_api.src.models import PartialChannels, PartialRecordModel
from operationsgateway_api.src.records.export_handler import ExportHandler

log = logging.getLogger()


class CsvExportHandler(ExportHandler):
    """
    Subclasses `ExportHandler` to export the records as a main CSV file, with a row for
    each record. The record ID, the metadata and the scalar and string channels are its
    columns. The other channels cannot be in a CSV file, so the export options for
    them should be false.
    """

    extension = "csv"
    media_type = "text/plain"

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.main_csv_file_in_memory = StringIO()

    def _start_export(self) -> None:
        """Writes the headings of the main CSV file."""
        self._create_main_csv_headers()

    def _finish_export(self, lines: list[str]) -> None:
        """Writes the line of each record to the main CSV file."""
        for line in lines:
            # don't put empty lines in the CSV file
            if line != "":
                self.main_csv_file_in_memory.write(line + "\n")

    def _create_main_csv_headers(self) -> None:
        """
        Process the projection (requested data-table columns) and add the
        necessary headings to the main CSV file.

        A projection can look like:
        ["metadata.shotnum", "channels.N_COMP_NF_IMAGE.data"]

        The column or channel name is the part between the first and second
        dots, such as "shotnum" or "N_COMP_NF_IMAGE".

        Metadata and record ID headings are always included. Channel headings
        are included only for scalar and string channels when their respective
        export options are enabled. Other channel types are exported as
        separate files and are not included in the main CSV.
        """
        line = ""

        for proj in self.projection:
            channel_name = self._get_channel_name(proj)
            projection_type = proj.split(".")[0]

            if projection_type == "channels":
                channel_type = self._get_channel_type(channel_name)

                if channel_type == "scalar" and self.export_scalars:
                    line = self._add_value_to_csv_line(line, channel_name)

                elif channel_type == "string" and self.export_strings:
                    line = self._add_value_to_csv_line(line, channel_name)

            elif projection_type == "metadata" or proj == "_id":
                # Make the timezone explicit in the exported CSV heading.
                if proj == "metadata.timestamp":
                    channel_name = "timestamp_utc"
                line = self._add_value_to_csv_line(line, channel_name)

        # don't put empty lines in the CSV file
        if line != "":
            self.main_csv_file_in_memory.write(line + "\n")

    def _process_metadata(self, record_data: PartialRecordModel, proj: str) -> str:
        """
        Returns the cell of the record ID or of the metadata field for the CSV line of
        the record.
        """
        if proj == "_id":
            return self._add_value_to_csv_line(
                line="",
                value=record_data.id_,
                verbose=True,
            )

        value = getattr(record_data.metadata, proj.split(".")[1], "")

        if proj == "metadata.timestamp" and isinstance(value, datetime):
            if value.tzinfo is None:
                # MongoDB returns timezone-naive datetimes representing UTC.
                # Attach UTC without changing the clock time.
                value = value.replace(tzinfo=timezone.utc)
            else:
                # Convert timezone-aware timestamps to UTC.
                value = value.astimezone(timezone.utc)

        return self._add_value_to_csv_line(
            line="",
            value=value,
            verbose=True,
        )

    def _process_value_channel(
        self,
        channel_type: str,
        channels: PartialChannels,
        record_id: str,
        channel_name: str,
        line: str,
    ) -> str:
        """
        Adds a scalar or string value to the main CSV line, when its respective export
        option is enabled.
        """
        if channel_type == "scalar" and not self.export_scalars:
            return line

        if channel_type == "string" and not self.export_strings:
            return line

        return self._add_channel_value_to_csv_line(
            channels,
            channel_name,
            line,
        )

    def _add_channel_value_to_csv_line(
        self,
        channels: PartialChannels,
        channel_name: str,
        line: str,
    ) -> str:
        """
        Add a scalar or string channel value to the main CSV line.
        """
        if channel_name in channels and channels[channel_name].data is not None:
            value = channels[channel_name].data
        else:
            value = ""

        return self._add_value_to_csv_line(
            line=line,
            value=value,
        )

    def _add_value_to_csv_line(
        self,
        line: str,
        value: Any,
        verbose: bool = False,
    ) -> str:
        """
        Helper function for writing values to CSV files
        """
        if verbose:
            log.debug("value: %s of type %s", value, type(value))

        if isinstance(value, list):
            # using semi colons so it doesn't mess up the CSV formatting
            value = ";".join(str(item) for item in value)

        if value is None or value == "":
            # leave cell empty in these cases
            return line + ","
        if isinstance(value, str):
            # put quotes round string values in case they contain a comma
            # which would upset the formatting
            return line + '"' + value + '"' + ","
        else:
            # just put the raw value into the CSV and
            # Excel should do its best to interpret the type
            return line + str(value) + ","

    def get_export_file_bytes(self) -> StringIO:
        """
        Return the main CSV file, which needs at least one of the scalar and string
        export options to be enabled.
        """
        if self.export_scalars or self.export_strings:
            return self.main_csv_file_in_memory
        else:
            raise ExportError("Nothing to export")
