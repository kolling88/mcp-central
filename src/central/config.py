"""Configuração lida de variáveis de ambiente (prefixo CENTRAL_) ou do arquivo .env."""

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_prefix="CENTRAL_", extra="ignore")

    database_url: str = "sqlite:///data/central.db"
    # pasta de dados: os pacotes das versões (pacotes/) e a conversa com o montador (montagem/) ficam aqui
    data_dir: str = "data"
    # chave mestra: cifra a chave que assina as licenças. Sem ela a central não sobe fora do modo de teste.
    secret_key: str = ""
    # endereço pelo qual os servidores dos clientes chegam à central (aparece nas instruções de ativação)
    public_url: str = ""
    host: str = "0.0.0.0"
    port: int = 10094
    # de quem aceitar o IP real do visitante (cabeçalho X-Forwarded-For). No docker-compose a porta só é publicada no
    # próprio servidor, atrás do proxy HTTPS, então vale "*"
    trusted_proxies: str = "127.0.0.1"
    # cookie da sessão só por HTTPS (desligue apenas em teste local)
    https_only: bool = True
    # de quanto em quanto tempo o agente do cliente manda o status (minutos)
    contact_minutes: int = 15
    # vigia da central: confere quem parou de chamar e envia os avisos por e-mail (os testes desligam)
    watcher_enabled: bool = True
    # quantos dias de histórico de status guardar por cliente
    history_days: int = 90


@lru_cache
def get_settings() -> Settings:
    return Settings()
