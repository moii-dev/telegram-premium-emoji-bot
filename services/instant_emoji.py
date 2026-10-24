from services.image_processor import Options


class InstantEmoji:
    """Reuse the existing decoder, EXIF handling and image cache without filters."""

    def __init__(self, emojis):
        self.emojis = emojis

    async def create(self, uid, raw, batch=None, source_file_id=None):
        return await self.emojis.create(uid, raw, Options(layout="crop"), batch, source_file_id=source_file_id)
