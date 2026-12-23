from abc import ABC, abstractmethod
from typing import Any


class AdsProvider(ABC):
    @abstractmethod
    async def sync_account_data(
        self,
        ads_account_id: int,
        days_back: int = 30,
        force: bool = False,
    ) -> Any:
        """Synchronize campaigns and performance data for an ads account."""
        pass

    @abstractmethod
    def search_brands(self, q: str = "") -> list[str]:
        pass
