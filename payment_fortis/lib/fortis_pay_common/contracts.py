from abc import ABC, abstractmethod


class ConfigProviderInterface(ABC):

    @abstractmethod
    def get_user_id(self) -> str:
        pass

    @abstractmethod
    def get_user_api_key(self) -> str:
        pass

    @abstractmethod
    def get_developer_id(self) -> str:
        pass

    @abstractmethod
    def get_api_url(self) -> str:
        pass

    @abstractmethod
    def get(self, key: str, default=None):
        pass
