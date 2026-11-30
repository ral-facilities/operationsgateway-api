import asyncio
from io import BytesIO, StringIO
import logging
import zipfile

from operationsgateway_api.src.exceptions import ExportError
from operationsgateway_api.src.records.csv_export_handler import CsvExportHandler
from operationsgateway_api.src.records.export_handler import ExportHandler

log = logging.getLogger()


class ZipExportHandler(CsvExportHandler):
    """
    Subclasses `CsvExportHandler` to export the other channels as files in a zip file,
    along with the main CSV file. If no files were written to the zip file, which
    happens when no other channels were requested or found, the main CSV file is
    returned on its own.
    """

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.zip_file_in_memory = BytesIO()
        self.zip_file = zipfile.ZipFile(
            self.zip_file_in_memory,
            "a",
            zipfile.ZIP_DEFLATED,
            False,
        )
        self.zip_lock = asyncio.Lock()

    @property
    def extension(self) -> str:
        """`zip`, or `csv` when only the main CSV file is returned."""
        return "zip" if len(self.zip_file.infolist()) > 0 else super().extension

    @property
    def media_type(self) -> str:
        """The type of the zip file, or of the main CSV file when that is returned."""
        if len(self.zip_file.infolist()) > 0:
            return "application/zip"

        return super().media_type

    def _finish_export(self, lines: list[str]) -> None:
        """
        Writes the main CSV file, then adds it and the file of errors to the zip file
        if files were exported, and closes the zip file.
        """
        super()._finish_export(lines)

        self._add_main_csv_file_to_zip()
        self._add_messages_file_to_zip()

        # end of adding files to the zip file
        # close the file to finish writing the directory entry etc.
        self.zip_file.close()

    def _add_main_csv_file_to_zip(self):
        """
        If other files have been exported and therefore a zip file is being prepared
        for export then add the CSV file to the zip file.
        """
        if self.export_scalars or self.export_strings:
            if (
                len(self.zip_file.infolist()) > 0
                and len(self.main_csv_file_in_memory.getvalue()) > 0
            ):
                self.zip_file.writestr(
                    f"{self.get_filename_stem()}.csv",
                    self.main_csv_file_in_memory.getvalue(),
                )
                self._check_size()

    def _add_messages_file_to_zip(self):
        """
        Add a file listing any errors that might be useful to the user to the zip such
        as any files or waveforms that were not found.
        """
        errors_str = self.errors_file_in_memory.getvalue()
        if len(errors_str) > 0:
            self.zip_file.writestr(
                "EXPORT_ERRORS.txt",
                errors_str,
            )
            log.error("Returning export errors file containing: \n%s", errors_str)

    def get_export_file_bytes(self) -> BytesIO | StringIO:
        """
        Return either the main CSV file or the zip file depending on what data channels
        have been requested
        """
        if len(self.zip_file.infolist()) > 0:
            return self.zip_file_in_memory

        return super().get_export_file_bytes()

    def _check_size(self) -> None:
        """
        Check that the zip file being created in memory is under a maximum size
        specified by a config parameter, otherwise raise an exception
        """
        nbytes = self.zip_file_in_memory.getbuffer().nbytes
        log.info("Zip file size: %d", nbytes)
        if nbytes > ExportHandler.max_filesize_bytes:
            raise ExportError(
                "Too much data requested. Reduce either the number of records or "
                "channels requested, or both.",
            )

    async def _write_channel(
        self,
        record_id: str,
        channel_name: str,
        extension: str,
        data: str | bytes,
    ) -> None:
        """
        Write the data of a fetched channel to the zip file, as a file named after the
        record and the channel.
        """
        # Build the channel filename
        filename = f"{record_id}_{channel_name}.{extension}"

        if self.shotnum_naming:
            identifier = self._filename_identifier(record_id)
            filename = f"{identifier}_{channel_name}.{extension}"

        """
        As a precaution, lock access to the zip_file to prevent simultaneous access.
        This might not be strictly necessary as zip_file has it's own (synchronous)
        lock, and since writestr is synchronous then the async event loop should not be
        awaiting the outcome of one ongoing writestr while it performs another writestr.
        """
        async with self.zip_lock:
            self.zip_file.writestr(filename, data)
