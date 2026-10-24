from io import BytesIO


class LimitedBuffer(BytesIO):
    """Enforce the download budget even if remote metadata understates file size."""

    def __init__(self, limit):
        super().__init__()
        self.limit = limit

    def write(self, data):
        if self.tell() + len(data) > self.limit:
            raise ValueError("Превышен допустимый размер файла.")
        return super().write(data)
