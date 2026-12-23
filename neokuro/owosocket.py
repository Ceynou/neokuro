import base64
import json
from collections import deque
from collections.abc import Iterable, Iterator
from pathlib import Path
from typing import TypedDict

import websocket


# Pages sent before the first answer is back. neocr prepares the next page while it
# reads the current one, which needs a page waiting there.
IN_FLIGHT = 8


class OwocrResult(TypedDict):
    filename: str
    json_data: dict


class PageError(Exception):
    """The server could not read one page."""


class OwocrWebsocket:
    def __init__(self, port: int):
        try:
            self.websocket = websocket.WebSocket()
            self.websocket.connect(f"ws://127.0.0.1:{port}")
        except ConnectionRefusedError:
            raise ConnectionRefusedError(f"neocr/owocr server is not active on port {port}")
        self.queueing = self._supports_queueing()
        self.last_id = 0

    def _supports_queueing(self) -> bool:
        """Whether answers carry the id of their request (neocr); otherwise pages are sent one by one."""
        self.websocket.send(json.dumps({"type": "config", "action": "get"}))
        reply = _parse(self.websocket.recv())
        return isinstance(reply, dict) and bool(reply.get("request_ids"))

    def close(self):
        self.websocket.close()

    def process_images(self, paths: Iterable[Path]) -> Iterator[tuple[Path, OwocrResult | PageError]]:
        """The result, or the error, of each page in the order given."""
        if not self.queueing:
            for path in paths:
                yield path, self._process_one(path)
            return

        waiting: deque[tuple[int, Path]] = deque()
        answers: dict[int, dict] = {}
        remaining = iter(paths)
        exhausted = False
        while True:
            while not exhausted and len(waiting) < IN_FLIGHT:
                path = next(remaining, None)
                if path is None:
                    exhausted = True
                    break
                self.last_id += 1
                self.websocket.send(json.dumps({
                    "type": "ocr",
                    "id": self.last_id,
                    "output_format": "json",
                    "layout_masks": False,
                    "image": base64.b64encode(path.read_bytes()).decode("ascii"),
                }))
                waiting.append((self.last_id, path))
            if not waiting:
                return

            request_id, path = waiting[0]
            while request_id not in answers:
                self._receive(answers)
            waiting.popleft()
            yield path, _to_result(path, answers.pop(request_id))

    def _receive(self, answers: dict[int, dict]) -> None:
        message = _parse(self.websocket.recv())
        if not isinstance(message, dict) or "id" not in message:
            return  # Sent to every client, not an answer to one of our pages
        if message.get("type") == "ack":
            if message.get("accepted"):
                return
            message = {"type": "error", "message": "The server refused the page. Is it paused?"}
        # A refused page gets an error and then a negative ack: the first one says why.
        answers.setdefault(message["id"], message)

    def _process_one(self, path: Path) -> OwocrResult | PageError:
        self.websocket.send_binary(path.read_bytes())
        if self.websocket.recv() == "False":
            return PageError("The server refused the page. Is it paused?")
        return _to_result(path, _parse(self.websocket.recv()))


def _parse(message):
    try:
        return json.loads(message)
    except ValueError:
        return None


def _to_result(path: Path, answer) -> OwocrResult | PageError:
    if isinstance(answer, dict) and "image_properties" in answer:
        return {"filename": path.name, "json_data": answer}
    if isinstance(answer, dict) and answer.get("message"):
        return PageError(answer["message"])
    return PageError("The answer is not JSON OCR data. Is the server's output_format set to json?")
