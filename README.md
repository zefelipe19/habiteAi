# HabiteAi

## Podman rootless em um único servidor

O Compose inicia PostgreSQL 17, Django com Gunicorn e Caddy. O Django espera o banco aceitar conexões, aplica as migrações e executa `collectstatic`. O PostgreSQL usa o volume persistente `postgres_data` e fica acessível pela rede interna do Compose. Os uploads ficam em `./media`.

Use Podman no servidor Linux com um provedor Compose instalado, como `docker-compose`. No terminal do host, com o usuário que vai executar os containers, ative o socket da API.

```sh
systemctl --user enable --now podman.socket
systemctl --user is-active podman.socket
podman compose version
```

O aviso sobre o provedor externo faz parte do funcionamento de `podman compose`. A mensagem `podman.sock: no such file or directory` indica que o socket desse usuário está indisponível. Em Distrobox, execute esses comandos no terminal do host para usar o mesmo serviço e mapeamento de UIDs do deploy. [Serviço da API do Podman](https://docs.podman.io/en/latest/markdown/podman-system-service.1.html)

Na raiz do projeto, prepare o ambiente.

```sh
if [ ! -e .env ]; then (umask 077 && cp .env-template .env); fi
mkdir -p media static
openssl rand -hex 32
openssl rand -hex 32
```

Preencha `SECRET_KEY` e `POSTGRES_PASSWORD` no `.env` com valores distintos. Em uma instalação existente, mantenha a chave do Django. `POSTGRES_DB` e `POSTGRES_USER` usam `habiteai` por padrão. A imagem usa essas credenciais na inicialização de um volume vazio. Para trocar a senha depois, altere a senha da função no PostgreSQL e atualize o `.env`. [Configuração da imagem oficial do PostgreSQL](https://hub.docker.com/_/postgres?tab=description)

As pastas de uploads e arquivos estáticos devem ser graváveis pelo usuário que executa o Podman. O manifesto mapeia esse usuário para `APP_UID` e `APP_GID` dentro do container e rotula os volumes para SELinux. [Mapeamento de usuários e volumes do Podman](https://docs.podman.io/en/latest/markdown/podman-run.1.html#userns-mode)

Em uma instalação nova, suba a aplicação assim. Para carregar dados do SQLite, siga primeiro a seção de migração.

```sh
podman compose config --quiet
podman compose up -d --build --wait
podman compose ps
```

Com a configuração padrão, acesse `http://127.0.0.1:8080`. Para criar o primeiro administrador, execute `podman compose exec web python manage.py createsuperuser`.

Para restaurar os containers após reiniciar o servidor, habilite `podman-restart.service` e permita que o systemd do usuário rode sem sessão aberta. [Política de reinício do Podman](https://docs.podman.io/en/latest/markdown/podman-run.1.html#restart-policy)

```sh
sudo loginctl enable-linger "$(id -un)"
systemctl --user enable podman-restart.service
```

### Publicação com domínio e HTTPS

Aponte o DNS do domínio para o servidor. Para publicar diretamente nas portas TCP 80 e 443 em modo rootless, confirme que `sysctl net.ipv4.ip_unprivileged_port_start` retorna um valor de até 80 no host. Se o host restringir essas portas, mantenha o mapeamento 8080 e 8443 e encaminhe as portas públicas 80 e 443 para elas no host.

Para publicar diretamente nas portas públicas, ajuste o `.env` assim.

```dotenv
APP_SITE_ADDRESS=habiteai.exemplo.com
APP_BIND_ADDRESS=0.0.0.0
APP_HTTP_PORT=80
APP_HTTPS_PORT=443
ALLOWED_HOSTS=habiteai.exemplo.com
DJANGO_SECURE_HTTPS=True
```

O Caddy emite e renova o certificado. A aplicação usa cookies seguros e reconhece o HTTPS encaminhado pelo Caddy. Somente o proxy publica portas no servidor. [HTTPS automático do Caddy](https://caddyserver.com/docs/automatic-https)

Configure `SMTP_HOST`, os demais campos `SMTP_*` e `DEFAULT_FROM_EMAIL` para entregar mensagens de confirmação de conta e recuperação de senha. Com `SMTP_HOST` vazio, o Django escreve essas mensagens em `podman compose logs web`.

### Django fora do Compose

Com `POSTGRES_HOST` vazio, o Django usa `db.sqlite3` na raiz. Use `SQLITE_PATH` para apontar para outro arquivo SQLite. Para conectar a um servidor PostgreSQL acessível fora do Compose, preencha `POSTGRES_HOST`, `POSTGRES_DB`, `POSTGRES_USER` e `POSTGRES_PASSWORD`. `POSTGRES_PORT` assume `5432`.

### Migração de dados do SQLite

Faça uma cópia do SQLite e suspenda gravações no banco de origem antes de exportar. Com as dependências Python instaladas, selecione `data/db.sqlite3` para a instalação anterior via Compose ou `db.sqlite3` para o Django local. Preserve também a pasta de uploads.

```sh
sqlite_path=data/db.sqlite3
fixture=$(mktemp)
test -f "$sqlite_path" && POSTGRES_HOST= SQLITE_PATH="$sqlite_path" python manage.py dumpdata \
  --all --natural-foreign --exclude contenttypes --exclude auth.permission --output "$fixture"
```

Após uma exportação bem-sucedida, aplique as migrações em um PostgreSQL novo, carregue os dados e suba a aplicação.

```sh
podman compose up -d --wait postgres &&
  podman compose build web &&
  podman compose run --rm --no-deps -T web python manage.py migrate --noinput &&
  podman compose run --rm --no-deps -T web python manage.py loaddata --format=json - < "$fixture" &&
  podman compose up -d --wait
```

Confira os dados no site antes de apagar o arquivo temporário de exportação. Guarde o SQLite original como backup.

### Backup do PostgreSQL

Use `pg_dump` para exportar o banco enquanto ele está em execução. Guarde também uma cópia da pasta de uploads, definida por `MEDIA_DATA_DIR`.

```sh
mkdir -p data
umask 077
podman compose exec -T postgres sh -c 'pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
  > "data/habiteai-$(date +%Y%m%d-%H%M%S).dump"
```
