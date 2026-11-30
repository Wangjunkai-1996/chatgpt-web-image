"""Stream and spool multipart image edits within configured byte limits."""
import anyio.to_thread
from python_multipart import MultipartParser
from python_multipart.multipart import parse_options_header
from starlette.datastructures import FormData
from starlette.formparsers import MultiPartException, MultiPartParser


class _TooLarge(MultiPartException):
    pass


class _EditMultipartParser(MultiPartParser):
    """Keep Starlette's spooled files while bounding file data during parsing."""

    complete = False
    _total_bytes = 0

    def __init__(self, *args, max_file_bytes, max_total_bytes, **kwargs):
        super().__init__(*args, **kwargs)
        self.max_file_bytes = max_file_bytes
        self.max_total_bytes = max_total_bytes

    def on_part_begin(self):
        super().on_part_begin()
        self._part_bytes = self._header_bytes = 0

    def on_header_field(self, data, start, end):
        self._header_bytes += end - start
        if self._header_bytes > 8192:
            raise MultiPartException("multipart headers exceed limit")
        super().on_header_field(data, start, end)

    def on_header_value(self, data, start, end):
        self._header_bytes += end - start
        if self._header_bytes > 8192:
            raise MultiPartException("multipart headers exceed limit")
        super().on_header_value(data, start, end)

    def on_part_data(self, data, start, end):
        if self._current_part.file is not None:
            self._part_bytes += end - start
            self._total_bytes += end - start
            if self._part_bytes > self.max_file_bytes or self._total_bytes > self.max_total_bytes:
                raise _TooLarge("reference upload exceeds byte limit")
        super().on_part_data(data, start, end)

    def on_end(self):
        self.complete = True
        super().on_end()

    async def parse(self):
        _, options = parse_options_header(self.headers["content-type"])
        boundary = options.get(b"boundary", b"")
        if not 1 <= len(boundary) <= 200:
            raise MultiPartException("invalid multipart boundary")
        self._charset = options.get(b"charset", b"utf-8").decode("latin-1")
        names = ("on_part_begin", "on_part_data", "on_part_end", "on_header_field",
                 "on_header_value", "on_header_end", "on_headers_finished", "on_end")
        parser = MultipartParser(boundary, {name: getattr(self, name) for name in names})
        async for chunk in self.stream:
            # Parsing large chunks and header callbacks must not block health/API
            # traffic. Retain Starlette's spooling and its part-count safeguards.
            await anyio.to_thread.run_sync(parser.write, chunk)
            for part, data in self._file_parts_to_write:
                await part.file.write(data)
            for part in self._file_parts_to_finish:
                await part.file.seek(0)
            self._file_parts_to_write.clear()
            self._file_parts_to_finish.clear()
        await anyio.to_thread.run_sync(parser.finalize)
        return FormData(self.items)
