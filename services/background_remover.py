import threading


class BackgroundRemover:
    """Lazy ONNX session; serialize inference to bound peak RAM and CPU usage."""

    def __init__(self, model="u2net"):
        self.model = model
        self.session = None
        self.lock = threading.Lock()

    def remove(self, image):
        from rembg import new_session, remove

        with self.lock:
            if self.session is None:
                self.session = new_session(self.model)
            return remove(image, session=self.session, post_process_mask=True).convert("RGBA")
