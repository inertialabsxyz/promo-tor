"""An in-memory `AssetStore` (architecture §12, §17). No test reaches a real object store.

It keeps what the public would see (`objects`) and every call that changed it (`puts`,
`deletes`), and can be told to fail.
"""

from dataclasses import dataclass

from promotor.hosting.store import AssetStoreError

PUBLIC_BASE_URL = "https://assets.test"


@dataclass(frozen=True)
class StoredObject:
    data: bytes
    content_type: str


@dataclass(frozen=True)
class Put:
    key: str
    data: bytes
    content_type: str


class FakeAssetStore:
    def __init__(self, public_base_url: str = PUBLIC_BASE_URL) -> None:
        self.public_base_url = public_base_url
        self.objects: dict[str, StoredObject] = {}
        self.puts: list[Put] = []
        self.deletes: list[str] = []
        # How many of the next calls fail before the store answers again.
        self.failures = 0
        # Keys the store refuses to `put`, while it answers every other call.
        self.refused_keys: set[str] = set()
        # The next `put` stores the object and then raises this, as if the process had died
        # before the store's answer arrived.
        self.lose_response: BaseException | None = None

    def fail(self, times: int = 1) -> None:
        self.failures = times

    def text(self, key: str) -> str:
        return self.objects[key].data.decode("utf-8")

    def puts_of(self, key: str) -> list[Put]:
        return [put for put in self.puts if put.key == key]

    def _maybe_fail(self) -> None:
        if self.failures > 0:
            self.failures -= 1
            raise AssetStoreError("the fake asset store is unavailable")

    async def put(self, key: str, data: bytes, content_type: str) -> None:
        self._maybe_fail()
        if key in self.refused_keys:
            raise AssetStoreError("the fake asset store refused the upload")
        self.puts.append(Put(key, data, content_type))
        self.objects[key] = StoredObject(data, content_type)
        if self.lose_response is not None:
            error, self.lose_response = self.lose_response, None
            raise error

    async def delete(self, key: str) -> None:
        self._maybe_fail()
        self.deletes.append(key)
        self.objects.pop(key, None)

    async def exists(self, key: str) -> bool:
        self._maybe_fail()
        return key in self.objects

    async def get(self, key: str) -> bytes | None:
        self._maybe_fail()
        stored = self.objects.get(key)
        return stored.data if stored else None

    def public_url(self, key: str) -> str:
        return f"{self.public_base_url}/{key}"
