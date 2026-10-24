class GifConverter:
    """GIF stays animated through VP9 conversion; never masquerades as TGS."""

    def __init__(self, video):
        self.video = video

    async def convert(self, source, target, start=0.0, duration=3.0):
        return await self.video.convert(source, target, start, duration)
