from typing import List
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class BrokerSettings(BaseSettings):
    """MQTT Broker configuration for bot communication."""
    
    host: str = Field(default="localhost", description="MQTT broker host")
    port: int = Field(default=1883, description="MQTT broker port")
    username: str = Field(default="admin", description="MQTT broker username")
    password: str = Field(default="password", description="MQTT broker password")

    model_config = SettingsConfigDict(env_prefix="BROKER_", extra="ignore")


class DatabaseSettings(BaseSettings):
    """Database configuration."""
    
    url: str = Field(
        default="postgresql+asyncpg://hbot:hummingbot-api@localhost:5432/hummingbot_api",
        description="Database connection URL"
    )

    model_config = SettingsConfigDict(env_prefix="DATABASE_", extra="ignore")


class MarketDataSettings(BaseSettings):
    """Market data feed manager configuration."""
    
    cleanup_interval: int = Field(
        default=300,
        description="How often to run feed cleanup in seconds"
    )
    feed_timeout: int = Field(
        default=600,
        description="How long to keep unused feeds alive in seconds"
    )

    model_config = SettingsConfigDict(env_prefix="MARKET_DATA_", extra="ignore")


class SecuritySettings(BaseSettings):
    """Security and authentication configuration."""
    
    username: str = Field(default="admin", description="API basic auth username")
    password: str = Field(default="admin", description="API basic auth password")
    debug_mode: bool = Field(default=True, description="Enable debug mode (disables auth)")
    config_password: str = Field(default="a", description="Bot configuration encryption password")

    model_config = SettingsConfigDict(
        env_prefix="",
        extra="ignore"  # Ignore extra environment variables
    )


class AWSSettings(BaseSettings):
    """AWS configuration for S3 archiving."""

    api_key: str = Field(default="", description="AWS API key")
    secret_key: str = Field(default="", description="AWS secret key")
    s3_default_bucket_name: str = Field(default="", description="Default S3 bucket for archiving")

    model_config = SettingsConfigDict(env_prefix="AWS_", extra="ignore")


class GatewaySettings(BaseSettings):
    """Gateway service configuration."""

    url: str = Field(
        default="http://localhost:15888",
        description="Gateway service URL (use 'http://gateway:15888' when running in Docker)"
    )

    model_config = SettingsConfigDict(env_prefix="GATEWAY_", extra="ignore")


class InfluxDBSettings(BaseSettings):
    """
    Bot monitoring with InfluxDB 3: bots write their heartbeats, prices, orders and PnL to InfluxDB, and the API
    watches the heartbeats and serves the /metrics endpoints. Off unless INFLUXDB_ENABLED is true.
    """

    enabled: bool = Field(default=False, description="Turn on bot monitoring with InfluxDB")
    url: str = Field(default="http://localhost:8181", description="InfluxDB URL as the API reaches it")
    bot_url: str = Field(
        default="http://localhost:8181",
        description="InfluxDB URL as the bots reach it (they run with host networking)"
    )
    token: str = Field(default="", description="InfluxDB admin token (printed by `make monitoring`)")
    bot_token: str = Field(
        default="",
        description="InfluxDB token given to the bots; they get the admin token if it is left out"
    )
    database: str = Field(default="hbot", description="Database the bots write to")
    retention: str = Field(default="14d", description="How long data is kept; applied each time the API starts")
    watcher_interval: float = Field(default=5.0, description="Seconds between bot health checks")
    process_timeout: float = Field(
        default=20.0,
        description="Seconds without a process heartbeat before a bot counts as down"
    )
    strategy_timeout: float = Field(
        default=10.0,
        description="Seconds without a strategy heartbeat before the strategy loop counts as down"
    )

    model_config = SettingsConfigDict(env_prefix="INFLUXDB_", extra="ignore")
class EmailSettings(BaseSettings):
    """SMTP settings for emailing script results. Same variable names as the dashboard's."""

    host: str = Field(default="", description="SMTP server host; email is disabled when empty")
    port: int = Field(default=587, description="SMTP port (465 = implicit TLS, otherwise STARTTLS)")
    username: str = Field(default="", description="SMTP login")
    password: str = Field(default="", description="SMTP password")
    use_tls: bool = Field(default=True, description="Use TLS (STARTTLS, or SSL on port 465)")
    from_email: str = Field(default="", description="Sender address; defaults to the username")
    timeout: int = Field(default=120, description="SMTP connection timeout in seconds")

    model_config = SettingsConfigDict(env_prefix="SMTP_", extra="ignore")

    @property
    def configured(self) -> bool:
        return bool(self.host and self.username and self.password)


class AppSettings(BaseSettings):
    """Main application settings."""
    
    # Static paths
    controllers_path: str = "bots/conf/controllers"
    controllers_module: str = "bots.controllers"
    password_verification_path: str = "credentials/master_account/.password_verification"
    
    # Environment-configurable settings
    logfire_environment: str = Field(
        default="dev",
        description="Logfire environment name"
    )
    
    # Account state update interval
    account_update_interval: int = Field(
        default=5,
        description="How often to update account states in minutes"
    )

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore"
    )


class Settings(BaseSettings):
    """Combined application settings."""

    broker: BrokerSettings = Field(default_factory=BrokerSettings)
    database: DatabaseSettings = Field(default_factory=DatabaseSettings)
    market_data: MarketDataSettings = Field(default_factory=MarketDataSettings)
    security: SecuritySettings = Field(default_factory=SecuritySettings)
    aws: AWSSettings = Field(default_factory=AWSSettings)
    gateway: GatewaySettings = Field(default_factory=GatewaySettings)
    influxdb: InfluxDBSettings = Field(default_factory=InfluxDBSettings)
    email: EmailSettings = Field(default_factory=EmailSettings)
    app: AppSettings = Field(default_factory=AppSettings)
    
    # Direct banned_tokens field to handle env parsing
    banned_tokens: List[str] = Field(
        default=["NAV", "ARS", "ETHW", "ETHF"],
        description="List of banned trading tokens"
    )

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        env_prefix="",
        extra="ignore"
    )


# Create global settings instance
settings = Settings()
