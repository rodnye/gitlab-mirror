# gitlab-mirror

Espejo periódico de una organización de GitHub (repos privados incluidos) hacia un grupo de GitLab
auto-hospedado. Solo ramas y tags. Mantiene un clon bare local por repo en `./data/repos`.

## Uso

```bash
cp .env.example .env      # completa las variables obligatorias
docker compose up -d --build
docker compose logs -f
```

## Variables obligatorias

| Variable | Descripción |
|---|---|
| `GITHUB_ORG` | Organización de GitHub a replicar |
| `GITHUB_TOKEN` | PAT con acceso de lectura a los repos (classic: scope `repo`; fine-grained: Contents + Metadata en modo lectura). Si la org usa SSO, autoriza el token |
| `GITLAB_URL` | URL base de tu GitLab, sin barra final |
| `GITLAB_TOKEN` | PAT de GitLab con scope `api` y permiso para crear proyectos en el grupo destino |

## Variables opcionales

| Variable | Por defecto | Descripción |
|---|---|---|
| `GITLAB_GROUP` | valor de `GITHUB_ORG` | Grupo destino en GitLab (debe existir; admite `grupo/subgrupo`) |
| `GITHUB_URL` | `https://github.com` | Cámbialo para GitHub Enterprise Server |
| `GITHUB_API` | deducida de `GITHUB_URL` | URL de la API de GitHub |
| `GITLAB_VERIFY_SSL` | `true` | `false` si usas certificado autofirmado |
| `SYNC_INTERVAL_SECONDS` | `600` | Tiempo entre inicios de ciclo |
| `WORKERS` | `4` | Repos en paralelo. `1` = uno a uno, `8` = ocho a la vez |
| `INCLUDE_ARCHIVED` | `true` | Incluir repos archivados |
| `EXCLUDE_REPOS` | vacío | Lista separada por comas de repos a omitir |
| `GIT_TIMEOUT_SECONDS` | `1800` | Timeout por comando git |
| `RETRIES` | `2` | Reintentos por repo si falla |

## Comportamiento

- Repos nuevos en GitHub se crean automáticamente (privados) en el grupo de GitLab.
- Si un ciclo tarda más que el intervalo, el siguiente arranca al terminar (nunca se solapan).
- Resultado del último ciclo en `data/status.json`.
- Repos vacíos se crean en GitLab pero no se empuja nada hasta que tengan commits.
- Nombres de GitHub no válidos para GitLab (ej. `.github`) se normalizan (`github`).
- Los repos eliminados en GitHub **no** se borran en GitLab (solo se sincronizan ramas y tags).
- Para forzar re-clonar un repo corrupto: borra `data/repos/<repo>.git`.

## Red de Docker

Si tu GitLab corre en otro `docker-compose`, une este contenedor a la misma red descomentando
el bloque `networks` en `docker-compose.yml`, y usa el nombre interno en `GITLAB_URL`.