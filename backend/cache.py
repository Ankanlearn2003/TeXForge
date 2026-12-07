from collections import OrderedDict
from dataclasses import dataclass


@dataclass(frozen=True)
class CachedArtifact:
    content: bytes
    filename: str
    media_type: str
    warning: str = ""
    log: str = ""


class BuildCache:
    def __init__(self, max_items: int = 5, max_item_bytes: int = 5 * 1024 * 1024):
        self.max_items = max_items
        self.max_item_bytes = max_item_bytes
        self._store: OrderedDict[str, CachedArtifact] = OrderedDict()

    def get(self, key: str) -> CachedArtifact | None:
        item = self._store.get(key)
        if item is not None:
            self._store.move_to_end(key)
        return item

    def put(self, key: str, artifact: CachedArtifact) -> None:
        if len(artifact.content) > self.max_item_bytes:
            return
        self._store[key] = artifact
        self._store.move_to_end(key)
        while len(self._store) > self.max_items:
            self._store.popitem(last=False)
