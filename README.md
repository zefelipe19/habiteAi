# HabiteAi

## Docker Compose em um único servidor

Use Docker com Compose 2.23.1 ou posterior. Em uma instalação nova, crie o
`.env` a partir do modelo. Em uma instalação existente, incorpore as novas
variáveis do `.env-template` ao arquivo que já tem as credenciais.

```sh
if [ ! -e .env ]; then (umask 077 && cp .env-template .env); fi
mkdir -p media
```

Defina `SECRET_KEY` e `POSTGRES_PASSWORD` no `.env`. A pasta indicada em
`MEDIA_DATA_DIR` deve existir e estar gravável pelo UID e GID do aplicativo.
Os valores padrão de `APP_UID` e `APP_GID` são 1000. Ajuste-os aos números de
`id -u` e `id -g` do usuário que controla a pasta se forem diferentes.

```sh
docker compose config --quiet
docker compose up -d --build
docker compose ps -a
```

A configuração inicial serve o site em `http://localhost:8080`. O Compose
aguarda o PostgreSQL, aplica as migrações e executa `collectstatic` no serviço
`prepare`. Em seguida, sobe Django com Gunicorn, um worker Celery e um Celery
Beat. O Caddy publica o site, os arquivos estáticos e a mídia. PostgreSQL,
Redis e Gunicorn usam a rede interna do Compose.

Para publicar no servidor, aponte o DNS do domínio para ele. No `.env`, defina
`APP_SITE_ADDRESS` com o domínio sem prefixo de protocolo, inclua o domínio
em `ALLOWED_HOSTS` e ajuste `APP_BIND_ADDRESS=0.0.0.0`, `APP_HTTP_PORT=80`,
`APP_HTTPS_PORT=443`, `DEBUG=False` e `DJANGO_SECURE_HTTPS=True`. Libere TCP
80 e 443 para que o Caddy emita e renove o certificado. Use uma instância do
Beat e reinicie a composição com `docker compose up -d --build` ao atualizar
a imagem.

### Dados persistidos e transferência

O PostgreSQL 18 grava em `./data/postgres` e o Redis usa AOF em `./data/redis`.
Essas pastas são montadas diretamente a partir do projeto e podem ser alteradas
com `POSTGRES_DATA_DIR` e `REDIS_DATA_DIR`. Os uploads ficam em `MEDIA_DATA_DIR`
e são compartilhados entre Django, o worker e o Caddy. Guarde cópias do banco e
das fotos fora do servidor.

Para transferir o PostgreSQL para um serviço dedicado, exporte o banco e
restaure o arquivo no destino com `pg_restore`. Ajuste `POSTGRES_HOST`,
`POSTGRES_PORT`, as credenciais e `POSTGRES_SSLMODE` no `.env`.

```sh
mkdir -p data
docker compose exec -T postgres sh -ec 'pg_dump -Fc -U "$POSTGRES_USER" "$POSTGRES_DB"' > data/habiteai.dump
```

Para mover a fila, pause a aplicação e o Beat, deixe o worker concluir as
tarefas e desligue o Redis antes de copiar todo o diretório de dados. No destino,
use uma versão compatível e ajuste `CELERY_BROKER_URL`. Se já usava o Compose
anterior, o Redis gravava em um volume nomeado `redis_data`. Transfira o conteúdo
desse volume para o novo diretório antes de iniciar o Redis quando houver
tarefas a preservar.

O Compose inicializa um PostgreSQL independente. Se já houver dados em
`db.sqlite3`, exporte e importe os registros antes de trocar de banco. Estes
comandos de inicialização preservam o arquivo SQLite. Para rodar o Django
diretamente com SQLite, deixe `POSTGRES_HOST` em branco.

## Filas e notificações

O backend padrão enfileira os e-mails do Django, inclusive confirmação de conta
e recuperação de senha do allauth. Com `SMTP_HOST` em branco, a mensagem aparece
em `docker compose logs worker`. Para entregar os e-mails, configure as
variáveis de SMTP no `.env` e execute `docker compose up -d` para aplicar a
configuração. Defina `EMAIL_QUEUE_ENABLED=False` para entregar diretamente os
e-mails comuns do Django. Os avisos de reserva continuam sendo processados pelo
worker.

O Beat encaminha os avisos de reserva e programa lembretes de check-in a partir
das 9h da véspera, no fuso do projeto. As miniaturas WebP são geradas para fotos
novas e existentes. Para isolar cargas, separe os workers por fila com `-Q` e dê
um nome diferente a cada processo com `-n`.

Para receber eventos de consentimento, cadastre a URL HTTPS pública
`/webhooks/mercado-pago/split/` no evento **Split - Autorização** e configure
`MERCADO_PAGO_WEBHOOK_SECRET` com a assinatura do ambiente correspondente. O
Django grava os eventos assinados no banco antes de responder. O worker consulta
o Mercado Pago para atualizar o vínculo e também reconcilia periodicamente os
consentimentos pendentes e ativos.

## Pagamento das reservas

O checkout usa o Split 1:N da API Orders do Mercado Pago. A reserva abre uma
janela de até uma hora para o hóspede iniciar o pagamento. O Pix gerado vale por
30 minutos. Os dados do cartão são digitados nos campos do Mercado Pago, que
enviam um token ao HabiteAi.

O anfitrião só recebe o e-mail de aceite depois que a API confirma o pagamento e
a custódia da parte dele. Ele tem até 24 horas para aceitar, limitado à data de
entrada. Ao aceitar, o worker programa a liberação para o dia do check-in. Em
caso de recusa ou expiração, o worker solicita o reembolso ao mesmo meio de
pagamento. O painel do anfitrião mostra quando a data de liberação foi
confirmada pelo Mercado Pago.

Para ativar o checkout, configure no `.env`:

- `MERCADO_PAGO_ACCESS_TOKEN` e `MERCADO_PAGO_PUBLIC_KEY` da integração Orders,
  no mesmo ambiente que o consentimento do anfitrião.
- `MERCADO_PAGO_OWNER_USER_ID` com o ID numérico do vendedor primário e
  `MERCADO_PAGO_BOOKING_FEE_PERCENT` com o percentual positivo da plataforma.
  Use ponto como separador decimal.
- `MERCADO_PAGO_SPLIT_CONSENT_TEST_MODE=True` para o ambiente de teste. Cadastre
  o vendedor de teste como anfitrião e verifique se o consentimento está ativo.
- `MERCADO_PAGO_WEBHOOK_SECRET` com a assinatura do ambiente e a URL pública
  HTTPS `/webhooks/mercado-pago/orders/` cadastrada no tópico `order`. O worker
  também consulta os pagamentos periodicamente pela fila `payments`.
- `BOOKING_PAYMENTS_ENABLED=True` após configurar o ambiente. Aplique as
  migrações e mantenha os processos do Celery para as filas `payments` e
  `emails`, além do Beat.

Confirme com o Mercado Pago a habilitação do Split 1:N e dos meios de pagamento
da conta, o cadastro da chave Pix e o prazo mínimo de custódia da integração.
O Mercado Pago determina o horário em que o valor fica disponível no dia de
liberação. Consulte a [documentação do Split 1:N](https://www.mercadopago.com.br/developers/pt/docs/checkout-api-orders/resources/split-payments-1-n).
