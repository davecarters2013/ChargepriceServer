from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    host: str = "0.0.0.0"
    port: int = 8000
    data_dir: Path = BASE_DIR / "data"
    cards_config_path: Path = BASE_DIR / "config" / "my_cards.json"
    api_token: str = ""

    chargeprice_email: str = ""
    chargeprice_password: str = ""

    default_vehicle_brand: str = "Skoda"
    default_vehicle_model: str = "Enyaq iV"
    default_vehicle_variant: str = "80x 2023"

    default_start_soc: int = 20
    default_target_soc: int = 80
    default_min_power_kw: float = 50.0
    default_plug: str = "CCS"

    headless: bool = True
    navigation_timeout_ms: int = 30000
    browser_executable_path: str = ""

    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )


settings = Settings()
